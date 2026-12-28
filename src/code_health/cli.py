"""Command-line interface for code-health."""

from __future__ import annotations

import os
import re
import signal
import sys
from collections.abc import Callable
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code_health.core.config import (
    Config,
    RawConfigDocument,
    collect_config_documents,
    disabled_rule_names,
    load_config_from_documents,
    names_from_documents,
)
from code_health.core.context import ScanContext, load_scan_context
from code_health.core.report import build_report, exit_code, render_human
from code_health.errors import ConfigError, ExecutionError, GitError, UsageError
from code_health.loader import Manifest, discover, load_rules
from code_health.loader.manifest import missing_rule_label
from code_health.preflight import PreflightRequest, run_preflight
from code_health.rules import Context, Result, Task
from code_health.scheduler import run_tasks

HELP = """code-health — opinionated structural checks

Usage:
  code-health [PATH]
  code-health check [RULE ...] [PATH]
  code-health list [PATH]
  code-health <rule> [PATH]

Commands:
  check                 run selected or all enabled configured rules (default)
  list                  list discovered and configured rules without importing them
  <rule>                run one configured rule by name

Options:
  --no-gitignore         ignore .gitignore, info/exclude, and global ignore
  --allow-rules          allow importing and executing external rule packages
  --jobs N               maximum parallel tasks
  --format json          print JSON instead of text
  --output FILE          write the report to a file
  -h, --help             show this help

Exit codes:
  0  complete with 0 blockers
  1  complete with 1 or more blockers
  2  usage, configuration, authorization, or rule preflight error
  4  runtime, git, parse coverage, or rule execution error
"""

NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")
VALUE_OPTIONS = {"--output": "output", "--format": "format", "--jobs": "jobs"}


@dataclass(slots=True)
class Options:
    """Parsed command-line options."""

    command: str = "check"
    checks: list[str] = field(default_factory=list)
    path: Path | None = None
    output: Path | None = None
    format: str | None = None
    jobs: int | None = None
    no_gitignore: bool = False
    allow_rules: bool = False
    help: bool = False


def _read_value(argv: list[str], index: int, flag: str) -> tuple[str, int]:
    """Read a required flag value."""
    if index + 1 >= len(argv) or argv[index + 1].startswith("-"):
        raise UsageError(f"{flag} requires a value")
    return argv[index + 1], index + 2


def _looks_like_path(token: str) -> bool:
    """Return whether a positional token should be treated as a target path."""
    if token in (".", "..") or "/" in token or "\\" in token:
        return True
    return Path(token).is_dir() or not NAME_PATTERN.fullmatch(token)


def _assign_positionals(options: Options, positionals: list[str]) -> None:
    """Map positional arguments to command, rule list, and path."""
    if not positionals:
        return
    first = positionals[0]
    rest = positionals[1:]
    if first == "list":
        if len(rest) > 1:
            raise UsageError(f"unexpected argument {rest[1]}")
        options.command = "list"
        options.path = Path(rest[0]) if rest else None
        return
    if first == "check":
        options.command = "check"
        if rest and _looks_like_path(rest[-1]):
            options.path = Path(rest[-1])
            rest = rest[:-1]
        options.checks = rest
        return
    if _looks_like_path(first):
        if rest:
            raise UsageError(f"unexpected argument {rest[0]}")
        options.command = "check"
        options.path = Path(first)
        return
    if NAME_PATTERN.fullmatch(first):
        if len(rest) > 1:
            raise UsageError(f"unexpected argument {rest[1]}")
        options.command = first
        options.checks = [first]
        options.path = Path(rest[0]) if rest else None
        return
    raise UsageError(f"unknown command {first}")


def _set_option(options: Options, name: str, raw: str) -> None:
    """Validate and assign one value option."""
    if name == "output":
        options.output = Path(raw)
        return
    if name == "format":
        if raw != "json":
            raise UsageError("--format must be json")
        options.format = raw
        return
    if name == "jobs":
        try:
            jobs = int(raw)
        except ValueError as error:
            raise UsageError("--jobs must be a positive integer") from error
        if jobs <= 0:
            raise UsageError("--jobs must be a positive integer")
        options.jobs = jobs


def parse_args(argv: list[str]) -> Options:
    """Parse CLI arguments explicitly without argparse."""
    options = Options()
    positionals: list[str] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("-h", "--help"):
            options.help = True
            index += 1
            continue
        if arg == "--no-gitignore":
            options.no_gitignore = True
            index += 1
            continue
        if arg == "--allow-rules":
            options.allow_rules = True
            index += 1
            continue
        name, sep, inline = arg.partition("=")
        if name in VALUE_OPTIONS:
            raw, index = (inline, index + 1) if sep else _read_value(argv, index, name)
            _set_option(options, VALUE_OPTIONS[name], raw)
            continue
        if arg.startswith("-"):
            raise UsageError(f"unknown option {arg}")
        positionals.append(arg)
        index += 1
    _assign_positionals(options, positionals)
    return options


def _success_banner() -> str:
    """Return the clean-run banner, colored green on interactive terminals."""
    message = "All checks passed!"
    if sys.stdout.isatty() and not os.environ.get("NO_COLOR"):
        return f"\x1b[1;32m{message}\x1b[0m\n"
    return f"{message}\n"


def _print_list(manifests: dict[str, Manifest], configured: tuple[str, ...]) -> int:
    """Print discovered and configured rules without importing rule code."""
    configured_set = set(configured)
    for name, manifest in manifests.items():
        state = "configured" if name in configured_set else "unconfigured"
        sys.stdout.write(f"  {name} ({state}): {manifest.description}\n")
    missing = [
        missing_rule_label(name, manifests)
        for name in configured
        if name not in manifests
    ]
    if missing:
        for name in missing:
            sys.stdout.write(f"  {name} (missing): rule manifest not found\n")
        raise ConfigError(f"missing configured rule(s): {', '.join(missing)}")
    return 0


def _print_help() -> int:
    """Print CLI usage text."""
    sys.stdout.write(HELP)
    return 0


def _reject_preflight_spawn(_tasks: tuple[Task[Any], ...]) -> None:
    """Prevent rule preflight hooks from spawning scheduler tasks."""
    raise ExecutionError("preflight cannot spawn tasks")


def _select_names(
    names: tuple[str, ...],
    is_enabled: Callable[[str], bool],
    explicit: bool,
) -> tuple[str, ...]:
    """Filter enabled rules or reject explicitly requested disabled rules."""
    active: list[str] = []
    for name in names:
        if is_enabled(name):
            active.append(name)
        elif explicit:
            raise UsageError(f"rule {name} is disabled")
    return tuple(active)


def _load_rules_and_config(
    target: Path,
    documents: list[RawConfigDocument],
    names: tuple[str, ...],
) -> tuple[dict[str, type[Task[Any]]], Config]:
    """Import selected rules and build config from pre-collected documents."""
    rule_classes = load_rules(target, names)
    options_registry = {name: cls.options_type for name, cls in rule_classes.items()}
    config = load_config_from_documents(documents, options_registry, selected=names)
    return rule_classes, config


def _prepare_root(name: str, rule_cls: type[Task[Any]], scan: ScanContext) -> Task[Any]:
    """Instantiate one rule and run its preflight hook."""
    try:
        task = rule_cls()
    except ConfigError, UsageError:
        raise
    except Exception as error:
        raise ExecutionError(f"failed to instantiate rule {name}: {error}") from error
    task_ctx = Context(scan, name, _reject_preflight_spawn)
    task.preflight(task_ctx)
    return task


def _instantiate_and_preflight(
    active: tuple[str, ...],
    rule_classes: dict[str, type[Task[Any]]],
    scan: ScanContext,
) -> dict[str, Task[Any]]:
    """Instantiate selected root tasks and invoke each rule's preflight hook."""
    return {name: _prepare_root(name, rule_classes[name], scan) for name in active}


def _order_results(
    active: tuple[str, ...], raw_results: dict[str, Result]
) -> dict[str, Result]:
    """Preserve declaration order for report output."""
    ordered = {name: raw_results[name] for name in active if name in raw_results}
    for name, result in raw_results.items():
        if name not in ordered:
            ordered[name] = result
    return ordered


def _write_output(options: Options, text: str) -> None:
    """Write the rendered report to a file or stdout."""
    if options.output is not None:
        options.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text or _success_banner())


def run(options: Options) -> int:
    """Discover, authorize, load, preflight, execute rules, and render output."""
    target = options.path or Path.cwd()
    if not target.is_dir():
        raise UsageError(f"{target} is not a directory")
    documents = collect_config_documents(target)
    configured = names_from_documents(documents)
    manifests = discover(target)
    if options.command == "list":
        return _print_list(manifests, configured)

    preflight = run_preflight(
        target,
        configured,
        manifests,
        PreflightRequest(
            requested=tuple(options.checks),
            allow_rules=options.allow_rules,
            no_gitignore=options.no_gitignore,
            disabled=disabled_rule_names(documents),
        ),
    )
    explicit = bool(options.checks)
    rule_classes, config = _load_rules_and_config(target, documents, preflight.selected)
    active = _select_names(
        preflight.selected, lambda name: bool(config.sections[name].enabled), explicit
    )
    extra_errors = [preflight.git_env.error] if preflight.git_env.error else []
    if not active:
        report = build_report(options.command, target, {}, extra_errors)
        text = report.to_json() if options.format == "json" else render_human(report)
        _write_output(options, text)
        return exit_code(report)

    context = load_scan_context(target, config, git_env=preflight.git_env)
    roots = _instantiate_and_preflight(active, rule_classes, context)
    results = _order_results(active, run_tasks(roots, context, jobs=options.jobs))
    report = build_report(options.command, target, results, extra_errors)
    report.descriptions = {
        name: manifests[name].description for name in results if name in manifests
    }
    text = report.to_json() if options.format == "json" else render_human(report)
    _write_output(options, text)
    return exit_code(report)


def _raise_interrupt(_signum: int, _frame: object) -> None:
    """Convert SIGTERM into KeyboardInterrupt so process groups clean up."""
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    """Run the CLI and map project exceptions to exit codes."""
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _raise_interrupt)
    try:
        options = parse_args(sys.argv[1:] if argv is None else argv)
        if options.help:
            return _print_help()
        return run(options)
    except UsageError as error:
        sys.stderr.write(f"code-health: {error}\nRun code-health --help.\n")
        return 2
    except ConfigError as error:
        sys.stderr.write(f"code-health: {error}\n")
        return 2
    except (GitError, ExecutionError) as error:
        sys.stderr.write(f"code-health: {error}\n")
        return 4
    except BrokenProcessPool as error:
        sys.stderr.write(f"code-health: worker process failed: {error}\n")
        return 4
    except KeyboardInterrupt:
        sys.stderr.write("code-health: interrupted\n")
        return 4
    except SystemExit as error:
        sys.stderr.write(
            f"code-health: rule exited unexpectedly (code={error.code!r})\n"
        )
        return 4
    except OSError as error:
        sys.stderr.write(f"code-health: {error}\n")
        return 4
    except Exception as error:
        sys.stderr.write(f"code-health: internal error: {error}\n")
        return 4
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)

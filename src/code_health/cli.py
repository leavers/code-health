"""Command-line interface for code-health."""

from __future__ import annotations

import os
import re
import signal
import sys
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from pathlib import Path

from code_health.core.config import BUILTIN_CHECKS, Config, load_config
from code_health.core.context import load_scan_context
from code_health.core.errors import ConfigError, ExecutionError, GitError, UsageError
from code_health.core.report import (
    CHECK_DESCRIPTIONS,
    build_report,
    exit_code,
    render_human,
)
from code_health.dimensions import run_dimensions
from code_health.preflight import PreflightRequest, run_preflight

HELP = """code-health — opinionated structural checks

Usage:
  code-health [PATH]
  code-health check [CHECK ...] [PATH]
  code-health list [PATH]
  code-health <check> [PATH]

Commands:
  check                 run selected or all enabled checks (default)
  list                  list built-in and configured custom checks
  <check>               run one check by name

Options:
  --no-gitignore         ignore .gitignore, info/exclude, and global ignore
  --allow-custom-checks  allow executing [custom-checks.<name>] commands
  --jobs N               maximum parallel checks
  --format json          print JSON instead of text
  --output FILE          write the report to a file
  -h, --help             show this help

Exit codes:
  0  complete with 0 blockers
  1  complete with 1 or more blockers
  2  usage, configuration, authorization, or enabled GTK tool preflight error
  4  runtime, git, parse coverage, or custom-check execution error

Built-in checks:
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
    allow_custom_checks: bool = False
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
    """Map positional arguments to command, check list, and path."""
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
        if arg == "--allow-custom-checks":
            options.allow_custom_checks = True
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


def _print_list(config: Config) -> int:
    """Print built-in and configured custom checks without executing commands."""
    for name in BUILTIN_CHECKS:
        desc = CHECK_DESCRIPTIONS.get(name, name)
        state = "enabled"
        if name == "gtk-rules" and not config.gtk_rules.is_enabled:
            state = "disabled"
        elif (
            name != "gtk-rules" and not getattr(config, name.replace("-", "_")).enabled
        ):
            state = "disabled"
        sys.stdout.write(f"  {name} ({state}): {desc}\n")
    for name in sorted(config.custom_checks):
        custom = config.custom_checks[name]
        state = "enabled" if custom.enabled else "disabled"
        sys.stdout.write(f"  {name} (custom, {state})\n")
    return 0


def _print_help() -> int:
    """Print CLI usage and built-in checks."""
    sys.stdout.write(HELP)
    for name in BUILTIN_CHECKS:
        desc = CHECK_DESCRIPTIONS.get(name, name)
        sys.stdout.write(f"  {name}: {desc}\n")
    return 0


def run(options: Options) -> int:
    """Load config, run preflight, execute checks, and render output."""
    target = options.path or Path.cwd()
    if not target.is_dir():
        raise UsageError(f"{target} is not a directory")
    config = load_config(target)
    if options.command == "list":
        return _print_list(config)

    preflight = run_preflight(
        target,
        config,
        PreflightRequest(
            requested=tuple(options.checks),
            allow_custom_checks=options.allow_custom_checks,
            no_gitignore=options.no_gitignore,
        ),
    )
    context = load_scan_context(target, config, git_env=preflight.git_env)
    results = run_dimensions(context, preflight.selected, jobs=options.jobs)
    extra_errors = [preflight.git_env.error] if preflight.git_env.error else []
    report = build_report(options.command, target, results, extra_errors)
    text = report.to_json() if options.format == "json" else render_human(report)
    if options.output is not None:
        options.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text or _success_banner())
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
    except OSError as error:
        sys.stderr.write(f"code-health: {error}\n")
        return 4
    except Exception as error:
        sys.stderr.write(f"code-health: internal error: {error}\n")
        return 4
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)

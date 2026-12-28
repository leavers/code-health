"""Shared builders for code-health tests."""

from __future__ import annotations

import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from code_health.loader import imports as loader_imports

DEFAULT_RULE_SOURCE = (
    "from code_health.rules import Result, Task\n\n\n"
    "class Rule(Task):\n"
    "    def run(self, ctx):\n"
    "        return Result()\n"
)


def marker_rule_source(marker: str) -> str:
    """Return source for a minimal Rule subclass carrying a marker constant."""
    return (
        "from code_health.rules import Result, Task\n\n\n"
        "class Rule(Task):\n"
        f'    MARKER = "{marker}"\n\n'
        "    def run(self, ctx):\n"
        "        return Result()\n"
    )


def blocker_rule_source(message: str) -> str:
    """Return source for a Rule subclass emitting one blocker."""
    return (
        "from code_health.rules import Blocker, Result, Task\n\n\n"
        "class Rule(Task):\n"
        "    def run(self, ctx):\n"
        f"        return Result(blockers=[Blocker(rule='r', message='{message}')])\n"
    )


def gtk(**overrides: object) -> dict[str, object]:
    """Build valid GTK rules parameters."""
    value: dict[str, object] = {
        "includes": ["src/**/*.zig"],
        "forbid": ["gtk.Button.new"],
        "canonical": "Use template.defineClass.",
    }
    value.update(overrides)
    return value


def write_slow_group_script(script: Path, pid_file: Path) -> None:
    """Write a slow custom-check script that spawns a sleeping child process."""
    script.write_text(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(30)']\n"
        ")\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )


def write_rules_root(
    rules_root: Path,
    rule_id: str,
    rule_source: str | None = None,
    *,
    description: str = "Test rule.",
) -> Path:
    """Create <rules_root>/code_health_rules/<name> for test deployments."""
    module_name = rule_id.replace("-", "_")
    pkg_dir = rules_root / "code_health_rules"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    pkg_init = pkg_dir / "__init__.py"
    if not pkg_init.exists():
        pkg_init.write_text("", encoding="utf-8")
    rule_dir = pkg_dir / module_name
    rule_dir.mkdir(parents=True, exist_ok=True)
    (rule_dir / "rule.toml").write_text(
        f'id = "{rule_id}"\napi-version = 1\ndescription = "{description}"\n',
        encoding="utf-8",
    )
    (rule_dir / "__init__.py").write_text("", encoding="utf-8")
    (rule_dir / "rule.py").write_text(
        DEFAULT_RULE_SOURCE if rule_source is None else rule_source,
        encoding="utf-8",
    )
    return rule_dir


def write_rule_package(
    repo: Path,
    rule_id: str,
    rule_source: str | None = None,
    *,
    description: str = "Test rule.",
) -> Path:
    """Create <repo>/.code-health/rules/code_health_rules/<name> for tests."""
    return write_rules_root(
        repo / ".code-health" / "rules",
        rule_id,
        rule_source,
        description=description,
    )


def write_replacing_rule(repo: Path, rule_id: str, replaces: str) -> Path:
    """Deploy a rule with a replacement hint for a former ID."""
    rule_dir = write_rule_package(repo, rule_id)
    with (rule_dir / "rule.toml").open("a", encoding="utf-8") as manifest:
        manifest.write(f'replaces = "{replaces}"\n')
    return rule_dir


def write_sentinel_init(rule_dir: Path, sentinel: Path) -> None:
    """Write a rule __init__.py that records execution into sentinel."""
    rule_dir.joinpath("__init__.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('1')\n",
        encoding="utf-8",
    )


@contextmanager
def isolated_loader_state() -> Generator[None]:
    """Snapshot and restore sys.path and code_health_rules module state."""
    orig_path = list(sys.path)
    orig_added = list(loader_imports._ADDED_SYS_PATHS)
    orig_root = loader_imports._ACTIVE_SEARCH_ROOT
    orig_active = loader_imports._ACTIVE_PKG_DIR
    orig_rule_mods = {
        name: mod
        for name, mod in sys.modules.items()
        if name == "code_health_rules" or name.startswith("code_health_rules.")
    }
    try:
        yield
    finally:
        sys.path[:] = orig_path
        loader_imports._ADDED_SYS_PATHS[:] = orig_added
        loader_imports._ACTIVE_SEARCH_ROOT = orig_root
        loader_imports._ACTIVE_PKG_DIR = orig_active
        for name in list(sys.modules):
            if name == "code_health_rules" or name.startswith("code_health_rules."):
                sys.modules.pop(name, None)
        sys.modules.update(orig_rule_mods)

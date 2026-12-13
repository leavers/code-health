"""Centralized on-demand preflight checks before running tasks."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from code_health.core.config import BUILTIN_CHECKS, Config
from code_health.core.errors import ConfigError, GitError, UsageError

GitMode = Literal["disabled", "git", "no-git", "git-missing"]
GTK_TOOLS = ("blueprint-compiler", "pkg-config")
GIT_ENV_STRIP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


@dataclass(frozen=True, slots=True)
class GitEnvironment:
    """Result of probing Git ignore support for the target directory."""

    mode: GitMode
    git_executable: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class PreflightRequest:
    """Options governing preflight validation."""

    requested: tuple[str, ...] = ()
    allow_custom_checks: bool = False
    no_gitignore: bool = False


@dataclass(frozen=True, slots=True)
class PreflightState:
    """Validated check selection and environment probes."""

    selected: tuple[str, ...]
    git_env: GitEnvironment


def sanitized_git_env() -> dict[str, str]:
    """Return a copy of the environment without external Git overrides."""
    env = os.environ.copy()
    for key in GIT_ENV_STRIP:
        env.pop(key, None)
    return env


def _is_check_enabled(config: Config, name: str) -> bool:
    """Return whether a built-in or custom check is currently enabled."""
    if name == "gtk-rules":
        return config.gtk_rules.is_enabled
    if name in BUILTIN_CHECKS:
        return bool(getattr(config, name.replace("-", "_")).enabled)
    return config.custom_checks[name].enabled


def resolve_selected_checks(
    config: Config, requested: tuple[str, ...]
) -> tuple[str, ...]:
    """Validate requested check names and filter to active checks."""
    known = set(BUILTIN_CHECKS) | set(config.custom_checks)
    if not requested:
        ordered = list(BUILTIN_CHECKS) + sorted(config.custom_checks)
        return tuple(name for name in ordered if _is_check_enabled(config, name))

    selected: list[str] = []
    for name in requested:
        if name not in known:
            raise UsageError(f"unknown check {name}")
        if _is_check_enabled(config, name) and name not in selected:
            selected.append(name)
    return tuple(selected)


def _find_git_marker(target: Path) -> bool:
    """Walk ancestors to detect a .git directory or worktree pointer file."""
    current = target.resolve()
    while True:
        if (current / ".git").exists():
            return True
        if current.parent == current:
            return False
        current = current.parent


def detect_git_environment(target: Path, no_gitignore: bool) -> GitEnvironment:
    """Probe Git worktree state according to the four ignore scenarios."""
    if no_gitignore:
        return GitEnvironment(mode="disabled")

    git_exe = shutil.which("git")
    if git_exe is None:
        if _find_git_marker(target):
            return GitEnvironment(
                mode="git-missing",
                error="git not found in Git worktree; using pathspec fallback",
            )
        return GitEnvironment(mode="no-git")

    proc = subprocess.run(
        [git_exe, "-C", str(target), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        env=sanitized_git_env(),
    )
    if proc.returncode == 0 and proc.stdout.strip() == "true":
        return GitEnvironment(mode="git", git_executable=git_exe)

    stderr = proc.stderr.strip().lower()
    if "not a git repository" in stderr and not _find_git_marker(target):
        return GitEnvironment(mode="no-git", git_executable=git_exe)
    raise GitError(proc.stderr.strip() or "git rev-parse failed")


def _check_gtk_tools(config: Config) -> None:
    """Verify external tools and capabilities required when gtk-rules is active."""
    missing = [tool for tool in GTK_TOOLS if shutil.which(tool) is None]
    if missing:
        joined = ", ".join(missing)
        raise ConfigError(f"gtk-rules requires missing tool(s): {joined}")
    if config.gtk_rules.lint_rules:
        compiler = shutil.which("blueprint-compiler")
        assert compiler is not None
        proc = subprocess.run(
            [compiler, "lint", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise ConfigError(
                "blueprint-compiler does not support 'lint'; upgrade to 0.20 or later"
            )


def run_preflight(
    target: Path, config: Config, request: PreflightRequest | None = None
) -> PreflightState:
    """Run centralized preflight validation before executing any checks."""
    req = request or PreflightRequest()
    selected = resolve_selected_checks(config, req.requested)

    selected_custom = [name for name in selected if name in config.custom_checks]
    if selected_custom and not req.allow_custom_checks:
        joined = ", ".join(selected_custom)
        raise UsageError(f"custom checks ({joined}) require --allow-custom-checks")

    if "gtk-rules" in selected:
        _check_gtk_tools(config)

    git_env = detect_git_environment(target, req.no_gitignore)
    return PreflightState(selected=selected, git_env=git_env)

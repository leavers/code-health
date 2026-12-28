"""Git environment detection and ignore queries."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from code_health.core.errors import GitError

GitMode = Literal["disabled", "git", "no-git", "git-missing"]
GIT_ENV_STRIP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


@dataclass(frozen=True, slots=True)
class GitEnvironment:
    """Result of probing Git ignore support for the target directory."""

    mode: GitMode
    git_executable: str | None = None
    error: str | None = None


def sanitized_git_env() -> dict[str, str]:
    """Return a copy of the environment without external Git overrides."""
    env = os.environ.copy()
    for key in GIT_ENV_STRIP:
        env.pop(key, None)
    return env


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


def git_ignored_set(repo: Path, git_executable: str, paths: list[str]) -> set[str]:
    """Return the subset of paths matched by Git ignore rules."""
    if not paths:
        return set()
    payload = ("\0".join(paths) + "\0").encode("utf-8")
    try:
        proc = subprocess.run(
            [
                git_executable,
                "-C",
                str(repo),
                "check-ignore",
                "--no-index",
                "--stdin",
                "-z",
            ],
            input=payload,
            capture_output=True,
            env=sanitized_git_env(),
            check=False,
        )
    except OSError as error:
        raise GitError(f"git check-ignore failed: {error}") from error

    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode not in (0, 1) or stderr:
        raise GitError(
            stderr or f"git check-ignore exited with status {proc.returncode}"
        )
    if proc.returncode == 1:
        return set()
    decoded = proc.stdout.decode("utf-8", errors="replace")
    return {item for item in decoded.split("\0") if item}

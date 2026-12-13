"""Git ignore queries using `git check-ignore --no-index --stdin -z`."""

from __future__ import annotations

import subprocess
from pathlib import Path

from code_health.core.errors import GitError
from code_health.preflight import sanitized_git_env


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

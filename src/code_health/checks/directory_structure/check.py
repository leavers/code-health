"""Directory count and lone-file checks."""

from __future__ import annotations

from pathlib import PurePosixPath

from code_health.analysis.metrics import language_of
from code_health.core.context import ScanContext
from code_health.core.models import Blocker, CheckResult
from code_health.paths.ignore import matches_patterns

CODE_LANGUAGES = {
    "ts",
    "tsx",
    "js",
    "typescript",
    "javascript",
    "python",
    "zig",
    "rust",
    "bash",
    "powershell",
}


def _code_directory(path: str, ignored_files: list[str]) -> str | None:
    """Return the directory when a path is a counted code file."""
    if matches_patterns(path, ignored_files):
        return None
    if language_of(path) not in CODE_LANGUAGES:
        return None
    parent = str(PurePosixPath(path).parent)
    return None if parent in (".", "") else parent


def _count_by_directory(paths: list[str], ignored_files: list[str]) -> dict[str, int]:
    """Count code files per directory, skipping root-level files."""
    counts: dict[str, int] = {}
    for path in paths:
        directory = _code_directory(path, ignored_files)
        if directory is not None:
            counts[directory] = counts.get(directory, 0) + 1
    return counts


def _directory_excluded(directory: str, excludes: list[str]) -> bool:
    """Return whether a directory path matches any gitignore-style exclude pattern."""
    if not excludes:
        return False
    return matches_patterns(directory, excludes) or matches_patterns(
        f"{directory}/", excludes
    )


def _directory_blocker(directory: str, count: int, max_files: int) -> Blocker | None:
    """Return the count blocker when a directory exceeds the file limit."""
    if count <= max_files:
        return None
    return Blocker(
        rule="directory-count",
        message=f"{count} code files (limit {max_files})",
        path=directory,
        value=count,
        limit=max_files,
    )


def _singleton_blocker(
    directory: str, counts: dict[str, int], max_files: int
) -> Blocker | None:
    """Return the lone-file blocker when a nested directory has one file."""
    count = counts.get(directory, 0)
    parent = str(PurePosixPath(directory).parent)
    if count != 1 or parent in (".", "", directory):
        return None
    parent_count = counts.get(parent, 0)
    extra = (
        f" (limit {max_files}); merge into a similar directory "
        "or document the exception"
        if parent_count >= max_files
        else ""
    )
    return Blocker(
        rule="directory-singleton",
        message=f"1 code file; parent has {parent_count} code files{extra}",
        path=directory,
        value=1,
        limit=1,
    )


def invoke(context: ScanContext) -> CheckResult:
    """Report directory count and lone-file violations across the worktree."""
    config = context.config.directory_structure
    counts = _count_by_directory(
        context.files_for("directory-structure"), config.ignored_files
    )
    blockers: list[Blocker] = []
    for directory, count in sorted(counts.items()):
        if _directory_excluded(directory, config.excludes):
            continue
        blocker = _directory_blocker(
            directory, count, config.max_code_files
        ) or _singleton_blocker(directory, counts, config.max_code_files)
        if blocker is not None:
            blockers.append(blocker)
    return CheckResult(blockers=blockers)


__all__ = ["invoke"]

"""Directory count and lone-file checks."""

from __future__ import annotations

from pathlib import PurePosixPath

from code_health.rules import Blocker, Context, Result, Task, matches_patterns

from code_health_rules.directory_structure.config import Settings


def _counted_directory(path: str, config: Settings) -> str | None:
    """Return the parent directory of a counted file below the repository root."""
    parent = PurePosixPath(path).parent
    if str(parent) in (".", ""):
        return None
    if config.included_files and not matches_patterns(path, config.included_files):
        return None
    if config.ignored_files and matches_patterns(path, config.ignored_files):
        return None
    return parent.as_posix()


def _directory_excluded(directory: str, patterns: list[str]) -> bool:
    """Return whether a directory matches gitignore-style directory patterns."""
    if not patterns:
        return False
    return matches_patterns(directory, patterns) or matches_patterns(
        f"{directory}/", patterns
    )


def _is_singleton(directory: str, count: int) -> bool:
    """Return whether a non-root directory has exactly one counted file."""
    return count == 1 and PurePosixPath(directory).as_posix() not in (".", "")


def _directory_blocker(directory: str, count: int, max_files: int) -> Blocker | None:
    """Return the count blocker when a directory exceeds the file limit."""
    if count <= max_files:
        return None
    return Blocker(
        rule="directory-count",
        message=f"{count} files (limit {max_files})",
        path=directory,
        value=count,
        limit=max_files,
    )


def _singleton_blocker(directory: str, parent_count: int, max_files: int) -> Blocker:
    """Build a lone-file blocker for a non-root directory."""
    extra = (
        f" (parent limit {max_files}); merge into a similar directory"
        if parent_count >= max_files
        else ""
    )
    return Blocker(
        rule="directory-singleton",
        message=f"1 file; parent has {parent_count} files{extra}",
        path=directory,
        value=1,
        limit=1,
    )


def _directory_violations(
    directory: str,
    count: int,
    counts: dict[str, int],
    config: Settings,
) -> list[Blocker]:
    """Return blockers for one counted directory."""
    over_limit = count > config.max_code_files
    singleton = _is_singleton(directory, count)
    blockers: list[Blocker] = []
    if over_limit and not _directory_excluded(directory, config.count_excludes):
        blocker = _directory_blocker(directory, count, config.max_code_files)
        if blocker is not None:
            blockers.append(blocker)
    if singleton and not _directory_excluded(directory, config.singleton_excludes):
        parent = PurePosixPath(directory).parent.as_posix()
        blockers.append(
            _singleton_blocker(directory, counts.get(parent, 0), config.max_code_files)
        )
    return blockers


def _hidden_notes(ctx: Context[Settings], settings: dict[str, Settings]) -> list[str]:
    """Report directories hidden by configured directory-structure.excludes."""
    # Broad `excludes` also filters files out of `files_for`, so report which
    # configured patterns actually hid files in this tree.
    raw_files = ctx.unfiltered_paths()
    hidden_dirs: set[str] = set()
    for path in raw_files:
        parent = PurePosixPath(path).parent.as_posix()
        if parent in (".", ""):
            continue
        config = settings.get(parent) or ctx.config_for(parent)
        if _directory_excluded(parent, config.excludes):
            hidden_dirs.add(parent)
    notes: list[str] = []
    for directory in sorted(hidden_dirs):
        config = ctx.config_for(directory)
        hidden_count = sum(
            1
            for path in raw_files
            if PurePosixPath(path).parent.as_posix() == directory
            and _counted_directory(path, config) is not None
        )
        notes.append(
            f"{directory}: {hidden_count} files hidden by directory-structure.excludes"
        )
    return notes


class Rule(Task[Settings]):
    """Report directory count and lone-file violations across the worktree."""

    options_type = Settings

    def run(self, ctx: Context[Settings]) -> Result:
        """Inspect counted directories in a single task."""
        settings: dict[str, Settings] = {}
        counts: dict[str, int] = {}
        for path in ctx.files_for():
            parent = PurePosixPath(path).parent.as_posix()
            if parent in (".", ""):
                continue
            config = settings.get(parent)
            if config is None:
                config = ctx.config_for(parent)
                settings[parent] = config
            if _counted_directory(path, config) is not None:
                counts[parent] = counts.get(parent, 0) + 1

        blockers: list[Blocker] = []
        for directory in sorted(counts):
            blockers.extend(
                _directory_violations(
                    directory, counts[directory], counts, settings[directory]
                )
            )
        notes = _hidden_notes(ctx, settings)
        return Result(blockers=blockers, notes=notes)


__all__ = ["Rule"]

"""Scan context construction, safe filesystem traversal, and six-tier filtering."""

from __future__ import annotations

import errno
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from code_health.core.config import BUILTIN_CHECKS, Config
from code_health.core.errors import ExecutionError
from code_health.paths.git import git_ignored_set
from code_health.paths.ignore import (
    dir_ignored_by_pathspec,
    matches_patterns,
    pathspec_ignored_set,
)
from code_health.preflight import GitEnvironment, detect_git_environment


@dataclass(frozen=True, slots=True)
class ScannedEntry:
    """One discovered filesystem entry with logical relative path metadata."""

    rel: str
    is_special: bool
    is_broken: bool
    via_dir_symlink: bool


@dataclass(frozen=True, slots=True)
class _WalkState:
    """Traversal state passed along recursive directory scans."""

    root: Path
    ancestors: frozenset[tuple[int, int]]
    crossed_outside: bool
    in_git: bool
    via_dir_symlink: bool
    has_includes: bool
    common_excludes: tuple[str, ...]
    ignore_mode: str


@dataclass(slots=True)
class ScanContext:
    """Shared filesystem view and per-check file selection for a scan."""

    repo: Path
    config: Config
    git_env: GitEnvironment
    _entries: tuple[ScannedEntry, ...]
    _git_ignored: frozenset[str]
    _cache: dict[str, list[str]] = field(default_factory=dict)

    def files_for(self, check_name: str) -> list[str]:
        """Return sorted logical paths selected for one built-in or custom check."""
        cached = self._cache.get(check_name)
        if cached is not None:
            return list(cached)

        check_rules = _rules_for(self.config, check_name)
        common_rules = (self.config.common.includes, self.config.common.excludes)
        selected: list[str] = []
        for entry in self._entries:
            if not _is_selected(entry, check_rules, common_rules, self._git_ignored):
                continue
            if entry.is_broken:
                raise ExecutionError(f"broken symlink selected: {entry.rel}")
            selected.append(entry.rel)

        ordered = sorted(dict.fromkeys(selected))
        self._cache[check_name] = ordered
        return list(ordered)

    def read_text(self, rel: str) -> str:
        """Read UTF-8 text from a selected relative path, raising ExecutionError."""
        target = self.repo / rel
        try:
            return target.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            raise ExecutionError(f"{rel}: {error}") from error


def _rules_for(config: Config, check_name: str) -> tuple[list[str], list[str]]:
    """Return (includes, excludes) configured for a check."""
    if check_name in config.custom_checks:
        custom = config.custom_checks[check_name]
        return custom.includes, custom.excludes
    section = getattr(config, check_name.replace("-", "_"))
    return section.includes, section.excludes


def _has_any_includes(config: Config) -> bool:
    """Return whether common or any check declares explicit include patterns."""
    if config.common.includes:
        return True
    for name in BUILTIN_CHECKS:
        if getattr(config, name.replace("-", "_")).includes:
            return True
    return any(custom.includes for custom in config.custom_checks.values())


def _is_selected(
    entry: ScannedEntry,
    check_rules: tuple[list[str], list[str]],
    common_rules: tuple[list[str], list[str]],
    git_ignored: frozenset[str],
) -> bool:
    """Evaluate the six-tier filter precedence for one candidate entry."""
    check_inc, check_exc = check_rules
    common_inc, common_exc = common_rules
    if check_exc and matches_patterns(entry.rel, check_exc):
        return False
    if check_inc:
        return matches_patterns(entry.rel, check_inc)
    if common_exc and matches_patterns(entry.rel, common_exc):
        return False
    if common_inc:
        return matches_patterns(entry.rel, common_inc)
    if entry.is_special:
        return False
    return entry.rel not in git_ignored


def _stat_entry(entry: os.DirEntry[str]) -> tuple[os.stat_result | None, bool]:
    """Stat a directory entry, classifying broken or cyclic symlinks."""
    try:
        return os.stat(entry.path), False
    except FileNotFoundError:
        return None, True
    except OSError as error:
        if error.errno == errno.ELOOP and entry.is_symlink():
            return None, True
        raise ExecutionError(f"{entry.path}: {error}") from error


def _escapes_root(entry: os.DirEntry[str], state: _WalkState) -> bool:
    """Return whether a symlink or any ancestor crossed outside the scan root."""
    if state.crossed_outside:
        return True
    if not entry.is_symlink():
        return False
    try:
        resolved = Path(entry.path).resolve()
    except OSError as error:
        raise ExecutionError(f"{entry.path}: {error}") from error
    return not resolved.is_relative_to(state.root)


def _scan_dir(
    current: Path, rel_dir: str, state: _WalkState, entries: list[ScannedEntry]
) -> None:
    """Recursively collect regular files and broken symlinks with loop protection."""
    try:
        raw_entries = sorted(os.scandir(current), key=lambda item: item.name)
    except OSError as error:
        raise ExecutionError(f"{current}: {error}") from error

    for item in raw_entries:
        rel = f"{rel_dir}/{item.name}" if rel_dir else item.name
        stat_res, is_broken = _stat_entry(item)
        if is_broken:
            entries.append(ScannedEntry(rel, True, True, state.via_dir_symlink))
            continue
        if stat_res is None:
            continue
        outside = _escapes_root(item, state)
        in_git = state.in_git or item.name == ".git"
        special = outside or in_git
        if stat.S_ISDIR(stat_res.st_mode):
            _descend_dir(
                (item, rel, stat_res), (state, outside, in_git, special), entries
            )
        elif stat.S_ISREG(stat_res.st_mode):
            entries.append(ScannedEntry(rel, special, False, state.via_dir_symlink))


def _dir_excluded(rel: str, patterns: tuple[str, ...]) -> bool:
    """Match excludes against a directory path including directory-only globs."""
    if not patterns:
        return False
    return matches_patterns(f"{rel}/", list(patterns)) or matches_patterns(
        rel, list(patterns)
    )


def _descend_dir(
    target: tuple[os.DirEntry[str], str, os.stat_result],
    flags: tuple[_WalkState, bool, bool, bool],
    entries: list[ScannedEntry],
) -> None:
    """Descend unless looping, ignored/excluded, or an unreferenced special dir."""
    item, rel, stat_res = target
    state, outside, in_git, special = flags
    key = (stat_res.st_dev, stat_res.st_ino)
    if key in state.ancestors:
        return
    if item.is_symlink() or outside:
        # Prune ignored/excluded symlinks before descending (git check-ignore
        # cannot handle paths beyond a symlink, so use pathspec semantics).
        if _dir_excluded(rel, state.common_excludes):
            return
        if state.ignore_mode != "disabled" and dir_ignored_by_pathspec(state.root, rel):
            return
    if special and not state.has_includes:
        return
    next_state = _WalkState(
        root=state.root,
        ancestors=state.ancestors | {key},
        crossed_outside=outside,
        in_git=in_git,
        via_dir_symlink=state.via_dir_symlink or item.is_symlink(),
        has_includes=state.has_includes,
        common_excludes=state.common_excludes,
        ignore_mode=state.ignore_mode,
    )
    _scan_dir(Path(item.path), rel, next_state, entries)


def _compute_git_ignored(
    root: Path, git_env: GitEnvironment, entries: list[ScannedEntry]
) -> frozenset[str]:
    """Compute Git-ignored non-special paths according to the detected Git scenario."""
    if git_env.mode == "disabled":
        return frozenset()
    normal = [e.rel for e in entries if not e.is_special and not e.via_dir_symlink]
    via_symlink = [e.rel for e in entries if not e.is_special and e.via_dir_symlink]
    if git_env.mode == "git" and git_env.git_executable:
        ignored = git_ignored_set(root, git_env.git_executable, normal)
        if via_symlink:
            ignored |= pathspec_ignored_set(root, via_symlink)
        return frozenset(ignored)
    return frozenset(pathspec_ignored_set(root, normal + via_symlink))


def load_scan_context(
    repo: Path, config: Config, git_env: GitEnvironment | None = None
) -> ScanContext:
    """Walk the target directory and build the shared ScanContext."""
    root = repo.resolve()
    env = git_env or detect_git_environment(root, no_gitignore=False)
    try:
        root_stat = root.stat()
    except OSError as error:
        raise ExecutionError(f"{root}: {error}") from error

    state = _WalkState(
        root=root,
        ancestors=frozenset({(root_stat.st_dev, root_stat.st_ino)}),
        crossed_outside=False,
        in_git=False,
        via_dir_symlink=False,
        has_includes=_has_any_includes(config),
        common_excludes=tuple(config.common.excludes),
        ignore_mode=env.mode,
    )
    entries: list[ScannedEntry] = []
    _scan_dir(root, "", state, entries)
    git_ignored = _compute_git_ignored(root, env, entries)
    return ScanContext(
        repo=root,
        config=config,
        git_env=env,
        _entries=tuple(entries),
        _git_ignored=git_ignored,
    )

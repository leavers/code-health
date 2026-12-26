"""Gitignore-style pattern matching and pathspec fallback."""

from __future__ import annotations

import os
from pathlib import Path

from pathspec import PathSpec

from code_health.core.errors import GitError


def matches_patterns(path: str, patterns: list[str]) -> bool:
    """Return whether a gitignore-style pattern list selects a logical path."""
    if not patterns:
        return False
    spec = PathSpec.from_lines("gitignore", patterns)
    return spec.match_file(path)


def _read_spec(path: Path) -> PathSpec | None:
    """Read one ignore file into a PathSpec, raising GitError if unreadable."""
    if not os.path.lexists(path) or path.is_dir():
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as error:
        raise GitError(f"{path}: {error}") from error
    return PathSpec.from_lines("gitignore", lines)


def _global_ignore_path() -> Path:
    """Locate the standard user-level gitignore file."""
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "git" / "ignore"


def _ancestor_dirs(rel: str) -> list[str]:
    """Return relative directory prefixes from root down to the file's parent."""
    parts = rel.split("/")[:-1]
    dirs = [""]
    for index in range(1, len(parts) + 1):
        dirs.append("/".join(parts[:index]))
    return dirs


def _info_exclude_path(root: Path) -> Path:
    """Locate info/exclude in the git common dir (works inside linked worktrees)."""
    dot_git = root / ".git"
    git_dir = dot_git
    if dot_git.is_file():
        try:
            line = dot_git.read_text(encoding="utf-8").splitlines()[0].strip()
        except OSError, IndexError:
            return dot_git / "info" / "exclude"
        if line.startswith("gitdir:"):
            candidate = Path(line.split(":", 1)[1].strip())
            git_dir = (
                candidate if candidate.is_absolute() else (root / candidate).resolve()
            )
        commondir_file = git_dir / "commondir"
        if commondir_file.is_file():
            try:
                common_rel = commondir_file.read_text(encoding="utf-8").strip()
                git_dir = (git_dir / common_rel).resolve()
            except OSError:
                pass
    return git_dir / "info" / "exclude"


def dir_ignored_by_pathspec(root: Path, rel: str) -> bool:
    """Check whether a directory path matches gitignore-style rules.

    Uses trailing-slash form so directory-only rules match, and never loads
    a .gitignore from inside `rel` itself.
    """
    target = rel.rstrip("/") + "/"
    global_spec = _read_spec(_global_ignore_path())
    info_spec = _read_spec(_info_exclude_path(root))
    dir_specs = _load_dir_specs(root, [rel.rstrip("/")])

    state = _apply_spec(global_spec, target, False)
    state = _apply_spec(info_spec, target, state)
    for dir_rel in _ancestor_dirs(rel.rstrip("/")):
        sub_rel = target[len(dir_rel) + 1 :] if dir_rel else target
        state = _apply_spec(dir_specs[dir_rel], sub_rel, state)
    return state


def _apply_spec(spec: PathSpec | None, target: str, current: bool) -> bool:
    """Apply a single PathSpec result when it matches or negates target."""
    if spec is None:
        return current
    result = spec.check_file(target)
    if result.include is None:
        return current
    return result.include


def _load_dir_specs(root: Path, paths: list[str]) -> dict[str, PathSpec | None]:
    """Load and cache .gitignore specs for every ancestor directory of paths."""
    specs: dict[str, PathSpec | None] = {}
    for rel in paths:
        for dir_rel in _ancestor_dirs(rel):
            if dir_rel in specs:
                continue
            gi_path = (
                (root / dir_rel / ".gitignore") if dir_rel else (root / ".gitignore")
            )
            specs[dir_rel] = _read_spec(gi_path)
    return specs


def pathspec_ignored_set(root: Path, paths: list[str]) -> set[str]:
    """Return paths ignored by global ignore, info/exclude, and nested .gitignore."""
    if not paths:
        return set()
    global_spec = _read_spec(_global_ignore_path())
    info_spec = _read_spec(_info_exclude_path(root))
    dir_specs = _load_dir_specs(root, paths)

    ignored: set[str] = set()
    for rel in paths:
        state = _apply_spec(global_spec, rel, False)
        state = _apply_spec(info_spec, rel, state)
        for dir_rel in _ancestor_dirs(rel):
            sub_rel = rel[len(dir_rel) + 1 :] if dir_rel else rel
            state = _apply_spec(dir_specs[dir_rel], sub_rel, state)
        if state:
            ignored.add(rel)
    return ignored

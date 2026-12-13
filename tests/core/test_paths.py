"""Tests for path segments, ignore matching, and git check-ignore."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_health.core.errors import GitError
from code_health.paths.git import git_ignored_set
from code_health.paths.ignore import matches_patterns, pathspec_ignored_set
from code_health.paths.segments import normalize_segments


def test_normalize_segments() -> None:
    assert normalize_segments("docs/./guide/../arch.md") == "docs/arch.md"
    assert normalize_segments("../outside.md") == "outside.md"


def test_matches_patterns_supports_globs_and_negation() -> None:
    patterns = ["src/**/*.py", "!src/generated/**"]
    assert matches_patterns("src/app.py", patterns) is True
    assert matches_patterns("src/sub/mod.py", patterns) is True
    assert matches_patterns("src/generated/x.py", patterns) is False


def test_git_ignored_set_ignores_tracked_files_and_info_exclude(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
    (tmp_path / ".git" / "info" / "exclude").write_text(
        "secret/*.txt\n", encoding="utf-8"
    )
    (tmp_path / "tracked.ignored").write_text("x\n", encoding="utf-8")
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "token.txt").write_text("x\n", encoding="utf-8")
    (tmp_path / "keep.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "-f", "tracked.ignored", "keep.py"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    ignored = git_ignored_set(
        tmp_path,
        "git",
        ["tracked.ignored", "secret/token.txt", "keep.py"],
    )
    assert ignored == {"tracked.ignored", "secret/token.txt"}


def test_pathspec_fallback_reads_nested_gitignore_and_global(
    tmp_path: Path, monkeypatch
) -> None:
    global_ignore = tmp_path / "global_ignore"
    global_ignore.write_text("*.tmp\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    xdg_git = tmp_path / "xdg" / "git"
    xdg_git.mkdir(parents=True)
    (xdg_git / "ignore").write_text("*.bak\n", encoding="utf-8")

    proj = tmp_path / "proj"
    (proj / "sub").mkdir(parents=True)
    (proj / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (proj / "sub" / ".gitignore").write_text("/only_here.txt\n", encoding="utf-8")

    ignored = pathspec_ignored_set(
        proj,
        ["a.log", "a.bak", "sub/only_here.txt", "sub/nested/only_here.txt", "ok.py"],
    )
    assert ignored == {"a.log", "a.bak", "sub/only_here.txt"}


def test_unreadable_gitignore_raises_git_error(tmp_path: Path) -> None:
    gitignore = tmp_path / ".gitignore"
    gitignore.write_text("*.log\n", encoding="utf-8")
    gitignore.chmod(0)
    try:
        with pytest.raises(GitError):
            pathspec_ignored_set(tmp_path, ["a.log"])
    finally:
        gitignore.chmod(0o644)


def test_git_ignored_set_raises_git_error_on_unreadable_gitignore(
    tmp_path: Path,
) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    gitignore = tmp_path / ".gitignore"
    gitignore.write_text("*.log\n", encoding="utf-8")
    gitignore.chmod(0)
    try:
        with pytest.raises(GitError):
            git_ignored_set(tmp_path, "git", ["a.log"])
    finally:
        gitignore.chmod(0o644)

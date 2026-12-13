"""Tests for ScanContext six-tier filtering, symlinks, and Git scenarios."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_health.core.config import parse_config
from code_health.core.context import load_scan_context
from code_health.core.errors import ExecutionError
from code_health.preflight import detect_git_environment


def test_six_tier_precedence_conflicts(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / ".gitignore").write_text("*.gen.py\n", encoding="utf-8")
    (tmp_path / "a.gen.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "b.gen.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "keep.py").write_text("x = 3\n", encoding="utf-8")

    config = parse_config(
        {
            "common": {
                "includes": ["a.gen.py", "b.gen.py", "keep.py"],
                "excludes": ["a.gen.py"],
            },
            "readability": {
                "includes": ["a.gen.py", "keep.py"],
                "excludes": ["keep.py"],
            },
        }
    )
    git_env = detect_git_environment(tmp_path, no_gitignore=False)
    ctx = load_scan_context(tmp_path, config, git_env)

    # readability: per-check excludes (keep.py) > per-check includes (a.gen.py)
    assert ctx.files_for("readability") == ["a.gen.py"]
    # duplication: common excludes > common includes > gitignore
    assert ctx.files_for("duplication") == ["b.gen.py", "keep.py"]


def test_no_gitignore_includes_gitignored_files(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    (tmp_path / "ignored.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "ok.py").write_text("x = 2\n", encoding="utf-8")

    config = parse_config({})
    git_env = detect_git_environment(tmp_path, no_gitignore=True)
    ctx = load_scan_context(tmp_path, config, git_env)

    assert "ignored.py" in ctx.files_for("readability")


def test_special_paths_symlinks_loops_and_broken_links(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ext.py").write_text("x = 1\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "src").mkdir()
    (repo / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "ext_link").symlink_to(outside, target_is_directory=True)
    (repo / "src" / "loop").symlink_to(repo / "src", target_is_directory=True)
    (repo / "broken.py").symlink_to(repo / "missing.py")

    # Default config skips .git/, cross-root symlink, and broken symlink
    default_ctx = load_scan_context(
        repo, parse_config({}), detect_git_environment(repo, no_gitignore=False)
    )
    assert default_ctx.files_for("readability") == ["src/main.py"]

    # Explicit includes can bring in .git/ files and cross-root symlinks
    incl_cfg = parse_config(
        {"readability": {"includes": [".git/HEAD", "ext_link/ext.py", "src/main.py"]}}
    )
    incl_ctx = load_scan_context(
        repo, incl_cfg, detect_git_environment(repo, no_gitignore=False)
    )
    assert incl_ctx.files_for("readability") == [
        ".git/HEAD",
        "ext_link/ext.py",
        "src/main.py",
    ]

    # Explicitly selecting broken symlink raises ExecutionError (exit 4)
    broken_cfg = parse_config({"readability": {"includes": ["broken.py"]}})
    broken_ctx = load_scan_context(
        repo, broken_cfg, detect_git_environment(repo, no_gitignore=False)
    )
    with pytest.raises(ExecutionError, match="broken"):
        broken_ctx.files_for("readability")


def test_unreadable_selected_file_raises_execution_error(tmp_path: Path) -> None:
    secret = tmp_path / "secret.py"
    secret.write_text("x = 1\n", encoding="utf-8")
    secret.chmod(0)
    try:
        ctx = load_scan_context(
            tmp_path,
            parse_config({}),
            detect_git_environment(tmp_path, no_gitignore=True),
        )
        with pytest.raises(ExecutionError):
            ctx.read_text("secret.py")
    finally:
        secret.chmod(0o644)


def test_in_root_dir_symlink_and_git_missing_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "real" / "skip.ignored").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "alias").symlink_to(tmp_path / "real", target_is_directory=True)

    git_ctx = load_scan_context(
        tmp_path,
        parse_config({}),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert git_ctx.files_for("readability") == [
        ".gitignore",
        "alias/ok.py",
        "real/ok.py",
    ]

    monkeypatch.setattr("code_health.preflight.shutil.which", lambda _name: None)
    missing_env = detect_git_environment(tmp_path, no_gitignore=False)
    assert missing_env.mode == "git-missing"
    missing_ctx = load_scan_context(tmp_path, parse_config({}), missing_env)
    assert missing_ctx.files_for("readability") == [
        ".gitignore",
        "alias/ok.py",
        "real/ok.py",
    ]

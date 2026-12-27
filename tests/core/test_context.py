"""Tests for ScanContext six-tier filtering, symlinks, and Git scenarios."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from pathspec import PathSpec

from code_health.core.config import parse_config
from code_health.core.context import load_scan_context
from code_health.core.errors import ExecutionError
from code_health.paths.reach import (
    negated_spec_reaches,
    pattern_reaches_dir,
    spec_reaches_sub,
)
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


@pytest.mark.parametrize("ignore_kind", ["gitignore-name", "gitignore-dir", "excludes"])
def test_ignored_external_dir_symlink_pruned_before_descent(
    tmp_path: Path, monkeypatch, ignore_kind: str
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ext.py").write_text("x = 1\n", encoding="utf-8")

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "flatpak").mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "src" / "main.py").write_text("x = 2\n", encoding="utf-8")
    target = repo / "flatpak" / ".flatpak-builder"
    target.symlink_to(outside, target_is_directory=True)

    data: dict[str, object] = {"parameter-sanity": {"includes": ["src/**/*.py"]}}
    if ignore_kind == "gitignore-name":
        (repo / ".gitignore").write_text(".flatpak-builder\n", encoding="utf-8")
    elif ignore_kind == "gitignore-dir":
        (repo / ".gitignore").write_text(
            "flatpak/.flatpak-builder/\n", encoding="utf-8"
        )
    else:
        data["common"] = {"excludes": ["flatpak/.flatpak-builder/"]}

    real_scandir = os.scandir

    def guarded_scandir(path: os.PathLike[str] | str = "."):
        if Path(path).name == ".flatpak-builder":
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", guarded_scandir)
    ctx = load_scan_context(
        repo, parse_config(data), detect_git_environment(repo, no_gitignore=False)
    )
    assert ctx.files_for("parameter-sanity") == ["src/main.py"]
    expected_readability = (
        ["src/main.py"]
        if ignore_kind == "excludes"
        else [
            ".gitignore",
            "src/main.py",
        ]
    )
    assert ctx.files_for("readability") == expected_readability


def test_symlink_paths_use_logical_location_and_excludes(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "real" / "top.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "real" / "sub" / "deep.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "alias").symlink_to(tmp_path / "real", target_is_directory=True)
    (tmp_path / "alias_skip").symlink_to(tmp_path / "real", target_is_directory=True)
    (tmp_path / ".gitignore").write_text("real/sub/\nalias_skip/\n", encoding="utf-8")

    ctx = load_scan_context(
        tmp_path,
        parse_config({"readability": {"includes": ["**/*.py"]}}),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    no_inc_ctx = load_scan_context(
        tmp_path, parse_config({}), detect_git_environment(tmp_path, no_gitignore=False)
    )
    assert no_inc_ctx.files_for("readability") == [
        ".gitignore",
        "alias/sub/deep.py",
        "alias/top.py",
        "real/top.py",
    ]

    excl_ctx = load_scan_context(
        tmp_path,
        parse_config({"common": {"excludes": ["alias/sub/"]}}),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert excl_ctx.files_for("readability") == [
        ".gitignore",
        "alias/top.py",
        "real/top.py",
    ]
    assert ctx.files_for("readability") == [
        "alias/sub/deep.py",
        "alias/top.py",
        "real/sub/deep.py",
        "real/top.py",
    ]


def test_symlink_loops_terminate(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "keep.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "a" / "loop").symlink_to("..", target_is_directory=True)
    (tmp_path / "self").symlink_to("self")

    ctx = load_scan_context(
        tmp_path,
        parse_config({"readability": {"includes": ["**/*.py"]}}),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert ctx.files_for("readability") == ["a/keep.py"]


def test_file_symlink_and_non_ignored_external_symlink_scanned(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ext.py").write_text("v = 1\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "lib").mkdir()
    (repo / "lib" / "base.py").write_text("y = 2\n", encoding="utf-8")
    (repo / "link.py").symlink_to(repo / "lib" / "base.py")
    (repo / "ext_link").symlink_to(outside, target_is_directory=True)

    ctx = load_scan_context(
        repo,
        parse_config({"readability": {"includes": ["ext_link/**/*.py"]}}),
        detect_git_environment(repo, no_gitignore=False),
    )
    assert ctx.files_for("readability") == ["ext_link/ext.py"]

    link_only = load_scan_context(
        repo,
        parse_config({"readability": {"includes": ["link.py"]}}),
        detect_git_environment(repo, no_gitignore=False),
    )
    assert link_only.files_for("readability") == ["link.py"]
    assert link_only.read_text("link.py") == "y = 2\n"


def test_external_symlink_not_followed_when_includes_target_other_dirs(
    tmp_path: Path, monkeypatch
) -> None:
    outside = tmp_path / "outside"
    (outside / "proc" / "1").mkdir(parents=True)
    outside_root = tmp_path / "fake_root"
    (outside_root / ".snapshots").mkdir(parents=True)
    (outside / "proc" / "1" / "cwd").symlink_to(outside_root, target_is_directory=True)

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "main.zig").write_text("const x = 1;\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / ".meerkat").mkdir()
    (repo / ".meerkat" / "rules").symlink_to(outside, target_is_directory=True)

    real_scandir = os.scandir

    def guarded_scandir(path: os.PathLike[str] | str = "."):
        if ".snapshots" in Path(path).parts:
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", guarded_scandir)
    cfg = parse_config({"parameter-sanity": {"includes": ["src/**/*.zig"]}})
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    assert ctx.files_for("parameter-sanity") == ["src/main.zig"]


def test_worktree_info_exclude_prunes_external_symlink(
    tmp_path: Path, monkeypatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data.txt").write_text("x\n", encoding="utf-8")

    main_repo = tmp_path / "main"
    main_repo.mkdir()
    subprocess.run(["git", "init"], cwd=main_repo, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "commit",
            "--allow-empty",
            "-m",
            "init",
        ],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )
    worktree = tmp_path / "wt"
    subprocess.run(
        ["git", "worktree", "add", str(worktree), "-b", "wt-branch"],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )
    (worktree / ".meerkat").mkdir()
    (worktree / ".meerkat" / "rules").symlink_to(outside, target_is_directory=True)
    (main_repo / ".git" / "info" / "exclude").write_text(
        "/.meerkat/\n", encoding="utf-8"
    )

    real_scandir = os.scandir

    def guarded_scandir(path: os.PathLike[str] | str = "."):
        if Path(path) == outside:
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", guarded_scandir)
    ctx = load_scan_context(
        worktree, parse_config({}), detect_git_environment(worktree, no_gitignore=False)
    )
    assert ".meerkat/rules/data.txt" not in ctx.files_for("readability")


def test_nested_only_config_preserves_root_default_common_excludes(
    tmp_path: Path,
) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "node_modules" / "vendor").mkdir(parents=True)
    (tmp_path / "node_modules" / "vendor" / "index.py").write_text(
        "x = 1\n", encoding="utf-8"
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        "[dependency-direction.python]\npackage-cycles = true\n", encoding="utf-8"
    )
    from code_health.core.config import load_config

    config = load_config(tmp_path)
    ctx = load_scan_context(
        tmp_path, config, detect_git_environment(tmp_path, no_gitignore=False)
    )
    assert ctx.files_for("readability") == ["src/app.py"]
    assert ctx.files_for("dependency-direction") == ["src/app.py"]


def test_custom_check_named_common_rejected_in_config(tmp_path: Path) -> None:
    import pytest

    from code_health.core.errors import ConfigError

    (tmp_path / ".code-health.toml").write_text(
        '[custom-checks.common]\ncommand = ["true"]\n', encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="common"):
        from code_health.core.config import load_config

        load_config(tmp_path)


def test_root_common_without_excludes_keeps_defaults_and_empty_list_disables(
    tmp_path: Path,
) -> None:
    from code_health.core.config import load_config

    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "vendor.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")

    (tmp_path / ".code-health.toml").write_text(
        '[common]\nincludes = ["**/*.py"]\n', encoding="utf-8"
    )
    ctx = load_scan_context(
        tmp_path,
        load_config(tmp_path),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert ctx.files_for("dependency-direction") == ["src/app.py"]

    (tmp_path / ".code-health.toml").write_text(
        '[common]\nincludes = ["**/*.py"]\nexcludes = []\n', encoding="utf-8"
    )
    ctx = load_scan_context(
        tmp_path,
        load_config(tmp_path),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert ctx.files_for("dependency-direction") == [
        "node_modules/vendor.py",
        "src/app.py",
    ]


def _assert_external_symlink_not_descended(
    repo: Path, monkeypatch: pytest.MonkeyPatch, link_rel: str
) -> list[str]:
    real_scandir = os.scandir
    forbidden = repo / link_rel

    def guarded_scandir(path: os.PathLike[str] | str = "."):
        # Compare logical path (without resolving symlinks) as recursion uses it.
        if Path(path) == forbidden:
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", guarded_scandir)
    from code_health.core.config import load_config

    cfg = load_config(repo)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    return ctx.files_for("dependency-direction")


@pytest.mark.parametrize("pattern", ["/[ab]/main.py", "a/main.py", "a/**/*.py"])
def test_nested_wildcard_include_does_not_traverse_unrelated_external_symlink(
    tmp_path: Path, monkeypatch, pattern: str
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "unreadable").mkdir()

    repo = tmp_path / "repo"
    (repo / "sub" / "a").mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "sub" / "a" / "main.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "sub" / "external").symlink_to(outside, target_is_directory=True)
    (repo / "sub" / ".code-health.toml").write_text(
        f'[dependency-direction]\nincludes = ["{pattern}"]\n',
        encoding="utf-8",
    )

    assert _assert_external_symlink_not_descended(
        repo, monkeypatch, "sub/external"
    ) == ["sub/a/main.py"]


def _repo_with_external_symlink(tmp_path: Path) -> tuple[Path, Path]:
    """Create a git repo with `sub/a/external` symlinked to outside `tmp_path`."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sub.py").write_text("y = 1\n", encoding="utf-8")
    (outside / "keep.zig").write_text("pub const x = 1;\n", encoding="utf-8")

    repo = tmp_path / "repo"
    (repo / "sub" / "a").mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "sub" / "a" / "main.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "sub" / "a" / "external").symlink_to(outside, target_is_directory=True)
    return repo, outside


@pytest.mark.parametrize("nested_target", ["common", "dependency-direction"])
def test_nested_excludes_prune_external_symlink_under_wildcard_includes(
    tmp_path: Path, monkeypatch, nested_target: str
) -> None:
    repo, _outside = _repo_with_external_symlink(tmp_path)

    # R7 P1-01 exact reproduction: `a/**/*.py` include root is `sub/a` so
    # `_include_touches_dir("sub/a/external", ("sub/a",))` is True; only
    # `_dir_excluded_for_all` prevents descending into `sub/a/external`.
    (repo / ".code-health.toml").write_text(
        '[common]\nincludes = ["sub/a/main.py"]\n', encoding="utf-8"
    )
    (repo / "sub" / ".code-health.toml").write_text(
        f"[{nested_target}]\n"
        + (
            'excludes = ["a/external/"]\n'
            if nested_target == "common"
            else 'includes = ["a/**/*.py"]\nexcludes = ["a/external/"]\n'
        ),
        encoding="utf-8",
    )

    assert _assert_external_symlink_not_descended(
        repo, monkeypatch, "sub/a/external"
    ) == ["sub/a/main.py"]


@pytest.mark.parametrize(
    "include_pattern",
    ["a/external/sub.py", "a/external/keep.zig", "a/external/**/*.zig"],
)
def test_special_symlink_include_overrides_common_excludes_without_pruning(
    tmp_path: Path, include_pattern: str
) -> None:
    repo, _outside = _repo_with_external_symlink(tmp_path)

    (repo / ".code-health.toml").write_text(
        '[common]\nincludes = ["sub/a/**/*.py"]\n', encoding="utf-8"
    )
    (repo / "sub" / ".code-health.toml").write_text(
        "[common]\n"
        'excludes = ["a/external/"]\n'
        f'[dependency-direction]\nincludes = ["{include_pattern}"]\n',
        encoding="utf-8",
    )

    from code_health.core.config import load_config

    cfg = load_config(repo)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    expected = {
        "a/external/sub.py": ["sub/a/external/sub.py"],
        "a/external/keep.zig": ["sub/a/external/keep.zig"],
        "a/external/**/*.zig": ["sub/a/external/keep.zig"],
    }[include_pattern]
    assert ctx.files_for("dependency-direction") == expected


def test_special_symlink_reinclude_file_under_excluded_dir_not_pruned(
    tmp_path: Path,
) -> None:
    repo, _outside = _repo_with_external_symlink(tmp_path)

    # common.includes reaches sub/a/external and common.excludes has `!` re-include.
    (repo / ".code-health.toml").write_text(
        '[common]\nincludes = ["sub/a/**/*.py"]\n', encoding="utf-8"
    )
    (repo / "sub" / ".code-health.toml").write_text(
        '[common]\nexcludes = ["a/external/", "!a/external/sub.py"]\n',
        encoding="utf-8",
    )

    from code_health.core.config import load_config

    cfg = load_config(repo)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    assert "sub/a/external/sub.py" in ctx.files_for("dependency-direction")


def test_nested_anchored_include_reaches_descendant_via_leading_slash(
    tmp_path: Path,
) -> None:
    """P1-01: `/a/**/*.py` in sub layer must not become `sub//a/**` when pruning."""
    repo, _outside = _repo_with_external_symlink(tmp_path)
    (repo / ".code-health.toml").write_text(
        '[common]\nincludes = ["sub/a/main.py"]\n', encoding="utf-8"
    )
    (repo / "sub" / ".code-health.toml").write_text(
        '[dependency-direction]\nincludes = ["/a/**/*.py"]\n', encoding="utf-8"
    )
    from code_health.core.config import load_config

    cfg = load_config(repo)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    assert ctx.files_for("dependency-direction") == [
        "sub/a/external/sub.py",
        "sub/a/main.py",
    ]


def test_sibling_config_common_includes_do_not_prune_internal_symlink(
    tmp_path: Path,
) -> None:
    """P1-02: `sub/.code-health.toml` common.includes must not prune `alias` at root."""
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "alias").symlink_to(tmp_path / "real", target_is_directory=True)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        '[common]\nincludes = ["a/**/*.py"]\n', encoding="utf-8"
    )
    from code_health.core.config import load_config

    cfg = load_config(tmp_path)
    ctx = load_scan_context(
        tmp_path, cfg, detect_git_environment(tmp_path, no_gitignore=False)
    )
    assert ctx.files_for("dependency-direction") == ["alias/ok.py", "real/ok.py"]


def test_root_only_negated_common_includes_do_not_prune_internal_symlink(
    tmp_path: Path,
) -> None:
    """P1-02b: `[common] includes = ["!legacy/**"]` has no positive includes."""
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "alias").symlink_to(tmp_path / "real", target_is_directory=True)
    (tmp_path / ".code-health.toml").write_text(
        '[common]\nincludes = ["!legacy/**"]\n', encoding="utf-8"
    )
    from code_health.core.config import load_config

    cfg = load_config(tmp_path)
    ctx = load_scan_context(
        tmp_path, cfg, detect_git_environment(tmp_path, no_gitignore=False)
    )
    assert ctx.files_for("dependency-direction") == ["alias/ok.py", "real/ok.py"]


def test_unrelated_negated_exclude_still_prunes_excluded_external_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-03: `!sub/a/keep.py` cannot re-include anything inside `sub/a/external`."""
    repo, _outside = _repo_with_external_symlink(tmp_path)
    (repo / ".code-health.toml").write_text(
        '[common]\nincludes = ["sub/a/**/*.py"]\n'
        'excludes = ["sub/a/external/", "!sub/a/keep.py"]\n',
        encoding="utf-8",
    )
    assert _assert_external_symlink_not_descended(
        repo, monkeypatch, "sub/a/external"
    ) == ["sub/a/main.py"]


@pytest.mark.parametrize(
    "include_list",
    [
        '["sub/a/*.py"]',
        '["sub/a/*"]',
        '["sub/a/*.py", "!sub/a/external/**"]',
        '["sub/a/**/*.py", "!sub/a/external/**"]',
    ],
)
def test_nonrecursive_includes_do_not_descend_excluded_external_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, include_list: str
) -> None:
    """Includes that cannot select files inside `external` still prune it."""
    repo, _outside = _repo_with_external_symlink(tmp_path)
    (repo / ".code-health.toml").write_text(
        '[common]\nexcludes = ["sub/a/external/"]\n'
        f"[dependency-direction]\nincludes = {include_list}\n",
        encoding="utf-8",
    )
    assert _assert_external_symlink_not_descended(
        repo, monkeypatch, "sub/a/external"
    ) == ["sub/a/main.py"]


@pytest.mark.parametrize(
    ("include_pattern", "selected_file"),
    [
        ("sub/a/external/[!x]ervice.py", "service.py"),
        ("sub/a/[^x]xternal/*.py", "sub.py"),
    ],
)
def test_character_class_include_does_not_prune_matching_external_symlink(
    tmp_path: Path, include_pattern: str, selected_file: str
) -> None:
    """`[!x]` and `[^x]` classes follow gitignore rules without false pruning."""
    from code_health.core.config import load_config

    repo, outside = _repo_with_external_symlink(tmp_path)
    if selected_file == "service.py":
        (outside / "service.py").write_text("y = 2\n", encoding="utf-8")
    (repo / ".code-health.toml").write_text(
        f'[common]\nincludes = ["{include_pattern}"]\n', encoding="utf-8"
    )
    cfg = load_config(repo)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    assert ctx.files_for("dependency-direction") == [f"sub/a/external/{selected_file}"]


def test_mixed_positive_and_negated_includes_do_not_keep_excluded_symlink_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `!` negated include rule is never positive reachability evidence."""
    repo, _outside = _repo_with_external_symlink(tmp_path)
    (repo / ".code-health.toml").write_text(
        '[common]\nexcludes = ["sub/a/external/"]\n'
        "[dependency-direction]\n"
        'includes = ["sub/a/*.py", "!sub/a/external/**"]\n',
        encoding="utf-8",
    )
    assert _assert_external_symlink_not_descended(
        repo, monkeypatch, "sub/a/external"
    ) == ["sub/a/main.py"]


def test_trailing_star_exclude_does_not_prune_descendants_inside_external_symlink(
    tmp_path: Path,
) -> None:
    """`excludes=["sub/a/*"]` excludes `sub/a/external` entry, not `external/sub.py`."""
    from code_health.core.config import load_config

    repo, outside = _repo_with_external_symlink(tmp_path)
    (repo / ".code-health.toml").write_text(
        '[common]\nincludes = ["sub/a/external/**/*.py"]\nexcludes = ["sub/a/*"]\n',
        encoding="utf-8",
    )
    cfg = load_config(repo)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    assert ctx.files_for("dependency-direction") == ["sub/a/external/sub.py"]


def test_root_slash_include_reaches_internal_symlink_descendants(
    tmp_path: Path,
) -> None:
    """`includes = ["/"]` matches everything, including internal symlinks."""
    from code_health.core.config import load_config

    repo = tmp_path / "repo"
    (repo / "real").mkdir(parents=True)
    (repo / "real" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "alias").symlink_to(repo / "real", target_is_directory=True)
    (repo / ".code-health.toml").write_text(
        '[common]\nincludes = ["/"]\n', encoding="utf-8"
    )
    cfg = load_config(repo)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    selected = ctx.files_for("dependency-direction")
    assert "real/ok.py" in selected
    assert "alias/ok.py" in selected


def test_negated_spec_reaches_strips_exactly_one_bang() -> None:
    """`!!sub/a/!external/sub.py` targets literal `!sub`, not `sub`."""
    spec = PathSpec.from_lines("gitignore", ["!!sub/a/!external/sub.py"])
    assert negated_spec_reaches(spec, "!sub/a/!external") is True
    assert negated_spec_reaches(spec, "sub/a/external") is False


@pytest.mark.parametrize(
    ("pattern", "rel", "expected"),
    [
        ("sub/a/*", "sub/a", True),
        ("sub/a/*", "sub/a/external", False),
        ("sub/a/*.py", "sub/a/external", False),
        ("sub/a/*.py", "sub/a", True),
        ("sub/a/foo", "sub/a/foo", True),
        ("sub/a/foo.py", "sub/a/foo.py", True),
        ("sub/a/", "sub/a", True),
        ("/", "any/deep/dir", True),
        ("*", "any/deep/dir", True),
        ("**/foo.py", "deep/nested", True),
    ],
)
def test_pattern_reaches_dir_trailing_segment_semantics(
    pattern: str, rel: str, expected: bool
) -> None:
    assert pattern_reaches_dir(pattern, rel) is expected


@pytest.mark.parametrize(
    ("patterns", "sub_rel", "expected"),
    [
        (["sub/a/**/*.py", "!sub/a/external/**"], "sub/a/external", False),
        (
            ["sub/a/**/*.py", "!sub/a/external/**", "sub/a/external/keep.py"],
            "sub/a/external",
            True,
        ),
        # Partial negation `!sub/a/external/*.py` does not cover deeper files.
        (["sub/a/**/*.py", "!sub/a/external/*.py"], "sub/a/external", True),
        (["sub/a/**/*.py", "!sub/a/*"], "sub/a/external", True),
    ],
)
def test_spec_reaches_sub_ordered_negations(
    patterns: list[str], sub_rel: str, expected: bool
) -> None:
    assert (
        spec_reaches_sub(PathSpec.from_lines("gitignore", patterns), sub_rel)
        is expected
    )


@pytest.mark.parametrize(
    "pattern",
    [
        "*.py",
        "**/*.py",
        "sub/**/*.py",
        "sub/a/*.py",
        "sub/a/[ab].py",
        "sub/a/[!x].py",
        "sub/a/[^x]ervice.py",
        "sub/a/f?.py",
        "sub/**/x/*.py",
        "sub/a/b.txt",
        "sub/a/b.txt/",
    ],
)
def test_differential_never_prune_matching_descendant(pattern: str) -> None:
    """If pathspec matches some descendant `rel + suffix`, reach must be True."""
    ps = PathSpec.from_lines("gitignore", [pattern])
    for rel in ["sub/a", "sub/a/b", "sub/a/b.txt", "other", "sub"]:
        for suffix in ["x.py", "b.txt", "b.txt/inner", "inner/x.py", "b"]:
            candidate = f"{rel}/{suffix}"
            if ps.match_file(candidate):
                assert pattern_reaches_dir(pattern, rel) is True, (
                    pattern,
                    rel,
                    candidate,
                )


@pytest.mark.parametrize(
    ("toml", "expected_dep", "expected_readability"),
    [
        pytest.param(
            '[common]\nincludes = ["sub/a/external/**/*.py"]\n'
            "[readability]\n"
            'includes = ["sub/a/main.py", "!sub/a/external/**"]\n'
            "[dependency-direction.python]\npackage-cycles = true\n",
            ["sub/a/external/sub.py"],
            ["sub/a/main.py"],
            id="other-check-negation-does-not-cancel-common-include",
        ),
        pytest.param(
            '[common]\nincludes = ["sub/a/**/*.py"]\n'
            "[dependency-direction]\n"
            'includes = ["sub/a/**/*.py", "!sub/a/external/**"]\n',
            ["sub/a/main.py"],
            ["sub/a/external/sub.py", "sub/a/main.py"],
            id="check-own-negation-still-prunes-its-selection",
        ),
        pytest.param(
            '[common]\nincludes = ["sub/a/external/**/*.py"]\n'
            'excludes = ["sub/a/*", "*.tmp", "!sub/a/keep.py"]\n',
            ["sub/a/external/sub.py"],
            ["sub/a/external/sub.py"],
            id="dir-only-exclude-plus-unrelated-pattern-keeps-descendants",
        ),
        pytest.param(
            '[common]\nincludes = ["sub/a/external[!x]*.py"]\n',
            ["sub/a/external/sub.py"],
            ["sub/a/external/sub.py"],
            id="negated-charclass-can-match-slash",
        ),
        pytest.param(
            '[common]\nincludes = ["sub/a/external/**/*.py", "!sub/a/external[!x]"]\n',
            ["sub/a/external/sub.py"],
            ["sub/a/external/sub.py"],
            id="charclass-negation-does-not-cover-subtree",
        ),
    ],
)
def test_files_for_keeps_selected_files_in_external_symlink(
    tmp_path: Path,
    toml: str,
    expected_dep: list[str],
    expected_readability: list[str],
) -> None:
    from code_health.core.config import load_config

    repo, _outside = _repo_with_external_symlink(tmp_path)
    (repo / ".code-health.toml").write_text(toml, encoding="utf-8")
    cfg = load_config(repo)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=True))
    assert ctx.files_for("dependency-direction") == expected_dep
    assert ctx.files_for("readability") == expected_readability


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            (
                '[common]\nincludes = ["/"]\n'
                'excludes = ["sub/a/external/", "!sub/a/*"]\n',
                None,
            ),
            id="partial-exclude-negation-keeps-subtree-excluded",
        ),
        pytest.param(
            (
                '[common]\nincludes = ["/"]\n',
                '[common]\nincludes = ["!a/external/**"]\n',
            ),
            id="child-layer-whole-subtree-negation-cancels-root-slash",
        ),
        pytest.param(
            ('[common]\nincludes = ["/", "!**/"]\n', None),
            id="bang-double-star-slash-cancels-slash-include",
        ),
        pytest.param(
            ('[common]\nincludes = ["*.py", "!**/*.py"]\n', None),
            id="equivalent-regex-negation-cancels-positive",
        ),
    ],
)
def test_unreadable_external_symlink_is_not_descended(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, str | None],
) -> None:
    root_toml, sub_toml = case
    repo, _outside = _repo_with_external_symlink(tmp_path)
    (repo / ".code-health.toml").write_text(root_toml, encoding="utf-8")
    if sub_toml is not None:
        (repo / "sub" / ".code-health.toml").write_text(sub_toml, encoding="utf-8")

    files = _assert_external_symlink_not_descended(repo, monkeypatch, "sub/a/external")
    # None of these configurations can select any file inside sub/a/external,
    # and traversal must never raise PermissionError (exit 4) on it.
    expected_sub_a = ["sub/a/main.py"] if "excludes" in root_toml or sub_toml else []
    assert [p for p in files if p.startswith("sub/a/")] == expected_sub_a


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            (
                '[common]\nincludes = ["/", "!_*"]\n',
                None,
                True,
                True,
            ),
            id="bang-underscore-star-does-not-cover-subtree",
        ),
        pytest.param(
            (
                '[common]\nincludes = ["/", "!sub/a/*_*"]\n',
                None,
                True,
                True,
            ),
            id="wildcard-underscore-negation-does-not-cover-subtree",
        ),
        pytest.param(
            ('[common]\nincludes = ["sub/*/external[!x]*.py"]\n', None, True, True),
            id="wildcard-segment-before-slash-eating-class",
        ),
        pytest.param(
            ('[common]\nincludes = ["external[!x]*/main.py"]\n', None, False, True),
            id="leading-segment-slash-eating-class",
        ),
        pytest.param(
            (
                '[common]\nincludes = ["sub/a/external/*.py"]\n'
                'excludes = ["!sub/a/external/**"]\n',
                None,
                True,
                True,
            ),
            id="negated-exclude-allows-pruning-includes",
        ),
        pytest.param(
            (
                '[common]\nincludes = ["*.py"]\nexcludes = ["**/*.py"]\n',
                None,
                False,
                False,
            ),
            id="equivalent-include-exclude-cancels-and-prunes",
        ),
        pytest.param(
            (
                '[common]\nincludes = ["*.py"]\n'
                'excludes = ["**/*.py", "!sub/a/external/sub.py"]\n',
                None,
                True,
                True,
            ),
            id="negated-exclude-keeps-includes-alive",
        ),
    ],
)
def test_r13_pruning_safety_and_precision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, str | None, bool, bool],
) -> None:
    """Verify (no false prune, prunes correctly where provable) for r13 findings."""
    root_toml, sub_toml, must_select_sub_py, must_descend = case
    repo, outside = _repo_with_external_symlink(tmp_path)
    (repo / ".code-health.toml").write_text(root_toml, encoding="utf-8")
    if sub_toml is not None:
        (repo / "sub" / ".code-health.toml").write_text(sub_toml, encoding="utf-8")

    from code_health.core.config import load_config

    for section in ("common", "dependency-direction"):
        cfg_path = repo / ".code-health.toml"
        cfg_path.write_text(
            root_toml.replace("[common]", f"[{section}]"), encoding="utf-8"
        )
        cfg = load_config(repo)
        ctx = load_scan_context(
            repo, cfg, detect_git_environment(repo, no_gitignore=False)
        )
        selected = ctx.files_for("dependency-direction")
        assert ("sub/a/external/sub.py" in selected) == must_select_sub_py

        if must_descend:
            # Remove guards: load_scan_context must succeed descending normally.
            continue

        files = _assert_external_symlink_not_descended(
            repo, monkeypatch, "sub/a/external"
        )
        assert "sub/a/external/sub.py" not in files


def test_non_symlink_git_dir_pruned_and_config_file_not_selected(
    tmp_path: Path,
) -> None:
    """`.git` dir is pruned before descending when no include targets it."""
    repo = tmp_path / "repo"
    (repo / ".git" / "hooks").mkdir(parents=True)
    (repo / ".git" / "hooks" / "pre-commit").write_text("x", encoding="utf-8")
    (repo / "main.py").write_text("x = 1\n", encoding="utf-8")
    from code_health.core.config import load_config

    cfg = load_config(repo)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=True))
    assert ctx.files_for("dependency-direction") == ["main.py"]
    assert all(not p.startswith(".git/") for p in ctx.all_present_files())

"""Tests for ScanContext six-tier filtering, symlinks, and Git scenarios."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from code_health.core.config import load_config, parse_config
from code_health.core.context import load_scan_context
from code_health.core.errors import ConfigError, ExecutionError
from code_health.paths.git import GitEnvironment, detect_git_environment


@dataclass(slots=True)
class DummyOptions:
    """Minimal rule options dataclass for generic context tests."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)


OPTIONS: dict[str, type[Any]] = {
    "alpha-rule": DummyOptions,
    "beta-rule": DummyOptions,
    "gamma-rule": DummyOptions,
}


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
            "alpha-rule": {
                "includes": ["a.gen.py", "keep.py"],
                "excludes": ["keep.py"],
            },
            "beta-rule": {},
        },
        OPTIONS,
    )
    git_env = detect_git_environment(tmp_path, no_gitignore=False)
    ctx = load_scan_context(tmp_path, config, git_env)

    # alpha-rule: per-rule excludes (keep.py) > per-rule includes (a.gen.py)
    assert ctx.files_for("alpha-rule") == ["a.gen.py"]
    # beta-rule: common excludes > common includes > gitignore
    assert ctx.files_for("beta-rule") == ["b.gen.py", "keep.py"]
    assert ctx.files_for("common") == ["b.gen.py", "keep.py"]


def test_gitignore_pdf_directories_and_root_experiments(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / ".gitignore").write_text(
        "*.pdf\n!*.pdf/\n/experiments/\n", encoding="utf-8"
    )
    for rel in (
        "experiments/run.py",
        "src/experiments/run.py",
        "book.pdf/ch1/notes.md",
        "book.pdf/ch1/page.pdf",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    subprocess.run(
        ["git", "add", "-f", "book.pdf", "experiments", "src"], cwd=tmp_path, check=True
    )

    ctx = load_scan_context(tmp_path, load_config(tmp_path))
    assert ctx.git_env.mode == "git"
    assert ctx.files_for("common") == [
        ".gitignore",
        "book.pdf/ch1/notes.md",
        "src/experiments/run.py",
    ]

    no_gitignore = GitEnvironment(mode="disabled")
    ctx = load_scan_context(tmp_path, load_config(tmp_path), no_gitignore)
    assert "experiments/run.py" in ctx.files_for("common")

    (tmp_path / ".code-health.toml").write_text(
        '[common]\nexcludes = ["experiments/"]\n', encoding="utf-8"
    )
    ctx = load_scan_context(tmp_path, load_config(tmp_path), no_gitignore)
    assert ctx.files_for("common") == [
        ".gitignore",
        "book.pdf/ch1/notes.md",
        "book.pdf/ch1/page.pdf",
    ]


def test_no_gitignore_includes_gitignored_files(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    (tmp_path / "ignored.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "ok.py").write_text("x = 2\n", encoding="utf-8")

    config = parse_config({"alpha-rule": {}}, OPTIONS)
    git_env = detect_git_environment(tmp_path, no_gitignore=True)
    ctx = load_scan_context(tmp_path, config, git_env)

    assert "ignored.py" in ctx.files_for("alpha-rule")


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

    # Default config skips .git/, cross-root symlink, and broken symlink.
    default_ctx = load_scan_context(
        repo,
        parse_config({"alpha-rule": {}}, OPTIONS),
        detect_git_environment(repo, no_gitignore=False),
    )
    assert default_ctx.files_for("alpha-rule") == ["src/main.py"]

    # Explicit includes can bring in .git/ files and cross-root symlinks.
    incl_cfg = parse_config(
        {"alpha-rule": {"includes": [".git/HEAD", "ext_link/ext.py", "src/main.py"]}},
        OPTIONS,
    )
    incl_ctx = load_scan_context(
        repo, incl_cfg, detect_git_environment(repo, no_gitignore=False)
    )
    assert incl_ctx.files_for("alpha-rule") == [
        ".git/HEAD",
        "ext_link/ext.py",
        "src/main.py",
    ]

    # Explicitly selecting broken symlink raises ExecutionError (exit 4).
    broken_cfg = parse_config({"alpha-rule": {"includes": ["broken.py"]}}, OPTIONS)
    broken_ctx = load_scan_context(
        repo, broken_cfg, detect_git_environment(repo, no_gitignore=False)
    )
    with pytest.raises(ExecutionError, match="broken"):
        broken_ctx.files_for("alpha-rule")


def test_unreadable_selected_file_raises_execution_error(tmp_path: Path) -> None:
    secret = tmp_path / "secret.py"
    secret.write_text("x = 1\n", encoding="utf-8")
    secret.chmod(0)
    try:
        ctx = load_scan_context(
            tmp_path,
            parse_config({}, OPTIONS),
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
        parse_config({"alpha-rule": {}}, OPTIONS),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert git_ctx.files_for("alpha-rule") == [
        ".gitignore",
        "alias/ok.py",
        "real/ok.py",
    ]

    monkeypatch.setattr("code_health.paths.git.shutil.which", lambda _name: None)
    missing_env = detect_git_environment(tmp_path, no_gitignore=False)
    assert missing_env.mode == "git-missing"
    missing_ctx = load_scan_context(
        tmp_path, parse_config({"alpha-rule": {}}, OPTIONS), missing_env
    )
    assert missing_ctx.files_for("alpha-rule") == [
        ".gitignore",
        "alias/ok.py",
        "real/ok.py",
    ]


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
        parse_config({"alpha-rule": {"includes": ["**/*.py"]}}, OPTIONS),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    no_inc_ctx = load_scan_context(
        tmp_path,
        parse_config({"alpha-rule": {}}, OPTIONS),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert no_inc_ctx.files_for("alpha-rule") == [
        ".gitignore",
        "alias/sub/deep.py",
        "alias/top.py",
        "real/top.py",
    ]

    excl_ctx = load_scan_context(
        tmp_path,
        parse_config(
            {"common": {"excludes": ["alias/sub/"]}, "alpha-rule": {}}, OPTIONS
        ),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert excl_ctx.files_for("alpha-rule") == [
        ".gitignore",
        "alias/top.py",
        "real/top.py",
    ]
    assert ctx.files_for("alpha-rule") == [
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
        parse_config({"alpha-rule": {"includes": ["**/*.py"]}}, OPTIONS),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert ctx.files_for("alpha-rule") == ["a/keep.py"]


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
        parse_config({"alpha-rule": {"includes": ["ext_link/**/*.py"]}}, OPTIONS),
        detect_git_environment(repo, no_gitignore=False),
    )
    assert ctx.files_for("alpha-rule") == ["ext_link/ext.py"]

    link_only = load_scan_context(
        repo,
        parse_config({"alpha-rule": {"includes": ["link.py"]}}, OPTIONS),
        detect_git_environment(repo, no_gitignore=False),
    )
    assert link_only.files_for("alpha-rule") == ["link.py"]
    assert link_only.read_text("link.py") == "y = 2\n"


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
        "[alpha-rule]\n", encoding="utf-8"
    )
    config = load_config(tmp_path, OPTIONS)
    ctx = load_scan_context(
        tmp_path, config, detect_git_environment(tmp_path, no_gitignore=False)
    )
    assert ctx.files_for("common") == ["src/app.py"]
    assert ctx.files_for("alpha-rule") == []
    assert ctx.section_for("alpha-rule", "src/app.py").enabled is False
    assert ctx.section_for("alpha-rule", "sub/file.py").enabled is True


def test_custom_checks_rejected_in_config(tmp_path: Path) -> None:
    (tmp_path / ".code-health.toml").write_text(
        '[custom-checks.common]\ncommand = ["true"]\n', encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="custom-checks"):
        load_config(tmp_path, OPTIONS)


def test_root_common_without_excludes_keeps_defaults_and_empty_list_disables(
    tmp_path: Path,
) -> None:
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "vendor.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")

    (tmp_path / ".code-health.toml").write_text(
        '[common]\nincludes = ["**/*.py"]\n[alpha-rule]\n', encoding="utf-8"
    )
    ctx = load_scan_context(
        tmp_path,
        load_config(tmp_path, OPTIONS),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert ctx.files_for("alpha-rule") == ["src/app.py"]

    (tmp_path / ".code-health.toml").write_text(
        '[common]\nincludes = ["**/*.py"]\nexcludes = []\n[alpha-rule]\n',
        encoding="utf-8",
    )
    ctx = load_scan_context(
        tmp_path,
        load_config(tmp_path, OPTIONS),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert ctx.files_for("alpha-rule") == [
        "node_modules/vendor.py",
        "src/app.py",
    ]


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
        f'[alpha-rule]\nincludes = ["{include_pattern}"]\n',
        encoding="utf-8",
    )

    cfg = load_config(repo, OPTIONS)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    expected = {
        "a/external/sub.py": ["sub/a/external/sub.py"],
        "a/external/keep.zig": ["sub/a/external/keep.zig"],
        "a/external/**/*.zig": ["sub/a/external/keep.zig"],
    }[include_pattern]
    assert ctx.files_for("alpha-rule") == expected


def test_special_symlink_reinclude_file_under_excluded_dir_not_pruned(
    tmp_path: Path,
) -> None:
    repo, _outside = _repo_with_external_symlink(tmp_path)

    (repo / ".code-health.toml").write_text(
        '[common]\nincludes = ["sub/a/**/*.py"]\n', encoding="utf-8"
    )
    (repo / "sub" / ".code-health.toml").write_text(
        '[common]\nexcludes = ["a/external/", "!a/external/sub.py"]\n',
        encoding="utf-8",
    )

    cfg = load_config(repo, OPTIONS)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    assert "sub/a/external/sub.py" in ctx.files_for("common")


def test_nested_anchored_include_reaches_descendant_via_leading_slash(
    tmp_path: Path,
) -> None:
    """P1-01: `/a/**/*.py` in sub layer must not become `sub//a/**` when pruning."""
    repo, _outside = _repo_with_external_symlink(tmp_path)
    (repo / ".code-health.toml").write_text(
        '[common]\nincludes = ["sub/a/main.py"]\n', encoding="utf-8"
    )
    (repo / "sub" / ".code-health.toml").write_text(
        '[alpha-rule]\nincludes = ["/a/**/*.py"]\n', encoding="utf-8"
    )
    cfg = load_config(repo, OPTIONS)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    assert ctx.files_for("alpha-rule") == [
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
    cfg = load_config(tmp_path, OPTIONS)
    ctx = load_scan_context(
        tmp_path, cfg, detect_git_environment(tmp_path, no_gitignore=False)
    )
    assert ctx.files_for("common") == ["alias/ok.py", "real/ok.py"]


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
    cfg = load_config(tmp_path, OPTIONS)
    ctx = load_scan_context(
        tmp_path, cfg, detect_git_environment(tmp_path, no_gitignore=False)
    )
    assert ctx.files_for("common") == ["alias/ok.py", "real/ok.py"]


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
    repo, outside = _repo_with_external_symlink(tmp_path)
    if selected_file == "service.py":
        (outside / "service.py").write_text("y = 2\n", encoding="utf-8")
    (repo / ".code-health.toml").write_text(
        f'[common]\nincludes = ["{include_pattern}"]\n', encoding="utf-8"
    )
    cfg = load_config(repo, OPTIONS)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    assert ctx.files_for("common") == [f"sub/a/external/{selected_file}"]


def test_trailing_star_exclude_does_not_prune_descendants_inside_external_symlink(
    tmp_path: Path,
) -> None:
    """`excludes=["sub/a/*"]` excludes `sub/a/external` entry, not `external/sub.py`."""
    repo, _outside = _repo_with_external_symlink(tmp_path)
    (repo / ".code-health.toml").write_text(
        '[common]\nincludes = ["sub/a/external/**/*.py"]\nexcludes = ["sub/a/*"]\n',
        encoding="utf-8",
    )
    cfg = load_config(repo, OPTIONS)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    assert ctx.files_for("common") == ["sub/a/external/sub.py"]


def test_root_slash_include_reaches_internal_symlink_descendants(
    tmp_path: Path,
) -> None:
    """`includes = ["/"]` matches everything, including internal symlinks."""
    repo = tmp_path / "repo"
    (repo / "real").mkdir(parents=True)
    (repo / "real" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "alias").symlink_to(repo / "real", target_is_directory=True)
    (repo / ".code-health.toml").write_text(
        '[common]\nincludes = ["/"]\n', encoding="utf-8"
    )
    cfg = load_config(repo, OPTIONS)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    selected = ctx.files_for("common")
    assert "real/ok.py" in selected
    assert "alias/ok.py" in selected


@pytest.mark.parametrize(
    ("toml", "expected_alpha", "expected_beta"),
    [
        pytest.param(
            '[common]\nincludes = ["sub/a/external/**/*.py"]\n'
            "[beta-rule]\n"
            'includes = ["sub/a/main.py", "!sub/a/external/**"]\n'
            "[alpha-rule]\n",
            ["sub/a/external/sub.py"],
            ["sub/a/main.py"],
            id="other-rule-negation-does-not-cancel-common-include",
        ),
        pytest.param(
            '[common]\nincludes = ["sub/a/**/*.py"]\n'
            "[alpha-rule]\n"
            'includes = ["sub/a/**/*.py", "!sub/a/external/**"]\n'
            "[beta-rule]\n",
            ["sub/a/main.py"],
            ["sub/a/external/sub.py", "sub/a/main.py"],
            id="rule-own-negation-still-prunes-its-selection",
        ),
        pytest.param(
            '[common]\nincludes = ["sub/a/external/**/*.py"]\n'
            'excludes = ["sub/a/*", "*.tmp", "!sub/a/keep.py"]\n'
            "[alpha-rule]\n[beta-rule]\n",
            ["sub/a/external/sub.py"],
            ["sub/a/external/sub.py"],
            id="dir-only-exclude-plus-unrelated-pattern-keeps-descendants",
        ),
        pytest.param(
            '[common]\nincludes = ["sub/a/external[!x]*.py"]\n'
            "[alpha-rule]\n[beta-rule]\n",
            ["sub/a/external/sub.py"],
            ["sub/a/external/sub.py"],
            id="negated-charclass-can-match-slash",
        ),
        pytest.param(
            '[common]\nincludes = ["sub/a/external/**/*.py", "!sub/a/external[!x]"]\n'
            "[alpha-rule]\n[beta-rule]\n",
            ["sub/a/external/sub.py"],
            ["sub/a/external/sub.py"],
            id="charclass-negation-does-not-cover-subtree",
        ),
    ],
)
def test_files_for_keeps_selected_files_in_external_symlink(
    tmp_path: Path,
    toml: str,
    expected_alpha: list[str],
    expected_beta: list[str],
) -> None:
    repo, _outside = _repo_with_external_symlink(tmp_path)
    (repo / ".code-health.toml").write_text(toml, encoding="utf-8")
    cfg = load_config(repo, OPTIONS)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=True))
    assert ctx.files_for("alpha-rule") == expected_alpha
    assert ctx.files_for("beta-rule") == expected_beta


def test_non_symlink_git_dir_pruned_and_config_file_not_selected(
    tmp_path: Path,
) -> None:
    """`.git` dir is pruned before descending when no include targets it."""
    repo = tmp_path / "repo"
    (repo / ".git" / "hooks").mkdir(parents=True)
    (repo / ".git" / "hooks" / "pre-commit").write_text("x", encoding="utf-8")
    (repo / "main.py").write_text("x = 1\n", encoding="utf-8")
    cfg = load_config(repo, OPTIONS)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=True))
    assert ctx.files_for("common") == ["main.py"]
    assert all(not p.startswith(".git/") for p in ctx.all_present_files())


def test_r14_explicit_include_selects_gitignored_dot_git_file(tmp_path: Path) -> None:
    """R14: explicit include overrides `.git/` in `.gitignore` in no-git mode."""
    repo = tmp_path / "repo"
    (repo / ".git" / "hooks").mkdir(parents=True)
    (repo / ".git" / "hooks" / "keep.py").write_text("x = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".git/\n", encoding="utf-8")
    git_env = GitEnvironment(mode="no-git")

    (repo / ".code-health.toml").write_text(
        '[alpha-rule]\nincludes = [".git/hooks/keep.py"]\n',
        encoding="utf-8",
    )
    ctx = load_scan_context(repo, load_config(repo, OPTIONS), git_env)
    assert ctx.files_for("alpha-rule") == [".git/hooks/keep.py"]

    (repo / ".code-health.toml").write_text("[alpha-rule]\n", encoding="utf-8")
    default_ctx = load_scan_context(repo, load_config(repo, OPTIONS), git_env)
    assert ".git/hooks/keep.py" not in default_ctx.files_for("alpha-rule")


def test_empty_sections_with_common_include_does_not_prune_git_dir(
    tmp_path: Path,
) -> None:
    """When config.sections is empty, [common] includes must still prevent pruning."""
    repo = tmp_path / "repo"
    (repo / ".git" / "hooks").mkdir(parents=True)
    (repo / ".git" / "hooks" / "keep.py").write_text("x = 1\n", encoding="utf-8")
    (repo / ".code-health.toml").write_text(
        '[common]\nincludes = [".git/hooks/keep.py"]\nexcludes = []\n',
        encoding="utf-8",
    )
    cfg = load_config(repo, {})
    assert cfg.sections == {}
    ctx = load_scan_context(repo, cfg, GitEnvironment(mode="no-git"))
    assert ctx.files_for("common") == [".git/hooks/keep.py"]


def test_local_rules_dir_always_excluded_from_scan(tmp_path: Path) -> None:
    """`.code-health/rules` is always skipped even under explicit includes."""
    repo = tmp_path / "repo"
    (repo / ".code-health" / "rules" / "demo").mkdir(parents=True)
    (repo / ".code-health" / "rules" / "demo" / "rule.py").write_text(
        "x = 1\n", encoding="utf-8"
    )
    (repo / ".code-health" / "other.py").write_text("y = 2\n", encoding="utf-8")
    (repo / "main.py").write_text("z = 3\n", encoding="utf-8")
    (repo / ".code-health.toml").write_text(
        '[alpha-rule]\nincludes = ["**/*", ".code-health/rules/**"]\n',
        encoding="utf-8",
    )

    ctx = load_scan_context(
        repo,
        load_config(repo, OPTIONS),
        detect_git_environment(repo, no_gitignore=True),
    )
    assert ctx.files_for("alpha-rule") == [
        ".code-health.toml",
        ".code-health/other.py",
        "main.py",
    ]
    assert all(not p.startswith(".code-health/rules") for p in ctx.all_present_files())
    assert all(not p.startswith(".code-health/rules") for p in ctx.unfiltered_paths())
    assert ".code-health/other.py" in ctx.unfiltered_paths()


def test_local_rules_broken_symlink_never_causes_error(tmp_path: Path) -> None:
    """Even a broken `.code-health/rules` symlink is silently excluded."""
    repo = tmp_path / "repo"
    (repo / ".code-health").mkdir(parents=True)
    (repo / ".code-health" / "rules").symlink_to(repo / "nonexistent")
    (repo / "main.py").write_text("x = 1\n", encoding="utf-8")
    (repo / ".code-health.toml").write_text(
        '[common]\nincludes = ["**/*"]\n', encoding="utf-8"
    )
    ctx = load_scan_context(
        repo,
        load_config(repo, OPTIONS),
        detect_git_environment(repo, no_gitignore=True),
    )
    assert ctx.files_for("common") == [".code-health.toml", "main.py"]


def test_nested_disable_and_reenable_govern_files_for(tmp_path: Path) -> None:
    """Governing layer ``enabled`` gates files_for and nested re-enable works."""
    (tmp_path / "root.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "nested" / "inherit").mkdir(parents=True)
    (tmp_path / "nested" / "re").mkdir(parents=True)
    (tmp_path / "nested" / "disabled.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "nested" / "inherit" / "off.py").write_text("x = 3\n", encoding="utf-8")
    (tmp_path / "nested" / "re" / "on.py").write_text("x = 4\n", encoding="utf-8")

    (tmp_path / ".code-health.toml").write_text(
        '[common]\nincludes = ["**/*.py"]\n[alpha-rule]\n',
        encoding="utf-8",
    )
    (tmp_path / "nested" / ".code-health.toml").write_text(
        "[alpha-rule]\nenabled = false\n",
        encoding="utf-8",
    )
    (tmp_path / "nested" / "inherit" / ".code-health.toml").write_text(
        "[alpha-rule]\n",
        encoding="utf-8",
    )
    (tmp_path / "nested" / "re" / ".code-health.toml").write_text(
        "[alpha-rule]\nenabled = true\n",
        encoding="utf-8",
    )

    ctx = load_scan_context(
        tmp_path,
        load_config(tmp_path, OPTIONS),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert ctx.files_for("alpha-rule") == ["nested/re/on.py", "root.py"]
    expected_all = [
        "nested/disabled.py",
        "nested/inherit/off.py",
        "nested/re/on.py",
        "root.py",
    ]
    assert ctx.files_for("common") == expected_all
    assert [p for p in ctx.unfiltered_paths() if p.endswith(".py")] == expected_all


def test_nested_only_rule_does_not_leak_to_root(tmp_path: Path) -> None:
    """A rule configured only in a nested directory selects no root files."""
    (tmp_path / "root.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "ok.py").write_text("x = 2\n", encoding="utf-8")

    (tmp_path / ".code-health.toml").write_text(
        '[common]\nincludes = ["**/*.py"]\n',
        encoding="utf-8",
    )
    (tmp_path / "sub" / ".code-health.toml").write_text(
        "[alpha-rule]\n",
        encoding="utf-8",
    )

    ctx = load_scan_context(
        tmp_path,
        load_config(tmp_path, OPTIONS),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert ctx.files_for("alpha-rule") == ["sub/ok.py"]
    assert ctx.files_for("common") == ["root.py", "sub/ok.py"]
    assert [p for p in ctx.unfiltered_paths() if p.endswith(".py")] == [
        "root.py",
        "sub/ok.py",
    ]


def test_disabled_layer_skips_broken_symlink_before_error(tmp_path: Path) -> None:
    """Broken symlinks in a disabled layer are skipped without ExecutionError."""
    (tmp_path / "root.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "broken.py").symlink_to(tmp_path / "missing.py")
    (tmp_path / "root_broken.py").symlink_to(tmp_path / "missing.py")

    (tmp_path / ".code-health.toml").write_text(
        '[alpha-rule]\nincludes = ["root.py", "nested/broken.py"]\n'
        '[beta-rule]\nincludes = ["root_broken.py"]\n',
        encoding="utf-8",
    )
    (tmp_path / "nested" / ".code-health.toml").write_text(
        "[alpha-rule]\nenabled = false\n[beta-rule]\n",
        encoding="utf-8",
    )

    ctx = load_scan_context(
        tmp_path,
        load_config(tmp_path, OPTIONS),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert ctx.files_for("alpha-rule") == ["root.py"]

    (tmp_path / ".code-health.toml").write_text(
        '[common]\nincludes = ["root_broken.py", "root.py"]\n',
        encoding="utf-8",
    )
    ctx_missing_root = load_scan_context(
        tmp_path,
        load_config(tmp_path, OPTIONS),
        detect_git_environment(tmp_path, no_gitignore=False),
    )
    assert ctx_missing_root.files_for("alpha-rule") == []
    assert ctx_missing_root.files_for("beta-rule") == []


def test_unlayered_disabled_rule_and_manual_nested_layer(tmp_path: Path) -> None:
    """Disabled unlayered rules and manual nested-only layers do not leak."""
    from code_health.core.config import Config

    (tmp_path / "root.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "ok.py").write_text("x = 2\n", encoding="utf-8")

    git_env = detect_git_environment(tmp_path, no_gitignore=True)
    unlayered = load_scan_context(
        tmp_path,
        parse_config({"alpha-rule": {"enabled": False}}, OPTIONS),
        git_env,
    )
    assert unlayered.files_for("alpha-rule") == []

    root_cfg = parse_config({"common": {"includes": ["**/*.py"]}}, OPTIONS)
    nested_cfg = parse_config({"alpha-rule": {}}, OPTIONS)
    manual = load_scan_context(
        tmp_path,
        Config(layers=[("", root_cfg), ("nested", nested_cfg)]),
        git_env,
    )
    assert manual.files_for("alpha-rule") == ["nested/ok.py"]
    assert manual.files_for("common") == ["nested/ok.py", "root.py"]

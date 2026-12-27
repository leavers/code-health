"""Tests for ScanContext directory pruning before os.scandir descent."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from code_health.core.config import load_config, parse_config
from code_health.core.context import ScanContext, load_scan_context
from code_health.preflight import detect_git_environment

from ..test_context import _repo_with_external_symlink


@dataclass(frozen=True, slots=True)
class _R13Case:
    root_toml: str
    sub_toml: str | None
    must_select_sub_py: bool
    must_descend: bool


@dataclass(frozen=True, slots=True)
class _R14RegressionCase:
    root_toml: str
    sub_toml: str | None
    link_rel: str
    extra_outside: tuple[str, ...]
    expected: list[str]


def _write_config_layers(
    repo: Path, root_toml: str, sub_toml: str | None = None
) -> None:
    (repo / ".code-health.toml").write_text(root_toml, encoding="utf-8")
    if sub_toml is not None:
        (repo / "sub" / ".code-health.toml").write_text(sub_toml, encoding="utf-8")


def _scan_recording_scandir(
    repo: Path, monkeypatch: pytest.MonkeyPatch, no_gitignore: bool = False
) -> tuple[ScanContext, list[Path]]:
    visited: list[Path] = []
    real_scandir = os.scandir

    def spy_scandir(path: os.PathLike[str] | str = "."):
        visited.append(Path(path))
        return real_scandir(path)

    with monkeypatch.context() as mp:
        mp.setattr(os, "scandir", spy_scandir)
        ctx = load_scan_context(
            repo,
            load_config(repo),
            detect_git_environment(repo, no_gitignore=no_gitignore),
        )
    return ctx, visited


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
    cfg = load_config(repo)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    return ctx.files_for("dependency-direction")


def _assert_r13_section(
    repo: Path, monkeypatch: pytest.MonkeyPatch, section: str, case: _R13Case
) -> None:
    (repo / ".code-health.toml").write_text(
        case.root_toml.replace("[common]", f"[{section}]"), encoding="utf-8"
    )
    cfg = load_config(repo)
    ctx = load_scan_context(repo, cfg, detect_git_environment(repo, no_gitignore=False))
    selected = ctx.files_for("dependency-direction")
    assert ("sub/a/external/sub.py" in selected) == case.must_select_sub_py

    if case.must_descend:
        ctx, visited = _scan_recording_scandir(repo, monkeypatch)
        assert repo / "sub/a/external" in visited
        assert (
            "sub/a/external/sub.py" in ctx.files_for("dependency-direction")
        ) == case.must_select_sub_py
        return

    files = _assert_external_symlink_not_descended(repo, monkeypatch, "sub/a/external")
    assert "sub/a/external/sub.py" not in files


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


@pytest.mark.parametrize("nested_target", ["common", "dependency-direction"])
def test_nested_excludes_prune_external_symlink_under_wildcard_includes(
    tmp_path: Path, monkeypatch, nested_target: str
) -> None:
    repo, _outside = _repo_with_external_symlink(tmp_path)

    # R7 P1-01 exact reproduction: `a/**/*.py` include root is `sub/a` so
    # `_include_touches_dir("sub/a/external", ("sub/a",))` is True; only
    # `_dir_excluded_for_all` prevents descending into `sub/a/external`.
    sub_toml = f"[{nested_target}]\n" + (
        'excludes = ["a/external/"]\n'
        if nested_target == "common"
        else 'includes = ["a/**/*.py"]\nexcludes = ["a/external/"]\n'
    )
    _write_config_layers(repo, '[common]\nincludes = ["sub/a/main.py"]\n', sub_toml)

    assert _assert_external_symlink_not_descended(
        repo, monkeypatch, "sub/a/external"
    ) == ["sub/a/main.py"]


def test_unrelated_negated_exclude_still_prunes_excluded_external_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-03: `!sub/a/keep.py` cannot re-include anything inside `sub/a/external`."""
    repo, _outside = _repo_with_external_symlink(tmp_path)
    _write_config_layers(
        repo,
        '[common]\nincludes = ["sub/a/**/*.py"]\n'
        'excludes = ["sub/a/external/", "!sub/a/keep.py"]\n',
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
    _write_config_layers(
        repo,
        '[common]\nexcludes = ["sub/a/external/"]\n'
        f"[dependency-direction]\nincludes = {include_list}\n",
    )
    assert _assert_external_symlink_not_descended(
        repo, monkeypatch, "sub/a/external"
    ) == ["sub/a/main.py"]


def test_mixed_positive_and_negated_includes_do_not_keep_excluded_symlink_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `!` negated include rule is never positive reachability evidence."""
    repo, _outside = _repo_with_external_symlink(tmp_path)
    _write_config_layers(
        repo,
        '[common]\nexcludes = ["sub/a/external/"]\n'
        "[dependency-direction]\n"
        'includes = ["sub/a/*.py", "!sub/a/external/**"]\n',
    )
    assert _assert_external_symlink_not_descended(
        repo, monkeypatch, "sub/a/external"
    ) == ["sub/a/main.py"]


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
        pytest.param(
            ('[common]\nincludes = ["sub/a/external/dist/foo"]\n', None),
            id="default-exclude-dist-prunes-targeted-include",
        ),
        pytest.param(
            ('[common]\nincludes = ["sub/a/external/pnpm-lock.yaml"]\n', None),
            id="default-exclude-pnpm-lock-prunes-targeted-include",
        ),
        pytest.param(
            ('[common]\nincludes = ["sub/a/external/node_modules/foo"]\n', None),
            id="default-exclude-node-modules-prunes-targeted-include",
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
    _write_config_layers(repo, root_toml, sub_toml)

    files = _assert_external_symlink_not_descended(repo, monkeypatch, "sub/a/external")
    # None of these configurations can select any file inside sub/a/external,
    # and traversal must never raise PermissionError (exit 4) on it.
    expected_sub_a = ["sub/a/main.py"] if "excludes" in root_toml or sub_toml else []
    assert [p for p in files if p.startswith("sub/a/")] == expected_sub_a


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _R13Case('[common]\nincludes = ["/", "!_*"]\n', None, True, True),
            id="bang-underscore-star-does-not-cover-subtree",
        ),
        pytest.param(
            _R13Case('[common]\nincludes = ["/", "!sub/a/*_*"]\n', None, True, True),
            id="wildcard-underscore-negation-does-not-cover-subtree",
        ),
        pytest.param(
            _R13Case(
                '[common]\nincludes = ["sub/*/external[!x]*.py"]\n', None, True, True
            ),
            id="wildcard-segment-before-slash-eating-class",
        ),
        pytest.param(
            _R13Case(
                '[common]\nincludes = ["sub/a/external/*.py"]\n'
                'excludes = ["!sub/a/external/**"]\n',
                None,
                True,
                True,
            ),
            id="negated-exclude-allows-pruning-includes",
        ),
        pytest.param(
            _R13Case(
                '[common]\nincludes = ["*.py"]\nexcludes = ["**/*.py"]\n',
                None,
                False,
                False,
            ),
            id="equivalent-include-exclude-cancels-and-prunes",
        ),
        pytest.param(
            _R13Case(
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
    case: _R13Case,
) -> None:
    """Verify (no false prune, prunes correctly where provable) for r13 findings."""
    repo, _outside = _repo_with_external_symlink(tmp_path)
    _write_config_layers(repo, case.root_toml, case.sub_toml)

    for section in ("common", "dependency-direction"):
        _assert_r13_section(repo, monkeypatch, section, case)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _R14RegressionCase(
                '[common]\nincludes = ["sub/a/external/*.py"]\n',
                '[common]\nincludes = ["!sub/a/external/*.py"]\n',
                "sub/a/external",
                (),
                ["sub/a/external/sub.py"],
            ),
            id="cross-layer-include-negation-same-regex",
        ),
        pytest.param(
            _R14RegressionCase(
                '[dependency-direction]\nincludes = ["sub/a/**/*.py"]\n',
                '[dependency-direction]\nincludes = ["!sub/a/**/*.py"]\n',
                "sub/a/external",
                (),
                ["sub/a/external/sub.py", "sub/a/main.py"],
            ),
            id="cross-layer-check-include-negation-same-regex",
        ),
        pytest.param(
            _R14RegressionCase(
                '[common]\nincludes = ["sub/a/external/*.py"]\n',
                '[common]\nexcludes = ["sub/a/external/*.py"]\n',
                "sub/a/external",
                (),
                ["sub/a/external/sub.py"],
            ),
            id="cross-layer-include-exclude-same-regex",
        ),
        pytest.param(
            _R14RegressionCase(
                '[dependency-direction]\nexcludes = ["a/**/*.py"]\n',
                '[dependency-direction]\nincludes = ["a/**/*.py"]\n',
                "sub/a/external",
                (),
                ["sub/a/external/sub.py", "sub/a/main.py"],
            ),
            id="cross-layer-root-exclude-sub-include-same-regex",
        ),
        pytest.param(
            _R14RegressionCase(
                '[common]\nincludes = ["sub/a/external[!x]b/c/*.py"]\n',
                None,
                "sub/a/external",
                ("b/c/keep.py",),
                ["sub/a/external/b/c/keep.py"],
            ),
            id="slash-eating-neg-class-with-fixed-tail",
        ),
        pytest.param(
            _R14RegressionCase(
                '[dependency-direction]\nincludes = ["external[!x]*/main.py"]\n',
                None,
                "external",
                ("b/main.py",),
                ["external/b/main.py"],
            ),
            id="slash-eating-leading-segment-root-symlink",
        ),
        pytest.param(
            _R14RegressionCase(
                '[common]\nincludes = ["sub/a/external/**"]\n'
                'excludes = ["sub/a/external/", "!sub/a/external[!x]*/main.py"]\n',
                None,
                "sub/a/external",
                ("b/main.py",),
                ["sub/a/external/b/main.py"],
            ),
            id="slash-eating-reinclude-under-excluded-dir",
        ),
        pytest.param(
            _R14RegressionCase(
                '[common]\nincludes = ["sub/a/external[.-0]*.py"]\n',
                None,
                "sub/a/external",
                (),
                ["sub/a/external/sub.py"],
            ),
            id="slash-eating-positive-char-range",
        ),
    ],
)
def test_r14_selection_and_descent_regressions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: _R14RegressionCase,
) -> None:
    """R14: coordinate isolation and slash-eating char classes keep files selected."""
    repo, outside = _repo_with_external_symlink(tmp_path)
    if case.link_rel == "external":
        (repo / "external").symlink_to(outside, target_is_directory=True)
    for rel in case.extra_outside:
        target = outside / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n", encoding="utf-8")
    _write_config_layers(repo, case.root_toml, case.sub_toml)

    ctx, visited = _scan_recording_scandir(repo, monkeypatch)
    assert repo / case.link_rel in visited
    assert ctx.files_for("dependency-direction") == case.expected


@pytest.mark.parametrize(
    ("root_toml", "expected_sub_a"),
    [
        pytest.param(
            '[common]\nincludes = ["*.py"]\nexcludes = ["sub/a/external"]\n',
            ["sub/a/main.py"],
            id="bare-dir-exclude",
        ),
        pytest.param(
            '[common]\nincludes = ["*.py"]\nexcludes = ["sub/a/external/"]\n',
            ["sub/a/main.py"],
            id="trailing-slash-dir-exclude-control",
        ),
        pytest.param(
            '[dependency-direction]\nincludes = ["sub/**/*.py", "!sub/a/external"]\n',
            ["sub/a/main.py"],
            id="bare-dir-negated-include",
        ),
        pytest.param(
            '[common]\nincludes = ["sub/**/*.py"]\nexcludes = ["sub/a/external"]\n',
            ["sub/a/main.py"],
            id="bare-dir-exclude-with-recursive-include",
        ),
        pytest.param(
            '[common]\nincludes = ["*.py", "!*.py", "*.zig"]\n'
            'excludes = ["**/*.zig"]\n',
            [],
            id="cancelled-include-does-not-survive-exclude",
        ),
        pytest.param(
            '[common]\nincludes = ["*.py"]\n'
            'excludes = ["**/*.py", "!sub/a/external/keep.py", "**/*.py"]\n',
            [],
            id="re-excluded-negated-exclude-does-not-reopen",
        ),
        pytest.param(
            '[common]\nincludes = ["sub/a/external//x"]\n',
            [],
            id="double-slash-include",
        ),
        pytest.param(
            '[common]\nincludes = ["sub/a/external/./x"]\n',
            [],
            id="dot-segment-include",
        ),
        pytest.param(
            '[common]\nincludes = ["sub/a/external/../x"]\n',
            [],
            id="dotdot-segment-include",
        ),
        pytest.param(
            '[common]\nincludes = ["sub/a/external/b//x"]\n',
            [],
            id="nested-double-slash-include",
        ),
    ],
)
def test_r14_unreadable_external_symlink_pruned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    root_toml: str,
    expected_sub_a: list[str],
) -> None:
    """R14: bare directory excludes and ordered rule cancellations prune symlink."""
    repo, _outside = _repo_with_external_symlink(tmp_path)
    _write_config_layers(repo, root_toml)
    files = _assert_external_symlink_not_descended(repo, monkeypatch, "sub/a/external")
    assert [p for p in files if p.startswith("sub/a/")] == expected_sub_a


def test_hidden_files_and_triple_dot_under_external_symlink_not_pruned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positive control: hidden names and `...` segments are real paths, not pruned."""
    repo, outside = _repo_with_external_symlink(tmp_path)
    (outside / ".hidden.py").write_text("h = 1\n", encoding="utf-8")
    (outside / ".dotdir").mkdir()
    (outside / ".dotdir" / "keep.py").write_text("d = 1\n", encoding="utf-8")
    (outside / "...").mkdir()
    (outside / "..." / "keep.py").write_text("t = 1\n", encoding="utf-8")
    _write_config_layers(
        repo,
        "[common]\nincludes = [\n"
        '  "sub/a/external/.hidden.py",\n'
        '  "sub/a/external/.dotdir/keep.py",\n'
        '  "sub/a/external/.../keep.py",\n'
        "]\n",
    )

    ctx, visited = _scan_recording_scandir(repo, monkeypatch)
    assert repo / "sub/a/external" in visited
    assert ctx.files_for("dependency-direction") == [
        "sub/a/external/.../keep.py",
        "sub/a/external/.dotdir/keep.py",
        "sub/a/external/.hidden.py",
    ]

"""Round 2 review regression tests for package dependency cycles."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_health.checks.dependency_direction.check import invoke as dependency_direction
from code_health.checks.dependency_direction.cycles import _CycleSearch
from code_health.core.config import load_config
from code_health.core.context import load_scan_context
from code_health.core.errors import ExecutionError

from .test_dependency_package_cycles import _invoke_toml_repo, _write_files, _write_zig

TOML_PY_ON = "[dependency-direction.python]\npackage-cycles = true\n"


def _invoke_pkg_blockers(repo: Path, rule: str):
    return [b for b in _invoke_toml_repo(repo).blockers if b.rule == rule]


def test_r2_excluded_target_drops_package_edges(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                '[dependency-direction]\nexcludes = ["src/b/excluded.ts"]\n'
                "[dependency-direction.typescript]\npackage-cycles = true\n"
            ),
            "src/a/out.ts": 'import "../b/excluded";\n',
            "src/a/leaf.ts": "export const x = 1;\n",
            "src/b/excluded.ts": "export const y = 1;\n",
            "src/b/back.ts": 'import "../a/leaf";\n',
        },
    )
    assert _invoke_toml_repo(tmp_path).blockers == []


def test_r2_explicit_includes_select_gitignored_target(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            ".gitignore": "src/b/secret.ts\n",
            ".code-health.toml": (
                '[dependency-direction]\nincludes = ["src/**"]\n'
                "[dependency-direction.typescript]\npackage-cycles = true\n"
            ),
            "src/a/out.ts": 'import "../b/secret";\n',
            "src/b/secret.ts": 'import "../a/out";\n',
        },
    )
    blockers = [
        b
        for b in _invoke_toml_repo(tmp_path).blockers
        if b.rule == "typescript-package-cycle"
    ]
    assert len(blockers) == 1


def test_r2_anchored_root_excludes_not_reanchored_in_nested_layer(
    tmp_path: Path,
) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                '[dependency-direction]\nexcludes = ["generated/**"]\n'
                "[dependency-direction.python]\npackage-cycles = true\n"
            ),
            "sub/.code-health.toml": (
                "[dependency-direction.python]\npackage-cycles = true\n"
            ),
            "generated/__init__.py": "",
            "generated/a.py": "from generated import b\n",
            "generated/b.py": "from generated import a\n",
            "sub/generated/__init__.py": "",
            "sub/generated/mod1.py": "from sub.extra import thing\n",
            "sub/extra.py": "from sub.generated import mod1\n",
        },
    )
    ctx = load_scan_context(tmp_path, load_config(tmp_path))
    selected = ctx.files_for("dependency-direction")
    assert "generated/a.py" not in selected
    assert "sub/generated/mod1.py" in selected
    pkg = [
        b
        for b in dependency_direction(ctx).blockers
        if b.rule == "python-package-cycle"
    ]
    assert (
        len(pkg) == 1 and "sub/generated" in pkg[0].message and "sub" in pkg[0].message
    )


def test_r2_sibling_positive_includes_do_not_filter_root_files(
    tmp_path: Path,
) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": TOML_PY_ON,
            "legacy/.code-health.toml": (
                '[dependency-direction]\nincludes = ["**/*.py"]\n'
            ),
            "src/a/__init__.py": "",
            "src/a/m.py": "import src.b.m\n",
            "src/b/__init__.py": "",
            "src/b/m.py": "import src.a.m\n",
        },
    )
    pkg = _invoke_pkg_blockers(tmp_path, "python-package-cycle")
    assert len(pkg) == 1 and "src/a" in pkg[0].message


def test_r2_multi_level_regular_package_absolute_import_not_shadowed(
    tmp_path: Path,
) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": TOML_PY_ON,
            **{d + "/__init__.py": "" for d in ("src/a/sub", "src/a")},
            "src/a/sub/main.py": "import b.mod\n",
            "src/a/sub/leaf.py": "V = 1\n",
            "src/a/b/__init__.py": "",
            "src/a/b/mod.py": "V = 2\n",
            "src/b/__init__.py": "",
            "src/b/mod.py": "V = 3\n",
            "src/b/back.py": "import a.sub.leaf\n",
        },
    )
    pkg = _invoke_pkg_blockers(tmp_path, "python-package-cycle")
    assert any("src/a/sub" in b.message and "src/b" in b.message for b in pkg)


def test_r2_zig_test_header_with_line_comment_excluded(tmp_path: Path) -> None:
    _write_zig(
        tmp_path,
        "src/alpha/a.zig",
        'test "cross" // note\n{\n    _ = @import("../beta/b.zig");\n}\n',
    )
    _write_zig(tmp_path, "src/beta/b.zig", "pub const x = 1;\n")
    result = _invoke_toml_repo(tmp_path)
    (tmp_path / ".code-health.toml").write_text(
        "[dependency-direction.zig]\npackage-cycles = true\n", encoding="utf-8"
    )
    result = _invoke_toml_repo(tmp_path)
    assert [b for b in result.blockers if b.rule == "zig-package-cycle"] == []


def test_r2_nested_whitelist_can_exempt_layer_root_package(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "src/.code-health.toml": (
                "[dependency-direction.zig]\n"
                "package-cycles = true\n"
                'allow-cycles = [[".", "session"]]\n'
            ),
            "src/root.zig": 'const s = @import("session/mod.zig");\n',
            "src/session/mod.zig": 'const r = @import("../root.zig");\n',
        },
    )
    blockers = _invoke_pkg_blockers(tmp_path, "zig-package-cycle")
    assert blockers == []


def test_r2_reverse_ring_charges_budget_and_hits_limit() -> None:
    # In a reverse ring, reachability BFS dominates step counts; a tiny budget
    # must trip ExecutionError instead of running unbudgeted BFS for O(N^2).

    # Reverse single ring r_i -> r_{i-1}: for every start > 0, reverse reachability
    # visits all larger-index nodes (O(N) per start = O(N^2) total) even though
    # mutual reachability finds no cycle, so unbudgeted BFS evades the step cap.
    adj = {f"r{i:04d}": {f"r{(i - 1) % 50:04d}"} for i in range(50)}
    search = _CycleSearch(limit=10, max_steps=10, explicit_budget=True)
    with pytest.raises(ExecutionError):
        search.run_component([f"r{i:04d}" for i in range(200)], adj)


def test_r2_nested_zig_module_map_uses_repo_root_build_zig(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                "[dependency-direction.zig]\npackage-cycles = true\n"
            ),
            "sub/.code-health.toml": (
                "[dependency-direction.zig]\ninclude-zig-tests = false\n"
            ),
            "build.zig": (
                'const std = @import("std");\n'
                "pub fn build(b: *std.Build) void {\n"
                '    _ = b.addModule("host", .{\n'
                '        .root_source_file = b.path("src/host/root.zig"),\n'
                "    });\n"
                "}\n"
            ),
            "src/host/root.zig": "pub const x = 1;\n",
            "src/client/main.zig": 'const h = @import("host");\n',
            "src/host/back.zig": 'const c = @import("../client/main.zig");\n',
        },
    )
    blockers = _invoke_pkg_blockers(tmp_path, "zig-package-cycle")
    assert len(blockers) == 1

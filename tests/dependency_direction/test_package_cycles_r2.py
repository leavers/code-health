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
        'test // before name\n    "cross" {\n    _ = @import("../beta/b.zig");\n}\n',
    )
    # Back-edge beta -> alpha forms a cycle IFF alpha's test block is kept.
    _write_zig(
        tmp_path,
        "src/beta/b.zig",
        'const a = @import("../alpha/a.zig");\npub const x = 1;\n',
    )
    (tmp_path / ".code-health.toml").write_text(
        "[dependency-direction.zig]\npackage-cycles = true\n", encoding="utf-8"
    )
    # include-zig-tests defaults to false -> test import ignored -> 0 package cycles.
    result = _invoke_toml_repo(tmp_path)
    assert [b for b in result.blockers if b.rule == "zig-package-cycle"] == []
    # Sanity: with include-zig-tests=true there is 1 cycle (fixture forms a cycle).
    (tmp_path / ".code-health.toml").write_text(
        "[dependency-direction.zig]\npackage-cycles = true\ninclude-zig-tests = true\n",
        encoding="utf-8",
    )
    result_on = _invoke_toml_repo(tmp_path)
    assert len([b for b in result_on.blockers if b.rule == "zig-package-cycle"]) == 1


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
    n = 60
    adj = {f"r{i:04d}": {f"r{(i - 1) % n:04d}"} for i in range(n)}
    # Pure DFS uses < 300 steps here; budgeted reverse BFS adds O(n^2) > 1000.
    search = _CycleSearch(limit=10, max_steps=600, explicit_budget=True)
    with pytest.raises(ExecutionError):
        search.run_component([f"r{i:04d}" for i in range(n)], adj)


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
            "sub/client/main.zig": 'const h = @import("host");\n',
            "src/host/back.zig": 'const c = @import("../../sub/client/main.zig");\n',
        },
    )
    blockers = _invoke_pkg_blockers(tmp_path, "zig-package-cycle")
    assert len(blockers) == 1


def test_r3_explicitly_included_experiments_pkg_boundary(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                '[dependency-direction]\nincludes = ["experiments/**/*.py"]\n'
                "[dependency-direction.python]\npackage-cycles = true\n"
            ),
            "experiments/__init__.py": "",
            "experiments/a/out.py": "from experiments.b import leaf\n",
            "experiments/b/leaf.py": "V = 1\n",
            "experiments/b/back.py": "from experiments.a import out\n",
        },
    )
    # Both subdirs lack __init__.py, so both belong to physical package `experiments`.
    assert _invoke_pkg_blockers(tmp_path, "python-package-cycle") == []


def test_r3_pythonpath_src_absolute_roots_without_init(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                '[dependency-direction]\nincludes = ["src/**/*.py"]\n'
                "[dependency-direction.python]\npackage-cycles = true\n"
            ),
            "src/main.py": "import b.mod\n",
            "src/b/__init__.py": "",
            "src/b/mod.py": "V = 1\n",
            "src/b/back.py": "import main\n",
        },
    )
    blockers = _invoke_pkg_blockers(tmp_path, "python-package-cycle")
    assert len(blockers) == 1


def test_r3_nonpackage_subdir_does_not_shadow_top_level_package(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                '[dependency-direction]\nincludes = ["src/**/*.py"]\n'
                "[dependency-direction.python]\npackage-cycles = true\n"
            ),
            "src/pkg/__init__.py": "",
            "src/pkg/ns/main.py": "import b.mod\n",
            "src/pkg/b/mod.py": "V = 0\n",
            "src/b/__init__.py": "",
            "src/b/mod.py": "V = 1\n",
            "src/b/back.py": "import pkg.ns.main\n",
        },
    )
    # import b.mod must resolve to src/b/mod.py (PYTHONPATH=src), not src/pkg/b/mod.py.
    blockers = _invoke_pkg_blockers(tmp_path, "python-package-cycle")
    assert len(blockers) == 1
    assert "src/b" in blockers[0].message and "src/pkg" in blockers[0].message


def test_r3_tsconfig_no_fallback_to_broader_alias_when_target_excluded(
    tmp_path: Path,
) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                '[dependency-direction]\nexcludes = ["lib/util.ts"]\n'
                "[dependency-direction.typescript]\npackage-cycles = true\n"
            ),
            "tsconfig.json": (
                '{"compilerOptions": {"baseUrl": ".", '
                '"paths": {"@/*": ["src/*"], "@/shared/*": ["lib/*"]}}}'
            ),
            "src/a/out.ts": 'import "@/shared/util";\n',
            "lib/util.ts": "export const u = 1;\n",
            "src/shared/util.ts": "export const u = 2;\n",
            "src/shared/back.ts": 'import "../a/out";\n',
        },
    )
    assert _invoke_pkg_blockers(tmp_path, "typescript-package-cycle") == []


def test_r3_zig_block_comment_and_identifier_test_name(tmp_path: Path) -> None:
    _write_zig(
        tmp_path,
        "src/alpha/a.zig",
        'test /* note */ my_test {\n    _ = @import("../beta/b.zig");\n}\n',
    )
    _write_zig(
        tmp_path,
        "src/beta/b.zig",
        'const a = @import("../alpha/a.zig");\n',
    )
    (tmp_path / ".code-health.toml").write_text(
        "[dependency-direction.zig]\npackage-cycles = true\n",
        encoding="utf-8",
    )
    result = _invoke_toml_repo(tmp_path)
    assert [b for b in result.blockers if b.rule == "zig-package-cycle"] == []


def test_r3_package_blocker_sort_order_survives_report(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                "[dependency-direction.python]\npackage-cycles = true\n"
            ),
            "a/x.py": "import b.y\n",
            "b/y.py": "import a.x\n",
            "d/u.py": "import e.v\nimport f.w\n",
            "e/v.py": "import f.w\n",
            "f/w.py": "import d.u\n",
        },
    )
    # Cycle sets: {d,f} (size 2), {a,b} (size 2), {d,e,f} (size 3).
    result = _invoke_toml_repo(tmp_path)
    pkg = result.sorted_blockers()
    pkg = [b for b in pkg if b.rule == "python-package-cycle"]
    assert len(pkg) == 3
    # All size-2 sets come before the size-3 set regardless of file path.
    assert "d <-> e <-> f" in pkg[-1].message
    assert all(b.message.split(" (")[0].count(" <-> ") == 1 for b in pkg[:2])
    # Verify Report.to_dict path also keeps this order:
    from code_health.core.report import Report

    rep = Report(
        tool="code-health",
        command="check",
        repo=str(tmp_path),
        status="failed",
        checks={"dependency-direction": result},
    )
    blockers = rep.to_dict()["blockers"]
    assert isinstance(blockers, dict)
    dep_blockers = blockers["dependency-direction"]
    assert isinstance(dep_blockers, list)
    messages = [b["message"] for b in dep_blockers]
    assert messages.index(next(m for m in messages if "a <-> b" in m)) < messages.index(
        next(m for m in messages if "d <-> e <-> f" in m)
    )


@pytest.mark.parametrize("shadow_subdir", ["a/ns/b", "a/b"])
def test_r4_root_level_regular_package_non_pkg_subdir_does_not_shadow(
    tmp_path: Path, shadow_subdir: str
) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": TOML_PY_ON,
            "a/__init__.py": "",
            "a/ns/main.py": "import b.mod\n",
            f"{shadow_subdir}/mod.py": "",
            "b/__init__.py": "",
            "b/mod.py": "import a.ns.main\n",
        },
    )
    # a/ns/main.py belongs to package `a` and must import top-level `b`, not a/ns/b.
    pkg = _invoke_pkg_blockers(tmp_path, "python-package-cycle")
    assert len(pkg) == 1 and "a <-> b" in pkg[0].message
    assert "a/ns/main.py -> b/mod.py" in pkg[0].message


def test_r4_zig_test_prefixed_identifier_keeps_production_imports(
    tmp_path: Path,
) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                "[dependency-direction.zig]\npackage-cycles = true\n"
            ),
            "src/a/main.zig": (
                "const test_config = struct { v: usize };\n"
                'pub const cfg = test_config{ .v = @import("../b/extra.zig").v };\n'
            ),
            "src/b/extra.zig": 'const back = @import("../a/main.zig").cfg;\n',
        },
    )
    for enabled in ("false", "true"):
        (tmp_path / ".code-health.toml").write_text(
            "[dependency-direction.zig]\n"
            f"package-cycles = true\ninclude-zig-tests = {enabled}\n",
            encoding="utf-8",
        )
        pkg = _invoke_pkg_blockers(tmp_path, "zig-package-cycle")
        assert len(pkg) == 1 and "src/a <-> src/b" in pkg[0].message


def test_r4_outside_symlink_init_and_build_zig_ignored(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    _write_files(
        outside,
        {
            "__init__.py": "",
            "build.zig": (
                'const m = b.addModule("evil", .{'
                ' .root_source_file = b.path("src/evil.zig"), });\n'
            ),
        },
    )
    from code_health.checks.dependency_direction.python import _python_init_dirs
    from code_health.checks.dependency_direction.zig import (
        _parse_build_zig_modules,
    )

    (tmp_path / "pkg").mkdir(parents=True)
    (tmp_path / "pkg" / "__init__.py").symlink_to(outside / "__init__.py")
    (tmp_path / "pkg" / "sub").mkdir()
    (tmp_path / "pkg" / "sub" / "mod.py").write_text("", encoding="utf-8")
    assert _python_init_dirs(tmp_path) == set()
    assert _python_init_dirs(tmp_path, ["pkg/sub/mod.py"]) == set()
    (tmp_path / "build.zig").symlink_to(outside / "build.zig")
    assert _parse_build_zig_modules(tmp_path) == {}


def test_r4_file_level_ts_extensions_unchanged_by_default(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "a.ts": 'import { b } from "./b";\n',
            "b.mts": 'import { a } from "./a";\n',
        },
    )
    result = _invoke_toml_repo(tmp_path)
    assert [b for b in result.blockers if b.rule == "dependency-cycle"] == []


def test_r4_mixed_language_and_custom_same_name_sorting(tmp_path: Path) -> None:
    from code_health.core.models import Blocker, CheckResult

    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                "[dependency-direction.python]\npackage-cycles = true\n"
                "[dependency-direction.zig]\npackage-cycles = true\n"
            ),
            "z1/a.py": "import z2.b\n",
            "z2/b.py": "import z1.a\n",
            "z3/c.py": "",
            "zig_a/m.zig": 'const x = @import("../zig_b/n.zig").x;\n',
            "zig_b/n.zig": 'const x = @import("../zig_a/m.zig").x;\n',
        },
    )
    # Make z1/z2/z3 a 3-cycle so size-3 comes after size-2 zig cycle.
    (tmp_path / "z2/b.py").write_text("import z3.c\n", encoding="utf-8")
    (tmp_path / "z3/c.py").write_text("import z1.a\n", encoding="utf-8")
    result = _invoke_toml_repo(tmp_path)
    pkg = [b for b in result.blockers if b.cycle_order is not None]
    assert len(pkg) == 2
    assert pkg[0].rule == "zig-package-cycle"
    assert pkg[1].rule == "python-package-cycle"
    assert result.sorted_blockers()[-2:] == pkg

    # Custom check emitting a blocker with the same rule name must not be
    # reclassified as a package cycle.
    custom = Blocker(rule="python-package-cycle", message="custom", path="a.py")
    cyc = pkg[1]
    mixed = CheckResult(blockers=[cyc, custom])
    assert mixed.sorted_blockers() == [custom, cyc]
    assert "cycle_order" not in cyc.to_dict()


def test_r5_package_and_same_name_module_priority(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": TOML_PY_ON,
            "a.py": "import a.mod\n",
            "a/__init__.py": "",
            "a/mod.py": "from . import sibling\n",
            "a/sibling.py": "import a.mod\n",
        },
    )
    # `from . import sibling` inside package `a` must resolve `a/__init__.py`,
    # not the sibling top-level file `a.py`, so no `.` <-> `a` cycle appears.
    pkg = _invoke_pkg_blockers(tmp_path, "python-package-cycle")
    assert pkg == []


def test_r5_zig_add_module_long_comment_and_tsconfig_fifo_guard(
    tmp_path: Path,
) -> None:
    from code_health.checks.dependency_direction.typescript import (
        _load_tsconfig_paths,
    )
    from code_health.checks.dependency_direction.zig import (
        _parse_build_zig_modules,
    )

    comment = "// " + ("x" * 600) + "\n"
    (tmp_path / "build.zig").write_text(
        f'_ = b.addModule("host", .{{\n{comment}'
        '    .root_source_file = b.path("src/host/root.zig"),\n});\n',
        encoding="utf-8",
    )
    assert _parse_build_zig_modules(tmp_path) == {"host": "src/host/root.zig"}

    fifo = tmp_path / "tsconfig.json"
    __import__("os").mkfifo(fifo)
    assert _load_tsconfig_paths(tmp_path, "tsconfig.json").entries == ()


def test_r6_regular_package_above_namespace_gap_detects_cycles(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": TOML_PY_ON,
            "src/outer/__init__.py": "",
            "src/outer/ns/pkg/__init__.py": "",
            "src/outer/ns/pkg/a.py": "from outer.ns.pkg.sub_a.mod import X\n",
            "src/outer/ns/pkg/b.py": "from outer.ns.pkg.sub_b.leaf import Y\n",
            "src/outer/ns/pkg/types.py": "X = 1\nY = 2\n",
            "src/outer/ns/pkg/sub_a/__init__.py": "",
            "src/outer/ns/pkg/sub_a/mod.py": (
                "from outer.ns.pkg.types import X\n"
                "from outer.ns.pkg.sub_b.leaf import Y\n"
            ),
            "src/outer/ns/pkg/sub_b/__init__.py": "",
            "src/outer/ns/pkg/sub_b/leaf.py": "from outer.ns.pkg.types import Y\n",
            "src/outer/ns/pkg/sub_b/entry.py": "from outer.ns.pkg.sub_a.mod import X\n",
        },
    )
    pkg = _invoke_pkg_blockers(tmp_path, "python-package-cycle")
    cycle_sets = {b.message.split(" (")[0] for b in pkg}
    assert cycle_sets == {
        "package cycle: src/outer/ns/pkg <-> src/outer/ns/pkg/sub_a",
        "package cycle: src/outer/ns/pkg <-> src/outer/ns/pkg/sub_b",
        "package cycle: src/outer/ns/pkg/sub_a <-> src/outer/ns/pkg/sub_b",
        (
            "package cycle: src/outer/ns/pkg <-> src/outer/ns/pkg/sub_a"
            " <-> src/outer/ns/pkg/sub_b"
        ),
    }


@pytest.mark.parametrize(
    ("prefix", "shadow_dir"),
    [
        ("src/", "src/outer/ns1/shadow"),
        ("src/", "src/outer/ns1/mid/ns2/shadow"),
        ("", "outer/ns1/shadow"),
        ("", "outer/ns1/mid/ns2/shadow"),
    ],
)
def test_r6_nested_namespace_gaps_resolve_and_do_not_shadow(
    tmp_path: Path, prefix: str, shadow_dir: str
) -> None:
    base = f"{prefix}outer/ns1/mid/ns2"
    _write_files(
        tmp_path,
        {
            ".code-health.toml": TOML_PY_ON,
            f"{prefix}outer/__init__.py": "",
            f"{prefix}outer/ns1/mid/__init__.py": "",
            f"{base}/leaf_a/__init__.py": "",
            f"{base}/leaf_a/mod.py": (
                "from outer.ns1.mid.ns2.leaf_b.mod import V\nimport shadow.mod\n"
            ),
            f"{base}/leaf_a/internal/helper.py": (
                "from outer.ns1.mid.ns2.leaf_a.mod import W\n"
            ),
            f"{base}/leaf_b/__init__.py": "",
            f"{base}/leaf_b/mod.py": (
                "V = 1\nfrom outer.ns1.mid.ns2.leaf_a.mod import W\n"
            ),
            f"{shadow_dir}/__init__.py": "",
            f"{shadow_dir}/mod.py": "SHADOW = True\n",
            f"{prefix}shadow/__init__.py": "",
            f"{prefix}shadow/mod.py": "REAL = True\n",
            f"{prefix}shadow/back.py": "from outer.ns1.mid.ns2.leaf_a import mod\n",
        },
    )
    pkg = _invoke_pkg_blockers(tmp_path, "python-package-cycle")
    cycle_sets = {b.message.split(" (")[0] for b in pkg}
    assert cycle_sets == {
        f"package cycle: {base}/leaf_a <-> {base}/leaf_b",
        f"package cycle: {base}/leaf_a <-> {prefix}shadow",
    }
    shadow_blocker = next(b for b in pkg if f"{prefix}shadow" in b.message)
    assert f"{base}/leaf_a/mod.py -> {prefix}shadow/mod.py" in shadow_blocker.message


def test_r6_repo_root_init_above_namespace_gap_does_not_shadow(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": TOML_PY_ON,
            "__init__.py": "",
            "ns/leaf_a/__init__.py": "",
            "ns/leaf_a/mod.py": "from ns.leaf_b.mod import V\nimport shadow.mod\n",
            "ns/leaf_b/__init__.py": "",
            "ns/leaf_b/mod.py": "V = 1\nfrom ns.leaf_a.mod import W\n",
            "ns/shadow/__init__.py": "",
            "ns/shadow/mod.py": "SHADOW = True\n",
            "shadow/__init__.py": "",
            "shadow/mod.py": "REAL = True\n",
            "shadow/back.py": "from ns.leaf_a import mod\n",
        },
    )
    pkg = _invoke_pkg_blockers(tmp_path, "python-package-cycle")
    cycle_sets = {b.message.split(" (")[0] for b in pkg}
    assert cycle_sets == {
        "package cycle: ns/leaf_a <-> ns/leaf_b",
        "package cycle: ns/leaf_a <-> shadow",
    }
    shadow_blocker = next(b for b in pkg if "shadow" in b.message)
    assert "ns/leaf_a/mod.py -> shadow/mod.py" in shadow_blocker.message

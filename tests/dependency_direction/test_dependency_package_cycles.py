from __future__ import annotations

from pathlib import Path

import pytest

from code_health.checks.dependency_direction import invoke as dependency_direction
from code_health.checks.dependency_direction.cycles import (
    PackageCycleQuery,
    simple_cycle_sets,
)
from code_health.checks.dependency_direction.python import (
    RULE_NAME,
    _python_init_dirs,
)
from code_health.checks.dependency_direction.python import (
    find_package_cycles as _py_find_cycles,
)
from code_health.checks.dependency_direction.zig import (
    find_package_cycles as _zig_find_cycles,
)
from code_health.cli import main as cli_main
from code_health.core.config import (
    PackageCycleLimits,
    ZigPackageCycleLimits,
    load_config,
    parse_config,
)
from code_health.core.context import load_scan_context
from code_health.core.errors import ExecutionError


def find_package_cycles(
    files: list[str],
    read_text,
    py_init_dirs: set[str],
    limits: PackageCycleLimits,
) -> list:
    return _py_find_cycles(
        PackageCycleQuery(
            files=files,
            read_text=read_text,
            limits=limits,
            init_dirs=py_init_dirs,
        )
    )


def find_zig_package_cycles(
    files: list[str],
    read_text,
    root: Path,
    limits: ZigPackageCycleLimits,
) -> list:
    return _zig_find_cycles(
        PackageCycleQuery(
            files=files,
            read_text=read_text,
            root=root,
            limits=limits,
        )
    )


def _context(repo: Path, raw: dict | None = None):
    return load_scan_context(repo, parse_config(raw or {}))


def _write_files(repo: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _py_context(repo: Path):
    return load_scan_context(repo, load_config(repo))


def _two_pkg_repo(repo: Path, config_toml: str) -> None:
    _write_files(
        repo,
        {
            ".code-health.toml": config_toml,
            "src/pkg_a/__init__.py": "",
            "src/pkg_a/a.py": "from pkg_b.b import VALUE\n",
            "src/pkg_a/d.py": "VALUE = 1\n",
            "src/pkg_b/__init__.py": "",
            "src/pkg_b/b.py": "VALUE = 2\n",
            "src/pkg_b/c.py": "from pkg_a.d import VALUE\n",
        },
    )


def test_package_cycle_detected_when_file_graph_is_acyclic(tmp_path: Path) -> None:
    _two_pkg_repo(tmp_path, "[dependency-direction.python]\npackage-cycles = true\n")

    result = dependency_direction(_py_context(tmp_path))
    file_cycles = [b for b in result.blockers if b.rule == "dependency-cycle"]
    pkg_cycles = [b for b in result.blockers if b.rule == RULE_NAME]

    assert file_cycles == []
    assert len(pkg_cycles) == 1
    assert "src/pkg_a" in pkg_cycles[0].message
    assert "src/pkg_b" in pkg_cycles[0].message
    assert "src/pkg_a/a.py -> src/pkg_b/b.py" in pkg_cycles[0].message
    assert "src/pkg_b/c.py -> src/pkg_a/d.py" in pkg_cycles[0].message


def test_package_cycles_disabled_by_default(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "src/pkg_a/__init__.py": "",
            "src/pkg_a/a.py": "from pkg_b.b import VALUE\n",
            "src/pkg_b/__init__.py": "",
            "src/pkg_b/b.py": "VALUE = 1\n",
            "src/pkg_b/c.py": "import pkg_a.a\n",
        },
    )

    result = dependency_direction(_py_context(tmp_path))
    assert result.blockers == []


def test_package_boundaries_fallback_nested_and_excluded_init(tmp_path: Path) -> None:
    # No __init__.py: parent and child directories are distinct packages.
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                "[dependency-direction.python]\npackage-cycles = true\n"
            ),
            "src/mod_a/x.py": "from mod_a.sub import y\n",
            "src/mod_a/sub/y.py": "VALUE = 1\n",
            "src/mod_a/sub/z.py": "from mod_a import x\n",
        },
    )

    result = dependency_direction(_py_context(tmp_path))
    assert len(result.blockers) == 1
    assert result.blockers[0].rule == RULE_NAME
    assert "src/mod_a <-> src/mod_a/sub" in result.blockers[0].message

    # With physical __init__.py at src/pkg excluded from scan, subdirs without
    # __init__.py stay in src/pkg and do not report a cross-package cycle.
    repo2 = tmp_path / "excluded_init"
    _write_files(
        repo2,
        {
            ".code-health.toml": (
                "[dependency-direction]\n"
                'excludes = ["**/__init__.py"]\n'
                "[dependency-direction.python]\n"
                "package-cycles = true\n"
            ),
            "src/pkg/__init__.py": "",
            "src/pkg/sub_a/a.py": "from pkg.sub_b import b\n",
            "src/pkg/sub_b/b.py": "VALUE = 1\n",
            "src/pkg/sub_b/c.py": "from pkg.sub_a import a\n",
        },
    )
    assert dependency_direction(_py_context(repo2)).blockers == []

    # Nested __init__.py creates a distinct child package boundary.
    repo3 = tmp_path / "nested_init"
    _write_files(
        repo3,
        {
            ".code-health.toml": (
                "[dependency-direction.python]\npackage-cycles = true\n"
            ),
            "src/pkg/__init__.py": "",
            "src/pkg/a.py": "from pkg.sub import b\n",
            "src/pkg/sub/__init__.py": "",
            "src/pkg/sub/b.py": "VALUE = 1\n",
            "src/pkg/sub/c.py": "from pkg import a\n",
        },
    )
    nested_result = dependency_direction(_py_context(repo3))
    assert len(nested_result.blockers) == 1
    assert "src/pkg <-> src/pkg/sub" in nested_result.blockers[0].message


def test_python_init_dirs_prunes_ignored_directories(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "src/pkg/__init__.py": "",
            ".venv/lib/site/__init__.py": "",
            "node_modules/fake/__init__.py": "",
        },
    )
    assert _python_init_dirs(tmp_path) == {"src/pkg"}


def test_type_checking_excluded_and_runtime_imports_kept(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                "[dependency-direction.python]\npackage-cycles = true\n"
            ),
            "src/pkg_a/__init__.py": "",
            "src/pkg_a/a.py": (
                "from typing import TYPE_CHECKING\n"
                "import typing as t\n"
                "if TYPE_CHECKING:\n"
                "    from pkg_b.b import VALUE\n"
                "if t.TYPE_CHECKING:\n"
                "    from pkg_b import b as _b\n"
                "def inside() -> None:\n"
                "    if TYPE_CHECKING:\n"
                "        from pkg_b import c\n"
            ),
            "src/pkg_b/__init__.py": "",
            "src/pkg_b/b.py": "VALUE = 1\n",
            "src/pkg_b/c.py": "from pkg_a import a\n",
        },
    )
    assert dependency_direction(_py_context(tmp_path)).blockers == []

    # Runtime import inside a function counts as an edge.
    _write_files(
        tmp_path,
        {
            "src/pkg_a/a.py": (
                "def load() -> None:\n    from pkg_b.b import VALUE\n    _ = pkg_b.b\n"
            ),
        },
    )
    func_result = dependency_direction(_py_context(tmp_path))
    assert len(func_result.blockers) == 1
    assert func_result.blockers[0].rule == RULE_NAME

    # The else branch of `if TYPE_CHECKING:` is still visited.
    _write_files(
        tmp_path,
        {
            "src/pkg_a/a.py": (
                "import typing\n"
                "if typing.TYPE_CHECKING:\n"
                "    pass\n"
                "else:\n"
                "    from pkg_b.b import VALUE\n"
            ),
        },
    )
    else_result = dependency_direction(_py_context(tmp_path))
    assert len(else_result.blockers) == 1
    assert else_result.blockers[0].rule == RULE_NAME

    # `if not TYPE_CHECKING:` skips the else branch and visits the body.
    _write_files(
        tmp_path,
        {
            "src/pkg_a/a.py": (
                "from typing import TYPE_CHECKING\n"
                "if not TYPE_CHECKING:\n"
                "    pass\n"
                "else:\n"
                "    from pkg_b.b import VALUE\n"
            ),
        },
    )
    assert dependency_direction(_py_context(tmp_path)).blockers == []

    _write_files(
        tmp_path,
        {
            "src/pkg_a/a.py": (
                "from typing import TYPE_CHECKING\n"
                "if not TYPE_CHECKING:\n"
                "    from pkg_b.b import VALUE\n"
            ),
        },
    )
    not_tc_body = dependency_direction(_py_context(tmp_path))
    assert len(not_tc_body.blockers) == 1
    assert not_tc_body.blockers[0].rule == RULE_NAME


def test_relative_imports_and_syntax_error_handling() -> None:
    sources = {
        "src/pkg_a/__init__.py": "",
        "src/pkg_a/a.py": "from . import sibling\nfrom ..pkg_b import mod\n",
        "src/pkg_a/sibling.py": "VALUE = 1\n",
        "src/pkg_b/__init__.py": "",
        "src/pkg_b/mod.py": "VALUE = 2\n",
        "src/pkg_b/back.py": "from ..pkg_a import sibling\n",
        "src/pkg_b/broken.py": "def invalid(:\n",
    }
    init_dirs = {"src/pkg_a", "src/pkg_b"}

    blockers = find_package_cycles(
        sorted(sources), sources.__getitem__, init_dirs, PackageCycleLimits()
    )
    assert len(blockers) == 1
    assert blockers[0].rule == RULE_NAME
    assert "src/pkg_a <-> src/pkg_b" in blockers[0].message

    # Same-package relative import alone does not produce a self-cycle.
    no_cycle = {
        "src/pkg_a/__init__.py": "",
        "src/pkg_a/a.py": "from . import sibling\nfrom ....outside import x\n",
        "src/pkg_a/sibling.py": "from . import a\n",
    }
    assert (
        find_package_cycles(
            sorted(no_cycle), no_cycle.__getitem__, {"src/pkg_a"}, PackageCycleLimits()
        )
        == []
    )


def test_import_from_submodule_reaches_child_package() -> None:
    sources = {
        "src/pkg/__init__.py": "",
        "src/pkg/a.py": "from pkg import sub\n",
        "src/pkg/sub/__init__.py": "",
        "src/pkg/sub/b.py": "from pkg import a\n",
    }
    init_dirs = {"src/pkg", "src/pkg/sub"}

    blockers = find_package_cycles(
        sorted(sources), sources.__getitem__, init_dirs, PackageCycleLimits()
    )
    assert len(blockers) == 1
    assert "src/pkg <-> src/pkg/sub" in blockers[0].message


def test_allow_cycles_exact_unordered_set_semantics(tmp_path: Path) -> None:
    # File-level acyclic graph whose package-level edges are:
    # a->b, b->a, b->c, c->b, a->c.
    # Simple-cycle node sets are exactly {a,b}, {b,c}, and {a,b,c} (not {a,c}).
    files = {
        "src/a/__init__.py": "",
        "src/a/out.py": "import b.leaf\nimport c.leaf\n",
        "src/a/leaf.py": "V = 1\n",
        "src/b/__init__.py": "",
        "src/b/out.py": "import a.leaf\nimport c.leaf\n",
        "src/b/leaf.py": "V = 2\n",
        "src/c/__init__.py": "",
        "src/c/out.py": "import b.leaf\n",
        "src/c/leaf.py": "V = 3\n",
    }
    _write_files(tmp_path, files)
    init_dirs = {"src/a", "src/b", "src/c"}
    file_list = sorted(files)

    def _run(allow: list[list[str]]) -> list[str]:
        blockers = find_package_cycles(
            file_list,
            files.__getitem__,
            init_dirs,
            PackageCycleLimits(package_cycles=True, allow_cycles=allow),
        )
        return [b.message for b in blockers]

    all_msgs = _run([])
    assert len(all_msgs) == 3

    only_ab = _run([["src/b", "src/a"]])
    assert len(only_ab) == 2
    assert any("src/b <-> src/c" in m for m in only_ab)
    assert any("src/a <-> src/b <-> src/c" in m for m in only_ab)

    # Allowing the triple does NOT exempt the 2-node sub-cycles {a,b} and {b,c}.
    only_triple = _run([["src/c", "src/a", "src/b"]])
    assert len(only_triple) == 2
    assert any("src/a <-> src/b (" in m for m in only_triple)
    assert any("src/b <-> src/c (" in m for m in only_triple)

    full_allow = [
        ["src/a", "src/b", "src/c"],
        ["src/a", "src/b"],
        ["src/b", "src/c"],
        ["src/a", "src/c"],
    ]
    assert _run(full_allow) == []

    # Verify config loading normalizes reversed allow-cycles and yields exit 0.
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                "[dependency-direction.python]\n"
                "package-cycles = true\n"
                "allow-cycles = [\n"
                '  ["src/c", "src/a", "src/b"],\n'
                '  ["src/b", "src/a"],\n'
                '  ["src/c", "src/b"],\n'
                "]\n"
            )
        },
    )
    assert dependency_direction(_py_context(tmp_path)).blockers == []


def test_ignore_cycles_excludes_and_cli_exit_codes(tmp_path: Path) -> None:
    _two_pkg_repo(tmp_path, "[dependency-direction.python]\npackage-cycles = true\n")

    assert cli_main(["check", "dependency-direction", str(tmp_path)]) == 1

    # ignore-cycles filters by message substring.
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                "[dependency-direction.python]\n"
                "package-cycles = true\n"
                'ignore-cycles = ["src/pkg_a"]\n'
            )
        },
    )
    assert dependency_direction(_py_context(tmp_path)).blockers == []
    assert cli_main(["check", "dependency-direction", str(tmp_path)]) == 0

    # excludes drops the edge-carrying file and breaks the cycle.
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                "[dependency-direction]\n"
                'excludes = ["src/pkg_b/c.py"]\n'
                "[dependency-direction.python]\n"
                "package-cycles = true\n"
            )
        },
    )
    assert dependency_direction(_py_context(tmp_path)).blockers == []


def test_simple_cycle_sets_prunes_dag_and_separates_sccs() -> None:
    dag: dict[str, set[str]] = {}
    for layer in range(32):
        nxt_a = f"n{layer + 1}_a"
        nxt_b = f"n{layer + 1}_b"
        dag[f"n{layer}_a"] = {nxt_a, nxt_b}
        dag[f"n{layer}_b"] = {nxt_a, nxt_b}
    assert simple_cycle_sets(dag, limit=10) == {}

    disjoint = {
        "a": {"b", "x"},
        "b": {"a"},
        "c": {"c"},
        "x": {"y"},
        "y": {"x"},
    }
    cycles = simple_cycle_sets(disjoint)
    assert set(cycles) == {frozenset({"a", "b"}), frozenset({"x", "y"})}


def _write_zig(repo: Path, rel: str, content: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def test_parent_and_child_directories_form_package_cycle(tmp_path: Path) -> None:
    _write_zig(tmp_path, "src/root.zig", 'const mod = @import("sub/mod.zig");\n')
    _write_zig(tmp_path, "src/sub/mod.zig", "pub const ok = true;\n")
    _write_zig(tmp_path, "src/sub/other.zig", 'const root = @import("../root.zig");\n')

    result = dependency_direction(
        _context(tmp_path, {"dependency-direction": {"zig": {"package-cycles": True}}})
    )
    assert [blocker.rule for blocker in result.blockers] == ["zig-package-cycle"]
    message = result.blockers[0].message
    assert "src <-> src/sub" in message


def test_test_blocks_excluded_by_default_and_handle_braces_in_strings(
    tmp_path: Path,
) -> None:
    _write_zig(tmp_path, "src/alpha/a.zig", "pub const x = 1;\n")
    _write_zig(
        tmp_path,
        "src/beta/b.zig",
        "\n".join(
            [
                'const a = @import("../alpha/a.zig");',
                "pub const y = a.x;",
                "",
            ]
        ),
    )
    _write_zig(
        tmp_path,
        "src/alpha/tests.zig",
        "\n".join(
            [
                'test "cross" {',
                '    const closing = "}";',
                "    _ = closing;",
                '    _ = @import("../beta/b.zig");',
                "}",
                "test {",
                '    _ = @import("../beta/b.zig");',
                "}",
                "",
            ]
        ),
    )
    files = ["src/alpha/a.zig", "src/alpha/tests.zig", "src/beta/b.zig"]

    def read_text(rel: str) -> str:
        return (tmp_path / rel).read_text(encoding="utf-8")

    default_blockers = find_zig_package_cycles(
        files, read_text, tmp_path, ZigPackageCycleLimits(package_cycles=True)
    )
    assert default_blockers == []

    included_blockers = find_zig_package_cycles(
        files,
        read_text,
        tmp_path,
        ZigPackageCycleLimits(package_cycles=True, include_zig_tests=True),
    )
    assert len(included_blockers) == 1
    assert included_blockers[0].rule == "zig-package-cycle"
    assert "src/alpha/tests.zig -> src/beta/b.zig" in included_blockers[0].message


def test_build_zig_add_module_mapping_resolves_imports(tmp_path: Path) -> None:
    _write_zig(
        tmp_path,
        "build.zig",
        "\n".join(
            [
                "pub fn build(b: *std.Build) void {",
                '    const m = b.addModule("webkit_abi", .{',
                '        .root_source_file = b.path("src/host/webkit.zig"),',
                "    });",
                '    _ = b.addModule("cwd_mod", .{',
                "        .root_source_file = .{",
                '            .cwd_relative = "./src/host/cwd.zig",',
                "        },",
                "    });",
                "    _ = m;",
                "}",
                "",
            ]
        ),
    )
    _write_zig(tmp_path, "src/host/webkit.zig", "pub const ok = true;\n")
    _write_zig(tmp_path, "src/host/cwd.zig", "pub const ok = true;\n")
    _write_zig(tmp_path, "src/host/other.zig", 'const a = @import("../a/mod.zig");\n')
    _write_zig(tmp_path, "src/a/mod.zig", 'const w = @import("webkit_abi");\n')
    _write_zig(tmp_path, "src/a/cwd_use.zig", 'const c = @import("cwd_mod");\n')

    result = dependency_direction(
        _context(
            tmp_path,
            {
                "dependency-direction": {
                    "excludes": ["src/a/cwd_use.zig"],
                    "zig": {"package-cycles": True},
                }
            },
        )
    )
    assert len(result.blockers) == 1
    assert result.blockers[0].rule == "zig-package-cycle"
    assert "src/host/webkit.zig" in result.blockers[0].message

    cwd_only = find_zig_package_cycles(
        [
            "src/host/cwd.zig",
            "src/host/other.zig",
            "src/a/mod.zig",
            "src/a/cwd_use.zig",
        ],
        lambda rel: (tmp_path / rel).read_text(encoding="utf-8"),
        tmp_path,
        ZigPackageCycleLimits(package_cycles=True),
    )
    assert len(cwd_only) == 1
    assert "src/host/cwd.zig" in cwd_only[0].message
    assert "src/host/webkit.zig" not in cwd_only[0].message


def test_allow_cycles_exact_set_matching(tmp_path: Path) -> None:
    _write_zig(tmp_path, "src/a/a.zig", 'const b = @import("../b/b.zig");\n')
    _write_zig(
        tmp_path,
        "src/b/b.zig",
        'const a = @import("../a/a.zig");\nconst c = @import("../c/c.zig");\n',
    )
    _write_zig(tmp_path, "src/c/c.zig", 'const b = @import("../b/b.zig");\n')
    _write_zig(tmp_path, "src/a/x.zig", "pub const x = 1;\n")
    _write_zig(tmp_path, "src/c/y.zig", 'const x = @import("../a/x.zig");\n')
    # Separate graph edges: a<->b, b<->c, plus c->a forming {a, b, c} cycle.
    files = [
        "src/a/a.zig",
        "src/a/x.zig",
        "src/b/b.zig",
        "src/c/c.zig",
        "src/c/y.zig",
    ]

    def read_text(rel: str) -> str:
        return (tmp_path / rel).read_text(encoding="utf-8")

    only_triple = find_zig_package_cycles(
        files,
        read_text,
        tmp_path,
        ZigPackageCycleLimits(
            package_cycles=True,
            allow_cycles=[["src/a", "src/b", "src/c"]],
        ),
    )
    assert [blocker.rule for blocker in only_triple] == [
        "zig-package-cycle",
        "zig-package-cycle",
    ]
    assert "src/a <-> src/b" in only_triple[0].message
    assert "src/b <-> src/c" in only_triple[1].message

    allow_all = find_zig_package_cycles(
        files,
        read_text,
        tmp_path,
        ZigPackageCycleLimits(
            package_cycles=True,
            allow_cycles=[
                ["src/a", "src/b", "src/c"],
                ["src/a", "src/b"],
                ["src/b", "src/c"],
            ],
        ),
    )
    assert allow_all == []


def test_ignore_cycles_and_file_level_check_stay_independent(tmp_path: Path) -> None:
    _write_zig(tmp_path, "src/a/mod.zig", 'const b = @import("../b/mod.zig");\n')
    _write_zig(tmp_path, "src/b/mod.zig", 'const a = @import("../a/mod.zig");\n')

    ignored_pkg = dependency_direction(
        _context(
            tmp_path,
            {
                "dependency-direction": {
                    "zig": {
                        "package-cycles": True,
                        "ignore-cycles": ["src/a <-> src/b"],
                    }
                }
            },
        )
    )
    assert [blocker.rule for blocker in ignored_pkg.blockers] == ["dependency-cycle"]

    ignored_file = dependency_direction(
        _context(
            tmp_path,
            {
                "dependency-direction": {
                    "ignore-cycles": ["src/a/mod.zig"],
                    "zig": {"package-cycles": True},
                }
            },
        )
    )
    assert [blocker.rule for blocker in ignored_file.blockers] == ["zig-package-cycle"]


def test_comment_and_string_test_header_do_not_hide_production_import(
    tmp_path: Path,
) -> None:
    _write_zig(tmp_path, "src/alpha/a.zig", "pub const x = 1;\n")
    _write_zig(tmp_path, "src/beta/b.zig", 'const a = @import("../alpha/a.zig");\n')
    _write_zig(
        tmp_path,
        "src/alpha/comment_case.zig",
        "\n".join(
            [
                "// test {",
                'const b = @import("../beta/b.zig");',
                "pub const z = b;",
                "",
            ]
        ),
    )
    _write_zig(
        tmp_path,
        "src/alpha/string_case.zig",
        "\n".join(
            [
                'const s = "test {";',
                "pub const keep = s;",
                'const b = @import("../beta/b.zig");',
                "pub const z = b;",
                "",
            ]
        ),
    )

    def read_text(rel: str) -> str:
        return (tmp_path / rel).read_text(encoding="utf-8")

    for edge_file in ("src/alpha/comment_case.zig", "src/alpha/string_case.zig"):
        blockers = find_zig_package_cycles(
            ["src/alpha/a.zig", edge_file, "src/beta/b.zig"],
            read_text,
            tmp_path,
            ZigPackageCycleLimits(package_cycles=True),
        )
        assert len(blockers) == 1
        assert blockers[0].rule == "zig-package-cycle"
        assert f"{edge_file} -> src/beta/b.zig" in blockers[0].message


def _assert_zig_edge_blocked_or_not(
    tmp_path: Path,
    edge_source: str,
    edge_name: str = "edge.zig",
    *,
    include_tests: bool = False,
) -> list[object]:
    _write_zig(tmp_path, "src/alpha/a.zig", "pub const x = 1;\n")
    _write_zig(tmp_path, "src/beta/b.zig", 'const a = @import("../alpha/a.zig");\n')
    _write_zig(tmp_path, f"src/alpha/{edge_name}", edge_source)
    rel = f"src/alpha/{edge_name}"
    return find_zig_package_cycles(
        ["src/alpha/a.zig", rel, "src/beta/b.zig"],
        lambda p: (tmp_path / p).read_text(encoding="utf-8"),
        tmp_path,
        ZigPackageCycleLimits(package_cycles=True, include_zig_tests=include_tests),
    )


def test_test_block_brace_in_string_does_not_leak_trailing_import(
    tmp_path: Path,
) -> None:
    blockers = _assert_zig_edge_blocked_or_not(
        tmp_path,
        'test "quoted brace" {\n'
        '    const s = "}";\n'
        "    _ = s;\n"
        '    _ = @import("../beta/b.zig");\n'
        "}\n",
    )
    assert blockers == []


def test_test_block_brace_literals_and_comments(tmp_path: Path) -> None:
    # Char literal closing brace inside test block must not leak trailing @import.
    assert (
        _assert_zig_edge_blocked_or_not(
            tmp_path,
            "test \"char close brace\" {\n    const c: u8 = '}';\n    _ = c;\n"
            '    _ = @import("../beta/b.zig");\n}\n',
        )
        == []
    )
    # Multiline string brace inside test block must not leak trailing @import.
    assert (
        _assert_zig_edge_blocked_or_not(
            tmp_path,
            'test "multiline string brace" {\n'
            + r"    const s = \\};"
            + "\n"
            + "    _ = s;\n"
            '    _ = @import("../beta/b.zig");\n}\n',
        )
        == []
    )
    # Char literal opening brace must not swallow production import after block.
    open_blockers = _assert_zig_edge_blocked_or_not(
        tmp_path,
        "test \"char open brace\" {\n    const c: u8 = '{';\n    _ = c;\n}\n"
        'const b = @import("../beta/b.zig");\npub const z = b;\n',
    )
    assert len(open_blockers) == 1
    assert "src/alpha/edge.zig -> src/beta/b.zig" in open_blockers[0].message
    # Include-tests mode collects @import inside test blocks regardless of char braces.
    included = _assert_zig_edge_blocked_or_not(
        tmp_path,
        "test \"included\" {\n    const o: u8 = '{';\n    const c: u8 = '}';\n"
        "    _ = o;\n    _ = c;\n"
        '    _ = @import("../beta/b.zig");\n}\n',
        include_tests=True,
    )
    assert len(included) == 1 and included[0].rule == "zig-package-cycle"


def test_zig_subpackage_cycle_without_file_cycle(tmp_path: Path) -> None:
    _write_zig(tmp_path, "src/alpha/one.zig", 'const b = @import("../beta/b.zig");\n')
    _write_zig(tmp_path, "src/beta/b.zig", "pub const x = 1;\n")
    _write_zig(tmp_path, "src/beta/c.zig", 'const d = @import("../alpha/d.zig");\n')
    _write_zig(tmp_path, "src/alpha/d.zig", "pub const y = 2;\n")
    result = dependency_direction(
        _context(tmp_path, {"dependency-direction": {"zig": {"package-cycles": True}}})
    )
    assert [blocker.rule for blocker in result.blockers] == ["zig-package-cycle"]
    msg = result.blockers[0].message
    assert "src/alpha <-> src/beta" in msg
    assert "src/alpha/one.zig -> src/beta/b.zig" in msg
    assert "src/beta/c.zig -> src/alpha/d.zig" in msg


def test_simple_cycle_sets_scale_and_budget() -> None:
    k11_nodes = [f"k{i:02d}" for i in range(11)]
    k11 = {u: {v for v in k11_nodes if v != u} for u in k11_nodes}
    assert len(simple_cycle_sets(k11)) == 2036
    ring1000 = {f"r{i:04d}": {f"r{(i + 1) % 1000:04d}"} for i in range(1000)}
    cycles = simple_cycle_sets(ring1000)
    assert len(cycles) == 1 and len(next(iter(cycles))) == 1000
    ring450 = {f"s{i:03d}": {f"s{(i + 1) % 450:03d}"} for i in range(450)}
    assert len(simple_cycle_sets(ring450, limit=100)) == 1
    with pytest.raises(ExecutionError):
        simple_cycle_sets(k11, limit=10)


def test_zig_member_test_and_fake_imports_ignored(tmp_path: Path) -> None:
    kept = _assert_zig_edge_blocked_or_not(
        tmp_path / "member",
        'const x = a.test {\n    .f = @import("../beta/b.zig"),\n};\n',
    )
    assert len(kept) == 1 and kept[0].rule == "zig-package-cycle"
    fake = _assert_zig_edge_blocked_or_not(
        tmp_path / "fake",
        '// @import("../beta/b.zig")\nconst s = "@import(\\"../beta/b.zig\\")";\n',
    )
    assert fake == []


def test_build_dir_init_py_not_pruned(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "build/__init__.py": "",
            "build/sub/__init__.py": "",
            "build/entry.py": "from build.sub.mod import mod\n",
            "build/sub/mod.py": "",
        },
    )
    assert "build" in _python_init_dirs(tmp_path)
    result = dependency_direction(
        _context(
            tmp_path,
            {
                "common": {"excludes": []},
                "dependency-direction": {"python": {"package-cycles": True}},
            },
        )
    )
    assert all(b.rule != "python-package-cycle" for b in result.blockers)


def test_absolute_import_does_not_resolve_sibling_in_package(tmp_path: Path) -> None:
    # src/a/main.py "import b" must resolve to src/b (root importable module/package),
    # not src/a/b.py inside the same package a.
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                "[dependency-direction.python]\npackage-cycles = true\n"
            ),
            "src/a/__init__.py": "",
            "src/a/main.py": "import b.mod\n",
            "src/a/b.py": "VALUE = 1\n",
            "src/b/__init__.py": "",
            "src/b/mod.py": "from a.main import thing\n",
        },
    )
    # With PYTHONPATH=src semantics, b.mod is package src/b, so src/b/mod.py importing
    # a.main creates package cycle between src/a and src/b. If import b wrongly hit
    # src/a/b.py, there would be no cycle (same package).
    result = dependency_direction(_py_context(tmp_path))
    pkg_blockers = [b for b in result.blockers if b.rule == "python-package-cycle"]
    assert len(pkg_blockers) == 1
    assert "src/a" in pkg_blockers[0].message and "src/b" in pkg_blockers[0].message


def test_nested_config_package_cycles_false_does_not_disable_root(
    tmp_path: Path,
) -> None:
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                "[dependency-direction.python]\npackage-cycles = true\n"
            ),
            "src/a/__init__.py": "",
            "src/a/a.py": "import b.b\n",
            "src/b/__init__.py": "",
            "src/b/b.py": "import a.a\n",
            "legacy/.code-health.toml": (
                "[dependency-direction.python]\npackage-cycles = false\n"
            ),
        },
    )
    result = dependency_direction(load_scan_context(tmp_path, load_config(tmp_path)))
    assert [b.rule for b in result.blockers].count("python-package-cycle") == 1

    # Nested allow-cycles does not whitelist cycles found from root-layer sources.
    (tmp_path / "src" / ".code-health.toml").write_text(
        '[dependency-direction.python]\nallow-cycles = [["a", "b"]]\n',
        encoding="utf-8",
    )
    # Both src/a and src/b are governed by src/ layer, so nested whitelist
    # applies to them.
    assert all(
        b.rule != "python-package-cycle"
        for b in dependency_direction(
            load_scan_context(tmp_path, load_config(tmp_path))
        ).blockers
    )
    # Cross-layer cycle (root module x <-> src/a): src/ whitelist for ["..", "a"]
    # resolves inside src's rebased chain to [".", "src/a"], i.e. the root package
    # `"."` and `src/a`. Even a whitelist naming that pair does not match a cycle
    # that crosses config layers, so it must still be reported.
    _write_files(
        tmp_path,
        {
            "x.py": "import src.a.a\n",
            "src/a/a.py": "import x\n",
            "src/.code-health.toml": (
                '[dependency-direction.python]\nallow-cycles = [["..", "a"]]\n'
            ),
        },
    )
    msgs = [
        b
        for b in dependency_direction(
            load_scan_context(tmp_path, load_config(tmp_path))
        ).blockers
        if b.rule == "python-package-cycle"
    ]
    assert any(b.path == "x.py" or ". <-> src/a" in b.message for b in msgs), msgs


def test_layer_includes_scope_only_their_own_package_sources(tmp_path: Path) -> None:
    """Layer-specific excludes/limits (include-zig-tests, tsconfig) stay per-source."""
    _write_files(
        tmp_path,
        {
            ".code-health.toml": (
                "[dependency-direction.python]\npackage-cycles = true\n"
            ),
            "sub/.code-health.toml": (
                '[dependency-direction]\nexcludes = ["**/c/**"]\n'
            ),
            "src/a/__init__.py": "",
            "src/a/a.py": "import b.b\n",
            "src/b/__init__.py": "",
            "src/b/b.py": "import a.a\n",
            "sub/c/__init__.py": "",
            "sub/c/c.py": "import sub.d.d\n",
            "sub/d/__init__.py": "",
            "sub/d/d.py": "import sub.c.c\n",
        },
    )
    result = dependency_direction(load_scan_context(tmp_path, load_config(tmp_path)))
    pkg = [b for b in result.blockers if b.rule == "python-package-cycle"]
    # sub/c is excluded by sub/ layer's own excludes; root src/a<->src/b remains.
    assert len(pkg) == 1
    assert "src/a" in pkg[0].message


def test_zig_build_module_ignores_comments(tmp_path: Path) -> None:
    from code_health.checks.dependency_direction.zig import _parse_build_zig_modules

    _write_files(
        tmp_path,
        {
            "build.zig": (
                '// _ = b.addModule("fake", .{\n'
                '//   .root_source_file = b.path("src/fake.zig") });\n'
                '/* _ = b.addModule("fake2", .{\n'
                '   .root_source_file = b.path("src/fake2.zig") }); */\n'
                '_ = b.addModule("real", .{\n'
                '  .root_source_file = b.path("src/real.zig") });\n'
            )
        },
    )
    assert _parse_build_zig_modules(tmp_path) == {"real": "src/real.zig"}


def test_package_cycle_format_shows_witness_chain_and_all_edges() -> None:
    from code_health.checks.dependency_direction.cycles import (
        CycleEvidence,
        format_cycle_blockers,
    )

    cs = frozenset({"pkg/a", "pkg/b", "pkg/c"})
    msgs = format_cycle_blockers(
        "zig-package-cycle",
        [cs],
        CycleEvidence(
            witnesses={cs: ["pkg/a", "pkg/c", "pkg/b", "pkg/a"]},
            pkg_files={"pkg/a": ["pkg/a/x.zig"]},
            pkg_file_pairs={
                cs: [
                    ("pkg/a/x.zig", "pkg/c/y.zig"),
                    ("pkg/c/y.zig", "pkg/b/z.zig"),
                    ("pkg/b/z.zig", "pkg/a/w.zig"),
                ]
            },
        ),
        [],
    )
    assert "pkg/c/y.zig -> pkg/b/z.zig" in msgs[0].message
    assert "pkg/b/z.zig -> pkg/a/w.zig" in msgs[0].message
    assert "chain: pkg/a -> pkg/c -> pkg/b -> pkg/a" in msgs[0].message


def _invoke_toml_repo(tmp_path: Path):
    return dependency_direction(load_scan_context(tmp_path, load_config(tmp_path)))


def test_utf8_bom_python_files_keep_package_import_edges(tmp_path: Path) -> None:
    """UTF-8 BOM must be stripped before `ast.parse` so package edges survive."""
    _two_pkg_repo(tmp_path, "[dependency-direction.python]\npackage-cycles = true\n")
    # Overwrite one side of the package cycle with a BOM-prefixed source file.
    (tmp_path / "src" / "pkg_a" / "a.py").write_bytes(
        b"\xef\xbb\xbffrom pkg_b.b import VALUE\n"
    )

    result = dependency_direction(_py_context(tmp_path))
    assert [b.rule for b in result.blockers].count(RULE_NAME) == 1

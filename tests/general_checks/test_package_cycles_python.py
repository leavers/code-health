from __future__ import annotations

from pathlib import Path

from code_health.checks.dependency_direction import invoke as dependency_direction
from code_health.checks.dependency_direction.python import (
    RULE_NAME,
    find_package_cycles,
)
from code_health.cli import main as cli_main
from code_health.core.config import PackageCycleLimits, load_config
from code_health.core.context import load_scan_context


def _write_files(repo: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _context(repo: Path):
    return load_scan_context(repo, load_config(repo))


def _two_pkg_repo(repo: Path, config_toml: str) -> None:
    _write_files(
        repo,
        {
            ".code-health.toml": config_toml,
            "src/pkg_a/__init__.py": "",
            "src/pkg_a/a.py": "import pkg_b.b\n",
            "src/pkg_a/d.py": "VALUE = 1\n",
            "src/pkg_b/__init__.py": "",
            "src/pkg_b/b.py": "VALUE = 2\n",
            "src/pkg_b/c.py": "from pkg_a.d import VALUE\n",
        },
    )


def test_package_cycle_detected_when_file_graph_is_acyclic(tmp_path: Path) -> None:
    _two_pkg_repo(tmp_path, "[dependency-direction.python]\npackage-cycles = true\n")

    result = dependency_direction(_context(tmp_path))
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
            "src/pkg_a/a.py": "import pkg_b.b\n",
            "src/pkg_b/__init__.py": "",
            "src/pkg_b/b.py": "VALUE = 1\n",
            "src/pkg_b/c.py": "import pkg_a.a\n",
        },
    )

    result = dependency_direction(_context(tmp_path))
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

    result = dependency_direction(_context(tmp_path))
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
    assert dependency_direction(_context(repo2)).blockers == []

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
    nested_result = dependency_direction(_context(repo3))
    assert len(nested_result.blockers) == 1
    assert "src/pkg <-> src/pkg/sub" in nested_result.blockers[0].message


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
                "    import pkg_b.b\n"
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
    assert dependency_direction(_context(tmp_path)).blockers == []

    # Runtime import inside a function counts as an edge.
    _write_files(
        tmp_path,
        {
            "src/pkg_a/a.py": (
                "def load() -> None:\n    import pkg_b.b\n    _ = pkg_b.b\n"
            ),
        },
    )
    func_result = dependency_direction(_context(tmp_path))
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
                "    import pkg_b.b\n"
            ),
        },
    )
    else_result = dependency_direction(_context(tmp_path))
    assert len(else_result.blockers) == 1
    assert else_result.blockers[0].rule == RULE_NAME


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
    assert dependency_direction(_context(tmp_path)).blockers == []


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
    assert dependency_direction(_context(tmp_path)).blockers == []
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
    assert dependency_direction(_context(tmp_path)).blockers == []

from __future__ import annotations

from pathlib import Path

from code_health.checks.dependency_direction import invoke as dependency_direction
from code_health.checks.dependency_direction.zig import find_package_cycles
from code_health.core.config import ZigPackageCycleLimits, load_config, parse_config
from code_health.core.context import load_scan_context


def _write(repo: Path, rel: str, content: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _context(repo: Path, raw: dict | None = None):
    config = parse_config(raw) if raw is not None else load_config(repo)
    return load_scan_context(repo, config)


def test_subpackage_cycle_without_file_cycle(tmp_path: Path) -> None:
    _write(tmp_path, "src/alpha/one.zig", 'const b = @import("../beta/b.zig");\n')
    _write(tmp_path, "src/alpha/d.zig", "pub const value = 1;\n")
    _write(tmp_path, "src/beta/b.zig", "pub const item = 2;\n")
    _write(tmp_path, "src/beta/c.zig", 'const d = @import("../alpha/d.zig");\n')

    result = dependency_direction(
        _context(tmp_path, {"dependency-direction": {"zig": {"package-cycles": True}}})
    )
    rules = [blocker.rule for blocker in result.blockers]
    assert rules == ["zig-package-cycle"]
    message = result.blockers[0].message
    assert "src/alpha" in message
    assert "src/beta" in message
    assert "src/alpha/one.zig -> src/beta/b.zig" in message
    assert "src/beta/c.zig -> src/alpha/d.zig" in message


def test_parent_and_child_directories_form_package_cycle(tmp_path: Path) -> None:
    _write(tmp_path, "src/root.zig", 'const mod = @import("sub/mod.zig");\n')
    _write(tmp_path, "src/sub/mod.zig", "pub const ok = true;\n")
    _write(tmp_path, "src/sub/other.zig", 'const root = @import("../root.zig");\n')

    result = dependency_direction(
        _context(tmp_path, {"dependency-direction": {"zig": {"package-cycles": True}}})
    )
    assert [blocker.rule for blocker in result.blockers] == ["zig-package-cycle"]
    message = result.blockers[0].message
    assert "src <-> src/sub" in message


def test_test_blocks_excluded_by_default_and_handle_braces_in_strings(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "src/alpha/a.zig", "pub const x = 1;\n")
    _write(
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
    _write(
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

    default_blockers = find_package_cycles(
        files, read_text, tmp_path, ZigPackageCycleLimits(package_cycles=True)
    )
    assert default_blockers == []

    included_blockers = find_package_cycles(
        files,
        read_text,
        tmp_path,
        ZigPackageCycleLimits(package_cycles=True, include_zig_tests=True),
    )
    assert len(included_blockers) == 1
    assert included_blockers[0].rule == "zig-package-cycle"
    assert "src/alpha/tests.zig -> src/beta/b.zig" in included_blockers[0].message


def test_test_block_brace_in_string_does_not_leak_trailing_import(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "src/alpha/a.zig", "pub const x = 1;\n")
    _write(tmp_path, "src/beta/b.zig", 'const a = @import("../alpha/a.zig");\n')
    _write(
        tmp_path,
        "src/alpha/edge.zig",
        "\n".join(
            [
                'test "quoted brace" {',
                '    const s = "}";',
                '    const ignored = @import("../beta/b.zig");',
                "    _ = s;",
                "    _ = ignored;",
                "}",
                "",
            ]
        ),
    )
    files = ["src/alpha/a.zig", "src/alpha/edge.zig", "src/beta/b.zig"]

    def read_text(rel: str) -> str:
        return (tmp_path / rel).read_text(encoding="utf-8")

    blockers = find_package_cycles(
        files, read_text, tmp_path, ZigPackageCycleLimits(package_cycles=True)
    )
    assert blockers == []


def test_build_zig_add_module_mapping_resolves_imports(tmp_path: Path) -> None:
    _write(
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
    _write(tmp_path, "src/host/webkit.zig", "pub const ok = true;\n")
    _write(tmp_path, "src/host/cwd.zig", "pub const ok = true;\n")
    _write(tmp_path, "src/host/other.zig", 'const a = @import("../a/mod.zig");\n')
    _write(tmp_path, "src/a/mod.zig", 'const w = @import("webkit_abi");\n')
    _write(tmp_path, "src/a/cwd_use.zig", 'const c = @import("cwd_mod");\n')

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

    cwd_only = find_package_cycles(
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
    _write(tmp_path, "src/a/a.zig", 'const b = @import("../b/b.zig");\n')
    _write(
        tmp_path,
        "src/b/b.zig",
        'const a = @import("../a/a.zig");\nconst c = @import("../c/c.zig");\n',
    )
    _write(tmp_path, "src/c/c.zig", 'const b = @import("../b/b.zig");\n')
    _write(tmp_path, "src/a/x.zig", "pub const x = 1;\n")
    _write(tmp_path, "src/c/y.zig", 'const x = @import("../a/x.zig");\n')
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

    only_triple = find_package_cycles(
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

    allow_all = find_package_cycles(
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
    _write(tmp_path, "src/a/mod.zig", 'const b = @import("../b/mod.zig");\n')
    _write(tmp_path, "src/b/mod.zig", 'const a = @import("../a/mod.zig");\n')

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

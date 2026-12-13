from __future__ import annotations

from pathlib import Path

from code_health.checks.comment_coverage import invoke as comment_coverage
from code_health.checks.parameter_sanity import invoke as parameter_sanity
from code_health.core.config import parse_config
from code_health.core.context import load_scan_context
from code_health.core.report import build_report, exit_code
from code_health.dimensions import DIMENSIONS, run_dimensions


def _context(repo: Path, raw: dict | None = None):
    return load_scan_context(repo, parse_config(raw or {}))


def _parameter_context(repo: Path):
    return _context(
        repo,
        {
            "parameter-sanity": {
                "includes": ["src/**/*.py", "src/**/*.ts", "src/**/*.zig"]
            }
        },
    )


def test_comment_coverage_requires_python_docstring_and_emits_blocker(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text(
        "def work():\n    return 1\n", encoding="utf-8"
    )
    (tmp_path / "src" / "b.py").write_text(
        'def work():\n    """Do work."""\n    return 1\n', encoding="utf-8"
    )

    result = comment_coverage(_context(tmp_path))

    assert [b.path for b in result.blockers] == ["src/a.py"]
    assert result.blockers[0].rule == "comment-coverage"
    report = build_report("comment-coverage", tmp_path, {"comment-coverage": result})
    assert exit_code(report) == 1


def test_comment_coverage_checks_zig_containers_and_respects_excludes(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_skip.py").write_text(
        "def skipped():\n    return 1\n", encoding="utf-8"
    )
    (tmp_path / "src" / "bad.zig").write_text(
        "pub const First = struct {\n"
        "    const Private = struct {\n"
        "        value: u8,\n"
        "        pub var offset: c_int = 0;\n"
        "    };\n"
        "};\n"
        "pub const Second = union(enum) {\n"
        "    value: u8,\n"
        "    const Kind = enum { a };\n"
        "};\n",
        encoding="utf-8",
    )

    ctx = _context(tmp_path, {"comment-coverage": {"excludes": ["tests/**"]}})
    result = comment_coverage(ctx)

    assert [(b.unit, b.message) for b in result.blockers] == [
        ("First", "struct has no `///`"),
        ("First.Private", "struct has no `///`"),
        ("First.Private.value", "field has no `///`"),
        ("First.Private.offset", "member has no `///`"),
        ("Second", "union has no `///`"),
        ("Second.value", "field has no `///`"),
        ("Second.Kind", "enum has no `///`"),
        ("Second.Kind.a", "field has no `///`"),
    ]


def test_comment_coverage_incomplete_parse_returns_exit_4(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "broken.py").write_text("def broken(:\n", encoding="utf-8")

    result = comment_coverage(_context(tmp_path))

    assert result.coverage is not None
    assert result.coverage.missing == ["src/broken.py"]
    report = build_report("comment-coverage", tmp_path, {"comment-coverage": result})
    assert exit_code(report) == 4


def test_parameter_sanity_reports_same_type_across_languages(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "sample.py").write_text(
        "def build(width: int, height: int, depth: int):\n"
        '    return {"width": width, "height": height, "depth": depth}\n',
        encoding="utf-8",
    )
    (tmp_path / "src" / "sample.ts").write_text(
        "function build(width: number, height: number, depth: number) {\n"
        "    return { width, height, depth };\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "sample.zig").write_text(
        "fn build(width: i32, height: i32, depth: i32) void {\n"
        "    const options = .{ .width = width, .height = height, .depth = depth };\n"
        "    _ = options;\n"
        "}\n",
        encoding="utf-8",
    )

    result = parameter_sanity(_parameter_context(tmp_path))

    assert len(result.blockers) == 3
    messages = [b.message for b in result.blockers]
    assert any("keyword-only" in msg for msg in messages)
    assert any("options object" in msg for msg in messages)
    assert any("options struct" in msg for msg in messages)


def test_parameter_sanity_checks_call_sites_outside_declaration_includes(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "sample.py").write_text(
        "def render(text: str, extreme: bool):\n"
        "    result = text\n"
        "    if extreme:\n"
        "        result = result.upper()\n"
        "    return result\n\n"
        'render("a", False)\n',
        encoding="utf-8",
    )
    (tmp_path / "tests" / "caller.py").write_text(
        'from src.sample import render\nrender("b", True)\n', encoding="utf-8"
    )

    assert parameter_sanity(_parameter_context(tmp_path)).blockers == []

    (tmp_path / "tests" / "caller.py").write_text(
        'from src.sample import render\nrender("b", False)\n', encoding="utf-8"
    )
    result = parameter_sanity(_parameter_context(tmp_path))
    assert len(result.blockers) == 1
    assert "extreme" in result.blockers[0].message


def test_parameter_sanity_incomplete_parse_returns_exit_4(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "broken.py").write_text("def broken(:\n", encoding="utf-8")

    result = parameter_sanity(_parameter_context(tmp_path))

    assert result.coverage is not None
    assert result.coverage.missing == ["src/broken.py"]
    report = build_report("parameter-sanity", tmp_path, {"parameter-sanity": result})
    assert exit_code(report) == 4


def test_parameter_sanity_allows_valid_zig_opaque_and_extern_declarations(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "ffi.zig").write_text(
        "pub const Session = opaque {};\npub extern fn soup_session_new() *Session;\n",
        encoding="utf-8",
    )

    result = parameter_sanity(
        _context(tmp_path, {"parameter-sanity": {"includes": ["src/**/*.zig"]}})
    )
    assert result.coverage is not None
    assert result.coverage.missing == []
    assert result.blockers == []


def test_dimensions_discovers_and_runs_registered_checks(tmp_path: Path) -> None:
    assert {"parameter-sanity", "comment-coverage"} <= set(DIMENSIONS)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")

    ctx = _context(tmp_path)
    results = run_dimensions(ctx, ("parameter-sanity", "comment-coverage"))
    report = build_report("check", tmp_path, results)
    assert exit_code(report) == 1
    assert len(results["comment-coverage"].blockers) == 1
    assert results["parameter-sanity"].blockers == []

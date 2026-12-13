from __future__ import annotations

from pathlib import Path

from code_health.checks.readability import invoke as readability
from code_health.core.config import parse_config
from code_health.core.context import load_scan_context
from code_health.core.report import build_report, exit_code


def _context(repo: Path, raw: dict | None = None):
    return load_scan_context(repo, parse_config(raw or {}))


def test_readability_reports_long_function_and_file_size(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    body = "\n".join(f"    value_{index} = {index}" for index in range(90))
    (tmp_path / "src" / "a.py").write_text(f"def work():\n{body}\n", encoding="utf-8")

    result = readability(_context(tmp_path))
    assert any(b.rule == "function-size" for b in result.blockers)

    small_limit_ctx = _context(
        tmp_path, {"readability": {"max-file-nonblank-lines": 20}}
    )
    small_result = readability(small_limit_ctx)
    assert any(b.rule == "file-size" for b in small_result.blockers)


def test_readability_reports_complexity_nesting_and_parameters(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    branches = []
    for _ in range(4):
        branches.extend(
            [
                "    if flag:",
                "        if flag:",
                "            if flag:",
                "                return 1",
            ]
        )
    (tmp_path / "src" / "c.py").write_text(
        "def complex_fn(flag):\n" + "\n".join(branches) + "\n", encoding="utf-8"
    )

    at_limit = "\n".join(f"{'    ' * depth}if flag:" for depth in range(1, 4))
    over = "\n".join(f"{'    ' * depth}if flag:" for depth in range(1, 5))
    (tmp_path / "src" / "n.py").write_text(
        f"def at_limit(flag):\n{at_limit}\n{'    ' * 4}return 1\n"
        f"def over(flag):\n{over}\n{'    ' * 5}return 1\n",
        encoding="utf-8",
    )

    (tmp_path / "src" / "p.py").write_text(
        "class Sample:\n"
        "    def at_limit(self, a, b, *, flag):\n"
        "        return a\n"
        "    def positional(self, a, /, b, *, flag):\n"
        "        return a\n"
        "    def over(self, a, b, c, *, flag):\n"
        "        return a\n",
        encoding="utf-8",
    )

    blockers = readability(_context(tmp_path)).blockers
    assert any(b.rule == "complexity" and b.unit == "complex_fn" for b in blockers)
    nesting = [b for b in blockers if b.rule == "nesting"]
    assert [(b.unit, b.value, b.limit) for b in nesting] == [("over", 4, 3)]
    parameters = [b for b in blockers if b.rule == "parameters"]
    assert [(b.unit, b.value, b.limit) for b in parameters] == [("over", 5, 4)]


def test_readability_scope_size_and_scope_off_on_markers(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    body = "\n".join(f"        value_{index} = {index}" for index in range(30))
    (tmp_path / "src" / "a.py").write_text(
        f"def work(flag):\n    if flag:\n{body}\n", encoding="utf-8"
    )
    assert any(b.rule == "scope-size" for b in readability(_context(tmp_path)).blockers)

    # Outer scope-off suppresses outer and nested scopes unless scope-on overrides.
    inner_body = "\n".join(f"            inner_{i} = {i}" for i in range(28))
    marked = (
        "def work(flag, other):\n"
        "    if flag:  # code-health:scope-off\n"
        "        x = 1\n"
        "        if other:  # code-health:scope-on\n"
        f"{inner_body}\n"
    )
    (tmp_path / "src" / "a.py").write_text(marked, encoding="utf-8")
    scope_blockers = [
        b for b in readability(_context(tmp_path)).blockers if b.rule == "scope-size"
    ]
    assert len(scope_blockers) == 1
    assert scope_blockers[0].line == 5

    # Without scope-on, outer scope-off suppresses the whole block.
    (tmp_path / "src" / "a.py").write_text(
        "def work(flag, other):\n"
        "    if flag:  # code-health:scope-off\n"
        f"        if other:\n{inner_body}\n",
        encoding="utf-8",
    )
    assert readability(_context(tmp_path)).blockers == []


def test_readability_marks_unparsable_files_incomplete_exit_4(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("def broken(\n", encoding="utf-8")

    result = readability(_context(tmp_path))

    assert result.coverage is not None
    assert result.coverage.missing == ["src/a.py"]
    report = build_report("readability", tmp_path, {"readability": result})
    assert exit_code(report) == 4

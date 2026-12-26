from __future__ import annotations

from pathlib import Path

from code_health.checks.dependency_direction import invoke as dependency_direction
from code_health.checks.duplication import invoke as duplication
from code_health.core.config import parse_config
from code_health.core.context import load_scan_context
from code_health.dimensions import DIMENSIONS, run_dimensions


def _context(repo: Path, raw: dict | None = None):
    return load_scan_context(repo, parse_config(raw or {}))


def test_dependency_direction_reports_cycles_and_respects_ignore_cycles(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("from .b import value\n", encoding="utf-8")
    (tmp_path / "src" / "b.py").write_text("from .a import value\n", encoding="utf-8")

    result = dependency_direction(_context(tmp_path))
    assert len(result.blockers) == 1
    assert result.blockers[0].rule == "dependency-cycle"
    assert "src/a.py" in result.blockers[0].message
    assert result.coverage is not None
    assert result.coverage.languages == {"python": {"files": 2, "missing": 0}}
    assert result.coverage.missing == []

    ignored = dependency_direction(
        _context(tmp_path, {"dependency-direction": {"ignore-cycles": ["src/a.py"]}})
    )
    assert ignored.blockers == []


def test_duplication_detects_repeated_blocks_and_respects_markers(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    block = "\n".join(f"value_{index} = compute({index})" for index in range(6))
    (tmp_path / "src" / "a.py").write_text(block + "\n", encoding="utf-8")
    (tmp_path / "src" / "b.py").write_text(block + "\n", encoding="utf-8")

    result = duplication(_context(tmp_path))
    assert len(result.blockers) == 1
    assert result.blockers[0].rule == "duplication"
    assert result.blockers[0].value == 6

    marked = (
        f"# code-health-duplication-start\n{block}\n# code-health-duplication-end\n"
    )
    (tmp_path / "src" / "a.py").write_text(marked, encoding="utf-8")
    assert duplication(_context(tmp_path)).blockers == []


def test_all_seven_general_checks_registered_and_emit_blockers(
    tmp_path: Path,
) -> None:
    general = (
        "readability",
        "parameter-sanity",
        "comment-coverage",
        "duplication",
        "directory-structure",
        "document-quality",
        "dependency-direction",
    )
    assert set(general) <= set(DIMENSIONS)

    (tmp_path / "pkg" / "sub").mkdir(parents=True)
    (tmp_path / "pkg" / "sub" / "one.py").write_text(
        "def f():\n    return 1\n", encoding="utf-8"
    )
    (tmp_path / "README.md").write_text("[bad](missing.md)\n", encoding="utf-8")

    results = run_dimensions(_context(tmp_path), general)
    assert set(results) == set(general)
    assert results["comment-coverage"].blockers
    assert results["directory-structure"].blockers
    assert results["document-quality"].blockers

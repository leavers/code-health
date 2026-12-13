from __future__ import annotations

from pathlib import Path

from code_health.checks.directory_structure import invoke as directory_structure
from code_health.checks.document_quality import invoke as document_quality
from code_health.checks.document_quality.check import readme_units
from code_health.core.config import parse_config
from code_health.core.context import load_scan_context


def _context(repo: Path, raw: dict | None = None):
    return load_scan_context(repo, parse_config(raw or {}))


def test_readme_units_counts_cjk_half() -> None:
    assert readme_units("hello world") == 2
    assert readme_units("hello 世界") == 2


def test_broken_links_and_readme_length_emit_blockers_without_doc_growth(
    tmp_path: Path,
) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "present.md").write_text("ok\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "[ok](docs/present.md)\n[bad](docs/missing.md)\n",
        encoding="utf-8",
    )
    (tmp_path / "AGENTS.md").write_text("# Agents\n" + "word\n" * 20, encoding="utf-8")

    ctx = _context(tmp_path, {"document-quality": {"max-readme-units": 1}})
    result = document_quality(ctx)

    rules = sorted(b.rule for b in result.blockers)
    assert rules == ["broken-link", "doc-length"]
    assert all(b.rule != "doc-growth" for b in result.blockers)
    broken = next(b for b in result.blockers if b.rule == "broken-link")
    assert broken.path == "README.md"
    assert broken.line == 2


def test_links_to_unscoped_or_gitignored_existing_files_are_valid(
    tmp_path: Path,
) -> None:
    (tmp_path / ".gitignore").write_text("docs/ignored.md\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "ignored.md").write_text("secret\n", encoding="utf-8")
    (tmp_path / "docs" / "excluded.md").write_text("excluded\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "```md\n[fenced](docs/missing.md)\n```\n"
        "`[inline](docs/missing.md)`\n"
        "![image](docs/missing.png)\n"
        '[ignored](docs/ignored.md "T")\n'
        "[excluded](docs/excluded.md)\n",
        encoding="utf-8",
    )

    ctx = _context(tmp_path, {"document-quality": {"excludes": ["docs/excluded.md"]}})
    assert document_quality(ctx).blockers == []


def test_directory_structure_reports_count_singleton_and_respects_exclusions(
    tmp_path: Path,
) -> None:
    (tmp_path / "pkg").mkdir()
    for index in range(3):
        (tmp_path / "pkg" / f"m{index}.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "pkg" / "README.md").write_text("ignored\n", encoding="utf-8")

    (tmp_path / "pkg" / "sub").mkdir()
    (tmp_path / "pkg" / "sub" / "only.py").write_text("y = 2\n", encoding="utf-8")

    (tmp_path / "exempt").mkdir()
    (tmp_path / "exempt" / "one.py").write_text("z = 3\n", encoding="utf-8")
    (tmp_path / "exempt" / "two.py").write_text("z = 4\n", encoding="utf-8")
    (tmp_path / "exempt" / "three.py").write_text("z = 5\n", encoding="utf-8")

    ctx = _context(
        tmp_path,
        {
            "directory-structure": {
                "max-code-files": 2,
                "excludes": ["exempt/"],
            }
        },
    )
    result = directory_structure(ctx)

    assert result.notes == []
    assert [(b.rule, b.path, b.value, b.limit) for b in result.blockers] == [
        ("directory-count", "pkg", 3, 2),
        ("directory-singleton", "pkg/sub", 1, 1),
    ]

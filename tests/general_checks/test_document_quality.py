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
                "ignored-files": ["README.md"],
            }
        },
    )
    result = directory_structure(ctx)

    assert len(result.notes) == 1 and "exempt" in result.notes[0]
    assert [(b.rule, b.path, b.value, b.limit) for b in result.blockers] == [
        ("directory-count", "pkg", 3, 2),
        ("directory-singleton", "pkg/sub", 1, 1),
    ]


def test_directory_structure_counts_non_code_files_and_independent_excludes(
    tmp_path: Path,
) -> None:
    from code_health.core.config import load_config
    from code_health.core.report import Report, render_human

    (tmp_path / "win").mkdir()
    for name in ("main.zig", "view.blp", "style.css"):
        (tmp_path / "win" / name).write_text("x\n", encoding="utf-8")
    (tmp_path / ".code-health.toml").write_text(
        '[directory-structure]\nmax-code-files = 2\nsingleton-excludes = ["solo/"]\n',
        encoding="utf-8",
    )
    (tmp_path / "solo").mkdir()
    (tmp_path / "solo" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "solo" / "b.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "solo" / "c.py").write_text("x = 3\n", encoding="utf-8")

    ctx = load_scan_context(tmp_path, load_config(tmp_path))
    result = directory_structure(ctx)
    # `solo/` is exempt from singleton only, not count; `win` has 3 files.
    assert [(b.rule, b.path) for b in result.blockers] == [
        ("directory-count", "solo"),
        ("directory-count", "win"),
    ]

    # Broad `excludes` silences singleton and surfaces a visible note, exit 0.
    (tmp_path / "solo").mkdir(exist_ok=True)
    for extra in ("b.py", "c.py"):
        (tmp_path / "solo" / extra).unlink()
    (tmp_path / ".code-health.toml").write_text(
        '[directory-structure]\nexcludes = ["solo/"]\n', encoding="utf-8"
    )
    result2 = directory_structure(load_scan_context(tmp_path, load_config(tmp_path)))
    assert result2.blockers == []
    assert result2.notes and "solo" in result2.notes[0]
    report = Report(command="check", repo="r", status="clean", checks={"d": result2})
    assert "note:" in render_human(report)
    assert report.to_dict()["status"] == "clean"


def test_directory_structure_included_files_and_top_level_singleton(
    tmp_path: Path,
) -> None:
    from code_health.core.config import load_config

    (tmp_path / "top").mkdir()
    (tmp_path / "top" / "a.py").write_text("x = 1\n", encoding="utf-8")
    # Top-level directories (parent is repo root) are NOT exempt from singleton.
    ctx = load_scan_context(tmp_path, load_config(tmp_path))
    assert [b.path for b in directory_structure(ctx).blockers] == ["top"]

    (tmp_path / "top" / "notes.md").write_text("hi\n", encoding="utf-8")
    # included-files selects only matching files; singleton still sees 1 file.
    (tmp_path / ".code-health.toml").write_text(
        '[directory-structure]\nincluded-files = ["*.md"]\n', encoding="utf-8"
    )
    only_md = directory_structure(load_scan_context(tmp_path, load_config(tmp_path)))
    assert [(b.rule, b.path) for b in only_md.blockers] == [
        ("directory-singleton", "top")
    ]
    assert "or document the exception" not in only_md.blockers[0].message

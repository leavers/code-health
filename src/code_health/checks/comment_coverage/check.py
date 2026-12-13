"""Documentation-comment coverage for all selected declarations."""

from __future__ import annotations

from code_health.analysis.documentation import Declaration, declarations
from code_health.analysis.metrics import language_of, measure_file
from code_health.core.context import ScanContext
from code_health.core.models import Blocker, CheckResult, Coverage

DOC_STYLE = {
    "ts": "JSDoc `/** ... */`",
    "tsx": "JSDoc `/** ... */`",
    "js": "JSDoc `/** ... */`",
    "zig": "`///`",
    "rust": "`///`",
    "python": "a triple-quoted docstring",
}


def _file_blockers(path: str, head: list[Declaration], style: str) -> list[Blocker]:
    """Return blockers for every undocumented declaration in one file."""
    blockers: list[Blocker] = []
    for declaration in head:
        if declaration.documented:
            continue
        blockers.append(
            Blocker(
                rule="comment-coverage",
                message=f"{declaration.kind} has no {style}",
                path=path,
                line=declaration.start_line,
                unit=declaration.name,
                value=1,
                limit=0,
            )
        )
    return blockers


def invoke(context: ScanContext) -> CheckResult:
    """Check documentation comments on all selected declarations."""
    blockers: list[Blocker] = []
    coverage = Coverage()
    for path in context.files_for("comment-coverage"):
        language = language_of(path)
        style = DOC_STYLE.get(language)
        if style is None:
            continue
        bucket = coverage.languages.setdefault(language, {"files": 0, "missing": 0})
        bucket["files"] += 1
        content = context.read_text(path)
        metrics = measure_file(path, content, language)
        if metrics.parse_error is not None:
            bucket["missing"] += 1
            coverage.missing.append(path)
        head = declarations(content, language)
        blockers.extend(_file_blockers(path, head, style))
    return CheckResult(blockers=blockers, coverage=coverage)


__all__ = ["invoke"]

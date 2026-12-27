"""Documentation-comment coverage for all selected declarations."""

from __future__ import annotations

from code_health.rules import Blocker, Context, Coverage, Result, Task

from code_health_rules.comment_coverage.config import Settings
from code_health_rules.comment_coverage.documentation import Declaration, declarations
from code_health_rules.shared import batches
from code_health_rules.shared.helpers import record_coverage
from code_health_rules.shared.metrics import language_of, measure_file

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


class CommentCoverageBatchTask(Task[Settings]):
    """Inspect one batch of source files for missing documentation comments."""

    options_type = Settings

    def __init__(self, paths: tuple[str, ...]) -> None:
        """Store the immutable batch of repository-relative paths."""
        self.paths = paths

    def run(self, ctx: Context[Settings]) -> Result:
        """Check declarations in the batch and return blockers and coverage."""
        blockers: list[Blocker] = []
        coverage = Coverage()
        for path in self.paths:
            language = language_of(path)
            style = DOC_STYLE.get(language)
            if style is None:
                continue
            content = ctx.read_text(path)
            metrics = measure_file(path, content, language)
            record_coverage(
                coverage, language, path, missing=metrics.parse_error is not None
            )
            head = declarations(content, language)
            blockers.extend(_file_blockers(path, head, style))
        return Result(blockers=blockers, coverage=coverage)


class Rule(Task[Settings]):
    """Check documentation comments on all selected declarations."""

    options_type = Settings

    def run(self, ctx: Context[Settings]) -> Result:
        """Spawn batched comment-coverage workers and let the engine merge results."""
        paths = [path for path in ctx.files_for() if language_of(path) in DOC_STYLE]
        if paths:
            ctx.spawn(*(CommentCoverageBatchTask(batch) for batch in batches(paths)))
        return Result(coverage=Coverage())


__all__ = ["CommentCoverageBatchTask", "Rule"]

"""Readability limits for files, functions, and control-flow scopes."""

from __future__ import annotations

from code_health.rules import Blocker, Context, Coverage, Result, Task

from code_health_rules.readability.config import Settings
from code_health_rules.shared import batches
from code_health_rules.shared.helpers import record_coverage
from code_health_rules.shared.metrics import (
    FileMetrics,
    Scope,
    Unit,
    language_of,
    measure_file,
)

READABILITY_LANGUAGES = {"ts", "tsx", "js", "python", "zig", "rust"}

CONTROL_LABELS = {
    "if": "if branch",
    "switch": "switch branch",
    "loop": "loop body",
    "handler": "handler block",
}

SCOPE_LIMITS = {
    "if": "max_if_branch_lines",
    "switch": "max_switch_branch_lines",
    "loop": "max_loop_lines",
    "handler": "max_handler_lines",
}


def _unit_blockers(path: str, unit: Unit, limits: Settings) -> list[Blocker]:
    """Return every threshold blocker for one unit."""
    result: list[Blocker] = []

    def add(rule: str, value: int, limit: int, message: str) -> None:
        """Append one unit threshold blocker."""
        result.append(
            Blocker(
                rule=rule,
                message=message,
                path=path,
                line=unit.start_line,
                unit=unit.name,
                value=value,
                limit=limit,
            )
        )

    if unit.code_lines > limits.max_function_lines:
        add(
            "function-size",
            unit.code_lines,
            limits.max_function_lines,
            f"{unit.code_lines} code lines (own {unit.code_lines_own})",
        )
    if unit.cognitive is not None and unit.cognitive > limits.max_cognitive_complexity:
        add(
            "complexity",
            unit.cognitive,
            limits.max_cognitive_complexity,
            f"cognitive complexity {unit.cognitive}",
        )
    # Matching the configured limit is allowed, like the other max-* checks.
    if unit.nesting is not None and unit.nesting > limits.max_nesting_depth:
        add(
            "nesting",
            unit.nesting,
            limits.max_nesting_depth,
            f"control nesting {unit.nesting}",
        )
    if unit.params is not None and unit.params > limits.max_parameters:
        add(
            "parameters",
            unit.params,
            limits.max_parameters,
            f"{unit.params} parameters",
        )
    return result


def _has_marker(lines: list[str], line: int, marker: str) -> bool:
    """Return whether a marker is on or directly above a scope line."""
    index = line - 1
    return any(
        marker in lines[position]
        for position in (index, index - 1)
        if 0 <= position < len(lines)
    )


def _scope_ignored(scope: Scope, scopes: list[Scope], lines: list[str]) -> bool:
    """Return whether a scope or one of its ancestors is marked off."""
    if _has_marker(lines, scope.start_line, "code-health:scope-on"):
        return False
    if _has_marker(lines, scope.start_line, "code-health:scope-off"):
        return True
    return any(
        parent is not scope
        and parent.start_line <= scope.start_line
        and scope.end_line <= parent.end_line
        and _has_marker(lines, parent.start_line, "code-health:scope-off")
        for parent in scopes
    )


def _scope_blockers(
    path: str, scopes: list[Scope], content: str, limits: Settings
) -> list[Blocker]:
    """Check control-flow branch sizes against configured limits."""
    lines = content.splitlines()
    result: list[Blocker] = []
    for scope in scopes:
        if _scope_ignored(scope, scopes, lines):
            continue
        limit = getattr(limits, SCOPE_LIMITS[scope.kind])
        if scope.body_lines <= limit:
            continue
        result.append(
            Blocker(
                rule="scope-size",
                message=(
                    f"{CONTROL_LABELS[scope.kind]} at line {scope.start_line}: "
                    f"{scope.body_lines} code lines"
                ),
                path=path,
                line=scope.start_line,
                unit=scope.unit,
                value=scope.body_lines,
                limit=limit,
            )
        )
    return result


def _file_blockers(file: FileMetrics, limits: Settings) -> list[Blocker]:
    """Return a file-size blocker when nonblank lines exceed the limit."""
    nonblank = file.total_lines - file.blank_lines
    limit = limits.max_file_nonblank_lines
    if nonblank <= limit:
        return []
    return [
        Blocker(
            rule="file-size",
            message=f"{nonblank} nonblank lines",
            path=file.path,
            value=nonblank,
            limit=limit,
        )
    ]


class ReadabilityBatchTask(Task[Settings]):
    """Inspect one batch of source files for readability violations."""

    options_type = Settings

    def __init__(self, paths: tuple[str, ...]) -> None:
        """Store the immutable batch of repository-relative paths."""
        self.paths = paths

    def run(self, ctx: Context[Settings]) -> Result:
        """Measure each file in the batch and return its blockers and coverage."""
        blockers: list[Blocker] = []
        coverage = Coverage()
        for path in self.paths:
            language = language_of(path)
            content = ctx.read_text(path)
            limits = ctx.config_for(path)
            metrics = measure_file(path, content, language)
            parsed = metrics.parse_error is None and (
                metrics.coverage.get("function-size") == "full"
            )
            record_coverage(coverage, language, path, missing=not parsed)
            blockers.extend(_file_blockers(metrics, limits))
            blockers.extend(_scope_blockers(path, metrics.scopes, content, limits))
            for unit in metrics.units:
                blockers.extend(_unit_blockers(path, unit, limits))
        return Result(blockers=blockers, coverage=coverage)


class Rule(Task[Settings]):
    """Check file size, function size, complexity, nesting, parameters, and scopes."""

    options_type = Settings

    def run(self, ctx: Context[Settings]) -> Result:
        """Spawn batched readability workers and let the engine merge results."""
        paths = [
            path
            for path in ctx.files_for()
            if language_of(path) in READABILITY_LANGUAGES
        ]
        if paths:
            ctx.spawn(*(ReadabilityBatchTask(batch) for batch in batches(paths)))
        return Result(coverage=Coverage())


__all__ = ["ReadabilityBatchTask", "Rule"]

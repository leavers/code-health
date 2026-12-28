"""Duplicated-block checks across selected source files."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from operator import itemgetter
from typing import Any

from code_health.rules import Blocker, Context, Result, Task

from code_health_rules.duplication.config import Settings
from code_health_rules.shared import batches
from code_health_rules.shared.metrics import language_of

GROUP = {
    "ts": "tsjs",
    "tsx": "tsjs",
    "js": "tsjs",
    "python": "python",
    "zig": "zig",
    "rust": "rust",
}
IGNORE = (
    re.compile(r"^(?:import|from|export)\b"),
    re.compile(r"^\s*const\s+\w+\s*=\s*@import\b"),
    re.compile(r"^\s*(?:def|class|fn|interface|type)\b"),
    re.compile(r"^[{}()[\];,<>]+$"),
    re.compile(r"^\s*//|^\s*#|^\s*/\*|^\s*\*"),
)


@dataclass(slots=True, frozen=True)
class Occurrence:
    """One occurrence of a duplicated block."""

    path: str
    start: int
    end: int


def _normalized(path: str, content: str) -> list[tuple[int, str]] | None:
    """Return comparable lines for one file, or None for ignored languages."""
    if GROUP.get(language_of(path)) is None:
        return None
    lines: list[tuple[int, str]] = []
    ignored = False
    for number, raw in enumerate(content.splitlines(), 1):
        if "code-health-duplication-start" in raw:
            ignored = True
            continue
        if "code-health-duplication-end" in raw:
            ignored = False
            continue
        text = raw.strip()
        if ignored or not text or any(pattern.search(text) for pattern in IGNORE):
            continue
        lines.append((number, " ".join(text.split())))
    return lines


def _windows(
    files: dict[str, list[tuple[int, str]]], min_lines: int
) -> dict[str, list[Occurrence]]:
    """Group every fixed-size line window by its normalized text."""
    buckets: dict[str, list[Occurrence]] = {}
    for path, lines in sorted(files.items()):
        for index in range(len(lines) - min_lines + 1):
            window = lines[index : index + min_lines]
            key = f"{GROUP[language_of(path)]}\x00" + "\n".join(
                text for _, text in window
            )
            buckets.setdefault(key, []).append(
                Occurrence(path, window[0][0], window[-1][0])
            )
    return buckets


def _extend(runs: list[Occurrence], occurrence: Occurrence) -> None:
    """Merge an adjacent occurrence into the prior run, or start a new one."""
    if (
        runs
        and runs[-1].path == occurrence.path
        and occurrence.start <= runs[-1].end + 1
    ):
        runs[-1] = Occurrence(
            runs[-1].path, runs[-1].start, max(runs[-1].end, occurrence.end)
        )
        return
    runs.append(occurrence)


def _merge(occurrences: list[Occurrence]) -> list[Occurrence]:
    """Merge overlapping windows into runs."""
    runs: list[Occurrence] = []
    for occurrence in sorted(occurrences, key=lambda item: (item.path, item.start)):
        _extend(runs, occurrence)
    return runs


def _compared_lines(run: Occurrence, lines: list[tuple[int, str]]) -> int:
    """Count normalized lines within the merged run's source range."""
    start = bisect_left(lines, run.start, key=itemgetter(0))
    end = bisect_right(lines, run.end, key=itemgetter(0))
    return end - start


def _groups(
    files: dict[str, list[tuple[int, str]]], min_lines: int
) -> list[tuple[int, list[Occurrence]]]:
    """Find duplicated windows and return merged occurrences."""
    merged: list[tuple[int, list[Occurrence]]] = []
    seen: set[tuple[tuple[str, int, int], ...]] = set()
    for occurrences in _windows(files, min_lines).values():
        if len(occurrences) < 2:
            continue
        runs = _merge(occurrences)
        if len(runs) < 2:
            continue
        key = tuple((run.path, run.start, run.end) for run in runs)
        if key in seen:
            continue
        seen.add(key)
        compared = min(_compared_lines(run, files[run.path]) for run in runs)
        merged.append((compared, runs))
    return merged


def _group_blocker(
    lines: int,
    occurrences: list[Occurrence],
    covered: list[Occurrence],
    limit: int,
) -> Blocker | None:
    """Return one blocker for a duplicated group unless already covered."""
    ordered = sorted(occurrences, key=lambda item: (item.path, item.start))
    main = ordered[0]
    if any(
        item.path == main.path and item.start <= main.end and item.end >= main.start
        for item in covered
    ):
        return None
    covered.append(main)
    others = [
        f"{item.path}:{item.start}-{item.end}" for item in ordered if item != main
    ][:4]
    return Blocker(
        rule="duplication",
        message=f"{lines} compared lines also at {', '.join(others)}",
        path=main.path,
        line=main.start,
        unit=f"L{main.start}-L{main.end}",
        value=lines,
        limit=limit,
    )


class DuplicationBatchTask(Task[Settings]):
    """Normalize one batch of source files for global duplication detection."""

    options_type = Settings

    def __init__(self, paths: tuple[str, ...]) -> None:
        """Store the immutable batch of repository-relative paths."""
        self.paths = paths

    def run(self, ctx: Context[Settings]) -> Result:
        """Normalize lines and pair each file with its effective min_lines."""
        entries: list[tuple[int, str, tuple[tuple[int, str], ...]]] = []
        for path in self.paths:
            lines = _normalized(path, ctx.read_text(path))
            if lines is None:
                continue
            limit = ctx.config_for(path).min_lines
            entries.append((limit, path, tuple(lines)))
        return Result(data=tuple(entries))


def reduce_duplication(
    ctx: Context[Any],
    parent: Result,
    children: list[Result],
) -> Result:
    """Find duplicated normalized blocks globally across all batches."""
    del ctx
    merged = Result.merge((parent, *children))
    by_limit: dict[int, dict[str, list[tuple[int, str]]]] = {}
    for child in children:
        entries: tuple[tuple[int, str, tuple[tuple[int, str], ...]], ...] | None = (
            child.data
        )
        if entries is None:
            continue
        for limit, path, lines in entries:
            by_limit.setdefault(limit, {})[path] = list(lines)

    blockers = list(merged.blockers)
    for limit in sorted(by_limit):
        files = by_limit[limit]
        groups = sorted(
            _groups(files, limit),
            key=lambda item: (
                -item[0],
                [
                    (occurrence.path, occurrence.start, occurrence.end)
                    for occurrence in item[1]
                ],
            ),
        )
        covered: list[Occurrence] = []
        for line_count, occurrences in groups:
            blocker = _group_blocker(line_count, occurrences, covered, limit)
            if blocker is not None:
                blockers.append(blocker)

    return Result(
        blockers=blockers,
        notes=merged.notes,
        errors=merged.errors,
        coverage=merged.coverage,
        incomplete=merged.incomplete,
    )


class Rule(Task[Settings]):
    """Check duplicated normalized blocks across the selected tree."""

    options_type = Settings

    def run(self, ctx: Context[Settings]) -> Result:
        """Spawn normalization batches and reduce duplicates globally."""
        paths = [
            path for path in ctx.files_for() if GROUP.get(language_of(path)) is not None
        ]
        if not paths:
            return Result()
        ctx.spawn(*(DuplicationBatchTask(batch) for batch in batches(paths)))
        return Result(reducer=reduce_duplication)


__all__ = ["DuplicationBatchTask", "Occurrence", "Rule", "reduce_duplication"]

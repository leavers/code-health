"""Shared result types for rule tasks."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class Blocker:
    """A blocking finding produced by a rule."""

    rule: str
    message: str
    path: str | None = None
    line: int | None = None
    column: int | None = None
    unit: str | None = None
    value: int | float | None = None
    limit: int | float | None = None
    order: tuple[int, tuple[str, ...]] | None = None

    def sort_key(self) -> tuple[str, int, int, str, str, str]:
        """Return a deterministic sort key across serial and parallel runs."""
        return (
            self.path or "",
            self.line or 0,
            self.column or 0,
            self.rule,
            self.message,
            self.unit or "",
        )

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-compatible form."""
        result: dict[str, object] = {
            "rule": self.rule,
            "message": self.message,
        }
        if self.path is not None:
            result["path"] = self.path
        if self.line is not None:
            result["line"] = self.line
        if self.column is not None:
            result["column"] = self.column
        if self.unit is not None:
            result["unit"] = self.unit
        if self.value is not None:
            result["value"] = self.value
        if self.limit is not None:
            result["limit"] = self.limit
        return result


@dataclass(slots=True)
class Coverage:
    """Parse coverage for the files inspected by a rule."""

    languages: dict[str, dict[str, int]] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-compatible form."""
        return {
            "languages": {
                language: {
                    "files": bucket.get("files", 0),
                    "missing": bucket.get("missing", 0),
                }
                for language, bucket in sorted(self.languages.items())
            },
            "missing": sorted(self.missing),
        }


def _merge_coverage(results: list[Result]) -> Coverage | None:
    """Sum per-language counts and deduplicate missing paths across results."""
    present = [r.coverage for r in results if r.coverage is not None]
    if not present:
        return None
    languages: dict[str, dict[str, int]] = {}
    missing: list[str] = []
    for cov in present:
        for language, bucket in cov.languages.items():
            merged = languages.setdefault(language, {"files": 0, "missing": 0})
            for key, count in bucket.items():
                merged[key] = merged.get(key, 0) + count
        missing.extend(cov.missing)
    return Coverage(
        languages=languages,
        missing=list(dict.fromkeys(missing)),
    )


@dataclass(slots=True)
class Result:
    """Output of one rule task.

    ``reducer`` accepts ``(ctx, own, children) -> Result``. Its ``ctx``
    parameter is typed as ``Any`` here to avoid a ``core <-> rules`` package
    cycle; rule callbacks annotate it as ``Context[T]``.
    """

    blockers: list[Blocker] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    coverage: Coverage | None = None
    incomplete: bool = False
    data: Any = None
    reducer: Callable[[Any, Result, list[Result]], Result] | None = None

    @classmethod
    def merge(cls, results: Iterable[Result]) -> Result:
        """Combine blockers, notes, errors, incomplete flag, and coverage.

        Task payloads (``data``) and ``reducer`` callbacks are dropped.
        """
        items = list(results)
        blockers: list[Blocker] = []
        notes: list[str] = []
        errors: list[str] = []
        incomplete = False
        for item in items:
            blockers.extend(item.blockers)
            notes.extend(item.notes)
            errors.extend(item.errors)
            if item.incomplete:
                incomplete = True
        return cls(
            blockers=blockers,
            notes=notes,
            errors=errors,
            coverage=_merge_coverage(items),
            incomplete=incomplete,
        )

    def sorted_blockers(self) -> list[Blocker]:
        """Return blockers sorted deterministically.

        Blockers with an explicit ``order`` sort after regular blockers by
        ``order``; all other blockers keep their standard ``sort_key()`` order.
        """
        regular = sorted(
            (b for b in self.blockers if b.order is None),
            key=lambda item: item.sort_key(),
        )
        ordered = sorted(
            (b for b in self.blockers if b.order is not None),
            key=lambda item: item.order or (0, ()),
        )
        return regular + ordered

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-compatible form."""
        result: dict[str, object] = {
            "blockers": [item.to_dict() for item in self.sorted_blockers()],
            "notes": list(self.notes),
            "errors": list(self.errors),
        }
        if self.coverage is not None:
            result["coverage"] = self.coverage.to_dict()
        return result

"""Shared result and custom-check types for all checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Category = Literal[
    "function-size",
    "file-size",
    "complexity",
    "nesting",
    "parameters",
    "scope-size",
    "documentation",
    "directory",
    "docs",
    "doc-length",
    "dependency-cycle",
    "broken-link",
    "duplication",
    "gtk-rules",
    "parameter-sanity",
]


@dataclass(slots=True)
class Blocker:
    """A unified blocking finding produced by a built-in or custom check."""

    rule: str
    message: str
    path: str | None = None
    line: int | None = None
    column: int | None = None
    unit: str | None = None
    value: int | float | None = None
    limit: int | float | None = None
    cycle_order: tuple[int, tuple[str, ...]] | None = None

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
    """Parse coverage for the files inspected by a check."""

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


@dataclass(slots=True)
class CheckResult:
    """Output of one built-in or custom check."""

    blockers: list[Blocker] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    coverage: Coverage | None = None
    incomplete: bool = False

    def sorted_blockers(self) -> list[Blocker]:
        """Return blockers sorted deterministically.

        Blockers with an explicit ``cycle_order`` sort after regular blockers
        by ``(cycle-set cardinality, sorted package names)`` across languages;
        all other blockers keep their standard ``sort_key()`` order.
        """
        regular = sorted(
            (b for b in self.blockers if b.cycle_order is None),
            key=lambda item: item.sort_key(),
        )
        ordered_cycles = sorted(
            (b for b in self.blockers if b.cycle_order is not None),
            key=lambda item: item.cycle_order or (0, ()),
        )
        return regular + ordered_cycles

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


@dataclass(slots=True)
class CustomCheck:
    """Validated configuration for one [custom-checks.<name>] entry."""

    name: str
    command: list[str]
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    timeout: float = 60.0
    options: dict[str, object] = field(default_factory=dict)
    enabled: bool = True


def blocker_id(rule: str, path: str, unit: str | None = None) -> str:
    """Build a stable identifier for deduplication or reporting."""
    return f"{rule}|{path}|{unit or '-'}"

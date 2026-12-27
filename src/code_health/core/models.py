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


_PACKAGE_CYCLE_RULES = frozenset(
    {"python-package-cycle", "zig-package-cycle", "typescript-package-cycle"}
)


def _package_cycle_key(blocker: Blocker) -> tuple[int, str]:
    """Sort package-cycle blockers by cardinality then member label."""
    label = blocker.message.split(" (", 1)[0]
    return (label.count(" <-> ") + 1, label)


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

        Non-package blockers sort by location; package-cycle blockers sort by
        ``(cycle-set cardinality, sorted package label)`` across languages.
        """
        pkg_rules = _PACKAGE_CYCLE_RULES
        non_pkg = sorted(
            (b for b in self.blockers if b.rule not in pkg_rules),
            key=lambda item: item.sort_key(),
        )
        pkg = [b for b in self.blockers if b.rule in pkg_rules]
        pkg.sort(key=_package_cycle_key)
        return non_pkg + pkg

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

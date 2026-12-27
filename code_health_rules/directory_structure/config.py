"""Configuration schema, merge hook, and validation for directory-structure."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from code_health.rules import Options

from code_health_rules.shared.helpers import (
    merge_pattern_dict,
    positive,
    validate_patterns,
)

_PATTERN_FIELD_NAMES: tuple[str, ...] = (
    "includes",
    "excludes",
    "included_files",
    "ignored_files",
    "count_excludes",
    "singleton_excludes",
)
_PATTERN_FIELDS: frozenset[str] = frozenset(_PATTERN_FIELD_NAMES)


@dataclass(slots=True)
class Settings(Options):
    """Bounds for code-file counts and directory exemptions."""

    max_code_files: int = 6
    included_files: list[str] = field(default_factory=list)
    ignored_files: list[str] = field(default_factory=list)
    count_excludes: list[str] = field(default_factory=list)
    singleton_excludes: list[str] = field(default_factory=list)

    @classmethod
    def merge(cls, parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
        """Recursively merge a layer section, concatenating pattern lists."""
        return merge_pattern_dict(parent, child, _PATTERN_FIELDS)

    def validate(self) -> None:
        """Validate file-count limit and all glob pattern lists."""
        positive(self.max_code_files, "directory-structure.max_code_files")
        for name in _PATTERN_FIELD_NAMES:
            validate_patterns(getattr(self, name), f"directory-structure.{name}")

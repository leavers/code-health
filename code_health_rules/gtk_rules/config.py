"""Configuration schema and validation for the gtk-rules rule."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from code_health.rules import ConfigError, Options

_DEFAULT_CANONICAL = (
    "Create a GObject subclass with template.Common; put static layout in ui/*.blp."
)
_PATTERN_FIELDS: frozenset[str] = frozenset(
    {
        "includes",
        "excludes",
        "forbid",
        "lint_rules",
        "ignore_rules",
    }
)


def _validate_patterns(patterns: list[str], path: str) -> None:
    """Reject empty or whitespace-only entries in pattern lists."""
    if any(not pattern.strip() for pattern in patterns):
        raise ConfigError(f"{path} entries must be non-empty")


@dataclass(slots=True)
class Settings(Options):
    """Parameters for the GTK/GObject component and Blueprint rules."""

    forbid: list[str] = field(default_factory=list)
    lint_rules: list[str] = field(default_factory=list)
    ignore_rules: list[str] = field(default_factory=list)
    canonical: str = _DEFAULT_CANONICAL
    refactor: str | None = None

    @classmethod
    def merge(cls, parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
        """Merge normalized sections across layers, concatenating pattern lists."""
        merged = dict(parent)
        for key, value in child.items():
            prior = merged.get(key)
            if key in _PATTERN_FIELDS and isinstance(value, list):
                merged[key] = [*(prior if isinstance(prior, list) else []), *value]
            else:
                merged[key] = value
        return merged

    def validate(self) -> None:
        """Validate gtk-rules fields beyond type coercion."""
        _validate_patterns(self.includes, "gtk-rules.includes")
        _validate_patterns(self.excludes, "gtk-rules.excludes")
        if not self.canonical.strip():
            raise ConfigError("gtk-rules.canonical must be a non-empty string")
        if self.refactor is not None and not self.refactor.strip():
            raise ConfigError("gtk-rules.refactor must be a non-empty string")
        _validate_patterns(self.lint_rules, "gtk-rules.lint_rules")
        _validate_patterns(self.ignore_rules, "gtk-rules.ignore_rules")

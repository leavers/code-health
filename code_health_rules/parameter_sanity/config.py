"""Configuration schema and validation for parameter-sanity."""

from __future__ import annotations

from dataclasses import dataclass

from code_health.rules import Options

from code_health_rules.shared.helpers import validate_patterns


@dataclass(slots=True)
class Settings(Options):
    """Internal declarations eligible for parameter checks."""

    def validate(self) -> None:
        """Validate glob patterns."""
        validate_patterns(self.includes, "parameter-sanity.includes")
        validate_patterns(self.excludes, "parameter-sanity.excludes")

"""Configuration schema and validation for comment-coverage."""

from __future__ import annotations

from dataclasses import dataclass

from code_health.rules import Options

from code_health_rules.shared.helpers import validate_patterns


@dataclass(slots=True)
class Settings(Options):
    """Comment coverage settings."""

    def validate(self) -> None:
        """Validate glob patterns."""
        validate_patterns(self.includes, "comment-coverage.includes")
        validate_patterns(self.excludes, "comment-coverage.excludes")

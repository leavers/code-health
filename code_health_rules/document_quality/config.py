"""Configuration schema and validation for document-quality."""

from __future__ import annotations

from dataclasses import dataclass

from code_health.rules import Options

from code_health_rules.shared.helpers import positive, validate_patterns


@dataclass(slots=True)
class Settings(Options):
    """README length and broken-link check settings."""

    max_readme_units: int = 2000

    def validate(self) -> None:
        """Validate README unit limit and glob patterns."""
        positive(self.max_readme_units, "document-quality.max_readme_units")
        validate_patterns(self.includes, "document-quality.includes")
        validate_patterns(self.excludes, "document-quality.excludes")

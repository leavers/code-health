"""Configuration schema and validation for duplication."""

from __future__ import annotations

from dataclasses import dataclass

from code_health.rules import ConfigError, Options

from code_health_rules.shared.helpers import validate_patterns


@dataclass(slots=True)
class Settings(Options):
    """Duplicated-block thresholds and exclusions."""

    min_lines: int = 6

    def validate(self) -> None:
        """Validate minimum line count and glob patterns."""
        if isinstance(self.min_lines, bool) or self.min_lines < 2:
            raise ConfigError("duplication.min_lines must be at least 2")
        validate_patterns(self.includes, "duplication.includes")
        validate_patterns(self.excludes, "duplication.excludes")

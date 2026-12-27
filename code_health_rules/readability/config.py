"""Configuration schema and validation for readability."""

from __future__ import annotations

from dataclasses import dataclass

from code_health.rules import Options

from code_health_rules.shared.helpers import positive, validate_patterns

_POSITIVE_FIELDS = (
    "max_function_lines",
    "max_file_nonblank_lines",
    "max_cognitive_complexity",
    "max_nesting_depth",
    "max_parameters",
    "max_if_branch_lines",
    "max_switch_branch_lines",
    "max_loop_lines",
    "max_handler_lines",
)


@dataclass(slots=True)
class Settings(Options):
    """Readability thresholds for functions, files, and scopes."""

    max_function_lines: int = 80
    max_file_nonblank_lines: int = 1000
    max_cognitive_complexity: int = 15
    max_nesting_depth: int = 3
    max_parameters: int = 4
    max_if_branch_lines: int = 25
    max_switch_branch_lines: int = 15
    max_loop_lines: int = 25
    max_handler_lines: int = 25

    def validate(self) -> None:
        """Validate positive numeric thresholds and glob patterns."""
        for name in _POSITIVE_FIELDS:
            positive(getattr(self, name), f"readability.{name}")
        validate_patterns(self.includes, "readability.includes")
        validate_patterns(self.excludes, "readability.excludes")

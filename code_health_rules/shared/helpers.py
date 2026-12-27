"""Small validation, merge, and coverage helpers shared across rules."""

from __future__ import annotations

import math
from typing import Any

from code_health.rules import ConfigError, Coverage


def positive(value: int | float, name: str) -> None:
    """Require a positive finite number (excluding booleans)."""
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ConfigError(f"{name} must be a positive number")


def validate_patterns(patterns: list[str], path: str) -> None:
    """Reject empty or whitespace-only glob patterns."""
    if any(not pattern.strip() for pattern in patterns):
        raise ConfigError(f"{path} entries must be non-empty")


def merge_pattern_dict(
    parent: dict[str, Any],
    child: dict[str, Any],
    pattern_fields: frozenset[str],
) -> dict[str, Any]:
    """Merge a normalized section dict, concatenating configured pattern lists."""
    merged = dict(parent)
    for key, value in child.items():
        if key in pattern_fields and isinstance(value, list):
            prior = merged.get(key)
            merged[key] = [*(prior if isinstance(prior, list) else []), *value]
        else:
            merged[key] = value
    return merged


def record_coverage(
    coverage: Coverage, language: str, path: str, *, missing: bool
) -> None:
    """Record one inspected file in the parse-coverage summary."""
    bucket = coverage.languages.setdefault(language, {"files": 0, "missing": 0})
    bucket["files"] += 1
    if missing:
        bucket["missing"] += 1
        coverage.missing.append(path)

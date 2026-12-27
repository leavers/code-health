"""Public SDK for code-health rule packages."""

from __future__ import annotations

from code_health.core.errors import ConfigError, ExecutionError
from code_health.core.models import Blocker, Coverage, Result
from code_health.paths.ignore import matches_patterns
from code_health.paths.segments import normalize_segments
from code_health.rules.context import Context
from code_health.rules.task import Options, Task

__all__ = [
    "Blocker",
    "ConfigError",
    "Context",
    "Coverage",
    "ExecutionError",
    "Options",
    "Result",
    "Task",
    "matches_patterns",
    "normalize_segments",
]

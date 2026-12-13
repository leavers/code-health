"""Versioned JSON input/output protocol for custom checks."""

from __future__ import annotations

import json
import math
from pathlib import PurePosixPath
from typing import Any

from code_health.core.errors import ExecutionError
from code_health.core.models import Blocker

PROTOCOL_VERSION = 1
_OUTPUT_FIELDS = frozenset({"version", "blockers"})
_BLOCKER_FIELDS = frozenset(
    {"rule", "message", "path", "line", "column", "unit", "value", "limit"}
)


def build_input_payload(
    check_name: str, files: list[str], options: dict[str, object]
) -> str:
    """Serialize one custom check v1 stdin payload as UTF-8 JSON."""
    return json.dumps(
        {
            "version": PROTOCOL_VERSION,
            "check": check_name,
            "files": files,
            "options": options,
        },
        allow_nan=False,
    )


def _require_nonempty_str(value: Any, label: str) -> str:
    """Validate a required non-empty string field."""
    if not isinstance(value, str) or not value.strip():
        raise ExecutionError(f"{label} must be a non-empty string")
    return value


def _optional_rel_path(value: Any, label: str) -> str | None:
    """Validate an optional project-relative path without root escape."""
    if value is None:
        return None
    if not isinstance(value, str) or not value or "\\" in value:
        raise ExecutionError(f"{label} must be a relative POSIX path")
    if value.startswith("/"):
        raise ExecutionError(f"{label} must not be an absolute path: {value!r}")
    parts = PurePosixPath(value).parts
    if ".." in parts:
        raise ExecutionError(f"{label} must not escape project root: {value!r}")
    return value


def _optional_pos_int(value: Any, label: str) -> int | None:
    """Validate an optional positive integer (>= 1), rejecting booleans."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ExecutionError(f"{label} must be an integer >= 1")
    return value


def _optional_finite_number(value: Any, label: str) -> int | float | None:
    """Validate an optional finite int/float, rejecting booleans and NaN/Inf."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExecutionError(f"{label} must be a number")
    if not math.isfinite(value):
        raise ExecutionError(f"{label} must be finite")
    return value


def _optional_str(value: Any, label: str) -> str | None:
    """Validate an optional string field."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ExecutionError(f"{label} must be a string")
    return value


def _parse_blocker(raw: Any, index: int, check_name: str) -> Blocker:
    """Validate and construct one Blocker from a custom check item."""
    label = f"custom check {check_name} blocker[{index}]"
    if not isinstance(raw, dict):
        raise ExecutionError(f"{label} must be a JSON object")
    unknown = set(raw) - _BLOCKER_FIELDS
    if unknown:
        raise ExecutionError(f"{label} has unknown fields: {sorted(unknown)}")
    return Blocker(
        rule=_require_nonempty_str(raw.get("rule"), f"{label}.rule"),
        message=_require_nonempty_str(raw.get("message"), f"{label}.message"),
        path=_optional_rel_path(raw.get("path"), f"{label}.path"),
        line=_optional_pos_int(raw.get("line"), f"{label}.line"),
        column=_optional_pos_int(raw.get("column"), f"{label}.column"),
        unit=_optional_str(raw.get("unit"), f"{label}.unit"),
        value=_optional_finite_number(raw.get("value"), f"{label}.value"),
        limit=_optional_finite_number(raw.get("limit"), f"{label}.limit"),
    )


def parse_output_payload(raw_stdout: str, *, check_name: str) -> list[Blocker]:
    """Parse and strictly validate a custom check v1 stdout JSON payload."""
    try:
        data = json.loads(raw_stdout)
    except ValueError as error:
        raise ExecutionError(
            f"custom check {check_name} produced invalid JSON: {error}"
        ) from error

    if not isinstance(data, dict):
        raise ExecutionError(f"custom check {check_name} output must be a JSON object")
    unknown = set(data) - _OUTPUT_FIELDS
    if unknown:
        raise ExecutionError(
            f"custom check {check_name} output has unknown fields: {sorted(unknown)}"
        )

    version = data.get("version")
    if isinstance(version, bool) or version != PROTOCOL_VERSION:
        raise ExecutionError(
            f"custom check {check_name} returned unsupported version {version!r}"
        )

    raw_blockers = data.get("blockers")
    if not isinstance(raw_blockers, list):
        raise ExecutionError(f"custom check {check_name} 'blockers' must be an array")
    return [
        _parse_blocker(item, index, check_name)
        for index, item in enumerate(raw_blockers)
    ]

"""TOML configuration parsing and validation."""

from __future__ import annotations

import json
import math
import re
import tomllib
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from types import UnionType
from typing import Any, Union, get_args, get_origin, get_type_hints

from code_health.core.errors import ConfigError
from code_health.core.models import CustomCheck

BUILTIN_CHECKS: tuple[str, ...] = (
    "readability",
    "parameter-sanity",
    "comment-coverage",
    "duplication",
    "directory-structure",
    "document-quality",
    "dependency-direction",
    "gtk-rules",
)
RESERVED_COMMANDS = frozenset({"check", "list"})
CHECK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
CUSTOM_CHECK_FIELDS = frozenset(
    {"command", "includes", "excludes", "timeout", "options", "enabled"}
)


@dataclass(slots=True)
class ReadabilityLimits:
    """Readability thresholds for functions, files, and scopes."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    max_function_lines: int = 80
    max_file_nonblank_lines: int = 1000
    max_cognitive_complexity: int = 15
    max_nesting_depth: int = 3
    max_parameters: int = 4
    max_if_branch_lines: int = 25
    max_switch_branch_lines: int = 15
    max_loop_lines: int = 25
    max_handler_lines: int = 25


@dataclass(slots=True)
class ParameterSanityLimits:
    """Internal declarations eligible for parameter checks."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class DirectoryStructureLimits:
    """Bounds for code-file counts and directory exemptions."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    max_code_files: int = 6
    ignored_files: list[str] = field(
        default_factory=lambda: [
            "README.md",
            "AGENTS.md",
            ".gitignore",
            "pyproject.toml",
            "package.json",
            "uv.lock",
            "build.zig",
        ]
    )


@dataclass(slots=True)
class DocumentQualityLimits:
    """README length and broken-link check settings."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    max_readme_units: int = 2000


@dataclass(slots=True)
class DependencyDirectionLimits:
    """Dependency graph configuration."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    ignore_cycles: list[str] = field(default_factory=list)


@dataclass(slots=True)
class GtkRulesLimits:
    """Parameters for the optional GTK/GObject rules check."""

    configured: bool = False
    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    forbid: list[str] = field(default_factory=list)
    lint_rules: list[str] = field(default_factory=list)
    ignore_rules: list[str] = field(default_factory=list)
    canonical: str = (
        "Create a GObject subclass with template.Common; put static layout in ui/*.blp."
    )
    refactor: str | None = None

    @property
    def is_enabled(self) -> bool:
        """Return whether gtk-rules is configured and enabled."""
        return self.configured and self.enabled


@dataclass(slots=True)
class DuplicationLimits:
    """Duplicated-block thresholds and exclusions."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    min_lines: int = 6


@dataclass(slots=True)
class CommentCoverageLimits:
    """Comment coverage settings."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class CommonOptions:
    """Global path filters shared across all checks."""

    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(
        default_factory=lambda: [
            ".git/",
            ".venv/",
            ".zig-cache/",
            "dist/",
            "experiments/",
            "node_modules/",
            "playwright-report/",
            "pnpm-lock.yaml",
            "test-results/",
            "zig-out/",
            "zig-pkg/",
        ]
    )


@dataclass(slots=True)
class Config:
    """Complete code-health configuration."""

    readability: ReadabilityLimits = field(default_factory=ReadabilityLimits)
    parameter_sanity: ParameterSanityLimits = field(
        default_factory=ParameterSanityLimits
    )
    comment_coverage: CommentCoverageLimits = field(
        default_factory=CommentCoverageLimits
    )
    duplication: DuplicationLimits = field(default_factory=DuplicationLimits)
    directory_structure: DirectoryStructureLimits = field(
        default_factory=DirectoryStructureLimits
    )
    document_quality: DocumentQualityLimits = field(
        default_factory=DocumentQualityLimits
    )
    dependency_direction: DependencyDirectionLimits = field(
        default_factory=DependencyDirectionLimits
    )
    gtk_rules: GtkRulesLimits = field(default_factory=GtkRulesLimits)
    common: CommonOptions = field(default_factory=CommonOptions)
    custom_checks: dict[str, CustomCheck] = field(default_factory=dict)


def _normalize_keys(value: Any) -> Any:
    """Rename hyphens to underscores recursively without collisions."""
    if isinstance(value, list):
        return [_normalize_keys(item) for item in value]
    if not isinstance(value, dict):
        return value
    result: dict[str, Any] = {}
    for key, child in value.items():
        canonical = str(key).replace("-", "_")
        if canonical in result:
            raise ConfigError(f"duplicate configuration key {key}")
        result[canonical] = _normalize_keys(child)
    return result


def _positive(value: int | float, name: str) -> None:
    """Require a positive finite number."""
    if not math.isfinite(value) or value <= 0:
        raise ConfigError(f"{name} must be a positive number")


def _validate_patterns(patterns: list[str], path: str) -> None:
    """Reject empty or whitespace-only glob patterns."""
    if any(not pattern.strip() for pattern in patterns):
        raise ConfigError(f"{path} entries must be non-empty")


def _validate_config(config: Config) -> None:
    """Validate cross-field and range constraints not covered by types."""
    readability = config.readability
    for name in (
        "max_function_lines",
        "max_file_nonblank_lines",
        "max_cognitive_complexity",
        "max_nesting_depth",
        "max_parameters",
        "max_if_branch_lines",
        "max_switch_branch_lines",
        "max_loop_lines",
        "max_handler_lines",
    ):
        _positive(getattr(readability, name), f"readability.{name}")

    if config.duplication.min_lines < 2:
        raise ConfigError("duplication.min_lines must be at least 2")
    _positive(
        config.directory_structure.max_code_files,
        "directory-structure.max_code_files",
    )
    _positive(
        config.document_quality.max_readme_units,
        "document-quality.max_readme_units",
    )

    for section in BUILTIN_CHECKS:
        obj = getattr(config, section.replace("-", "_"))
        _validate_patterns(obj.includes, f"{section}.includes")
        _validate_patterns(obj.excludes, f"{section}.excludes")
    _validate_patterns(config.common.includes, "common.includes")
    _validate_patterns(config.common.excludes, "common.excludes")

    gtk = config.gtk_rules
    if not gtk.canonical.strip():
        raise ConfigError("gtk-rules.canonical must be a non-empty string")
    if gtk.refactor is not None and not gtk.refactor.strip():
        raise ConfigError("gtk-rules.refactor must be a non-empty string")
    _validate_patterns(gtk.lint_rules, "gtk-rules.lint_rules")
    _validate_patterns(gtk.ignore_rules, "gtk-rules.ignore_rules")


def _coerce(value: Any, expected: Any, path: str) -> Any:
    """Convert one decoded TOML value to the expected annotation."""
    origin = get_origin(expected)
    if origin in (Union, UnionType):
        return _coerce_union(value, expected, path)
    if origin is list:
        return _coerce_list(value, expected, path)
    if isinstance(expected, type) and is_dataclass(expected):
        return _build(expected, value, path)
    return _coerce_scalar(value, expected, path)


def _coerce_union(value: Any, expected: Any, path: str) -> Any:
    """Try each member of a union annotation."""
    options = get_args(expected)
    if value is None and type(None) in options:
        return None
    for option in options:
        if option is type(None):
            continue
        try:
            return _coerce(value, option, path)
        except ConfigError:
            continue
    raise ConfigError(f"{path} has an invalid value")


def _coerce_list(value: Any, expected: Any, path: str) -> list[Any]:
    """Convert every item of an array to its item annotation."""
    if not isinstance(value, list):
        raise ConfigError(f"{path} must be an array")
    item_type = get_args(expected)[0]
    return [
        _coerce(item, item_type, f"{path}[{index}]") for index, item in enumerate(value)
    ]


def _coerce_scalar(value: Any, expected: Any, path: str) -> Any:
    """Check one scalar annotation."""
    if expected is str:
        if isinstance(value, str):
            return value
        raise ConfigError(f"{path} must be a string")
    if expected is bool:
        if isinstance(value, bool):
            return value
        raise ConfigError(f"{path} must be a boolean")
    if expected is int:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        raise ConfigError(f"{path} must be an integer")
    if expected is float:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        raise ConfigError(f"{path} must be a number")
    raise ConfigError(f"{path} has an unsupported type")


def _build(cls: type[Any], data: Any, path: str) -> Any:
    """Build a dataclass from a table while rejecting unknown keys."""
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must be a table")
    hints = get_type_hints(cls)
    known = {
        item.name
        for item in fields(cls)
        if not (cls is GtkRulesLimits and item.name == "configured")
    }
    for key in data:
        if key not in known:
            raise ConfigError(f"unknown configuration key {path}.{key}")
    values = {
        item.name: _coerce(data[item.name], hints[item.name], f"{path}.{item.name}")
        for item in fields(cls)
        if item.name in data and item.name in known
    }
    return cls(**values)


def _parse_custom_check(name: str, raw: Any) -> CustomCheck:
    """Validate one [custom-checks.<name>] table."""
    if not CHECK_NAME_RE.fullmatch(name):
        raise ConfigError(f"invalid custom check name {name!r}")
    if name in BUILTIN_CHECKS:
        raise ConfigError(f"custom check {name!r} collides with built-in check")
    if name in RESERVED_COMMANDS:
        raise ConfigError(f"custom check {name!r} uses a reserved command name")
    if not isinstance(raw, dict):
        raise ConfigError(f"custom-checks.{name} must be a table")
    for key in raw:
        if key not in CUSTOM_CHECK_FIELDS:
            raise ConfigError(f"unknown configuration key custom-checks.{name}.{key}")
    if "command" not in raw:
        raise ConfigError(f"custom-checks.{name}.command is required")

    command = _coerce(raw["command"], list[str], f"custom-checks.{name}.command")
    if not command or not command[0].strip():
        raise ConfigError(f"custom-checks.{name}.command must be a non-empty array")
    includes = _coerce(
        raw.get("includes", []), list[str], f"custom-checks.{name}.includes"
    )
    excludes = _coerce(
        raw.get("excludes", []), list[str], f"custom-checks.{name}.excludes"
    )
    _validate_patterns(includes, f"custom-checks.{name}.includes")
    _validate_patterns(excludes, f"custom-checks.{name}.excludes")
    timeout = _coerce(raw.get("timeout", 60.0), float, f"custom-checks.{name}.timeout")
    _positive(timeout, f"custom-checks.{name}.timeout")
    enabled = _coerce(raw.get("enabled", True), bool, f"custom-checks.{name}.enabled")
    options = raw.get("options", {})
    if not isinstance(options, dict):
        raise ConfigError(f"custom-checks.{name}.options must be a table")
    try:
        json.dumps(options, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ConfigError(
            f"custom-checks.{name}.options must be JSON-encodable: {error}"
        ) from error
    return CustomCheck(
        name=name,
        command=command,
        includes=includes,
        excludes=excludes,
        timeout=timeout,
        options=dict(options),
        enabled=enabled,
    )


def _parse_custom_checks(raw: Any) -> dict[str, CustomCheck]:
    """Validate the [custom-checks] table while preserving check and option names."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError("custom-checks must be a table")
    checks: dict[str, CustomCheck] = {}
    for name, table in raw.items():
        if not isinstance(name, str) or name in checks:
            raise ConfigError(f"duplicate custom check {name!r}")
        checks[name] = _parse_custom_check(name, table)
    return checks


def parse_config(data: dict[str, Any]) -> Config:
    """Parse and validate a decoded TOML document."""
    if not isinstance(data, dict):
        raise ConfigError("configuration root must be a table")
    raw_copy = dict(data)
    raw_custom = raw_copy.pop("custom-checks", None)
    if "custom_checks" in raw_copy:
        if raw_custom is not None:
            raise ConfigError("duplicate configuration key custom-checks")
        raw_custom = raw_copy.pop("custom_checks")

    normalized = _normalize_keys(raw_copy)
    has_gtk = "gtk_rules" in normalized
    config = _build(Config, normalized, "config")
    config.gtk_rules.configured = has_gtk
    config.custom_checks = _parse_custom_checks(raw_custom)
    _validate_config(config)
    return config


def load_config(directory: Path) -> Config:
    """Load code-health.toml from the target directory, or defaults."""
    path = directory / "code-health.toml"
    if not path.exists():
        return Config()
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"{path}: {error}") from error
    return parse_config(data)

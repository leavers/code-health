"""TOML configuration parsing and validation."""

from __future__ import annotations

import json
import math
import posixpath
import re
import tomllib
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path, PurePosixPath
from types import UnionType
from typing import Any, Union, get_args, get_origin, get_type_hints

from code_health.core.errors import ConfigError
from code_health.core.models import CustomCheck

CONFIG_FILENAME = ".code-health.toml"
LEGACY_CONFIG_FILENAME = "code-health.toml"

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
    included_files: list[str] = field(default_factory=list)
    ignored_files: list[str] = field(default_factory=list)
    count_excludes: list[str] = field(default_factory=list)
    singleton_excludes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class DocumentQualityLimits:
    """README length and broken-link check settings."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    max_readme_units: int = 2000


@dataclass(slots=True)
class PackageCycleLimits:
    """Per-language package cross-reference settings."""

    package_cycles: bool = False
    allow_cycles: list[list[str]] = field(default_factory=list)
    ignore_cycles: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ZigPackageCycleLimits(PackageCycleLimits):
    """Zig package cycle settings."""

    include_zig_tests: bool = False


@dataclass(slots=True)
class TypeScriptPackageCycleLimits(PackageCycleLimits):
    """TypeScript package cycle settings."""

    tsconfig: str = "tsconfig.json"


@dataclass(slots=True)
class DependencyDirectionLimits:
    """Dependency graph configuration."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    ignore_cycles: list[str] = field(default_factory=list)
    python: PackageCycleLimits = field(default_factory=PackageCycleLimits)
    zig: ZigPackageCycleLimits = field(default_factory=ZigPackageCycleLimits)
    typescript: TypeScriptPackageCycleLimits = field(
        default_factory=TypeScriptPackageCycleLimits
    )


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
    # Ordered per-directory config snapshots: (rel_dir_of_config, parsed Config).
    # Each Config holds merged options as seen from that config's directory;
    # pattern entries are kept in their original (unrebased) coordinate system.
    layers: list[tuple[str, Config]] = field(default_factory=list)
    # Per-layer own (includes, excludes) keyed by layer base and normalized
    # section key (underscores; `custom:<name>` for custom checks). Keeps each
    # layer's own patterns separate so sibling layers never leak into root.
    layer_rules: dict[str, dict[str, tuple[list[str], list[str]]]] = field(
        default_factory=dict
    )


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


def _validate_allow_cycles(entries: list[list[str]], path: str) -> None:
    """Validate allow-cycles entries (length >= 2, non-empty, no duplicates)."""
    for index, entry in enumerate(entries):
        if len(entry) < 2:
            raise ConfigError(f"{path} entries must contain at least 2 packages")
        seen: set[str] = set()
        for pkg in entry:
            stripped = pkg.strip()
            if not stripped:
                raise ConfigError(f"{path}[{index}] entries must be non-empty strings")
            normalized = posixpath.normpath(stripped)
            if normalized in seen:
                raise ConfigError(
                    f"{path}[{index}] contains duplicate package {normalized!r}"
                )
            seen.add(normalized)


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

    ds = config.directory_structure
    for name in (
        "included_files",
        "ignored_files",
        "count_excludes",
        "singleton_excludes",
    ):
        _validate_patterns(getattr(ds, name), f"directory-structure.{name}")

    _validate_dependency_direction(config.dependency_direction)


def _validate_dependency_direction(dd: DependencyDirectionLimits) -> None:
    """Validate dependency-direction per-language package cycle settings."""
    for lang in _DEP_LANG_SECTIONS:
        _validate_allow_cycles(
            getattr(dd, lang).allow_cycles,
            f"dependency-direction.{lang}.allow-cycles",
        )
    if not dd.typescript.tsconfig.strip():
        raise ConfigError("dependency-direction.typescript.tsconfig must be non-empty")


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
    _resolve_layer_dep_paths(normalized, "")
    has_gtk = "gtk_rules" in normalized
    config = _build(Config, normalized, "config")
    config.gtk_rules.configured = has_gtk
    config.custom_checks = _parse_custom_checks(raw_custom)
    _validate_config(config)
    return config


def _read_toml_file(path: Path) -> dict[str, Any]:
    """Read one TOML file and wrap parse/IO failures in ConfigError."""
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"{path}: {error}") from error
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: configuration root must be a table")
    return data


# Pattern-list fields merged by concatenation (later / deeper patterns win,
# and gitignore `!` negations can re-include earlier entries). Non-pattern lists
# and scalars are overridden by child configs.
_PATTERN_LIST_FIELDS: frozenset[str] = frozenset(
    {
        "includes",
        "excludes",
        "ignore_cycles",
        "forbid",
        "lint_rules",
        "ignore_rules",
        "included_files",
        "ignored_files",
        "count_excludes",
        "singleton_excludes",
    }
)


_DEP_LANG_SECTIONS: frozenset[str] = frozenset({"python", "zig", "typescript"})


def _is_pattern_field(key: str, value: Any) -> bool:
    """Return whether a normalized TOML key holds gitignore-style patterns."""
    return key in _PATTERN_LIST_FIELDS and isinstance(value, list)


def _is_section_name(key: str) -> bool:
    """Return whether a key is a built-in section name."""
    return key in {name.replace("-", "_") for name in BUILTIN_CHECKS}


def _merge_allow_cycles(parent: list[Any], child: list[Any]) -> list[Any]:
    """Merge allow-cycles lists by unordered-set union preserving order."""
    merged: list[Any] = []
    seen: set[tuple[str, ...]] = set()
    for entry in (*parent, *child):
        if not isinstance(entry, list) or not all(isinstance(p, str) for p in entry):
            merged.append(entry)
            continue
        key = tuple(sorted(set(entry)))
        if key in seen:
            continue
        seen.add(key)
        merged.append(list(key))
    return merged


def _merge_section_entry(prior: Any, key: str, value: Any, *, mode: str) -> Any:
    """Merge one key/value inside a section mapping according to mode."""
    if mode == "dep" and key in _DEP_LANG_SECTIONS and isinstance(value, dict):
        return _merge_section(
            prior if isinstance(prior, dict) else {}, value, mode="dep_lang"
        )
    if mode == "dep_lang" and key == "allow_cycles" and isinstance(value, list):
        return _merge_allow_cycles(prior if isinstance(prior, list) else [], value)
    if _is_pattern_field(key, value):
        return [*(prior if isinstance(prior, list) else []), *value]
    return value


def _merge_section(
    parent: dict[str, Any], child: dict[str, Any], *, mode: str = ""
) -> dict[str, Any]:
    """Merge one section mapping (pattern lists concatenate; scalars override)."""
    merged = dict(parent)
    for key, value in child.items():
        merged[key] = _merge_section_entry(merged.get(key), key, value, mode=mode)
    return merged


def _merge_layer(
    parent: dict[str, Any], child: dict[str, Any], is_root: bool
) -> dict[str, Any]:
    """Merge normalized raw tables (except custom-checks names) across layers."""
    merged = dict(parent)
    for key, value in child.items():
        if key in ("custom-checks", "custom_checks"):
            if not is_root:
                raise ConfigError(
                    f"{key} is only allowed in the root {CONFIG_FILENAME}"
                )
            merged["custom-checks"] = value
        elif (key == "common" or _is_section_name(key)) and isinstance(value, dict):
            prior = merged.get(key)
            mode = "dep" if key == "dependency_direction" else ""
            merged[key] = _merge_section(
                prior if isinstance(prior, dict) else {}, value, mode=mode
            )
        else:
            merged[key] = value
    return merged


def _collect_config_files(repo: Path) -> list[tuple[str, Path]]:
    """Find .code-health.toml files and reject legacy code-health.toml names."""
    found: list[tuple[str, Path]] = []
    for path in sorted(repo.rglob(CONFIG_FILENAME)):
        if not path.is_file() or ".git" in path.relative_to(repo).parts:
            continue
        rel_dir = path.parent.relative_to(repo).as_posix()
        found.append(("" if rel_dir == "." else rel_dir, path))

    for legacy in sorted(repo.rglob(LEGACY_CONFIG_FILENAME)):
        if not legacy.is_file() or ".git" in legacy.relative_to(repo).parts:
            continue
        rel = legacy.relative_to(repo).as_posix()
        rel_dir = PurePosixPath(rel).parent.as_posix()
        prefix = "" if rel_dir == "." else f"{rel_dir}/"
        raise ConfigError(
            f"{rel} is no longer supported; rename it to {prefix}{CONFIG_FILENAME}"
        )

    found.sort(key=lambda item: (item[0].count("/"), item[0]))
    return found


def _raw_rules(raw: dict[str, Any]) -> dict[str, tuple[list[str], list[str]]]:
    """Extract this layer's own (includes, excludes) per section before merging."""
    delta: dict[str, tuple[list[str], list[str]]] = {}
    for section_key, section_val in raw.items():
        if not isinstance(section_val, dict):
            continue
        if section_key == "common" or _is_section_name(section_key):
            norm_key = section_key.replace("-", "_")
            inc = section_val.get("includes", [])
            exc = section_val.get("excludes", [])
            delta[norm_key] = (list(inc), list(exc))
    if isinstance(raw.get("custom-checks"), dict):
        for name, table in raw["custom-checks"].items():
            if isinstance(table, dict):
                delta[f"custom:{name}"] = (
                    list(table.get("includes", [])),
                    list(table.get("excludes", [])),
                )
    return delta


def _normalize_layer_raw(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize section/field keys while keeping custom check names verbatim."""
    custom = {k: raw.pop(k) for k in ("custom-checks", "custom_checks") if k in raw}
    normalized = _normalize_keys(raw)
    if "custom-checks" in custom:
        normalized["custom-checks"] = custom["custom-checks"]
    elif "custom_checks" in custom:
        normalized["custom-checks"] = custom["custom_checks"]
    return normalized


def _resolve_dep_path(raw_path: str, rel_dir: str, label: str) -> str:
    """Resolve a relative package or tsconfig path against its config directory."""
    stripped = raw_path.strip()
    if not stripped:
        raise ConfigError(f"{label} must be non-empty")
    if posixpath.isabs(stripped) or stripped.startswith("/"):
        raise ConfigError(f"{label} path {raw_path!r} must be relative")
    resolved = (
        posixpath.normpath(stripped)
        if rel_dir == ""
        else posixpath.normpath(posixpath.join(rel_dir, stripped))
    )
    if resolved == ".." or resolved.startswith(("../", "/")):
        raise ConfigError(f"{label} path {raw_path!r} escapes repository root")
    return resolved


def _resolve_allow_cycles(entries: list[Any], rel_dir: str, label: str) -> list[Any]:
    """Validate and resolve one layer's allow-cycles entries to repo-relative form."""
    resolved: list[Any] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, list):
            resolved.append(entry)
            continue
        if len(entry) < 2:
            raise ConfigError(f"{label} entries must contain at least 2 packages")
        seen: set[str] = set()
        for pkg in entry:
            if not isinstance(pkg, str):
                raise ConfigError(f"{label}[{index}] entries must be strings")
            norm = _resolve_allow_pkg_path(pkg, rel_dir, f"{label}[{index}]")
            if norm in seen:
                raise ConfigError(
                    f"{label}[{index}] contains duplicate package {norm!r}"
                )
            seen.add(norm)
        resolved.append(sorted(seen))
    return resolved


def _resolve_allow_pkg_path(raw_path: str, rel_dir: str, label: str) -> str:
    """Resolve an allow-cycles package path, allowing `..` into parent packages.

    Nested configs may legitimately reference the parent or repository-root
    package (e.g. `["..", "a"]`); escaping above the repository root is rejected.
    """
    stripped = raw_path.strip()
    if not stripped or posixpath.isabs(stripped) or stripped.startswith("/"):
        raise ConfigError(f"{label} path {raw_path!r} must be relative")
    resolved = posixpath.normpath(posixpath.join(rel_dir, stripped))
    if resolved == ".." or resolved.startswith(("../", "/")):
        raise ConfigError(f"{label} path {raw_path!r} escapes repository root")
    return resolved


def _resolve_layer_dep_paths(raw: dict[str, Any], rel_dir: str) -> None:
    """Rebase explicit dependency-direction package/tsconfig paths in one layer."""
    dep = raw.get("dependency_direction")
    if not isinstance(dep, dict):
        return
    for lang in _DEP_LANG_SECTIONS:
        table = dep.get(lang)
        if not isinstance(table, dict):
            continue
        if "allow_cycles" in table and isinstance(table["allow_cycles"], list):
            table["allow_cycles"] = _resolve_allow_cycles(
                table["allow_cycles"],
                rel_dir,
                f"dependency-direction.{lang}.allow-cycles",
            )
        if (
            lang == "typescript"
            and "tsconfig" in table
            and isinstance(table["tsconfig"], str)
        ):
            table["tsconfig"] = _resolve_dep_path(
                table["tsconfig"],
                rel_dir,
                "dependency-direction.typescript.tsconfig",
            )


def load_config(directory: Path) -> Config:
    """Load root and nested .code-health.toml files into a layered Config.

    Returns the merged root-and-nested configuration (used by preflight and
    `code-health list`) with `layers` populated for per-directory resolution.
    """
    root = directory.resolve()
    files = _collect_config_files(root)
    raw_by_base: dict[str, dict[str, Any]] = {}
    for rel_dir, path in files:
        raw = _normalize_layer_raw(_read_toml_file(path))
        _resolve_layer_dep_paths(raw, rel_dir)
        raw_by_base[rel_dir] = raw

    def chain_raw_for(base: str) -> dict[str, Any]:
        """Return merged raw config along root-to-base ancestor chain."""
        chain: dict[str, Any] = {}
        prefixes = ["/".join(base.split("/")[:i]) for i in range(base.count("/") + 2)]
        for prefix in prefixes:
            if prefix in raw_by_base:
                chain = _merge_layer(chain, raw_by_base[prefix], is_root=(prefix == ""))
        return chain

    # `config` itself keeps historical full-merge reporting (tests and callers
    # inspecting root settings see merged values); `layers` stores each layer's
    # own-ancestor-chain config so `config_for(rel)` never leaks sibling
    # overrides (e.g. `legacy/package-cycles = false`) into other subtrees.
    merged_raw: dict[str, Any] = {}
    for base in sorted(raw_by_base, key=lambda b: (b.count("/"), b)):
        merged_raw = _merge_layer(merged_raw, raw_by_base[base], is_root=(base == ""))

    layers: list[tuple[str, Config]] = [("", parse_config(raw_by_base.get("", {})))]
    for base in sorted(raw_by_base, key=lambda b: (b.count("/"), b)):
        if base:
            layers.append((base, parse_config(chain_raw_for(base))))

    config = parse_config(merged_raw) if raw_by_base else parse_config({})
    config.layers = layers
    config.layer_rules = {base: _raw_rules(raw) for base, raw in raw_by_base.items()}
    config.layer_rules.setdefault("", {})
    return config

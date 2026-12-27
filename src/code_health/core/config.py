"""Generic TOML configuration parsing, layering, and validation."""

from __future__ import annotations

import copy
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass, replace
from pathlib import Path, PurePosixPath
from types import UnionType
from typing import Any, Union, get_args, get_origin, get_type_hints

from code_health.core.errors import ConfigError

CONFIG_FILENAME = ".code-health.toml"
LEGACY_CONFIG_FILENAME = "code-health.toml"
LOCAL_RULES_PARTS = (".code-health", "rules")
LOCAL_RULES_DIR_REL = ".code-health/rules"

RESERVED_COMMANDS = frozenset({"check", "list", "common"})
LEGACY_CUSTOM_KEYS = frozenset({"custom-checks", "custom_checks"})
CHECK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


@dataclass(slots=True)
class CommonOptions:
    """Global path filters shared across all rules."""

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
    """Complete generic code-health configuration."""

    common: CommonOptions = field(default_factory=CommonOptions)
    sections: dict[str, Any] = field(default_factory=dict)
    # Ordered per-directory config snapshots: (rel_dir_of_config, parsed Config).
    # Each Config holds merged options as seen from that config's directory;
    # pattern entries are kept in their original (unrebased) coordinate system.
    layers: list[tuple[str, Config]] = field(default_factory=list)
    # Each layer snapshot carries its OWN unmerged (includes, excludes) keyed
    # by `"common"` or the hyphenated manifest id.
    layer_rules: dict[str, tuple[list[str], list[str]]] = field(default_factory=dict)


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


def _validate_patterns(patterns: list[str], path: str) -> None:
    """Reject empty or whitespace-only glob patterns."""
    if any(not pattern.strip() for pattern in patterns):
        raise ConfigError(f"{path} entries must be non-empty")


def _validate_section_patterns(obj: Any, name: str) -> None:
    """Validate optional includes/excludes lists on a parsed settings object."""
    for field_name in ("includes", "excludes"):
        value = getattr(obj, field_name, None)
        if isinstance(value, list):
            _validate_patterns(value, f"{name}.{field_name}")


def _validate_top_level_key(key: str) -> None:
    """Reject reserved, legacy, or malformed top-level section names."""
    if key in LEGACY_CUSTOM_KEYS:
        raise ConfigError(
            f"{key} is no longer supported; migrate custom checks to rule packages"
        )
    if key in RESERVED_COMMANDS and key != "common":
        raise ConfigError(f"configuration section {key!r} uses a reserved command name")
    if key != "common" and not CHECK_NAME_RE.fullmatch(key):
        raise ConfigError(f"invalid configuration section name {key!r}")


def _require_dataclass_options(name: str, cls: Any) -> None:
    """Ensure an options registry entry is a dataclass type."""
    if not isinstance(cls, type) or not is_dataclass(cls):
        raise ConfigError(
            f"options registry entry for {name!r} must be a dataclass type"
        )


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
    known = {item.name for item in fields(cls)}
    for key in data:
        if key not in known:
            raise ConfigError(f"unknown configuration key {path}.{key}")
    values = {
        item.name: _coerce(data[item.name], hints[item.name], f"{path}.{item.name}")
        for item in fields(cls)
        if item.name in data and item.name in known
    }
    return cls(**values)


def _default_common_dict() -> dict[str, Any]:
    """Return a fresh normalized dict of default CommonOptions values."""
    defaults = CommonOptions()
    return {
        "includes": list(defaults.includes),
        "excludes": list(defaults.excludes),
    }


def _merge_common(parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
    """Merge [common] tables by concatenating includes and excludes."""
    merged = dict(parent)
    for key, value in child.items():
        if key in ("includes", "excludes") and isinstance(value, list):
            prior = merged.get(key)
            merged[key] = [*(prior if isinstance(prior, list) else []), *value]
        else:
            merged[key] = value
    return merged


def _merge_rule_section(
    cls: type[Any], parent: dict[str, Any], child: dict[str, Any], name: str
) -> dict[str, Any]:
    """Merge one rule's normalized section using its optional `merge` hook."""
    merge_hook = getattr(cls, "merge", None)
    if callable(merge_hook):
        merged = merge_hook(copy.deepcopy(parent), copy.deepcopy(child))
        if not isinstance(merged, dict):
            raise ConfigError(f"config.{name}.merge must return a table")
        return merged
    return _merge_common(parent, child)


def _build_rule_section(name: str, cls: type[Any], raw_section: Any) -> Any:
    """Build and validate one rule's settings dataclass from a normalized table."""
    _require_dataclass_options(name, cls)
    obj = _build(cls, raw_section, f"config.{name}")
    _validate_section_patterns(obj, name)
    validate = getattr(obj, "validate", None)
    if callable(validate):
        validate()
    return obj


def _disabled_section(name: str, cls: type[Any]) -> Any:
    """Build a disabled placeholder for a nested-only rule outside its subtree."""
    _require_dataclass_options(name, cls)
    field_names = {item.name for item in fields(cls)}
    if "enabled" in field_names:
        return cls(enabled=False)
    return cls()


def _normalize_document(
    data: dict[str, Any], base: str, options: Mapping[str, type[Any]]
) -> dict[str, Any]:
    """Validate top-level keys, normalize section contents, and run `prepare`."""
    if not isinstance(data, dict):
        raise ConfigError("configuration root must be a table")
    normalized: dict[str, Any] = {}
    for key, value in data.items():
        if not isinstance(key, str):
            raise ConfigError(f"invalid configuration section name {key!r}")
        _validate_top_level_key(key)
        if key != "common" and key not in options:
            raise ConfigError(f"unknown configuration key config.{key}")
        if not isinstance(value, dict):
            raise ConfigError(f"config.{key} must be a table")
        section = _normalize_keys(value)
        if key != "common":
            cls = options[key]
            _require_dataclass_options(key, cls)
            prepare = getattr(cls, "prepare", None)
            if callable(prepare):
                prepare(section, base)
        normalized[key] = section
    return normalized


def _build_config_from_raw(
    raw: dict[str, Any],
    options: Mapping[str, type[Any]],
    declared_order: list[str] | None = None,
) -> Config:
    """Construct and validate a Config from a normalized prepared table."""
    common_raw = raw.get("common")
    common = (
        _build(CommonOptions, common_raw, "config.common")
        if common_raw is not None
        else CommonOptions()
    )
    _validate_section_patterns(common, "common")

    sections: dict[str, Any] = {}
    order = (
        declared_order
        if declared_order is not None
        else [k for k in raw if k != "common"]
    )
    for name in order:
        if name in raw:
            sections[name] = _build_rule_section(name, options[name], raw[name])
    return Config(common=common, sections=sections)


def parse_config(
    data: dict[str, Any], options: Mapping[str, type[Any]] | None = None
) -> Config:
    """Parse and validate a decoded TOML document against an options registry.

    ``options`` maps hyphenated rule ids to their settings dataclass types.
    Absent rule sections are omitted from ``Config.sections``.
    """
    registry = options if options is not None else {}
    normalized = _normalize_document(data, "", registry)
    return _build_config_from_raw(normalized, registry)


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


def _is_ignored_config_path(parts: tuple[str, ...]) -> bool:
    """Return whether a relative config path lies inside .git or .code-health/rules."""
    return ".git" in parts or parts[:2] == LOCAL_RULES_PARTS


def _collect_config_files(repo: Path) -> list[tuple[str, Path]]:
    """Find .code-health.toml files and reject legacy code-health.toml names."""
    found: list[tuple[str, Path]] = []
    for path in sorted(repo.rglob(CONFIG_FILENAME)):
        if not path.is_file() or _is_ignored_config_path(path.relative_to(repo).parts):
            continue
        rel_dir = path.parent.relative_to(repo).as_posix()
        found.append(("" if rel_dir == "." else rel_dir, path))

    for legacy in sorted(repo.rglob(LEGACY_CONFIG_FILENAME)):
        if not legacy.is_file() or _is_ignored_config_path(
            legacy.relative_to(repo).parts
        ):
            continue
        rel = legacy.relative_to(repo).as_posix()
        rel_dir = PurePosixPath(rel).parent.as_posix()
        prefix = "" if rel_dir == "." else f"{rel_dir}/"
        raise ConfigError(
            f"{rel} is no longer supported; rename it to {prefix}{CONFIG_FILENAME}"
        )

    found.sort(key=lambda item: (item[0].count("/"), item[0]))
    return found


def configured_names(directory: Path) -> tuple[str, ...]:
    """Return all declared hyphenated rule ids across root and nested configs.

    Preserves declaration order across ``(depth, rel_dir)`` without importing
    any rule modules. Rejects legacy ``code-health.toml`` and invalid section
    names, and ignores ``.git`` and ``.code-health/rules``.
    """
    root = directory.resolve()
    ordered: list[str] = []
    seen: set[str] = set()
    for _rel_dir, path in _collect_config_files(root):
        data = _read_toml_file(path)
        for key, value in data.items():
            if not isinstance(key, str):
                raise ConfigError(f"{path}: invalid configuration section name {key!r}")
            _validate_top_level_key(key)
            if not isinstance(value, dict):
                raise ConfigError(f"{path}: config.{key} must be a table")
            if key != "common" and key not in seen:
                seen.add(key)
                ordered.append(key)
    return tuple(ordered)


def _merge_layer(
    parent: dict[str, Any],
    child: dict[str, Any],
    options: Mapping[str, type[Any]],
) -> dict[str, Any]:
    """Merge normalized prepared tables across config layers."""
    merged = dict(parent)
    for key, value in child.items():
        if key == "common":
            prior = merged.get("common")
            merged["common"] = _merge_common(
                prior if isinstance(prior, dict) else {}, value
            )
            continue
        if key in merged:
            merged[key] = _merge_rule_section(options[key], merged[key], value, key)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _raw_rules(raw: dict[str, Any]) -> dict[str, tuple[list[str], list[str]]]:
    """Extract this layer's own (includes, excludes) per hyphenated section id."""
    delta: dict[str, tuple[list[str], list[str]]] = {}
    for section_key, section_val in raw.items():
        if not isinstance(section_val, dict):
            continue
        inc = section_val.get("includes", [])
        exc = section_val.get("excludes", [])
        delta[section_key] = (
            list(inc) if isinstance(inc, list) else [],
            list(exc) if isinstance(exc, list) else [],
        )
    return delta


def _declared_order(raw_by_base: dict[str, dict[str, Any]]) -> list[str]:
    """Collect unique rule ids in breadth-first declaration order."""
    ordered: list[str] = []
    seen: set[str] = set()
    for base in sorted(raw_by_base, key=lambda b: (b.count("/"), b)):
        for key in raw_by_base[base]:
            if key != "common" and key not in seen:
                seen.add(key)
                ordered.append(key)
    return ordered


def _chain_raw_for(
    base: str,
    raw_by_base: dict[str, dict[str, Any]],
    options: Mapping[str, type[Any]],
) -> dict[str, Any]:
    """Return merged raw config along the root-to-base ancestor chain."""
    chain: dict[str, Any] = {}
    root_common = raw_by_base.get("", {}).get("common")
    if root_common is None or "excludes" not in root_common:
        chain["common"] = _default_common_dict()
    prefixes = (
        [""]
        if not base
        else [
            "",
            *("/".join(base.split("/")[:i]) for i in range(1, base.count("/") + 2)),
        ]
    )
    for prefix in prefixes:
        if prefix in raw_by_base:
            chain = _merge_layer(chain, raw_by_base[prefix], options)
    return chain


def _layer_with_rules(
    base: str,
    raw_by_base: dict[str, dict[str, Any]],
    options: Mapping[str, type[Any]],
    order: list[str],
) -> Config:
    """Build one layer's ancestor-chain Config and attach its own rules."""
    raw_layer = _chain_raw_for(base, raw_by_base, options)
    cfg = _build_config_from_raw(raw_layer, options, order)
    for name in order:
        if name not in cfg.sections:
            cfg.sections[name] = _disabled_section(name, options[name])
    cfg.sections = {name: cfg.sections[name] for name in order}
    cfg.layer_rules = _raw_rules(raw_by_base.get(base, {}))
    if base == "":
        # Root layer carries resolved common includes/excludes (including
        # defaults when [common] or its `excludes` is omitted), so explicit
        # excludes=[] disables defaults while bare [common] keeps them.
        cfg.layer_rules["common"] = (
            list(cfg.common.includes),
            list(cfg.common.excludes),
        )
    return cfg


def _resolve_top_enabled(config: Config, layers: list[tuple[str, Config]]) -> None:
    """Mark each top-level section enabled iff at least one layer enables it."""
    for name, section in list(config.sections.items()):
        if not is_dataclass(section) or not hasattr(section, "enabled"):
            continue
        any_enabled = any(
            bool(getattr(layer_cfg.sections[name], "enabled", False))
            for _base, layer_cfg in layers
            if name in layer_cfg.sections
        )
        if section.enabled != any_enabled:
            config.sections[name] = replace(section, enabled=any_enabled)


def load_config(
    directory: Path, options: Mapping[str, type[Any]] | None = None
) -> Config:
    """Load root and nested .code-health.toml files into a layered Config.

    ``options`` maps hyphenated rule ids to their settings dataclass types.
    Only explicitly declared sections are populated in ``Config.sections``.
    Nested-only rules receive disabled placeholders in ancestor layers outside
    their subtree.
    """
    registry = options if options is not None else {}
    root = directory.resolve()
    files = _collect_config_files(root)
    raw_by_base: dict[str, dict[str, Any]] = {}
    for rel_dir, path in files:
        raw_by_base[rel_dir] = _normalize_document(
            _read_toml_file(path), rel_dir, registry
        )

    order = _declared_order(raw_by_base)
    merged_raw: dict[str, Any] = {}
    root_common = raw_by_base.get("", {}).get("common")
    if root_common is None or "excludes" not in root_common:
        merged_raw["common"] = _default_common_dict()
    for base in sorted(raw_by_base, key=lambda b: (b.count("/"), b)):
        merged_raw = _merge_layer(merged_raw, raw_by_base[base], registry)

    layers: list[tuple[str, Config]] = [
        ("", _layer_with_rules("", raw_by_base, registry, order))
    ]
    for base in sorted(raw_by_base, key=lambda b: (b.count("/"), b)):
        if base:
            layers.append((base, _layer_with_rules(base, raw_by_base, registry, order)))

    config = _build_config_from_raw(merged_raw, registry, order)
    _resolve_top_enabled(config, layers)
    config.layers = layers
    config.layer_rules = dict(layers[0][1].layer_rules)
    return config

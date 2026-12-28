"""Configuration schema and layer hooks for dependency-direction."""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import Any

from code_health.rules import ConfigError, Options

from .languages.graph import (
    PackageCycleLimits,
    PythonPackageCycleLimits,
    TypeScriptPackageCycleLimits,
    ZigPackageCycleLimits,
)

_LANG_SECTIONS: frozenset[str] = frozenset({"python", "zig", "typescript"})
_TOP_PATTERN_FIELDS: frozenset[str] = frozenset(
    {"includes", "excludes", "ignore_cycles"}
)


def _validate_patterns(patterns: list[str], path: str) -> None:
    """Reject empty or whitespace-only glob patterns."""
    if any(not pattern.strip() for pattern in patterns):
        raise ConfigError(f"{path} entries must be non-empty")


def _resolve_dep_path(raw_path: str, rel_dir: str, label: str) -> str:
    """Resolve a relative package or tsconfig path against its config directory."""
    stripped = raw_path.strip()
    if not stripped or posixpath.isabs(stripped) or stripped.startswith("/"):
        raise ConfigError(f"{label} path {raw_path!r} must be relative and non-empty")
    resolved = posixpath.normpath(
        posixpath.join(rel_dir, stripped) if rel_dir else stripped
    )
    if resolved == ".." or resolved.startswith(("../", "/")):
        raise ConfigError(f"{label} path {raw_path!r} escapes repository root")
    return resolved


def _resolve_import_roots(roots: list[Any], base: str) -> list[str]:
    """Validate explicit Python roots and rebase only where declared."""
    label = "dependency-direction.python.import-roots"
    resolved: list[str] = []
    for root in roots:
        if not isinstance(root, str):
            raise ConfigError(f"{label} entries must be strings")
        if PureWindowsPath(root.strip()).drive or "\x00" in root:
            raise ConfigError(f"{label} path {root!r} must be relative and non-empty")
        resolved.append(_resolve_dep_path(root.replace("\\", "/"), base, label))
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
            norm = _resolve_dep_path(pkg, rel_dir, f"{label}[{index}]")
            if norm in seen:
                raise ConfigError(
                    f"{label}[{index}] contains duplicate package {norm!r}"
                )
            seen.add(norm)
        resolved.append(sorted(seen))
    return resolved


def _validate_allow_cycles(entries: list[list[str]], path: str) -> None:
    """Validate allow-cycles entries (length >= 2, relative, non-empty, unique)."""
    for index, entry in enumerate(entries):
        if len(entry) < 2:
            raise ConfigError(f"{path} entries must contain at least 2 packages")
        seen: set[str] = set()
        for pkg in entry:
            normalized = _resolve_dep_path(pkg, "", f"{path}[{index}]")
            if normalized in seen:
                raise ConfigError(
                    f"{path}[{index}] contains duplicate package {normalized!r}"
                )
            seen.add(normalized)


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


def _merge_lang_section(
    parent: dict[str, Any], child: dict[str, Any]
) -> dict[str, Any]:
    """Merge one per-language dependency-direction subtable."""
    merged = dict(parent)
    for key, value in child.items():
        prior = merged.get(key)
        if key == "allow_cycles" and isinstance(value, list):
            merged[key] = _merge_allow_cycles(
                prior if isinstance(prior, list) else [], value
            )
        elif key == "ignore_cycles" and isinstance(value, list):
            merged[key] = [
                *(prior if isinstance(prior, list) else []),
                *value,
            ]
        else:
            merged[key] = value
    return merged


@dataclass(slots=True)
class Settings(Options):
    """Dependency graph configuration."""

    ignore_cycles: list[str] = field(default_factory=list)
    python: PythonPackageCycleLimits = field(default_factory=PythonPackageCycleLimits)
    zig: ZigPackageCycleLimits = field(default_factory=ZigPackageCycleLimits)
    typescript: TypeScriptPackageCycleLimits = field(
        default_factory=TypeScriptPackageCycleLimits
    )

    @classmethod
    def prepare(cls, raw: dict[str, Any], base: str) -> None:
        """Rebase package, import root and tsconfig paths in one config layer."""
        for lang in _LANG_SECTIONS:
            table = raw.get(lang)
            if not isinstance(table, dict):
                continue
            if "package_cycles" in table:
                raise ConfigError(
                    f"dependency-direction.{lang}.package-cycles was removed. "
                    "Delete the key. Package cycle checks always run."
                )
            roots = table.get("import_roots")
            if lang == "python" and isinstance(roots, list):
                table["import_roots"] = _resolve_import_roots(roots, base)
            if isinstance(table.get("allow_cycles"), list):
                table["allow_cycles"] = _resolve_allow_cycles(
                    table["allow_cycles"],
                    base,
                    f"dependency-direction.{lang}.allow-cycles",
                )
            if lang == "typescript" and isinstance(table.get("tsconfig"), str):
                table["tsconfig"] = _resolve_dep_path(
                    table["tsconfig"],
                    base,
                    "dependency-direction.typescript.tsconfig",
                )

    @classmethod
    def merge(cls, parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
        """Recursively merge normalized dependency-direction sections."""
        merged = dict(parent)
        for key, value in child.items():
            prior = merged.get(key)
            if key in _LANG_SECTIONS and isinstance(value, dict):
                merged[key] = _merge_lang_section(
                    prior if isinstance(prior, dict) else {}, value
                )
            elif key in _TOP_PATTERN_FIELDS and isinstance(value, list):
                merged[key] = [
                    *(prior if isinstance(prior, list) else []),
                    *value,
                ]
            else:
                merged[key] = value
        return merged

    def validate(self) -> None:
        """Validate dependency-direction patterns and per-language cycle settings."""
        _validate_patterns(self.includes, "dependency-direction.includes")
        _validate_patterns(self.excludes, "dependency-direction.excludes")
        for lang in _LANG_SECTIONS:
            _validate_allow_cycles(
                getattr(self, lang).allow_cycles,
                f"dependency-direction.{lang}.allow-cycles",
            )
        _resolve_dep_path(
            self.typescript.tsconfig,
            "",
            "dependency-direction.typescript.tsconfig",
        )


__all__ = [
    "PackageCycleLimits",
    "PythonPackageCycleLimits",
    "Settings",
    "TypeScriptPackageCycleLimits",
    "ZigPackageCycleLimits",
]

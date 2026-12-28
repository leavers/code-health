"""Configuration schema and layer hooks for dependency-cycles."""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import Any

from code_health.rules import ConfigError, Options

_LANG_SECTIONS = ("python", "zig", "typescript")


@dataclass(slots=True)
class PythonSettings:
    """Python import resolution and cycle exemptions."""

    allow_cycles: list[list[str]] = field(default_factory=list)
    import_roots: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ZigSettings:
    """Zig import resolution and cycle exemptions."""

    allow_cycles: list[list[str]] = field(default_factory=list)
    include_zig_tests: bool = False


@dataclass(slots=True)
class TypeScriptSettings:
    """TypeScript and JavaScript import resolution and cycle exemptions."""

    allow_cycles: list[list[str]] = field(default_factory=list)
    tsconfig: str = "tsconfig.json"


def _resolve_dep_path(raw: Any, base: str, label: str) -> str:
    """Normalize a relative path against its declaring directory."""
    if not isinstance(raw, str):
        raise ConfigError(f"{label} path must be a string")
    path = raw.strip().replace("\\", "/")
    if (
        not path
        or "\x00" in path
        or PureWindowsPath(path).anchor
        or PureWindowsPath(posixpath.normpath(path)).drive
    ):
        raise ConfigError(f"{label} path {raw!r} must be relative and non-empty")
    resolved = posixpath.normpath(posixpath.join(base, path))
    if resolved == ".." or resolved.startswith("../"):
        raise ConfigError(f"{label} path {raw!r} escapes repository root")
    return resolved


def _resolve_node(raw: Any, base: str, label: str) -> str:
    """A layer may exempt only nodes strictly below its own directory."""
    node = _resolve_dep_path(raw, base, label)
    if node == ".":
        raise ConfigError(f"{label} repository root cannot be a cycle node")
    if base and not node.startswith(f"{base}/"):
        raise ConfigError(f"{label} path {raw!r} escapes the configuration directory")
    return node


def _resolve_cycle(entry: Any, base: str, label: str) -> list[str]:
    """Canonicalize an exact set of distinct sibling files and directories."""
    if not isinstance(entry, list) or len(entry) < 2:
        raise ConfigError(f"{label} must be an array of at least 2 nodes")
    nodes: set[str] = set()
    for raw in entry:
        node = _resolve_node(raw, base, label)
        if node in nodes:
            raise ConfigError(f"{label} contains duplicate node {node!r}")
        nodes.add(node)
    if len({posixpath.dirname(node) for node in nodes}) != 1:
        raise ConfigError(f"{label} nodes must be in the same directory")
    return sorted(nodes)


def _prepare_cycles(table: dict[str, Any], base: str, label: str) -> None:
    """Reject removed options and rebase one table's exact exemptions once."""
    if "ignore_cycles" in table:
        raise ConfigError(
            f"{label}.ignore-cycles was removed. Use allow-cycles with exact node sets."
        )
    if "package_cycles" in table:
        raise ConfigError(
            f"{label}.package-cycles was removed. Delete the key. "
            "Cycles are checked at every directory level."
        )
    if "allow_cycles" not in table:
        return
    entries = table["allow_cycles"]
    if not isinstance(entries, list):
        raise ConfigError(f"{label}.allow-cycles must be an array of node arrays")
    table["allow_cycles"] = [
        _resolve_cycle(entry, base, f"{label}.allow-cycles[{index}]")
        for index, entry in enumerate(entries)
    ]


@dataclass(slots=True)
class Settings(Options):
    """Shared and per-language dependency cycle settings."""

    allow_cycles: list[list[str]] = field(default_factory=list)
    python: PythonSettings = field(default_factory=PythonSettings)
    zig: ZigSettings = field(default_factory=ZigSettings)
    typescript: TypeScriptSettings = field(default_factory=TypeScriptSettings)

    @classmethod
    def prepare(cls, raw: dict[str, Any], base: str) -> None:
        """Resolve paths in one configuration layer before inheritance."""
        _prepare_cycles(raw, base, "dependency-cycles")
        for lang in _LANG_SECTIONS:
            table = raw.get(lang)
            if isinstance(table, dict):
                _prepare_cycles(table, base, f"dependency-cycles.{lang}")
        python = raw.get("python")
        if isinstance(python, dict) and isinstance(python.get("import_roots"), list):
            python["import_roots"] = [
                _resolve_dep_path(root, base, "dependency-cycles.python.import-roots")
                for root in python["import_roots"]
            ]
        ts = raw.get("typescript")
        if isinstance(ts, dict) and "tsconfig" in ts:
            ts["tsconfig"] = _resolve_dep_path(
                ts["tsconfig"], base, "dependency-cycles.typescript.tsconfig"
            )

    @classmethod
    def merge(cls, parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
        """Accumulate patterns and canonical exemptions, overriding resolver options."""
        merged = parent | child
        for key in parent.keys() & child.keys():
            prior, value = parent[key], child[key]
            if key == "allow_cycles":
                unique = dict.fromkeys(tuple(entry) for entry in (*prior, *value))
                merged[key] = [list(entry) for entry in unique]
            elif key in ("includes", "excludes"):
                if isinstance(prior, list) and isinstance(value, list):
                    merged[key] = prior + value
            elif (
                key in _LANG_SECTIONS
                and isinstance(prior, dict)
                and isinstance(value, dict)
            ):
                merged[key] = cls.merge(prior, value)
        return merged

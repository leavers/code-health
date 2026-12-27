"""TypeScript/JavaScript package cross-reference cycle detection."""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from tree_sitter_language_pack import get_parser

from code_health.core.config import TypeScriptPackageCycleLimits
from code_health.core.models import Blocker

from .cycles import (
    GraphParts,
    PackageCycleQuery,
    package_cycle_blockers,
    package_dir,
    rel_join,
)

TS_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
_JS_EXTENSIONS = (".jsx", ".js", ".mjs", ".cjs")
_JSONC_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/')
_JSON_STRING = re.compile(r'"(?:\\.|[^"\\])*"')
_TRAILING_COMMA = re.compile(r",\s*([}\]])")


@dataclass(slots=True, frozen=True)
class _TsConfigPaths:
    """Normalized compilerOptions.paths mapping from a tsconfig file."""

    base_dir: str = ""
    entries: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(slots=True, frozen=True)
class _Resolver:
    """Shared lookup tables for resolving TS/JS specifiers to known files."""

    known: set[str]
    paths: _TsConfigPaths


@dataclass(slots=True)
class _PackageGraph:
    """Package-level adjacency list and representative file evidence."""

    adj: dict[str, set[str]] = field(default_factory=dict)
    pkg_files: dict[str, list[str]] = field(default_factory=dict)
    edge_examples: dict[tuple[str, str], tuple[str, str]] = field(default_factory=dict)


def _match_known(base: str, known: set[str]) -> str | None:
    """Return the first known TS/JS file matching base, extension, or index."""
    if not base:
        return next(
            (f"index{ext}" for ext in TS_EXTENSIONS if f"index{ext}" in known),
            None,
        )
    candidates = (
        base,
        *(f"{base}{ext}" for ext in TS_EXTENSIONS),
        *(f"{base}/index{ext}" for ext in TS_EXTENSIONS),
    )
    return next((item for item in candidates if item in known), None)


@lru_cache(maxsize=3)
def _cached_parser(parser_name: str) -> Any:
    """Return a cached tree-sitter parser for TS/TSX/JS import extraction."""
    return get_parser(parser_name)  # type: ignore[arg-type]


def _parser_name(source: str) -> str:
    """Select the tree-sitter parser name matching a file extension."""
    suffix = posixpath.splitext(source)[1].lower()
    if suffix == ".tsx":
        return "tsx"
    if suffix in _JS_EXTENSIONS:
        return "javascript"
    return "typescript"


def _string_literal_value(node: Any | None) -> str | None:
    """Strip matching surrounding quotes from a TS/JS string AST node."""
    if node is None or node.type != "string" or node.text is None:
        return None
    raw = node.text.decode("utf-8", errors="replace")
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"'}:
        return raw[1:-1]
    return None


def _statement_source(node: Any) -> Any | None:
    """Return the module source string node for an import or export statement."""
    source = node.child_by_field_name("source")
    if source is not None:
        return source
    if node.type == "import_statement":
        for child in node.children:
            if child.type == "import_require_clause":
                return child.child_by_field_name("source")
            if child.type == "string":
                return child
        return None
    strings = [child for child in node.children if child.type == "string"]
    if node.child_by_field_name("value") is not None:
        return None
    has_from = any(child.type == "from" for child in node.children)
    return strings[-1] if has_from and strings else None


def _call_specifier_node(node: Any) -> Any | None:
    """Return the first string argument node of a dynamic import() or require()."""
    func = node.child_by_field_name("function")
    if func is None:
        return None
    is_dynamic_import = func.type == "import"
    is_require = func.type == "identifier" and func.text == b"require"
    if not (is_dynamic_import or is_require):
        return None
    args = node.child_by_field_name("arguments")
    if args is None:
        return None
    for child in args.named_children:
        if child.type == "comment":
            continue
        return child if child.type == "string" else None
    return None


def _node_specifier(node: Any) -> Any | None:
    """Return the specifier string node if an AST node represents a dependency."""
    if node.type in {"import_statement", "export_statement"}:
        return _statement_source(node)
    if node.type == "call_expression":
        return _call_specifier_node(node)
    return None


def _extract_specifiers(source: str, content: str) -> list[str]:
    """Extract unique import/export/require/dynamic-import specifiers via AST."""
    tree = _cached_parser(_parser_name(source)).parse(content.encode("utf-8"))
    seen: set[str] = set()
    ordered: list[str] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        value = _string_literal_value(_node_specifier(node))
        if value and value not in seen:
            seen.add(value)
            ordered.append(value)
        if node.child_count:
            stack.extend(reversed(node.children))
    return ordered


def _strip_jsonc_comments(text: str) -> str:
    """Remove // and /* */ comments outside double-quoted JSON strings."""
    return _JSONC_TOKEN.sub(
        lambda match: match.group(0) if match.group(0).startswith('"') else "",
        text,
    )


def _strip_trailing_commas(text: str) -> str:
    """Remove trailing commas before } or ] outside double-quoted JSON strings."""
    parts: list[str] = []
    pos = 0
    for match in _JSON_STRING.finditer(text):
        parts.append(_TRAILING_COMMA.sub(r"\1", text[pos : match.start()]))
        parts.append(match.group(0))
        pos = match.end()
    parts.append(_TRAILING_COMMA.sub(r"\1", text[pos:]))
    return "".join(parts)


def _decode_tsconfig(tsconfig_path: Path) -> dict[str, object] | None:
    """Read and parse tsconfig JSON (with JSONC comment and trailing comma support)."""
    try:
        raw = tsconfig_path.read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        cleaned = _strip_trailing_commas(_strip_jsonc_comments(raw))
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            return None
    return parsed if isinstance(parsed, dict) else None


def _extract_path_entries(raw_paths: object) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Extract ordered (pattern, targets) pairs from compilerOptions.paths."""
    if not isinstance(raw_paths, dict):
        return ()
    entries: list[tuple[str, tuple[str, ...]]] = []
    for pattern, targets in raw_paths.items():
        if not isinstance(pattern, str) or pattern.count("*") > 1:
            continue
        if not isinstance(targets, list):
            continue
        clean = tuple(item for item in targets if isinstance(item, str))
        if clean:
            entries.append((pattern, clean))
    return tuple(entries)


def _load_tsconfig_paths(root: Path, tsconfig_rel: str) -> _TsConfigPaths:
    """Load compilerOptions.baseUrl and paths without following extends."""
    if posixpath.isabs(tsconfig_rel):
        return _TsConfigPaths()
    tsconfig_path = (root / tsconfig_rel).resolve()
    if not tsconfig_path.is_relative_to(root.resolve()):
        return _TsConfigPaths()
    try:
        if not tsconfig_path.is_file():
            return _TsConfigPaths()
    except OSError:
        return _TsConfigPaths()
    data = _decode_tsconfig(tsconfig_path)
    if data is None:
        return _TsConfigPaths()
    options = data.get("compilerOptions")
    if not isinstance(options, dict):
        return _TsConfigPaths()
    entries = _extract_path_entries(options.get("paths"))
    if not entries:
        return _TsConfigPaths()
    tsconfig_dir = posixpath.dirname(tsconfig_rel)
    base_url = options.get("baseUrl")
    if isinstance(base_url, str) and base_url.strip():
        base_dir = rel_join(tsconfig_dir, base_url)
        if base_dir is None:
            return _TsConfigPaths()
    else:
        base_dir = tsconfig_dir
    return _TsConfigPaths(base_dir=base_dir, entries=entries)


def _match_path_pattern(pattern: str, specifier: str) -> str | None:
    """Return the wildcard capture for specifier, or None if pattern misses."""
    if "*" not in pattern:
        return "" if pattern == specifier else None
    prefix, suffix = pattern.split("*", 1)
    if len(specifier) < len(prefix) + len(suffix):
        return None
    if not specifier.startswith(prefix) or not specifier.endswith(suffix):
        return None
    end = len(specifier) - len(suffix) if suffix else None
    return specifier[len(prefix) : end]


def _pattern_priority(pattern: str) -> tuple[int, int]:
    """Sort key: exact patterns first, then longest literal prefix."""
    if "*" not in pattern:
        return (0, len(pattern))
    prefix = pattern.split("*", 1)[0]
    return (1, -len(prefix))


def _resolve_tsconfig_specifier(specifier: str, resolver: _Resolver) -> str | None:
    """Resolve a non-relative specifier via tsconfig compilerOptions.paths.

    Only the single highest-priority matching pattern is consulted (TypeScript
    module resolution never falls back to broader patterns after a match).
    """
    for pattern, targets in sorted(
        resolver.paths.entries,
        key=lambda entry: _pattern_priority(entry[0]),
    ):
        matched = _match_path_pattern(pattern, specifier)
        if matched is None:
            continue
        for target in targets:
            base = rel_join(resolver.paths.base_dir, target.replace("*", matched))
            if base is None:
                continue
            hit = _match_known(base, resolver.known)
            if hit is not None:
                return hit
        return None
    return None


def _resolve_specifier(source: str, specifier: str, resolver: _Resolver) -> str | None:
    """Resolve a relative or tsconfig-aliased TS/JS specifier to a known file."""
    if specifier.startswith("."):
        base = rel_join(posixpath.dirname(source), specifier)
        return _match_known(base, resolver.known) if base is not None else None
    if not resolver.paths.entries:
        return None
    return _resolve_tsconfig_specifier(specifier, resolver)


def _record_file_edges(
    source: str, content: str, resolver: _Resolver, graph: _PackageGraph
) -> None:
    """Extract imports from one file and add cross-package edges to graph."""
    src_pkg = package_dir(source, is_python=False, py_init_dirs=set())
    for specifier in _extract_specifiers(source, content):
        target = _resolve_specifier(source, specifier, resolver)
        if target is None:
            continue
        dst_pkg = package_dir(target, is_python=False, py_init_dirs=set())
        if dst_pkg == src_pkg:
            continue
        graph.adj.setdefault(src_pkg, set()).add(dst_pkg)
        graph.edge_examples.setdefault((src_pkg, dst_pkg), (source, target))


def find_package_cycles(
    query: PackageCycleQuery,
) -> list[Blocker]:
    """Find TypeScript/JavaScript package-level cross-reference cycles."""
    limits = query.limits
    assert isinstance(limits, TypeScriptPackageCycleLimits)
    resolver = _Resolver(
        known=set(query.files),
        paths=_load_tsconfig_paths(query.root, limits.tsconfig),
    )

    return package_cycle_blockers(
        "typescript-package-cycle", query, _make_builder(resolver)
    )


def _make_builder(resolver: _Resolver) -> Callable:
    """Return a graph builder closure bound to a TS resolver."""

    def graph_builder(files: list[str], read_text: Callable[[str], str]) -> GraphParts:
        """Build TS package adjacency, file map, and sample file pairs."""
        graph = _PackageGraph()
        for rel in sorted(files):
            graph.pkg_files.setdefault(
                package_dir(rel, is_python=False, py_init_dirs=set()), []
            ).append(rel)
            _record_file_edges(rel, read_text(rel), resolver, graph)
        return graph.adj, graph.pkg_files, graph.edge_examples

    return graph_builder


__all__ = ["find_package_cycles"]

"""Resolve TypeScript and JavaScript imports for file and package graphs."""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from code_health.rules import Blocker
from tree_sitter_language_pack import get_parser

from .graph import (
    FileEdge,
    GraphParts,
    PackageCycleQuery,
    TypeScriptPackageCycleLimits,
    package_cycle_blockers,
    package_dir,
    rel_join,
)

TS_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
# TypeScript NodeNext probes source and declaration files before emitted JS.
_JS_SUBSTITUTIONS = {
    ".js": (".ts", ".tsx", ".d.ts", ".js", ".jsx"),
    ".jsx": (".tsx", ".ts", ".d.ts", ".jsx", ".js"),
    ".mjs": (".mts", ".d.mts", ".mjs"),
    ".cjs": (".cts", ".d.cts", ".cjs"),
}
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
    exports: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class _PackageGraph:
    """Package-level adjacency list and representative file evidence."""

    adj: dict[str, set[str]] = field(default_factory=dict)
    pkg_files: dict[str, list[str]] = field(default_factory=dict)
    edge_examples: dict[tuple[str, str], FileEdge] = field(default_factory=dict)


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
    if suffix in _JS_SUBSTITUTIONS:
        return "javascript"
    return "typescript"


def _string_literal_value(node: Any) -> str | None:
    """Strip matching surrounding quotes from a TS/JS string AST node."""
    if node.type != "string" or node.text is None:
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


def _worker_url(node: Any) -> Any | None:
    """Match local script URLs even when assigned before Worker construction."""
    constructor = node.child_by_field_name("constructor")
    args = node.child_by_field_name("arguments")
    if constructor is None or constructor.text != b"URL" or args is None:
        return None
    values = [child for child in args.named_children if child.type != "comment"]
    if len(values) != 2 or values[1].text != b"import.meta.url":
        return None
    return values[0]


def _resolve_relative(
    source: str, specifier: str, known: set[str], *, worker: bool = False
) -> str | None:
    """Resolve a local module or Worker URL from the importing file."""
    if worker and not specifier.startswith(("./", "../")):
        return None
    base = rel_join(posixpath.dirname(source), specifier)
    return _resolve_path(base, known, worker=worker) if base is not None else None


def _resolve_path(base: str, known: set[str], *, worker: bool = False) -> str | None:
    """Worker URLs prefer the runtime file and never target declarations."""
    stem, suffix = posixpath.splitext(base)
    candidates = _JS_SUBSTITUTIONS.get(suffix, ())
    if worker:
        if suffix not in TS_EXTENSIONS:
            return None
        candidates = (suffix, *candidates)
    for ext in candidates:
        target = stem + ext
        if worker and target.endswith((".d.ts", ".d.mts", ".d.cts")):
            continue
        if target in known:
            return target
    return None if worker else _match_known(base, known)


def resolved_imports(
    source: str, content: str, resolver: _Resolver
) -> list[tuple[str, int]]:
    """Return known targets and 1-based module literal lines in source order."""
    tree = _cached_parser(_parser_name(source)).parse(content.encode("utf-8"))
    imports: list[tuple[str, int]] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        stack.extend(reversed(node.named_children))
        is_url = node.type == "new_expression"
        literal = _worker_url(node) if is_url else _node_specifier(node)
        if literal is None or not (specifier := _string_literal_value(literal)):
            continue
        target = (
            _resolve_relative(source, specifier, resolver.known, worker=True)
            if is_url
            else _resolve_specifier(source, specifier, resolver)
        )
        if target is not None:
            imports.append((target, literal.start_point.row + 1))
    return imports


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


def _read_repo_json(
    root: Path, relative: str, *, jsonc: bool = False
) -> dict[str, object] | None:
    """Only read regular files whose resolved paths stay inside the repo."""
    if posixpath.isabs(relative):
        return None
    try:
        path = (root / relative).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8")
        if jsonc:
            raw = _strip_trailing_commas(_strip_jsonc_comments(raw))
        parsed = json.loads(raw)
    except OSError, ValueError, RecursionError:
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
    data = _read_repo_json(root, tsconfig_rel, jsonc=True)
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


def _package_exports(
    folder: Path, name: str, exports: object, known: set[str]
) -> dict[str, str]:
    """Support explicit string exports for the package root and exact subpaths."""
    if isinstance(exports, str):
        exports = {".": exports}
    if not isinstance(exports, dict):
        return {}
    targets = {}
    for key, value in exports.items():
        if key != "." and not key.startswith("./"):
            continue
        if not isinstance(value, str) or not value.startswith("./"):
            continue
        if "*" in key or {"..", "node_modules"}.intersection(Path(value).parts):
            continue
        target = (folder / value).as_posix()
        if target in known:
            targets[name + key[1:]] = target
    return targets


def make_resolver(repo: Path, known: set[str], tsconfig: str) -> _Resolver:
    """Index unambiguous workspace exports from ancestors of selected sources."""
    folders = {folder for source in known for folder in Path(source).parents}
    packages: dict[str, dict[str, str]] = {}
    for folder in folders:
        if "node_modules" in folder.parts:
            continue
        data = _read_repo_json(repo, (folder / "package.json").as_posix())
        if data is None:
            continue
        name = data.get("name")
        if not isinstance(name, str) or not re.fullmatch(
            r"(?:@[\w.-]+/)?[\w-][\w.-]*", name
        ):
            continue
        if name in packages:
            packages[name] = {}
            continue
        packages[name] = _package_exports(folder, name, data.get("exports"), known)
    exports = {k: v for package in packages.values() for k, v in package.items()}
    return _Resolver(known, _load_tsconfig_paths(repo, tsconfig), exports)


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
            # Only extensions written in the paths target get an exact lookup first.
            if target.endswith(TS_EXTENSIONS) and base in resolver.known:
                return base
            hit = _resolve_path(base, resolver.known)
            if hit is not None:
                return hit
        return None
    return None


def _resolve_specifier(source: str, specifier: str, resolver: _Resolver) -> str | None:
    """Resolve relative imports, tsconfig aliases, then workspace exports."""
    if specifier.startswith("."):
        return _resolve_relative(source, specifier, resolver.known)
    return _resolve_tsconfig_specifier(specifier, resolver) or resolver.exports.get(
        specifier
    )


def _record_file_edges(
    source: str, content: str, resolver: _Resolver, graph: _PackageGraph
) -> None:
    """Extract imports from one file and add cross-package edges to graph."""
    src_pkg = package_dir(source, is_python=False, py_init_dirs=set())
    for target, line in resolved_imports(source, content, resolver):
        dst_pkg = package_dir(target, is_python=False, py_init_dirs=set())
        if dst_pkg == src_pkg:
            continue
        graph.adj.setdefault(src_pkg, set()).add(dst_pkg)
        graph.edge_examples.setdefault(
            (src_pkg, dst_pkg), FileEdge(source, target, line)
        )


def find_package_cycles(
    query: PackageCycleQuery,
) -> list[Blocker]:
    """Find TypeScript/JavaScript package-level cross-reference cycles."""
    limits = query.limits
    assert isinstance(limits, TypeScriptPackageCycleLimits)
    resolver = make_resolver(query.root, set(query.files), limits.tsconfig)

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


__all__ = ["find_package_cycles", "make_resolver", "resolved_imports"]

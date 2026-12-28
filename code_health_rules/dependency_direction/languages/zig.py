"""Zig package cross-reference cycle detection."""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_health.rules import Blocker
from tree_sitter_language_pack import get_parser

from .graph import (
    FileEdge,
    GraphParts,
    PackageCycleQuery,
    ZigPackageCycleLimits,
    package_cycle_blockers,
    package_dir,
    rel_join,
)

MAX_PAIR_EXAMPLES = 3


@dataclass(slots=True, frozen=True)
class _ZigContext:
    """Shared lookup tables for resolving Zig package imports."""

    known: set[str]
    module_map: dict[str, str]
    include_tests: bool = False


# Keep the legacy block-comment extension without touching Zig strings or // lines.
_LEXEMES = re.compile(
    r'//[^\n]*|\\\\[^\n]*|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|/\*[\s\S]*?\*/'
)


def _parse(content: str) -> Any:
    """Parse Zig source while preserving original line numbers."""
    if "/*" in content:
        content = _LEXEMES.sub(
            lambda m: " " + "\n" * m[0].count("\n") if m[0].startswith("/*") else m[0],
            content,
        )
    return get_parser("zig").parse(content.encode()).root_node


def _nodes(root: Any, *, skip_tests: bool = False) -> Iterator[Any]:
    """Walk syntax nodes in source order, pruning entire test declarations."""
    stack = [root]
    while stack:
        node = stack.pop()
        if skip_tests and node.type == "test_declaration":
            continue
        yield node
        stack.extend(reversed(node.named_children))


def _children(node: Any) -> list[Any]:
    """Return arguments or fields without intervening comments."""
    return [c for c in node.named_children if c.type != "comment"] if node else []


def _literal(node: Any) -> str | None:
    """Accept only plain, statically known string literals."""
    if node and node.type == "string" and not node.has_error and b"\\" not in node.text:
        return node.text[1:-1].decode()
    return None


def _text(node: Any) -> str:
    """Read a name or selector from a syntax node."""
    return node.text.decode() if node else ""


def _fields(node: Any) -> dict[str, Any]:
    """Keep nested module options separate from their enclosing initializer."""
    items = next((c for c in _children(node) if c.type == "initializer_list"), None)
    return {
        _text(c.child_by_field_name("left")): c.child_by_field_name("right")
        for c in _children(items)
        if c.type == "assignment_expression"
    }


def _callee(node: Any) -> str:
    """Read a call's function or method expression."""
    return _text(node.child_by_field_name("function")) if node else ""


def _args(node: Any) -> list[Any]:
    """Return positional call arguments."""
    return _children(node.child_by_field_name("arguments"))


def _root_path(call: Any) -> str | None:
    """Only literal repository paths identify source modules, never generated files."""
    if _callee(call) not in {"b.createModule", "b.addModule"}:
        return None
    args = _args(call)
    root = _fields(args[-1]).get(".root_source_file") if args else None
    if _callee(root) in {"b.path", ".path"}:
        args = _args(root)
        path = _literal(args[0]) if len(args) == 1 else None
    else:
        path = _literal(_fields(root).get(".cwd_relative"))
    return rel_join("", path) if path else None


class _ModuleMap(dict[str, str]):
    """Module bindings with an unambiguous fallback for unreachable files."""

    def __init__(self, build_tree: Any = None) -> None:
        super().__init__()
        self.build_tree = build_tree
        self.local: dict[str, dict[str, str | None]] = {}
        self.ambiguous: set[str] = set()

    def bind(
        self, local: dict[str, str | None] | None, name: str | None, target: str | None
    ) -> None:
        """Conflicts and unresolved local overrides must never pick a winner."""
        if not name:
            return
        if local is not None:
            local[name] = target if local.get(name, target) == target else None
        if target is None or self.get(name, target) != target:
            self.ambiguous.add(name)
            self.pop(name, None)
        elif name not in self.ambiguous:
            self[name] = target

    def intersect(self, source: str, bindings: dict[str, str | None]) -> None:
        """A source may only use bindings all its module instances agree on."""
        previous = self.local.get(source)
        self.local[source] = (
            bindings
            if previous is None
            else {
                name: path
                for name, path in previous.items()
                if path is not None and bindings.get(name) == path
            }
        )

    def propagate(self, imports: dict[str, list[tuple[str, int]]]) -> None:
        """Follow relative imports within each module, stopping at other roots."""
        roots = self.local.keys() & imports.keys()
        for root in roots:
            bindings = self.local[root]
            pending = [root]
            seen: set[str] = set()
            while pending:
                source = pending.pop()
                if source in seen:
                    continue
                seen.add(source)
                pending.extend(
                    target
                    for target, _ in imports[source]
                    if target in imports and target not in roots
                )
                if source != root:
                    self.intersect(source, bindings)


def _ancestor(node: Any, kind: str) -> Any:
    """Find the nearest enclosing scope of the given kind."""
    while node and node.type != kind:
        node = node.parent
    return node


class _Build:
    """Index constant bindings and simple module factories without running Zig."""

    def __init__(self, root: Any) -> None:
        self.root = root
        self.variables: dict[tuple[Any, str], Any] = {}
        self.returns: dict[str, Any] = {}
        self.calls: list[Any] = []
        self.functions: dict[str, Any] = {}
        for node in _nodes(root):
            if node.type == "variable_declaration":
                self._variable(node)
            elif node.type == "function_declaration":
                self.functions[_text(node.child_by_field_name("name"))] = node
            elif node.type == "return_expression":
                fn = _ancestor(node, "function_declaration")
                if fn:
                    name = _text(fn.child_by_field_name("name"))
                    self.returns[name] = (
                        None if name in self.returns else node.named_child(0)
                    )
            elif node.type == "call_expression":
                self.calls.append(node)
        self._parameters()

    def _variable(self, node: Any) -> None:
        """Index constants in their lexical block."""
        parts = _children(node)
        if len(parts) < 2 or not any(c.type == "const" for c in node.children):
            return
        self.variables[node.parent, _text(parts[0])] = parts[-1]

    def _parameters(self) -> None:
        """Follow forwarded dependency structs only for agreeing call sites."""
        actuals: dict[tuple[Any, str], set[Any]] = defaultdict(set)
        for call in self.calls:
            fn = self.functions.get(_callee(call))
            if not fn:
                continue
            params = next((n for n in _children(fn) if n.type == "parameters"), None)
            for param, arg in zip(_children(params), _args(call)):
                name = _text(param.child_by_field_name("name"))
                actuals[fn, name].add(
                    self._lookup(arg) if arg.type == "identifier" else arg
                )
        for key, values in actuals.items():
            self.variables[key] = values.pop() if len(values) == 1 else None

    def _lookup(self, node: Any) -> Any:
        """Resolve a local identifier without conflating names from other functions."""
        name = _text(node)
        scope = node.parent
        while scope:
            if (scope, name) in self.variables:
                return self.variables[scope, name]
            scope = scope.parent
        return None

    def resolve(self, node: Any) -> Any:
        """Follow identifiers, struct fields and single-return helpers."""
        fields: list[str] = []
        seen: set[Any] = set()
        while node and node not in seen:
            seen.add(node)
            if node.type == "identifier":
                node = self._lookup(node)
            elif node.type == "field_expression":
                fields.append("." + _text(node.child_by_field_name("member")))
                node = node.child_by_field_name("object")
            elif (
                node.type == "index_expression"
                and _text(node.child_by_field_name("index")) == "0.."
            ):
                node = node.child_by_field_name("object")
            elif node.type == "try_expression":
                node = node.named_child(0)
            elif _callee(node) in self.returns:
                node = self.returns[_callee(node)]
            elif fields:
                node = _fields(node).get(fields.pop())
            else:
                return node
        return None

    def _imports(self, table: Any) -> Iterator[tuple[str | None, str | None]]:
        """Unpack literal import tables, including named arrays and concatenations."""
        pending = [table]
        seen: set[Any] = set()
        while pending:
            node = self.resolve(pending.pop())
            if not node or node in seen:
                continue
            seen.add(node)
            fields = _fields(node)
            if ".module" in fields:
                yield (
                    _literal(fields.get(".name")),
                    _root_path(self.resolve(fields[".module"])),
                )
            elif node.type in {
                "unary_expression",
                "binary_expression",
                "initializer_list",
            }:
                pending.extend(_children(node))
            else:
                pending.extend(
                    c for c in _children(node) if c.type == "initializer_list"
                )

    def modules(self) -> _ModuleMap:
        """Index published names and imports local to each known module root."""
        modules = _ModuleMap(self.root)
        roots = {call: path for call in self.calls if (path := _root_path(call))}
        instances: dict[Any, dict[str, str | None]] = {call: {} for call in roots}
        for call in self.calls:
            func, args = _callee(call), _args(call)
            if func == "b.addModule" and args:
                modules.bind(None, _literal(args[0]), roots.get(call))
            if call in instances:
                for name, target in self._imports(_fields(args[-1]).get(".imports")):
                    modules.bind(instances[call], name, target)
            elif func.endswith(".addImport") and len(args) == 2:
                receiver = call.child_by_field_name("function").child_by_field_name(
                    "object"
                )
                owner = self.resolve(receiver)
                if owner in instances:
                    modules.bind(
                        instances[owner],
                        _literal(args[0]),
                        roots.get(self.resolve(args[1])),
                    )
        for call, path in roots.items():
            modules.intersect(path, instances[call])
        return modules


def _parse_build_zig_modules(root: Path) -> _ModuleMap:
    """Extract custom module name to normalized root source file mappings."""
    build_zig = root / "build.zig"
    root_resolved = root.resolve()
    try:
        if not build_zig.is_file() or not build_zig.resolve().is_relative_to(
            root_resolved
        ):
            return _ModuleMap()
    except OSError:
        return _ModuleMap()
    try:
        raw = build_zig.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return _ModuleMap()
    return _Build(_parse(raw)).modules()


def _static_imports(
    source: str, tree: Any, include_tests: bool
) -> list[tuple[str, int]]:
    """Normalize relative file paths and retain module names and line numbers."""
    imports: list[tuple[str, int]] = []
    for node in _nodes(tree, skip_tests=not include_tests):
        if node.type != "builtin_function" or node.named_child(0).text != b"@import":
            continue
        args = _children(node.named_children[-1])
        specifier = _literal(args[0]) if len(args) == 1 else None
        if specifier and specifier.endswith(".zig"):
            specifier = rel_join(posixpath.dirname(source), specifier)
        if specifier:
            imports.append((specifier, node.start_point[0] + 1))
    return imports


def _targets(
    source: str, imports: list[tuple[str, int]], ctx: _ZigContext
) -> Iterator[tuple[str, int]]:
    """Resolve names only after the source's module scope is known."""
    modules = ctx.module_map
    bindings = (
        modules.local.get(source, modules)
        if isinstance(modules, _ModuleMap)
        else modules
    )
    for name, line in imports:
        target = name if name.endswith(".zig") else bindings.get(name)
        if target is not None and target in ctx.known:
            yield target, line


def resolved_imports(
    source: str, content: str, ctx: _ZigContext
) -> list[tuple[str, int]]:
    """Resolve literal imports in source order, keeping their one-based lines."""
    imports = _static_imports(source, _parse(content), ctx.include_tests)
    return list(_targets(source, imports, ctx))


def import_edges(
    root: Path,
    known: set[str],
    read_text: Callable[[str], str],
    include_tests: Callable[[str], bool],
) -> Iterator[FileEdge]:
    """Parse once per file, then propagate module scopes before resolving names."""
    modules = _parse_build_zig_modules(root)
    imports = {}
    for source in sorted(known):
        tree = modules.build_tree if source == "build.zig" else None
        if tree is None:
            tree = _parse(read_text(source))
        imports[source] = _static_imports(source, tree, include_tests(source))
    modules.propagate(imports)
    ctx = _ZigContext(known, modules)
    for source, entries in imports.items():
        for target, line in _targets(source, entries, ctx):
            yield FileEdge(source, target, line)


def _record_edge(
    pair: FileEdge,
    pkg_adj: dict[str, set[str]],
    pair_examples: dict[tuple[str, str], list[FileEdge]],
) -> None:
    """Record one cross-package file dependency and keep sample file pairs."""
    src_pkg = package_dir(pair.source, is_python=False, py_init_dirs=set())
    dst_pkg = package_dir(pair.target, is_python=False, py_init_dirs=set())
    if src_pkg == dst_pkg:
        return
    edge = (src_pkg, dst_pkg)
    pkg_adj.setdefault(src_pkg, set()).add(dst_pkg)
    examples = pair_examples.setdefault(edge, [])
    if len(examples) < MAX_PAIR_EXAMPLES and all(p[:2] != pair[:2] for p in examples):
        examples.append(pair)


def find_package_cycles(
    query: PackageCycleQuery,
) -> list[Blocker]:
    """Find Zig package-level cross-reference cycles."""
    limits = query.limits
    assert isinstance(limits, ZigPackageCycleLimits)

    def graph_builder(files: list[str], read_text: Callable[[str], str]) -> GraphParts:
        """Build package adjacency and representative pairs from scoped imports."""
        pkg_files: dict[str, list[str]] = {}
        pkg_adj: dict[str, set[str]] = {}
        pair_examples: dict[tuple[str, str], list[FileEdge]] = {}
        for source in sorted(files):
            pkg = package_dir(source, is_python=False, py_init_dirs=set())
            pkg_files.setdefault(pkg, []).append(source)
        for edge in import_edges(
            query.root, set(files), read_text, lambda _: limits.include_zig_tests
        ):
            _record_edge(edge, pkg_adj, pair_examples)
        return pkg_adj, pkg_files, pair_examples

    return package_cycle_blockers("zig-package-cycle", query, graph_builder)


__all__ = ["find_package_cycles", "import_edges", "resolved_imports"]

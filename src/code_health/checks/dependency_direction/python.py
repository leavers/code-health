"""Python package cross-reference cycle detection."""

from __future__ import annotations

import ast
import os
import posixpath
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from code_health.core.models import Blocker

from .cycles import (
    GraphParts,
    PackageCycleQuery,
    package_cycle_blockers,
    package_dir,
    rel_join,
)

RULE_NAME = "python-package-cycle"

PRUNED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        ".zig-cache",
        "dist",
        "experiments",
        "node_modules",
        "playwright-report",
        "test-results",
        "zig-out",
        "zig-pkg",
    }
)


def _climb(directory: str, steps: int) -> str | None:
    """Move upward ``steps`` directory levels, returning None if escaping root."""
    parts = [part for part in directory.split("/") if part]
    for _ in range(steps):
        if not parts:
            return None
        parts.pop()
    return "/".join(parts)


def _candidate_prefixes(
    source: str, level: int, module: str, py_init_dirs: set[str]
) -> list[str]:
    """Return ordered candidate module path prefixes for one Python import."""
    directory = source.rsplit("/", 1)[0] if "/" in source else ""
    rel_module = module.replace(".", "/")
    if level > 0:
        base = _climb(directory, level - 1)
        if base is None:
            return []
        if not rel_module:
            return [base]
        joined = rel_join(base, rel_module)
        return [joined] if joined is not None else []
    if not rel_module:
        return []
    prefixes: list[str] = []
    for root in _absolute_roots(directory, py_init_dirs):
        joined = rel_join(root, rel_module)
        if joined is not None:
            prefixes.append(joined)
    return prefixes


def _absolute_roots(directory: str, py_init_dirs: set[str]) -> list[str]:
    """Return import search roots for an absolute import from ``directory``.

    Regular-package files search the directory containing the top-level regular
    package (climbing continuous ``__init__.py`` ancestors). Non-package files
    search ancestor directories that are not themselves regular packages (so
    `src` is a search root for `src/main.py` and `src/pkg/ns/main.py`, whereas
    `src/pkg` is not when `src/pkg/__init__.py` exists). Repository root is last.
    """
    current = directory
    while current and current in py_init_dirs:
        current = current.rsplit("/", 1)[0] if "/" in current else ""
    if directory not in py_init_dirs and current != directory:
        # Non-package subdirectory inside a regular package: only directories
        # above the regular package chain (e.g. `src` for `src/pkg/ns`) plus
        # repo root are search roots; subdirs like `src/pkg/ns` or `a/ns` must
        # never shadow sibling top-level packages.
        outer: list[str] = []
        parent = current
        while parent:
            if parent not in py_init_dirs:
                outer.append(parent)
            parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
        outer.reverse()
        roots = outer[:1] if outer and current else []
        return [*roots, ""]
    if directory not in py_init_dirs:
        # Non-package hierarchy: outermost non-package root plus repo root.
        parent = directory
        chain: list[str] = []
        while parent:
            chain.append(parent)
            parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
        outermost = chain[-1] if chain else ""
        return [outermost, ""] if outermost else [""]
    # Regular package files search the parent of the top-level package chain,
    # then fall back to the repository root (handles both src-layout
    # `import b.b` and root-anchored `import src.b.b`).
    return [*([current] if current else []), ""]


def _best_module(prefix: str, known: set[str]) -> str | None:
    """Resolve one prefix to a known ``.py`` module or package ``__init__.py``."""
    if not prefix:
        return "__init__.py" if "__init__.py" in known else None
    for candidate in (f"{prefix}.py", f"{prefix}/__init__.py"):
        if candidate in known:
            return candidate
    return None


def _is_type_checking_test(test: ast.expr) -> bool:
    """Return whether an ``if`` condition guards a ``TYPE_CHECKING`` block."""
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    if isinstance(test, ast.Attribute):
        return test.attr == "TYPE_CHECKING"
    return False


class _RuntimeImportVisitor(ast.NodeVisitor):
    """Collect runtime ``Import`` and ``ImportFrom`` nodes, skipping TYPE_CHECKING."""

    def __init__(self) -> None:
        self.imports: list[ast.Import | ast.ImportFrom] = []

    def visit_If(self, node: ast.If) -> None:  # noqa: N802
        """Skip ``TYPE_CHECKING``-only branches while visiting runtime branches."""
        if _is_type_checking_test(node.test):
            for stmt in node.orelse:
                self.visit(stmt)
            return
        if (
            isinstance(node.test, ast.UnaryOp)
            and isinstance(node.test.op, ast.Not)
            and _is_type_checking_test(node.test.operand)
        ):
            for stmt in node.body:
                self.visit(stmt)
            return
        for stmt in node.body:
            self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_Import(self, node: ast.Import) -> None:  # noqa: N802
        """Record an ``import ...`` statement."""
        self.imports.append(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:  # noqa: N802
        """Record a ``from ... import ...`` statement."""
        self.imports.append(node)


@dataclass(slots=True, frozen=True)
class _PythonImportEnv:
    """Resolution environment for Python module specifiers."""

    source: str
    known: set[str]
    py_init_dirs: set[str]


def _resolve_python_in(env: _PythonImportEnv, level: int, module: str) -> list[str]:
    """Resolve a Python reference inside a prepared environment."""
    prefixes = _candidate_prefixes(env.source, level, module, env.py_init_dirs)
    for prefix in prefixes:
        match = _best_module(prefix, env.known)
        if match is not None:
            return [match]
    return []


def _resolve_import_node(
    env: _PythonImportEnv, node: ast.Import | ast.ImportFrom
) -> list[str]:
    """Resolve one runtime import AST node to zero or more known file paths."""
    if isinstance(node, ast.Import):
        targets: list[str] = []
        for alias in node.names:
            targets.extend(_resolve_python_in(env, 0, alias.name))
        return targets

    module = node.module or ""
    level = node.level
    targets = _resolve_python_in(env, level, module)
    for alias in node.names:
        if alias.name == "*":
            continue
        sub_module = f"{module}.{alias.name}" if module else alias.name
        targets.extend(_resolve_python_in(env, level, sub_module))
    return targets


def _file_targets(
    source: str,
    content: str,
    known: set[str],
    py_init_dirs: set[str],
) -> list[str]:
    """Parse one Python file and return deduplicated runtime import targets."""
    try:
        tree = ast.parse(content, filename=source)
    except SyntaxError:
        return []
    visitor = _RuntimeImportVisitor()
    visitor.visit(tree)
    seen: set[str] = set()
    targets: list[str] = []
    env = _PythonImportEnv(source=source, known=known, py_init_dirs=py_init_dirs)
    for node in visitor.imports:
        for target in _resolve_import_node(env, node):
            if target not in seen:
                seen.add(target)
                targets.append(target)
    return targets


@dataclass(slots=True)
class _PackageGraph:
    """Directed package dependency graph and sample file-level edges."""

    pkg_of: dict[str, str]
    pkg_files: dict[str, list[str]]
    adj: dict[str, set[str]] = field(default_factory=dict)
    pair_examples: dict[tuple[str, str], list[tuple[str, str]]] = field(
        default_factory=dict
    )

    def add_edge(self, source: str, target: str) -> None:
        """Record a cross-package edge between two distinct packages."""
        src_pkg = self.pkg_of[source]
        dst_pkg = self.pkg_of[target]
        if src_pkg == dst_pkg:
            return
        self.adj.setdefault(src_pkg, set()).add(dst_pkg)
        examples = self.pair_examples.setdefault((src_pkg, dst_pkg), [])
        pair = (source, target)
        if pair not in examples and len(examples) < 2:
            examples.append(pair)


def _build_package_graph(
    files: list[str],
    read_text: Callable[[str], str],
    py_init_dirs: set[str],
    known_files: list[str] | None = None,
) -> _PackageGraph:
    """Map Python files to packages and collect cross-package runtime import edges."""
    ordered = sorted(files)
    known = set(known_files) if known_files is not None else set(ordered)
    pkg_of: dict[str, str] = {}
    pkg_files: dict[str, list[str]] = {}
    for rel in ordered:
        pkg = package_dir(rel, is_python=True, py_init_dirs=py_init_dirs)
        pkg_of[rel] = pkg
        pkg_files.setdefault(pkg, []).append(rel)

    graph = _PackageGraph(pkg_of=pkg_of, pkg_files=pkg_files)
    for rel in known:
        if rel not in pkg_of:
            pkg_of[rel] = package_dir(rel, is_python=True, py_init_dirs=py_init_dirs)
    for source in ordered:
        for target in _file_targets(source, read_text(source), known, py_init_dirs):
            graph.add_edge(source, target)
    return graph


def _make_builder(py_init_dirs: set[str]) -> Callable:
    """Return a graph builder closure bound to ``py_init_dirs``."""

    def graph_builder(files: list[str], read_text: Callable[[str], str]) -> GraphParts:
        """Build Python package adjacency, file map, and sample pairs."""
        graph = _build_package_graph(files, read_text, py_init_dirs)
        return graph.adj, graph.pkg_files, graph.pair_examples

    return graph_builder


def find_package_cycles(
    query: PackageCycleQuery,
) -> list[Blocker]:
    """Find Python package-level cross-reference cycles.

    Args:
        query: Package files, reader, and package-cycle limits.

    Returns:
        Deterministic ``python-package-cycle`` blockers for disallowed cycle sets.
    """
    if not query.files:
        return []
    return package_cycle_blockers(RULE_NAME, query, _make_builder(query.init_dirs))


__all__ = ["RULE_NAME", "find_package_cycles"]


def _python_init_dirs(
    repo: Path, selected_files: Iterable[str] | None = None
) -> set[str]:
    """Collect repo-relative directories physically containing ``__init__.py``.

    Ancestor directories of ``selected_files`` (plus their targets) are checked
    directly so explicit ``includes`` into pruned trees (`experiments`, `.venv`,
    etc.) keep physical package boundaries; non-pruned trees are also walked.
    """
    root_resolved = repo.resolve()

    def has_local_init(directory: str) -> bool:
        """Return whether ``directory`` has a non-escaping ``__init__.py``."""
        init_file = repo / directory / "__init__.py"
        try:
            return init_file.is_file() and init_file.resolve().is_relative_to(
                root_resolved
            )
        except OSError:
            return False

    dirs: set[str] = set()
    for rel in selected_files or ():
        directory = posixpath.dirname(rel)
        while True:
            if has_local_init(directory):
                dirs.add(directory)
            parent = posixpath.dirname(directory)
            if parent == directory:
                break
            directory = parent

    dir_excludes = {
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".git",
    }
    for root_str, subdirs, filenames in os.walk(repo):
        subdirs[:] = [
            name
            for name in subdirs
            if name not in dir_excludes and name not in PRUNED_DIRS
        ]
        if "__init__.py" not in filenames:
            continue
        parent = Path(root_str).relative_to(repo).as_posix()
        rel_parent = "" if parent == "." else parent
        if has_local_init(rel_parent):
            dirs.add(rel_parent)
    return dirs

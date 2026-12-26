"""Python package cross-reference cycle detection."""

from __future__ import annotations

import ast
import posixpath
from collections.abc import Callable
from dataclasses import dataclass, field

from code_health.core.config import PackageCycleLimits
from code_health.core.models import Blocker

from .cycles import (
    CycleEvidence,
    format_cycle_blockers,
    package_dir,
    simple_cycle_sets,
)

RULE_NAME = "python-package-cycle"


def _join_prefix(directory: str, relative: str) -> str | None:
    """Join a repository-relative directory and suffix without escaping root."""
    raw = f"{directory}/{relative}" if directory else relative
    normalized = posixpath.normpath(raw)
    if normalized == ".." or normalized.startswith("../"):
        return None
    return "" if normalized == "." else normalized


def _climb(directory: str, steps: int) -> str | None:
    """Move upward ``steps`` directory levels, returning None if escaping root."""
    parts = [part for part in directory.split("/") if part]
    for _ in range(steps):
        if not parts:
            return None
        parts.pop()
    return "/".join(parts)


def _candidate_prefixes(source: str, level: int, module: str) -> list[str]:
    """Return ordered candidate module path prefixes for one Python import."""
    directory = source.rsplit("/", 1)[0] if "/" in source else ""
    rel_module = module.replace(".", "/")
    if level > 0:
        base = _climb(directory, level - 1)
        if base is None:
            return []
        if not rel_module:
            return [base]
        joined = _join_prefix(base, rel_module)
        return [joined] if joined is not None else []
    if not rel_module:
        return []
    prefixes: list[str] = []
    root = directory
    while True:
        joined = _join_prefix(root, rel_module)
        if joined is not None:
            prefixes.append(joined)
        if not root:
            return prefixes
        root = root.rsplit("/", 1)[0] if "/" in root else ""


def _best_module(prefix: str, known: set[str]) -> str | None:
    """Resolve one prefix to a known ``.py`` module or package ``__init__.py``."""
    if not prefix:
        return "__init__.py" if "__init__.py" in known else None
    for candidate in (f"{prefix}.py", f"{prefix}/__init__.py"):
        if candidate in known:
            return candidate
    return None


def resolve_python(source: str, level: int, module: str, known: set[str]) -> list[str]:
    """Resolve a Python module reference to its best matching known file."""
    for prefix in _candidate_prefixes(source, level, module):
        match = _best_module(prefix, known)
        if match is not None:
            return [match]
    return []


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


def _resolve_import_node(
    source: str, node: ast.Import | ast.ImportFrom, known: set[str]
) -> list[str]:
    """Resolve one runtime import AST node to zero or more known file paths."""
    if isinstance(node, ast.Import):
        targets: list[str] = []
        for alias in node.names:
            targets.extend(resolve_python(source, 0, alias.name, known))
        return targets

    module = node.module or ""
    level = node.level
    targets = resolve_python(source, level, module, known)
    for alias in node.names:
        if alias.name == "*":
            continue
        sub_module = f"{module}.{alias.name}" if module else alias.name
        targets.extend(resolve_python(source, level, sub_module, known))
    return targets


def _file_targets(source: str, content: str, known: set[str]) -> list[str]:
    """Parse one Python file and return deduplicated runtime import targets."""
    try:
        tree = ast.parse(content, filename=source)
    except SyntaxError:
        return []
    visitor = _RuntimeImportVisitor()
    visitor.visit(tree)
    seen: set[str] = set()
    targets: list[str] = []
    for node in visitor.imports:
        for target in _resolve_import_node(source, node, known):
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
) -> _PackageGraph:
    """Map Python files to packages and collect cross-package runtime import edges."""
    ordered = sorted(files)
    known = set(ordered)
    pkg_of: dict[str, str] = {}
    pkg_files: dict[str, list[str]] = {}
    for rel in ordered:
        pkg = package_dir(rel, is_python=True, py_init_dirs=py_init_dirs)
        pkg_of[rel] = pkg
        pkg_files.setdefault(pkg, []).append(rel)

    graph = _PackageGraph(pkg_of=pkg_of, pkg_files=pkg_files)
    for source in ordered:
        for target in _file_targets(source, read_text(source), known):
            graph.add_edge(source, target)
    return graph


def _cycle_file_pairs(
    witnesses: dict[frozenset[str], list[str]],
    to_report: list[frozenset[str]],
    pair_examples: dict[tuple[str, str], list[tuple[str, str]]],
) -> dict[frozenset[str], list[tuple[str, str]]]:
    """Select one representative file edge per step along each witness cycle."""
    result: dict[frozenset[str], list[tuple[str, str]]] = {}
    for cycle_set in to_report:
        witness = witnesses[cycle_set]
        pairs: list[tuple[str, str]] = []
        for index in range(len(witness) - 1):
            examples = pair_examples.get((witness[index], witness[index + 1]))
            if examples:
                pairs.append(examples[0])
        result[cycle_set] = pairs
    return result


def find_package_cycles(
    files: list[str],
    read_text: Callable[[str], str],
    py_init_dirs: set[str],
    limits: PackageCycleLimits,
) -> list[Blocker]:
    """Find Python package-level cross-reference cycles.

    Args:
        files: Repository-relative POSIX paths of Python files selected for checks.
        read_text: Callable reading the text contents of a repo-relative file path.
        py_init_dirs: Directories containing ``__init__.py`` (``""`` for root).
        limits: Per-language package cycle whitelist and ignore configuration.

    Returns:
        Deterministic ``python-package-cycle`` blockers for disallowed cycle sets.
    """
    if not files:
        return []
    graph = _build_package_graph(files, read_text, py_init_dirs)
    witnesses = simple_cycle_sets(graph.adj)
    allowed = {frozenset(entry) for entry in limits.allow_cycles}
    to_report = [cycle_set for cycle_set in witnesses if cycle_set not in allowed]
    pkg_file_pairs = _cycle_file_pairs(witnesses, to_report, graph.pair_examples)
    evidence = CycleEvidence(
        witnesses=witnesses,
        pkg_files=graph.pkg_files,
        pkg_file_pairs=pkg_file_pairs,
    )
    return format_cycle_blockers(RULE_NAME, to_report, evidence, limits.ignore_cycles)


__all__ = ["RULE_NAME", "find_package_cycles", "resolve_python"]

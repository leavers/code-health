"""Python package cross-reference cycle detection."""

from __future__ import annotations

import ast
import os
import posixpath
import shlex
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from code_health.rules import Blocker

from .graph import (
    FileEdge,
    GraphParts,
    PackageCycleQuery,
    PythonPackageCycleLimits,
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


def _pytest_pythonpath(repo: Path) -> list[str]:
    """Read pytest's native or ini-style search paths without loading the project."""
    project = repo / "pyproject.toml"
    try:
        if not project.is_file() or not project.resolve().is_relative_to(repo):
            return []
        tool = tomllib.loads(project.read_text(encoding="utf-8")).get("tool")
        pytest = tool.get("pytest") if isinstance(tool, dict) else None
        if not isinstance(pytest, dict):
            return []
        options = pytest.get("ini_options", pytest)
        paths = options.get("pythonpath") if isinstance(options, dict) else None
        if isinstance(paths, str):
            return shlex.split(paths)
        return paths if isinstance(paths, list) else []
    except OSError, ValueError, RecursionError:
        return []


def import_roots(repo: Path, configured: list[str]) -> tuple[str, ...]:
    """Collect repository-local roots in explicit, pytest, then src layout order."""
    repo = repo.resolve()
    paths = [*configured, *_pytest_pythonpath(repo)]
    src = repo / "src"
    if src.is_dir() and not any((p / "__init__.py").is_file() for p in (repo, src)):
        paths.append("src")
    roots: dict[str, None] = {}
    for path in paths:
        if not isinstance(path, str) or not path.strip() or PureWindowsPath(path).drive:
            continue
        root = rel_join("", path)
        if root is None or "\x00" in root:
            continue
        try:
            if (repo / root).resolve().is_relative_to(repo):
                roots[root] = None
        except OSError:
            continue
    return tuple(roots)


def _absolute_roots(directory: str, py_init_dirs: set[str]) -> list[str]:
    """Return import search roots for an absolute import from ``directory``.

    If ``directory`` sits inside any regular package (including across one or
    more namespace-package gaps without ``__init__.py``), search only the
    directory containing the outermost regular package and the repository root;
    intermediate directories under a regular package are never import roots.
    Standalone scripts may also import files in their own directory.
    """
    if "" in py_init_dirs:
        return [""]
    chain: list[str] = []
    parent = directory
    while parent:
        chain.append(parent)
        parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
    chain.reverse()
    pos = next((i for i, d in enumerate(chain) if d in py_init_dirs), None)
    if pos is not None:
        return [chain[pos - 1], ""] if pos > 0 else [""]
    return [directory, chain[0], ""] if chain else [""]


def _best_module(prefix: str, known: set[str]) -> str | None:
    """Resolve one prefix to a known ``.py`` module or package ``__init__.py``."""
    if not prefix:
        return "__init__.py" if "__init__.py" in known else None
    for candidate in (f"{prefix}/__init__.py", f"{prefix}.py"):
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

    directory: str
    known: set[str]
    roots: tuple[str, ...]

    def resolve(self, level: int, module: str, name: str = "") -> str | None:
        """Prefer an imported submodule, falling back to its defining module."""
        roots = self.roots
        if level:
            base = _climb(self.directory, level - 1)
            if base is None:
                return None
            roots = (base,)
        for root in roots:
            prefix = posixpath.join(root, module.replace(".", "/")) if module else root
            if name and name != "*":
                child = _best_module(posixpath.join(prefix, name), self.known)
                if child is not None:
                    return child
            target = _best_module(prefix, self.known)
            if target is not None:
                return target
        return None


@dataclass(slots=True, frozen=True)
class PythonResolver:
    """Import targets, package boundaries and search roots for one config layer."""

    known: set[str]
    py_init_dirs: set[str]
    roots: tuple[str, ...]


def resolved_imports(
    source: str, content: str, resolver: PythonResolver
) -> list[tuple[str, int]]:
    """Return runtime import targets with their 1-based statement lines."""
    visitor = _RuntimeImportVisitor()
    try:
        tree = ast.parse(content.removeprefix("\ufeff"), filename=source)
        visitor.visit(tree)
    except SyntaxError, ValueError, RecursionError:
        return []
    directory = posixpath.dirname(source)
    local_roots = _absolute_roots(directory, resolver.py_init_dirs)
    search = dict.fromkeys((*resolver.roots, *local_roots))
    env = _PythonImportEnv(directory, resolver.known, tuple(search))
    targets: dict[tuple[str, int], None] = {}
    for node in visitor.imports:
        for alias in node.names:
            if isinstance(node, ast.Import):
                target = env.resolve(0, alias.name)
            else:
                target = env.resolve(node.level, node.module or "", alias.name)
            if target is not None:
                targets[target, node.lineno] = None
    return list(targets)


def _make_builder(query: PackageCycleQuery) -> Callable:
    """Bind the standalone package graph to the same Python import roots."""
    limits = query.limits
    configured = (
        limits.import_roots if isinstance(limits, PythonPackageCycleLimits) else []
    )
    roots = import_roots(query.root, configured)
    init_dirs = query.init_dirs

    def graph_builder(files: list[str], read_text: Callable[[str], str]) -> GraphParts:
        """Build Python package adjacency, file map, and sample pairs."""
        resolver = PythonResolver(set(files), init_dirs, roots)
        owners = {
            path: package_dir(path, is_python=True, py_init_dirs=init_dirs)
            for path in files
        }
        adj: dict[str, set[str]] = {}
        pkg_files: dict[str, list[str]] = {}
        examples: dict[tuple[str, str], FileEdge] = {}
        for source in sorted(files):
            src = owners[source]
            pkg_files.setdefault(src, []).append(source)
            for target, line in resolved_imports(source, read_text(source), resolver):
                dst = owners[target]
                if src != dst:
                    adj.setdefault(src, set()).add(dst)
                    examples.setdefault((src, dst), FileEdge(source, target, line))
        return adj, pkg_files, examples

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
    return package_cycle_blockers(RULE_NAME, query, _make_builder(query))


__all__ = [
    "PythonResolver",
    "RULE_NAME",
    "find_package_cycles",
    "import_roots",
    "resolved_imports",
]


def _python_init_dirs(
    repo: Path, selected_files: Iterable[str] | None = None
) -> set[str]:
    """Collect repo-relative directories physically containing ``__init__.py``.

    Check ancestors of ``selected_files`` directly to preserve package boundaries
    in explicitly included trees such as ``.venv`` that the walk skips.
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

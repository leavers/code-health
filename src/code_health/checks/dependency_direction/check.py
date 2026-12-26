"""Import-direction cycle checks for supported source languages."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from code_health.analysis.metrics import language_of
from code_health.core.context import ScanContext
from code_health.core.models import Blocker, CheckResult

from . import python as python_mod
from . import typescript as typescript_mod
from . import zig as zig_mod

TS_IMPORT = re.compile(r"""(?:from\s+|require\(\s*|import\(\s*)["']([^"']+)["']""")
PY_FROM = re.compile(r"^\s*from\s+(\.*)([\w.]*)\s+import\s+", re.M)
PY_IMPORT = re.compile(r"^\s*import\s+([\w.]+)", re.M)
ZIG_IMPORT = re.compile(r"""@import\(\s*"([^"]+)"\s*\)""")
TS_EXTENSIONS = (".ts", ".tsx", ".js", ".mjs", ".cjs")
SUPPORTED_LANGUAGES = {"ts", "tsx", "js", "python", "zig"}


@dataclass(slots=True, frozen=True)
class Edge:
    """One resolved file dependency."""

    source: str
    target: str


def _join(directory: str, relative: str) -> str | None:
    """Join a repository-relative path, rejecting climbs past the root."""
    parts = [part for part in directory.split("/") if part]
    for part in relative.replace("\\", "/").split("/"):
        if part in {"", "."}:
            continue
        if part != "..":
            parts.append(part)
            continue
        if not parts:
            return None
        parts.pop()
    return "/".join(parts)


def _resolve_ts(source: str, specifier: str, known: set[str]) -> str | None:
    """Resolve one relative TS/JS specifier."""
    if not specifier.startswith("."):
        return None
    base = _join(source.rsplit("/", 1)[0] if "/" in source else "", specifier)
    if base is None:
        return None
    for candidate in (
        base,
        *(f"{base}{ext}" for ext in TS_EXTENSIONS),
        *(f"{base}/index{ext}" for ext in TS_EXTENSIONS),
    ):
        if candidate in known:
            return candidate
    return None


def _python_prefixes(source: str, dots: int, module: str) -> list[str | None]:
    """Return candidate module prefixes for one Python import."""
    directory = source.rsplit("/", 1)[0] if "/" in source else ""
    if dots:
        for _ in range(dots - 1):
            directory = directory.rsplit("/", 1)[0] if "/" in directory else ""
        prefix = _join(directory, module.replace(".", "/")) if module else directory
        return [prefix]
    parts = module.split(".") if module else []
    roots = [directory]
    while roots[-1]:
        roots.append(roots[-1].rsplit("/", 1)[0] if "/" in roots[-1] else "")
    return [_join(root, "/".join(parts)) for root in roots if parts]


def _known_module(prefix: str, known: set[str]) -> str | None:
    """Return a module file for one prefix, if it exists."""
    for candidate in (f"{prefix}.py", f"{prefix}/__init__.py"):
        if candidate in known:
            return candidate
    return None


def _resolve_python(source: str, dots: int, module: str, known: set[str]) -> str | None:
    """Resolve one Python import, relative or absolute."""
    for prefix in _python_prefixes(source, dots, module):
        if prefix is None:
            continue
        if (match := _known_module(prefix, known)) is not None:
            return match
    return None


def _resolve_zig(source: str, specifier: str, known: set[str]) -> str | None:
    """Resolve one Zig @import path against local and ancestor directories."""
    if not specifier.endswith(".zig"):
        return None
    directory = source.rsplit("/", 1)[0] if "/" in source else ""
    if specifier.startswith("."):
        candidate = _join(directory, specifier)
        return candidate if candidate in known else None
    while True:
        candidate = _join(directory, specifier)
        if candidate in known:
            return candidate
        if not directory:
            return None
        directory = directory.rsplit("/", 1)[0] if "/" in directory else ""


def _ts_edges(source: str, content: str, known: set[str]) -> list[Edge]:
    """Resolve TS/JS imports for one file."""
    return [
        Edge(source, target)
        for specifier in TS_IMPORT.findall(content)
        if (target := _resolve_ts(source, specifier, known))
    ]


def _python_edges(source: str, content: str, known: set[str]) -> list[Edge]:
    """Resolve Python imports for one file."""
    edges = [
        Edge(source, target)
        for dots, module in PY_FROM.findall(content)
        if (target := _resolve_python(source, len(dots), module, known))
    ]
    edges.extend(
        Edge(source, target)
        for module in PY_IMPORT.findall(content)
        if (target := _resolve_python(source, 0, module, known))
    )
    return edges


def _zig_edges(source: str, content: str, known: set[str]) -> list[Edge]:
    """Resolve Zig imports for one file."""
    return [
        Edge(source, target)
        for specifier in ZIG_IMPORT.findall(content)
        if (target := _resolve_zig(source, specifier, known))
    ]


def _language_edges(source: str, content: str, known: set[str]) -> list[Edge]:
    """Build dependency edges for one language."""
    language = language_of(source)
    if language in {"ts", "tsx", "js"}:
        return _ts_edges(source, content, known)
    if language == "python":
        return _python_edges(source, content, known)
    if language == "zig":
        return _zig_edges(source, content, known)
    return []


def _edges(contents: dict[str, str], known: set[str]) -> list[Edge]:
    """Build all dependency edges for the scanned files."""
    return [
        edge
        for source, content in sorted(contents.items())
        for edge in _language_edges(source, content, known)
    ]


def _cycles(edges: list[Edge]) -> list[list[str]]:
    """Return unique strongly connected components with at least two nodes."""
    adjacency: dict[str, list[str]] = {}
    for edge in edges:
        targets = adjacency.setdefault(edge.source, [])
        if edge.target not in targets:
            targets.append(edge.target)
    for targets in adjacency.values():
        targets.sort()

    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[list[str]] = []
    counter = 0

    def visit(node: str) -> None:
        """Walk the graph and collect non-trivial strongly connected components."""
        nonlocal counter
        index[node] = low[node] = counter
        counter += 1
        stack.append(node)
        on_stack.add(node)
        for target in adjacency.get(node, ()):
            if target not in index:
                visit(target)
                low[node] = min(low[node], low[target])
            elif target in on_stack:
                low[node] = min(low[node], index[target])
        if low[node] != index[node]:
            return
        component: list[str] = []
        while stack:
            item = stack.pop()
            on_stack.discard(item)
            component.append(item)
            if item == node:
                break
        if len(component) > 1:
            components.append(sorted(component))

    for node in sorted(adjacency):
        if node not in index:
            visit(node)
    return components


def _cycle_text(component: list[str]) -> str:
    """Format canonical cycle text for one strongly connected component."""
    return " -> ".join([*component, component[0]])


def _python_init_dirs(repo: Path) -> set[str]:
    """Collect repo-relative directories physically containing __init__.py."""
    dirs: set[str] = set()
    for init_file in repo.rglob("__init__.py"):
        if not init_file.is_file():
            continue
        if ".git" in init_file.relative_to(repo).parts:
            continue
        parent = init_file.parent.relative_to(repo).as_posix()
        dirs.add("" if parent == "." else parent)
    return dirs


def _package_blockers(context: ScanContext, paths: list[str]) -> list[Blocker]:
    """Run enabled per-language package cross-reference checks."""
    cfg = context.config.dependency_direction
    blockers: list[Blocker] = []
    if cfg.python.package_cycles:
        py_files = [path for path in paths if language_of(path) == "python"]
        init_dirs = _python_init_dirs(context.repo)
        blockers.extend(
            python_mod.find_package_cycles(
                py_files, context.read_text, init_dirs, cfg.python
            )
        )
    if cfg.zig.package_cycles:
        zig_files = [path for path in paths if language_of(path) == "zig"]
        blockers.extend(
            zig_mod.find_package_cycles(
                zig_files, context.read_text, context.repo, cfg.zig
            )
        )
    if cfg.typescript.package_cycles:
        ts_files = [path for path in paths if language_of(path) in {"ts", "tsx", "js"}]
        blockers.extend(
            typescript_mod.find_package_cycles(
                ts_files, context.read_text, context.repo, cfg.typescript
            )
        )
    return blockers


def invoke(context: ScanContext) -> CheckResult:
    """Report file-level and enabled package-level import cycles."""
    paths = [
        path
        for path in context.files_for("dependency-direction")
        if language_of(path) in SUPPORTED_LANGUAGES
    ]
    contents = {path: context.read_text(path) for path in paths}
    cycles = _cycles(_edges(contents, set(paths)))
    ignored = set(context.config.dependency_direction.ignore_cycles)
    blockers: list[Blocker] = []
    for component in cycles:
        text = _cycle_text(component)
        if any(pattern in text for pattern in ignored):
            continue
        blockers.append(
            Blocker(
                rule="dependency-cycle",
                message=f"cycle: {text}",
                path=component[0],
            )
        )
    blockers.extend(_package_blockers(context, paths))
    return CheckResult(blockers=blockers)


__all__ = ["invoke"]

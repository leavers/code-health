"""Import-direction cycle checks for supported source languages."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from code_health.rules import Blocker, Context, Coverage, Result, Task

from code_health_rules.shared.metrics import language_of

from .config import Settings
from .cycles import (
    LANG_MATCH,
    language_package_blockers,
    layers_map,
    sort_dedup_blockers,
    strong_components,
)

TS_IMPORT = re.compile(r"""(?:from\s+|require\(\s*|import\(\s*)["']([^"']+)["']""")
PY_FROM = re.compile(r"^\s*from\s+(\.*)([\w.]*)\s+import\s+", re.M)
PY_IMPORT = re.compile(r"^\s*import\s+([\w.]+)", re.M)
ZIG_IMPORT = re.compile(r"""@import\(\s*"([^"]+)"\s*\)""")
TS_EXTENSIONS = (".ts", ".tsx", ".js", ".mjs", ".cjs")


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
    adjacency: dict[str, set[str]] = {}
    for edge in edges:
        adjacency.setdefault(edge.source, set()).add(edge.target)
    return strong_components(adjacency)


def _cycle_text(component: list[str]) -> str:
    """Format canonical cycle text for one strongly connected component."""
    return " -> ".join([*component, component[0]])


def _reduce_results(ctx: Context[Any], own: Result, children: list[Result]) -> Result:
    """Merge own and child results while deduplicating and ordering cycles."""
    del ctx
    merged = Result.merge([own, *children])
    merged.blockers = sort_dedup_blockers(merged.blockers)
    return merged


@dataclass(slots=True)
class _PackageCycleTask(Task[Settings]):
    """Subtask computing package-level dependency cycles for one language."""

    options_type = Settings
    lang: str
    pool: tuple[str, ...]

    def run(self, ctx: Context[Settings]) -> Result:
        """Compute package-level cycle blockers for this language pool."""
        blockers = language_package_blockers(ctx, self.lang, list(self.pool))
        return Result(blockers=blockers)


@dataclass(slots=True)
class _LanguageTask(Task[Settings]):
    """Language task computing file cycles while spawning package cycle check."""

    options_type = Settings
    lang: str
    paths: tuple[str, ...]

    def run(self, ctx: Context[Settings]) -> Result:
        """Spawn package cycle subtask if enabled, then compute file cycles."""
        by_base = layers_map(ctx)
        pool = tuple(
            sorted(
                rel
                for rel in self.paths
                if getattr(by_base[ctx.governing_base(rel)], self.lang).package_cycles
            )
        )
        spawned = bool(pool)
        if spawned:
            ctx.spawn(_PackageCycleTask(lang=self.lang, pool=pool))

        contents = {path: ctx.read_text(path) for path in self.paths}
        cycles = _cycles(_edges(contents, set(self.paths)))
        ignored = set(ctx.merged_config.ignore_cycles)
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
        coverage = Coverage()
        for path in self.paths:
            language = language_of(path)
            bucket = coverage.languages.setdefault(language, {"files": 0, "missing": 0})
            bucket["files"] += 1
        return Result(
            blockers=blockers,
            coverage=coverage,
            reducer=_reduce_results if spawned else None,
        )


class Rule(Task[Settings]):
    """Entry-point task for file-level and package-level import cycle checks."""

    options_type = Settings

    def run(self, ctx: Context[Settings]) -> Result:
        """Spawn per-language tasks for all selected supported source files."""
        selected = ctx.files_for()
        tasks: list[_LanguageTask] = []
        for pkg_lang, match in LANG_MATCH.items():
            paths = tuple(path for path in selected if language_of(path) in match)
            if paths:
                tasks.append(_LanguageTask(lang=pkg_lang, paths=paths))
        if not tasks:
            return Result(coverage=Coverage())
        ctx.spawn(*tasks)
        return Result(reducer=_reduce_results)


__all__ = ["Rule"]

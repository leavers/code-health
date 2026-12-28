"""Resolve imports per layer and report file and package cycles."""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from code_health.rules import Blocker, Context, Result

from code_health_rules.shared.metrics import language_of

from .config import Settings
from .languages import python as python_mod
from .languages import typescript as typescript_mod
from .languages import zig as zig_mod
from .languages.graph import (
    MAX_CYCLE_SETS,
    CycleEvidence,
    FileEdge,
    GraphParts,
    PackageCycleQuery,
    _CycleSearch,
    format_cycle_blockers,
    package_cycle_blockers,
    package_dir,
    rel_join,
    simple_cycle_sets,
    strong_components,
    witness_pairs,
)

LANG_MATCH: dict[str, frozenset[str]] = {
    "python": frozenset({"python"}),
    "zig": frozenset({"zig"}),
    "typescript": frozenset({"ts", "tsx", "js"}),
}


type _ResolveImports = Callable[[str, str], list[tuple[str, int]]]


def layers_map(ctx: Context[Settings]) -> dict[str, Settings]:
    """Return mapping from config layer base path to its merged Settings."""
    return dict(ctx.layers or [("", ctx.config)])


@dataclass(slots=True)
class _LanguageSources:
    """Common import targets and package boundaries for one language."""

    repo: Path
    lang: str
    known: set[str]
    init_dirs: set[str]

    def resolver(self, cfg: Settings) -> _ResolveImports:
        """Bind one layer's settings to the selected language resolver."""
        if self.lang == "python":
            roots = python_mod.import_roots(self.repo, cfg.python.import_roots)
            resolver = python_mod.PythonResolver(self.known, self.init_dirs, roots)
            return lambda source, text: python_mod.resolved_imports(
                source, text, resolver
            )
        ts = typescript_mod.make_resolver(
            self.repo, self.known, cfg.typescript.tsconfig
        )
        return lambda source, text: typescript_mod.resolved_imports(source, text, ts)


@dataclass(slots=True)
class _Graphs:
    """Two views of the same import edges, with their first source locations."""

    files: dict[str, set[str]] = field(default_factory=dict)
    lines: dict[tuple[str, str], int] = field(default_factory=dict)
    packages: dict[str, set[str]] = field(default_factory=dict)
    pkg_files: dict[str, list[str]] = field(default_factory=dict)
    examples: dict[tuple[str, str], FileEdge] = field(default_factory=dict)

    def add_edge(self, edge: FileEdge, owners: dict[str, str]) -> None:
        """Keep the first import of each file and each package pair."""
        source, target, line = edge
        self.files.setdefault(source, set()).add(target)
        if line is not None:
            self.lines.setdefault((source, target), line)
        src, dst = owners[source], owners[target]
        if src != dst:
            self.packages.setdefault(src, set()).add(dst)
            self.examples.setdefault((src, dst), edge)


def _build_graphs(
    ctx: Context[Settings],
    lang: str,
    paths: tuple[str, ...],
    layers: dict[str, Settings],
) -> _Graphs:
    """Parse each selected source once, with its governing layer's resolver."""
    known = set(paths) & set(ctx.all_present_files())
    python = lang == "python"
    init_dirs = python_mod._python_init_dirs(ctx.repo, paths) if python else set()
    owners = {
        path: package_dir(path, is_python=python, py_init_dirs=init_dirs)
        for path in paths
    }
    graphs = _Graphs()
    for source in paths:
        graphs.pkg_files.setdefault(owners[source], []).append(source)
    if lang == "zig":
        for edge in zig_mod.import_edges(
            ctx.repo,
            known,
            ctx.read_text,
            lambda path: layers[ctx.governing_base(path)].zig.include_zig_tests,
        ):
            graphs.add_edge(edge, owners)
        return graphs

    sources = _LanguageSources(ctx.repo, lang, known, init_dirs)
    resolvers: dict[str, _ResolveImports] = {}
    for source in paths:
        base = ctx.governing_base(source)
        if base not in resolvers:
            resolvers[base] = sources.resolver(layers[base])
        for target, line in resolvers[base](source, ctx.read_text(source)):
            graphs.add_edge(FileEdge(source, target, line=line), owners)
    return graphs


def _file_witness(component: list[str], adj: dict[str, set[str]]) -> list[str]:
    """Find a shortest real cycle through the first file of a nontrivial SCC."""
    start = component[0]
    members = set(component)
    queue = deque([start])
    parent = {start: start}
    while queue:
        source = queue.popleft()
        if source != start and start in adj[source]:
            path = [start, source]
            while path[-1] != start:
                path.append(parent[path[-1]])
            return path[::-1]
        for target in sorted(adj[source] & members):
            if target not in parent:
                parent[target] = source
                queue.append(target)
    raise AssertionError("nontrivial SCC has no cycle through its first file")


def _file_blockers(graphs: _Graphs, ignored: list[str]) -> list[Blocker]:
    """Report one real chain per SCC, retaining legacy SCC ignore matching."""
    blockers: list[Blocker] = []
    for component in strong_components(graphs.files):
        witness = _file_witness(component, graphs.files)
        text = " -> ".join(witness)
        legacy = " -> ".join([*component, component[0]])
        if any(pattern in text or pattern in legacy for pattern in ignored):
            continue
        blockers.append(
            Blocker(
                rule="dependency-cycle",
                message=f"cycle: {text}",
                path=witness[0],
                line=graphs.lines.get((witness[0], witness[1])),
            )
        )
    return blockers


def _collect_patterns(
    by_base: dict[str, Settings], pkg_lang: str, attr: str, cs: frozenset[str]
) -> list[list[str]]:
    """Gather raw pattern lists from root layer and layers wholly enclosing cs."""
    root_layer = by_base[""]
    root_cfg = getattr(root_layer, pkg_lang)
    result = [getattr(root_cfg, attr)]
    for base, cfg in by_base.items():
        if not base or not _wholly_under(cs, base):
            continue
        result.append(getattr(getattr(cfg, pkg_lang), attr))
    return result


def _wholly_under(cs: frozenset[str], base: str) -> bool:
    """Return True when every package lies in `base` or a descendant directory."""
    if base == "":
        return True
    return all(pkg == base or pkg.startswith(base + "/") for pkg in cs)


@dataclass(slots=True)
class _LayerCyclePolicy:
    """Decide allow-cycles and ignore-cycles exemptions for each config layer."""

    by_base: dict[str, Settings]

    @classmethod
    def from_context(cls, context: Context[Settings]) -> _LayerCyclePolicy:
        """Build policy from configured ancestor-chain layers."""
        return cls(layers_map(context))

    def is_allowed(self, pkg_lang: str, cs: frozenset[str]) -> bool:
        """Return True when the cycle is exempted by a governing layer's whitelist."""
        for entry_list in _collect_patterns(self.by_base, pkg_lang, "allow_cycles", cs):
            if cs in {frozenset(entry) for entry in entry_list}:
                return True
        return False

    def ignore_patterns(self, pkg_lang: str, cs: frozenset[str]) -> list[str]:
        """Collect ignore substrings applying to a cycle in its governing layers."""
        patterns: list[str] = []
        for entry_list in _collect_patterns(
            self.by_base, pkg_lang, "ignore_cycles", cs
        ):
            patterns.extend(entry_list)
        return patterns


def _package_cycles(lang: str, graphs: _Graphs, policy: _LayerCyclePolicy) -> Result:
    """Keep exact cycle blockers and summarize reported cycles by SCC."""
    components = strong_components(graphs.packages)
    search = _CycleSearch(limit=MAX_CYCLE_SETS)
    for component in components:
        search.run_component(component, graphs.packages)
    witnesses = search.result
    evidence = CycleEvidence(
        witnesses=witnesses,
        pkg_files=graphs.pkg_files,
        pkg_file_pairs=witness_pairs(witnesses, graphs.examples),
    )
    result = Result()
    groups = {pkg: comp[0] for comp in components for pkg in comp}
    counts: Counter[str] = Counter()
    for cs, chain in witnesses.items():
        if policy.is_allowed(lang, cs):
            continue
        blockers = format_cycle_blockers(
            f"{lang}-package-cycle", [cs], evidence, policy.ignore_patterns(lang, cs)
        )
        if blockers:
            result.blockers.extend(blockers)
            counts[groups[chain[0]]] += 1
    for component in components:
        if count := counts[component[0]]:
            noun = "cycle" if count == 1 else "cycles"
            result.notes.append(
                f"{lang} package SCC ({len(component)} packages, "
                f"{count} reported {noun}): {', '.join(component)}"
            )
    return result


def sort_dedup_blockers(blockers: list[Blocker]) -> list[Blocker]:
    """Deduplicate identical blockers and order cycle blockers after regular ones."""
    unique = _dedup_stable(blockers)
    regular = [b for b in unique if b.order is None]
    cycles_sorted = sorted(
        (b for b in unique if b.order is not None),
        key=lambda b: b.order or (0, ()),
    )
    return regular + cycles_sorted


def language_cycles(
    context: Context[Settings], lang: str, paths: tuple[str, ...]
) -> Result:
    """Run file and package checks for one language in a single worker."""
    policy = _LayerCyclePolicy.from_context(context)
    graphs = _build_graphs(context, lang, paths, policy.by_base)
    result = _package_cycles(lang, graphs, policy)
    result.blockers[:0] = _file_blockers(graphs, context.merged_config.ignore_cycles)
    return result


def language_package_blockers(
    context: Context[Settings], pkg_lang: str, pool: list[str]
) -> list[Blocker]:
    """Run package-level cross-reference checks for one selected language pool."""
    policy = _LayerCyclePolicy.from_context(context)
    graphs = _build_graphs(context, pkg_lang, tuple(sorted(pool)), policy.by_base)
    return sort_dedup_blockers(_package_cycles(pkg_lang, graphs, policy).blockers)


def package_blockers(context: Context[Settings]) -> list[Blocker]:
    """Run package-level cross-reference checks across enabled config layers."""
    selected = context.files_for()
    blockers: list[Blocker] = []
    for pkg_lang, match in LANG_MATCH.items():
        pool = sorted(rel for rel in selected if language_of(rel) in match)
        if not pool:
            continue
        blockers.extend(language_package_blockers(context, pkg_lang, pool))
    return sort_dedup_blockers(blockers)


def _dedup_stable(blockers: list[Blocker]) -> list[Blocker]:
    """Deduplicate identical (rule, message, path) while preserving order."""
    seen: set[tuple[str, str, str | None]] = set()
    unique: list[Blocker] = []
    for blocker in blockers:
        key = (blocker.rule, blocker.message, blocker.path)
        if key not in seen:
            seen.add(key)
            unique.append(blocker)
    return unique


__all__ = [
    "CycleEvidence",
    "GraphParts",
    "LANG_MATCH",
    "MAX_CYCLE_SETS",
    "PackageCycleQuery",
    "_CycleSearch",
    "format_cycle_blockers",
    "language_of",
    "language_cycles",
    "language_package_blockers",
    "layers_map",
    "package_blockers",
    "package_cycle_blockers",
    "package_dir",
    "rel_join",
    "simple_cycle_sets",
    "sort_dedup_blockers",
    "strong_components",
    "witness_pairs",
]

"""Layer policy and orchestration for package cross-reference cycles."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from code_health.rules import Blocker, Context

from code_health_rules.shared.metrics import language_of

from .config import Settings
from .languages import python as python_mod
from .languages import typescript as typescript_mod
from .languages import zig as zig_mod
from .languages.graph import (
    MAX_CYCLE_SETS,
    CycleEvidence,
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


def _zig_context_for(repo: Any, limits: Any, known: set[str]) -> Any:
    """Build a Zig context rooted at the repository's `build.zig`."""
    return zig_mod._ZigContext(
        known=known,
        module_map=zig_mod._parse_build_zig_modules(repo),
        include_tests=limits.include_zig_tests,
    )


def layers_map(ctx: Context[Settings]) -> dict[str, Settings]:
    """Return mapping from config layer base path to its merged Settings."""
    return dict(ctx.layers or [("", ctx.config)])


@dataclass(slots=True)
class _LangRunInput:
    """Inputs for building one language's package graph per layer."""

    context: Context[Settings]
    pool: list[str]
    known: set[str]
    cfg_map: dict[str, Settings]

    def zig_context(self, base: str) -> Any:
        """Build a cached Zig context for layer ``base``."""
        return _zig_context_for(self.context.repo, self.cfg_map[base].zig, self.known)

    def ts_resolver(self, base: str) -> Any:
        """Build a cached TS resolver for layer ``base`` (repo-root paths)."""
        return typescript_mod._Resolver(
            known=self.known,
            paths=typescript_mod._load_tsconfig_paths(
                self.context.repo, self.cfg_map[base].typescript.tsconfig
            ),
        )


def _python_graph_parts(run: _LangRunInput, pkg_lang: str) -> tuple:
    """Build Python package graph parts for the pool."""
    init_dirs = python_mod._python_init_dirs(run.context.repo, run.pool)
    graph = python_mod._build_package_graph(
        run.pool, run.context.read_text, init_dirs, sorted(run.known)
    )
    return (
        python_mod.RULE_NAME,
        graph.pkg_files,
        graph.pair_examples,
        graph.adj,
    )


def _zig_graph_parts(run: _LangRunInput, pkg_lang: str) -> tuple:
    """Build Zig package graph parts using per-layer Zig settings."""
    cache: dict[str, Any] = {}
    adj: dict[str, set[str]] = {}
    pkg_files: dict[str, list[str]] = {}
    pairs: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for rel in run.pool:
        base = run.context.governing_base(rel)
        if base not in cache:
            cache[base] = run.zig_context(base)
        for target in zig_mod._file_targets(
            rel, run.context.read_text(rel), cache[base]
        ):
            zig_mod._record_edge((rel, target), adj, pairs)
        pkg_files.setdefault(
            package_dir(rel, is_python=False, py_init_dirs=set()), []
        ).append(rel)
    return "zig-package-cycle", pkg_files, pairs, adj


def _ts_graph_parts(run: _LangRunInput, pkg_lang: str) -> tuple:
    """Build TS package graph parts using per-layer tsconfig settings."""
    cache: dict[str, Any] = {}
    graph = typescript_mod._PackageGraph()
    for rel in run.pool:
        pkg = package_dir(rel, is_python=False, py_init_dirs=set())
        graph.pkg_files.setdefault(pkg, []).append(rel)
        base = run.context.governing_base(rel)
        if base not in cache:
            cache[base] = run.ts_resolver(base)
        typescript_mod._record_file_edges(
            rel, run.context.read_text(rel), cache[base], graph
        )
    return (
        "typescript-package-cycle",
        graph.pkg_files,
        graph.edge_examples,
        graph.adj,
    )


_GRAPH_BUILDERS = {
    "python": _python_graph_parts,
    "zig": _zig_graph_parts,
    "typescript": _ts_graph_parts,
}


def _run_language(pkg_lang: str, run: _LangRunInput) -> tuple:
    """Build the package graph for one language via its language builder."""
    return _GRAPH_BUILDERS[pkg_lang](run, pkg_lang)


def _eligible_pool(
    context: Context[Settings],
    pkg_lang: str,
    by_base: dict[str, Settings],
) -> list[str]:
    """Collect source files enabled and selected for their governing layer."""
    pool: list[str] = []
    for rel in context.files_for():
        if language_of(rel) not in LANG_MATCH[pkg_lang]:
            continue
        base = context.governing_base(rel)
        if getattr(by_base[base], pkg_lang).package_cycles:
            pool.append(rel)
    return sorted(pool)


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


def _find_language_cycles(
    pkg_lang: str, run: _LangRunInput, policy: _LayerCyclePolicy
) -> list[Blocker]:
    """Build one language's package graph and format unexempted cycles."""
    rule, pkg_files, pairs, adj = _run_language(pkg_lang, run)
    witnesses = simple_cycle_sets(adj)
    evidence = CycleEvidence(
        witnesses=witnesses,
        pkg_files=pkg_files,
        pkg_file_pairs=witness_pairs(witnesses, pairs),
    )
    candidates: list[frozenset[str]] = []
    ignore_map: dict[frozenset[str], list[str]] = {}
    for cs in witnesses:
        if policy.is_allowed(pkg_lang, cs):
            continue
        ignore_map[cs] = policy.ignore_patterns(pkg_lang, cs)
        candidates.append(cs)
    by_set = {
        cs: format_cycle_blockers(rule, [cs], evidence, ignore_map[cs])
        for cs in candidates
    }
    return [b for cs in candidates for b in by_set[cs]]


def sort_dedup_blockers(blockers: list[Blocker]) -> list[Blocker]:
    """Deduplicate identical blockers and order cycle blockers after regular ones."""
    unique = _dedup_stable(blockers)
    regular = [b for b in unique if b.order is None]
    cycles_sorted = sorted(
        (b for b in unique if b.order is not None),
        key=lambda b: b.order or (0, ()),
    )
    return regular + cycles_sorted


def language_package_blockers(
    context: Context[Settings], pkg_lang: str, pool: list[str]
) -> list[Blocker]:
    """Run package-level cross-reference checks for one enabled language pool."""
    if not pool:
        return []
    by_base = layers_map(context)
    policy = _LayerCyclePolicy(by_base)
    repo_files = set(context.all_present_files())
    selected = set(context.files_for())
    known = {
        rel for rel in repo_files & selected if language_of(rel) in LANG_MATCH[pkg_lang]
    }
    run = _LangRunInput(
        context=context,
        pool=pool,
        known=known,
        cfg_map=by_base,
    )
    return sort_dedup_blockers(_find_language_cycles(pkg_lang, run, policy))


def package_blockers(context: Context[Settings]) -> list[Blocker]:
    """Run package-level cross-reference checks across enabled config layers."""
    by_base = layers_map(context)
    blockers: list[Blocker] = []
    for pkg_lang in LANG_MATCH:
        pool = _eligible_pool(context, pkg_lang, by_base)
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

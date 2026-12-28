"""Shared graph utilities, cycle limits, and formatting for package cycles."""

from __future__ import annotations

import posixpath
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from code_health.rules import Blocker, ExecutionError

MAX_CYCLE_SETS = 50_000


@dataclass(slots=True)
class PackageCycleLimits:
    """Per-language package cross-reference settings."""

    allow_cycles: list[list[str]] = field(default_factory=list)
    ignore_cycles: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PythonPackageCycleLimits(PackageCycleLimits):
    """Python package cycle settings."""

    import_roots: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ZigPackageCycleLimits(PackageCycleLimits):
    """Zig package cycle settings."""

    include_zig_tests: bool = False


@dataclass(slots=True)
class TypeScriptPackageCycleLimits(PackageCycleLimits):
    """TypeScript package cycle settings."""

    tsconfig: str = "tsconfig.json"


@dataclass(slots=True)
class _TarjanState:
    """Mutable bookkeeping for iterative Tarjan SCC traversal."""

    index: dict[str, int] = field(default_factory=dict)
    low: dict[str, int] = field(default_factory=dict)
    stack: list[str] = field(default_factory=list)
    on_stack: set[str] = field(default_factory=set)
    call_stack: list[tuple[str, list[str], int]] = field(default_factory=list)
    components: list[list[str]] = field(default_factory=list)
    counter: int = 0


def _pop_scc(root: str, state: _TarjanState) -> list[str]:
    """Pop one strongly connected component rooted at ``root``."""
    component: list[str] = []
    while state.stack:
        item = state.stack.pop()
        state.on_stack.discard(item)
        component.append(item)
        if item == root:
            break
    return sorted(component)


def _tarjan_push(node: str, adj: dict[str, set[str]], state: _TarjanState) -> None:
    """Initialize and push one node onto the iterative Tarjan call stack."""
    state.index[node] = state.low[node] = state.counter
    state.counter += 1
    state.stack.append(node)
    state.on_stack.add(node)
    neighbors = [
        target
        for target in sorted(adj.get(node, ()))
        if target != node and target in adj
    ]
    state.call_stack.append((node, neighbors, 0))


def _tarjan_step(adj: dict[str, set[str]], state: _TarjanState) -> None:
    """Advance one frame on the iterative Tarjan call stack."""
    node, neighbors, pos = state.call_stack[-1]
    if pos < len(neighbors):
        target = neighbors[pos]
        state.call_stack[-1] = (node, neighbors, pos + 1)
        if target not in state.index:
            _tarjan_push(target, adj, state)
        elif target in state.on_stack:
            state.low[node] = min(state.low[node], state.index[target])
        return
    state.call_stack.pop()
    if state.low[node] == state.index[node]:
        component = _pop_scc(node, state)
        if len(component) >= 2:
            state.components.append(component)
    if state.call_stack:
        parent = state.call_stack[-1][0]
        state.low[parent] = min(state.low[parent], state.low[node])


def _can_reach_start(
    state: tuple[int, int],
    start_bit: int,
    adj_mask: dict[int, int],
    on_visit: Callable[[int], None] | None = None,
) -> bool:
    """Return whether ``node`` can reach ``start`` without revisiting ``mask``."""
    node, mask = state
    if adj_mask[node] & start_bit:
        return True
    seen = mask
    queue = [node]
    while queue:
        avail = adj_mask[queue.pop()]
        if avail & start_bit:
            return True
        nxt_bits = avail & ~seen
        if not nxt_bits:
            continue
        if on_visit is not None:
            on_visit(nxt_bits.bit_count())
        seen |= nxt_bits
        while nxt_bits:
            lsb = nxt_bits & -nxt_bits
            nxt_bits ^= lsb
            queue.append(lsb.bit_length() - 1)
    return False


def _adj_bitmasks(local_adj: dict[int, list[int]]) -> dict[int, int]:
    """Encode each vertex's outgoing neighbors as an integer bitmask."""
    masks: dict[int, int] = {}
    for node, neighbors in local_adj.items():
        bits = 0
        for nxt in neighbors:
            bits |= 1 << nxt
        masks[node] = bits
    return masks


@dataclass(slots=True)
class _StartState:
    """Per-start traversal state for iterative cycle-set enumeration."""

    start_bit: int
    adj_mask: dict[int, int]
    seen_states: set[tuple[int, int]]
    path: list[int]
    call_stack: list[tuple[int, int, int]]
    budget: Callable[[int], None] | None = None

    def try_push(self, nxt: int, mask: int, branch_count: int) -> None:
        """Push ``nxt`` when unvisited, unseen as a state, and still reaching start."""
        bit = 1 << nxt
        if mask & bit:
            return
        next_mask = mask | bit
        state = (nxt, next_mask)
        if state in self.seen_states:
            return
        self.seen_states.add(state)
        if branch_count > 1:
            if self.budget is not None:
                self.budget(1)
            if not _can_reach_start(
                (nxt, next_mask), self.start_bit, self.adj_mask, self.budget
            ):
                return
        self.path.append(nxt)
        self.call_stack.append((nxt, next_mask, 0))


@dataclass(slots=True)
class _CycleSearch:
    """Mutable state for iterative canonical-start cycle-set enumeration."""

    limit: int
    max_steps: int = 0
    explicit_budget: bool = False
    steps: int = 0
    result: dict[frozenset[str], list[str]] = field(default_factory=dict)

    def _record(self, comp: list[str], path: list[int], start: int) -> None:
        """Store one canonical witness cycle and enforce the cardinality cap."""
        if len(path) < 2:
            return
        key = frozenset(comp[idx] for idx in path)
        if key in self.result:
            return
        if len(self.result) >= self.limit:
            raise ExecutionError(
                f"too many package cycle combinations (>{self.limit}); "
                "narrow the package scope or configure excludes"
            )
        self.result[key] = [comp[idx] for idx in path] + [comp[start]]

    def _step_budget(self, count: int = 1) -> None:
        """Increment search step counter by ``count`` and reject runaway traversals."""
        self.steps += count
        if self.steps > self.max_steps:
            raise ExecutionError(
                "package dependency cycle search exceeded complexity limit"
            )

    def _start_nodes_budgeted(
        self, start: int, sub_adj: list[list[int]], rev_adj: list[list[int]]
    ) -> set[int]:
        """Budgeted mutual-reachability set for ``start`` (>= start only)."""
        can_back: set[int] = {start}
        queue = deque([start])
        visits = 0
        while queue:
            cur = queue.popleft()
            visits += 1 + len(rev_adj[cur])
            for prev in rev_adj[cur]:
                if prev > start and prev not in can_back:
                    can_back.add(prev)
                    queue.append(prev)
        self._step_budget(visits)
        if len(can_back) < 2:
            return set()
        reachable: set[int] = {start}
        queue = deque([start])
        visits = 0
        while queue:
            cur = queue.popleft()
            visits += 1 + len(sub_adj[cur])
            for nxt in sub_adj[cur]:
                if nxt in can_back and nxt not in reachable:
                    reachable.add(nxt)
                    queue.append(nxt)
        self._step_budget(visits)
        return reachable if len(reachable) >= 2 else set()

    def run_component(self, comp: list[str], adj: dict[str, set[str]]) -> None:
        """Enumerate all distinct simple-cycle node sets inside one SCC."""
        comp_set = set(comp)
        idx_of = {node: idx for idx, node in enumerate(comp)}
        sub_adj = [
            [idx_of[v] for v in sorted(adj.get(u, ())) if v in comp_set and v != u]
            for u in comp
        ]
        rev_adj: list[list[int]] = [[] for _ in comp]
        for u, neighbors in enumerate(sub_adj):
            for v in neighbors:
                rev_adj[v].append(u)
        edge_count = sum(len(neighbors) for neighbors in sub_adj)
        if not self.explicit_budget:
            self.max_steps = self.steps + max(
                self.limit * 1000,
                len(comp) * edge_count * 4,
                5_000_000,
            )
        for start in range(len(comp)):
            nodes = self._start_nodes_budgeted(start, sub_adj, rev_adj)
            if not nodes:
                continue
            local_adj = {u: [v for v in sub_adj[u] if v in nodes] for u in nodes}
            self._run_start(comp, start, local_adj)

    def _run_start(
        self, comp: list[str], start: int, local_adj: dict[int, list[int]]
    ) -> None:
        """Explore simple cycles with minimum index ``start`` iteratively."""
        start_bit = 1 << start
        state = _StartState(
            start_bit=start_bit,
            adj_mask=_adj_bitmasks(local_adj),
            seen_states={(start, start_bit)},
            path=[start],
            call_stack=[(start, start_bit, 0)],
            budget=self._step_budget,
        )
        seen_cycles: set[int] = set()
        while state.call_stack:
            self._step_budget()
            node, mask, pos = state.call_stack[-1]
            neighbors = local_adj[node]
            if pos >= len(neighbors):
                state.call_stack.pop()
                state.path.pop()
                continue
            nxt = neighbors[pos]
            state.call_stack[-1] = (node, mask, pos + 1)
            if nxt == start:
                if mask not in seen_cycles:
                    self._record(comp, state.path, start)
                    seen_cycles.add(mask)
                continue
            state.try_push(nxt, mask, len(neighbors))


def strong_components(adj: dict[str, set[str]]) -> list[list[str]]:
    """Return sorted non-trivial strongly connected components (size >= 2)."""
    state = _TarjanState()
    for node in sorted(adj):
        if node in state.index:
            continue
        _tarjan_push(node, adj, state)
        while state.call_stack:
            _tarjan_step(adj, state)
    return state.components


def simple_cycle_sets(
    adj: dict[str, set[str]], limit: int = MAX_CYCLE_SETS
) -> dict[frozenset[str], list[str]]:
    """Map each distinct simple-cycle node set (size >= 2) to one witness cycle.

    Self-loops are ignored. Prunes acyclic subgraphs via iterative Tarjan SCCs
    and per-start reachability, and deduplicates ``(node, visited_mask)``
    states. Raises ExecutionError if distinct node sets exceed ``limit`` or the
    search step budget is exhausted.
    """
    search = _CycleSearch(limit=limit)
    for component in strong_components(adj):
        search.run_component(component, adj)
    return search.result


def package_dir(rel: str, *, is_python: bool, py_init_dirs: set[str]) -> str:
    """Map a repository-relative POSIX path to its owning package directory.

    For Python files, walks up from the file's directory to the nearest ancestor
    present in ``py_init_dirs`` (using ``""`` for repository root); if none
    matches, falls back to the file's direct directory. Root packages return
    ``"."``.
    """
    direct = posixpath.dirname(rel)
    if not is_python:
        return direct or "."
    current = direct
    while True:
        if current in py_init_dirs:
            return current or "."
        if not current:
            return direct or "."
        current = posixpath.dirname(current)


def rel_join(directory: str, relative: str) -> str | None:
    """Join a repo-relative directory and suffix without escaping root."""
    joined = posixpath.normpath(
        posixpath.join(directory, relative.replace("\\", "/"))
        if directory
        else relative.replace("\\", "/")
    )
    if joined == ".." or joined.startswith(("../", "/")):
        return None
    return "" if joined == "." else joined


class FileEdge(NamedTuple):
    """A resolved import, optionally located at a one-based source line."""

    source: str
    target: str
    line: int | None = None


type FilePair = tuple[str, str] | FileEdge


def witness_pairs(
    witnesses: dict[frozenset[str], list[str]],
    pair_examples: dict[tuple[str, str], Any],
) -> dict[frozenset[str], list[FilePair]]:
    """Select one representative file edge per step along each witness cycle."""
    result: dict[frozenset[str], list[FilePair]] = {}
    for cycle_set, witness in witnesses.items():
        pairs: list[FilePair] = []
        for src_pkg, dst_pkg in zip(witness, witness[1:]):
            entry = pair_examples.get((src_pkg, dst_pkg))
            if isinstance(entry, tuple):
                pairs.append(entry)
            elif entry:
                pairs.append(entry[0])
        result[cycle_set] = pairs
    return result


@dataclass(slots=True, frozen=True)
class CycleEvidence:
    """Witness chains and representative files for formatting cycle blockers.

    Attributes:
        witnesses: Node set to closed witness path ``[start, ..., start]``.
        pkg_files: Package name to sorted repo-relative file paths in that package.
        pkg_file_pairs: Node set to sample ``(source_file, target_file)`` edges.
    """

    witnesses: dict[frozenset[str], list[str]]
    pkg_files: dict[str, list[str]]
    pkg_file_pairs: dict[frozenset[str], list[FilePair]]


def _cycle_blocker(
    rule: str, cycle_set: frozenset[str], evidence: CycleEvidence
) -> Blocker:
    """Build one Blocker for a single package-cycle node set."""
    ordered = sorted(cycle_set)
    first_pkg = ordered[0]
    files = evidence.pkg_files.get(first_pkg)
    witness = evidence.witnesses.get(cycle_set)
    pairs = evidence.pkg_file_pairs.get(cycle_set, [])
    first = pairs[0] if pairs else None
    path = first[0] if first else (files[0] if files else first_pkg)
    pair_text = ", ".join(f"{pair[0]} -> {pair[1]}" for pair in pairs)
    details: list[str] = []
    if witness:
        details.append(f"chain: {' -> '.join(witness)}")
    if pair_text:
        details.append(f"files: {pair_text}")
    suffix = f" ({'; '.join(details)})" if details else ""
    cycle_label = " <-> ".join(ordered)
    message = f"package cycle: {cycle_label}{suffix}"
    return Blocker(
        rule=rule,
        message=message,
        path=path,
        line=first.line if isinstance(first, FileEdge) else None,
        order=(len(cycle_set), tuple(ordered)),
    )


GraphParts = tuple[dict[str, set[str]], dict[str, list[str]], Any]


@dataclass(slots=True, frozen=True)
class PackageCycleQuery:
    """Inputs for standalone per-language package-cycle queries."""

    files: list[str]
    read_text: Any
    limits: Any
    root: Path = Path(".")
    init_dirs: set[str] = field(default_factory=set)


def package_cycle_blockers(
    rule: str,
    query: PackageCycleQuery,
    build_graph: Callable[[list[str], Any], GraphParts],
) -> list[Blocker]:
    """Run cycle enumeration and whitelist filtering for one language graph."""
    adj, pkg_files, pair_examples = build_graph(query.files, query.read_text)
    witnesses = simple_cycle_sets(adj)
    allowed = {frozenset(entry) for entry in query.limits.allow_cycles}
    to_report = [cs for cs in witnesses if cs not in allowed]
    evidence = CycleEvidence(
        witnesses=witnesses,
        pkg_files=pkg_files,
        pkg_file_pairs=witness_pairs(witnesses, pair_examples),
    )
    return format_cycle_blockers(rule, to_report, evidence, query.limits.ignore_cycles)


def format_cycle_blockers(
    rule: str,
    nodes: Iterable[frozenset[str]],
    evidence: CycleEvidence,
    ignore_patterns: list[str],
) -> list[Blocker]:
    """Format filtered package-cycle node sets into deterministic blockers.

    Node sets are ordered by ``(len(node_set), sorted(node_set))``. Any blocker
    whose message contains a non-empty substring from ``ignore_patterns`` is
    skipped.
    """
    patterns = [pattern for pattern in ignore_patterns if pattern]
    blockers: list[Blocker] = []
    for cycle_set in sorted(nodes, key=lambda item: (len(item), sorted(item))):
        blocker = _cycle_blocker(rule, cycle_set, evidence)
        if any(pattern in blocker.message for pattern in patterns):
            continue
        blockers.append(blocker)
    return blockers


__all__ = [
    "CycleEvidence",
    "FileEdge",
    "GraphParts",
    "MAX_CYCLE_SETS",
    "PackageCycleLimits",
    "PackageCycleQuery",
    "PythonPackageCycleLimits",
    "TypeScriptPackageCycleLimits",
    "ZigPackageCycleLimits",
    "_CycleSearch",
    "format_cycle_blockers",
    "package_cycle_blockers",
    "package_dir",
    "rel_join",
    "simple_cycle_sets",
    "strong_components",
    "witness_pairs",
]

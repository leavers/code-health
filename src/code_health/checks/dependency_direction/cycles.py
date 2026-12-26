"""Shared graph utilities and formatting for package cross-reference cycles."""

from __future__ import annotations

import posixpath
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field

from code_health.core.errors import ExecutionError
from code_health.core.models import Blocker

MAX_CYCLE_SETS = 50_000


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


def _start_scc_nodes(
    start: int, sub_adj: list[list[int]], rev_adj: list[list[int]]
) -> set[int]:
    """Return nodes >= ``start`` mutually reachable with ``start``."""
    can_back: set[int] = {start}
    queue = deque([start])
    while queue:
        cur = queue.popleft()
        for prev in rev_adj[cur]:
            if prev > start and prev not in can_back:
                can_back.add(prev)
                queue.append(prev)
    if len(can_back) < 2:
        return set()
    reachable: set[int] = {start}
    queue = deque([start])
    while queue:
        cur = queue.popleft()
        for nxt in sub_adj[cur]:
            if nxt in can_back and nxt not in reachable:
                reachable.add(nxt)
                queue.append(nxt)
    return reachable if len(reachable) >= 2 else set()


def _can_reach_start(
    node: int, mask: int, start_bit: int, adj_mask: dict[int, int]
) -> bool:
    """Return whether ``node`` can reach ``start`` without revisiting ``mask``."""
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
        if branch_count > 1 and not _can_reach_start(
            nxt, next_mask, self.start_bit, self.adj_mask
        ):
            return
        self.path.append(nxt)
        self.call_stack.append((nxt, next_mask, 0))


@dataclass(slots=True)
class _CycleSearch:
    """Mutable state for iterative canonical-start cycle-set enumeration."""

    limit: int
    max_steps: int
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

    def _step_budget(self) -> None:
        """Increment search step counter and reject runaway traversals."""
        self.steps += 1
        if self.steps > self.max_steps:
            raise ExecutionError(
                "package dependency cycle search exceeded complexity limit"
            )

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
        floor = max(self.limit * 1000, len(comp) * edge_count * 4, 5_000_000)
        for start in range(len(comp)):
            self.max_steps = max(self.max_steps, floor)
            nodes = _start_scc_nodes(start, sub_adj, rev_adj)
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
    max_steps = max(limit * 1000, 5_000_000)
    search = _CycleSearch(limit=limit, max_steps=max_steps)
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
    pkg_file_pairs: dict[frozenset[str], list[tuple[str, str]]]


def _cycle_blocker(
    rule: str, cycle_set: frozenset[str], evidence: CycleEvidence
) -> Blocker:
    """Build one Blocker for a single package-cycle node set."""
    ordered = sorted(cycle_set)
    first_pkg = ordered[0]
    files = evidence.pkg_files.get(first_pkg)
    path = files[0] if files else first_pkg
    witness = evidence.witnesses.get(cycle_set)
    pairs = evidence.pkg_file_pairs.get(cycle_set, [])[:2]
    pair_text = ", ".join(f"{src} -> {dst}" for src, dst in pairs)
    details: list[str] = []
    if witness:
        details.append(f"chain: {' -> '.join(witness)}")
    if pair_text:
        details.append(f"files: {pair_text}")
    suffix = f" ({'; '.join(details)})" if details else ""
    message = f"package cycle: {' <-> '.join(ordered)}{suffix}"
    return Blocker(rule=rule, message=message, path=path)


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
    "MAX_CYCLE_SETS",
    "CycleEvidence",
    "format_cycle_blockers",
    "package_dir",
    "simple_cycle_sets",
    "strong_components",
]

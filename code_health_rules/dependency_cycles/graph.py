"""Build sibling dependency graphs and enumerate their simple cycles."""

from __future__ import annotations

import posixpath
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import NamedTuple

from code_health.rules import ExecutionError

MAX_CYCLE_SETS = 50_000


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
    """A resolved import at a one-based source line."""

    source: str
    target: str
    line: int


@dataclass(slots=True)
class Graph:
    """One directory's sibling dependencies and a real import for each pair."""

    adj: dict[str, set[str]] = field(default_factory=dict)
    examples: dict[tuple[str, str], FileEdge] = field(default_factory=dict)


def build_graphs(edges: Iterable[FileEdge]) -> dict[str, Graph]:
    """Only the first differing path components are distinct siblings."""
    graphs: dict[str, Graph] = {}
    for edge in edges:
        source, target = edge.source.split("/"), edge.target.split("/")
        for depth, (left, right) in enumerate(zip(source, target)):
            if left == right:
                continue
            scope = "/".join(source[:depth])
            if scope not in graphs:
                graphs[scope] = Graph()
            graph = graphs[scope]
            src, dst = "/".join(source[: depth + 1]), "/".join(target[: depth + 1])
            graph.adj.setdefault(src, set()).add(dst)
            graph.examples[src, dst] = min(edge, graph.examples.get((src, dst), edge))
            break
    return graphs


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
                f"too many dependency cycle combinations (>{self.limit}); "
                "narrow the scope or configure excludes"
            )
        self.result[key] = [comp[idx] for idx in path] + [comp[start]]

    def _step_budget(self, count: int = 1) -> None:
        """Increment search step counter by ``count`` and reject runaway traversals."""
        self.steps += count
        if self.steps > self.max_steps:
            raise ExecutionError("dependency cycle search exceeded complexity limit")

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

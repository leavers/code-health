"""Shared graph utilities and formatting for package cross-reference cycles."""

from __future__ import annotations

import posixpath
from collections.abc import Iterable
from dataclasses import dataclass, field

from code_health.core.errors import ExecutionError
from code_health.core.models import Blocker

MAX_CYCLE_SETS = 50_000


@dataclass(slots=True)
class _CycleSearch:
    """Mutable state for canonical-start simple-cycle enumeration."""

    adj: dict[str, set[str]]
    index_of: dict[str, int]
    limit: int
    result: dict[frozenset[str], list[str]] = field(default_factory=dict)
    start: str = ""
    start_idx: int = 0
    stack: list[str] = field(default_factory=list)
    on_path: set[str] = field(default_factory=set)

    def run(self, start: str) -> None:
        """Enumerate simple cycles whose minimum-index vertex is start."""
        self.start = start
        self.start_idx = self.index_of[start]
        self.stack = [start]
        self.on_path = {start}
        self._dfs(start)

    def _record(self) -> None:
        """Store one canonical witness cycle and enforce the cardinality cap."""
        if len(self.stack) < 2:
            return
        key = frozenset(self.stack)
        if key in self.result:
            return
        if len(self.result) >= self.limit:
            raise ExecutionError(
                f"too many package cycle combinations (>{self.limit}); "
                "narrow the package scope or configure excludes"
            )
        self.result[key] = [*self.stack, self.start]

    def _dfs(self, node: str) -> None:
        """Walk neighbors at or after start_idx without repeating path vertices."""
        for nxt in sorted(self.adj.get(node, ())):
            if nxt == node:
                continue
            if nxt == self.start:
                self._record()
                continue
            if nxt in self.on_path or self.index_of.get(nxt, -1) < self.start_idx:
                continue
            self.on_path.add(nxt)
            self.stack.append(nxt)
            self._dfs(nxt)
            self.stack.pop()
            self.on_path.remove(nxt)


def simple_cycle_sets(
    adj: dict[str, set[str]], limit: int = MAX_CYCLE_SETS
) -> dict[frozenset[str], list[str]]:
    """Map each distinct simple-cycle node set (size >= 2) to one witness cycle.

    Self-loops are ignored. Raises ExecutionError if the number of distinct
    node sets exceeds ``limit``.
    """
    nodes = sorted(adj)
    index_of = {node: idx for idx, node in enumerate(nodes)}
    search = _CycleSearch(adj=adj, index_of=index_of, limit=limit)
    for start in nodes:
        search.run(start)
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
]

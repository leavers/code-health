"""Iterative task-tree state machine shared by serial and parallel runners."""

from __future__ import annotations

from dataclasses import dataclass, field

from code_health.core.models import Coverage, Result


@dataclass(slots=True)
class _StickyDiagnostics:
    """Diagnostics that must survive custom reducer waves without duplication."""

    errors: list[str] = field(default_factory=list)
    incomplete: bool = False
    missing: list[str] = field(default_factory=list)
    lang_missing: dict[str, dict[str, int]] = field(default_factory=dict)

    def _apply_coverage(self, result: Result) -> None:
        """Merge sticky parse-coverage diagnostics without double-counting files."""
        if result.coverage is None:
            result.coverage = Coverage(
                languages={
                    lang: dict(bucket) for lang, bucket in self.lang_missing.items()
                },
                missing=list(self.missing),
            )
            return
        seen = set(result.coverage.missing)
        for path in self.missing:
            if path not in seen:
                result.coverage.missing.append(path)
                seen.add(path)
        for lang, bucket in self.lang_missing.items():
            target = result.coverage.languages.get(lang)
            if target is None:
                result.coverage.languages[lang] = dict(bucket)
            else:
                target["missing"] = max(target.get("missing", 0), bucket["missing"])

    def apply(self, result: Result) -> None:
        """Attach missing errors, incomplete flag, and parse diagnostics."""
        seen_errors = set(result.errors)
        for error in self.errors:
            if error not in seen_errors:
                result.errors.append(error)
                seen_errors.add(error)
        if self.incomplete:
            result.incomplete = True
        if self.missing or self.lang_missing:
            self._apply_coverage(result)


def _record_coverage_sticky(
    cov: Coverage, missing_seen: set[str], sticky: _StickyDiagnostics
) -> None:
    """Accumulate missing paths and per-language missing counts from ``cov``."""
    for path in cov.missing:
        if path not in missing_seen:
            sticky.missing.append(path)
            missing_seen.add(path)
    for lang, bucket in cov.languages.items():
        missing_count = bucket.get("missing", 0)
        if missing_count > 0:
            target = sticky.lang_missing.setdefault(lang, {"files": 0, "missing": 0})
            target["files"] += bucket.get("files", 0)
            target["missing"] += missing_count


def _capture_sticky(results: list[Result]) -> _StickyDiagnostics | None:
    """Return sticky diagnostics from ``results``, or None when all are clean."""
    sticky = _StickyDiagnostics()
    error_seen: set[str] = set()
    missing_seen: set[str] = set()
    for item in results:
        for error in item.errors:
            if error not in error_seen:
                sticky.errors.append(error)
                error_seen.add(error)
        if item.incomplete:
            sticky.incomplete = True
        if item.coverage is not None:
            _record_coverage_sticky(item.coverage, missing_seen, sticky)
    if sticky.errors or sticky.incomplete or sticky.missing or sticky.lang_missing:
        return sticky
    return None


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    """Completion payload returned from executing one task or reducer wave."""

    result: Result | None
    spawned_count: int
    failed: bool = False
    fatal: BaseException | None = None


@dataclass(slots=True)
class Node:
    """Tracks one task node across its initial run and any reducer waves."""

    node_id: int
    rule_name: str
    parent_id: int | None
    parent_wave: int
    spawn_index: int
    wave: int = 0
    outcome_received: bool = False
    expected_spawns: int = 0
    received_spawns: int = 0
    children: dict[int, int] = field(default_factory=dict)
    pending_children: int = 0
    own_result: Result | None = None
    sticky: _StickyDiagnostics | None = None
    in_reducer: bool = False
    failed: bool = False
    final_result: Result | None = None
    done: bool = False

    def is_wave_ready(self) -> bool:
        """Return whether this wave finished and all spawned children completed."""
        spawns_complete = self.received_spawns == self.expected_spawns or (
            self.failed and self.expected_spawns == 0
        )
        return (
            not self.done
            and self.outcome_received
            and spawns_complete
            and self.pending_children == 0
        )

    def begin_reducer_wave(self) -> None:
        """Reset wave counters before dispatching a reducer wave."""
        self.wave += 1
        self.outcome_received = False
        self.expected_spawns = 0
        self.received_spawns = 0
        self.children = {}
        self.pending_children = 0
        self.in_reducer = True
        self.failed = False


class SchedulerState:
    """Manages all task nodes without recursion."""

    def __init__(self) -> None:
        """Initialize an empty task graph."""
        self.nodes: dict[int, Node] = {}
        self.root_ids: dict[str, int] = {}
        self._next_id = 0

    def _alloc(
        self,
        rule_name: str,
        parent: Node | None,
        spawn_index: int,
    ) -> Node:
        """Allocate and store a new task node."""
        node_id = self._next_id
        self._next_id += 1
        node = Node(
            node_id=node_id,
            rule_name=rule_name,
            parent_id=parent.node_id if parent is not None else None,
            parent_wave=parent.wave if parent is not None else 0,
            spawn_index=spawn_index,
        )
        self.nodes[node_id] = node
        return node

    def add_root(self, rule_name: str) -> Node:
        """Register a top-level root task node for ``rule_name``."""
        node = self._alloc(rule_name, parent=None, spawn_index=0)
        self.root_ids[rule_name] = node.node_id
        return node

    def register_spawns(
        self, parent_wave: tuple[int, int], start_index: int, count: int
    ) -> list[Node]:
        """Register ``count`` children spawned by ``(parent_id, wave)``."""
        parent_id, wave = parent_wave
        parent = self.nodes[parent_id]
        if parent.done or parent.wave != wave:
            raise RuntimeError(
                f"stale spawn for node {parent_id} wave {wave} (current {parent.wave})"
            )
        created: list[Node] = []
        for offset in range(count):
            index = start_index + offset
            child = self._alloc(
                rule_name=parent.rule_name,
                parent=parent,
                spawn_index=index,
            )
            parent.children[index] = child.node_id
            created.append(child)
        parent.received_spawns += count
        parent.pending_children += count
        return created

    def record_outcome(self, node_id: int, wave: int, outcome: TaskOutcome) -> None:
        """Store the completion outcome for ``node_id``'s active wave."""
        node = self.nodes[node_id]
        if node.done or node.wave != wave:
            return
        result = outcome.result
        if node.sticky is not None and result is not None:
            node.sticky.apply(result)
            node.sticky = None
        node.outcome_received = True
        node.expected_spawns = outcome.spawned_count
        node.own_result = result
        node.failed = outcome.failed

    def _release_children(self, node: Node) -> None:
        """Free collected child nodes so merged results are not retained."""
        for child_id in node.children.values():
            self.nodes.pop(child_id, None)
        node.children.clear()

    def _ordered_children(self, node: Node) -> tuple[list[Result], bool]:
        """Return final child results in spawn order and whether any failed."""
        count = (
            max(node.expected_spawns, node.received_spawns)
            if node.failed
            else node.expected_spawns
        )
        results: list[Result] = []
        any_failed = False
        for index in range(count):
            child_id = node.children.get(index)
            if child_id is None:
                any_failed = True
                results.append(
                    Result(
                        errors=[f"missing child {index} for {node.rule_name}"],
                        incomplete=True,
                    )
                )
                continue
            child = self.nodes[child_id]
            if child.failed or child.final_result is None:
                any_failed = True
            results.append(
                child.final_result
                if child.final_result is not None
                else Result(
                    errors=[f"missing result for {node.rule_name}"],
                    incomplete=True,
                )
            )
        return results, any_failed

    def _should_reduce(self, node: Node, own: Result) -> bool:
        """Return whether a ready wave should dispatch ``own.reducer``."""
        if node.failed or own.reducer is None:
            return False
        # Run reducer for initial run() even with 0 children; for reducer waves,
        # only chain into another reducer when that reducer spawned new children.
        return not node.in_reducer or node.expected_spawns > 0

    def finalize_node(
        self, node: Node, result: Result, *, failed: bool = False
    ) -> list[tuple[Node, list[Result]]]:
        """Mark ``node`` done with ``result`` and propagate readiness upward."""
        if node.sticky is not None:
            node.sticky.apply(result)
            node.sticky = None
        node.done = True
        node.failed = node.failed or failed
        node.own_result = None
        node.final_result = result
        self._release_children(node)
        if node.parent_id is None:
            return []
        parent = self.nodes[node.parent_id]
        if parent.wave != node.parent_wave or parent.done:
            return []
        parent.pending_children -= 1
        return self.drain_ready([parent.node_id])

    def _apply_final_diagnostics(
        self, node: Node, final: Result, *, child_failed: bool
    ) -> None:
        """Apply child-failure and sticky diagnostics before storing ``final``."""
        if child_failed and not final.incomplete:
            final.incomplete = True
        if node.sticky is not None:
            node.sticky.apply(final)
            node.sticky = None

    def _finish_ready_node(
        self, node: Node, final: Result, *, child_failed: bool
    ) -> int | None:
        """Finalize a ready wave and return its parent id when newly unblocked."""
        self._apply_final_diagnostics(node, final, child_failed=child_failed)
        node.done = True
        node.own_result = None
        node.final_result = final
        if node.parent_id is None:
            return None
        parent = self.nodes[node.parent_id]
        if parent.wave == node.parent_wave and not parent.done:
            parent.pending_children -= 1
            return parent.node_id
        return None

    def drain_ready(self, start_ids: list[int]) -> list[tuple[Node, list[Result]]]:
        """Iteratively advance ready nodes and return reducer waves to run."""
        worklist = list(start_ids)
        to_reduce: list[tuple[Node, list[Result]]] = []
        while worklist:
            node = self.nodes[worklist.pop()]
            if not node.is_wave_ready():
                continue
            own = node.own_result if node.own_result is not None else Result()
            children, child_failed = self._ordered_children(node)
            self._release_children(node)
            if child_failed:
                # Never let a parent reducer swallow a crashed child or
                # serialization failure; propagate diagnostics upward instead.
                node.failed = True
            if self._should_reduce(node, own):
                # Keep the user reducer for explicit errors/incomplete/missing
                # coverage so rules can still process good sibling data, then
                # re-apply sticky diagnostics to the reducer's return value.
                node.sticky = _capture_sticky([own, *children])
                node.begin_reducer_wave()
                to_reduce.append((node, children))
                continue
            final = Result.merge([own, *children]) if children else own
            parent_id = self._finish_ready_node(node, final, child_failed=child_failed)
            if parent_id is not None:
                worklist.append(parent_id)
        return to_reduce

    def fail_unfinished_roots(self, message: str) -> None:
        """Mark every unfinished root rule incomplete with ``message``."""
        for node_id in self.root_ids.values():
            node = self.nodes[node_id]
            if not node.done:
                node.done = True
                node.final_result = Result(errors=[message], incomplete=True)

    def has_unfinished_roots(self) -> bool:
        """Return whether any root task has not reached completion."""
        return any(not self.nodes[rid].done for rid in self.root_ids.values())

    def collect_results(self, root_names: list[str]) -> dict[str, Result]:
        """Return root results in the exact order given by ``root_names``."""
        ordered: dict[str, Result] = {}
        for name in root_names:
            node = self.nodes[self.root_ids[name]]
            ordered[name] = (
                node.final_result
                if node.final_result is not None
                else Result(errors=[f"missing result for {name}"], incomplete=True)
            )
        return ordered

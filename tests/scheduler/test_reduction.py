"""Regression tests for spawn races, sticky diagnostics, cleanup, and shutdown."""

from __future__ import annotations

import multiprocessing as mp
import pickle
import sys
from concurrent.futures import Future
from pathlib import Path
from typing import Any, cast

import pytest
from flexexecutor import BrokenProcessPool, ProcessPoolExecutor

from code_health.core.config import Config
from code_health.core.context import ScanContext
from code_health.core.models import Coverage, Result
from code_health.core.report import build_report, exit_code
from code_health.preflight import GitEnvironment
from code_health.rules import Context, Task
from code_health.scheduler import run_tasks
from code_health.scheduler import runner as scheduler_runner
from code_health.scheduler.state import SchedulerState, TaskOutcome


def _make_scan(repo: Path) -> ScanContext:
    git_env = GitEnvironment(mode="disabled")
    return ScanContext(repo, Config(), git_env, (), frozenset())


class _SimpleChild(Task[Any]):
    """Child task returning a fixed Result."""

    def __init__(self, result: Result) -> None:
        self._result = result

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        return self._result


def _drop_diagnostics_reducer(
    _ctx: Context[Any], _own: Result, children: list[Result]
) -> Result:
    return Result(data=[child.data for child in children])


def _merge_diagnostics_reducer(
    _ctx: Context[Any], own: Result, children: list[Result]
) -> Result:
    merged = Result.merge([own, *children])
    merged.data = [child.data for child in children]
    return merged


def _wave2_drop_reducer(
    _ctx: Context[Any], own: Result, children: list[Result]
) -> Result:
    return Result(data={"wave1": own.data, "wave2": [c.data for c in children]})


def _spawn_wave2_child(ctx: Context[Any]) -> None:
    child_cov = Coverage(
        languages={"python": {"files": 1, "missing": 1}},
        missing=["w2.py"],
    )
    ctx.spawn(_SimpleChild(Result(data="w2", errors=["w2-err"], coverage=child_cov)))


def _wave1_spawn_and_drop_reducer(
    ctx: Context[Any], _own: Result, children: list[Result]
) -> Result:
    _spawn_wave2_child(ctx)
    return Result(data=[c.data for c in children], reducer=_wave2_drop_reducer)


def _wave2_merge_reducer(
    _ctx: Context[Any], own: Result, children: list[Result]
) -> Result:
    merged = Result.merge([own, *children])
    merged.data = {"wave1": own.data, "wave2": [c.data for c in children]}
    return merged


def _wave1_spawn_and_merge_reducer(
    ctx: Context[Any], own: Result, children: list[Result]
) -> Result:
    _spawn_wave2_child(ctx)
    merged = Result.merge([own, *children])
    merged.data = [c.data for c in children]
    return Result(
        blockers=merged.blockers,
        notes=merged.notes,
        errors=merged.errors,
        coverage=merged.coverage,
        incomplete=merged.incomplete,
        data=merged.data,
        reducer=_wave2_merge_reducer,
    )


class _ParentWithChildren(Task[Any]):
    """Root task spawning given child Results with an explicit own Result."""

    def __init__(self, own: Result, children: list[Result]) -> None:
        self._own = own
        self._children = children

    def run(self, ctx: Context[Any]) -> Result:
        for child in self._children:
            ctx.spawn(_SimpleChild(child))
        return self._own


def _make_mp_queue() -> Any:
    mp_ctx = (
        mp.get_context("forkserver") if sys.platform == "linux" else mp.get_context()
    )
    return mp_ctx.SimpleQueue()


def test_late_spawn_before_future_unpack_failure_does_not_stale_spawn() -> None:
    """Spawn frames written before a parent future exception must be drained first."""
    spawn_queue = _make_mp_queue()
    state = SchedulerState()
    parent_node = state.add_root("racy")
    good_node = state.add_root("good")

    class LateSpawnFuture(Future[TaskOutcome]):
        def result(self, timeout: float | None = None) -> TaskOutcome:
            del timeout
            # Simulate a worker that successfully wrote its spawn message to the
            # IPC pipe after the previous empty _drain_spawns() and then returned
            # a TaskOutcome that fails to unpickle in the parent process.
            spawn_queue.put((parent_node.node_id, parent_node.wave, 0, (b"child",)))
            raise ModuleNotFoundError("missing_mod_in_parent")

    class FakeExecutor:
        def submit(self, *args: Any) -> Future[TaskOutcome]:
            _fn, node_id, wave, _rule, blob = args
            if node_id == parent_node.node_id and wave == 0:
                fut: Future[TaskOutcome] = LateSpawnFuture()
                fut.set_result(TaskOutcome(result=Result(), spawned_count=0))
                return fut
            fut = Future()
            label = blob.decode("utf-8")
            fut.set_result(
                TaskOutcome(
                    result=Result(data=label, notes=[f"note:{label}"]),
                    spawned_count=0,
                )
            )
            return fut

    coordinator = scheduler_runner._ParallelCoordinator(
        cast(ProcessPoolExecutor, FakeExecutor()),
        spawn_queue,
        state,
    )
    try:
        coordinator.run([(parent_node, b"parent"), (good_node, b"ok")])
    finally:
        coordinator.close()

    results = state.collect_results(["racy", "good"])
    assert not coordinator.pool_broken
    assert results["racy"].incomplete
    assert any("missing_mod_in_parent" in err for err in results["racy"].errors)
    assert "note:child" in results["racy"].notes
    assert not results["good"].incomplete
    assert results["good"].data == "ok"


def test_late_spawn_drain_guards_broken_pool() -> None:
    """BrokenProcessPool raised while submitting drained spawns must stop processing."""
    spawn_queue = _make_mp_queue()
    state = SchedulerState()
    parent_node = state.add_root("racy")

    class LateSpawnFuture(Future[TaskOutcome]):
        def result(self, timeout: float | None = None) -> TaskOutcome:
            del timeout
            spawn_queue.put((parent_node.node_id, parent_node.wave, 0, (b"child",)))
            raise pickle.UnpicklingError("corrupt outcome")

    class FakeExecutor:
        def __init__(self) -> None:
            self.calls = 0

        def submit(self, *_args: Any, **_kwargs: Any) -> Future[TaskOutcome]:
            self.calls += 1
            if self.calls == 1:
                fut: Future[TaskOutcome] = LateSpawnFuture()
                fut.set_result(TaskOutcome(result=Result(), spawned_count=0))
                return fut
            raise BrokenProcessPool("pool died during late spawn submit")

    coordinator = scheduler_runner._ParallelCoordinator(
        cast(ProcessPoolExecutor, FakeExecutor()),
        spawn_queue,
        state,
    )
    try:
        coordinator.run([(parent_node, b"parent")])
    finally:
        coordinator.close()

    results = state.collect_results(["racy"])
    assert coordinator.pool_broken
    assert results["racy"].incomplete
    assert any(
        "pool died during late spawn submit" in err for err in results["racy"].errors
    )


@pytest.mark.parametrize("jobs", [1, 2])
def test_custom_reducer_runs_and_preserves_explicit_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    """Explicit child/own errors, incomplete, and coverage.missing remain sticky."""
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    roots: dict[str, Task[Any]] = {
        "child-err": _ParentWithChildren(
            Result(reducer=_drop_diagnostics_reducer),
            [
                Result(data="good"),
                Result(data="partial", errors=["bad child"], incomplete=True),
            ],
        ),
        "own-err": _ParentWithChildren(
            Result(
                errors=["own err"], incomplete=True, reducer=_drop_diagnostics_reducer
            ),
            [Result(data="sibling")],
        ),
        "zero-own-err": _ParentWithChildren(
            Result(
                errors=["solo err"], incomplete=True, reducer=_drop_diagnostics_reducer
            ),
            [],
        ),
    }
    results = run_tasks(roots, scan, jobs=jobs)

    assert results["child-err"].data == ["good", "partial"]
    assert results["child-err"].errors == ["bad child"]
    assert results["child-err"].incomplete

    assert results["own-err"].data == ["sibling"]
    assert results["own-err"].errors == ["own err"]
    assert results["own-err"].incomplete

    assert results["zero-own-err"].data == []
    assert results["zero-own-err"].errors == ["solo err"]
    assert results["zero-own-err"].incomplete

    for name in ("child-err", "own-err", "zero-own-err"):
        report = build_report("check", tmp_path, {name: results[name]})
        assert exit_code(report) == 4


def test_sticky_diagnostics_no_duplication_with_result_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reducers using Result.merge must not see duplicated errors or coverage counts."""
    monkeypatch.setenv("CODE_HEALTH_SERIAL", "1")
    scan = _make_scan(tmp_path)
    results = run_tasks(
        {
            "merged": _ParentWithChildren(
                Result(reducer=_merge_diagnostics_reducer),
                [
                    Result(
                        data="ok",
                        coverage=Coverage(
                            languages={"python": {"files": 3, "missing": 0}},
                            missing=[],
                        ),
                    ),
                    Result(
                        data="bad",
                        errors=["parse boom"],
                        incomplete=True,
                        coverage=Coverage(
                            languages={"python": {"files": 2, "missing": 1}},
                            missing=["broken.py"],
                        ),
                    ),
                ],
            )
        },
        scan,
        jobs=1,
    )
    res = results["merged"]
    assert res.data == ["ok", "bad"]
    assert res.errors == ["parse boom"]
    assert res.incomplete
    assert res.coverage is not None
    assert res.coverage.missing == ["broken.py"]
    assert res.coverage.languages == {"python": {"files": 5, "missing": 1}}


@pytest.mark.parametrize(
    ("reducer_return", "expected_missing", "expected_langs"),
    [
        (
            Result(data="no-cov"),
            ["broken.py"],
            {"python": {"files": 2, "missing": 1}},
        ),
        (
            Result(
                coverage=Coverage(
                    languages={"python": {"files": 5, "missing": 0}},
                    missing=[],
                )
            ),
            ["broken.py"],
            {"python": {"files": 5, "missing": 1}},
        ),
        (
            Result(
                coverage=Coverage(
                    languages={"rust": {"files": 1, "missing": 0}},
                    missing=[],
                )
            ),
            ["broken.py"],
            {
                "rust": {"files": 1, "missing": 0},
                "python": {"files": 2, "missing": 1},
            },
        ),
    ],
)
def test_sticky_coverage_preserves_missing_without_double_count(
    reducer_return: Result,
    expected_missing: list[str],
    expected_langs: dict[str, dict[str, int]],
) -> None:
    """Sticky coverage fills missing diagnostics without double-counting files."""
    state = SchedulerState()
    root = state.add_root("cov-rule")
    state.record_outcome(
        root.node_id,
        root.wave,
        TaskOutcome(
            result=Result(reducer=lambda _c, _o, _ch: reducer_return),
            spawned_count=2,
        ),
    )
    c0, c1 = state.register_spawns((root.node_id, root.wave), 0, 2)
    state.record_outcome(
        c0.node_id,
        c0.wave,
        TaskOutcome(
            result=Result(
                coverage=Coverage(
                    languages={"python": {"files": 3, "missing": 0}},
                    missing=[],
                )
            ),
            spawned_count=0,
        ),
    )
    state.record_outcome(
        c1.node_id,
        c1.wave,
        TaskOutcome(
            result=Result(
                coverage=Coverage(
                    languages={"python": {"files": 2, "missing": 1}},
                    missing=["broken.py"],
                )
            ),
            spawned_count=0,
        ),
    )
    (ready_node, _children) = state.drain_ready([c0.node_id, c1.node_id])[0]
    state.record_outcome(
        ready_node.node_id,
        ready_node.wave,
        TaskOutcome(result=reducer_return, spawned_count=0),
    )
    assert state.drain_ready([ready_node.node_id]) == []
    final = state.collect_results(["cov-rule"])["cov-rule"]
    assert final.coverage is not None
    assert final.coverage.missing == expected_missing
    assert final.coverage.languages == expected_langs
    report = build_report("check", Path("."), {"cov-rule": final})
    assert exit_code(report) == 4


@pytest.mark.parametrize("jobs", [1, 2])
def test_sticky_diagnostics_across_chained_reducer_waves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    """Sticky diagnostics survive chained reducer waves without double-counting."""
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    child_w1 = Result(
        data="w1",
        errors=["w1-err"],
        incomplete=True,
        coverage=Coverage(
            languages={"python": {"files": 2, "missing": 1}},
            missing=["w1.py"],
        ),
    )
    results = run_tasks(
        {
            "drop": _ParentWithChildren(
                Result(reducer=_wave1_spawn_and_drop_reducer), [child_w1]
            ),
            "merge": _ParentWithChildren(
                Result(reducer=_wave1_spawn_and_merge_reducer), [child_w1]
            ),
        },
        scan,
        jobs=jobs,
    )
    for key in ("drop", "merge"):
        res = results[key]
        assert res.data == {"wave1": ["w1"], "wave2": ["w2"]}
        assert res.errors == ["w1-err", "w2-err"]
        assert res.incomplete
        assert res.coverage is not None
        assert res.coverage.missing == ["w1.py", "w2.py"]
        assert res.coverage.languages == {"python": {"files": 3, "missing": 2}}


def test_obsolete_child_nodes_freed_after_collection() -> None:
    """Completed child nodes and own_result payloads must not remain in state."""
    state = SchedulerState()
    root = state.add_root("chain")
    current = root
    leaf_depth = 300
    for _ in range(leaf_depth):
        state.record_outcome(
            current.node_id,
            current.wave,
            TaskOutcome(result=Result(data="x" * 100), spawned_count=1),
        )
        (current,) = state.register_spawns((current.node_id, current.wave), 0, 1)
    state.record_outcome(
        current.node_id,
        current.wave,
        TaskOutcome(result=Result(notes=["leaf"]), spawned_count=0),
    )
    assert state.drain_ready([current.node_id]) == []
    assert list(state.nodes.keys()) == [root.node_id]
    assert root.children == {}
    assert root.own_result is None
    assert state.collect_results(["chain"])["chain"].notes == ["leaf"]

    wide_state = SchedulerState()
    wide_root = wide_state.add_root("wide")
    wide_state.record_outcome(
        wide_root.node_id,
        wide_root.wave,
        TaskOutcome(
            result=Result(reducer=lambda _c, _o, ch: Result(data=len(ch))),
            spawned_count=100,
        ),
    )
    children = wide_state.register_spawns((wide_root.node_id, wide_root.wave), 0, 100)
    for child in children:
        wide_state.record_outcome(
            child.node_id,
            child.wave,
            TaskOutcome(result=Result(data="payload"), spawned_count=0),
        )
    pending = wide_state.drain_ready([child.node_id for child in children])
    assert len(pending) == 1
    assert list(wide_state.nodes.keys()) == [wide_root.node_id]
    assert wide_root.children == {}
    wide_state.record_outcome(
        wide_root.node_id,
        wide_root.wave,
        TaskOutcome(result=Result(data=100), spawned_count=0),
    )
    assert wide_state.drain_ready([wide_root.node_id]) == []
    assert wide_root.own_result is None
    assert wide_state.collect_results(["wide"])["wide"].data == 100


def test_shutdown_interrupt_closes_coordinator_and_terminates_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KeyboardInterrupt during executor.shutdown(wait=True) must still clean up."""
    events: list[str] = []

    class FakeExecutor:
        def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
            del cancel_futures
            events.append(f"shutdown:{wait}")
            raise KeyboardInterrupt

    class FakeCoordinator:
        def __init__(self, _executor: Any, _queue: Any, _state: Any) -> None:
            self.pool_broken = False

        def run(self, _initial: Any) -> None:
            events.append("run")

        def close(self) -> None:
            events.append("close")

    monkeypatch.setattr(
        scheduler_runner, "_create_executor", lambda *_a, **_kw: FakeExecutor()
    )
    monkeypatch.setattr(scheduler_runner, "_ParallelCoordinator", FakeCoordinator)
    monkeypatch.setattr(
        scheduler_runner, "_shutdown_workers", lambda _ex: events.append("terminate")
    )

    with pytest.raises(KeyboardInterrupt):
        scheduler_runner._run_parallel(
            {"only": _SimpleChild(Result())}, _make_scan(tmp_path), jobs=2
        )

    assert events == ["run", "shutdown:True", "terminate", "close"]


def test_broken_pool_shutdown_interrupt_still_closes_coordinator_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interrupt during broken-pool worker shutdown must still close coordinator."""
    events: list[str] = []

    class FakeExecutor:
        def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
            del wait, cancel_futures
            events.append("shutdown")

    class FakeCoordinator:
        def __init__(self, _executor: Any, _queue: Any, _state: Any) -> None:
            self.pool_broken = True

        def run(self, _initial: Any) -> None:
            events.append("run")

        def close(self) -> None:
            events.append("close")

    def boom_shutdown(_ex: Any) -> None:
        events.append("terminate")
        raise KeyboardInterrupt

    monkeypatch.setattr(
        scheduler_runner, "_create_executor", lambda *_a, **_kw: FakeExecutor()
    )
    monkeypatch.setattr(scheduler_runner, "_ParallelCoordinator", FakeCoordinator)
    monkeypatch.setattr(scheduler_runner, "_shutdown_workers", boom_shutdown)

    with pytest.raises(KeyboardInterrupt):
        scheduler_runner._run_parallel(
            {"only": _SimpleChild(Result())}, _make_scan(tmp_path), jobs=2
        )

    assert events == ["run", "terminate", "close"]

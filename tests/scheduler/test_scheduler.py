"""Tests for the global flexexecutor scheduler."""

from __future__ import annotations

import multiprocessing as mp
import os
import pickle
import signal
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import pytest
from flexexecutor import BrokenProcessPool

from code_health.core.config import Config
from code_health.core.context import ScanContext
from code_health.core.errors import ConfigError, ExecutionError, UsageError
from code_health.preflight import GitEnvironment
from code_health.scheduler import run_tasks
from code_health.scheduler import runner as scheduler_runner
from code_health.scheduler.worker import execute_callable
from tests.scheduler.tasks import (
    CatchUnpicklableSpawnTask,
    DeepChainTask,
    HardExitTask,
    LargeSpawnParentTask,
    NestedSpawnTask,
    NonCallableReducerTask,
    NonResultTask,
    OrderParentTask,
    OverlapParentTask,
    PidTask,
    RaiseConfigErrorTask,
    RaiseGeneratorExitTask,
    RaiseKeyboardInterruptTask,
    RaiseRuntimeTask,
    RaiseUnpicklableConfigErrorTask,
    RePickleFailRootTask,
    SpawningReducerRoot,
    SpawnThenRaiseTask,
    SwallowChildFailureRootTask,
    SystemExitPickleResultTask,
    SystemExitTask,
    UncaughtUnpicklableSpawnTask,
    UnpicklableResultAfterSpawnTask,
    UnpicklableTask,
    ValueTask,
    ZeroChildReducerTask,
)


def _make_scan(repo: Path) -> ScanContext:
    return ScanContext(
        repo=repo,
        config=Config(),
        git_env=GitEnvironment(mode="disabled"),
        _entries=(),
        _git_ignored=frozenset(),
    )


def test_empty_roots_and_invalid_jobs(tmp_path: Path) -> None:
    scan = _make_scan(tmp_path)
    assert run_tasks({}, scan) == {}
    with pytest.raises(ValueError, match="at least 1"):
        run_tasks({"a": ValueTask(1)}, scan, jobs=0)


def test_default_omits_max_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    calls: list[dict[str, Any]] = []
    real_cls = scheduler_runner.ProcessPoolExecutor

    def spy_executor(*args: Any, **kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        return real_cls(*args, **kwargs)

    monkeypatch.setattr(scheduler_runner, "ProcessPoolExecutor", spy_executor)
    scan = _make_scan(tmp_path)
    results = run_tasks({"only": ValueTask(42)}, scan)
    assert results["only"].data == 42
    assert len(calls) == 1
    assert "max_workers" not in calls[0]

    calls.clear()
    results2 = run_tasks({"only": ValueTask(7)}, scan, jobs=2)
    assert results2["only"].data == 7
    assert calls[0]["max_workers"] == 2


def test_immediate_mid_run_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    marker = tmp_path / "child.pid"
    scan = _make_scan(tmp_path)
    results = run_tasks(
        {"overlap": OverlapParentTask(marker, timeout=5.0)},
        scan,
        jobs=2,
    )
    res = results["overlap"]
    assert not res.incomplete
    assert res.errors == []
    assert isinstance(res.data, dict)
    assert res.data["parent_pid"] != res.data["child_pid"]


def test_nested_single_worker_pool_no_deadlock(tmp_path: Path) -> None:
    scan = _make_scan(tmp_path)
    results = scheduler_runner._run_parallel(
        {"tree": NestedSpawnTask(depth=2, label="r")},
        scan,
        jobs=1,
    )
    res = results["tree"]
    assert not res.incomplete
    assert res.data == [
        "r",
        ["r.0", "r.0.0", "r.0.1"],
        ["r.1", "r.1.0", "r.1.1"],
    ]


def test_reducer_and_root_ordering_no_races(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    roots = {
        "z-first-slow": ValueTask("z", delay=0.12),
        "a-mid": OrderParentTask(count=4),
        "m-last-fast": ValueTask("m"),
    }
    results = run_tasks(roots, scan, jobs=4)
    assert list(results.keys()) == ["z-first-slow", "a-mid", "m-last-fast"]
    assert results["a-mid"].data == [0, 1, 2, 3]
    assert results["z-first-slow"].data == "z"
    assert results["m-last-fast"].data == "m"


def test_reducers_may_spawn_and_zero_child_reducer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    results = run_tasks(
        {
            "spawn-reducer": SpawningReducerRoot(),
            "zero-child": ZeroChildReducerTask(),
        },
        scan,
        jobs=2,
    )
    sr = results["spawn-reducer"]
    assert not sr.incomplete
    assert sr.notes == ["wave0", "wave1", "wave2"]
    assert sr.data == {
        "wave1": ["wave0"],
        "wave2": ["from-reducer-a", "from-reducer-b"],
    }

    zc = results["zero-child"]
    assert not zc.incomplete
    assert zc.notes == ["reduced-no-children"]
    assert zc.data == []


def test_serial_mode_and_deep_chain_no_recursion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scan = _make_scan(tmp_path)
    monkeypatch.setenv("CODE_HEALTH_SERIAL", "1")
    res_env = run_tasks({"pid": PidTask()}, scan, jobs=4)
    assert res_env["pid"].data == os.getpid()

    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    res_jobs1 = run_tasks({"pid": PidTask()}, scan, jobs=1)
    assert res_jobs1["pid"].data == os.getpid()

    depth = 1500
    deep = run_tasks({"deep": DeepChainTask(depth)}, scan, jobs=1)
    assert not deep["deep"].incomplete
    assert len(deep["deep"].blockers) == 1
    assert deep["deep"].blockers[0].message == "leaf"


def test_serialization_failures_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    results = run_tasks(
        {
            "bad-root": UnpicklableTask(),
            "caught-spawn": CatchUnpicklableSpawnTask(),
            "uncaught-spawn": UncaughtUnpicklableSpawnTask(),
            "bad-result": UnpicklableResultAfterSpawnTask(),
            "repickle-reducer": RePickleFailRootTask(),
            "good": ValueTask("ok"),
        },
        scan,
        jobs=2,
    )
    assert list(results.keys()) == [
        "bad-root",
        "caught-spawn",
        "uncaught-spawn",
        "bad-result",
        "repickle-reducer",
        "good",
    ]
    assert results["bad-root"].incomplete
    assert results["bad-root"].errors
    assert not results["caught-spawn"].incomplete
    assert results["caught-spawn"].notes == ["caught"]
    assert results["caught-spawn"].data == ["after-caught"]
    assert results["uncaught-spawn"].incomplete
    assert results["bad-result"].incomplete
    assert results["bad-result"].errors
    assert results["repickle-reducer"].incomplete
    assert any(
        "second pickle rejected" in err for err in results["repickle-reducer"].errors
    )
    assert not results["good"].incomplete
    assert results["good"].data == "ok"


def test_unpicklable_scan_context_raises_synchronously(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    scan._cache["bad"] = threading.Lock()  # type: ignore[assignment]
    with pytest.raises(ExecutionError, match="serialize scan context"):
        run_tasks({"a": ValueTask(1)}, scan, jobs=2)


def test_task_errors_and_fatal_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    results = run_tasks(
        {
            "boom": SpawnThenRaiseTask(),
            "non-result": NonResultTask(),
            "bad-reducer": NonCallableReducerTask(),
            "ok": ValueTask("fine"),
        },
        scan,
        jobs=2,
    )
    assert results["boom"].incomplete
    assert any("boom after spawn" in e for e in results["boom"].errors)
    assert "child-note" in results["boom"].notes
    assert results["non-result"].incomplete
    assert results["bad-reducer"].incomplete
    assert not results["ok"].incomplete

    with pytest.raises(ConfigError, match="bad rule config"):
        run_tasks({"cfg-err": RaiseConfigErrorTask()}, scan, jobs=2)


def test_worker_death_does_not_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    results = run_tasks(
        {"fast": ValueTask("done"), "crash": HardExitTask(delay=0.1)},
        scan,
        jobs=2,
    )
    assert results["crash"].incomplete
    assert results["crash"].errors
    assert not results["fast"].incomplete
    assert results["fast"].data == "done"


def test_interruption_cleans_up_workers(tmp_path: Path) -> None:
    marker = tmp_path / "worker.pid"
    script = f"""
import os, signal, sys, time
from pathlib import Path
from code_health.core.config import Config
from code_health.core.context import ScanContext
from code_health.preflight import GitEnvironment
from code_health.scheduler import run_tasks
from tests.scheduler.tasks import SlowSleepTask

scan = ScanContext(
    repo=Path({str(tmp_path)!r}),
    config=Config(),
    git_env=GitEnvironment(mode="disabled"),
    _entries=(),
    _git_ignored=frozenset(),
)
try:
    task = SlowSleepTask(marker=Path({str(marker)!r}), seconds=30.0)
    run_tasks({{"sleep": task}}, scan, jobs=2)
except KeyboardInterrupt:
    print("INTERRUPTED", flush=True)
    raise SystemExit(130)
"""
    env = os.environ.copy()
    env.pop("CODE_HEALTH_SERIAL", None)
    repo_root = Path(__file__).resolve().parents[2]
    env["PYTHONPATH"] = f"{repo_root / 'src'}:{repo_root}"
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not marker.exists():
        if proc.poll() is not None:
            break
        time.sleep(0.02)
    assert marker.exists(), (
        f"worker never started: stderr={proc.stderr.read() if proc.stderr else ''}"
    )
    worker_pid = int(marker.read_text(encoding="utf-8").strip())
    proc.send_signal(signal.SIGINT)
    stdout, stderr = proc.communicate(timeout=10.0)
    assert proc.returncode == 130, f"stdout={stdout!r} stderr={stderr!r}"
    assert "INTERRUPTED" in stdout

    alive_deadline = time.monotonic() + 3.0
    while time.monotonic() < alive_deadline:
        try:
            os.kill(worker_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(worker_pid, 0)


def test_worker_inherits_sys_path_for_external_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    ext_dir = tmp_path / "ext_pkg"
    ext_dir.mkdir()
    (ext_dir / "dyn_rule_mod.py").write_text(
        """
from code_health.rules import Result, Task

class DynTask(Task):
    def run(self, ctx):
        return Result(data="from-ext-path")
""",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(ext_dir))
    import importlib

    mod = importlib.import_module("dyn_rule_mod")
    scan = _make_scan(tmp_path)
    results = run_tasks({"dyn": mod.DynTask()}, scan, jobs=2)
    assert not results["dyn"].incomplete
    assert results["dyn"].data == "from-ext-path"


@pytest.mark.parametrize("jobs", [1, 2])
def test_child_failures_not_swallowed_by_parent_reducer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    roots = {
        "crash": SwallowChildFailureRootTask(RaiseRuntimeTask("direct child boom")),
        "nested": SwallowChildFailureRootTask(
            SwallowChildFailureRootTask(RaiseRuntimeTask("grandchild boom"))
        ),
    }
    if jobs > 1:
        roots["bad-result"] = SwallowChildFailureRootTask(
            UnpicklableResultAfterSpawnTask()
        )
        roots["repickle"] = SwallowChildFailureRootTask(RePickleFailRootTask())
    results = run_tasks(roots, scan, jobs=jobs)
    assert results["crash"].incomplete
    assert any("direct child boom" in err for err in results["crash"].errors)
    assert results["nested"].incomplete
    assert any("grandchild boom" in err for err in results["nested"].errors)
    if jobs > 1:
        assert results["bad-result"].incomplete
        assert results["bad-result"].errors
        assert results["repickle"].incomplete
        assert any(
            "second pickle rejected" in err for err in results["repickle"].errors
        )


def test_reducer_payload_pickle_failure_propagates_past_parent_reducer() -> None:
    mp_ctx = (
        mp.get_context("forkserver") if sys.platform == "linux" else mp.get_context()
    )
    spawn_queue = mp_ctx.SimpleQueue()
    state = scheduler_runner.SchedulerState()
    root = state.add_root("rule-a")
    state.record_outcome(
        root.node_id,
        root.wave,
        scheduler_runner.TaskOutcome(
            result=scheduler_runner.Result(
                reducer=lambda _ctx, _own, _children: scheduler_runner.Result()
            ),
            spawned_count=1,
        ),
    )
    (child,) = state.register_spawns((root.node_id, root.wave), 0, 1)
    state.record_outcome(
        child.node_id,
        child.wave,
        scheduler_runner.TaskOutcome(
            result=scheduler_runner.Result(
                data=threading.Lock(),
                reducer=lambda _ctx, _own, _children: scheduler_runner.Result(),
            ),
            spawned_count=0,
        ),
    )

    class UnusedExecutor:
        def submit(self, *_args: Any, **_kwargs: Any) -> Future[Any]:
            raise AssertionError("executor.submit should not be called")

    coordinator = scheduler_runner._ParallelCoordinator(
        UnusedExecutor(),  # type: ignore[arg-type]
        spawn_queue,
        state,
    )
    try:
        coordinator._submit_reducer(child, [])
    finally:
        coordinator.close()

    res = state.collect_results(["rule-a"])["rule-a"]
    assert res.incomplete
    assert any("failed to serialize reducer payload" in err for err in res.errors)


def test_large_spawn_payload_and_decode_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    buf = bytearray()
    assert scheduler_runner._decode_spawn_frame(buf) is None
    buf.extend(struct.pack("!i", 5) + b"ab")
    assert scheduler_runner._decode_spawn_frame(buf) is None
    buf.extend(b"cde")
    assert scheduler_runner._decode_spawn_frame(buf) == b"abcde"
    assert buf == bytearray()

    buf.extend(struct.pack("!iQ", -1, 3) + b"xy")
    assert scheduler_runner._decode_spawn_frame(buf) is None
    buf.extend(b"z")
    assert scheduler_runner._decode_spawn_frame(buf) == b"xyz"

    buf.extend(struct.pack("!i", -2))
    with pytest.raises(ValueError, match="invalid spawn frame length"):
        scheduler_runner._decode_spawn_frame(buf)

    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    results = run_tasks({"big": LargeSpawnParentTask(size=256 * 1024)}, scan, jobs=2)
    assert not results["big"].incomplete
    assert results["big"].data == [256 * 1024]


def test_partial_spawn_frame_does_not_deadlock_on_worker_death() -> None:
    mp_ctx = (
        mp.get_context("forkserver") if sys.platform == "linux" else mp.get_context()
    )
    spawn_queue = mp_ctx.SimpleQueue()
    state = scheduler_runner.SchedulerState()
    node = state.add_root("broken")

    class FakeExecutor:
        def submit(self, *_args: Any, **_kwargs: Any) -> Future[Any]:
            fut: Future[Any] = Future()
            fut.set_exception(BrokenProcessPool("worker died mid-write"))
            return fut

    coordinator = scheduler_runner._ParallelCoordinator(
        FakeExecutor(),  # type: ignore[arg-type]
        spawn_queue,
        state,
    )
    try:
        # Write a truncated length-prefixed frame (claims 100 KB, sends 16 bytes).
        partial = struct.pack("!i", 100_000) + b"x" * 16
        os.write(spawn_queue._writer.fileno(), partial)
        coordinator.run([(node, b"blob")])
    finally:
        coordinator.close()

    results = state.collect_results(["broken"])
    assert coordinator.pool_broken
    assert results["broken"].incomplete
    assert any("worker died mid-write" in err for err in results["broken"].errors)


def test_shutdown_workers_prefers_public_executor_methods() -> None:
    events: list[str] = []

    class FakeProc:
        def __init__(self, stay_alive: bool) -> None:
            self.stay_alive = stay_alive

        def join(self, timeout: float | None = None) -> None:
            del timeout

        def is_alive(self) -> bool:
            return self.stay_alive

        def kill(self) -> None:
            events.append("proc.kill")
            self.stay_alive = False

    class FakeExecutor:
        def __init__(self) -> None:
            self._processes = {1: FakeProc(stay_alive=True)}

        def terminate_workers(self) -> None:
            events.append("terminate_workers")

        def kill_workers(self) -> None:
            events.append("kill_workers")

        def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
            del wait, cancel_futures
            events.append("shutdown")

    scheduler_runner._shutdown_workers(FakeExecutor())  # type: ignore[arg-type]
    assert events[0] == "terminate_workers"
    assert "kill_workers" in events
    assert "shutdown" not in events


@pytest.mark.parametrize("jobs", [1, 2])
def test_system_exit_returns_incomplete_not_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    results = run_tasks(
        {
            "exit-zero": SystemExitTask(0),
            "exit-two": SystemExitTask(2),
            "child-exit": SwallowChildFailureRootTask(SystemExitTask(0)),
            "gen-exit": RaiseGeneratorExitTask(),
            "ok": ValueTask("fine"),
        },
        scan,
        jobs=jobs,
    )
    assert results["exit-zero"].incomplete
    assert any("exited unexpectedly" in err for err in results["exit-zero"].errors)
    assert results["exit-two"].incomplete
    assert any("2" in err for err in results["exit-two"].errors)
    assert results["child-exit"].incomplete
    assert any("exited unexpectedly" in err for err in results["child-exit"].errors)
    assert results["gen-exit"].incomplete
    assert any("GeneratorExit" in err for err in results["gen-exit"].errors)
    assert not results["ok"].incomplete
    assert results["ok"].data == "fine"


def test_system_exit_in_result_pickle_and_os_exit_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    res_pickle = run_tasks({"bad": SystemExitPickleResultTask()}, scan, jobs=2)
    assert res_pickle["bad"].incomplete
    assert any("exited unexpectedly" in err for err in res_pickle["bad"].errors)

    res_os_exit = run_tasks({"zero": HardExitTask(delay=0.05, code=0)}, scan, jobs=2)
    assert res_os_exit["zero"].incomplete
    assert res_os_exit["zero"].errors


def test_keyboard_interrupt_preserved_in_worker_and_serial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def raise_interrupt() -> object:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        execute_callable("r", raise_interrupt, lambda: 0)

    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        run_tasks({"ki": RaiseKeyboardInterruptTask()}, scan, jobs=1)


def test_unpicklable_fatal_errors_normalized_for_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class LocalUsageError(UsageError):
        def __init__(self, msg: str) -> None:
            super().__init__(msg)
            self.lock = threading.Lock()

    def raise_usage() -> object:
        raise LocalUsageError("bad usage")

    outcome = execute_callable("r", raise_usage, lambda: 0)
    assert type(outcome.fatal) is UsageError
    assert str(outcome.fatal) == "bad usage"
    restored = pickle.loads(pickle.dumps(outcome))
    assert type(restored.fatal) is UsageError
    assert str(restored.fatal) == "bad usage"

    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    scan = _make_scan(tmp_path)
    with pytest.raises(ConfigError, match="unpicklable config fatal"):
        run_tasks({"cfg-local": RaiseUnpicklableConfigErrorTask()}, scan, jobs=2)

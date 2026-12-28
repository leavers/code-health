"""Global flexexecutor scheduler with nonblocking IPC task spawning."""

from __future__ import annotations

import multiprocessing as mp
import os
import pickle
import queue
import struct
import sys
import time
from collections import deque
from concurrent.futures import Future
from contextlib import suppress
from multiprocessing.connection import wait as mp_wait
from typing import Any

from flexexecutor import BrokenProcessPool, ProcessPoolExecutor

from code_health.core.context import ScanContext
from code_health.core.errors import ExecutionError
from code_health.core.models import Result
from code_health.rules.context import Context
from code_health.rules.task import Task
from code_health.scheduler.state import Node, SchedulerState, TaskOutcome
from code_health.scheduler.worker import (
    execute_callable,
    init_worker,
    run_reducer_worker,
    run_task_worker,
)

_SERIAL_VALUES = frozenset({"1", "true", "yes", "on"})
_FRAME_CHUNK_SIZE = 65536


def _serial_requested() -> bool:
    """Return whether ``CODE_HEALTH_SERIAL`` requests in-process execution."""
    return os.environ.get("CODE_HEALTH_SERIAL", "").strip().lower() in _SERIAL_VALUES


def _decode_spawn_frame(buf: bytearray) -> bytes | None:
    """Pop one complete length-prefixed Connection frame from ``buf``."""
    if len(buf) < 4:
        return None
    (size,) = struct.unpack_from("!i", buf, 0)
    header = 4
    if size == -1:
        if len(buf) < 12:
            return None
        (size,) = struct.unpack_from("!Q", buf, 4)
        header = 12
    elif size < -1:
        raise ValueError(f"invalid spawn frame length: {size}")
    end = header + size
    if len(buf) < end:
        return None
    frame = bytes(buf[header:end])
    del buf[:end]
    return frame


def _reap_workers(processes: list[Any], executor: ProcessPoolExecutor) -> None:
    """Join terminated workers and escalate to kill if any remain alive."""
    deadline = time.monotonic() + 1.0
    survivors: list[Any] = []
    for proc in processes:
        remaining = max(0.0, deadline - time.monotonic())
        with suppress(ValueError, OSError):
            proc.join(timeout=remaining)
            if proc.is_alive():
                survivors.append(proc)
    if not survivors:
        return
    kill = getattr(executor, "kill_workers", None)
    if callable(kill):
        with suppress(Exception):
            kill()
    for proc in survivors:
        with suppress(ValueError, ProcessLookupError, OSError):
            if proc.is_alive():
                proc.kill()
        with suppress(ValueError, OSError):
            proc.join(timeout=0.5)


def _shutdown_workers(executor: ProcessPoolExecutor) -> None:
    """Terminate active worker processes cleanly on interruption or error."""
    processes = list((getattr(executor, "_processes", None) or {}).values())
    terminate = getattr(executor, "terminate_workers", None)
    if callable(terminate):
        with suppress(Exception):
            terminate()
    else:
        for proc in processes:
            with suppress(ValueError, ProcessLookupError, OSError):
                if proc.is_alive():
                    proc.terminate()
        with suppress(Exception):
            executor.shutdown(wait=False, cancel_futures=True)
    _reap_workers(processes, executor)


def _create_executor(
    mp_ctx: Any,
    initargs: tuple[ScanContext, Any, list[str]],
    jobs: int | None,
) -> ProcessPoolExecutor:
    """Create the process pool, omitting ``max_workers`` when ``jobs`` is None."""
    if jobs is None:
        return ProcessPoolExecutor(
            mp_context=mp_ctx,
            initializer=init_worker,
            initargs=initargs,
        )
    return ProcessPoolExecutor(
        max_workers=jobs,
        mp_context=mp_ctx,
        initializer=init_worker,
        initargs=initargs,
    )


def _serialize_roots(
    roots: dict[str, Task[Any]], state: SchedulerState
) -> tuple[list[tuple[Node, bytes]], list[int]]:
    """Synchronously pickle root tasks, isolating per-rule serialization errors."""
    ready_blobs: list[tuple[Node, bytes]] = []
    failed_ids: list[int] = []
    for name, task in roots.items():
        node = state.add_root(name)
        try:
            blob = pickle.dumps(task)
        except Exception as error:
            outcome = TaskOutcome(
                result=Result(
                    errors=[f"failed to serialize task {name}: {error}"],
                    incomplete=True,
                ),
                spawned_count=0,
                failed=True,
            )
            state.record_outcome(node.node_id, node.wave, outcome)
            failed_ids.append(node.node_id)
            continue
        ready_blobs.append((node, blob))
    return ready_blobs, failed_ids


def _run_serial_step(
    state: SchedulerState,
    scan: ScanContext,
    work: deque[tuple[str, int, int, Any]],
    item: tuple[str, int, int, Any],
) -> None:
    """Execute one serial task or reducer wave and enqueue ready descendants."""
    kind, node_id, wave, payload = item
    node = state.nodes[node_id]
    spawned_count = 0

    def dispatch(tasks: tuple[Task[Any], ...]) -> None:
        """Queue spawned child tasks for iterative serial execution."""
        nonlocal spawned_count
        children = state.register_spawns((node_id, wave), spawned_count, len(tasks))
        spawned_count += len(tasks)
        for child, child_task in zip(children, tasks, strict=True):
            work.append(("task", child.node_id, child.wave, child_task))

    ctx: Context[Any] = Context(scan, node.rule_name, dispatch)
    if kind == "task":
        outcome = execute_callable(
            node.rule_name, lambda: payload.run(ctx), lambda: spawned_count
        )
    else:
        own, children_results = payload
        reducer = own.reducer

        def invoke_reducer() -> object:
            """Invoke the active reducer callback for this serial wave."""
            if not callable(reducer):
                raise ExecutionError(f"rule {node.rule_name} reducer is not callable")
            return reducer(ctx, own, children_results)

        outcome = execute_callable(
            node.rule_name,
            invoke_reducer,
            lambda: spawned_count,
        )

    if outcome.fatal is not None:
        raise outcome.fatal
    state.record_outcome(node_id, wave, outcome)
    for ready_node, child_results in state.drain_ready([node_id]):
        work.append(
            (
                "reducer",
                ready_node.node_id,
                ready_node.wave,
                (ready_node.own_result, child_results),
            )
        )


def _run_serial(roots: dict[str, Task[Any]], scan: ScanContext) -> dict[str, Result]:
    """Execute roots, spawned tasks, and reducers iteratively in-process."""
    root_names = list(roots)
    state = SchedulerState()
    work: deque[tuple[str, int, int, Any]] = deque()
    for name, task in roots.items():
        node = state.add_root(name)
        work.append(("task", node.node_id, node.wave, task))

    while work:
        _run_serial_step(state, scan, work, work.popleft())
    return state.collect_results(root_names)


class _ParallelCoordinator:
    """Drives the global flexexecutor pool and IPC spawn queue."""

    def __init__(
        self,
        executor: ProcessPoolExecutor,
        spawn_queue: Any,
        state: SchedulerState,
    ) -> None:
        self.executor = executor
        self.spawn_queue = spawn_queue
        self.state = state
        self.done_queue: queue.SimpleQueue[tuple[int, int, Future[TaskOutcome]]] = (
            queue.SimpleQueue()
        )
        self.wake_r, self.wake_w = os.pipe()
        os.set_blocking(self.wake_r, False)
        os.set_blocking(self.wake_w, False)
        self._nonblocking_spawns = os.name == "posix"
        self._spawn_buf = bytearray()
        self._spawn_eof = False
        if self._nonblocking_spawns:
            os.set_blocking(self.spawn_queue._reader.fileno(), False)
        self.in_flight = 0
        self.pool_broken = False

    def close(self) -> None:
        """Close local wakeup pipe and IPC spawn queue."""
        for fd in (self.wake_r, self.wake_w):
            with suppress(OSError):
                os.close(fd)
        with suppress(Exception):
            self.spawn_queue.close()

    def _on_done(self, node_id: int, wave: int, future: Future[TaskOutcome]) -> None:
        self.done_queue.put((node_id, wave, future))
        with suppress(BlockingIOError, OSError):
            os.write(self.wake_w, b"\x01")

    def _mark_broken(self, message: str) -> None:
        if not self.pool_broken:
            self.pool_broken = True
            self.state.fail_unfinished_roots(message)

    def submit_task(self, node: Node, blob: bytes) -> None:
        """Submit a pre-serialized task blob to the worker pool."""
        try:
            future = self.executor.submit(
                run_task_worker, node.node_id, node.wave, node.rule_name, blob
            )
        except BrokenProcessPool as error:
            self._mark_broken(f"worker pool failed: {error}")
            return
        self.in_flight += 1
        future.add_done_callback(
            lambda fut, nid=node.node_id, w=node.wave: self._on_done(nid, w, fut)
        )

    def _submit_one_reducer(
        self, current: Node, current_children: list[Result]
    ) -> list[tuple[Node, list[Result]]]:
        """Serialize and submit one reducer wave, returning fallback follow-ups."""
        own = current.own_result if current.own_result is not None else Result()
        try:
            payload = pickle.dumps((own, current_children))
        except Exception as error:
            err = Result(
                errors=[
                    f"failed to serialize reducer payload for "
                    f"{current.rule_name}: {error}"
                ],
                incomplete=True,
            )
            merged = Result.merge([own, *current_children, err])
            return self.state.finalize_node(current, merged, failed=True)
        try:
            future = self.executor.submit(
                run_reducer_worker,
                current.node_id,
                current.wave,
                current.rule_name,
                payload,
            )
        except BrokenProcessPool as error:
            self._mark_broken(f"worker pool failed: {error}")
            return []
        self.in_flight += 1
        current.own_result = None
        future.add_done_callback(
            lambda fut, nid=current.node_id, w=current.wave: self._on_done(nid, w, fut)
        )
        return []

    def _submit_reducer(self, node: Node, children: list[Result]) -> None:
        """Serialize and submit reducer waves iteratively, isolating pickling errors."""
        pending: deque[tuple[Node, list[Result]]] = deque([(node, children)])
        while pending and not self.pool_broken:
            current, current_children = pending.popleft()
            pending.extend(self._submit_one_reducer(current, current_children))

    def _advance(self, node_ids: list[int]) -> None:
        pending = self.state.drain_ready(node_ids)
        for ready_node, child_results in pending:
            if self.pool_broken:
                return
            self._submit_reducer(ready_node, child_results)

    def _read_spawn_bytes(self) -> None:
        """Buffer available bytes from the nonblocking spawn pipe."""
        fd = self.spawn_queue._reader.fileno()
        while True:
            try:
                chunk = os.read(fd, _FRAME_CHUNK_SIZE)
            except BlockingIOError:
                return
            except OSError as error:
                self._mark_broken(f"spawn IPC channel failed: {error}")
                return
            if not chunk:
                self._spawn_eof = True
                if self._spawn_buf:
                    self._mark_broken("spawn IPC channel closed with partial frame")
                return
            self._spawn_buf.extend(chunk)

    def _register_spawn_message(self, message: Any) -> None:
        """Register and submit tasks decoded from one spawn IPC frame."""
        parent_id, wave, start_index, blobs = message
        children = self.state.register_spawns(
            (parent_id, wave), start_index, len(blobs)
        )
        for child, blob in zip(children, blobs, strict=True):
            self.submit_task(child, blob)

    def _drain_spawns_nonblocking(self) -> None:
        """Decode complete spawn frames without blocking on partial writes."""
        if not self._spawn_eof:
            self._read_spawn_bytes()
        while not self.pool_broken:
            try:
                frame = _decode_spawn_frame(self._spawn_buf)
                if frame is None:
                    return
                message = pickle.loads(frame)
            except (EOFError, OSError, pickle.UnpicklingError, ValueError) as error:
                self._mark_broken(f"spawn IPC channel failed: {error}")
                return
            self._register_spawn_message(message)

    def _drain_spawns(self) -> None:
        if self._nonblocking_spawns:
            self._drain_spawns_nonblocking()
            return
        reader = self.spawn_queue._reader
        while not self.pool_broken:
            try:
                if not reader.poll(0):
                    return
                message = self.spawn_queue.get()
            except (EOFError, OSError, pickle.UnpicklingError) as error:
                self._mark_broken(f"spawn IPC channel failed: {error}")
                return
            self._register_spawn_message(message)

    def _unpack_future(self, node_id: int, future: Future[TaskOutcome]) -> TaskOutcome:
        node = self.state.nodes[node_id]
        try:
            return future.result()
        except BrokenProcessPool as error:
            message = f"worker pool failed: {error}"
            self._mark_broken(message)
            return TaskOutcome(
                result=Result(errors=[message], incomplete=True),
                spawned_count=0,
                failed=True,
            )
        except Exception as error:
            return TaskOutcome(
                result=Result(
                    errors=[f"rule {node.rule_name} failed: {error}"],
                    incomplete=True,
                ),
                spawned_count=0,
                failed=True,
            )

    def _drain_done(self) -> None:
        while not self.pool_broken:
            try:
                node_id, wave, future = self.done_queue.get_nowait()
            except queue.Empty:
                return
            self.in_flight -= 1
            outcome = self._unpack_future(node_id, future)
            if outcome.fatal is not None:
                raise outcome.fatal
            if self.pool_broken:
                return
            if outcome.failed and outcome.spawned_count == 0:
                # Close the race where a worker wrote spawn IPC frames before
                # returning an outcome that failed to unpickle in the parent.
                self._drain_spawns()
                if self.pool_broken:
                    return
            self.state.record_outcome(node_id, wave, outcome)
            self._advance([node_id])

    def _drain_wake(self) -> None:
        while True:
            try:
                if not os.read(self.wake_r, 4096):
                    return
            except BlockingIOError, OSError:
                return

    def run(self, initial: list[tuple[Node, bytes]]) -> None:
        """Submit initial roots and pump IPC spawns and completions to finish."""
        for node, blob in initial:
            if self.pool_broken:
                return
            self.submit_task(node, blob)

        reader = self.spawn_queue._reader
        stalled_once = False
        while not self.pool_broken and self.state.has_unfinished_roots():
            self._drain_spawns()
            self._drain_done()
            if self.pool_broken or not self.state.has_unfinished_roots():
                break
            timeout = 0.1 if self.in_flight == 0 else 0.5
            wait_fds = [self.wake_r] if self._spawn_eof else [reader, self.wake_r]
            ready = mp_wait(wait_fds, timeout=timeout)
            if self.wake_r in ready:
                self._drain_wake()
            if reader in ready:
                self._drain_spawns()
            if self.in_flight == 0 and not ready:
                if stalled_once:
                    self._mark_broken("scheduler stalled with no active workers")
                    break
                stalled_once = True
            else:
                stalled_once = False


def _run_parallel(
    roots: dict[str, Task[Any]],
    scan: ScanContext,
    *,
    jobs: int | None = None,
) -> dict[str, Result]:
    """Run tasks on the global flexexecutor process pool."""
    root_names = list(roots)
    state = SchedulerState()
    initial, failed_ids = _serialize_roots(roots, state)
    if failed_ids:
        state.drain_ready(failed_ids)
    if not initial:
        return state.collect_results(root_names)

    try:
        pickle.dumps(scan)
    except Exception as error:
        raise ExecutionError(f"cannot serialize scan context: {error}") from error

    mp_ctx = (
        mp.get_context("forkserver") if sys.platform == "linux" else mp.get_context()
    )
    spawn_queue = mp_ctx.SimpleQueue()
    executor = _create_executor(mp_ctx, (scan, spawn_queue, list(sys.path)), jobs)
    coordinator = _ParallelCoordinator(executor, spawn_queue, state)
    try:
        coordinator.run(initial)
        if not coordinator.pool_broken:
            executor.shutdown(wait=True)
    except BaseException:
        _shutdown_workers(executor)
        raise
    else:
        if coordinator.pool_broken:
            _shutdown_workers(executor)
    finally:
        coordinator.close()
    return state.collect_results(root_names)


def run_tasks(
    roots: dict[str, Task[Any]],
    scan: ScanContext,
    *,
    jobs: int | None = None,
) -> dict[str, Result]:
    """Execute root tasks and all dynamically spawned descendants.

    Preserves ``roots`` declaration order in the returned mapping and orders
    child results passed to reducers by spawn order.
    """
    if jobs is not None and jobs < 1:
        raise ValueError("jobs must be at least 1")
    if not roots:
        return {}
    if _serial_requested() or jobs == 1:
        return _run_serial(roots, scan)
    return _run_parallel(roots, scan, jobs=jobs)

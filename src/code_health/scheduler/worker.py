"""Worker-process initialization and execution helpers for the scheduler."""

from __future__ import annotations

import pickle
import signal
import sys
from collections.abc import Callable
from typing import Any

from code_health.core.context import ScanContext
from code_health.core.errors import ConfigError, ExecutionError, GitError, UsageError
from code_health.core.models import Result
from code_health.rules.context import Context
from code_health.rules.task import Task
from code_health.scheduler.state import TaskOutcome

_WORKER_SCAN: ScanContext | None = None
_SPAWN_QUEUE: Any = None


def _handle_sigterm(_signum: int, _frame: object) -> None:
    """Convert SIGTERM in worker processes into KeyboardInterrupt for cleanup."""
    raise KeyboardInterrupt


def _ensure_sys_path(entries: list[str]) -> None:
    """Ensure parent import paths exist on ``sys.path`` inside workers."""
    existing = set(sys.path)
    for entry in reversed(entries):
        if entry not in existing:
            sys.path.insert(0, entry)
            existing.add(entry)


def init_worker(scan: ScanContext, spawn_queue: Any, sys_path: list[str]) -> None:
    """Initialize scan state, IPC spawn queue, import paths, and SIGTERM handler."""
    global _WORKER_SCAN, _SPAWN_QUEUE
    _ensure_sys_path(sys_path)
    _WORKER_SCAN = scan
    _SPAWN_QUEUE = spawn_queue
    signal.signal(signal.SIGTERM, _handle_sigterm)


class _WorkerDispatcher:
    """Serialize tasks synchronously and push spawn requests over IPC."""

    def __init__(self, node_id: int, wave: int) -> None:
        self._node_id = node_id
        self._wave = wave
        self.spawned_count = 0

    def __call__(self, tasks: tuple[Task[Any], ...]) -> None:
        if _SPAWN_QUEUE is None:
            raise ExecutionError("worker spawn queue is not initialized")
        # Pickle every task synchronously so serialization errors fail here
        # without poisoning the executor or partially incrementing spawned_count.
        blobs = tuple(pickle.dumps(task) for task in tasks)
        start_index = self.spawned_count
        try:
            _SPAWN_QUEUE.put((self._node_id, self._wave, start_index, blobs))
        except OSError as error:
            raise ExecutionError(
                f"failed to dispatch spawned tasks: {error}"
            ) from error
        self.spawned_count += len(blobs)


def validate_result(rule_name: str, value: object) -> Result:
    """Verify a task or reducer returned a ``Result`` with a valid reducer."""
    if not isinstance(value, Result):
        raise ExecutionError(
            f"rule {rule_name} returned {type(value).__name__}, expected Result"
        )
    if value.reducer is not None and not callable(value.reducer):
        raise ExecutionError(f"rule {rule_name} returned non-callable reducer")
    return value


def _failed_outcome(message: str, spawned_count: int) -> TaskOutcome:
    """Build an incomplete failure outcome carrying a single error message."""
    return TaskOutcome(
        result=Result(errors=[message], incomplete=True),
        spawned_count=spawned_count,
        failed=True,
    )


def _format_error(error: BaseException) -> str:
    """Format an exception or non-standard abort without losing exit code."""
    if isinstance(error, SystemExit):
        return f"exited unexpectedly (code={error.code!r})"
    if isinstance(error, Exception):
        return str(error)
    return f"aborted with {type(error).__name__}: {error}"


def _normalize_fatal(error: UsageError | ConfigError) -> UsageError | ConfigError:
    """Rebuild a fatal error as its public base class for safe IPC transport."""
    base = UsageError if isinstance(error, UsageError) else ConfigError
    return base(str(error))


def execute_callable(
    rule_name: str,
    action: Callable[[], object],
    spawned_count: Callable[[], int],
) -> TaskOutcome:
    """Run one task or reducer action, converting non-fatal errors to Results."""
    try:
        raw = action()
        result = validate_result(rule_name, raw)
        return TaskOutcome(result=result, spawned_count=spawned_count(), failed=False)
    except KeyboardInterrupt:
        raise
    except (UsageError, ConfigError) as error:
        return TaskOutcome(
            result=None,
            spawned_count=spawned_count(),
            failed=True,
            fatal=_normalize_fatal(error),
        )
    except (GitError, ExecutionError) as error:
        return _failed_outcome(str(error), spawned_count())
    except BaseException as error:
        prefix = "failed: " if isinstance(error, Exception) else ""
        return _failed_outcome(
            f"rule {rule_name} {prefix}{_format_error(error)}",
            spawned_count(),
        )


def _finalize_outcome(rule_name: str, outcome: TaskOutcome) -> TaskOutcome:
    """Verify ``outcome`` is picklable before flexexecutor sends it back."""
    try:
        pickle.dumps(outcome)
    except KeyboardInterrupt:
        raise
    except BaseException as error:
        message = f"failed to serialize result for {rule_name}: {_format_error(error)}"
        return _failed_outcome(message, outcome.spawned_count)
    return outcome


def run_task_worker(
    node_id: int, wave: int, rule_name: str, task_bytes: bytes
) -> TaskOutcome:
    """Unpickle and run one task inside a worker process."""
    if _WORKER_SCAN is None:
        raise RuntimeError("worker context is not initialized")
    dispatcher = _WorkerDispatcher(node_id, wave)
    ctx: Context[Any] = Context(_WORKER_SCAN, rule_name, dispatcher)

    def invoke() -> object:
        """Unpickle the task payload and execute its run method."""
        task = pickle.loads(task_bytes)
        return task.run(ctx)

    outcome = execute_callable(rule_name, invoke, lambda: dispatcher.spawned_count)
    return _finalize_outcome(rule_name, outcome)


def run_reducer_worker(
    node_id: int, wave: int, rule_name: str, payload_bytes: bytes
) -> TaskOutcome:
    """Unpickle and run one reducer wave inside a worker process."""
    if _WORKER_SCAN is None:
        raise RuntimeError("worker context is not initialized")
    dispatcher = _WorkerDispatcher(node_id, wave)
    ctx: Context[Any] = Context(_WORKER_SCAN, rule_name, dispatcher)

    def invoke() -> object:
        """Unpickle the reducer payload and invoke the reducer callback."""
        own, children = pickle.loads(payload_bytes)
        reducer = own.reducer
        if not callable(reducer):
            raise ExecutionError(f"rule {rule_name} reducer is not callable")
        return reducer(ctx, own, children)

    outcome = execute_callable(rule_name, invoke, lambda: dispatcher.spawned_count)
    return _finalize_outcome(rule_name, outcome)

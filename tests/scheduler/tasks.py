"""Top-level picklable tasks and reducers for multiprocessing scheduler tests."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_health.rules import Blocker, ConfigError, Context, Coverage, Result, Task


def _empty_reducer(ctx: Context[Any], own: Result, children: list[Result]) -> Result:
    del ctx, own, children
    return Result()


def _noop_reducer(ctx: Context[Any], own: Result, children: list[Result]) -> Result:
    del ctx
    return Result.merge([own, *children])


def _keep_own_reducer(ctx: Context[Any], own: Result, children: list[Result]) -> Result:
    del ctx, children
    return Result(
        blockers=list(own.blockers),
        notes=list(own.notes),
        errors=list(own.errors),
        data=own.data,
    )


def _order_reducer(ctx: Context[Any], own: Result, children: list[Result]) -> Result:
    del ctx
    values = [child.data for child in children]
    return Result(
        blockers=list(own.blockers),
        notes=list(own.notes),
        data=values,
    )


def _final_wave_reducer(
    ctx: Context[Any], own: Result, children: list[Result]
) -> Result:
    del ctx
    return Result(
        notes=[*own.notes, "wave2"],
        data={"wave1": own.data, "wave2": [c.data for c in children]},
    )


def _spawning_reducer(ctx: Context[Any], own: Result, children: list[Result]) -> Result:
    ctx.spawn(ValueTask("from-reducer-a"), ValueTask("from-reducer-b"))
    return Result(
        notes=[*own.notes, "wave1"],
        data=[c.data for c in children],
        reducer=_final_wave_reducer,
    )


def _non_spawning_chained_reducer(
    ctx: Context[Any], own: Result, children: list[Result]
) -> Result:
    del ctx
    return Result(
        notes=[*own.notes, "reduced-no-children"],
        data=[c.data for c in children],
        reducer=_non_spawning_chained_reducer,
    )


def _nested_reducer(ctx: Context[Any], own: Result, children: list[Result]) -> Result:
    del ctx
    merged = Result.merge([own, *children])
    merged.data = [own.data, *[c.data for c in children]]
    return merged


@dataclass(slots=True)
class ValueTask(Task[Any]):
    """Leaf task returning its value, current PID, and optional delay."""

    value: Any
    delay: float = 0.0
    note: str | None = None

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        if self.delay:
            time.sleep(self.delay)
        notes = [self.note] if self.note is not None else []
        return Result(
            notes=notes,
            coverage=Coverage(languages={"python": {"files": 1, "missing": 0}}),
            data=self.value,
        )


@dataclass(slots=True)
class PidTask(Task[Any]):
    """Leaf task returning the executing process ID."""

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        return Result(data=os.getpid())


@dataclass(slots=True)
class OverlapChildTask(Task[Any]):
    """Child task that signals a marker file so the blocking parent can finish."""

    marker: Path

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        self.marker.write_text(str(os.getpid()), encoding="utf-8")
        return Result(data="child-ran")


@dataclass(slots=True)
class OverlapParentTask(Task[Any]):
    """Parent that spawns a child and waits for it BEFORE returning from run()."""

    marker: Path
    timeout: float = 5.0

    def run(self, ctx: Context[Any]) -> Result:
        ctx.spawn(OverlapChildTask(self.marker))
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if self.marker.exists():
                child_pid = int(self.marker.read_text(encoding="utf-8").strip())
                return Result(
                    data={"parent_pid": os.getpid(), "child_pid": child_pid},
                    reducer=_keep_own_reducer,
                )
            time.sleep(0.01)
        return Result(
            errors=["child did not run while parent was still executing"],
            incomplete=True,
        )


@dataclass(slots=True)
class OrderParentTask(Task[Any]):
    """Spawns children with reversed finish times and collects them in spawn order."""

    count: int = 3

    def run(self, ctx: Context[Any]) -> Result:
        for index in range(self.count):
            delay = (self.count - index) * 0.05
            ctx.spawn(ValueTask(index, delay=delay))
        return Result(reducer=_order_reducer)


@dataclass(slots=True)
class NestedSpawnTask(Task[Any]):
    """Spawns a tree of nested tasks with reducers at every level."""

    depth: int
    label: str = "root"

    def run(self, ctx: Context[Any]) -> Result:
        if self.depth <= 0:
            return Result(data=self.label)
        ctx.spawn(
            NestedSpawnTask(self.depth - 1, f"{self.label}.0"),
            NestedSpawnTask(self.depth - 1, f"{self.label}.1"),
        )
        return Result(data=self.label, reducer=_nested_reducer)


@dataclass(slots=True)
class SpawningReducerRoot(Task[Any]):
    """Root task whose reducer spawns a second wave of tasks."""

    def run(self, ctx: Context[Any]) -> Result:
        ctx.spawn(ValueTask("wave0"))
        return Result(notes=["wave0"], reducer=_spawning_reducer)


@dataclass(slots=True)
class ZeroChildReducerTask(Task[Any]):
    """Spawns no children but still expects its reducer to run once."""

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        return Result(reducer=_non_spawning_chained_reducer)


@dataclass(slots=True)
class DeepChainTask(Task[Any]):
    """Linear spawn chain used to verify absence of recursion limits."""

    remaining: int

    def run(self, ctx: Context[Any]) -> Result:
        if self.remaining <= 0:
            return Result(blockers=[Blocker(rule="depth", message="leaf")])
        ctx.spawn(DeepChainTask(self.remaining - 1))
        return Result()


class UnpicklableTask(Task[Any]):
    """Task whose instance cannot be pickled."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        return Result(data="never")


@dataclass(slots=True)
class CatchUnpicklableSpawnTask(Task[Any]):
    """Verifies ctx.spawn raises synchronously and atomically on bad tasks."""

    def run(self, ctx: Context[Any]) -> Result:
        caught = False
        try:
            ctx.spawn(ValueTask("should-not-dispatch"), UnpicklableTask())
        except TypeError, AttributeError:
            caught = True
        ctx.spawn(ValueTask("after-caught"))
        return Result(
            notes=["caught"] if caught else ["not-caught"],
            reducer=_order_reducer,
        )


@dataclass(slots=True)
class UncaughtUnpicklableSpawnTask(Task[Any]):
    """Spawns an unpicklable task without catching the error."""

    def run(self, ctx: Context[Any]) -> Result:
        ctx.spawn(UnpicklableTask())
        return Result(data="unreachable")


@dataclass(slots=True)
class UnpicklableResultAfterSpawnTask(Task[Any]):
    """Spawns a valid child then returns an unpicklable Result payload."""

    def run(self, ctx: Context[Any]) -> Result:
        ctx.spawn(ValueTask("child-ok"))
        return Result(data=threading.Lock())


class FailOnSecondPickle:
    """Object that pickles once (worker->parent) and fails on re-pickle."""

    def __init__(self) -> None:
        self.count = 0

    def __getstate__(self) -> dict[str, int]:
        self.count += 1
        if self.count >= 2:
            raise TypeError("second pickle rejected")
        return {"count": self.count}


@dataclass(slots=True)
class RePickleFailRootTask(Task[Any]):
    """Triggers reducer-payload serialization failure on the coordinator."""

    def run(self, ctx: Context[Any]) -> Result:
        ctx.spawn(ValueTask("ok"))
        return Result(data=FailOnSecondPickle(), reducer=_order_reducer)


@dataclass(slots=True)
class SpawnThenRaiseTask(Task[Any]):
    """Spawns a valid child and then raises RuntimeError."""

    def run(self, ctx: Context[Any]) -> Result:
        ctx.spawn(ValueTask("child-before-boom", note="child-note"))
        raise RuntimeError("boom after spawn")


@dataclass(slots=True)
class RaiseConfigErrorTask(Task[Any]):
    """Raises ConfigError inside worker to test fatal error propagation."""

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        raise ConfigError("bad rule config")


@dataclass(slots=True)
class RaiseUnpicklableConfigErrorTask(Task[Any]):
    """Raises a local ConfigError subclass carrying an unpicklable attribute."""

    message: str = "unpicklable config fatal"

    def run(self, ctx: Context[Any]) -> Result:
        del ctx

        class LocalConfigError(ConfigError):
            def __init__(self, msg: str) -> None:
                super().__init__(msg)
                self.lock = threading.Lock()

        raise LocalConfigError(self.message)


@dataclass(slots=True)
class NonResultTask(Task[Any]):
    """Returns a non-Result value to verify output validation."""

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        return "not-a-result"  # type: ignore[return-value]


@dataclass(slots=True)
class NonCallableReducerTask(Task[Any]):
    """Returns a Result with a non-callable reducer."""

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        return Result(reducer="nope")  # type: ignore[arg-type]


@dataclass(slots=True)
class HardExitTask(Task[Any]):
    """Kills its own worker process abruptly."""

    delay: float = 0.05
    code: int = 9

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        time.sleep(self.delay)
        os._exit(self.code)


@dataclass(slots=True)
class SystemExitTask(Task[Any]):
    """Raises SystemExit inside a task run to verify controlled handling."""

    code: int | str | None = 0

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        raise SystemExit(self.code)


@dataclass(slots=True)
class RaiseKeyboardInterruptTask(Task[Any]):
    """Raises KeyboardInterrupt to verify interrupts are never swallowed."""

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        raise KeyboardInterrupt


@dataclass(slots=True)
class RaiseGeneratorExitTask(Task[Any]):
    """Raises GeneratorExit to verify non-Standard BaseException handling."""

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        raise GeneratorExit


class SystemExitOnPickle:
    """Payload whose __getstate__ raises SystemExit during result pickling."""

    def __getstate__(self) -> dict[str, int]:
        raise SystemExit(0)


@dataclass(slots=True)
class SystemExitPickleResultTask(Task[Any]):
    """Returns a Result payload that raises SystemExit when serialized."""

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        return Result(data=SystemExitOnPickle())


@dataclass(slots=True)
class RaiseRuntimeTask(Task[Any]):
    """Child task that raises RuntimeError with a recognizable message."""

    message: str = "child boom"

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        raise RuntimeError(self.message)


@dataclass(slots=True)
class SwallowChildFailureRootTask(Task[Any]):
    """Parent with an empty reducer spawning a failing child task."""

    child: Task[Any]

    def run(self, ctx: Context[Any]) -> Result:
        ctx.spawn(self.child)
        return Result(reducer=_empty_reducer)


@dataclass(slots=True)
class LargeBlobTask(Task[Any]):
    """Task carrying a large payload to exercise multi-chunk spawn framing."""

    payload: bytes

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        return Result(data=len(self.payload))


@dataclass(slots=True)
class LargeSpawnParentTask(Task[Any]):
    """Spawns a child task larger than typical Linux pipe buffer size."""

    size: int = 256 * 1024

    def run(self, ctx: Context[Any]) -> Result:
        ctx.spawn(LargeBlobTask(b"x" * self.size))
        return Result(reducer=_order_reducer)


@dataclass(slots=True)
class SlowSleepTask(Task[Any]):
    """Sleeps until interrupted or completed."""

    marker: Path | None = None
    seconds: float = 30.0

    def run(self, ctx: Context[Any]) -> Result:
        del ctx
        if self.marker is not None:
            self.marker.write_text(str(os.getpid()), encoding="utf-8")
        time.sleep(self.seconds)
        return Result(data="slept")

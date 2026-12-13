"""Check discovery and unified built-in/custom dispatch."""

from __future__ import annotations

import importlib
import os
import signal
import time
from pathlib import Path
from typing import cast

from flexexecutor import ProcessPoolExecutor
from fluentmap import map as parallel_map

from code_health.core.config import BUILTIN_CHECKS
from code_health.core.context import ScanContext
from code_health.core.errors import ConfigError, ExecutionError, GitError, UsageError
from code_health.core.models import CheckResult
from code_health.custom.runner import run_custom_check

Dimension = str

_WORKER_CONTEXT: ScanContext | None = None
_BUILTIN_INDEX = {name: index for index, name in enumerate(BUILTIN_CHECKS)}


def _discover() -> tuple[str, ...]:
    """Return installed built-in check names in canonical order."""
    root = Path(__file__).with_name("checks")
    found = {
        path.name.replace("_", "-")
        for path in root.iterdir()
        if path.is_dir()
        and not path.name.startswith("_")
        and (path / "__init__.py").is_file()
    }
    ordered = [name for name in BUILTIN_CHECKS if name in found]
    return tuple(ordered + sorted(found - set(ordered)))


DIMENSIONS = _discover()


def _handle_sigterm(_signum: int, _frame: object) -> None:
    """Convert SIGTERM in worker processes into KeyboardInterrupt for cleanup."""
    raise KeyboardInterrupt


def _init_worker(context: ScanContext) -> None:
    """Keep the scan context in each worker process."""
    global _WORKER_CONTEXT
    _WORKER_CONTEXT = context
    signal.signal(signal.SIGTERM, _handle_sigterm)


def _execute(dimension: Dimension, context: ScanContext) -> CheckResult:
    """Run one check, returning per-check errors instead of aborting siblings."""
    try:
        return run_dimension(dimension, context)
    except UsageError, ConfigError:
        raise
    except (GitError, ExecutionError) as error:
        return CheckResult(errors=[str(error)], incomplete=True)
    except Exception as error:
        return CheckResult(
            errors=[f"check {dimension} failed: {error}"], incomplete=True
        )


def _run_worker(dimension: Dimension) -> CheckResult:
    """Run one check inside a worker process."""
    if _WORKER_CONTEXT is None:
        raise RuntimeError("worker context is not initialized")
    return _execute(dimension, _WORKER_CONTEXT)


def is_dimension(value: str) -> bool:
    """Return whether value names an installed built-in check."""
    return value in DIMENSIONS


def order_selected(selected: tuple[str, ...]) -> tuple[str, ...]:
    """Order built-in checks by registration order, then custom checks by name."""
    return tuple(
        sorted(
            selected,
            key=lambda name: (
                (0, _BUILTIN_INDEX[name], "")
                if name in _BUILTIN_INDEX
                else (1, 0, name)
            ),
        )
    )


def run_dimension(dimension: Dimension, context: ScanContext) -> CheckResult:
    """Invoke one built-in or configured custom check by its command name."""
    if dimension in context.config.custom_checks:
        return run_custom_check(context, context.config.custom_checks[dimension])
    module_name = f"code_health.checks.{dimension.replace('-', '_')}"
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as error:
        if error.name == module_name:
            raise UsageError(f"unknown check {dimension}") from error
        raise
    invoke = getattr(module, "invoke", None)
    if not callable(invoke):
        raise ExecutionError(f"check {dimension} has no invoke entry")
    return cast(CheckResult, invoke(context))


def _serial_requested() -> bool:
    """Return whether the environment asks for serial execution."""
    value = os.environ.get("CODE_HEALTH_SERIAL", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _run_serial(
    context: ScanContext, selected: tuple[str, ...]
) -> dict[str, CheckResult]:
    """Run checks in order."""
    return {dimension: _execute(dimension, context) for dimension in selected}


def _shutdown_workers(executor: ProcessPoolExecutor) -> None:
    """Terminate active worker processes cleanly on interruption."""
    processes = list((getattr(executor, "_processes", None) or {}).values())
    for proc in processes:
        if proc.is_alive():
            proc.terminate()
    deadline = time.monotonic() + 1.0
    for proc in processes:
        remaining = max(0.0, deadline - time.monotonic())
        proc.join(timeout=remaining)
        if proc.is_alive():
            proc.kill()
            proc.join(timeout=0.5)
    executor.shutdown(wait=False, cancel_futures=True)


def _run_parallel(
    context: ScanContext, selected: tuple[str, ...], jobs: int | None = None
) -> dict[str, CheckResult]:
    """Run checks in worker processes while preserving selection order."""
    limit = jobs if jobs is not None else (os.process_cpu_count() or 1)
    max_workers = max(1, min(len(selected), limit))
    executor = ProcessPoolExecutor(
        max_workers=max_workers,
        initializer=_init_worker,
        initargs=(context,),
    )
    try:
        results = parallel_map(
            _run_worker,
            selected,
            executor=executor,
            num_prepare=len(selected),
            sort_by_completion=False,
        )
        ordered = dict(zip(selected, results))
    except BaseException:
        _shutdown_workers(executor)
        raise
    executor.shutdown(wait=True)
    return ordered


def run_dimensions(
    context: ScanContext,
    selected: tuple[str, ...],
    *,
    jobs: int | None = None,
) -> dict[str, CheckResult]:
    """Run checks in parallel unless serial execution or one job is requested."""
    ordered = order_selected(selected)
    if len(ordered) < 2 or _serial_requested() or jobs == 1:
        return _run_serial(context, ordered)
    return _run_parallel(context, ordered, jobs=jobs)

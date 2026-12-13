"""Check discovery and dispatch."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
from typing import cast

from flexexecutor import ProcessPoolExecutor
from fluentmap import map as parallel_map

from code_health.core.config import BUILTIN_CHECKS
from code_health.core.context import ScanContext
from code_health.core.errors import ConfigError, ExecutionError, GitError, UsageError
from code_health.core.models import CheckResult

Dimension = str

_WORKER_CONTEXT: ScanContext | None = None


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


def _init_worker(context: ScanContext) -> None:
    """Keep the scan context in each worker process."""
    global _WORKER_CONTEXT
    _WORKER_CONTEXT = context


def _execute(dimension: Dimension, context: ScanContext) -> CheckResult:
    """Run one check, propagating known errors and mapping crashes to ExecutionError."""
    try:
        return run_dimension(dimension, context)
    except UsageError, ConfigError, GitError, ExecutionError:
        raise
    except Exception as error:
        raise ExecutionError(f"check {dimension} failed: {error}") from error


def _run_worker(dimension: Dimension) -> CheckResult:
    """Run one check inside a worker process."""
    if _WORKER_CONTEXT is None:
        raise RuntimeError("worker context is not initialized")
    return _execute(dimension, _WORKER_CONTEXT)


def is_dimension(value: str) -> bool:
    """Return whether value names an installed built-in check."""
    return value in DIMENSIONS


def run_dimension(dimension: Dimension, context: ScanContext) -> CheckResult:
    """Import and invoke one built-in check by its command name."""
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


def _run_parallel(
    context: ScanContext, selected: tuple[str, ...], jobs: int | None = None
) -> dict[str, CheckResult]:
    """Run checks in worker processes while preserving selection order."""
    limit = jobs if jobs is not None else (os.process_cpu_count() or 1)
    max_workers = max(1, min(len(selected), limit))
    with ProcessPoolExecutor(
        max_workers=max_workers,
        initializer=_init_worker,
        initargs=(context,),
    ) as executor:
        results = parallel_map(
            _run_worker,
            selected,
            executor=executor,
            num_prepare=len(selected),
            sort_by_completion=False,
        )
        return dict(zip(selected, results))


def run_dimensions(
    context: ScanContext,
    selected: tuple[str, ...],
    *,
    jobs: int | None = None,
) -> dict[str, CheckResult]:
    """Run checks in parallel unless serial execution or one job is requested."""
    if len(selected) < 2 or _serial_requested() or jobs == 1:
        return _run_serial(context, selected)
    return _run_parallel(context, selected, jobs=jobs)

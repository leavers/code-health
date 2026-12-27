"""Base options, execution context, and task types for rule implementations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from code_health.core.context import ScanContext
    from code_health.core.models import Result


def _section_from(cfg: Any, name: str) -> Any:
    """Extract a rule's settings section from a Config layer."""
    if name in cfg.sections:
        return cfg.sections[name]
    raise KeyError(f"missing configuration section for rule {name!r}")


@dataclass(slots=True)
class Options:
    """Base configuration options common to every rule."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)


class Context[T]:
    """View of the scan and nonblocking task spawner for one rule."""

    def __init__(
        self,
        scan: ScanContext,
        name: str,
        dispatch: Callable[[tuple[Task[Any], ...]], None],
    ) -> None:
        """Bind a scan context, rule name, and task dispatch callback."""
        self._scan = scan
        self._name = name
        self._dispatch = dispatch

    @property
    def repo(self) -> Path:
        """Return the resolved repository root path."""
        return self._scan.repo

    @property
    def config(self) -> T:
        """Return the root-layer settings section for this rule."""
        return _section_from(self._scan.root_config, self._name)

    @property
    def merged_config(self) -> T:
        """Return settings merged across all layers for legacy global analysis."""
        return _section_from(self._scan.config, self._name)

    def config_for(self, path: str) -> T:
        """Return the settings section governing ``path``."""
        return self._scan.section_for(self._name, path)

    @property
    def layers(self) -> list[tuple[str, T]]:
        """Return configured ``(base, settings)`` layers root-first."""
        raw_layers = self._scan.config.layers or [("", self._scan.root_config)]
        return [(base, _section_from(cfg, self._name)) for base, cfg in raw_layers]

    def governing_base(self, path: str) -> str:
        """Return the base directory of the config layer governing ``path``."""
        return self._scan.governing_base(path)

    def files_for(self) -> list[str]:
        """Return sorted logical paths selected for the current rule."""
        return self._scan.files_for(self._name)

    def common_files(self) -> list[str]:
        """Return sorted logical paths selected under ``[common]``."""
        return self._scan.files_for("common")

    def unfiltered_paths(self) -> list[str]:
        """Return non-special file paths without common/rule excludes."""
        return self._scan.unfiltered_paths()

    def all_present_files(self) -> list[str]:
        """Return all non-broken entries including special paths."""
        return self._scan.all_present_files()

    def read_text(self, path: str) -> str:
        """Read UTF-8 text from a repository-relative path."""
        return self._scan.read_text(path)

    def spawn(self, *tasks: Task[Any]) -> None:
        """Queue child tasks to run concurrently without blocking."""
        if not tasks:
            return
        for task in tasks:
            if not isinstance(task, Task):
                raise TypeError(
                    f"spawn expects Task instances, got {type(task).__name__}"
                )
        self._dispatch(tasks)


class Task[T]:
    """Base class for rule tasks executed by the scheduler."""

    options_type: ClassVar[type[Any]] = Options

    def preflight(self, ctx: Context[T]) -> None:
        """Run optional pre-execution validation checks."""

    def run(self, ctx: Context[T]) -> Result:
        """Execute this task and return its Result."""
        raise NotImplementedError("Task subclasses must implement run(ctx)")

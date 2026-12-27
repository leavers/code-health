"""GTK/GObject component architecture and Blueprint rule entry point."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass

from code_health.rules import ConfigError, Context, Coverage, Result, Task

from code_health_rules.gtk_rules.config import Settings
from code_health_rules.gtk_rules.scan import (
    reduce_cross_file,
    scan_blueprints,
    scan_zig_batch,
    scoped_paths,
    ui_paths,
)
from code_health_rules.gtk_rules.types import BlpTemplate, ZigFileInfo
from code_health_rules.shared import batches

GTK_TOOLS = ("blueprint-compiler", "pkg-config")


@dataclass(frozen=True, slots=True)
class _ZigBatchTask(Task[Settings]):
    """Parse one batch of Zig files and return compact cross-file facts."""

    paths: tuple[str, ...]
    options_type = Settings

    def run(self, ctx: Context[Settings]) -> Result:
        """Analyze the assigned Zig batch."""
        return scan_zig_batch(ctx, self.paths)


@dataclass(frozen=True, slots=True)
class _BlueprintTask(Task[Settings]):
    """Compile Blueprint files and extract template metadata and lint findings."""

    paths: tuple[str, ...]
    options_type = Settings

    def run(self, ctx: Context[Settings]) -> Result:
        """Analyze all scoped Blueprint templates together."""
        return scan_blueprints(ctx, self.paths)


def _reduce_gtk_results(
    ctx: Context[Settings], own: Result, children: list[Result]
) -> Result:
    """Merge batch results and execute deterministic cross-file checks."""
    merged = Result.merge([own, *children])
    infos: list[ZigFileInfo] = []
    templates: list[BlpTemplate] = []
    for child in children:
        if not isinstance(child.data, tuple) or len(child.data) != 2:
            continue
        kind, payload = child.data
        if kind == "zig":
            infos.extend(payload)
        elif kind == "blueprint":
            templates.extend(payload)
    cross = reduce_cross_file(ctx.merged_config, infos, templates)
    final = Result.merge([merged, cross])
    if final.coverage is None:
        final.coverage = Coverage()
    return final


class Rule(Task[Settings]):
    """Inspect GTK/GObject architecture rules and Blueprint templates."""

    options_type = Settings

    def preflight(self, ctx: Context[Settings]) -> None:
        """Verify external tools and capabilities required by gtk-rules."""
        missing = [tool for tool in GTK_TOOLS if shutil.which(tool) is None]
        if missing:
            joined = ", ".join(missing)
            raise ConfigError(f"gtk-rules requires missing tool(s): {joined}")
        has_lint = bool(ctx.merged_config.lint_rules) or any(
            cfg.lint_rules for _base, cfg in ctx.layers
        )
        if has_lint:
            compiler = shutil.which("blueprint-compiler")
            assert compiler is not None
            proc = subprocess.run(
                [compiler, "lint", "--help"],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                raise ConfigError(
                    "blueprint-compiler does not support 'lint'; "
                    "upgrade to 0.20 or later"
                )

    def run(self, ctx: Context[Settings]) -> Result:
        """Spawn parallel Zig and Blueprint analysis tasks and reduce findings."""
        zig_paths = scoped_paths(ctx)
        blp_paths = ui_paths(ctx)
        notes = [] if zig_paths else ["includes matched no Zig files"]

        tasks: list[Task[Settings]] = [
            _ZigBatchTask(paths=batch) for batch in batches(zig_paths)
        ]
        if blp_paths:
            tasks.append(_BlueprintTask(paths=tuple(blp_paths)))

        if not tasks:
            return Result(notes=notes, coverage=Coverage())

        ctx.spawn(*tasks)
        return Result(notes=notes, reducer=_reduce_gtk_results)

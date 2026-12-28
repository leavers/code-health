"""Detect dependency cycles between sibling files and directories."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import cache

from code_health.rules import Context, Coverage, Result, Task

from code_health_rules.shared.metrics import language_of

from .config import Settings
from .graph import FileEdge, build_graphs
from .languages import python, typescript, zig
from .report import report_cycles

_LANGUAGES = {
    "python": {"python"},
    "zig": {"zig"},
    "typescript": {"ts", "tsx", "js"},
}


def _reduce_results(
    ctx: Context[Settings], own: Result, children: list[Result]
) -> Result:
    """Order cycles across languages using the same key as the final report."""
    del ctx
    merged = Result.merge([own, *children])
    merged.blockers = merged.sorted_blockers()
    return merged


def _allowed_cycles(layers: dict[str, Settings], lang: str) -> set[frozenset[str]]:
    """Only apply each layer's exemptions within its own subtree."""
    return {
        frozenset(entry)
        for base, cfg in layers.items()
        for entry in (*cfg.allow_cycles, *getattr(cfg, lang).allow_cycles)
        if not base or all(node.startswith(base + "/") for node in entry)
    }


@dataclass(slots=True)
class _LanguageTask(Task[Settings]):
    """Resolve imports and analyze sibling cycles for one language."""

    options_type = Settings
    lang: str
    paths: tuple[str, ...]

    def _edges(
        self, ctx: Context[Settings], layers: dict[str, Settings]
    ) -> Iterator[FileEdge]:
        """Parse each selected file once using its governing configuration."""
        known = set(self.paths) & set(ctx.all_present_files())
        if self.lang == "zig":
            yield from zig.import_edges(
                ctx.repo,
                known,
                ctx.read_text,
                lambda path: layers[ctx.governing_base(path)].zig.include_zig_tests,
            )
            return

        init_dirs = (
            python._python_init_dirs(ctx.repo, self.paths)
            if self.lang == "python"
            else set()
        )

        @cache
        def resolver(base: str) -> Callable[[str, str], list[tuple[str, int]]]:
            """Share import roots and lookup tables across files in a layer."""
            cfg = layers[base]
            if self.lang == "python":
                roots = python.import_roots(ctx.repo, cfg.python.import_roots)
                py = python.PythonResolver(known, init_dirs, roots)
                return lambda source, text: python.resolved_imports(source, text, py)
            ts = typescript.make_resolver(ctx.repo, known, cfg.typescript.tsconfig)
            return lambda source, text: typescript.resolved_imports(source, text, ts)

        for source in self.paths:
            resolve = resolver(ctx.governing_base(source))
            for target, line in resolve(source, ctx.read_text(source)):
                yield FileEdge(source, target, line)

    def run(self, ctx: Context[Settings]) -> Result:
        """Report sibling cycles and retain separate TS, TSX and JS coverage."""
        layers = dict(ctx.layers or [("", ctx.config)])
        graphs = build_graphs(self._edges(ctx, layers))
        result = report_cycles(self.lang, graphs, _allowed_cycles(layers, self.lang))
        coverage = Coverage()
        for path in self.paths:
            language = language_of(path)
            bucket = coverage.languages.setdefault(language, {"files": 0, "missing": 0})
            bucket["files"] += 1
        result.coverage = coverage
        return result


class Rule(Task[Settings]):
    """Entry point for dependency cycle checks."""

    options_type = Settings

    def run(self, ctx: Context[Settings]) -> Result:
        """Spawn per-language tasks for all selected supported source files."""
        selected = ctx.files_for()
        tasks: list[_LanguageTask] = []
        for lang, match in _LANGUAGES.items():
            paths = tuple(path for path in selected if language_of(path) in match)
            if paths:
                tasks.append(_LanguageTask(lang=lang, paths=paths))
        if not tasks:
            return Result(coverage=Coverage())
        ctx.spawn(*tasks)
        return Result(reducer=_reduce_results)


__all__ = ["Rule"]

"""Import-direction cycle checks for supported source languages."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from code_health.rules import Context, Coverage, Result, Task

from code_health_rules.shared.metrics import language_of

from .config import Settings
from .cycles import LANG_MATCH, language_cycles, sort_dedup_blockers


def _reduce_results(ctx: Context[Any], own: Result, children: list[Result]) -> Result:
    """Merge own and child results while deduplicating and ordering cycles."""
    del ctx
    merged = Result.merge([own, *children])
    merged.blockers = sort_dedup_blockers(merged.blockers)
    return merged


@dataclass(slots=True)
class _LanguageTask(Task[Settings]):
    """Analyze file and package cycles for one language."""

    options_type = Settings
    lang: str
    paths: tuple[str, ...]

    def run(self, ctx: Context[Settings]) -> Result:
        """Compute file and package cycles for the same selected files."""
        result = language_cycles(ctx, self.lang, self.paths)
        coverage = Coverage()
        for path in self.paths:
            language = language_of(path)
            bucket = coverage.languages.setdefault(language, {"files": 0, "missing": 0})
            bucket["files"] += 1
        result.coverage = coverage
        return result


class Rule(Task[Settings]):
    """Entry-point task for file-level and package-level import cycle checks."""

    options_type = Settings

    def run(self, ctx: Context[Settings]) -> Result:
        """Spawn per-language tasks for all selected supported source files."""
        selected = sorted(ctx.files_for())
        tasks: list[_LanguageTask] = []
        for pkg_lang, match in LANG_MATCH.items():
            paths = tuple(path for path in selected if language_of(path) in match)
            if paths:
                tasks.append(_LanguageTask(lang=pkg_lang, paths=paths))
        if not tasks:
            return Result(coverage=Coverage())
        ctx.spawn(*tasks)
        return Result(reducer=_reduce_results)


__all__ = ["Rule"]

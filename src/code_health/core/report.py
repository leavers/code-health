"""Unified report construction, rendering, and exit-code mapping."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from code_health.core.models import Blocker, CheckResult

CHECK_DESCRIPTIONS: dict[str, str] = {
    "readability": "function, file, complexity, and nesting thresholds",
    "parameter-sanity": "unnecessary optional or unused internal parameters",
    "comment-coverage": "docstrings and inline comments on public code",
    "duplication": "repeated blocks across source files",
    "directory-structure": "file counts and singleton directories",
    "document-quality": "README length and broken Markdown links",
    "dependency-direction": (
        "file import cycles and optional per-language package cross-reference cycles"
    ),
    "gtk-rules": "GTK/GObject and Blueprint widget rules",
}

ReportStatus = Literal["clean", "failed", "incomplete"]


@dataclass(slots=True)
class Report:
    """Complete output of one code-health invocation."""

    command: str
    repo: str
    status: ReportStatus
    checks: dict[str, CheckResult]
    errors: list[str] = field(default_factory=list)
    version: int = 1
    tool: str = "code-health"

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-compatible dictionary."""
        coverage = {
            name: result.coverage.to_dict()
            for name, result in self.checks.items()
            if result.coverage is not None
        }
        payload: dict[str, object] = {
            "version": self.version,
            "tool": self.tool,
            "command": self.command,
            "repo": self.repo,
            "status": self.status,
            "blockers": {
                name: [item.to_dict() for item in result.sorted_blockers()]
                for name, result in self.checks.items()
            },
            "errors": list(self.errors),
        }
        if coverage:
            payload["coverage"] = coverage
        return payload

    def to_json(self) -> str:
        """Serialize with two-space indentation."""
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n"


def _format_location(blocker: Blocker) -> str:
    """Format optional path, line, column, and unit for human output."""
    if blocker.path is None:
        return f" {blocker.unit}" if blocker.unit else ""
    location = blocker.path
    if blocker.line is not None:
        location = f"{location}:{blocker.line}"
        if blocker.column is not None:
            location = f"{location}:{blocker.column}"
    if blocker.unit:
        return f" {location} {blocker.unit}"
    return f" {location}"


def _is_visible(result: CheckResult) -> bool:
    """Return whether a check has blockers, errors, or incomplete coverage."""
    missing = result.coverage is not None and bool(result.coverage.missing)
    return bool(
        result.blockers or result.errors or result.notes or result.incomplete or missing
    )


def render_human(report: Report) -> str:
    """Render blockers and errors for humans; clean runs produce no output."""
    visible = [
        (name, result) for name, result in report.checks.items() if _is_visible(result)
    ]
    if not visible and not report.errors:
        return ""
    lines = [f"code-health {report.command}", f"repository: {report.repo}", ""]
    for error in report.errors:
        lines.append(f"error: {error}")
    if report.errors and visible:
        lines.append("")
    for name, result in visible:
        description = CHECK_DESCRIPTIONS.get(name, "custom check")
        lines.append(f"{name} — {description}")
        for blocker in result.sorted_blockers():
            loc = _format_location(blocker)
            lines.append(f"  [blocker] {blocker.rule}{loc}: {blocker.message}")
        for error in result.errors:
            lines.append(f"  error: {error}")
        for note in result.notes:
            lines.append(f"  note: {note}")
        if result.coverage and result.coverage.missing:
            lines.append(
                "  incomplete parse coverage: " + ", ".join(result.coverage.missing)
            )
        lines.append("")
    total = sum(len(result.blockers) for result in report.checks.values())
    if total:
        lines.append(f"summary: {total} blocker(s)")
    return "\n".join(lines).rstrip("\n") + "\n"


def build_report(
    command: str,
    repo: str | Path,
    checks: dict[str, CheckResult],
    extra_errors: list[str] | None = None,
) -> Report:
    """Build the serializable report for an invocation."""
    all_errors = list(extra_errors or [])
    incomplete = bool(all_errors)
    for name, result in checks.items():
        if result.incomplete or result.errors:
            incomplete = True
        if result.coverage is not None and result.coverage.missing:
            incomplete = True
        for err in result.errors:
            all_errors.append(f"{name}: {err}")

    if incomplete:
        status: ReportStatus = "incomplete"
    elif any(result.blockers for result in checks.values()):
        status = "failed"
    else:
        status = "clean"

    return Report(
        command=command,
        repo=str(repo),
        status=status,
        checks=checks,
        errors=all_errors,
    )


def exit_code(report: Report) -> int:
    """Map a report status to the documented exit code."""
    if report.status == "incomplete":
        return 4
    if report.status == "failed":
        return 1
    return 0

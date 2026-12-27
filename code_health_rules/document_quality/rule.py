"""Markdown documentation size and broken-link checks."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote

from code_health.rules import Blocker, Context, Result, Task, normalize_segments

from code_health_rules.document_quality.config import Settings

_TOKEN = re.compile(r"\s+|[A-Za-z0-9'’_-]+|[^\sA-Za-z0-9'’_-]")
_LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")
_FENCE = re.compile(r"```.*?```|~~~.*?~~~", re.S)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_SCHEME_OR_ANCHOR = re.compile(r"^[a-z][a-z0-9+.-]*:|#", re.IGNORECASE)


def _is_cjk(character: str) -> bool:
    """Return whether one character is CJK or a Japanese/Korean script."""
    code = ord(character)
    return (
        0x3040 <= code <= 0x30FF
        or 0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xAC00 <= code <= 0xD7AF
        or 0xF900 <= code <= 0xFAFF
    )


def readme_units(content: str) -> int:
    """Count one unit per Latin word or symbol, half per CJK character."""
    count = 0.0
    for token in _TOKEN.findall(content):
        if token.isspace():
            continue
        if len(token) == 1 and _is_cjk(token):
            count += 0.5
        else:
            count += 1
    return round(count)


def _strip_preserving_lines(content: str) -> str:
    """Blank out fenced and inline code while preserving newline positions."""

    def mask(match: re.Match[str]) -> str:
        """Replace non-newline characters with spaces."""
        return re.sub(r"[^\n]", " ", match.group(0))

    without_fences = _FENCE.sub(mask, content)
    return _INLINE_CODE.sub(mask, without_fences)


def _relative_href(path: str, href: str) -> tuple[str | None, bool]:
    """Resolve a relative Markdown link and flag paths that escape the root."""
    if not href or _SCHEME_OR_ANCHOR.match(href):
        return None, False
    if re.search(r"[{}<>$]|\.\.\.", href):
        return None, False
    clean = href.split("#")[0]
    if not clean:
        return None, False
    try:
        decoded = unquote(clean)
    except ValueError:
        decoded = clean
    if decoded.startswith("/"):
        base = decoded[1:]
    else:
        parent = path.split("/")[:-1]
        base = "/".join([*parent, decoded])

    depth = 0
    for segment in base.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            depth -= 1
            if depth < 0:
                return base, True
        else:
            depth += 1
    return normalize_segments(base), False


def _target_exists(repo: Path, resolved: str) -> bool:
    """Return whether a normalized relative target exists inside the repository."""
    if not resolved:
        return True
    candidate = repo / resolved
    try:
        return candidate.exists()
    except OSError:
        return False


def broken_links(path: str, content: str, repo: Path) -> list[tuple[int, str]]:
    """Return ``(line, href)`` pairs for Markdown links whose targets are missing."""
    broken: list[tuple[int, str]] = []
    seen: set[str] = set()
    text = _strip_preserving_lines(content)
    for match in _LINK.finditer(text):
        href = match.group(1).strip().split()[0]
        resolved, escaped = _relative_href(path, href)
        if resolved is None or resolved.startswith(".agents/local/"):
            continue
        key = f"escape:{href}" if escaped else resolved
        if key in seen:
            continue
        seen.add(key)
        if escaped or not _target_exists(repo, resolved):
            line = text[: match.start()].count("\n") + 1
            broken.append((line, href))
    return broken


def _readme_blockers(path: str, content: str, max_units: int) -> list[Blocker]:
    """Return a blocker when a README exceeds the configured unit budget."""
    if not re.search(r"(^|/)README\.md$", path):
        return []
    units = readme_units(content)
    if units <= max_units:
        return []
    return [
        Blocker(
            rule="doc-length",
            message=f"{units} units (limit {max_units})",
            path=path,
            value=units,
            limit=max_units,
        )
    ]


class Rule(Task[Settings]):
    """Check Markdown links and README length across selected documents."""

    options_type = Settings

    def run(self, ctx: Context[Settings]) -> Result:
        """Inspect all selected Markdown files in a single task."""
        blockers: list[Blocker] = []
        for path in ctx.files_for():
            if not path.endswith(".md"):
                continue
            limit = ctx.config_for(path).max_readme_units
            content = ctx.read_text(path)
            for line, href in broken_links(path, content, ctx.repo):
                blockers.append(
                    Blocker(
                        rule="broken-link",
                        message=f"{path} -> {href}",
                        path=path,
                        line=line,
                    )
                )
            blockers.extend(_readme_blockers(path, content, limit))
        return Result(blockers=blockers)


__all__ = ["Rule", "broken_links", "readme_units"]

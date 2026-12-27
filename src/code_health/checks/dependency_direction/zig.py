"""Zig package cross-reference cycle detection."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from code_health.core.config import ZigPackageCycleLimits
from code_health.core.models import Blocker

from .cycles import (
    GraphParts,
    PackageCycleQuery,
    package_cycle_blockers,
    package_dir,
    rel_join,
)

ADD_MODULE_RE = re.compile(r'addModule\(\s*"([^"]+)"')
ROOT_SOURCE_RE = re.compile(
    r"root_source_file\s*=\s*"
    r'(?:b?\.path\(\s*"([^"]+)"\s*\)|\.\{\s*\.cwd_relative\s*=\s*"([^"]+)")'
)
ZIG_IMPORT_RE = re.compile(r'@import\(\s*"([^"]+)"\s*\)')
MODULE_WINDOW_CHARS = 400
MAX_PAIR_EXAMPLES = 3


@dataclass(slots=True, frozen=True)
class _ZigContext:
    """Shared lookup tables for resolving Zig package imports."""

    known: set[str]
    module_map: dict[str, str]
    include_tests: bool


def _blank_range(out: list[str], start: int, end: int) -> None:
    """Replace non-newline characters in out[start:end] with spaces."""
    for pos in range(start, end):
        if out[pos] != "\n":
            out[pos] = " "


def _comment_end(content: str, idx: int) -> int | None:
    """Return exclusive end index of a comment starting at idx, else None."""
    pair = content[idx : idx + 2]
    if pair in ("//", "\\\\"):
        return _skip_to_line_end(content, idx)
    if pair == "/*":
        close = content.find("*/", idx + 2)
        return len(content) if close == -1 else close + 2
    return None


def _mask_zig_comments(content: str) -> str:
    """Blank ``//`` and ``/* */`` comments while preserving string literals."""
    out = list(content)
    length = len(content)
    idx = 0
    while idx < length:
        ch = content[idx]
        if ch in ('"', "'"):
            idx = _skip_quoted(content, idx, ch)
            continue
        end = _comment_end(content, idx) if ch in ("/", "\\") else None
        if end is not None:
            _blank_range(out, idx, end)
            idx = end
            continue
        idx += 1
    return "".join(out)


def _parse_build_zig_modules(root: Path) -> dict[str, str]:
    """Extract custom module name to normalized root source file mappings."""
    build_zig = root / "build.zig"
    root_resolved = root.resolve()
    try:
        if not build_zig.is_file() or not build_zig.resolve().is_relative_to(
            root_resolved
        ):
            return {}
    except OSError:
        return {}
    try:
        raw = build_zig.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    content = _mask_zig_comments(raw)
    matches = list(ADD_MODULE_RE.finditer(content))
    modules: dict[str, str] = {}
    for index, match in enumerate(matches):
        next_start = (
            matches[index + 1].start() if index + 1 < len(matches) else len(content)
        )
        end = _module_window_end(content, match.end(), next_start)
        source_match = ROOT_SOURCE_RE.search(content, match.end(), end)
        if source_match is None:
            continue
        raw_path = source_match.group(1) or source_match.group(2)
        normalized = posixpath.normpath(raw_path.replace("\\", "/"))
        modules[match.group(1)] = normalized
    return modules


def _module_window_end(content: str, start: int, next_start: int) -> int:
    """Bound the text window searched for one addModule root_source_file."""
    end = min(len(content), start + MODULE_WINDOW_CHARS, next_start)
    semicolon = content.find(";", start, end)
    return semicolon if semicolon != -1 else end


def _skip_quoted(content: str, idx: int, quote: str) -> int:
    """Return index immediately after a single- or double-quoted Zig literal."""
    length = len(content)
    idx += 1
    while idx < length:
        ch = content[idx]
        if ch == "\\":
            idx += 2
            continue
        if ch == quote:
            return idx + 1
        idx += 1
    return length


def _skip_to_line_end(content: str, idx: int) -> int:
    """Return index immediately after the current physical line."""
    newline = content.find("\n", idx)
    return len(content) if newline == -1 else newline + 1


def _skip_zig_token(content: str, idx: int) -> int:
    """Return the end index if a Zig comment or string/char literal starts at idx."""
    ch = content[idx]
    if ch in ('"', "'"):
        return _skip_quoted(content, idx, ch)
    if idx + 1 >= len(content):
        return idx
    if ch == content[idx + 1] and ch in ("/", "\\"):
        return _skip_to_line_end(content, idx)
    return idx


def _find_block_end(content: str, open_idx: int) -> int:
    """Return exclusive end index of the brace block starting at open_idx."""
    length = len(content)
    depth = 1
    idx = open_idx + 1
    while idx < length and depth > 0:
        next_idx = _skip_zig_token(content, idx)
        if next_idx > idx:
            idx = next_idx
            continue
        ch = content[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        idx += 1
    return idx


def _blank_keeping_newlines(segment: str) -> str:
    """Replace non-newline characters in a stripped test block with spaces."""
    return "".join("\n" if ch == "\n" else " " for ch in segment)


def _skip_ws_and_comments(content: str, pos: int) -> int:
    """Advance past whitespace, line comments, and block comments."""
    length = len(content)
    while pos < length:
        if content[pos].isspace():
            pos += 1
            continue
        if content.startswith("//", pos):
            pos = _skip_to_line_end(content, pos)
            continue
        if content.startswith("/*", pos):
            end = content.find("*/", pos + 2)
            pos = length if end == -1 else end + 2
            continue
        break
    return pos


def _match_test_open_brace(content: str, idx: int) -> int | None:
    """Return index of `{` for a `test ... {` keyword at idx, skipping comments."""
    length = len(content)
    pos = _skip_ws_and_comments(content, idx + 4)
    if pos < length and content[pos] == '"':
        pos = _skip_quoted(content, pos, '"')
        pos = _skip_ws_and_comments(content, pos)
    elif pos < length and (content[pos].isalpha() or content[pos] == "_"):
        pos += 1
        while pos < length and (content[pos].isalnum() or content[pos] == "_"):
            pos += 1
        pos = _skip_ws_and_comments(content, pos)
    return pos if pos < length and content[pos] == "{" else None


def _strip_test_blocks(content: str) -> str:
    """Blank out Zig test blocks while preserving offsets and line numbers."""
    parts: list[str] = []
    length = len(content)
    cursor = 0
    idx = 0
    while idx < length:
        next_idx = _skip_zig_token(content, idx)
        if next_idx > idx:
            idx = next_idx
            continue
        after = content[idx + 4] if idx + 4 < length else ""
        open_idx = (
            _match_test_open_brace(content, idx)
            if content.startswith("test", idx)
            and (
                idx == 0 or not (content[idx - 1].isalnum() or content[idx - 1] in "_.")
            )
            and not (after.isalnum() or after in "_.")
            else None
        )
        if open_idx is None:
            idx += 1
            continue
        end = _find_block_end(content, open_idx)
        parts.append(content[cursor:idx])
        parts.append(_blank_keeping_newlines(content[idx:end]))
        cursor = end
        idx = end
    if not parts:
        return content
    parts.append(content[cursor:])
    return "".join(parts)


def _resolve_zig_path(source: str, specifier: str, known: set[str]) -> str | None:
    """Resolve a Zig import path against the file directory or its ancestors."""
    directory = posixpath.dirname(source)
    if specifier.startswith("."):
        candidate = rel_join(directory, specifier)
        return candidate if candidate in known else None
    while True:
        candidate = rel_join(directory, specifier)
        if candidate in known:
            return candidate
        if not directory:
            return None
        directory = posixpath.dirname(directory)


def _resolve_specifier(source: str, specifier: str, context: _ZigContext) -> str | None:
    """Resolve one @import specifier via relative paths or build.zig modules."""
    if specifier.endswith(".zig"):
        return _resolve_zig_path(source, specifier, context.known)
    mapped = context.module_map.get(specifier)
    if mapped is not None:
        return mapped if mapped in context.known else None
    return _resolve_zig_path(source, specifier, context.known)


def _extract_zig_imports(content: str) -> list[str]:
    """Extract @import specifiers while skipping comments and string literals."""
    imports: list[str] = []
    length = len(content)
    idx = 0
    while idx < length:
        if content[idx] == "@":
            match = ZIG_IMPORT_RE.match(content, idx)
            if match is not None:
                imports.append(match.group(1))
                idx = match.end()
                continue
        next_idx = _skip_zig_token(content, idx)
        idx = next_idx if next_idx > idx else idx + 1
    return imports


def _file_targets(source: str, content: str, context: _ZigContext) -> list[str]:
    """Extract resolved target files imported by one Zig source file."""
    scanned = content if context.include_tests else _strip_test_blocks(content)
    targets: list[str] = []
    for specifier in _extract_zig_imports(scanned):
        target = _resolve_specifier(source, specifier, context)
        if target is not None:
            targets.append(target)
    return targets


def _record_edge(
    pair: tuple[str, str],
    pkg_adj: dict[str, set[str]],
    pair_examples: dict[tuple[str, str], list[tuple[str, str]]],
) -> None:
    """Record one cross-package file dependency and keep sample file pairs."""
    src_file, dst_file = pair
    src_pkg = package_dir(src_file, is_python=False, py_init_dirs=set())
    dst_pkg = package_dir(dst_file, is_python=False, py_init_dirs=set())
    if src_pkg == dst_pkg:
        return
    edge = (src_pkg, dst_pkg)
    pkg_adj.setdefault(src_pkg, set()).add(dst_pkg)
    examples = pair_examples.setdefault(edge, [])
    if pair not in examples and len(examples) < MAX_PAIR_EXAMPLES:
        examples.append(pair)


def _build_package_graph(
    files: list[str],
    read_text: Callable[[str], str],
    context: _ZigContext,
) -> tuple[
    dict[str, set[str]],
    dict[str, list[str]],
    dict[tuple[str, str], list[tuple[str, str]]],
]:
    """Build package adjacency, package file lists, and representative pairs."""
    pkg_files: dict[str, list[str]] = {}
    pkg_adj: dict[str, set[str]] = {}
    pair_examples: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for src_file in sorted(files):
        pkg = package_dir(src_file, is_python=False, py_init_dirs=set())
        pkg_files.setdefault(pkg, []).append(src_file)
        for dst_file in _file_targets(src_file, read_text(src_file), context):
            _record_edge((src_file, dst_file), pkg_adj, pair_examples)
    return pkg_adj, pkg_files, pair_examples


def _make_builder(context: _ZigContext) -> Callable:
    """Return a graph builder closure bound to a Zig context."""

    def graph_builder(files: list[str], read_text: Callable[[str], str]) -> GraphParts:
        """Build Zig package adjacency, file map, and sample pairs."""
        return _build_package_graph(files, read_text, context)

    return graph_builder


def find_package_cycles(
    query: PackageCycleQuery,
) -> list[Blocker]:
    """Find Zig package-level cross-reference cycles."""
    limits = query.limits
    assert isinstance(limits, ZigPackageCycleLimits)
    context = _ZigContext(
        known=set(query.files),
        module_map=_parse_build_zig_modules(query.root),
        include_tests=limits.include_zig_tests,
    )
    return package_cycle_blockers("zig-package-cycle", query, _make_builder(context))


__all__ = ["find_package_cycles"]

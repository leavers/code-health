"""Gitignore reachability overapproximation for directory traversal pruning."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import TypedDict

from pathspec import PathSpec
from pathspec.patterns.gitignore.base import _GitIgnoreBasePattern


class _SegPattern(TypedDict):
    """One segment's compiled glob regex and its source text."""

    regex: re.Pattern[str] | None
    source: str
    is_double_star: bool


@lru_cache(maxsize=1024)
def _pattern_parts(pattern: str) -> tuple[tuple[_SegPattern, ...] | None, bool]:
    """Return `(segments_or_none_for_override, is_dir_pattern)` for gitignore `pattern`.

    Mirrors `GitIgnoreBasicPattern`: `"/"` is special-cased to match everything;
    a non-dir pattern ending in a bare `*` segment matches `sub/x/` or `sub/x`
    but NOT descendants of that directory (`/?$` suffix), while any other
    non-`**` tail matches descendants too (`(?:/|$)` or appended `**`).
    """
    raw = pattern if pattern.endswith("\\ ") else pattern.rstrip()
    is_dir_pattern = raw.endswith("/") and not raw.endswith("\\/")
    if raw == "/":
        is_dir_pattern = False
    raw_segs = raw.split("/")
    if raw_segs and raw_segs[0] == "":
        del raw_segs[0]
    elif len(raw_segs) == 1 or (len(raw_segs) == 2 and not raw_segs[1]):
        if raw_segs[0] != "**":
            raw_segs.insert(0, "**")
    if not raw_segs:
        raise ValueError("empty pattern")
    trailing_slash = raw_segs[-1] == ""
    if trailing_slash:
        raw_segs[-1] = "**"
    segs_raw: list[str] = []
    for seg in raw_segs:
        if seg == "**" and segs_raw and segs_raw[-1] == "**":
            continue
        segs_raw.append(seg)

    # pathspec single-segment overrides: `**`, `*`, `*/`, `**/` match broadly.
    if segs_raw in (["**"], ["**", "*"], ["**", "*", "**"]):
        return None, is_dir_pattern

    segs = tuple(
        {"regex": None, "source": "**", "is_double_star": True}
        if seg == "**"
        else _compile_segment(seg)
        for seg in segs_raw
    )
    bare_star_tail = (
        not is_dir_pattern
        and segs[-1]["source"] == "*"
        and not segs[-1]["is_double_star"]
    )
    if not is_dir_pattern and not bare_star_tail and not segs[-1]["is_double_star"]:
        extra: _SegPattern = {
            "regex": None,
            "source": "**",
            "is_double_star": True,
        }
        segs = (*segs, extra)
    return segs, is_dir_pattern


def _compile_segment(seg: str) -> _SegPattern:
    """Compile one non-`**` gitignore segment using pathspec's segment logic."""
    try:
        src_re = _GitIgnoreBasePattern._translate_segment_glob(seg, "literal")
        compiled = re.compile(f"^(?:{src_re})$")
    except ValueError, re.error:
        # Conservative fallback: match any segment (never false-prune).
        return {"regex": None, "source": seg, "is_double_star": False}
    return {"regex": compiled, "source": seg, "is_double_star": False}


def pattern_reaches_dir(pattern: str, rel: str, base: str = "") -> bool:
    """Return whether gitignore `pattern` can match a file inside `rel`.

    `pattern` belongs to config layer `base` (repo-relative directory; `""` is root);
    `rel` is a repo-relative directory being considered for pruning (`base` must
    already be converted if non-empty; callers pass layer-relative `sub` and `""`).
    Only descendants strictly inside `rel` (at least one more path segment) count,
    so trailing `sub/a/*` does not reach below `sub/a/<matched-name>`.
    """
    if not pattern:
        return False
    try:
        segs_opt, _is_dir = _pattern_parts(pattern)
    except ValueError:
        return True
    sub = _layer_sub(rel, base)
    if sub is None:
        return True
    if segs_opt is None:
        return True
    segs = list(segs_opt)
    parts = sub.split("/") if sub else []
    states = _step_all(segs, parts)
    return _can_match_descendant(states, len(segs))


def _can_match_descendant(states: set[int], segs_len: int) -> bool:
    """Whether NFA has any non-terminal position left after consuming `rel`."""
    # Any surviving non-terminal position (`i < n`, including a `**` self-loop)
    # can advance through remaining segments with a suitable child filename.
    return any(i < segs_len for i in states)


def _layer_sub(rel: str, base: str) -> str | None:
    """Return `rel` relative to `base` (`""` if equal), or None if outside."""
    if not base:
        return rel
    if rel == base:
        return ""
    if rel.startswith(f"{base}/"):
        return rel[len(base) + 1 :]
    return None


def spec_reaches_sub(spec: PathSpec, sub_rel: str) -> bool:
    """Return whether `spec` (include or exclude patterns) reaches inside `sub_rel`.

    Ordered approximation: a positive (`include=True`) pattern that can reach any
    descendant of `sub_rel` marks reachable; a negated (`include=False`) pattern
    clears it only when that rule covers the ENTIRE `sub_rel` subtree (otherwise
    unmentioned descendants remain reachable).
    """
    matched = False
    for pat in spec.patterns:
        if pat.include is True and pat.pattern:
            if pattern_reaches_dir(pat.pattern, sub_rel):
                matched = True
        elif pat.include is False and pat.pattern and pat.regex is not None:
            if _negated_covers_subtree(pat.pattern[1:], pat.regex, sub_rel):
                matched = False
    return matched


def _negated_covers_subtree(raw: str, regex: re.Pattern[str], sub_rel: str) -> bool:
    """Whether `!` target matches `sub_rel` and all descendants beneath it."""
    try:
        segs_opt, _is_dir = _pattern_parts(raw)
    except ValueError:
        return False
    if not (regex.match(sub_rel) or regex.match(f"{sub_rel}/")):
        return False
    if segs_opt is None:
        # Overrides are regex `.` or `/`; both match every descendant of a dir.
        return True
    # Only patterns whose compiled tail is `**` match every possible descendant.
    return segs_opt[-1]["is_double_star"]


def chain_has_positive_includes(
    chain: tuple[tuple[str, PathSpec | None], ...],
) -> bool:
    """Return whether an include chain declares at least one positive pattern."""
    return any(
        spec is not None and any(pat.include is True for pat in spec.patterns)
        for _base, spec in chain
    )


def chain_reaches_dir(chain: tuple[tuple[str, PathSpec | None], ...], rel: str) -> bool:
    """Return whether an include chain can match some descendant of `rel`."""
    for base, spec in chain:
        if spec is None:
            continue
        sub = _layer_sub(rel, base)
        if sub is not None and spec_reaches_sub(spec, sub):
            return True
    return False


def negated_spec_reaches(spec: PathSpec, sub_rel: str) -> bool:
    """Return whether a `!` rule in `spec` can reach inside layer-relative `sub_rel`.

    Only `include is False` patterns count; strip exactly one leading `!`.
    """
    for pat in spec.patterns:
        if pat.include is not False or not pat.pattern:
            continue
        if pattern_reaches_dir(pat.pattern[1:], sub_rel):
            return True
    return False


def _seg_matches(seg_pat: _SegPattern, seg: str) -> bool:
    """Match one non-slash path segment against compiled segment pattern."""
    if seg_pat["is_double_star"]:
        return True
    compiled = seg_pat["regex"]
    return True if compiled is None else bool(compiled.match(seg))


def _eps(segs: list[_SegPattern], states: set[int]) -> set[int]:
    """Expand epsilon transitions through skippable `**` positions."""
    result = set(states)
    stack = list(states)
    while stack:
        i = stack.pop()
        if i < len(segs) and segs[i]["is_double_star"] and (i + 1) not in result:
            result.add(i + 1)
            stack.append(i + 1)
    return result


def _step(segs: list[_SegPattern], states: set[int], seg: str) -> set[int]:
    """Advance NFA states by consuming one path segment `seg`."""
    nxt: set[int] = set()
    for i in states:
        if i >= len(segs):
            continue
        if segs[i]["is_double_star"]:
            nxt.update((i, i + 1))
        elif _seg_matches(segs[i], seg):
            nxt.add(i + 1)
    return _eps(segs, nxt)


def _step_all(segs: list[_SegPattern], parts: list[str]) -> set[int]:
    """Advance NFA states across directory segments `parts`."""
    states = _eps(segs, {0})
    for seg in parts:
        states = _step(segs, states, seg)
        if not states:
            break
    return states

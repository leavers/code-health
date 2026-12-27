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
def _pattern_parts(pattern: str) -> tuple[_SegPattern, ...] | None:
    """Return segments (None for broad overrides like `/`) of gitignore `pattern`.

    Mirrors `GitIgnoreBasicPattern`: a non-dir pattern ending in a bare `*` segment
    matches `sub/x/` or `sub/x` but NOT descendants (`/?$` suffix), while any other
    non-`**` tail matches descendants too (`(?:/|$)` or appended `**`). Segments
    with character classes (`[...]`) may match `/` in pathspec (e.g. `[^x]`), so
    they are treated conservatively as `**`.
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
    if raw_segs[-1] == "":
        raw_segs[-1] = "**"
    segs_raw: list[str] = []
    for seg in raw_segs:
        if seg == "**" and segs_raw and segs_raw[-1] == "**":
            continue
        segs_raw.append(seg)

    # pathspec single-segment overrides: `**`, `*`, `*/`, `**/` match broadly.
    if segs_raw in (["**"], ["**", "*"], ["**", "*", "**"]):
        return None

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
    return segs


def _compile_segment(seg: str) -> _SegPattern:
    """Compile one non-`**` gitignore segment using pathspec's segment logic."""
    try:
        src_re = _GitIgnoreBasePattern._translate_segment_glob(seg, "literal")
        compiled = re.compile(f"^(?:{src_re})$")
    except ValueError, re.error:
        # Conservative fallback: match any segment (never false-prune).
        return {"regex": None, "source": seg, "is_double_star": True}
    return {"regex": compiled, "source": seg, "is_double_star": False}


def pattern_reaches_dir(pattern: str, sub_rel: str) -> bool:
    """Return whether gitignore `pattern` can match a file strictly inside `sub_rel`.

    `sub_rel` is relative to the pattern's config layer (`""` means inside that layer).
    """
    if not pattern:
        return False
    if not sub_rel:
        return True
    try:
        segs_opt = _pattern_parts(pattern)
    except ValueError:
        return True
    if segs_opt is None:
        return True
    segs = list(segs_opt)
    parts = sub_rel.split("/")
    states = _step_all(segs, parts)
    return any(i < len(segs) for i in states) or _charclass_prefix_reaches(
        pattern, segs_opt, sub_rel
    )


def _charclass_prefix_reaches(
    pattern: str, segs_opt: tuple[_SegPattern, ...], sub_rel: str
) -> bool:
    """Conservative fallback when `[^x]` segments can consume `/` across segments."""
    if "[" not in pattern:
        return False
    leading: list[str] = []
    for seg in segs_opt:
        if seg["is_double_star"] or "[" in seg["source"]:
            break
        leading.append(seg["source"])
    if not leading:
        return False
    prefix = "/".join(leading)
    return sub_rel == prefix or sub_rel.startswith(f"{prefix}/")


def _layer_sub(rel: str, base: str) -> str | None:
    """Return `rel` relative to `base` (`""` if equal), or None if outside."""
    if not base:
        return rel
    if rel == base:
        return ""
    if rel.startswith(f"{base}/"):
        return rel[len(base) + 1 :]
    return None


def pattern_covers_subtree(pattern: str, regex: re.Pattern[str], sub_rel: str) -> bool:
    """Whether `pattern` matches every descendant file strictly inside `sub_rel`."""
    if "[" in pattern:
        # `[^x]`-style classes can consume `/` at the boundary only for some children.
        return False
    try:
        segs_opt = _pattern_parts(pattern)
    except ValueError:
        return False
    # Probe a representative child to reject patterns that only match `sub_rel/`.
    probe = f"{sub_rel}/__child_probe__" if sub_rel else "__child_probe__"
    if segs_opt is None:
        return bool(regex.search(probe))
    return segs_opt[-1]["is_double_star"] and bool(regex.search(probe))


def spec_reaches_sub(spec: PathSpec, sub_rel: str, matched: bool = False) -> bool:
    """Return whether `spec` can match some file strictly inside `sub_rel`.

    Folds positive (`include=True`) and negated (`include=False`) rules in order.
    Positives are tracked by their normalized pathspec regex so a later negation
    with the exact same regex (e.g. `*.py` then `!**/*.py`) cancels them exactly,
    while partial `!` rules only clear reachability when proven to cover the whole
    subtree. Carrying `matched` in lets callers compose across config layers.
    """
    pos_regexes: set[str] = set()
    local = False
    for pat in spec.patterns:
        if pat.regex is None or pat.include is None or not pat.pattern:
            continue
        if pat.include is True:
            if pattern_reaches_dir(pat.pattern, sub_rel):
                local = True
                pos_regexes.add(pat.regex.pattern)
        else:
            body = pat.pattern[1:]
            if pattern_covers_subtree(body, pat.regex, sub_rel):
                local = False
                matched = False
            elif (
                local
                and pat.regex.pattern in pos_regexes
                and pos_regexes == {pat.regex.pattern}
            ):
                # Same regex as the only positive(s) so far: exact cancellation.
                local = False
    return matched or local


def chain_has_positive_includes(
    chain: tuple[tuple[str, PathSpec | None], ...],
) -> bool:
    """Return whether an include chain declares at least one positive pattern."""
    return any(
        spec is not None and any(pat.include is True for pat in spec.patterns)
        for _base, spec in chain
    )


def chain_reaches_dir(chain: tuple[tuple[str, PathSpec | None], ...], rel: str) -> bool:
    """Return whether an include chain (root-to-leaf layers) matches inside `rel`."""
    matched = False
    for base, spec in chain:
        if spec is None:
            continue
        sub = _layer_sub(rel, base)
        if sub is not None:
            matched = spec_reaches_sub(spec, sub, matched)
    return matched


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


def exclude_spec_covers_subtree(
    spec: PathSpec, sub_rel: str, excluded: bool = False
) -> bool:
    """Whether exclude chain reaching `sub_rel` excludes EVERY descendant of `sub_rel`.

    Positive patterns matching the whole subtree establish exclusion; any negated
    rule reaching inside `sub_rel` conservatively un-proves whole-subtree exclusion.
    Pass `excluded=True` to carry exclusion in from an outer config layer.
    """
    local = False
    for pat in spec.patterns:
        if pat.regex is None or pat.include is None or not pat.pattern:
            continue
        if pat.include is True:
            if pattern_covers_subtree(pat.pattern, pat.regex, sub_rel):
                local = True
        elif pattern_reaches_dir(pat.pattern[1:], sub_rel):
            local = False
            excluded = False
    return excluded or local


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

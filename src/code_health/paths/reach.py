"""Gitignore reachability overapproximation for directory traversal pruning."""

from __future__ import annotations

import re
from typing import TypedDict

from pathspec import PathSpec
from pathspec.patterns.gitignore.base import _GitIgnoreBasePattern


class _SegPattern(TypedDict):
    """One segment's compiled glob regex and its original source text."""

    regex: re.Pattern[str] | None
    source: str
    is_double_star: bool


def pattern_reaches_dir(pattern: str, rel: str, base: str) -> bool:
    """Conservatively return whether gitignore `pattern` can match a file inside `rel`.

    `pattern` belongs to config layer `base` (repo-relative directory; "" is root);
    `rel` is a repo-relative directory being considered for pruning. Never returns
    False for a pattern that can match a descendant of `rel`.
    """
    if not pattern or pattern == "/":
        return False
    raw = pattern if pattern.endswith("\\ ") else pattern.rstrip()
    is_dir_pattern = raw.endswith("/") and not raw.endswith("\\/")
    try:
        segs = _compile_pattern(raw, is_dir_pattern)
    except ValueError:
        return True
    if segs is None:
        # Override patterns (`**`, `*`, `*/`, `**/`) match broadly; never prune on them.
        return True

    sub = _layer_sub(rel, base)
    if sub is None:
        # `rel` is strictly above `base`: patterns match paths relative to `base`,
        # so bridge segments between `rel` and `base` are outside pattern space;
        # it suffices that `pattern` can match anything inside `base`.
        states = _eps(segs, {0})
    else:
        states = _step_all(segs, sub.split("/") if sub else [])
    return _states_can_match_tail(segs, states)


def negated_spec_reaches(spec: PathSpec, sub_rel: str) -> bool:
    """Return whether a `!` rule in `spec` can reach inside layer-relative `sub_rel`.

    `sub_rel` is already relative to `spec`'s config directory (`""` means the whole
    config layer subtree). Only `include is False` patterns count (never `!` treated
    as positive includes); strip exactly one leading `!`.
    """
    for pat in spec.patterns:
        if pat.include is not False or not pat.pattern:
            continue
        if pattern_reaches_dir(pat.pattern[1:], sub_rel, ""):
            return True
    return False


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
        if sub is None:
            continue
        if _spec_reaches_sub(spec, sub):
            return True
    return False


def _layer_sub(rel: str, base: str) -> str | None:
    """Return `rel` relative to `base`, or None if `rel` is above `base`."""
    if not base:
        return rel
    if rel == base:
        return ""
    if rel.startswith(f"{base}/"):
        return rel[len(base) + 1 :]
    # `rel` is above `base` (e.g. pruning root `alias` while layer `sub` exists):
    # files under `base` are never inside `rel` unless `rel` is an ancestor of `base`.
    return None


def _spec_reaches_sub(spec: PathSpec, sub_rel: str) -> bool:
    """Return whether `spec` has a positive pattern reaching inside `sub_rel`.

    `sub_rel` is relative to the layer (`""` means all of the layer subtree).
    """
    for pat in spec.patterns:
        if pat.include is not True or not pat.pattern:
            continue
        if pattern_reaches_dir(pat.pattern, sub_rel, ""):
            return True
    return False


def _split_raw_segments(pattern: str) -> tuple[list[str], bool]:
    """Normalize gitignore `pattern` into raw segment strings like pathspec."""
    raw_segs = pattern.split("/")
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
    return segs_raw, trailing_slash


def _compile_segment(seg: str) -> _SegPattern:
    """Compile one non-`**` gitignore segment using pathspec's own segment logic."""
    if seg == "*":
        src_re = "[^/]+"
    else:
        try:
            src_re = _GitIgnoreBasePattern._translate_segment_glob(seg, "raise")
        except ValueError:
            # Invalid bracket range or trailing escape: pathspec discards the pattern
            # (regex None); conservatively match any segment (never false-prune).
            return {"regex": None, "source": seg, "is_double_star": False}
    try:
        compiled = re.compile(f"^(?:{src_re})$")
    except re.error:
        compiled = None
    return {"regex": compiled, "source": seg, "is_double_star": False}


def _compile_pattern(pattern: str, is_dir_pattern: bool) -> list[_SegPattern] | None:
    """Compile gitignore `pattern` into per-segment matchers and `**` transitions."""
    segs_raw, _trailing_slash = _split_raw_segments(pattern)
    if segs_raw in (["**"], ["**", "*"]) or segs_raw == ["**", "*", "**"]:
        return None

    out = [
        {"regex": None, "source": "**", "is_double_star": True}
        if seg == "**"
        else _compile_segment(seg)
        for seg in segs_raw
    ]
    if not is_dir_pattern and not out[-1]["is_double_star"]:
        # Trailing non-`**` segment has `(?:(?P<ps_d>/)|$)` suffix in pathspec:
        # matching a prefix directory or a file matches, so descendants match too.
        out.append({"regex": None, "source": "**", "is_double_star": True})
    return out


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


def _forward_positions(segs: list[_SegPattern], states: set[int]) -> set[int]:
    """Return NFA positions reachable from `states` via epsilon and wildcard steps."""
    reachable = set(states) | {
        i + 1 for i in states if 0 <= i < len(segs) and segs[i]["is_double_star"]
    }
    # Full epsilon-closure over `**` transitions plus self-loops:
    n = len(segs)
    queue = list(reachable)
    while queue:
        i = queue.pop()
        if i >= n:
            continue
        nxt = (i, i + 1) if segs[i]["is_double_star"] else (i + 1,)
        for pos in nxt:
            if pos not in reachable:
                reachable.add(pos)
                queue.append(pos)
    return reachable


def _states_can_match_tail(segs: list[_SegPattern], states: set[int]) -> bool:
    """Check conservatively whether `states` can still reach a full match."""
    if not states:
        return False
    can_finish = _finishable_positions(segs)
    reachable = _forward_positions(segs, states)
    return bool(reachable & can_finish)


def _finishable_positions(segs: list[_SegPattern]) -> set[int]:
    """Return NFA positions that can reach a complete match with some suffix."""
    n = len(segs)
    can_finish: set[int] = {n}
    changed = True
    while changed:
        changed = False
        for i in range(n - 1, -1, -1):
            if i in can_finish:
                continue
            if segs[i]["is_double_star"] and (i + 1) in can_finish:
                can_finish.add(i)
                changed = True
            elif (i + 1) in can_finish and _seg_has_witness(segs[i]):
                can_finish.add(i)
                changed = True
    return can_finish


def _seg_has_witness(seg_pat: _SegPattern) -> bool:
    """Return whether a non-`**` segment has a non-slash string witness."""
    if seg_pat["regex"] is None:
        return True
    src = seg_pat["source"]
    i, n = 0, len(src)
    while i < n:
        if src[i] == "\\" and i + 1 < n:
            i += 2
            continue
        if src[i] == "[":
            end = _bracket_end(src, i + 1)
            if end is None:
                i += 1
                continue
            if not _bracket_has_non_slash(src[i + 1 : end]):
                return False
            i = end + 1
            continue
        i += 1
    return True


def _bracket_end(src: str, start: int) -> int | None:
    """Return index of closing `]` (exclusive of nothing) per pathspec rules."""
    j = start
    n = len(src)
    if j < n and src[j] in "!^":
        j += 1
    if j < n and src[j] == "]":
        j += 1
    while j < n and src[j] != "]":
        j += 1
    return j if j < n else None


def _bracket_has_non_slash(body: str) -> bool:
    """Return whether a bracket body can match a character other than `/`."""
    negated = bool(body) and body[0] in "!^"
    rest = body[1:] if negated else body
    # Exclude pure `[!/]` / `[^/]` (matches nothing outside slash in gitignore? Actually
    # pathspec escapes / inside bracket or leaves it; be conservative for negated).
    if negated:
        return rest != "/"
    # Positive class: can it match any non-slash char (single literals or ranges)?
    idx = 0
    while idx < len(rest):
        ch = rest[idx]
        if idx + 2 < len(rest) and rest[idx + 1] == "-":
            if ch != "/" or rest[idx + 2] != "/":
                return True
            idx += 3
            continue
        if ch != "/":
            return True
        idx += 1
    return False

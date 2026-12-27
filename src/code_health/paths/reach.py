"""Gitignore reachability overapproximation for directory traversal pruning."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import TypedDict

from pathspec import PathSpec
from pathspec.patterns.gitignore.base import _GitIgnoreBasePattern


class _SegPattern(TypedDict):
    """One segment's compiled glob regex, source text, and slash-eating flags."""

    regex: re.Pattern[str] | None
    source: str
    is_double_star: bool
    is_globstar: bool
    # True only when this segment's pathspec regex can consume `/` (a negated
    # character class like `[^x]` where `/` itself is not negated).
    eats_slash: bool


_GLOBSTAR_SEG: _SegPattern = {
    "regex": None,
    "source": "**",
    "is_double_star": True,
    "is_globstar": True,
    "eats_slash": True,
}


@lru_cache(maxsize=1024)
def _pattern_parts(pattern: str) -> tuple[_SegPattern, ...] | None:
    """Return segments (None for broad overrides like `/`) of gitignore `pattern`.

    Mirrors `GitIgnoreBasicPattern`: a non-dir pattern ending in a bare `*` segment
    matches `sub/x/` or `sub/x` but NOT descendants (`/?$` suffix), while any other
    non-`**` tail matches descendants too (`(?:/|$)` or appended `**`). Segments
    whose compiled segment glob can match `/` (negated char class like `[!x]`)
    are marked `eats_slash` so reachability can conservatively cross segments.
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
        _GLOBSTAR_SEG if seg == "**" else _compile_segment(seg) for seg in segs_raw
    )
    bare_star_tail = (
        not is_dir_pattern
        and segs[-1]["source"] == "*"
        and not segs[-1]["is_double_star"]
    )
    if not is_dir_pattern and not bare_star_tail and not segs[-1]["is_double_star"]:
        segs = (*segs, _GLOBSTAR_SEG)
    return segs


def _compile_segment(seg: str) -> _SegPattern:
    """Compile one non-`**` gitignore segment using pathspec's segment logic."""
    try:
        src_re = _GitIgnoreBasePattern._translate_segment_glob(seg, "literal")
        compiled = re.compile(f"^(?:{src_re})$")
        # In pathspec, negated character classes (`[^...]`) exclude only listed
        # chars — unless `/` itself is listed, they can match `/` and span segments.
        neg_classes = re.findall(r"\[\^([^\]]*)\]", src_re)
        eats_slash = any("/" not in chars for chars in neg_classes)
    except ValueError, re.error:
        # Conservative fallback: match any segment (never false-prune).
        return {
            "regex": None,
            "source": seg,
            "is_double_star": True,
            "is_globstar": False,
            "eats_slash": True,
        }
    return {
        "regex": compiled,
        "source": seg,
        "is_double_star": False,
        "is_globstar": False,
        "eats_slash": eats_slash,
    }


def _tail_reaches(tail: list[_SegPattern], rem: list[str]) -> bool:
    """Whether remaining pattern `tail` can match directory tail `rem`."""
    if not tail:
        return True
    if any(i < len(tail) for i in _step_all(tail, rem)):
        return True
    return len(rem) > 1 and any(i < len(tail) for i in _step_all(tail, rem[1:]))


def _head_states_for_cut(
    head: list[_SegPattern], parts: list[str], cut: int
) -> tuple[int, set[int]]:
    """Advance `head` segments through `parts[cut:]`, returning `(m, states)`."""
    states = _eps(head, {0})
    m = cut
    while m < len(parts) and states:
        nxt = _step(head, states, parts[m])
        if not nxt:
            break
        states = nxt
        m += 1
    return m, states


def _can_reach_after_slash_class(
    segs: list[_SegPattern], parts: list[str], first_eat: int, last_eat: int
) -> bool:
    """Conservative reachability when negated `[^...]` segments can consume `/`.

    Tries both boundary-aligned suffix matching and partial segment-boundary
    continuation (a slash-eating segment ending mid-way through `parts[m]`),
    so it over-approximates and never false-prunes.
    """
    for cut in range(len(parts)):
        if any(i < len(segs) for i in _step_all(segs, parts[cut:])):
            return True
    head = segs[: last_eat + 1]
    for cut in range(len(parts)):
        m, states = _head_states_for_cut(head, parts, cut)
        for i in states:
            if first_eat <= i <= last_eat and _tail_reaches(segs[i + 1 :], parts[m:]):
                return True
    return False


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
    non_globstar_eats = [
        i for i, s in enumerate(segs) if s["eats_slash"] and not s["is_globstar"]
    ]
    if non_globstar_eats:
        return _can_reach_after_slash_class(
            segs, parts, non_globstar_eats[0], max(non_globstar_eats)
        )
    states = _step_all(segs, parts)
    return any(i < len(segs) for i in states)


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
    """Whether `pattern` matches EVERY descendant file strictly inside `sub_rel`.

    Requires an explicit subtree pattern (`dir/` or `dir/**` — never a synthetic
    appended `**` on a file glob like `_*` or `sub/a/*_*` which only matches a
    subset of child names). Checks regex on the directory prefix `sub_rel + "/"`
    (via `search`) so `**/` unanchored `/` and `dir/` `^dir/` forms match.
    """
    if "[" in pattern or not pattern:
        return False
    if not (pattern.endswith("/") or pattern.endswith("/**") or pattern in ("*", "**")):
        return False
    if not (regex.search(f"{sub_rel}/") if sub_rel else regex.search("x/")):
        return False
    # Also ensure regex matches an arbitrary nested child (`sub_rel/a/b.py`), not
    # just one level (`sub/a/*` cannot because its suffix is `/?$`).
    sample = f"{sub_rel}/a/b.py" if sub_rel else "a/b.py"
    return bool(regex.search(sample))


def _apply_spec_reach(
    spec: PathSpec, sub_rel: str, live: set[str], inherited: bool
) -> bool:
    """Apply `spec` rules to live positive regexes `live` and incoming `inherited`.

    Returns `(inherited, subtree_cleared)`. `inherited` (an incoming match flag
    from outer config layers whose exact positive regexes were not tracked) is
    cleared only by a negated pattern proven to cover the whole subtree; exact
    regex negations still remove matching entries from `live`.
    """
    for pat in spec.patterns:
        if pat.regex is None or pat.include is None or not pat.pattern:
            continue
        key = pat.regex.pattern
        if pat.include is True:
            if pattern_reaches_dir(pat.pattern, sub_rel):
                live.add(key)
        else:
            body = pat.pattern[1:]
            if pattern_covers_subtree(body, pat.regex, sub_rel):
                live.clear()
                inherited = False
            else:
                live.discard(key)
    return inherited


def spec_reaches_sub(spec: PathSpec, sub_rel: str, matched: bool = False) -> bool:
    """Return whether `spec` can match some file strictly inside `sub_rel`.

    Folds positive (`include=True`) and negated (`include=False`) rules in order.
    Positives are tracked by their normalized pathspec regex so a later negation
    with the exact same regex (e.g. `*.py` then `!**/*.py`) cancels them exactly,
    while partial `!` rules only clear reachability when proven to cover the whole
    subtree. Carrying `matched` in lets callers compose across config layers.
    """
    live: set[str] = set()
    inherited = _apply_spec_reach(spec, sub_rel, live, matched)
    return inherited or bool(live)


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
    live: set[str] = set()
    inherited = False
    for base, spec in chain:
        if spec is None:
            continue
        sub = _layer_sub(rel, base)
        if sub is None:
            continue
        inherited = _apply_spec_reach(spec, sub, live, inherited)
    return inherited or bool(live)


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

    Positive patterns establish whole-subtree exclusion only via
    `pattern_covers_subtree` (`dir/` or `dir/**` shapes). Any negated rule reaching
    inside `sub_rel` clears `excluded` (re-inclusion overrides outer excludes in
    `_match_chain`). Pass `excluded=True` to carry exclusion from outer layers.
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

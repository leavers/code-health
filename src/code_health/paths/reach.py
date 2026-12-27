"""Gitignore include reachability for directory-level traversal pruning."""

from __future__ import annotations

import fnmatch

from pathspec import PathSpec


def pattern_reaches_dir(pattern: str, rel: str, base: str) -> bool:
    """Conservatively return whether gitignore `pattern` can match a file inside `rel`.

    `pattern` belongs to config layer `base` (repo-relative directory; "" is root);
    `rel` is a repo-relative directory being considered for pruning. Never returns
    False for a pattern that can match a descendant of `rel`.
    """
    segs = _normalize_segments(pattern)
    if not segs:
        return False
    if base and not (rel == base or rel.startswith(f"{base}/")):
        # Directory `rel` lies above `base`: files inside `base` first pass through
        # the path from `rel` to `base`.
        if rel and not base.startswith(f"{rel}/"):
            return False
        bridge = base[len(rel) + 1 :] if rel else base
        states = _step_all(segs, bridge.split("/"))
    else:
        sub = rel[len(base) + 1 :] if base and rel != base else ("" if base else rel)
        states = _step_all(segs, sub.split("/") if sub else [])
    return _tail_can_match(segs, states)


def chain_reaches_dir(chain: tuple[tuple[str, PathSpec | None], ...], rel: str) -> bool:
    """Return whether a layered include chain can match some descendant of `rel`."""
    for base, spec in chain:
        if spec is None or not _spec_has_positive(spec):
            continue
        if _spec_reaches_dir(spec, rel, base):
            return True
    return False


def _negated_spec_reaches(spec: PathSpec, rel: str, base: str) -> bool:
    """Return whether `spec` has a `!` rule reaching inside `rel`."""
    return any(
        pat.include is False
        and bool(pat.pattern)
        and pattern_reaches_dir(pat.pattern.lstrip("!"), rel, base)
        for pat in spec.patterns
    )


def negated_exclude_reaches_dir(
    chain: tuple[tuple[str, PathSpec | None], ...], rel: str
) -> bool:
    """Return whether a `!` rule in an exclude chain could re-include under `rel`."""
    return any(
        spec is not None and _negated_spec_reaches(spec, rel, base)
        for base, spec in chain
    )


def chain_has_positive_includes(
    chain: tuple[tuple[str, PathSpec | None], ...],
) -> bool:
    """Return whether an include chain declares at least one positive pattern."""
    return any(spec is not None and _spec_has_positive(spec) for _base, spec in chain)


def _spec_reaches_dir(spec: PathSpec, rel: str, base: str) -> bool:
    """Return whether `spec` contains a positive pattern reaching inside `rel`."""
    for pat in spec.patterns:
        if not pat.pattern:
            continue
        cleaned = pat.pattern.lstrip("!")
        if pattern_reaches_dir(cleaned, rel, base):
            return True
    return False


def _spec_has_positive(spec: PathSpec) -> bool:
    """Return whether `spec` has at least one non-negated pattern."""
    return any(p.include is True for p in spec.patterns)


def _normalize_segments(pattern: str) -> list[str]:
    """Normalize gitignore `pattern` into segments (`**` = multi-segment wildcard)."""
    stripped = pattern.rstrip()
    if not stripped or stripped == "/":
        return []
    raw = stripped.split("/")
    is_dir = raw[-1] == ""
    if raw[0] == "":
        raw = raw[1:]
    elif len(raw) == 1 or (len(raw) == 2 and raw[1] == ""):
        if raw[0] != "**":
            raw.insert(0, "**")
    if is_dir and raw:
        raw[-1] = "**"
    segs: list[str] = []
    for seg in raw:
        if not seg or (seg == "**" and segs and segs[-1] == "**"):
            continue
        segs.append(seg)
    return segs


def _eps(segs: list[str], states: set[int]) -> set[int]:
    """Expand epsilon transitions through skippable `**` positions."""
    result = set(states)
    stack = list(states)
    while stack:
        i = stack.pop()
        # Leading `**` (index 0) and middle `**` can skip zero segments; a trailing
        # `**` requires at least one following segment (regex ends with `/`).
        if (
            i < len(segs)
            and segs[i] == "**"
            and (i == 0 or i < len(segs) - 1)
            and i + 1 not in result
        ):
            result.add(i + 1)
            stack.append(i + 1)
    return result


def _step(segs: list[str], states: set[int], seg: str) -> set[int]:
    """Advance NFA states by consuming one path segment `seg`."""
    if not states:
        return set()
    if len(segs) in states and segs[-1] != "*":
        # Non-`*` endings use `(?:/|$)`, so once matched, all descendants match.
        return {len(segs)}
    nxt: set[int] = set()
    for i in states:
        if i >= len(segs):
            continue
        if segs[i] == "**":
            nxt.update((i, i + 1))
        elif fnmatch.fnmatchcase(seg, segs[i]):
            nxt.add(i + 1)
    return _eps(segs, nxt)


def _step_all(segs: list[str], parts: list[str]) -> set[int]:
    """Advance NFA states across directory segments `parts`."""
    states = _eps(segs, {0})
    for seg in parts:
        states = _step(segs, states, seg)
        if not states:
            break
    return states


def _glob_sample(seg: str) -> str:
    """Build one concrete filename matching a non-`**` glob segment (approximate)."""
    out: list[str] = []
    i = 0
    while i < len(seg):
        ch = seg[i]
        if ch in "*?":
            out.append("x")
        elif ch == "[":
            end = seg.find("]", i + 1)
            if end != -1:
                body = seg[i + 1 : end]
                out.append("x" if body.startswith("!") or not body else body[0])
                i = end
        elif ch == "\\" and i + 1 < len(seg):
            out.append(seg[i + 1])
            i += 1
        else:
            out.append(ch)
        i += 1
    return "".join(out) or "x"


def _candidate_names(segs: list[str]) -> set[str]:
    """Build candidate file/dir names to explore remaining pattern segments."""
    names = {
        "x.py",
        "x.zig",
        "x.ts",
        "x.blp",
        "x",
        "sub.py",
        "keep.py",
        "main.py",
        "deep.py",
        "a",
        "b",
        "sub",
        "external",
    }
    for seg in segs:
        if seg != "**":
            sample = _glob_sample(seg)
            names.update((sample, f"{sample}.py", f"{sample}.zig", f"{sample}.ts"))
    return names


def _expand_frontier(
    segs: list[str], frontier: set[frozenset[int]], names: set[str]
) -> tuple[set[frozenset[int]], bool]:
    """Advance each distinct NFA state set by one candidate segment."""
    nxt: set[frozenset[int]] = set()
    for current in frontier:
        cur = set(current)
        for name in names:
            ns = _step(segs, cur, name)
            if len(segs) in ns:
                return set(), True
            if ns:
                nxt.add(frozenset(ns))
    return nxt, False


def _tail_can_match(segs: list[str], states: set[int]) -> bool:
    """Return whether NFA states can reach a match with additional path segments."""
    if not states:
        return False
    if len(segs) in states and segs[-1] != "*":
        return True
    names = _candidate_names(segs)
    frontier: set[frozenset[int]] = {frozenset(states)}
    for _ in range(len(segs) + 1):
        frontier, matched = _expand_frontier(segs, frontier, names)
        if matched or not frontier:
            return matched
    return False

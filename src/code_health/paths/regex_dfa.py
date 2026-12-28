"""Compact regex-to-NFA compiler and on-demand combined-state BFS engine.

Matches strings with Python ``re.search`` semantics (``re.UNICODE`` only, no
``DOTALL`` or ``MULTILINE``; ``AT_END`` is treated as strict end-of-string,
matching EOF only and not before a trailing newline, as required by ``sub/a/*``
pathspec semantics). Combined states are explored on demand over
codepoint-interval representatives restricted to valid relative descendant
paths (no NUL, empty, ``.``, or ``..`` components).
"""

from __future__ import annotations

import re
import re._constants as sre_c  # ty: ignore[import-not-found]
import re._parser as sre_parse  # ty: ignore[import-not-found]
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

MAX_CODEPOINT = 0x10FFFF
_DOT = ord(".")
_SLASH = ord("/")
_MAX_NFA_STATES = 256
_MAX_REPEAT_BOUND = 16
_MAX_BFS_STATES = 2048

TAIL_NEED_SEG = 0
TAIL_DOT1 = 1
TAIL_DOT2 = 2
TAIL_IN_SEG = 3


class RegexBudgetError(ValueError):
    """Raised when a regex is unsupported or exceeds NFA/BFS state budgets."""


@dataclass(frozen=True, slots=True)
class CompiledNfa:
    """Bitset-backed NFA ready for prefix stepping and interval-representative BFS."""

    start_mask: int
    tail_loop_bit: int
    accept_eof_mask: int
    trans: tuple[tuple[tuple[int, int, int], ...], ...]

    def step(self, mask: int, code: int) -> int:
        """Return successor state bitmask after consuming ``code``."""
        if mask == 0 or mask == self.tail_loop_bit:
            return mask
        nxt = 0
        rem = mask
        while rem:
            lsb = rem & -rem
            state = lsb.bit_length() - 1
            rem ^= lsb
            for lo, hi, dst_mask in self.trans[state]:
                if lo <= code <= hi:
                    nxt |= dst_mask
        return self.tail_loop_bit if nxt & self.tail_loop_bit else nxt

    def advance_prefix(self, prefix: str) -> int:
        """Return state bitmask after consuming a fixed string ``prefix``."""
        mask = self.start_mask
        for ch in prefix:
            mask = self.step(mask, ord(ch))
            if mask == 0 or mask == self.tail_loop_bit:
                return mask
        return mask

    def add_breakpoints(self, mask: int, points: set[int]) -> None:
        """Record interval boundaries active in ``mask``."""
        if mask == 0 or mask == self.tail_loop_bit:
            return
        rem = mask
        while rem:
            lsb = rem & -rem
            state = lsb.bit_length() - 1
            rem ^= lsb
            for lo, hi, _dst in self.trans[state]:
                points.add(lo)
                points.add(hi + 1)


class _NfaBuilder:
    """Mutable epsilon-NFA builder supporting gitignore regex opcodes."""

    def __init__(self) -> None:
        self.eps: dict[int, list[int]] = {}
        self.trans: dict[int, list[tuple[int, int, int]]] = {}
        self.start_anchors: dict[int, list[int]] = {}
        self.end_anchors: dict[int, list[int]] = {}
        self._count = 0

    def node(self) -> int:
        """Allocate and return a fresh NFA state identifier."""
        if self._count >= _MAX_NFA_STATES:
            raise RegexBudgetError("NFA state budget exceeded")
        nid = self._count
        self._count += 1
        return nid

    def eps_edge(self, src: int, dst: int) -> None:
        """Add an epsilon transition from ``src`` to ``dst``."""
        self.eps.setdefault(src, []).append(dst)

    def char_edge(self, src: int, span: tuple[int, int], dst: int) -> None:
        """Add a character-interval transition ``lo..hi`` from ``src`` to ``dst``."""
        lo, hi = span
        if lo <= hi:
            self.trans.setdefault(src, []).append((lo, hi, dst))

    def chain(self, items: list[Any], src: int, dst: int) -> None:
        """Compile a sequence of parsed regex items from ``src`` to ``dst``."""
        cur = src
        last = len(items) - 1
        for idx, item in enumerate(items):
            nxt = dst if idx == last else self.node()
            self.atom(item, cur, nxt)
            cur = nxt

    def atom(self, item: tuple[Any, Any], src: int, dst: int) -> None:
        """Compile one parsed regex atom ``(op, arg)`` from ``src`` to ``dst``."""
        op, arg = item
        if op is sre_c.LITERAL:
            code = int(arg)
            self.char_edge(src, (code, code), dst)
        elif op is sre_c.NOT_LITERAL:
            code = int(arg)
            self.char_edge(src, (0, code - 1), dst)
            self.char_edge(src, (code + 1, MAX_CODEPOINT), dst)
        elif op is sre_c.ANY:
            self.char_edge(src, (0, 9), dst)
            self.char_edge(src, (11, MAX_CODEPOINT), dst)
        elif op is sre_c.IN:
            self._in_class(arg, src, dst)
        elif op is sre_c.AT:
            self._anchor(arg, src, dst)
        elif op is sre_c.BRANCH:
            for branch in arg[1]:
                self.chain(list(branch), src, dst)
        elif op is sre_c.SUBPATTERN:
            self.chain(list(arg[3]), src, dst)
        elif op in (sre_c.MAX_REPEAT, sre_c.MIN_REPEAT):
            self._repeat(arg, src, dst)
        else:
            raise RegexBudgetError(f"Unsupported regex op: {op!r}")

    def _anchor(self, arg: Any, src: int, dst: int) -> None:
        if arg in (sre_c.AT_BEGINNING, sre_c.AT_BEGINNING_STRING):
            self.start_anchors.setdefault(src, []).append(dst)
        elif arg in (sre_c.AT_END, sre_c.AT_END_STRING):
            self.end_anchors.setdefault(src, []).append(dst)
        else:
            raise RegexBudgetError(f"Unsupported anchor: {arg!r}")

    def _in_class(self, items: list[Any], src: int, dst: int) -> None:
        ranges: list[tuple[int, int]] = []
        negated = bool(items) and items[0][0] is sre_c.NEGATE
        for op, arg in items:
            if op is sre_c.LITERAL:
                ranges.append((int(arg), int(arg)))
            elif op is sre_c.RANGE:
                ranges.append((int(arg[0]), int(arg[1])))
            elif op is not sre_c.NEGATE:
                raise RegexBudgetError(f"Unsupported class item: {op!r}")
        for span in _complement_ranges(ranges) if negated else ranges:
            self.char_edge(src, span, dst)

    def _repeat(self, arg: tuple[int, int, list[Any]], src: int, dst: int) -> None:
        lo, hi, sub = arg
        if hi != sre_c.MAXREPEAT and hi > _MAX_REPEAT_BOUND:
            raise RegexBudgetError("Repeat bound too large")
        if lo > _MAX_REPEAT_BOUND:
            raise RegexBudgetError("Repeat lower bound too large")
        cur = src
        items = list(sub)
        for _ in range(lo):
            nxt = self.node()
            self.chain(items, cur, nxt)
            cur = nxt
        if hi == sre_c.MAXREPEAT:
            loop_end = self.node()
            self.eps_edge(cur, dst)
            self.chain(items, cur, loop_end)
            self.eps_edge(loop_end, cur)
            return
        for _ in range(hi - lo):
            self.eps_edge(cur, dst)
            body_end = self.node()
            self.chain(items, cur, body_end)
            nxt = self.node()
            self.eps_edge(body_end, nxt)
            cur = nxt
        self.eps_edge(cur, dst)

    def _closure_mask(self, seed: int, include_start: bool, include_end: bool) -> int:
        mask = 1 << seed
        stack = [seed]
        while stack:
            cur = stack.pop()
            targets = list(self.eps.get(cur, ()))
            if include_start:
                targets.extend(self.start_anchors.get(cur, ()))
            if include_end:
                targets.extend(self.end_anchors.get(cur, ()))
            for nxt in targets:
                bit = 1 << nxt
                if not (mask & bit):
                    mask |= bit
                    stack.append(nxt)
        return mask

    def finalize(self, initial: int, tail_loop: int, accept_node: int) -> CompiledNfa:
        """Freeze builder tables into a bitset-based ``CompiledNfa``."""
        eps_masks = tuple(
            self._closure_mask(s, False, False) for s in range(self._count)
        )
        start_mask = self._closure_mask(initial, True, False)
        tail_loop_bit = 1 << tail_loop
        if start_mask & tail_loop_bit:
            start_mask = tail_loop_bit
        accept_bit = 1 << accept_node
        accept_eof_mask = 0
        for s in range(self._count):
            if self._closure_mask(s, False, True) & accept_bit:
                accept_eof_mask |= 1 << s
        trans: list[tuple[tuple[int, int, int], ...]] = []
        for s in range(self._count):
            merged = tuple(
                (lo, hi, eps_masks[dst]) for lo, hi, dst in self.trans.get(s, ())
            )
            trans.append(merged)
        return CompiledNfa(start_mask, tail_loop_bit, accept_eof_mask, tuple(trans))


def _complement_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Return sorted disjoint codepoint intervals outside ``ranges``."""
    allowed: list[tuple[int, int]] = []
    cursor = 0
    for lo, hi in sorted(ranges):
        if lo > cursor:
            allowed.append((cursor, lo - 1))
        cursor = max(cursor, hi + 1)
    if cursor <= MAX_CODEPOINT:
        allowed.append((cursor, MAX_CODEPOINT))
    return allowed


@lru_cache(maxsize=2048)
def compile_nfa(pattern: str, flags: int = 0) -> CompiledNfa:
    """Compile a regex string into a cached ``CompiledNfa`` for ``re.search``."""
    if flags & ~re.UNICODE:
        raise RegexBudgetError(f"Unsupported regex flags: {flags!r}")
    parsed = sre_parse.parse(pattern, flags)
    data = list(parsed.data)
    anchored = bool(data and data[0] == (sre_c.AT, sre_c.AT_BEGINNING))
    if anchored:
        data = data[1:]
    builder = _NfaBuilder()
    body_start = builder.node()
    body_end = builder.node()
    tail_loop = builder.node()
    accept_node = builder.node()
    if anchored:
        initial = body_start
    else:
        loop = builder.node()
        builder.char_edge(loop, (0, MAX_CODEPOINT), loop)
        builder.eps_edge(loop, body_start)
        initial = loop
    builder.chain(data, body_start, body_end)
    builder.eps_edge(body_end, tail_loop)
    builder.char_edge(tail_loop, (0, MAX_CODEPOINT), tail_loop)
    builder.eps_edge(tail_loop, accept_node)
    return builder.finalize(initial, tail_loop, accept_node)


def _step_tail(tail_state: int, code: int) -> int | None:
    """Advance the valid-component automaton by one codepoint, or reject it."""
    if code == 0:
        return None
    if code == _SLASH:
        return TAIL_NEED_SEG if tail_state == TAIL_IN_SEG else None
    if code == _DOT:
        if tail_state == TAIL_NEED_SEG:
            return TAIL_DOT1
        if tail_state == TAIL_DOT1:
            return TAIL_DOT2
        return TAIL_IN_SEG
    return TAIL_IN_SEG


@dataclass(frozen=True, slots=True)
class BfsTask:
    """Combined automaton task for one directory-descendant BFS search."""

    nfas: tuple[CompiledNfa, ...]
    init_masks: tuple[int, ...]

    def accepts(self, masks: tuple[int, ...]) -> int:
        """Return bitmask of NFAs accepting at the current valid path end."""
        hits = 0
        for idx, nfa in enumerate(self.nfas):
            if masks[idx] & nfa.accept_eof_mask:
                hits |= 1 << idx
        return hits

    def _breakpoints(self, masks: tuple[int, ...]) -> list[int]:
        # Split out NUL (0), '.' (46), and '/' (47) so every interval is uniform.
        points = {0, 1, _DOT, _DOT + 1, _SLASH, _SLASH + 1, MAX_CODEPOINT + 1}
        for idx, nfa in enumerate(self.nfas):
            if masks[idx]:
                nfa.add_breakpoints(masks[idx], points)
        return sorted(points)

    def _advance(self, masks: tuple[int, ...], code: int) -> tuple[int, ...]:
        return tuple(nfa.step(masks[idx], code) for idx, nfa in enumerate(self.nfas))

    def _next_states(
        self, tail_state: int, masks: tuple[int, ...]
    ) -> list[tuple[int, tuple[int, ...]]]:
        ordered = self._breakpoints(masks)
        out: list[tuple[int, tuple[int, ...]]] = []
        for left, right in zip(ordered, ordered[1:], strict=False):
            if left >= right:
                continue
            nxt_tail = _step_tail(tail_state, left)
            if nxt_tail is not None:
                out.append((nxt_tail, self._advance(masks, left)))
        return out

    def exists_descendant(
        self,
        predicate: Callable[[int], bool],
        can_continue: Callable[[tuple[int, ...]], bool] | None = None,
    ) -> bool:
        """Return True iff some valid non-empty descendant satisfies ``predicate``."""
        if can_continue is not None and not can_continue(self.init_masks):
            return False
        start = (TAIL_NEED_SEG, self.init_masks)
        seen = {start}
        queue: deque[tuple[int, tuple[int, ...]]] = deque([start])
        while queue:
            tail_state, masks = queue.popleft()
            if tail_state == TAIL_IN_SEG and predicate(self.accepts(masks)):
                return True
            for nxt in self._next_states(tail_state, masks):
                if nxt in seen or (
                    can_continue is not None and not can_continue(nxt[1])
                ):
                    continue
                if len(seen) >= _MAX_BFS_STATES:
                    raise RegexBudgetError("BFS combined state budget exceeded")
                seen.add(nxt)
                queue.append(nxt)
        return False

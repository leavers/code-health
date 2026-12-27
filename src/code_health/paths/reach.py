"""Exact on-demand gitignore reachability for safe directory pruning."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

from pathspec import PathSpec

from code_health.paths.regex_dfa import (
    BfsTask,
    CompiledNfa,
    RegexBudgetError,
    compile_nfa,
)

# nfa_idx >= 0 indexes BfsTask.nfas; nfa_idx == -1 means "always matches".
_ALWAYS_MATCH = -1
_PatEntry = tuple[int, bool]
_CompiledLayer = tuple[_PatEntry, ...]
_SpecKey = tuple[tuple[str, bool], ...]
_ChainInput = tuple[tuple[str, PathSpec | None], ...]
_ChainKey = tuple[tuple[str, _SpecKey], ...]
_DraftPat = tuple[str, str, bool]  # (prefix, regex, include)


@dataclass(frozen=True, slots=True)
class _FoldedChain:
    """Result of interning one chain after dropping dead/shadowed NFAs."""

    layers: tuple[_CompiledLayer, ...]
    initial: bool
    has_pos_inc: bool


@dataclass(frozen=True, slots=True)
class _PruneSpec:
    """Normalized four-chain pruning problem relative to one directory."""

    check_exc: _FoldedChain
    check_inc: _FoldedChain
    common_exc: _FoldedChain
    common_inc: _FoldedChain
    special: bool


def _spec_key(spec: PathSpec | None) -> _SpecKey:
    """Return canonical active ``(regex, include)`` tuples for ``spec``."""
    if spec is None:
        return ()
    return tuple(
        (pat.regex.pattern, bool(pat.include))
        for pat in spec.patterns
        if pat.regex is not None and pat.include is not None
    )


def _layer_prefix(rel: str, base: str) -> str | None:
    """Return path prefix for ancestor/equal ``base`` relative to ``rel``."""
    norm_rel = "" if rel == "." else rel
    if not base:
        return f"{norm_rel}/" if norm_rel else ""
    if norm_rel == base:
        return ""
    if norm_rel.startswith(f"{base}/"):
        return f"{norm_rel[len(base) + 1 :]}/"
    return None


def _is_deeper_base(rel: str, base: str) -> bool:
    """Return whether ``base`` is strictly nested under directory ``rel``."""
    norm_rel = "" if rel == "." else rel
    return bool(base) and (not norm_rel or base.startswith(f"{norm_rel}/"))


def _split_chain(chain: _ChainInput, rel: str) -> tuple[_ChainKey, _ChainKey]:
    """Split ``chain`` into active ``(ancestor_or_equal, deeper)`` keys."""
    anc: list[tuple[str, _SpecKey]] = []
    deeper: list[tuple[str, _SpecKey]] = []
    for base, spec in chain:
        key = _spec_key(spec)
        if not key:
            continue
        if _layer_prefix(rel, base) is not None:
            anc.append((base, key))
        elif _is_deeper_base(rel, base):
            deeper.append((base, key))
    return tuple(anc), tuple(deeper)


def _has_flag_in_key(chain_key: _ChainKey, wanted: bool) -> bool:
    """Return whether any pattern in ``chain_key`` has ``include is wanted``."""
    return any(inc is wanted for _base, spec_key in chain_key for _rx, inc in spec_key)


def _eval_chain(chain: _FoldedChain, hits: int) -> bool:
    """Evaluate ordered last-match chain against accepted NFA bitmask."""
    matched = chain.initial
    for pats in chain.layers:
        last_hit: bool | None = None
        for nfa_idx, inc in pats:
            if nfa_idx == _ALWAYS_MATCH or ((hits >> nfa_idx) & 1):
                last_hit = inc
        if last_hit is not None:
            matched = last_hit
    return matched


def _chain_const(chain: _FoldedChain) -> bool | None:
    """Return constant truth value if ``chain`` has no remaining live layers."""
    return None if chain.layers else chain.initial


def _empty_chain() -> _FoldedChain:
    """Return an empty folded chain representing no applicable layers."""
    return _FoldedChain((), False, False)


class _TaskBuilder:
    """Interns surviving unique ``(prefix, regex)`` NFAs across chains."""

    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.nfas: list[CompiledNfa] = []
        self.init_masks: list[int] = []
        self._nfa_ids: dict[tuple[str, str], int] = {}
        self._prefixed: dict[tuple[str, str], tuple[CompiledNfa, int]] = {}

    def _prefilter(self, prefix: str, regex: str) -> tuple[CompiledNfa, int]:
        key = (prefix, regex)
        cached = self._prefixed.get(key)
        if cached is not None:
            return cached
        nfa = compile_nfa(regex)
        result = (nfa, nfa.advance_prefix(prefix))
        self._prefixed[key] = result
        return result

    def _draft_layer(self, prefix: str, spec_key: _SpecKey) -> list[_DraftPat]:
        pats: list[_DraftPat] = []
        last_idx_by_rx: dict[str, int] = {}
        for idx, (rx, _inc) in enumerate(spec_key):
            last_idx_by_rx[rx] = idx
        for idx, (rx, inc) in enumerate(spec_key):
            if last_idx_by_rx[rx] != idx:
                continue
            nfa, init_mask = self._prefilter(prefix, rx)
            if init_mask == 0:
                continue
            if init_mask == nfa.tail_loop_bit:
                pats.clear()
                pats.append(("", "", inc))
                continue
            pats.append((prefix, rx, inc))
        return pats

    def intern_chain(self, chain_key: _ChainKey, initial: bool = False) -> _FoldedChain:
        """Fold dead/shadowed layers first, then intern only surviving NFAs."""
        drafts: list[list[_DraftPat]] = []
        cur_init = initial
        has_pos_inc = _has_flag_in_key(chain_key, True)
        # Walk root-to-leaf; a constant layer shadows all earlier layers.
        for base, spec_key in chain_key:
            prefix = _layer_prefix(self.rel, base)
            if prefix is None:
                continue
            pats = self._draft_layer(prefix, spec_key)
            if len(pats) == 1 and not pats[0][1]:
                drafts.clear()
                cur_init = pats[0][2]
                continue
            if pats:
                drafts.append(pats)
        has_flip = any(inc != cur_init for pats in drafts for _p, _rx, inc in pats)
        if not has_flip:
            return _FoldedChain((), cur_init, has_pos_inc)
        return self._materialize(drafts, cur_init, has_pos_inc)

    def _materialize(
        self, drafts: list[list[_DraftPat]], initial: bool, has_pos_inc: bool
    ) -> _FoldedChain:
        layers: list[_CompiledLayer] = []
        for pats in drafts:
            entries: list[_PatEntry] = []
            for p_prefix, rx, inc in pats:
                nfa_idx = _ALWAYS_MATCH if not rx else self._intern_nfa(p_prefix, rx)
                entries.append((nfa_idx, inc))
            layers.append(tuple(entries))
        return _FoldedChain(tuple(layers), initial, has_pos_inc)

    def _intern_nfa(self, prefix: str, regex: str) -> int:
        key = (prefix, regex)
        idx = self._nfa_ids.get(key)
        if idx is not None:
            return idx
        nfa, init_mask = self._prefilter(prefix, regex)
        idx = len(self.nfas)
        self._nfa_ids[key] = idx
        self.nfas.append(nfa)
        self.init_masks.append(init_mask)
        return idx

    def build(self) -> BfsTask:
        """Finalize the immutable ``BfsTask``."""
        return BfsTask(tuple(self.nfas), tuple(self.init_masks))


def _chain_irrevocable_pos(chain: _FoldedChain) -> tuple[int, ...]:
    """Return NFA indices after the last negation that force ``chain`` True."""
    idxs: list[int] = []
    for pats in reversed(chain.layers):
        for nfa_idx, inc in reversed(pats):
            if not inc:
                return tuple(idxs)
            if nfa_idx != _ALWAYS_MATCH:
                idxs.append(nfa_idx)
    return tuple(idxs)


def _alive_pos_idxs(chain: _FoldedChain | None) -> tuple[int, ...] | None:
    """Return positive include NFA indices, or None when always potentially live."""
    if chain is None or chain.initial:
        return None
    pos_idxs: list[int] = []
    for pats in chain.layers:
        for nfa_idx, inc in pats:
            if not inc:
                continue
            if nfa_idx == _ALWAYS_MATCH:
                return None
            pos_idxs.append(nfa_idx)
    return tuple(pos_idxs)


def _chain_alive_fn(
    chain: _FoldedChain | None,
    active_excs: tuple[_FoldedChain, ...] = (),
    nfas: tuple[CompiledNfa, ...] = (),
) -> Callable[[tuple[int, ...]], bool] | None:
    """Return a mask liveness check for include reachability and exclude kills."""
    inc_idxs = _alive_pos_idxs(chain)
    kills = tuple(
        {
            idx: nfas[idx].tail_loop_bit
            for exc in active_excs
            for idx in _chain_irrevocable_pos(exc)
        }.items()
    )
    if inc_idxs is None and not kills:
        return None
    if inc_idxs is not None and not kills:
        # NFA state 0 is strictly absorbing, so all positive masks at 0 means dead.
        return lambda masks: any(masks[idx] for idx in inc_idxs)
    if inc_idxs is None:
        return lambda masks: not any(masks[idx] == bit for idx, bit in kills)
    return lambda masks: (
        any(masks[idx] for idx in inc_idxs)
        and not any(masks[idx] == bit for idx, bit in kills)
    )


def _eval_single_chain(builder: _TaskBuilder, chain: _FoldedChain) -> bool:
    """Return whether ``chain`` matches at least one valid descendant."""
    const = _chain_const(chain)
    if const is not None:
        return const
    return builder.build().exists_descendant(
        lambda hits: _eval_chain(chain, hits), _chain_alive_fn(chain)
    )


def _subtree_selected_predicate(spec: _PruneSpec) -> Callable[[int], bool]:
    """Build a predicate mirroring ``ScanContext._is_selected`` (tiers 1-4)."""

    def is_selected(hits: int) -> bool:
        """Evaluate tiers 1-4 and default selection at one candidate end."""
        if _eval_chain(spec.check_exc, hits):
            return False
        if spec.check_inc.has_pos_inc:
            return _eval_chain(spec.check_inc, hits)
        if _eval_chain(spec.common_exc, hits):
            return False
        if spec.common_inc.has_pos_inc:
            return _eval_chain(spec.common_inc, hits)
        return not spec.special

    return is_selected


@lru_cache(maxsize=4096)
def _pattern_reaches_cached(regex: str, sub_rel: str) -> bool:
    """Cached single-regex descendant reachability check."""
    builder = _TaskBuilder(sub_rel)
    chain = builder.intern_chain((("", ((regex, True),)),))
    return _eval_single_chain(builder, chain)


def pattern_reaches_dir(pattern: str, sub_rel: str) -> bool:
    """Return whether ``pattern`` matches a file strictly inside ``sub_rel``."""
    if not pattern:
        return False
    try:
        spec = PathSpec.from_lines("gitignore", [pattern])
        if not spec.patterns:
            return False
        pat = spec.patterns[0]
        if pat.include is None or pat.regex is None:
            return False
        return _pattern_reaches_cached(pat.regex.pattern, sub_rel)
    except RegexBudgetError, re.error, ValueError:
        return True


@lru_cache(maxsize=4096)
def _spec_reaches_cached(spec_key: _SpecKey, sub_rel: str, matched: bool) -> bool:
    """Cached single-spec ordered descendant reachability check."""
    if not spec_key:
        return matched
    builder = _TaskBuilder(sub_rel)
    chain = builder.intern_chain((("", spec_key),), initial=matched)
    return _eval_single_chain(builder, chain)


def spec_reaches_sub(spec: PathSpec, sub_rel: str, matched: bool = False) -> bool:
    """Return whether ``spec`` leaves some file inside ``sub_rel`` matching."""
    try:
        return _spec_reaches_cached(_spec_key(spec), sub_rel, matched)
    except RegexBudgetError, re.error, ValueError:
        return True


def _matches_dir_entry(regex: re.Pattern[str], sub_rel: str) -> bool:
    """Return whether ``regex`` matches directory path ``sub_rel`` or ``sub_rel/``."""
    return bool(sub_rel) and bool(regex.search(sub_rel) or regex.search(f"{sub_rel}/"))


def negated_spec_reaches(spec: PathSpec, sub_rel: str) -> bool:
    """Return whether a ``!`` pattern matches ``sub_rel`` or files inside it."""
    try:
        neg_regexes = [
            pat.regex
            for pat in spec.patterns
            if pat.include is False and pat.regex is not None
        ]
        if not neg_regexes:
            return False
        if any(_matches_dir_entry(rx, sub_rel) for rx in neg_regexes):
            return True
        return any(_pattern_reaches_cached(rx.pattern, sub_rel) for rx in neg_regexes)
    except RegexBudgetError, re.error, ValueError:
        return True


def _intern_common_chains(
    builder: _TaskBuilder,
    check_exc: _FoldedChain,
    check_inc: _FoldedChain,
    common_keys: tuple[_ChainKey, _ChainKey],
) -> tuple[_FoldedChain, _FoldedChain] | bool:
    """Intern common chains only when tier 3/4 can actually affect selection."""
    if check_inc.has_pos_inc:
        inc_const = _chain_const(check_inc)
        if inc_const is False:
            return True
        if _chain_const(check_exc) is False and inc_const is not None:
            return not inc_const
        return _empty_chain(), _empty_chain()
    common_inc = builder.intern_chain(common_keys[1])
    if common_inc.has_pos_inc and _chain_const(common_inc) is False:
        return True
    common_exc = builder.intern_chain(common_keys[0])
    if _chain_const(common_exc) is True and _chain_const(check_inc) is False:
        return True
    return common_exc, common_inc


@lru_cache(maxsize=4096)
def _cannot_reach_cached(
    rel: str,
    special: bool,
    keys: tuple[_ChainKey, _ChainKey, _ChainKey, _ChainKey],
) -> bool:
    """Cached exact four-chain pruning decision for directory ``rel``."""
    check_exc_k, check_inc_k, common_exc_k, common_inc_k = keys
    has_any_inc = _has_flag_in_key(check_inc_k, True) or _has_flag_in_key(
        common_inc_k, True
    )
    if special and not has_any_inc:
        return True
    if not (check_exc_k or check_inc_k or common_exc_k or common_inc_k):
        return special
    builder = _TaskBuilder(rel)
    check_exc = builder.intern_chain(check_exc_k)
    if _chain_const(check_exc) is True:
        return True
    check_inc = builder.intern_chain(check_inc_k)
    common = _intern_common_chains(
        builder, check_exc, check_inc, (common_exc_k, common_inc_k)
    )
    if isinstance(common, bool):
        return common
    common_exc, common_inc = common
    task = builder.build()
    spec = _PruneSpec(
        check_exc=check_exc,
        check_inc=check_inc,
        common_exc=common_exc,
        common_inc=common_inc,
        special=special,
    )
    predicate = _subtree_selected_predicate(spec)
    if not task.nfas:
        return not predicate(0)
    active_inc = (
        check_inc
        if check_inc.has_pos_inc
        else (common_inc if common_inc.has_pos_inc else None)
    )
    active_excs = (check_exc,) if check_inc.has_pos_inc else (check_exc, common_exc)
    return not task.exists_descendant(
        predicate, _chain_alive_fn(active_inc, active_excs, task.nfas)
    )


def check_cannot_reach_subtree(
    rel: str,
    special: bool,
    chains: tuple[_ChainInput, _ChainInput, _ChainInput, _ChainInput],
) -> bool:
    """Return True iff no descendant of ``rel`` can be selected (tiers 1-4).

    ``chains`` is ``(check_exc, check_inc, common_exc, common_inc)``. Ignores
    tier-5 gitignore (safe superset). On budget or regex errors returns False
    (no prune), except when ``special`` is True and no positive include applies
    to ``rel`` (handled before compiling any regex). Synthetic deeper layers
    that can include or un-exclude descendants conservatively skip pruning.
    """
    exc_k, exc_d = _split_chain(chains[0], rel)
    inc_k, inc_d = _split_chain(chains[1], rel)
    cexc_k, cexc_d = _split_chain(chains[2], rel)
    cinc_k, cinc_d = _split_chain(chains[3], rel)
    has_deeper_inc = _has_flag_in_key(inc_d, True) or _has_flag_in_key(cinc_d, True)
    has_any_inc = (
        _has_flag_in_key(inc_k, True)
        or _has_flag_in_key(cinc_k, True)
        or has_deeper_inc
    )
    if special and not has_any_inc:
        return True
    # _collect_config_files skips .git and rglob never follows symlinks, so
    # prunable dirs have no descendant configs; only synthetic callers hit this.
    if (
        has_deeper_inc
        or _has_flag_in_key(exc_d, False)
        or _has_flag_in_key(cexc_d, False)
    ):
        return False
    try:
        return _cannot_reach_cached(rel, special, (exc_k, inc_k, cexc_k, cinc_k))
    except RegexBudgetError, re.error, ValueError:
        return False

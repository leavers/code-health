"""Scan context construction, safe filesystem traversal, and six-tier filtering."""

from __future__ import annotations

import errno
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from pathspec import PathSpec

from code_health.core.config import BUILTIN_CHECKS, CONFIG_FILENAME, Config
from code_health.core.errors import ExecutionError
from code_health.paths.git import git_ignored_set
from code_health.paths.ignore import (
    dir_ignored_by_pathspec,
    pathspec_ignored_set,
)
from code_health.paths.reach import (
    chain_has_positive_includes,
    chain_reaches_dir,
    negated_spec_reaches,
    pattern_reaches_dir,
)
from code_health.preflight import GitEnvironment, detect_git_environment


@dataclass(frozen=True, slots=True)
class ScannedEntry:
    """One discovered filesystem entry with logical relative path metadata."""

    rel: str
    is_special: bool
    is_broken: bool
    via_dir_symlink: bool


@dataclass(frozen=True, slots=True)
class _WalkState:
    """Traversal state passed along recursive directory scans."""

    root: Path
    ancestors: frozenset[tuple[int, int]]
    crossed_outside: bool
    in_git: bool
    via_dir_symlink: bool
    include_chains: tuple[tuple[str, PathSpec | None], ...]
    prune_rules: _PruneRules
    ignore_mode: str


@dataclass(frozen=True, slots=True)
class _LayerRules:
    """Pre-compiled rules for one config-directory layer and one check."""

    base: str
    inc: PathSpec | None
    exc: PathSpec | None


def _spec(patterns: list[str]) -> PathSpec | None:
    """Compile a non-empty pattern list into a PathSpec."""
    return PathSpec.from_lines("gitignore", patterns) if patterns else None


def _own_rules(
    cfg: Config, layered: bool, check_name: str, custom_name: str | None
) -> tuple[list[str], list[str]]:
    """Return layer-own (unmerged) includes/excludes for `check_name`."""
    if layered:
        if custom_name is not None:
            return cfg.layer_rules.get(f"custom:{custom_name}", ([], []))
        key = "common" if check_name == "common" else check_name.replace("-", "_")
        return cfg.layer_rules.get(key, ([], []))
    if custom_name is not None:
        custom = cfg.custom_checks.get(custom_name)
        return (custom.includes, custom.excludes) if custom else ([], [])
    section = getattr(cfg, check_name.replace("-", "_"))
    return section.includes, section.excludes


def _chain_rules(
    layers: list[tuple[str, Config]],
    layered: bool,
    check_name: str,
    custom_name: str | None = None,
) -> tuple[list[_LayerRules], list[_LayerRules]]:
    """Build root-to-leaf chain rules using each layer's OWN patterns."""
    check_layers: list[_LayerRules] = []
    common_layers: list[_LayerRules] = []
    for base, cfg in layers:
        inc, exc = _own_rules(cfg, layered, check_name, custom_name)
        check_layers.append(_LayerRules(base, _spec(inc), _spec(exc)))
        c_inc, c_exc = _own_rules(cfg, layered, "common", None)
        common_layers.append(_LayerRules(base, _spec(c_inc), _spec(c_exc)))
    return check_layers, common_layers


def _layer_rel(rel: str, base: str) -> str | None:
    """Return path relative to a config directory, or None if outside it."""
    if not base:
        return rel
    if rel == base:
        return "."
    prefix = base + "/"
    return rel[len(prefix) :] if rel.startswith(prefix) else None


def _match_chain(rel: str, specs: list[tuple[str, PathSpec | None]]) -> bool:
    """Evaluate a chain of PathSpecs root-to-leaf (`!` unmatches prior match)."""
    matched = False
    for base, spec in specs:
        sub = _layer_rel(rel, base)
        if sub is None or spec is None:
            continue
        hit = spec.check_file(sub).include
        if hit is True:
            matched = True
        elif hit is False:
            matched = False
    return matched


def _has_non_negated_pattern(layers: list[_LayerRules]) -> bool:
    """Return whether an includes chain declares any positive pattern."""
    return any(
        layer.inc is not None
        and any(pat.include for pat in layer.inc.patterns if pat.include is not None)
        for layer in layers
    )


@dataclass(slots=True)
class ScanContext:
    """Shared filesystem view and per-check file selection for a scan."""

    repo: Path
    config: Config
    git_env: GitEnvironment
    _entries: tuple[ScannedEntry, ...]
    _git_ignored: frozenset[str]
    _cache: dict[str, list[str]] = field(default_factory=dict)

    @property
    def _layers(self) -> list[tuple[str, Config]]:
        """Return configured layers (root-only default when unlayered)."""
        return self.config.layers or [("", self.config)]

    @property
    def root_config(self) -> Config:
        """Return the root-only layer config (never merged with nested layers)."""
        return next((cfg for base, cfg in self._layers if not base), self.config)

    def config_for(self, rel: str) -> Config:
        """Return the merged Config whose directory most specifically governs rel."""
        base = self.governing_base(rel)
        return next((cfg for b, cfg in self._layers if b == base), self.config)

    def governing_base(self, rel: str) -> str:
        """Return base of the deepest config layer governing ``rel``."""
        best_base = ""
        found = False
        for base, _cfg in self._layers:
            if _layer_rel(rel, base) is not None and (
                not found or len(base) > len(best_base)
            ):
                best_base, found = base, True
        return best_base

    def _ancestor_bases(self, rel: str) -> list[str]:
        """Return config bases on ``rel``'s ancestor chain, root first."""
        bases = [
            base for base, _cfg in self._layers if _layer_rel(rel, base) is not None
        ]
        bases.sort(key=lambda b: (len(b), b))
        return bases

    def section_for(self, name: str, rel: str) -> Any:
        """Return a check's settings section for the config governing rel."""
        return getattr(self.config_for(rel), name.replace("-", "_"))

    def files_for(self, check_name: str) -> list[str]:
        """Return sorted logical paths selected for one built-in or custom check."""
        cached = self._cache.get(check_name)
        if cached is not None:
            return list(cached)

        layered = bool(self.config.layers)
        custom_name = (
            check_name
            if check_name not in BUILTIN_CHECKS and check_name != "common"
            else None
        )
        by_base = dict(self._layers)
        selected: list[str] = []
        rules_cache: dict[tuple[str, ...], tuple] = {}
        for entry in self._entries:
            chain_bases = tuple(self._ancestor_bases(entry.rel))
            rules = rules_cache.get(chain_bases)
            if rules is None:
                chain_layers = [(b, by_base[b]) for b in chain_bases]
                check_chain, common_chain = _chain_rules(
                    chain_layers, layered, check_name, custom_name
                )
                rules = (
                    check_chain,
                    _has_non_negated_pattern(check_chain),
                    common_chain,
                    _has_non_negated_pattern(common_chain),
                )
                rules_cache[chain_bases] = rules
            if not self._is_selected(entry, rules):
                continue
            if entry.is_broken:
                raise ExecutionError(f"broken symlink selected: {entry.rel}")
            selected.append(entry.rel)

        ordered = sorted(dict.fromkeys(selected))
        self._cache[check_name] = ordered
        return list(ordered)

    def _is_selected(self, entry: ScannedEntry, rules: tuple) -> bool:
        """Evaluate six-tier precedence composed across config layers."""
        check_chain, check_has_inc, common_chain, common_has_inc = rules
        rel = entry.rel
        if _match_chain(rel, [(layer.base, layer.exc) for layer in check_chain]):
            return False
        if check_has_inc:
            return _match_chain(rel, [(layer.base, layer.inc) for layer in check_chain])
        if _match_chain(rel, [(layer.base, layer.exc) for layer in common_chain]):
            return False
        if common_has_inc:
            return _match_chain(
                rel, [(layer.base, layer.inc) for layer in common_chain]
            )
        name = PurePosixPath(rel).name
        return (
            (not entry.is_special)
            and (rel not in self._git_ignored)
            and name != CONFIG_FILENAME
        )

    def unfiltered_paths(self) -> list[str]:
        """Return non-special file paths without common/check excludes applied."""
        return sorted(
            entry.rel
            for entry in self._entries
            if not entry.is_special and entry.rel not in self._git_ignored
        )

    def all_present_files(self) -> list[str]:
        """Return all non-broken entries (including special paths)."""
        return sorted(entry.rel for entry in self._entries if not entry.is_broken)

    def physical_files(self) -> list[str]:
        """Return non-special non-broken file paths including gitignored ones."""
        return sorted(
            entry.rel
            for entry in self._entries
            if not entry.is_special and not entry.is_broken
        )

    def read_text(self, rel: str) -> str:
        """Read UTF-8 text from a selected relative path, raising ExecutionError."""
        target = self.repo / rel
        try:
            return target.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            raise ExecutionError(f"{rel}: {error}") from error


def _include_chain(config: Config) -> tuple[tuple[str, PathSpec | None], ...]:
    """Collect positive include specs per config layer for special-dir descent."""
    layered = bool(config.layers)
    pairs: list[tuple[str, PathSpec | None]] = []
    for base, layer_cfg in config.layers or [("", config)]:
        patterns: list[str] = []
        if layered:
            for inc, _exc in layer_cfg.layer_rules.values():
                patterns.extend(inc)
        else:
            patterns.extend(layer_cfg.common.includes)
            for name in BUILTIN_CHECKS:
                patterns.extend(getattr(layer_cfg, name.replace("-", "_")).includes)
            for custom in layer_cfg.custom_checks.values():
                patterns.extend(custom.includes)
        positive = [p for p in patterns if not p.startswith("!")]
        if positive:
            pairs.append((base, _spec(positive)))
    return tuple(pairs)


def _include_touches_dir(
    rel: str, include_chain: tuple[tuple[str, PathSpec | None], ...]
) -> bool:
    """Return whether a positive include pattern can select inside special dir `rel`.

    Only layers governing `rel` apply (never a sibling subtree config). Patterns
    are matched relative to their config `base`, respecting leading `/` anchoring.
    """
    for base, spec in include_chain:
        sub = _layer_rel(rel, base)
        if sub is None or spec is None:
            continue
        for pat in spec.patterns:
            if (
                pat.include is True
                and pat.pattern
                and pattern_reaches_dir(pat.pattern, sub, "")
            ):
                return True
    return False


def _stat_entry(entry: os.DirEntry[str]) -> tuple[os.stat_result | None, bool]:
    """Stat a directory entry, classifying broken or cyclic symlinks."""
    try:
        return os.stat(entry.path), False
    except FileNotFoundError:
        return None, True
    except OSError as error:
        if error.errno == errno.ELOOP and entry.is_symlink():
            return None, True
        raise ExecutionError(f"{entry.path}: {error}") from error


def _escapes_root(entry: os.DirEntry[str], state: _WalkState) -> bool:
    """Return whether a symlink or any ancestor crossed outside the scan root."""
    if state.crossed_outside:
        return True
    if not entry.is_symlink():
        return False
    try:
        resolved = Path(entry.path).resolve()
    except OSError as error:
        raise ExecutionError(f"{entry.path}: {error}") from error
    return not resolved.is_relative_to(state.root)


def _scan_dir(
    current: Path, rel_dir: str, state: _WalkState, entries: list[ScannedEntry]
) -> None:
    """Recursively collect regular files and broken symlinks with loop protection."""
    try:
        raw_entries = sorted(os.scandir(current), key=lambda item: item.name)
    except OSError as error:
        raise ExecutionError(f"{current}: {error}") from error

    for item in raw_entries:
        rel = f"{rel_dir}/{item.name}" if rel_dir else item.name
        stat_res, is_broken = _stat_entry(item)
        if is_broken:
            entries.append(ScannedEntry(rel, True, True, state.via_dir_symlink))
            continue
        if stat_res is None:
            continue
        outside = _escapes_root(item, state)
        in_git = state.in_git or item.name == ".git"
        special = outside or in_git
        if stat.S_ISDIR(stat_res.st_mode):
            _descend_dir(
                (item, rel, stat_res), (state, outside, in_git, special), entries
            )
        elif stat.S_ISREG(stat_res.st_mode):
            entries.append(ScannedEntry(rel, special, False, state.via_dir_symlink))


_PruneRules = tuple[
    tuple[tuple[_LayerRules, ...], ...],  # per-check exclude chains
    tuple[_LayerRules, ...],  # common exclude chain
    tuple[tuple[_LayerRules, ...], ...],  # per-check include chains
    tuple[_LayerRules, ...],  # common include chain
]


def _chain_dir_excluded(rel: str, chain: tuple[_LayerRules, ...]) -> bool:
    """Apply layer excludes along root-to-leaf chain (`!` re-includes dir)."""
    excluded = False
    for layer in chain:
        if layer.exc is None:
            continue
        sub = _layer_rel(rel, layer.base)
        if sub is None:
            continue
        sub_dir = sub if sub.endswith("/") else f"{sub}/"
        hit = layer.exc.check_file(sub_dir).include
        if hit is None:
            hit = layer.exc.check_file(sub).include
        if hit is not None:
            excluded = hit
    return excluded


_PruneCheck = tuple[tuple[_LayerRules, ...], tuple[_LayerRules, ...]]


def _dir_excluded_for_all(rel: str, special: bool, prune_rules: _PruneRules) -> bool:
    """Prune `rel` only when NO check can select any descendant of `rel`.

    Conservatively mirrors `ScanContext._is_selected` precedence (tier 1 check
    excludes > tier 2 check includes > tier 3 common excludes > tier 4 common
    includes > default non-special only). Ancestor-scoped chains keep sibling
    configs from pruning internal symlinks, and `!` / glob segment checks keep
    pruning sound.
    """
    return all(
        _check_cannot_reach(
            rel,
            special,
            ((exc_chain, inc_chain), prune_rules[1], prune_rules[3]),
        )
        for exc_chain, inc_chain in zip(prune_rules[0], prune_rules[2], strict=True)
    )


def _check_cannot_reach(
    rel: str,
    special: bool,
    prune: tuple[
        _PruneCheck,
        tuple[_LayerRules, ...],
        tuple[_LayerRules, ...],
    ],
) -> bool:
    """Return True when one check cannot select any descendant of `rel`."""
    (exc_chain, inc_chain), common_exc_chain, common_inc_chain = prune
    # Only config layers governing `rel` itself can govern files under `rel`;
    # deeper sibling configs (e.g. `sub/...` when pruning `alias`) never apply.
    exc_pairs = _chain_for_dir(exc_chain, rel)
    inc_pairs = _chain_for_dir(inc_chain, rel)
    common_exc_pairs = _chain_for_dir(common_exc_chain, rel)
    common_inc_pairs = _chain_for_dir(common_inc_chain, rel)

    if _chain_dir_excluded(rel, exc_chain) and not _chain_reinclude_reaches(
        exc_pairs, rel
    ):
        return True
    if chain_has_positive_includes(inc_pairs):
        # Tier 2 includes decide alone and override tiers 3/4 (common rules).
        return not chain_reaches_dir(inc_pairs, rel)
    if _chain_dir_excluded(rel, common_exc_chain) and not _chain_reinclude_reaches(
        common_exc_pairs, rel
    ):
        return True
    if chain_has_positive_includes(common_inc_pairs):
        return not chain_reaches_dir(common_inc_pairs, rel)
    return special


def _chain_reinclude_reaches(
    exc_pairs: tuple[tuple[str, PathSpec | None], ...], rel: str
) -> bool:
    """Return whether a `!` rule could re-include a descendant of `rel`.

    `rel` is a repo-relative directory; `!` patterns in `exc_pairs` are relative to
    each layer's `base`. `target_rel` passed to `negated_spec_reaches` is relative to
    `base` (`""` = the entire subtree of `base` when `rel` is an ancestor of `base`).
    """
    for base, spec in exc_pairs:
        if spec is None:
            continue
        if not base:
            target_rel = rel
        elif rel == base:
            target_rel = ""
        elif rel.startswith(f"{base}/"):
            target_rel = rel[len(base) + 1 :]
        elif base.startswith(f"{rel}/"):
            target_rel = ""
        else:
            continue
        if negated_spec_reaches(spec, target_rel):
            return True
    return False


def _chain_for_dir(
    chain: tuple[_LayerRules, ...], rel: str
) -> tuple[tuple[str, PathSpec | None], ...]:
    """Return `(base, spec)` pairs of layers governing `rel` (both inc and exc)."""
    pairs: list[tuple[str, PathSpec | None]] = []
    for layer in chain:
        if _layer_rel(rel, layer.base) is not None:
            pairs.append(
                (layer.base, layer.inc if layer.inc is not None else layer.exc)
            )
    return tuple(pairs)


def _descend_dir(
    target: tuple[os.DirEntry[str], str, os.stat_result],
    flags: tuple[_WalkState, bool, bool, bool],
    entries: list[ScannedEntry],
) -> None:
    """Descend unless looping, ignored/excluded, or an unreferenced special dir."""
    item, rel, stat_res = target
    state, outside, in_git, special = flags
    key = (stat_res.st_dev, stat_res.st_ino)
    if key in state.ancestors:
        return
    if item.is_symlink() or outside:
        # Prune ignored/excluded symlinks before descending (git check-ignore
        # cannot handle paths beyond a symlink, so use pathspec semantics).
        # Prune only when no check can select inside this symlink.
        if _dir_excluded_for_all(rel, special, state.prune_rules):
            return
        if state.ignore_mode != "disabled" and dir_ignored_by_pathspec(state.root, rel):
            return
    if special and not _include_touches_dir(rel, state.include_chains):
        return
    next_state = _WalkState(
        root=state.root,
        ancestors=state.ancestors | {key},
        crossed_outside=outside,
        in_git=in_git,
        via_dir_symlink=state.via_dir_symlink or item.is_symlink(),
        include_chains=state.include_chains,
        prune_rules=state.prune_rules,
        ignore_mode=state.ignore_mode,
    )
    _scan_dir(Path(item.path), rel, next_state, entries)


def _compute_git_ignored(
    root: Path, git_env: GitEnvironment, entries: list[ScannedEntry]
) -> frozenset[str]:
    """Compute Git-ignored non-special paths according to the detected Git scenario."""
    if git_env.mode == "disabled":
        return frozenset()
    normal = [e.rel for e in entries if not e.is_special and not e.via_dir_symlink]
    via_symlink = [e.rel for e in entries if not e.is_special and e.via_dir_symlink]
    if git_env.mode == "git" and git_env.git_executable:
        ignored = git_ignored_set(root, git_env.git_executable, normal)
        if via_symlink:
            ignored |= pathspec_ignored_set(root, via_symlink)
        return frozenset(ignored)
    return frozenset(pathspec_ignored_set(root, normal + via_symlink))


def load_scan_context(
    repo: Path, config: Config, git_env: GitEnvironment | None = None
) -> ScanContext:
    """Walk the target directory and build the shared ScanContext."""
    root = repo.resolve()
    env = git_env or detect_git_environment(root, no_gitignore=False)
    try:
        root_stat = root.stat()
    except OSError as error:
        raise ExecutionError(f"{root}: {error}") from error

    layers = config.layers or [("", config)]
    layered = bool(config.layers)
    names: list[tuple[str, str | None]] = [(n, None) for n in BUILTIN_CHECKS] + [
        (f"custom:{n}", n) for n in config.custom_checks
    ]
    check_chains: list[tuple[_LayerRules, ...]] = []
    check_inc_chains: list[tuple[_LayerRules, ...]] = []
    for label, cname in names:
        exc_layers: list[_LayerRules] = []
        inc_layers: list[_LayerRules] = []
        for base, cfg in layers:
            inc, exc = _own_rules(cfg, layered, label, cname)
            exc_layers.append(_LayerRules(base, None, _spec(exc)))
            inc_layers.append(_LayerRules(base, _spec(inc), None))
        check_chains.append(tuple(exc_layers))
        check_inc_chains.append(tuple(inc_layers))
    common_chain = tuple(
        _LayerRules(base, None, _spec(_own_rules(cfg, layered, "common", None)[1]))
        for base, cfg in layers
    )
    common_inc_chain = tuple(
        _LayerRules(base, _spec(_own_rules(cfg, layered, "common", None)[0]), None)
        for base, cfg in layers
    )
    prune_rules: _PruneRules = (
        tuple(check_chains),
        common_chain,
        tuple(check_inc_chains),
        common_inc_chain,
    )

    state = _WalkState(
        root=root,
        ancestors=frozenset({(root_stat.st_dev, root_stat.st_ino)}),
        crossed_outside=False,
        in_git=False,
        via_dir_symlink=False,
        include_chains=_include_chain(config),
        prune_rules=prune_rules,
        ignore_mode=env.mode,
    )
    entries: list[ScannedEntry] = []
    _scan_dir(root, "", state, entries)
    git_ignored = _compute_git_ignored(root, env, entries)
    return ScanContext(
        repo=root,
        config=config,
        git_env=env,
        _entries=tuple(entries),
        _git_ignored=git_ignored,
    )

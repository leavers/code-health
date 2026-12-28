"""Scan context construction, safe filesystem traversal, and six-tier filtering."""

from __future__ import annotations

import errno
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from pathspec import PathSpec

from code_health.core.config import CONFIG_FILENAME, LOCAL_RULES_DIR_REL, Config
from code_health.core.errors import ExecutionError
from code_health.paths.git import (
    GitEnvironment,
    detect_git_environment,
    git_ignored_set,
)
from code_health.paths.ignore import (
    dir_ignored_by_pathspec,
    pathspec_ignored_set,
)
from code_health.paths.reach import check_cannot_reach_subtree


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
    prune_rules: _PruneRules
    ignore_mode: str


@dataclass(frozen=True, slots=True)
class _LayerRules:
    """Pre-compiled rules for one config-directory layer and one rule."""

    base: str
    inc: PathSpec | None
    exc: PathSpec | None


@dataclass(frozen=True, slots=True)
class _ChainRules:
    """Pre-compiled selection rules for one ancestor config-layer chain."""

    check_chain: list[_LayerRules]
    check_has_inc: bool
    common_chain: list[_LayerRules]
    common_has_inc: bool


def _spec(patterns: list[str]) -> PathSpec | None:
    """Compile a non-empty pattern list into a PathSpec."""
    return PathSpec.from_lines("gitignore", patterns) if patterns else None


def _own_rules(
    cfg: Config, layered: bool, rule_name: str
) -> tuple[list[str], list[str]]:
    """Return layer-own (unmerged) includes/excludes for `rule_name`."""
    if layered:
        return cfg.layer_rules.get(rule_name, ([], []))
    if rule_name == "common":
        return cfg.common.includes, cfg.common.excludes
    section = cfg.sections.get(rule_name)
    if section is None:
        return [], []
    return list(section.includes), list(section.excludes)


def _chain_rules(
    layers: list[tuple[str, Config]],
    layered: bool,
    rule_name: str,
) -> tuple[list[_LayerRules], list[_LayerRules]]:
    """Build root-to-leaf chain rules using each layer's OWN patterns."""
    check_layers: list[_LayerRules] = []
    common_layers: list[_LayerRules] = []
    for base, cfg in layers:
        inc, exc = _own_rules(cfg, layered, rule_name)
        check_layers.append(_LayerRules(base, _spec(inc), _spec(exc)))
        c_inc, c_exc = _own_rules(cfg, layered, "common")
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


def _chain_enabled(
    chain_layers: list[tuple[str, Config]],
    check_name: str,
    rule_configured: bool,
) -> bool:
    """Return whether ``check_name`` is enabled by the deepest layer in chain."""
    if check_name == "common":
        return True
    if not chain_layers:
        return not rule_configured
    section = chain_layers[-1][1].sections.get(check_name)
    if section is None:
        return not rule_configured
    return bool(getattr(section, "enabled", True))


def _build_chain_rules(
    chain_layers: list[tuple[str, Config]],
    layered: bool,
    check_name: str,
) -> _ChainRules:
    """Compile selection rules and positive-include flags for one chain."""
    check_chain, common_chain = _chain_rules(chain_layers, layered, check_name)
    return _ChainRules(
        check_chain=check_chain,
        check_has_inc=_has_non_negated_pattern(check_chain),
        common_chain=common_chain,
        common_has_inc=_has_non_negated_pattern(common_chain),
    )


def _has_non_negated_pattern(layers: list[_LayerRules]) -> bool:
    """Return whether an includes chain declares any positive pattern."""
    return any(
        layer.inc is not None
        and any(pat.include for pat in layer.inc.patterns if pat.include is not None)
        for layer in layers
    )


@dataclass(slots=True)
class ScanContext:
    """Shared filesystem view and per-rule file selection for a scan."""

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
        """Return a rule's settings section for the config governing rel."""
        return self.config_for(rel).sections.get(name)

    def files_for(self, check_name: str) -> list[str]:
        """Return sorted logical paths selected for one rule or 'common'."""
        cached = self._cache.get(check_name)
        if cached is not None:
            return list(cached)

        layered = bool(self.config.layers)
        by_base = dict(self._layers)
        rule_configured = check_name != "common" and any(
            check_name in cfg.sections for _base, cfg in self._layers
        )
        selected: list[str] = []
        rules_cache: dict[tuple[str, ...], _ChainRules | None] = {}
        for entry in self._entries:
            chain_bases = tuple(self._ancestor_bases(entry.rel))
            if chain_bases not in rules_cache:
                chain_layers = [(b, by_base[b]) for b in chain_bases]
                rules_cache[chain_bases] = (
                    _build_chain_rules(chain_layers, layered, check_name)
                    if _chain_enabled(chain_layers, check_name, rule_configured)
                    else None
                )
            rules = rules_cache[chain_bases]
            if rules is None or not self._is_selected(entry, rules):
                continue
            if entry.is_broken:
                raise ExecutionError(f"broken symlink selected: {entry.rel}")
            selected.append(entry.rel)

        ordered = sorted(dict.fromkeys(selected))
        self._cache[check_name] = ordered
        return list(ordered)

    def _is_selected(self, entry: ScannedEntry, rules: _ChainRules) -> bool:
        """Evaluate six-tier precedence composed across config layers."""
        rel = entry.rel
        if _match_chain(rel, [(layer.base, layer.exc) for layer in rules.check_chain]):
            return False
        if rules.check_has_inc:
            return _match_chain(
                rel, [(layer.base, layer.inc) for layer in rules.check_chain]
            )
        if _match_chain(rel, [(layer.base, layer.exc) for layer in rules.common_chain]):
            return False
        if rules.common_has_inc:
            return _match_chain(
                rel, [(layer.base, layer.inc) for layer in rules.common_chain]
            )
        name = PurePosixPath(rel).name
        return (
            (not entry.is_special)
            and (rel not in self._git_ignored)
            and name != CONFIG_FILENAME
        )

    def unfiltered_paths(self) -> list[str]:
        """Return non-special file paths without common/rule excludes applied."""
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
        if rel == LOCAL_RULES_DIR_REL:
            continue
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
    tuple[tuple[_LayerRules, ...], ...],  # per-rule exclude chains
    tuple[_LayerRules, ...],  # common exclude chain
    tuple[tuple[_LayerRules, ...], ...],  # per-rule include chains
    tuple[_LayerRules, ...],  # common include chain
]


def _pairs_for(
    chain: tuple[_LayerRules, ...], kind: str
) -> tuple[tuple[str, PathSpec | None], ...]:
    """Return `(base, spec)` pairs for non-None layer specs (`inc` or `exc`)."""
    pairs: list[tuple[str, PathSpec | None]] = []
    for layer in chain:
        spec = layer.inc if kind == "inc" else layer.exc
        if spec is not None:
            pairs.append((layer.base, spec))
    return tuple(pairs)


def _dir_excluded_for_all(rel: str, special: bool, prune_rules: _PruneRules) -> bool:
    """Prune `rel` only when NO rule (nor common) can select any descendant of `rel`.

    Mirrors `ScanContext._is_selected` precedence per rule independently via
    on-demand combined-NFA reachability so one rule's rules never cancel another's.
    """
    common_exc = _pairs_for(prune_rules[1], "exc")
    common_inc = _pairs_for(prune_rules[3], "inc")
    return all(
        check_cannot_reach_subtree(
            rel,
            special,
            (
                _pairs_for(exc_chain, "exc"),
                _pairs_for(inc_chain, "inc"),
                common_exc,
                common_inc,
            ),
        )
        for exc_chain, inc_chain in zip(prune_rules[0], prune_rules[2], strict=True)
    )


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
    if item.is_symlink() or outside or in_git:
        # Prune excluded directories (or gitignored symlinks) before descending
        # only when no rule can select any descendant inside them. Plain `.git`
        # directories skip the gitignore probe so explicit includes like
        # `.git/hooks/keep.py` (tier 2 overrides tier-5 gitignore) still work.
        if _dir_excluded_for_all(rel, special, state.prune_rules):
            return
        if (
            (item.is_symlink() or outside)
            and state.ignore_mode != "disabled"
            and dir_ignored_by_pathspec(state.root, rel)
        ):
            return
    next_state = _WalkState(
        root=state.root,
        ancestors=state.ancestors | {key},
        crossed_outside=outside,
        in_git=in_git,
        via_dir_symlink=state.via_dir_symlink or item.is_symlink(),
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
    env = (
        detect_git_environment(root, no_gitignore=False) if git_env is None else git_env
    )
    try:
        root_stat = root.stat()
    except OSError as error:
        raise ExecutionError(f"{root}: {error}") from error

    layers = config.layers or [("", config)]
    layered = bool(config.layers)
    names = ["common", *config.sections]
    check_chains: list[tuple[_LayerRules, ...]] = []
    check_inc_chains: list[tuple[_LayerRules, ...]] = []
    for name in names:
        exc_layers: list[_LayerRules] = []
        inc_layers: list[_LayerRules] = []
        for base, cfg in layers:
            inc, exc = _own_rules(cfg, layered, name)
            exc_layers.append(_LayerRules(base, None, _spec(exc)))
            inc_layers.append(_LayerRules(base, _spec(inc), None))
        check_chains.append(tuple(exc_layers))
        check_inc_chains.append(tuple(inc_layers))
    common_chain = tuple(
        _LayerRules(base, None, _spec(_own_rules(cfg, layered, "common")[1]))
        for base, cfg in layers
    )
    common_inc_chain = tuple(
        _LayerRules(base, _spec(_own_rules(cfg, layered, "common")[0]), None)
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

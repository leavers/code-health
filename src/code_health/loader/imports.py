"""Controlled dynamic importing for authorized rule packages."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from code_health.errors import ConfigError, ExecutionError, UsageError
from code_health.loader.manifest import (
    RULES_PACKAGE,
    Manifest,
    discover_manifests,
    missing_rule_label,
)
from code_health.rules.task import Task

_ADDED_SYS_PATHS: list[str] = []
_ACTIVE_SEARCH_ROOT: str | None = None
_ACTIVE_PKG_DIR: Path | None = None


def _purge_rules_modules() -> None:
    """Evict cached code_health_rules modules so project switches stay clean."""
    prefix = f"{RULES_PACKAGE}."
    stale = [
        name for name in sys.modules if name == RULES_PACKAGE or name.startswith(prefix)
    ]
    for name in stale:
        sys.modules.pop(name, None)
    importlib.invalidate_caches()


def _module_origins(module: ModuleType) -> list[Path]:
    """Return resolved filesystem directories backing a loaded package module."""
    mod_file = getattr(module, "__file__", None)
    if mod_file is not None:
        return [Path(mod_file).resolve().parent]
    mod_path = getattr(module, "__path__", None)
    if mod_path is None:
        return []
    return [Path(entry).resolve() for entry in mod_path]


def _is_cache_stale(search_root: str, expected_pkg_dir: Path) -> bool:
    """Return whether cached rule package modules belong to a different root."""
    if _ACTIVE_SEARCH_ROOT != search_root or _ACTIVE_PKG_DIR != expected_pkg_dir:
        return True
    module = sys.modules.get(RULES_PACKAGE)
    if module is None:
        return False
    origins = _module_origins(module)
    return len(origins) != 1 or origins[0] != expected_pkg_dir


def _position_search_root(target: str) -> None:
    """Ensure logical target is at sys.path[0], replacing prior loader entries."""
    for previous in _ADDED_SYS_PATHS:
        while previous in sys.path:
            sys.path.remove(previous)
    _ADDED_SYS_PATHS.clear()

    if sys.path[:1] == [target]:
        return
    if target in sys.path:
        sys.path.remove(target)
    else:
        _ADDED_SYS_PATHS.append(target)
    sys.path.insert(0, target)


def _activate_search_root(search_root: Path, pkg_dir: Path) -> None:
    """Expose logical search_root on sys.path and evict stale cached modules."""
    global _ACTIVE_SEARCH_ROOT, _ACTIVE_PKG_DIR
    logical_root = str(search_root)
    resolved_pkg_dir = pkg_dir.resolve()
    _position_search_root(logical_root)
    if _is_cache_stale(logical_root, resolved_pkg_dir):
        _purge_rules_modules()
    _ACTIVE_SEARCH_ROOT = logical_root
    _ACTIVE_PKG_DIR = resolved_pkg_dir


def _verify_loaded_origins(name: str, manifest: Manifest, module: ModuleType) -> None:
    """Ensure imported rule and package originated solely from manifest's root."""
    pkg_dir = manifest.path.parent.resolve()
    pkg_module = sys.modules.get(RULES_PACKAGE)
    if pkg_module is not None:
        origins = _module_origins(pkg_module)
        if not origins or any(origin != pkg_dir for origin in origins):
            raise ExecutionError(
                f"rule package {RULES_PACKAGE} imported from unexpected location"
            )

    mod_file = getattr(module, "__file__", None)
    if mod_file is None or not Path(mod_file).resolve().is_relative_to(
        manifest.path.resolve()
    ):
        raise ExecutionError(
            f"rule {name} imported from unexpected location: {mod_file}"
        )


def _load_one(name: str, manifest: Manifest) -> type[Task[Any]]:
    """Import one validated rule module and return its concrete Task subclass."""
    existing = sys.modules.get(manifest.import_path)
    if existing is not None:
        mod_file = getattr(existing, "__file__", None)
        if mod_file is None or not Path(mod_file).resolve().is_relative_to(
            manifest.path.resolve()
        ):
            _purge_rules_modules()

    try:
        module = importlib.import_module(manifest.import_path)
    except ConfigError, UsageError:
        raise
    except Exception as error:
        raise ExecutionError(f"failed to load rule {name}: {error}") from error

    _verify_loaded_origins(name, manifest, module)

    rule_cls = getattr(module, "Rule", None)
    if (
        not isinstance(rule_cls, type)
        or not issubclass(rule_cls, Task)
        or rule_cls is Task
    ):
        raise ExecutionError(f"rule {name} must expose a Rule(Task) subclass")
    if not isinstance(getattr(rule_cls, "options_type", None), type):
        raise ExecutionError(f"rule {name} has invalid options_type")
    return rule_cls


def discover(repo: Path) -> dict[str, Manifest]:
    """Discover rule manifests for repo without importing any rule code."""
    return discover_manifests(repo)


def load_rules(repo: Path, names: tuple[str, ...]) -> dict[str, type[Task[Any]]]:
    """Import authorized rule classes by manifest id, preserving requested order."""
    if not names:
        return {}
    ordered = tuple(dict.fromkeys(names))
    manifests = discover(repo)
    for name in ordered:
        if name not in manifests:
            raise UsageError(f"unknown rule {missing_rule_label(name, manifests)}")
        if not (manifests[name].path / "rule.py").is_file():
            raise ConfigError(f"rule {name} is missing rule.py")

    first = manifests[ordered[0]]
    pkg_dir = first.path.parent
    if not (pkg_dir / "__init__.py").is_file():
        raise ConfigError(f"rule package {RULES_PACKAGE} is missing __init__.py")
    _activate_search_root(first.search_root, pkg_dir)
    return {name: _load_one(name, manifests[name]) for name in ordered}

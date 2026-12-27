"""Centralized on-demand preflight checks before running rule tasks."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from code_health.core.errors import ConfigError, UsageError
from code_health.loader import Manifest
from code_health.paths.git import GitEnvironment as GitEnvironment
from code_health.paths.git import detect_git_environment as detect_git_environment


@dataclass(frozen=True, slots=True)
class PreflightRequest:
    """Options governing preflight validation."""

    requested: tuple[str, ...] = ()
    allow_rules: bool = False
    no_gitignore: bool = False
    disabled: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class PreflightState:
    """Validated rule selection and environment probes."""

    selected: tuple[str, ...]
    git_env: GitEnvironment


def resolve_selected_rules(
    configured: tuple[str, ...],
    manifests: dict[str, Manifest],
    requested: tuple[str, ...],
) -> tuple[str, ...]:
    """Validate requested and configured rule names against discovered manifests."""
    configured_set = set(configured)
    for name in requested:
        if name not in manifests:
            raise UsageError(f"unknown rule {name}")

    if not configured:
        raise ConfigError("no rules configured in .code-health.toml")

    for name in configured:
        if name not in manifests:
            raise UsageError(f"unknown rule {name}")

    if not requested:
        return configured

    selected: list[str] = []
    for name in requested:
        if name not in configured_set:
            raise UsageError(f"rule {name} is not configured in .code-health.toml")
        if name not in selected:
            selected.append(name)
    return tuple(selected)


def run_preflight(
    target: Path,
    configured: tuple[str, ...],
    manifests: dict[str, Manifest],
    request: PreflightRequest | None = None,
) -> PreflightState:
    """Run centralized preflight validation before importing or executing rules."""
    req = request or PreflightRequest()
    selected = resolve_selected_rules(configured, manifests, req.requested)

    if req.requested:
        for name in selected:
            if name in req.disabled:
                raise UsageError(f"rule {name} is disabled")
    else:
        selected = tuple(name for name in selected if name not in req.disabled)

    if selected and not req.allow_rules:
        joined = ", ".join(selected)
        raise UsageError(f"rules ({joined}) require --allow-rules")

    git_env = detect_git_environment(target, req.no_gitignore)
    return PreflightState(selected=selected, git_env=git_env)

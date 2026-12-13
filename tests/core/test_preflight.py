"""Tests for centralized preflight checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_health.core.config import BUILTIN_CHECKS, parse_config
from code_health.core.errors import ConfigError, GitError, UsageError
from code_health.preflight import (
    PreflightRequest,
    detect_git_environment,
    resolve_selected_checks,
    run_preflight,
)

from ..support import gtk


def test_resolve_selected_checks_respects_defaults_and_enabled_flags() -> None:
    config = parse_config({"readability": {"enabled": False}})
    selected = resolve_selected_checks(config, ())

    assert "readability" not in selected
    assert "gtk-rules" not in selected
    assert len(selected) == len(BUILTIN_CHECKS) - 2


def test_resolve_selected_checks_rejects_unknown_name() -> None:
    config = parse_config({})
    with pytest.raises(UsageError, match="unknown check"):
        resolve_selected_checks(config, ("nope",))


def test_custom_checks_require_allow_flag_only_when_selected_and_enabled() -> None:
    config = parse_config(
        {
            "custom-checks": {
                "arch": {"command": ["echo", "ok"]},
                "disabled-custom": {"command": ["echo"], "enabled": False},
            }
        }
    )

    run_preflight(
        Path("."),
        config,
        PreflightRequest(requested=("readability",), no_gitignore=True),
    )

    with pytest.raises(UsageError, match="--allow-custom-checks"):
        run_preflight(Path("."), config, PreflightRequest(no_gitignore=True))

    state = run_preflight(
        Path("."),
        config,
        PreflightRequest(
            requested=("arch",), allow_custom_checks=True, no_gitignore=True
        ),
    )
    assert state.selected == ("arch",)


def test_gtk_tools_preflight_follows_three_state_and_selection(monkeypatch) -> None:
    monkeypatch.setattr("code_health.preflight.shutil.which", lambda _name: None)

    enabled_cfg = parse_config({"gtk-rules": gtk()})
    with pytest.raises(ConfigError, match="blueprint-compiler"):
        run_preflight(
            Path("."),
            enabled_cfg,
            PreflightRequest(requested=("gtk-rules",), no_gitignore=True),
        )

    run_preflight(
        Path("."),
        enabled_cfg,
        PreflightRequest(requested=("readability",), no_gitignore=True),
    )

    disabled_cfg = parse_config({"gtk-rules": gtk(enabled=False)})
    state = run_preflight(
        Path("."),
        disabled_cfg,
        PreflightRequest(requested=("gtk-rules",), no_gitignore=True),
    )
    assert state.selected == ()


def test_detect_git_environment_four_scenarios(tmp_path: Path, monkeypatch) -> None:
    disabled = detect_git_environment(tmp_path, no_gitignore=True)
    assert disabled.mode == "disabled"

    monkeypatch.setattr("code_health.preflight.shutil.which", lambda _name: None)
    plain = detect_git_environment(tmp_path, no_gitignore=False)
    assert plain.mode == "no-git"
    assert plain.error is None

    (tmp_path / ".git").mkdir()
    missing_git = detect_git_environment(tmp_path, no_gitignore=False)
    assert missing_git.mode == "git-missing"
    assert missing_git.error is not None

    monkeypatch.setattr(
        "code_health.preflight.shutil.which", lambda _name: "/usr/bin/git"
    )
    (tmp_path / ".git" / "HEAD").write_text("corrupt", encoding="utf-8")
    with pytest.raises(GitError):
        detect_git_environment(tmp_path, no_gitignore=False)

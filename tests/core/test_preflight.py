"""Tests for centralized preflight checks."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_health.core.errors import ConfigError, GitError, UsageError
from code_health.loader import Manifest
from code_health.preflight import (
    PreflightRequest,
    detect_git_environment,
    resolve_selected_rules,
    run_preflight,
)


def _manifest(rule_id: str, tmp_path: Path) -> Manifest:
    module_name = rule_id.replace("-", "_")
    return Manifest(
        id=rule_id,
        module_name=module_name,
        api_version=1,
        description=f"{rule_id} description",
        path=tmp_path / "code_health_rules" / module_name,
        search_root=tmp_path,
    )


def test_resolve_selected_rules_preserves_declaration_order(tmp_path: Path) -> None:
    manifests = {
        "alpha": _manifest("alpha", tmp_path),
        "beta": _manifest("beta", tmp_path),
        "gamma": _manifest("gamma", tmp_path),
    }

    assert resolve_selected_rules(("gamma", "alpha"), manifests, ()) == (
        "gamma",
        "alpha",
    )
    assert resolve_selected_rules(
        ("gamma", "alpha"), manifests, ("alpha", "alpha")
    ) == ("alpha",)


def test_resolve_selected_rules_rejects_unknown_unconfigured_and_empty(
    tmp_path: Path,
) -> None:
    manifests = {
        "alpha": _manifest("alpha", tmp_path),
        "beta": _manifest("beta", tmp_path),
    }

    with pytest.raises(ConfigError, match="no rules configured"):
        resolve_selected_rules((), manifests, ())

    with pytest.raises(UsageError, match="unknown rule nope"):
        resolve_selected_rules((), manifests, ("nope",))

    with pytest.raises(UsageError, match="unknown rule missing"):
        resolve_selected_rules(("missing",), manifests, ())

    with pytest.raises(UsageError, match="not configured"):
        resolve_selected_rules(("alpha",), manifests, ("beta",))


def test_run_preflight_requires_allow_rules_flag(tmp_path: Path) -> None:
    manifests = {
        "alpha": _manifest("alpha", tmp_path),
        "beta": _manifest("beta", tmp_path),
    }

    with pytest.raises(UsageError, match=r"rules \(alpha\) require --allow-rules"):
        run_preflight(
            tmp_path,
            ("alpha", "beta"),
            manifests,
            PreflightRequest(no_gitignore=True, disabled=frozenset({"beta"})),
        )

    all_disabled = run_preflight(
        tmp_path,
        ("beta",),
        manifests,
        PreflightRequest(no_gitignore=True, disabled=frozenset({"beta"})),
    )
    assert all_disabled.selected == ()

    with pytest.raises(UsageError, match="rule beta is disabled"):
        run_preflight(
            tmp_path,
            ("alpha", "beta"),
            manifests,
            PreflightRequest(
                requested=("beta",),
                no_gitignore=True,
                disabled=frozenset({"beta"}),
            ),
        )

    with pytest.raises(UsageError, match="unknown rule missing"):
        run_preflight(
            tmp_path,
            ("beta", "missing"),
            manifests,
            PreflightRequest(no_gitignore=True, disabled=frozenset({"beta"})),
        )

    state = run_preflight(
        tmp_path,
        ("alpha",),
        manifests,
        PreflightRequest(allow_rules=True, no_gitignore=True),
    )
    assert state.selected == ("alpha",)
    assert state.git_env.mode == "disabled"


def test_detect_git_environment_scenarios(tmp_path: Path, monkeypatch) -> None:
    disabled = detect_git_environment(tmp_path, no_gitignore=True)
    assert disabled.mode == "disabled"

    monkeypatch.setattr("code_health.paths.git.shutil.which", lambda _name: None)
    plain = detect_git_environment(tmp_path, no_gitignore=False)
    assert plain.mode == "no-git"
    assert plain.error is None

    (tmp_path / ".git").mkdir()
    missing_git = detect_git_environment(tmp_path, no_gitignore=False)
    assert missing_git.mode == "git-missing"
    assert missing_git.error is not None

    monkeypatch.setattr(
        "code_health.paths.git.shutil.which", lambda _name: "/usr/bin/git"
    )
    (tmp_path / ".git" / "HEAD").write_text("corrupt", encoding="utf-8")
    with pytest.raises(GitError):
        detect_git_environment(tmp_path, no_gitignore=False)


def test_detect_git_environment_real_repo(tmp_path: Path) -> None:
    subprocess.run(
        ["git", "init", str(tmp_path)],
        check=True,
        capture_output=True,
    )
    state = detect_git_environment(tmp_path, no_gitignore=False)
    assert state.mode == "git"
    assert state.git_executable is not None

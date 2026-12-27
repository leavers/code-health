"""Tests for CLI parsing, authorization, reporting, and repeated runs."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from code_health.cli import main, parse_args
from code_health.core.errors import GitError
from code_health.core.report import Report, build_report, exit_code, render_human
from code_health.rules import Blocker, Coverage, Result

from ..support import (
    blocker_rule_source,
    isolated_loader_state,
    write_rule_package,
    write_rules_root,
    write_sentinel_init,
)


@pytest.fixture(autouse=True)
def _isolate_sys_state() -> object:
    with isolated_loader_state():
        yield


def _run_json(repo: Path, capsys) -> tuple[int, dict]:
    rc = main(
        [
            "check",
            str(repo),
            "--allow-rules",
            "--no-gitignore",
            "--jobs",
            "2",
            "--format",
            "json",
        ]
    )
    return rc, json.loads(capsys.readouterr().out)


def test_parse_args_commands_and_flags() -> None:
    assert parse_args([]).command == "check"
    dir_opts = parse_args(["."])
    assert dir_opts.command == "check"
    assert dir_opts.path == Path(".")

    list_opts = parse_args(["list", "../repo"])
    assert list_opts.command == "list"
    assert list_opts.path == Path("../repo")

    check_opts = parse_args(
        [
            "check",
            "alpha",
            "beta",
            ".",
            "--no-gitignore",
            "--allow-rules",
            "--jobs=2",
            "--format",
            "json",
        ]
    )
    assert check_opts.command == "check"
    assert check_opts.checks == ["alpha", "beta"]
    assert check_opts.path == Path(".")
    assert check_opts.no_gitignore is True
    assert check_opts.allow_rules is True
    assert check_opts.jobs == 2
    assert check_opts.format == "json"


def test_removed_legacy_options_exit_two(capsys) -> None:
    assert main(["--base", "main"]) == 2
    assert "--base" in capsys.readouterr().err
    assert main(["--metrics", "alpha"]) == 2
    assert main(["--allow-custom-checks"]) == 2


def test_help_and_list_do_not_import_rules(tmp_path: Path, capsys) -> None:
    sentinel = tmp_path / "executed.txt"
    rule_dir = write_rule_package(
        tmp_path,
        "alpha-rule",
        "raise RuntimeError('must not import on list')\n",
        description="Alpha rule",
    )
    write_sentinel_init(rule_dir, sentinel)
    (tmp_path / ".code-health.toml").write_text("[alpha-rule]\n", encoding="utf-8")

    assert main(["--help"]) == 0
    assert "--allow-rules" in capsys.readouterr().out

    assert main(["list", str(tmp_path)]) == 0
    list_out = capsys.readouterr().out
    assert "alpha-rule" in list_out
    assert "configured" in list_out
    assert not sentinel.exists()


def test_list_missing_rule_and_unrelated_env_package_exit_two(
    tmp_path: Path, capsys
) -> None:
    env_root = tmp_path / "env_rules"
    env_dir = write_rules_root(env_root, "env-rule")
    sentinel = tmp_path / "env_executed.txt"
    write_sentinel_init(env_dir, sentinel)
    sys.path.insert(0, str(env_root))

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".code-health.toml").write_text("[env-rule]\n", encoding="utf-8")

    assert main(["list", str(repo)]) == 2
    captured = capsys.readouterr()
    assert "env-rule" in captured.out
    assert "missing" in captured.err
    assert not sentinel.exists()

    assert main(["check", str(repo), "--allow-rules", "--no-gitignore"]) == 2
    assert "unknown rule env-rule" in capsys.readouterr().err
    assert not sentinel.exists()


def test_incompatible_manifest_and_missing_rule_py_exit_two(
    tmp_path: Path, capsys
) -> None:
    bad_manifest_repo = tmp_path / "bad_manifest"
    rule_dir = write_rule_package(bad_manifest_repo, "alpha-rule")
    (rule_dir / "rule.toml").write_text(
        'id = "alpha-rule"\napi-version = 2\ndescription = "Old"\n',
        encoding="utf-8",
    )
    (bad_manifest_repo / ".code-health.toml").write_text(
        "[alpha-rule]\n", encoding="utf-8"
    )
    assert main(["list", str(bad_manifest_repo)]) == 2
    assert "incompatible api-version" in capsys.readouterr().err
    assert main(["check", str(bad_manifest_repo), "--allow-rules"]) == 2
    assert "incompatible api-version" in capsys.readouterr().err

    missing_py_repo = tmp_path / "missing_py"
    missing_dir = write_rule_package(missing_py_repo, "alpha-rule")
    (missing_dir / "rule.py").unlink()
    (missing_py_repo / ".code-health.toml").write_text(
        "[alpha-rule]\n", encoding="utf-8"
    )
    assert main(["check", str(missing_py_repo), "--allow-rules", "--no-gitignore"]) == 2
    assert "missing rule.py" in capsys.readouterr().err


def test_no_config_and_unauthorized_fail_without_importing(
    tmp_path: Path, capsys
) -> None:
    sentinel = tmp_path / "executed.txt"
    rule_dir = write_rule_package(tmp_path, "alpha-rule")
    write_sentinel_init(rule_dir, sentinel)

    assert main(["check", str(tmp_path), "--no-gitignore", "--allow-rules"]) == 2
    assert "no rules configured" in capsys.readouterr().err
    assert not sentinel.exists()

    (tmp_path / ".code-health.toml").write_text("[alpha-rule]\n", encoding="utf-8")
    assert main(["check", str(tmp_path), "--no-gitignore"]) == 2
    assert "--allow-rules" in capsys.readouterr().err
    assert not sentinel.exists()


def test_jobs_validation_and_unknown_rule_exit_two(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["--jobs", "0"]) == 2
    assert main(["--jobs", "abc"]) == 2
    assert main(["nope"]) == 2
    assert main(["check", str(tmp_path / "missing")]) == 2


def test_report_exit_codes_order_and_json_contract() -> None:
    clean = build_report("check", "/repo", {"z-rule": Result()})
    assert clean.status == "clean"
    assert exit_code(clean) == 0
    assert render_human(clean) == ""

    failed = build_report(
        "check",
        "/repo",
        {
            "z-rule": Result(
                blockers=[
                    Blocker(rule="size", message="too long", path="b.py", line=10),
                    Blocker(rule="cx", message="too complex", path="a.py", line=2),
                ]
            ),
            "a-rule": Result(),
        },
    )
    failed.descriptions = {"z-rule": "Size rule"}
    assert failed.status == "failed"
    assert exit_code(failed) == 1
    payload = json.loads(failed.to_json())
    assert list(payload["blockers"]) == ["z-rule", "a-rule"]
    assert payload["blockers"]["z-rule"][0]["path"] == "a.py"
    human = render_human(failed)
    assert "z-rule — Size rule" in human
    assert "[blocker]" in human

    incomplete = build_report(
        "check",
        "/repo",
        {"alpha": Result(coverage=Coverage(missing=["a.py"]))},
    )
    assert incomplete.status == "incomplete"
    assert exit_code(incomplete) == 4


def test_cli_exit_four_on_runtime_git_or_output_error(
    tmp_path: Path, monkeypatch
) -> None:
    write_rule_package(tmp_path, "alpha-rule")
    (tmp_path / ".code-health.toml").write_text("[alpha-rule]\n", encoding="utf-8")

    def raise_git(*_args, **_kwargs):
        raise GitError("broken repo")

    monkeypatch.setattr("code_health.cli.run_preflight", raise_git)
    assert main(["check", str(tmp_path), "--allow-rules"]) == 4

    monkeypatch.undo()
    assert (
        main(
            [
                "check",
                str(tmp_path),
                "--allow-rules",
                "--no-gitignore",
                "--output",
                "/nonexistent-dir-xyz/report.json",
            ]
        )
        == 4
    )
    assert isinstance(Report("check", ".", "clean", {}), Report)


def test_repeated_main_across_projects_and_declaration_order(
    tmp_path: Path, capsys
) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    ext_b = tmp_path / "ext_b"
    (repo_b / ".code-health").mkdir(parents=True)

    write_rule_package(repo_a, "z-rule", blocker_rule_source("from-A"))
    write_rule_package(repo_a, "a-rule")
    (repo_a / ".code-health.toml").write_text(
        "[z-rule]\n\n[a-rule]\n", encoding="utf-8"
    )

    write_rules_root(ext_b, "z-rule", blocker_rule_source("from-B"))
    (repo_b / ".code-health" / "rules").symlink_to(ext_b)
    (repo_b / ".code-health.toml").write_text("[z-rule]\n", encoding="utf-8")

    rc_a, payload_a = _run_json(repo_a, capsys)
    assert rc_a == 1
    assert list(payload_a["blockers"]) == ["z-rule", "a-rule"]
    assert payload_a["blockers"]["z-rule"][0]["message"] == "from-A"

    rc_b, payload_b = _run_json(repo_b, capsys)
    assert rc_b == 1
    assert payload_b["blockers"]["z-rule"][0]["message"] == "from-B"


def test_disabled_rule_behavior_and_preflight_hook(tmp_path: Path, capsys) -> None:
    write_rule_package(
        tmp_path,
        "alpha-rule",
        rule_source=(
            "from code_health.rules import ConfigError, Result, Task\n\n\n"
            "class Rule(Task):\n"
            "    def preflight(self, ctx):\n"
            "        raise ConfigError('missing external tool')\n\n"
            "    def run(self, ctx):\n"
            "        return Result()\n"
        ),
    )
    (tmp_path / ".code-health.toml").write_text(
        "[alpha-rule]\nenabled = false\n", encoding="utf-8"
    )

    assert main(["check", str(tmp_path), "--allow-rules", "--no-gitignore"]) == 0
    assert "All checks passed!" in capsys.readouterr().out

    assert (
        main(["check", "alpha-rule", str(tmp_path), "--allow-rules", "--no-gitignore"])
        == 2
    )
    assert "disabled" in capsys.readouterr().err

    (tmp_path / ".code-health.toml").write_text("[alpha-rule]\n", encoding="utf-8")
    assert main(["check", str(tmp_path), "--allow-rules", "--no-gitignore"]) == 2
    assert "missing external tool" in capsys.readouterr().err

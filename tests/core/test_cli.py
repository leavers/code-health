"""Tests for CLI parsing, reporting, and exit codes."""

from __future__ import annotations

import json
from pathlib import Path

from code_health.cli import main, parse_args
from code_health.core.errors import GitError
from code_health.core.models import Blocker, CheckResult, Coverage
from code_health.core.report import Report, build_report, exit_code, render_human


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
            "readability",
            "duplication",
            ".",
            "--no-gitignore",
            "--allow-custom-checks",
            "--jobs=2",
            "--format",
            "json",
        ]
    )
    assert check_opts.command == "check"
    assert check_opts.checks == ["readability", "duplication"]
    assert check_opts.path == Path(".")
    assert check_opts.no_gitignore is True
    assert check_opts.allow_custom_checks is True
    assert check_opts.jobs == 2
    assert check_opts.format == "json"


def test_removed_legacy_options_exit_two(capsys) -> None:
    assert main(["--base", "main"]) == 2
    assert "--base" in capsys.readouterr().err
    assert main(["--metrics", "readability"]) == 2


def test_help_and_list_commands(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".code-health.toml").write_text(
        '[custom-checks.my-arch]\ncommand = ["echo", "hi"]\n',
        encoding="utf-8",
    )
    assert main(["--help"]) == 0
    help_out = capsys.readouterr().out
    assert "readability" in help_out
    assert "--allow-custom-checks" in help_out

    assert main(["list"]) == 0
    list_out = capsys.readouterr().out
    assert "readability" in list_out
    assert "my-arch" in list_out


def test_jobs_validation_and_unknown_check_exit_two(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["--jobs", "0"]) == 2
    assert main(["--jobs", "abc"]) == 2
    assert main(["nope"]) == 2
    assert main(["check", str(tmp_path / "missing")]) == 2


def test_report_exit_codes_and_json_contract() -> None:
    clean = build_report("check", "/repo", {"readability": CheckResult()})
    assert clean.status == "clean"
    assert exit_code(clean) == 0
    assert render_human(clean) == ""

    failed = build_report(
        "check",
        "/repo",
        {
            "readability": CheckResult(
                blockers=[
                    Blocker(
                        rule="function-size", message="too long", path="b.py", line=10
                    ),
                    Blocker(
                        rule="complexity", message="too complex", path="a.py", line=2
                    ),
                ]
            )
        },
    )
    assert failed.status == "failed"
    assert exit_code(failed) == 1
    payload = json.loads(failed.to_json())
    assert set(payload) >= {"version", "status", "blockers", "errors"}
    assert "candidates" not in payload
    assert "range" not in payload
    assert payload["blockers"]["readability"][0]["path"] == "a.py"
    assert "[blocker]" in render_human(failed)

    incomplete = build_report(
        "check",
        "/repo",
        {"readability": CheckResult(coverage=Coverage(missing=["a.py"]))},
    )
    assert incomplete.status == "incomplete"
    assert exit_code(incomplete) == 4


def test_cli_exit_four_on_runtime_git_or_output_error(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)

    def raise_git(*_args, **_kwargs):
        raise GitError("broken repo")

    monkeypatch.setattr("code_health.cli.run_preflight", raise_git)
    assert main(["check"]) == 4

    monkeypatch.undo()
    assert main(["--output", "/nonexistent-dir-xyz/report.json"]) == 4
    assert isinstance(Report("check", ".", "clean", {}), Report)


def test_cli_check_end_to_end_exit_codes_and_custom_gate(
    tmp_path: Path, capsys
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "extra.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "src" / "clean.py").write_text(
        '"""Doc."""\n\n\ndef ok() -> int:\n    """Return one."""\n    return 1\n',
        encoding="utf-8",
    )
    assert main(["check", str(tmp_path), "--no-gitignore"]) == 0
    assert "All checks passed!" in capsys.readouterr().out

    (tmp_path / "src" / "bad.py").write_text(
        "def nope():\n    return 1\n", encoding="utf-8"
    )
    assert main(["check", str(tmp_path), "--no-gitignore"]) == 1
    assert "[blocker]" in capsys.readouterr().out

    (tmp_path / ".code-health.toml").write_text(
        '[custom-checks.ext]\ncommand = ["echo", "hi"]\n', encoding="utf-8"
    )
    assert main(["check", str(tmp_path), "--no-gitignore"]) == 2
    assert "--allow-custom-checks" in capsys.readouterr().err

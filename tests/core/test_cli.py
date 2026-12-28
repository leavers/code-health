"""Tests for CLI parsing, authorization, reporting, and repeated runs."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_health.cli import main, parse_args
from code_health.core.report import Report, build_report, exit_code, render_human
from code_health.errors import GitError
from code_health.rules import Blocker, Coverage, Result

from ..support import (
    blocker_rule_source,
    isolated_loader_state,
    write_replacing_rule,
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


@pytest.mark.parametrize(
    ("command", "configured"),
    [
        (["list"], "old-rule"),
        (["check"], "old-rule"),
        (["check", "old-rule"], "new-rule"),
        (["old-rule"], "new-rule"),
    ],
)
def test_replaced_rule_exits_two_without_importing(
    tmp_path: Path, capsys, command: list[str], configured: str
) -> None:
    sentinel = tmp_path / "imported.txt"
    rule_dir = write_replacing_rule(tmp_path, "new-rule", replaces="old-rule")
    write_sentinel_init(rule_dir, sentinel)
    (tmp_path / ".code-health.toml").write_text(f"[{configured}]\n")

    assert main([*command, str(tmp_path), "--allow-rules"]) == 2
    assert "old-rule (replaced by new-rule)" in capsys.readouterr().err
    assert not sentinel.exists()


def test_deployed_rule_takes_priority_over_replacement_hint(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    monkeypatch.setenv("CODE_HEALTH_SERIAL", "1")
    write_replacing_rule(tmp_path, "new-rule", replaces="old-rule")
    write_rule_package(tmp_path, "old-rule", blocker_rule_source("original"))
    (tmp_path / ".code-health.toml").write_text("[old-rule]\n")

    assert main(["list", str(tmp_path)]) == 0
    assert "old-rule (configured)" in capsys.readouterr().out
    assert main(["check", "old-rule", str(tmp_path), "--allow-rules"]) == 1
    assert "original" in capsys.readouterr().out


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


def test_render_human_escapes_line_breaks_only_in_blocker_path() -> None:
    path = "目录\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029/é.py"
    blocker = Blocker("size", "first\nsecond", path=path, line=2, column=3)
    report = build_report("check", "/repo", {"size": Result(blockers=[blocker])})

    escaped = r"目录\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029/é.py"
    assert f"[blocker] size {escaped}:2:3: first\nsecond" in render_human(report)
    assert json.loads(report.to_json())["blockers"]["size"][0]["path"] == path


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


@pytest.mark.parametrize("jobs", ["1", "2"])
def test_subprocess_rule_system_exit_zero_emits_incomplete_report(
    tmp_path: Path, jobs: str
) -> None:
    write_rule_package(
        tmp_path,
        "exit-rule",
        rule_source=(
            "from code_health.rules import Task\n\n\n"
            "class Rule(Task):\n"
            "    def run(self, ctx):\n"
            "        raise SystemExit(0)\n"
        ),
    )
    write_rule_package(tmp_path, "ok-rule")
    (tmp_path / ".code-health.toml").write_text(
        "[exit-rule]\n\n[ok-rule]\n", encoding="utf-8"
    )
    env = os.environ.copy()
    env.pop("CODE_HEALTH_SERIAL", None)
    src_root = Path(__file__).resolve().parents[2] / "src"
    env["PYTHONPATH"] = str(src_root)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; from code_health.cli import main; "
                "raise SystemExit(main(sys.argv[1:]))"
            ),
            "check",
            str(tmp_path),
            "--allow-rules",
            "--no-gitignore",
            "--jobs",
            jobs,
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 4, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    payload = json.loads(proc.stdout)
    assert payload["status"] == "incomplete"
    assert list(payload["blockers"]) == ["exit-rule", "ok-rule"]
    assert any("exited unexpectedly" in err for err in payload["errors"])


@pytest.mark.parametrize(
    "phase,rule_source",
    [
        ("import", "raise SystemExit(0)\n"),
        (
            "config",
            (
                "from dataclasses import dataclass\n"
                "from code_health.rules import Options, Result, Task\n\n"
                "@dataclass\n"
                "class Settings(Options):\n"
                "    def validate(self):\n"
                "        raise SystemExit(0)\n\n"
                "class Rule(Task):\n"
                "    options_type = Settings\n"
                "    def run(self, ctx):\n"
                "        return Result()\n"
            ),
        ),
        (
            "init",
            (
                "from code_health.rules import Result, Task\n\n"
                "class Rule(Task):\n"
                "    def __init__(self):\n"
                "        raise SystemExit(0)\n"
                "    def run(self, ctx):\n"
                "        return Result()\n"
            ),
        ),
        (
            "preflight",
            (
                "from code_health.rules import Result, Task\n\n"
                "class Rule(Task):\n"
                "    def preflight(self, ctx):\n"
                "        raise SystemExit(0)\n"
                "    def run(self, ctx):\n"
                "        return Result()\n"
            ),
        ),
    ],
)
def test_rule_system_exit_during_load_config_init_preflight_returns_four(
    tmp_path: Path,
    capsys,
    phase: str,
    rule_source: str,
) -> None:
    repo = tmp_path / phase
    write_rule_package(repo, "exit-rule", rule_source=rule_source)
    (repo / ".code-health.toml").write_text("[exit-rule]\n", encoding="utf-8")
    rc = main(["check", str(repo), "--allow-rules", "--no-gitignore", "--jobs", "1"])
    assert rc == 4
    err = capsys.readouterr().err
    assert "exited unexpectedly" in err


def test_cli_preserves_keyboard_interrupt_as_interrupted(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    def raise_interrupt(_options: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr("code_health.cli.run", raise_interrupt)
    assert main(["check", str(tmp_path)]) == 4
    assert "interrupted" in capsys.readouterr().err


def _default_disabled_source(run_sentinel: Path) -> str:
    return (
        "from dataclasses import dataclass\n"
        "from pathlib import Path\n"
        "from code_health.rules import Options, Result, Task\n\n"
        "@dataclass\n"
        "class Settings(Options):\n"
        "    enabled: bool = False\n\n"
        "class Rule(Task):\n"
        "    options_type = Settings\n"
        "    def run(self, ctx):\n"
        f"        Path({str(run_sentinel)!r}).write_text('ran')\n"
        "        return Result()\n"
    )


def test_explicit_selection_skips_unselected_import_and_hooks(
    tmp_path: Path, capsys
) -> None:
    broken_sentinel = tmp_path / "broken_imported.txt"
    off_sentinel = tmp_path / "default_off_imported.txt"
    off_ran = tmp_path / "default_off_ran.txt"
    write_rule_package(tmp_path, "ok-rule")
    broken_dir = write_rule_package(
        tmp_path, "broken-rule", "raise RuntimeError('must not import')\n"
    )
    write_sentinel_init(broken_dir, broken_sentinel)
    (broken_dir / "rule.py").unlink()
    off_dir = write_rule_package(
        tmp_path, "default-off", _default_disabled_source(off_ran)
    )
    write_sentinel_init(off_dir, off_sentinel)
    (tmp_path / ".code-health.toml").write_text(
        "[ok-rule]\n\n[broken-rule]\nunknown-opt = 1\n\n[default-off]\n",
        encoding="utf-8",
    )

    assert (
        main(["check", "ok-rule", str(tmp_path), "--allow-rules", "--no-gitignore"])
        == 0
    )
    assert not broken_sentinel.exists()
    assert not off_sentinel.exists()
    assert not off_ran.exists()

    # Preflight still validates manifests for all configured rules.
    (broken_dir / "rule.toml").unlink()
    assert (
        main(["check", "ok-rule", str(tmp_path), "--allow-rules", "--no-gitignore"])
        == 2
    )
    assert "unknown rule broken-rule" in capsys.readouterr().err


def test_globally_disabled_rules_skip_import_and_reject_explicit(
    tmp_path: Path, capsys
) -> None:
    off_sentinel = tmp_path / "off_imported.txt"
    nested_sentinel = tmp_path / "nested_off_imported.txt"
    write_rule_package(tmp_path, "ok-rule")
    off_dir = write_rule_package(tmp_path, "off-rule")
    write_sentinel_init(off_dir, off_sentinel)
    (off_dir / "rule.py").unlink()
    nested_dir = write_rule_package(tmp_path, "nested-off")
    write_sentinel_init(nested_dir, nested_sentinel)
    (nested_dir / "rule.py").unlink()
    (tmp_path / ".code-health.toml").write_text(
        "[ok-rule]\n\n[off-rule]\nenabled = false\n", encoding="utf-8"
    )
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        "[off-rule]\nlimit = 2\n\n[nested-off]\nenabled = false\n", encoding="utf-8"
    )

    assert main(["check", str(tmp_path), "--no-gitignore"]) == 2
    auth_err = capsys.readouterr().err
    assert "ok-rule" in auth_err
    assert "off-rule" not in auth_err
    assert "nested-off" not in auth_err

    assert main(["check", str(tmp_path), "--allow-rules", "--no-gitignore"]) == 0
    assert not off_sentinel.exists()
    assert not nested_sentinel.exists()

    for rule_name in ("off-rule", "nested-off"):
        assert (
            main(["check", rule_name, str(tmp_path), "--allow-rules", "--no-gitignore"])
            == 2
        )
        assert "disabled" in capsys.readouterr().err
    assert not off_sentinel.exists()
    assert not nested_sentinel.exists()


def test_nested_only_and_reenabled_rules_run(tmp_path: Path, capsys) -> None:
    write_rule_package(tmp_path, "reenabled-rule", blocker_rule_source("re-on"))
    write_rule_package(tmp_path, "nested-only", blocker_rule_source("nested"))
    (tmp_path / ".code-health.toml").write_text(
        "[reenabled-rule]\nenabled = false\n", encoding="utf-8"
    )
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        "[reenabled-rule]\nenabled = true\n\n[nested-only]\n", encoding="utf-8"
    )

    rc, payload = _run_json(tmp_path, capsys)
    assert rc == 1
    assert list(payload["blockers"]) == ["reenabled-rule", "nested-only"]


def test_default_disabled_rule_skipped_and_rejected_explicitly(
    tmp_path: Path, capsys
) -> None:
    ran = tmp_path / "ran.txt"
    write_rule_package(tmp_path, "default-off", _default_disabled_source(ran))
    (tmp_path / ".code-health.toml").write_text("[default-off]\n", encoding="utf-8")

    assert main(["check", str(tmp_path), "--allow-rules", "--no-gitignore"]) == 0
    assert not ran.exists()

    assert (
        main(["check", "default-off", str(tmp_path), "--allow-rules", "--no-gitignore"])
        == 2
    )
    assert "disabled" in capsys.readouterr().err
    assert not ran.exists()


def test_unselected_invalid_enabled_type_rejected_without_import(
    tmp_path: Path, capsys
) -> None:
    ok_sentinel = tmp_path / "ok.txt"
    other_sentinel = tmp_path / "other.txt"
    write_sentinel_init(write_rule_package(tmp_path, "ok-rule"), ok_sentinel)
    write_sentinel_init(write_rule_package(tmp_path, "other-rule"), other_sentinel)
    (tmp_path / ".code-health.toml").write_text(
        '[ok-rule]\n\n[other-rule]\nenabled = "false"\n', encoding="utf-8"
    )

    assert (
        main(["check", "ok-rule", str(tmp_path), "--allow-rules", "--no-gitignore"])
        == 2
    )
    assert "boolean" in capsys.readouterr().err
    assert not ok_sentinel.exists()
    assert not other_sentinel.exists()


def test_all_disabled_validates_common_and_reads_config_once(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    sentinel = tmp_path / "off.txt"
    write_sentinel_init(write_rule_package(tmp_path, "off-rule"), sentinel)
    cfg = tmp_path / ".code-health.toml"
    cfg.write_text(
        '[off-rule]\nenabled = false\n[common]\nexcludes = ["  "]\n', encoding="utf-8"
    )
    assert main(["check", str(tmp_path), "--allow-rules", "--no-gitignore"]) == 2
    assert "non-empty" in capsys.readouterr().err
    assert main(["check", str(tmp_path), "--no-gitignore"]) == 2
    assert "non-empty" in capsys.readouterr().err
    assert not sentinel.exists()

    cfg.write_text("[off-rule]\nenabled = false\n", encoding="utf-8")
    from code_health.core import config as config_mod

    orig_read = config_mod._read_toml_file
    calls: list[Path] = []

    def counting_read(path: Path) -> dict[str, object]:
        calls.append(path)
        return orig_read(path)

    monkeypatch.setattr(config_mod, "_read_toml_file", counting_read)
    assert main(["check", str(tmp_path), "--allow-rules", "--no-gitignore"]) == 0
    assert calls == [cfg.resolve()]
    calls.clear()
    assert main(["check", str(tmp_path), "--no-gitignore"]) == 0
    assert calls == [cfg.resolve()]
    assert not sentinel.exists()

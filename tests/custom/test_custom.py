from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from code_health.core.config import parse_config
from code_health.core.context import load_scan_context
from code_health.core.errors import ExecutionError
from code_health.core.models import Blocker
from code_health.custom.protocol import build_input_payload, parse_output_payload
from code_health.custom.runner import run_custom_check


def test_input_and_output_schemas_match_protocol_and_example(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[2]
    input_schema = json.loads((repo / "schemas" / "input-v1.json").read_text("utf-8"))
    output_schema = json.loads((repo / "schemas" / "output-v1.json").read_text("utf-8"))
    assert input_schema["properties"]["version"]["const"] == 1
    assert output_schema["properties"]["version"]["const"] == 1
    assert "rule" in output_schema["$defs"]["blocker"]["required"]
    assert "message" in output_schema["$defs"]["blocker"]["required"]
    assert (repo / "docs" / "custom-checks.md").is_file()

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    cfg = parse_config(
        {
            "custom-checks": {
                "example": {
                    "command": [sys.executable, str(repo / "examples" / "check.py")],
                    "includes": ["src/**"],
                    "options": {"forbidden-token": "1"},
                }
            }
        }
    )
    ctx = load_scan_context(tmp_path, cfg)
    result = run_custom_check(ctx, cfg.custom_checks["example"])
    assert len(result.blockers) == 1
    assert result.blockers[0].path == "src/app.py"


def test_protocol_validation_rejects_bad_versions_types_and_paths() -> None:
    payload = json.loads(build_input_payload("arch", ["src/a.py"], {"limit": 2}))
    assert payload == {
        "version": 1,
        "check": "arch",
        "files": ["src/a.py"],
        "options": {"limit": 2},
    }

    parsed = parse_output_payload(
        json.dumps(
            {
                "version": 1,
                "blockers": [
                    {
                        "rule": "r1",
                        "message": "bad",
                        "path": "src/a.py",
                        "line": 3,
                        "column": 2,
                        "unit": "fn",
                        "value": 5,
                        "limit": 4,
                    }
                ],
            }
        ),
        check_name="arch",
    )
    assert parsed == [
        Blocker(
            rule="r1",
            message="bad",
            path="src/a.py",
            line=3,
            column=2,
            unit="fn",
            value=5,
            limit=4,
        )
    ]

    bad_payloads = [
        "{not json",
        json.dumps(["not", "object"]),
        json.dumps({"version": 2, "blockers": []}),
        json.dumps({"version": True, "blockers": []}),
        json.dumps({"version": 1, "blockers": "nope"}),
        json.dumps({"version": 1, "blockers": [{"rule": "", "message": "x"}]}),
        json.dumps(
            {
                "version": 1,
                "blockers": [{"rule": "r", "message": "x", "path": "/etc/passwd"}],
            }
        ),
        json.dumps(
            {
                "version": 1,
                "blockers": [{"rule": "r", "message": "x", "path": "../escape.py"}],
            }
        ),
        json.dumps(
            {"version": 1, "blockers": [{"rule": "r", "message": "x", "line": 0}]}
        ),
        json.dumps(
            {"version": 1, "blockers": [{"rule": "r", "message": "x", "line": True}]}
        ),
        json.dumps(
            {"version": 1, "blockers": [{"rule": "r", "message": "x", "value": True}]}
        ),
    ]
    for raw in bad_payloads:
        with pytest.raises(ExecutionError):
            parse_output_payload(raw, check_name="arch")


def test_runner_empty_files_args_git_env_and_stderr_isolation(
    tmp_path: Path, monkeypatch
) -> None:
    script = tmp_path / "probe.py"
    script.write_text(
        "import json, os, sys\n"
        "data = json.load(sys.stdin)\n"
        "print('diagnostic to stderr', file=sys.stderr)\n"
        "assert data['files'] == []\n"
        "assert sys.argv[1:] == ['arg with spaces', '--flag=1']\n"
        "assert 'GIT_DIR' not in os.environ\n"
        "assert 'GIT_WORK_TREE' not in os.environ\n"
        "assert 'GIT_INDEX_FILE' not in os.environ\n"
        "print(json.dumps({'version': 1, 'blockers': []}))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_DIR", "/tmp/fake-git")
    monkeypatch.setenv("GIT_WORK_TREE", "/tmp/fake-wt")
    monkeypatch.setenv("GIT_INDEX_FILE", "/tmp/fake-idx")

    cfg = parse_config(
        {
            "custom-checks": {
                "empty-scope": {
                    "command": [
                        sys.executable,
                        str(script),
                        "arg with spaces",
                        "--flag=1",
                    ],
                    "includes": ["nonexistent/**"],
                }
            }
        }
    )
    ctx = load_scan_context(tmp_path, cfg)
    result = run_custom_check(ctx, cfg.custom_checks["empty-scope"])
    assert result.blockers == []


def test_runner_rejects_nonzero_exit_missing_cmd_and_kills_process_group_on_timeout(
    tmp_path: Path,
) -> None:
    bad_exit = tmp_path / "bad_exit.py"
    bad_exit.write_text(
        "import json, sys\n"
        "print(json.dumps({'version': 1, 'blockers': []}))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    pid_file = tmp_path / "child.pid"
    slow = tmp_path / "slow.py"
    slow.write_text(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(30)']\n"
        ")\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )

    cfg = parse_config(
        {
            "custom-checks": {
                "bad-exit": {"command": [sys.executable, str(bad_exit)]},
                "missing-cmd": {"command": [str(tmp_path / "no-such-binary")]},
                "slow": {"command": [sys.executable, str(slow)], "timeout": 0.3},
            }
        }
    )
    ctx = load_scan_context(tmp_path, cfg)

    with pytest.raises(ExecutionError, match="exited with 1"):
        run_custom_check(ctx, cfg.custom_checks["bad-exit"])

    with pytest.raises(ExecutionError):
        run_custom_check(ctx, cfg.custom_checks["missing-cmd"])

    with pytest.raises(ExecutionError, match="timed out"):
        run_custom_check(ctx, cfg.custom_checks["slow"])

    child_pid = int(pid_file.read_text("utf-8").strip())
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    if alive:
        os.kill(child_pid, signal.SIGKILL)
    assert not alive

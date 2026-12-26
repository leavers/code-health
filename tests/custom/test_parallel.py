from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from code_health.cli import main
from code_health.core.config import parse_config
from code_health.core.context import load_scan_context
from code_health.dimensions import run_dimensions

from ..support import write_slow_group_script


def _toml_custom_checks(checks: dict[str, list[str]], extra: str = "") -> str:
    lines: list[str] = []
    for name, command in checks.items():
        lines.append(f"[custom-checks.{name}]")
        lines.append(f"command = {json.dumps(command)}")
        if extra:
            lines.append(extra)
    return "\n".join(lines) + "\n"


def _write_barrier_script(path: Path, ready_dir: Path, name: str) -> None:
    path.write_text(
        "import json, pathlib, sys, time\n"
        "data = json.load(sys.stdin)\n"
        f"ready = pathlib.Path({str(ready_dir)!r})\n"
        f"(ready / {name!r}).write_text('1', encoding='utf-8')\n"
        "deadline = time.monotonic() + 3.0\n"
        "while time.monotonic() < deadline:\n"
        "    if len(list(ready.iterdir())) >= 2:\n"
        "        break\n"
        "    time.sleep(0.02)\n"
        "else:\n"
        "    sys.stderr.write('barrier timeout\\n')\n"
        "    sys.exit(1)\n"
        "print(json.dumps({'version': 1, 'blockers': [\n"
        "    {'rule': 'r2', 'message': 'm2', 'path': 'b.py', 'line': 2},\n"
        "    {'rule': 'r1', 'message': 'm1', 'path': 'a.py', 'line': 1},\n"
        "]}))\n",
        encoding="utf-8",
    )


def test_builtin_and_custom_checks_run_concurrently_without_exceeding_jobs(
    tmp_path: Path,
) -> None:
    ready_dir = tmp_path / "ready"
    ready_dir.mkdir()
    s1 = tmp_path / "c1.py"
    s2 = tmp_path / "c2.py"
    _write_barrier_script(s1, ready_dir, "one")
    _write_barrier_script(s2, ready_dir, "two")

    # If jobs=1 were used instead of jobs=2, the 2-party barrier would time out.
    cfg = parse_config(
        {
            "custom-checks": {
                "beta": {"command": [sys.executable, str(s2)]},
                "alpha": {"command": [sys.executable, str(s1)]},
            }
        }
    )
    ctx = load_scan_context(tmp_path, cfg)
    results = run_dimensions(ctx, ("readability", "beta", "alpha"), jobs=2)

    assert list(results) == ["readability", "alpha", "beta"]
    assert not results["alpha"].errors
    assert not results["beta"].errors


def _run_json(argv: list[str], capsys) -> tuple[int, str]:
    code = main([*argv, "--allow-custom-checks", "--jobs", "2", "--format", "json"])
    return code, capsys.readouterr().out


def test_serial_and_parallel_json_outputs_are_identical(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text(
        "def undocumented():\n    return 1\n", encoding="utf-8"
    )
    helper = tmp_path / "custom.py"
    helper.write_text(
        "import json, sys\n"
        "json.load(sys.stdin)\n"
        "print(json.dumps({'version': 1, 'blockers': [\n"
        "    {'rule': 'z', 'message': 'second', 'path': 'src/b.py', 'line': 5},\n"
        "    {'rule': 'a', 'message': 'first', 'path': 'src/a.py', 'line': 1},\n"
        "]}))\n",
        encoding="utf-8",
    )
    (tmp_path / ".code-health.toml").write_text(
        _toml_custom_checks(
            {
                "z-check": [sys.executable, str(helper)],
                "a-check": [sys.executable, str(helper)],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("CODE_HEALTH_SERIAL", "1")
    code_serial = main(
        ["check", str(tmp_path), "--allow-custom-checks", "--format", "json"]
    )
    out_serial = capsys.readouterr().out

    monkeypatch.delenv("CODE_HEALTH_SERIAL", raising=False)
    code_parallel, out_parallel = _run_json(["check", str(tmp_path)], capsys)

    assert code_serial == 1
    assert code_parallel == 1
    assert out_serial == out_parallel

    parsed = json.loads(out_parallel)
    keys = list(parsed["blockers"])
    assert keys.index("a-check") < keys.index("z-check")
    assert [b["path"] for b in parsed["blockers"]["a-check"]] == [
        "src/a.py",
        "src/b.py",
    ]


def test_single_custom_failure_keeps_other_results_and_list_skips_exec(
    tmp_path: Path, capsys
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text(
        "def undocumented():\n    return 1\n", encoding="utf-8"
    )
    marker = tmp_path / "executed.txt"
    good = tmp_path / "good.py"
    good.write_text(
        "import json, pathlib, sys\n"
        "json.load(sys.stdin)\n"
        f"pathlib.Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        "payload = {'version': 1, 'blockers': [{'rule': 'ok', 'message': 'found'}]}\n"
        "print(json.dumps(payload))\n",
        encoding="utf-8",
    )
    (tmp_path / ".code-health.toml").write_text(
        _toml_custom_checks(
            {
                "good": [sys.executable, str(good)],
                "broken": ["/nonexistent-custom-check-xyz"],
            }
        ),
        encoding="utf-8",
    )

    assert main(["list", str(tmp_path)]) == 0
    list_out = capsys.readouterr().out
    assert "good (custom, enabled)" in list_out
    assert not marker.exists()

    code, raw_json = _run_json(
        ["check", "comment-coverage", "good", "broken", str(tmp_path)], capsys
    )
    payload = json.loads(raw_json)
    assert code == 4
    assert payload["status"] == "incomplete"
    assert len(payload["blockers"]["comment-coverage"]) == 1
    assert len(payload["blockers"]["good"]) == 1
    assert any("broken:" in err for err in payload["errors"])


def test_interrupt_cleans_up_custom_check_child_processes(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    slow = tmp_path / "slow_group.py"
    write_slow_group_script(slow, pid_file)
    (tmp_path / ".code-health.toml").write_text(
        _toml_custom_checks({"slow": [sys.executable, str(slow)]}, "timeout = 30"),
        encoding="utf-8",
    )

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "code_health",
            "check",
            "readability",
            "slow",
            str(tmp_path),
            "--allow-custom-checks",
            "--jobs",
            "2",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    child_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not pid_file.is_file():
            time.sleep(0.05)
        assert pid_file.is_file()
        child_pid = int(pid_file.read_text("utf-8").strip())

        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=10.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)

    kill_deadline = time.monotonic() + 3.0
    alive = True
    while time.monotonic() < kill_deadline:
        try:
            assert child_pid is not None
            os.kill(child_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    if alive and child_pid is not None:
        os.kill(child_pid, signal.SIGKILL)
    assert not alive

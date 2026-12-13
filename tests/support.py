"""Shared builders for code-health tests."""

from __future__ import annotations

from pathlib import Path


def gtk(**overrides: object) -> dict[str, object]:
    """Build valid GTK rules parameters."""
    value: dict[str, object] = {
        "includes": ["src/**/*.zig"],
        "forbid": ["gtk.Button.new"],
        "canonical": "Use template.defineClass.",
    }
    value.update(overrides)
    return value


def write_slow_group_script(script: Path, pid_file: Path) -> None:
    """Write a slow custom-check script that spawns a sleeping child process."""
    script.write_text(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(30)']\n"
        ")\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )

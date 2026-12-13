"""Process-group runner for [custom-checks.<name>] commands."""

from __future__ import annotations

import os
import signal
import subprocess

from code_health.core.context import ScanContext
from code_health.core.errors import ExecutionError
from code_health.core.models import CheckResult, CustomCheck
from code_health.custom.protocol import build_input_payload, parse_output_payload
from code_health.preflight import sanitized_git_env


def _close_pipes(proc: subprocess.Popen[str]) -> None:
    """Close standard streams attached to a child process."""
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _terminate_group(proc: subprocess.Popen[str]) -> None:
    """Terminate the child process group with SIGTERM, then SIGKILL if needed."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        proc.communicate(timeout=0.5)
        return
    except subprocess.TimeoutExpired:
        pass
    except OSError:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.communicate(timeout=1.0)
    except subprocess.TimeoutExpired, OSError:
        proc.wait()


def run_custom_check(context: ScanContext, check: CustomCheck) -> CheckResult:
    """Execute one custom check in an isolated process group and parse v1 JSON."""
    files = context.files_for(check.name)
    payload = build_input_payload(check.name, files, check.options)
    try:
        proc = subprocess.Popen(
            check.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=context.repo,
            env=sanitized_git_env(),
            text=True,
            encoding="utf-8",
            start_new_session=True,
        )
    except OSError as error:
        raise ExecutionError(
            f"custom check {check.name} failed to start: {error}"
        ) from error

    try:
        stdout, _stderr = proc.communicate(input=payload, timeout=check.timeout)
    except subprocess.TimeoutExpired as error:
        _terminate_group(proc)
        raise ExecutionError(
            f"custom check {check.name} timed out after {check.timeout}s"
        ) from error
    except BaseException:
        _terminate_group(proc)
        raise
    finally:
        _close_pipes(proc)

    if proc.returncode != 0:
        raise ExecutionError(f"custom check {check.name} exited with {proc.returncode}")

    blockers = parse_output_payload(stdout, check_name=check.name)
    return CheckResult(blockers=blockers)

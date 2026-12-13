"""Run shell commands so that a timeout kills every process they started."""

from __future__ import annotations

import os
import signal
import subprocess
from typing import Any


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL the process group led by `proc`, ignoring a group that already exited."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run_shell(
    command: str, *, timeout: float | None, capture_output: bool = False, **kwargs: Any
) -> subprocess.CompletedProcess:
    """Run `command` with `shell=True` in its own session, like `subprocess.run`.

    `subprocess.run` only kills the shell on timeout, leaving its descendants running.
    Here the whole process group is killed on timeout and on any other exception
    (including KeyboardInterrupt, which a child in its own session no longer receives
    from the terminal). The exception then propagates.
    """
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    with subprocess.Popen(command, shell=True, start_new_session=True, **kwargs) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            proc.wait()
            raise
        except BaseException:
            _kill_group(proc)
            raise
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)

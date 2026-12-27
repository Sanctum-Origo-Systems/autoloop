"""Run shell commands so that a timeout or memory limit kills every process they started."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from typing import Any

_MEMORY_POLL_SECONDS = 0.1
# `ps` can take seconds on a busy machine, which is when the limit matters most, so a slow
# answer is waited for. Only a `ps` that takes longer than this counts as stuck.
_PS_TIMEOUT_SECONDS = 10

_memory_warning_shown = False


class MemoryLimitExceeded(Exception):
    """The command's process group used more memory than `memory_limit` and was killed."""


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL the process group led by `proc`, ignoring a group that already exited."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _warn_memory_unreadable(reason: str) -> None:
    """Warn that the memory limit is not being enforced, once per autoloop process."""
    global _memory_warning_shown
    if _memory_warning_shown:
        return
    _memory_warning_shown = True
    print(
        f"Warning: cannot read process memory ({reason}); memory limit not enforced",
        file=sys.stderr,
    )


def _group_rss_kb(pgid: int, max_wait: float | None = None) -> int | None:
    """Total RSS in KB of process group `pgid`, or None (after warning) if it can't be read.

    Gives up after `max_wait` seconds, without a warning, if that is sooner than the usual
    limit for `ps`.
    """
    cut_short = max_wait is not None and max_wait < _PS_TIMEOUT_SECONDS
    try:
        result = subprocess.run(
            ["ps", "-A", "-o", "pgid=,rss="],
            capture_output=True,
            text=True,
            timeout=max_wait if cut_short else _PS_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        if not (cut_short and isinstance(exc, subprocess.TimeoutExpired)):
            _warn_memory_unreadable(str(exc))
        return None
    except UnicodeDecodeError:
        _warn_memory_unreadable("unexpected ps output")
        return None
    if result.returncode != 0:
        _warn_memory_unreadable(f"ps exited with code {result.returncode}")
        return None
    try:
        rows = [(int(group), int(rss)) for group, rss in map(str.split, result.stdout.splitlines())]
    except ValueError:
        rows = []
    if not rows:  # `ps -A` always lists at least itself
        _warn_memory_unreadable("unexpected ps output")
        return None
    return sum(rss for group, rss in rows if group == pgid)


def _communicate_within_memory(
    proc: subprocess.Popen, timeout: float | None, memory_limit: float
) -> tuple[Any, Any]:
    """`proc.communicate(timeout=timeout)` that also polls the group's memory use.

    Raises MemoryLimitExceeded when the group is over `memory_limit` MB. The caller kills
    the group.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        wait = _MEMORY_POLL_SECONDS
        if deadline is not None:
            wait = max(0, min(wait, deadline - time.monotonic()))
        try:
            # Retrying communicate() after a timeout loses no output.
            return proc.communicate(timeout=wait)
        except subprocess.TimeoutExpired as exc:
            if deadline is not None and time.monotonic() >= deadline:
                exc.timeout = timeout  # report the caller's timeout, not the poll interval
                raise
        # A slow or stuck `ps` must not delay the caller's timeout.
        remaining = None if deadline is None else max(0, deadline - time.monotonic())
        rss_kb = _group_rss_kb(proc.pid, remaining)
        if rss_kb is not None and rss_kb > memory_limit * 1024:
            raise MemoryLimitExceeded(
                f"Command '{proc.args}' used {rss_kb // 1024} MB, over the {memory_limit} MB limit"
            )


def run_shell(
    command: str,
    *,
    timeout: float | None,
    capture_output: bool = False,
    memory_limit: float = 0,
    **kwargs: Any,
) -> subprocess.CompletedProcess:
    """Run `command` with `shell=True` in its own session, like `subprocess.run`.

    `subprocess.run` only kills the shell on timeout, leaving its descendants running.
    Here the whole process group is killed on timeout and on any other exception
    (including KeyboardInterrupt, which a child in its own session no longer receives
    from the terminal). The exception then propagates.

    `memory_limit` caps the total RSS of the process group in MB (0 = off). Going over it
    kills the group and raises MemoryLimitExceeded. If memory can't be read, a warning is
    printed once and only `timeout` applies.
    """
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    with subprocess.Popen(command, shell=True, start_new_session=True, **kwargs) as proc:
        try:
            if memory_limit > 0:
                stdout, stderr = _communicate_within_memory(proc, timeout, memory_limit)
            else:
                stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            proc.wait()
            raise
        except BaseException:
            _kill_group(proc)
            raise
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)

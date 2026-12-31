"""Run commands so that a timeout, memory limit, stop or signal ends every process they started."""

from __future__ import annotations

import calendar
import contextlib
import functools
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, NamedTuple

from autoloop.interrupt import exit_on_signals, signals_held

_MEMORY_POLL_SECONDS = 0.1
_STOP_POLL_SECONDS = 0.1
# `ps` can take seconds on a busy machine, which is when the limit matters most, so a slow
# answer is waited for. Only a `ps` that takes longer than this counts as stuck.
_PS_TIMEOUT_SECONDS = 10
# Ending processes takes at most the grace period and 3 more seconds. See `_end_tree`.
_GRACE_SECONDS = 3
_KILL_SECONDS = 3

# Another git needs a moment. If its lock file is still there after this time, nobody deletes it.
_GIT_LOCK_SECONDS = 30
_GIT_LOCKED = re.compile(
    r"\.lock': File exists|(could not|cannot|unable to) lock |Another git process", re.IGNORECASE
)

_memory_warning_shown = False

# Gets the PID of each command below, and whether it runs, right after its start and its end.
on_command: Callable[[int, bool], None] | None = None


class MemoryLimitExceeded(Exception):
    """The command's process group used more memory than `memory_limit` and was killed."""


class CommandStopped(Exception):
    """The caller's `stop` event was set, so the command was killed or never started."""


class ShellResult(subprocess.CompletedProcess):
    """What `run_shell` returns.

    `peak_memory_mb` is the most memory that the process group was seen to use, or 0 if
    `run_shell` got no memory limit.
    """

    __slots__ = ("peak_memory_mb",)


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL the process group led by `proc`, ignoring a group that already exited."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class _Process(NamedTuple):
    parent: int
    group: int
    is_running: bool  # False for a zombie
    started: int  # in seconds


def _list_processes(timeout: float) -> dict[int, _Process]:
    """Return all processes by PID, or {} if `ps` can't say within `timeout` seconds."""
    try:
        listed = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,pgid=,stat=,lstart="],
            capture_output=True,
            text=True,
            timeout=timeout,
            # Fixed, so that the times can be read and compared.
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"},
            # Ctrl-C a second time must not end it.
            start_new_session=True,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    processes = {}
    for line in listed.stdout.splitlines():
        try:
            pid, parent, group, state, started = line.split(None, 4)
            started = calendar.timegm(time.strptime(started.strip(), "%a %b %d %H:%M:%S %Y"))
            row = _Process(int(parent), int(group), not state.startswith("Z"), started)
            processes[int(pid)] = row
        except ValueError:
            continue
    return processes


def _end_tree(proc: subprocess.Popen, grace: float) -> None:
    """End `proc` and all processes that it started, also those in sessions of their own.

    With `grace`, they first get SIGTERM, so that git can remove its lock files, and SIGKILL
    after that many seconds.

    Before each round of signals, `ps` says which processes these are: a process belongs here if
    its parent does, or the leader of its process group. A PID that was found before only counts
    if its start time is the same, because it may belong to another process by now. A process
    that has lost its parent and left the group before the first round isn't found.
    """
    is_done = False
    try:
        is_done = _end_found(proc, grace)
    finally:
        # Without `ps`, or if something can't be ended, do what is possible. The PID of a process
        # that we waited for may belong to another one.
        if not is_done and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                if os.getpgid(proc.pid) == proc.pid:
                    _kill_group(proc)
                else:
                    proc.kill()  # It is in the group of autoloop itself.


def _end_found(proc: subprocess.Popen, grace: float) -> bool:
    """Do the work of `_end_tree`. Returns whether `ps` says that all of them have ended."""
    kill_at = time.monotonic() + grace
    give_up_at = kill_at + _KILL_SECONDS
    found: dict[int, int] = {}
    asked: set[int] = set()
    while (left := give_up_at - time.monotonic()) > 0:
        processes = _list_processes(left / 2)  # a stuck `ps` leaves time for what comes after
        if not processes:
            return False
        # Until we wait for `proc`, no other process can get its PID.
        is_reused = proc.returncode is not None and proc.pid in processes
        new = [] if is_reused else [proc.pid]
        # Nor can one get the ID of a group that still has a process, so ended leaders count too.
        # On Linux, the start time of the same process can differ by a second between two calls.
        new += [
            pid
            for pid, started in found.items()
            if pid not in processes or abs(processes[pid].started - started) <= 1
        ]
        ours = dict.fromkeys(new)
        while new:  # parents come before their children
            new = [
                pid
                for pid, process in processes.items()
                if pid not in ours and (process.parent in ours or process.group in ours)
            ]
            ours.update(dict.fromkeys(new))
        found |= {pid: processes[pid].started for pid in ours if pid in processes}
        running = [
            pid
            for pid in ours
            if pid in processes and processes[pid].is_running and pid not in (0, 1, os.getpid())
        ]
        if not running:
            return True
        is_kill = time.monotonic() >= kill_at
        for pid in running:
            if is_kill or pid not in asked:
                asked.add(pid)
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL if is_kill else signal.SIGTERM)
        time.sleep(0.05)
    return False


def end_leftovers(commands: Mapping[int, float]) -> None:
    """End commands, and all that they started, whose autoloop was killed.

    *commands* has the PID of each one, and a time (`time.time()`) when it was running. A process
    that started later only got the same PID, and isn't touched.
    """
    processes = _list_processes(_PS_TIMEOUT_SECONDS)
    for pid, seen in commands.items():
        if pid in processes and processes[pid].started <= seen + 1:  # `ps` can be off by one
            kill = functools.partial(os.kill, pid, signal.SIGKILL)
            _end_tree(SimpleNamespace(pid=pid, returncode=None, kill=kill), _GRACE_SECONDS)


def is_group_running(group: int) -> bool:
    """True if a process is left in the group of one that has ended, or if `ps` can't say."""
    processes = _list_processes(_PS_TIMEOUT_SECONDS)
    if group in processes:
        return False  # a new process has this PID, and there is none before the group is empty
    return not processes or any(p.group == group and p.is_running for p in processes.values())


def wait_for_group(group: int, seconds: float) -> None:
    """Wait until no process is left in the group of one that has ended. After *seconds*, end them."""
    end = time.monotonic() + seconds
    while is_group_running(group):
        if time.monotonic() > end:
            kill = functools.partial(os.kill, group, signal.SIGKILL)
            _end_tree(SimpleNamespace(pid=group, returncode=None, kill=kill), _GRACE_SECONDS)
            return
        time.sleep(0.1)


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


def _communicate(
    proc: subprocess.Popen, timeout: float | None, stop: threading.Event | None
) -> tuple[Any, Any]:
    """`proc.communicate(timeout=timeout)` that raises CommandStopped soon after `stop` is set.

    The caller kills the process.
    """
    if stop is None:
        return proc.communicate(timeout=timeout)
    deadline = None if timeout is None else time.monotonic() + timeout
    while not stop.is_set():
        wait = _STOP_POLL_SECONDS
        if deadline is not None:
            wait = max(0, min(wait, deadline - time.monotonic()))
        try:
            # Retrying communicate() after a timeout loses no output.
            return proc.communicate(timeout=wait)
        except subprocess.TimeoutExpired as exc:
            if deadline is not None and time.monotonic() >= deadline:
                exc.timeout = timeout  # report the caller's timeout, not the poll interval
                raise
    raise CommandStopped(f"Command '{proc.args}' was stopped")


def _group_rss_kb(
    pgid: int, max_wait: float | None = None, stop: threading.Event | None = None
) -> int | None:
    """Total RSS in KB of process group `pgid`, or None (after warning) if it can't be read.

    Gives up without a warning when `stop` is set, or after `max_wait` seconds if that is
    sooner than the usual limit for `ps`.
    """
    cut_short = max_wait is not None and max_wait < _PS_TIMEOUT_SECONDS
    try:
        with subprocess.Popen(
            ["ps", "-A", "-o", "pgid=,rss="],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as ps:
            try:
                stdout, _ = _communicate(ps, max_wait if cut_short else _PS_TIMEOUT_SECONDS, stop)
            except BaseException:
                ps.kill()
                raise
    except CommandStopped:
        return None
    except (OSError, subprocess.TimeoutExpired) as exc:
        if not (cut_short and isinstance(exc, subprocess.TimeoutExpired)):
            _warn_memory_unreadable(str(exc))
        return None
    except UnicodeDecodeError:
        _warn_memory_unreadable("unexpected ps output")
        return None
    if ps.returncode != 0:
        _warn_memory_unreadable(f"ps exited with code {ps.returncode}")
        return None
    try:
        rows = [(int(group), int(rss)) for group, rss in map(str.split, stdout.splitlines())]
    except ValueError:
        rows = []
    if not rows:  # `ps -A` always lists at least itself
        _warn_memory_unreadable("unexpected ps output")
        return None
    return sum(rss for group, rss in rows if group == pgid)


def group_memory_readable() -> bool:
    """True if `memory_limit` can be enforced here. If not, a warning may be printed."""
    # This process is in the group, so a total that was really read can't be 0.
    return bool(_group_rss_kb(os.getpgrp()))


def _communicate_within_memory(
    proc: subprocess.Popen,
    timeout: float | None,
    memory_limit: float,
    stop: threading.Event | None,
) -> tuple[Any, Any, int]:
    """`_communicate(proc, timeout, stop)` that also polls the group's memory use.

    Returns the highest use in MB as a third value. Raises MemoryLimitExceeded when the group is
    over `memory_limit` MB. The caller kills the group.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    peak_kb = 0
    while True:
        wait = _MEMORY_POLL_SECONDS
        if deadline is not None:
            wait = max(0, min(wait, deadline - time.monotonic()))
        try:
            # Retrying after a timeout loses no output.
            return *_communicate(proc, wait, stop), peak_kb // 1024
        except subprocess.TimeoutExpired as exc:
            if deadline is not None and time.monotonic() >= deadline:
                exc.timeout = timeout  # report the caller's timeout, not the poll interval
                raise
        # A slow or stuck `ps` must not delay the caller's timeout or `stop`.
        remaining = None if deadline is None else max(0, deadline - time.monotonic())
        rss_kb = _group_rss_kb(proc.pid, remaining, stop)
        peak_kb = max(peak_kb, rss_kb or 0)
        if rss_kb is not None and rss_kb > memory_limit * 1024:
            raise MemoryLimitExceeded(
                f"Command '{proc.args}' used {rss_kb // 1024} MB, over the {memory_limit} MB limit"
            )


def _run(
    command: str | list[str],
    *,
    timeout: float | None,
    capture_output: bool,
    grace: float,
    memory_limit: float = 0,
    stop: threading.Event | None = None,
    input: str | None = None,
    **kwargs: Any,
) -> ShellResult:
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    proc = None
    peak_memory_mb = 0
    with exit_on_signals():
        try:
            with signals_held():  # or a process that just started would be lost
                proc = subprocess.Popen(command, **kwargs)
                if on_command:
                    on_command(proc.pid, True)
            if memory_limit > 0:
                stdout, stderr, peak_memory_mb = _communicate_within_memory(
                    proc, timeout, memory_limit, stop
                )
            elif input is not None:
                stdout, stderr = proc.communicate(input, timeout=timeout)
            else:
                stdout, stderr = _communicate(proc, timeout, stop)
        except BaseException:
            if proc is not None:
                with signals_held():
                    _end_tree(proc, grace)
            raise
        finally:
            if proc is not None:
                with proc:  # closes its pipes and waits for it
                    pass
                if on_command:
                    on_command(proc.pid, False)
    result = ShellResult(command, proc.returncode, stdout, stderr)
    result.peak_memory_mb = peak_memory_mb
    return result


@contextmanager
def own_sessions() -> Iterator[None]:
    """Start every process in a session of its own meanwhile, whatever the caller asks for.

    Ctrl-C in the terminal then reaches only this process, and not the `git`, `gh` or
    `autoloop fix-pr` that is running. This replaces `subprocess.Popen`, because a build starts
    processes in many places, and one that is forgotten would fail the build.
    """
    start = subprocess.Popen

    class PopenInOwnSession(start):
        def __init__(self, *args: Any, **kwargs: Any):
            super().__init__(*args, **{**kwargs, "start_new_session": True})

    subprocess.Popen = PopenInOwnSession
    try:
        yield
    finally:
        subprocess.Popen = start


def _read_parts(source: int, prefix: bytes) -> Iterator[bytes]:
    """Read *source* up to its end. With a *prefix*, in whole lines that start with it."""
    if not prefix:
        yield from iter(lambda: os.read(source, 65536), b"")
        return
    with open(source, "rb", closefd=False) as lines:
        for line in lines:
            yield prefix + line.removesuffix(b"\n") + b"\n"


def _pump(source: int, target: int, prefix: bytes) -> None:
    """Copy *source* to *target* up to its end, and drop what can't be written."""
    # Signals have to interrupt what the main thread waits for.
    signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
    is_lost = False
    for data in _read_parts(source, prefix):
        while data and not is_lost:
            try:
                data = data[os.write(target, data) :]
            except OSError:
                is_lost = True
    os.close(source)


@contextmanager
def safe_output(prefix: str = "") -> Iterator[None]:
    """Go on without output if nobody reads stdout or stderr any more, as after `tee` has ended.

    Meanwhile, this process and all that it starts write to pipes that stay open. A thread copies
    them to the real output. Otherwise a `print` would raise an exception, and a `git` that writes
    a line would be ended by SIGPIPE. Each line gets the *prefix*.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    is_same = os.path.sameopenfile(1, 2)  # then one pipe keeps the order
    kept = []
    for numbers in [(1, 2)] if is_same else [(1,), (2,)]:
        real = [(number, os.dup(number)) for number in numbers]
        source, sink = os.pipe()
        for number in numbers:
            os.dup2(sink, number)
        os.close(sink)
        args = (source, real[0][1], prefix.encode())
        thread = threading.Thread(target=_pump, args=args, daemon=True)
        thread.start()
        kept.append((real, thread))
    try:
        yield
    finally:
        for stream in (sys.stdout, sys.stderr):
            stream.flush()
        for real, _ in kept:
            for number, copy in real:
                os.dup2(copy, number)
        for real, thread in kept:
            thread.join(timeout=2)  # a process in the background may still hold the pipe
            if not thread.is_alive():
                for _, copy in real:
                    os.close(copy)


def run_command(
    command: list[str],
    *,
    timeout: float | None = None,
    capture_output: bool = False,
    own_session: bool = True,
    check: bool = False,
    **kwargs: Any,
) -> subprocess.CompletedProcess:
    """Run `command` like `subprocess.run`, but leave nothing behind that it started.

    `subprocess.run` only kills the command itself on a timeout or an interrupt. Here, everything
    that it started is ended too, on any exception. The exception then propagates. SIGINT,
    SIGTERM and SIGHUP raise Interrupted meanwhile.

    In its `own_session`, a command doesn't get Ctrl-C from the terminal, which would end it
    before its processes can be found. It can't ask for a password there either.
    """
    result = _run(
        command,
        timeout=timeout,
        capture_output=capture_output,
        grace=_GRACE_SECONDS,
        start_new_session=own_session,
        **kwargs,
    )
    if check:
        result.check_returncode()
    return result


def wait_for_git_lock(
    run: Callable[..., subprocess.CompletedProcess],
    command: list[str],
    *,
    check: bool = False,
    **kwargs: Any,
) -> subprocess.CompletedProcess:
    """`run(command, **kwargs)`, again for some time while another git holds a lock file.

    Builds that run side by side share one `.git` folder. For most of its files, git doesn't wait
    itself. *run* is `subprocess.run` or `run_command`.
    """
    is_shown = not kwargs.get("capture_output")
    env = {**(kwargs.pop("env", None) or os.environ), "LANGUAGE": "en"}  # to know the message
    kwargs = {"text": True, **kwargs, "env": env}
    end = time.monotonic() + _GIT_LOCK_SECONDS
    while True:
        if is_shown:
            # Not a pipe: a process that a hook left in the background would keep it open.
            with tempfile.TemporaryFile() as file:
                result = run(command, **kwargs, stderr=file)
                file.seek(0)
                errors = file.read()
        else:
            result = run(command, **kwargs)
            errors = getattr(result, "stderr", None) or ""
        if isinstance(errors, bytes):
            errors = errors.decode(errors="replace")
        is_locked = result.returncode != 0 and _GIT_LOCKED.search(errors)
        if not is_locked or time.monotonic() > end:
            break
        time.sleep(0.2)
    if is_shown and errors:
        print(errors, end="", file=sys.stderr, flush=True)
    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, command, result.stdout, errors)
    return result


def run_shell(
    command: str,
    *,
    timeout: float | None,
    capture_output: bool = False,
    memory_limit: float = 0,
    stop: threading.Event | None = None,
    **kwargs: Any,
) -> ShellResult:
    """Run `command` with `shell=True` in its own session, like `subprocess.run`.

    `subprocess.run` only kills the shell on timeout, leaving its descendants running.
    Here everything that it started is killed on timeout and on any other exception
    (including an interrupt, which a child in its own session no longer receives from
    the terminal). The exception then propagates. SIGINT, SIGTERM and SIGHUP raise
    Interrupted meanwhile.

    `memory_limit` caps the total RSS of the process group in MB (0 = off). Going over it
    kills the group and raises MemoryLimitExceeded. If memory can't be read, a warning is
    printed once and only `timeout` applies.

    Setting `stop` from another thread kills the group and raises CommandStopped. If it is
    already set, the command never runs. A command that finishes first returns its result.
    """
    if stop is not None and stop.is_set():
        raise CommandStopped(f"Command '{command}' was stopped before it started")
    return _run(
        command,
        timeout=timeout,
        capture_output=capture_output,
        grace=0,
        memory_limit=memory_limit,
        stop=stop,
        shell=True,
        start_new_session=True,
        **kwargs,
    )

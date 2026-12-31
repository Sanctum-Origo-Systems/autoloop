"""End a command on Ctrl-C, SIGTERM or SIGHUP with an exception, so that it can clean up first."""

from __future__ import annotations

import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
# More signals in this time change nothing, so that they can't cut the cleanup short. After it,
# they count again, in case the cleanup hangs.
_CLEANUP_SECONDS = 10

_first_signal_at: float | None = None
_is_held = False
_held_signal: int | None = None
_first_ctrl_c: Callable[[], None] | None = None


class Interrupted(SystemExit):
    """A signal ended the command. The exit code is the usual one: 130, 143 or 129."""

    def __init__(self, signum: int):
        super().__init__(128 + signum)
        self.signal_name = signal.Signals(signum).name


def _on_signal(signum: int, frame: object) -> None:
    global _first_signal_at, _held_signal, _first_ctrl_c
    if signum == signal.SIGINT and _first_ctrl_c is not None:
        callback, _first_ctrl_c = _first_ctrl_c, None
        callback()
        return
    now = time.monotonic()
    if _first_signal_at is not None and now - _first_signal_at < _CLEANUP_SECONDS:
        return
    _first_signal_at = now
    if _is_held:
        _held_signal = signum
    else:
        raise Interrupted(signum)


def _in_main_thread() -> bool:
    return threading.current_thread() is threading.main_thread()


@contextmanager
def exit_on_signals() -> Iterator[None]:
    """Raise Interrupted in the main thread on SIGINT, SIGTERM or SIGHUP.

    A signal that is ignored, such as SIGHUP under `nohup`, stays ignored. Does nothing in
    another thread, because Python handles signals only in the main one.
    """
    previous = {}
    try:
        for signum in _SIGNALS if _in_main_thread() else ():
            handler = signal.getsignal(signum)
            if handler not in (signal.SIG_IGN, _on_signal, None):
                previous[signum] = handler
                signal.signal(signum, _on_signal)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextmanager
def first_ctrl_c(callback: Callable[[], None]) -> Iterator[None]:
    """Within `exit_on_signals`, call *callback* on the first Ctrl-C instead of ending.

    It can run at any moment, also in the middle of a `print`, so it must not print.
    """
    global _first_ctrl_c
    _first_ctrl_c = callback
    try:
        yield
    finally:
        _first_ctrl_c = None


@contextmanager
def signals_held() -> Iterator[None]:
    """Let a short step finish: raise Interrupted for a signal that comes meanwhile after it."""
    global _is_held, _held_signal
    if not _in_main_thread():
        yield
        return
    was_held, _is_held = _is_held, True
    try:
        yield
    finally:
        _is_held = was_held
        if _held_signal is not None and not _is_held:
            signum, _held_signal = _held_signal, None
            raise Interrupted(signum)


def seconds_left() -> float:
    """How long a call of GitHub may take after the signal, so that all is over in 10 seconds."""
    return max(2.0, 7 - (time.monotonic() - (_first_signal_at or 0)))

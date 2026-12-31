"""Measure how long each phase of a build takes."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

PHASES = ("agent", "tests", "mutation_check", "review", "push")


class PhaseTimes:
    """The time of each phase since this object was made. Several attempts are added up."""

    def __init__(self) -> None:
        self._started = time.monotonic()
        self._seconds = dict.fromkeys(PHASES, 0.0)

    @contextmanager
    def measure(self, phase: str) -> Iterator[None]:
        """Add the time of the `with` block to *phase*, also if the block raises."""
        started = time.monotonic()
        try:
            yield
        finally:
            self._seconds[phase] += time.monotonic() - started

    def so_far(self) -> dict[str, float]:
        """Return the seconds of each phase. `other` is the rest, so that they add up."""
        total = time.monotonic() - self._started
        return {**self._seconds, "other": max(0.0, total - sum(self._seconds.values()))}


def describe_phases(seconds: dict[str, float]) -> str:
    """Return the times of the phases as text for one line."""
    return ", ".join(f"{name.replace('_', ' ')} {time:.0f}s" for name, time in seconds.items())

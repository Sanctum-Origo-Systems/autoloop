"""Note which issue is being built, so that `autoloop status` can show it.

Each build has a file in the data folder, which all checkouts of a repo share. The build keeps it
locked. The lock ends with the process, also after `kill -9`, so a file without one means nothing.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from autoloop.config import RepoContext

RUNNING_DIR = "running"

# The PID of the run that this process builds an issue for, if that is another process.
run_pid: int | None = None


def checkout_id(repo_dir: Path) -> str:
    """Tell apart the clones of one repo, which share the data folder."""
    return hashlib.sha256(os.fsencode(repo_dir)).hexdigest()[:8]


def name_issues(numbers: Iterable[int]) -> str:
    return " and ".join(f"#{number}" for number in numbers)


class RunningBuild:
    """The note of a build in this process. It must never make the build fail."""

    def __init__(self, issue_number: int, ctx: RepoContext):
        self._path = ctx.data_dir / RUNNING_DIR / f"{os.getpid()}.json"
        self._file = None
        note = {"issue": issue_number, "pid": os.getpid(), "since": datetime.now(UTC).isoformat()}
        if run_pid:
            note["run"] = run_pid
        with contextlib.suppress(OSError):
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._file = open(self._path, "w")  # noqa: SIM115 - locked until the end of the build
            fcntl.flock(self._file, fcntl.LOCK_EX)
            json.dump(note, self._file)
            self._file.flush()

    def close(self) -> None:
        """Say that the build is over."""
        if self._file:
            with contextlib.suppress(OSError):
                self._path.unlink(missing_ok=True)
                self._file.close()


def list_running_builds(ctx: RepoContext) -> list[dict]:
    """Return the note of every build of this repo that is running on this machine."""
    builds = []
    for path in sorted((ctx.data_dir / RUNNING_DIR).glob("*.json")):
        with contextlib.suppress(OSError, ValueError), open(path) as file:
            try:
                fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                builds.append(json.load(file))
    return builds


def find_run_without_issue(repo_dir: Path, builds: list[dict]) -> int | None:
    """Return the PID of an `implement` run in *repo_dir* that builds none of *builds*, or None.

    Such a run is between two issues, or it checks the default branch first.
    """
    try:
        pid = int((repo_dir / ".autoloop.lock").read_text().strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass  # the process belongs to another user
    except (OSError, OverflowError):
        return None
    busy = {build["pid"] for build in builds} | {build.get("run") for build in builds}
    return None if pid in busy else pid

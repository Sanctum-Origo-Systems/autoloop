from __future__ import annotations

import fnmatch
import os
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from autoloop import claude_runner, edits, implement_issue
from autoloop.config import RepoContext
from autoloop.shell import run_command
from tests import gh_net

REAL_RUN = subprocess.run
# Captured at import, before any test redirects HOME.
REAL_HOME = Path.home()
REAL_AUTOLOOP_DIR = REAL_HOME / ".autoloop"
# The repository working tree: the directory containing tests/.
REPO_TREE = Path(__file__).resolve().parent.parent
# Path components under the repo tree that tooling may legitimately write.
REPO_TREE_IGNORED_NAMES = (".pytest_cache", "__pycache__", ".ruff_cache", ".venv", ".coverage*")
GUARD_TEST_NAMES = (
    "test_suite_did_not_write_to_real_autoloop_dir",
    "test_suite_did_not_write_to_repo_tree",
)

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
# Audit event -> positions of the path arguments that the event writes to.
_WRITE_EVENTS = {
    "os.mkdir": (0,),
    "os.rename": (0, 1),
    "os.remove": (0,),
    "os.rmdir": (0,),
    "os.symlink": (1,),
    "os.link": (1,),
    "os.truncate": (0,),
    "os.utime": (0,),
    "os.chmod": (0,),
    "shutil.copyfile": (1,),
    "shutil.rmtree": (0,),
}


class WriteGuard:
    """Record in-process filesystem writes under `root`.

    Paths under `exclude` are ignored, as are paths with any component below `root`
    matching a glob in `ignored_names`.
    """

    def __init__(
        self,
        root: Path,
        exclude: tuple[Path, ...] = (),
        ignored_names: tuple[str, ...] = (),
    ):
        self.root = Path(os.path.abspath(root))
        self.exclude = tuple(Path(os.path.abspath(p)) for p in exclude)
        self.ignored_names = ignored_names
        self.violations: list[str] = []

    def _ignored(self, target: Path) -> bool:
        if any(target.is_relative_to(p) for p in self.exclude):
            return True
        parts = target.relative_to(self.root).parts
        return any(fnmatch.fnmatch(part, pat) for part in parts for pat in self.ignored_names)

    def audit(self, event: str, args: tuple) -> None:
        if event in ("os.remove", "os.rmdir") and args[1] != -1:
            return  # a name in an open folder, from rmtree. The event of rmtree has the full path
        if event == "open":
            path, mode, flags = args
            if mode is not None:
                if not any(c in mode for c in "wax+"):
                    return
            elif not flags & _WRITE_FLAGS:
                return
            paths = (path,)
        elif event in _WRITE_EVENTS:
            paths = tuple(args[i] for i in _WRITE_EVENTS[event])
        else:
            return
        for path in paths:
            if not isinstance(path, (str, bytes, os.PathLike)):
                continue
            target = Path(os.path.abspath(os.fsdecode(path)))
            if not target.is_relative_to(self.root) or self._ignored(target):
                continue
            test = os.environ.get("PYTEST_CURRENT_TEST", "<outside a test>")
            self.violations.append(f"{test}: {event} {target}")


# Audit hooks cannot be removed, so one hook dispatches to whichever guards are active.
ACTIVE_GUARDS: list[WriteGuard] = []
REAL_HOME_GUARD: WriteGuard | None = None
REPO_TREE_GUARD: WriteGuard | None = None


def _dispatch_audit(event: str, args: tuple) -> None:
    for guard in ACTIVE_GUARDS:
        guard.audit(event, args)


def pytest_configure(config: pytest.Config) -> None:
    global REAL_HOME_GUARD, REPO_TREE_GUARD
    # The checkout itself may live under ~/.autoloop/<hash>/worktrees; REPO_TREE_GUARD covers it.
    REAL_HOME_GUARD = WriteGuard(REAL_AUTOLOOP_DIR, exclude=(config.rootpath,))
    REPO_TREE_GUARD = WriteGuard(REPO_TREE, ignored_names=REPO_TREE_IGNORED_NAMES)
    ACTIVE_GUARDS.extend((REAL_HOME_GUARD, REPO_TREE_GUARD))
    sys.addaudithook(_dispatch_audit)
    gh_net.start()


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Run the write-guard tests last so they see writes from every other test."""
    items.sort(key=lambda item: item.name in GUARD_TEST_NAMES)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch) -> Path:
    """Point HOME at a per-test temp dir so Path.home() never resolves to the real home."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    return home


@pytest.fixture(autouse=True)
def every_gh_command_is_known_for_gitlab() -> Iterator[None]:
    """A new `gh` command needs an answer in gitlab.py, or a line in its NOT_ON_GITLAB."""
    yield
    new, gh_net.unknown = gh_net.unknown, set()
    assert new == set(), "GitLab has no answer for this. See test_gitlab_calls.py"


@pytest.fixture(autouse=True)
def replaced_run_replaces_run_command(monkeypatch) -> None:
    """A test that replaces `subprocess.run` replaces `run_command` too.

    Otherwise such a test would start the real `claude` or `git`.
    """

    def run(command, *, own_session=True, **kwargs):
        if subprocess.run is REAL_RUN:
            return run_command(command, own_session=own_session, **kwargs)
        return subprocess.run(command, **kwargs)

    for module in (claude_runner, edits, implement_issue):
        monkeypatch.setattr(module, "run_command", run)


@pytest.fixture()
def repo_ctx(tmp_path: Path) -> RepoContext:
    """Create a RepoContext pointing at tmp_path for test isolation."""
    home = tmp_path / "fakehome"
    home.mkdir()
    completed = subprocess.CompletedProcess(
        args=["git", "remote", "get-url", "origin"],
        returncode=128,
        stdout="",
        stderr="fatal: no remote",
    )
    with (
        patch("autoloop.config.Path.home", return_value=home),
        patch("autoloop.config.subprocess.run", return_value=completed),
    ):
        return RepoContext(repo_dir=tmp_path)


_PROBE_SCRIPT = """\
import os, signal, subprocess, sys, time
pid_file, grandchild, ignore_sigterm = sys.argv[1], "grandchild" in sys.argv, "nosigterm" in sys.argv
if ignore_sigterm:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
pids = [os.getpid()]
if grandchild:
    pids.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]).pid)
with open(pid_file + ".tmp", "w") as f:
    f.write(" ".join(map(str, pids)))
os.replace(pid_file + ".tmp", pid_file)
time.sleep(30)
"""


def _pid_alive(pid: int) -> bool:
    """True if `pid` is running; a zombie awaiting its reaper counts as gone."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


class OrphanProbe:
    """Build a shell command whose child sleeps past any short timeout and records its PIDs."""

    def __init__(self, root: Path):
        self.script = root / "orphan_probe.py"
        self.script.write_text(_PROBE_SCRIPT)
        self.pid_file = root / "orphan_probe.pids"

    def command(self, *flags: str) -> str:
        """A compound shell command, so the shell cannot exec the child in its own place."""
        args = shlex.join([sys.executable, str(self.script), str(self.pid_file), *flags])
        return f"{args} && true"

    def wait_started(self, timeout: float = 10) -> None:
        deadline = time.monotonic() + timeout
        while not self.pid_file.exists():
            assert time.monotonic() < deadline, "probe never started"
            time.sleep(0.02)

    def pids(self) -> list[int]:
        if not self.pid_file.exists():
            return []
        return [int(p) for p in self.pid_file.read_text().split()]

    def alive(self, settle: float = 5) -> list[int]:
        """PIDs still running after giving the reaper up to `settle` seconds."""
        pids = self.pids()
        assert pids, "probe never started"
        deadline = time.monotonic() + settle
        while (alive := [p for p in pids if _pid_alive(p)]) and time.monotonic() < deadline:
            time.sleep(0.05)
        return alive

    def kill(self) -> None:
        for pid in self.pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.fixture()
def orphan_probe(tmp_path: Path):
    """An OrphanProbe whose processes are killed at teardown if a test left them running."""
    probe = OrphanProbe(tmp_path)
    yield probe
    probe.kill()


@pytest.fixture()
def own_pr(monkeypatch) -> None:
    """Every pull request is from the configured repo. See test_outside_prs.py for the others."""
    monkeypatch.setattr("autoloop.repo_pr.outside_pr_problem", lambda cfg, pr_number: "")


@pytest.fixture()
def autoloop_toml(tmp_path: Path) -> Path:
    """Write a minimal autoloop.toml and return its path."""
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(
        'repo = "acme-corp/widget"\n'
        'triage_model = "haiku"\n'
        'impl_model = "opus"\n'
        "impl_timeout = 600\n"
        "triage_timeout = 45\n"
        "test_timeout = 60\n"
        'pr_reviewer = "review-bot"\n'
        "max_retries = 5\n"
        "tree_truncation = 2000\n"
        "diff_truncation = 6000\n"
        "error_truncation = 1500\n"
        "spec_truncation = 3000\n"
        'verify_cmd = "echo ok"\n'
        'lint_command = "echo lint"\n'
        "max_story_points = 3\n"
        'triage_labels = ["ready", "blocked"]\n'
    )
    return toml_path

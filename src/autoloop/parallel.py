"""Build independent issues at the same time, each in a process of its own (`--max-parallel`).

The run that chooses the issues is the parent. It keeps the lock of the checkout, and it alone does
what concerns all issues: labels of merged pull requests, prune, the check of the default branch,
the Review Queue. A child builds one issue with `implement_single_issue`, and ends.

Each child holds a lock on its issue's file in autoloop's data folder from its first moment to its
last, also if the parent is killed. So the next run knows that it is still there. The file has the
child's PID and the commands that it is running, so that they can be ended if the child is killed.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import pickle
import posixpath
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

import autoloop.implement_issue as impl
from autoloop import running, shell
from autoloop.config import RepoContext, SystemicError, default_branch_ref
from autoloop.gitlab import replace_gh, say
from autoloop.interrupt import Interrupted, exit_on_signals, signals_held
from autoloop.redact import publishable
from autoloop.review_queue import parse_dependency_numbers, strip_markdown_code

_POLL_SECONDS = 0.2
# After a signal, a child needs up to 10 seconds for its cleanup, or more on a busy machine.
_STOP_SECONDS = 60
_CALL_SECONDS = 10  # for a call of GitHub that a killed build had started
_MAX_NAMED = 10
# For every git of a build, also those of the agent: no cleanup of the repo that the builds share,
# and more patience (in milliseconds) with the lock files for which git can wait itself.
_GIT_SETTINGS = {
    "gc.auto": "0",
    "maintenance.auto": "false",
    "core.filesRefLockTimeout": "10000",
    "core.packedRefsTimeout": "10000",
}
_CHILD = "from autoloop.parallel import build_in_child; build_in_child()"


# --- Which issues go together ---

# Up to the next heading that isn't a subheading.
_FILES_SECTION = re.compile(
    r"^(#+)[ \t]*Files to Modify[ \t]*:?[ \t]*$(?P<list>.*?)(?=^(?!\1#)#|\Z)",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
# One or more paths with a comma or "and" between them, and maybe a remark in brackets or after a
# dash or colon.
_WORD = r"`?[^\s`,;()<>\"']*[^\s`,;()<>\"':]`?"
_FILES_LINE = re.compile(
    rf"(?P<paths>{_WORD}(?:(?:\s*[,;]\s*(?:and\s+)?|\s+and\s+){_WORD})*)[,;]?\s*(?:[(—–:].*|-\s.*)?"
)
_IS_PATH = re.compile(r"/|(^|[\w*}\]])\.[a-z]\w+$|\w\w\.[a-z]$")
_NO_FILE = {"?", "a", "n", "na", "none", "tba", "tbd", "todo", "unknown"}  # also in n/a
# Any change of one of these can break or change the other build.
_SHARED_FILE = re.compile(
    r"(.*/)?(pyproject\.toml|[^/]*[-.]lock(b|file|\.\w+)?|npm-shrinkwrap\.json|go\.sum)"
)


def _to_path(name: str) -> str:
    """Return the path without a line number or a dot at the end. A pattern stands for its folder."""
    name = re.sub(r"[:#].*|\.+$", "", name.replace("\\", "/"))
    if is_pattern := re.search(r"[*?{]", name):
        name = name[: is_pattern.start()].rpartition("/")[0]
    return posixpath.normpath(name).lstrip("/")


def _split_paths(text: str) -> list[str]:
    return [name for name in re.split(r"[\s,;()<>\"'`]+", text) if name and name != "and"]


def _is_path(name: str) -> bool:
    """True if *name* is clearly a path: it has a slash or an extension, and isn't "n/a"."""
    parts = name.split("/")
    name = re.sub(r"[:#].*|\.+$", "", name)
    return bool(_IS_PATH.search(name)) and not {part.strip("*_.") for part in parts} <= _NO_FILE


def list_files(issue: dict) -> set[str]:
    """Return the paths under `Files to Modify`, in lower case. Empty if any line isn't clear."""
    # GitHub's editor ends lines with \r\n.
    body = strip_markdown_code((issue.get("body") or "").replace("\r\n", "\n"))
    paths: set[str] = set()
    for section in _FILES_SECTION.finditer(body):
        for line in filter(None, map(str.strip, section["list"].splitlines())):
            text = re.sub(r"^([-*+]|\d+[.)])\s+(\[.\]\s+)?", "", line).casefold()
            match = _FILES_LINE.fullmatch(text)
            if not match or not all(map(_is_path, _split_paths(match["paths"]))) or "://" in line:
                return set()
            # A path in the remark counts too. At worst, the issue then waits for others.
            paths |= {_to_path(name) for name in _split_paths(text) if _is_path(name)}
    return paths


def _overlap(paths: set[str], others: set[str]) -> bool:
    """True if a path is in both, or is a folder with a path of the other."""
    return any(
        "." in (a, b) or f"{a}/".startswith(f"{b}/") or f"{b}/".startswith(f"{a}/")
        for a in paths
        for b in others
    )


def _read_dependencies(number: int) -> list[int]:
    command = ["gh", "api", f"repos/{impl.cfg.repo}/issues/{number}"]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0 and re.search(r"HTTP 4(04|10)", result.stderr or ""):
        return []
    impl.stop_if_failed(result, f"Dependency #{number} couldn't be read from GitHub")
    answer = impl.read_answer(result, f"Dependency #{number} couldn't be read from GitHub", dict)
    return parse_dependency_numbers(answer.get("body") or "")


def _depends_on(issue: dict, number: int, known: dict[int, list[int]]) -> bool:
    """True if the issue depends on *number*, also through others. *known* saves calls of GitHub."""
    todo, seen = parse_dependency_numbers(issue.get("body") or ""), set()
    while todo:
        dependency = todo.pop()
        if dependency == number:
            return True
        if dependency not in seen:
            seen.add(dependency)
            if dependency not in known:
                known[dependency] = _read_dependencies(dependency)
            todo += known[dependency]
    return False


def can_build_beside(issue: dict, others: list[dict], known: dict[int, list[int]]) -> bool:
    """True if *issue* can be built at the same time as all of the *others*."""
    if not others:
        return True
    lists = [list_files(i) for i in (issue, *others)]
    if not all(paths and not any(map(_SHARED_FILE.fullmatch, paths)) for paths in lists):
        return False
    return not any(
        _overlap(lists[0], paths)
        or _depends_on(issue, other["number"], known)
        or _depends_on(other, issue["number"], known)
        for other, paths in zip(others, lists[1:], strict=True)
    )


# --- The lock of an issue ---


def _locks(ctx: RepoContext) -> Path:
    return ctx.data_dir / "building"


def _lock_file(number: int, ctx: RepoContext) -> Path:
    return _locks(ctx) / f"{running.checkout_id(ctx.repo_dir)}-{number}.json"


def _read_note(lock: int) -> dict:
    try:
        return json.loads(os.pread(lock, 1_000_000, 0))
    except ValueError:  # empty, or its process was killed while it wrote
        return {}


def take_lock(path: Path) -> int | None:
    """Return the open and locked file of an issue, or None if a build has it.

    If a killed build had it, this first ends the agent or the tests that it left behind. They
    would go on changing the files of the next build.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock)
        return None
    if commands := _read_note(lock).get("commands"):
        shell.end_leftovers({int(pid): seen for pid, seen in commands.items()})
    os.ftruncate(lock, 0)
    return lock


def find_living_builds(ctx: RepoContext) -> str:
    """Name the builds of an earlier run in this checkout that are still going, or return "".

    The caller holds the lock of the checkout, so it isn't the parent of any.
    """
    found = []
    for path in sorted(_locks(ctx).glob(f"{running.checkout_id(ctx.repo_dir)}-*.json")):
        lock = take_lock(path)
        if lock is not None:
            os.close(lock)
            continue
        with open(path) as file:
            pid = _read_note(file.fileno()).get("pid", "unknown")
        found.append(f"#{path.stem.partition('-')[2]} (PID {pid})")
    return " and ".join(found)


# --- The child ---


class _Note:
    """Keeps the PID of this child and of the commands that it is running in the file of its lock."""

    def __init__(self, lock: int):
        self._file, self._mutex = lock, threading.Lock()  # mutants run in several threads
        self._commands: dict[int, float] = {}
        self._write()

    def on_command(self, pid: int, is_running: bool) -> None:
        with self._mutex:
            if is_running:
                self._commands[pid] = time.time()
            else:
                self._commands.pop(pid, None)
            self._write()

    def _write(self) -> None:
        note = json.dumps({"pid": os.getpid(), "commands": self._commands})
        with contextlib.suppress(OSError):  # a full disk is no reason to fail
            os.ftruncate(self._file, 0)
            os.pwrite(self._file, note.encode(), 0)


@dataclass
class _Job:
    """What a child gets on its standard input."""

    cfg: impl.AutoLoopConfig
    ctx: RepoContext
    issue: dict
    options: dict  # for `implement_single_issue`
    lock: int  # open files that it inherits
    answer: int
    run_pid: int


@dataclass
class _Answer:
    is_built: bool | None = False  # as `implement_single_issue` returns it
    error: SystemicError | None = None
    pr_number: int | None = None


def build_in_child() -> None:
    """Build the issue that the parent chose, and write the answer."""
    with exit_on_signals():
        job: _Job = pickle.load(sys.stdin.buffer)
        os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
        for file in (job.lock, job.answer):  # the agent must not keep them open
            os.set_inheritable(file, False)
        sys.stdout.reconfigure(line_buffering=True)  # so that lines of git come in the right order
        impl.cfg, running.run_pid = job.cfg, job.run_pid
        if job.cfg.forge == "gitlab":
            replace_gh()
        shell.on_command = _Note(job.lock).on_command
        answer, prs = _Answer(), []
        with shell.safe_output(prefix=f"#{job.issue['number']} | "):
            try:
                answer.is_built = impl.implement_single_issue(
                    job.issue, ctx=job.ctx, created_prs=prs, **job.options
                )
            except SystemicError as exc:
                answer.error = exc
        if prs:
            answer.pr_number = prs[0]["pr_number"]
        with open(job.answer, "wb") as file:
            pickle.dump(answer, file)


# --- The parent ---


@dataclass
class _Build:
    issue: dict
    proc: subprocess.Popen
    answer: IO[bytes]
    beside: list[_Build]  # the builds that ran at the same time
    pr_number: int | None = None
    changed: set[str] = field(default_factory=set)

    @property
    def number(self) -> int:
        return self.issue["number"]


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    for index, (name, value) in enumerate(_GIT_SETTINGS.items(), start=count):
        env |= {f"GIT_CONFIG_KEY_{index}": name, f"GIT_CONFIG_VALUE_{index}": value}
    return {**env, "GIT_CONFIG_COUNT": str(count + len(_GIT_SETTINGS))}


def _start(issue: dict, ctx: RepoContext, options: dict, beside: list[_Build]) -> _Build:
    lock = take_lock(_lock_file(issue["number"], ctx))
    if lock is None:
        raise RuntimeError(f"#{issue['number']} is already being built")
    try:
        answer = tempfile.TemporaryFile()  # noqa: SIM115 - read when the build has ended
        job = _Job(impl.cfg, ctx, issue, options, lock, answer.fileno(), os.getpid())
        with tempfile.TemporaryFile() as stdin:
            pickle.dump(job, stdin)
            stdin.seek(0)
            proc = subprocess.Popen(
                # -P: no module comes from the folder of the repo.
                [sys.executable, "-P", "-c", _CHILD, f"#{issue['number']}"],
                stdin=stdin,
                pass_fds=(lock, answer.fileno()),
                env=_child_env(),
                start_new_session=True,  # Ctrl-C reaches only the parent, which passes it on
            )
    finally:
        os.close(lock)  # the child has it now
    build = _Build(issue, proc, answer, list(beside))
    for other in beside:
        other.beside.append(build)
    return build


def _wait_for_one(builds: list[_Build]) -> _Build:
    while True:
        for build in builds:
            if build.proc.poll() is not None:
                return build
        time.sleep(_POLL_SECONDS)


def _stop(builds: list[_Build]) -> None:
    """Let the children clean up and end, as after a signal."""
    for build in builds:
        build.proc.terminate()
    deadline = time.monotonic() + _STOP_SECONDS
    try:
        for build in builds:
            build.proc.wait(timeout=max(0, deadline - time.monotonic()))
    except (subprocess.TimeoutExpired, Interrupted):  # another signal, more than 10 seconds later
        for build in builds:
            if build.proc.poll() is None:
                shell.end_leftovers({build.proc.pid: time.time()})


def _read_answer(build: _Build, ctx: RepoContext) -> _Answer:
    build.answer.seek(0)
    with build.answer as file:
        try:
            return pickle.load(file)
        except (EOFError, pickle.UnpicklingError):
            pass
    code = build.proc.returncode  # negative: the number of a signal, such as -9 after `kill -9`
    print(f"The build of #{build.number} ended without a result (exit code {code}).")
    if (lock := take_lock(_lock_file(build.number, ctx))) is not None:
        os.close(lock)
    # Its calls of `gh` go on without it, and one of them can be about to change the labels.
    if shell.is_group_running(build.proc.pid):
        # Said before the wait, which Ctrl-C can end.
        print(
            f"  A command of it is still running. If #{build.number} is `in-progress` later and has"
        )
        print(say("  no pull request, run this to build it again:"))
        print(f"  {impl.back_to_ready_command(build.number)}")
        shell.wait_for_group(build.proc.pid, _CALL_SECONDS)
    impl.settle_killed_build(build.issue, ctx)
    return _Answer()


def _name_overlaps(build: _Build, ctx: RepoContext) -> None:
    """Say on the pull request if one that was built at the same time changes the same files."""
    base, branch = default_branch_ref(impl.cfg), impl.build_branch_name(build.issue)
    command = ["git", "diff", "--name-only", "-z", f"{base}...origin/{branch}"]
    diff = subprocess.run(
        command, cwd=ctx.repo_dir, capture_output=True, text=True, errors="replace"
    )
    build.changed = set(filter(None, diff.stdout.split("\0")))
    for other in build.beside:
        if not (both := sorted(build.changed & other.changed)):
            continue
        names = ", ".join(f"`{name}`" for name in both[:_MAX_NAMED])
        if len(both) > _MAX_NAMED:
            names += f" and {len(both) - _MAX_NAMED} more"
        mark = "!" if impl.cfg.forge == "gitlab" else "#"  # there, #5 is always an issue
        both = f"{mark}{build.pr_number} and {mark}{other.pr_number}"
        print(f"{both} change the same files: {names}")
        comment = (
            f"**{mark}{other.pr_number} was built at the same time and changes the same files:** "
            f"{names}. After one of the two is merged, the other one may have a conflict, or need "
            "its tests again."
        )
        command = ["gh", "pr", "comment", str(build.pr_number), "--repo", impl.cfg.repo]
        subprocess.run([*command, "--body", publishable(comment)])


def build_side_by_side(
    ctx: RepoContext,
    max_issues: int,
    max_parallel: int,
    skipped: set[int],
    before_build: Callable[[int], bool] | None,
    after_build: Callable[[int], None] | None,
    options: dict,
) -> impl.BatchResult:
    """Do the work of `run_batch` with up to *max_parallel* builds at the same time.

    The issues start in their usual order. If the next one can't be built beside those that are
    running, it waits for them, and so do all after it. The outcomes are in the order in which the
    builds ended.
    """
    sys.stdout.reconfigure(line_buffering=True)
    result, builds = impl.BatchResult(), []
    known: dict[int, list[int]] = {}
    is_closed = False  # no other build may start
    try:
        while True:
            while (
                not is_closed and len(builds) < max_parallel and len(result.outcomes) < max_issues
            ):
                try:
                    issue = impl.next_issue(result.outcomes.keys(), skipped)
                    others = [build.issue for build in builds]
                    can_start = issue is not None and can_build_beside(issue, others, known)
                except Exception as exc:  # whatever it is, the running builds go on
                    if not isinstance(exc, SystemicError):
                        logging.exception("The next issue couldn't be chosen")
                        exc = SystemicError(f"The next issue couldn't be chosen: {exc!r}")
                    result.stopped, is_closed = exc, True
                    break
                if issue is None and not builds:
                    print("No more ready issues.")
                if not can_start:
                    break
                if before_build and not before_build(issue["number"]):
                    is_closed = True
                    break
                with signals_held():
                    builds.append(_start(issue, ctx, options, builds))
                result.outcomes[issue["number"]] = False
            if not builds:
                return result
            build = _wait_for_one(builds)
            builds.remove(build)
            answer = _read_answer(build, ctx)
            del result.outcomes[build.number]  # to put it at the end
            result.outcomes[build.number] = answer.is_built
            if impl._is_protected(build.issue):
                result.outcomes[build.number] = None
            if answer.error:
                result.stops[build.number] = answer.error
                result.stopped, is_closed = result.stopped or answer.error, True
            if after_build:
                after_build(build.number)
            if answer.pr_number:
                build.pr_number = answer.pr_number
                _name_overlaps(build, ctx)
    except BaseException:
        _stop(builds)
        raise

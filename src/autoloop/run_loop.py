"""`autoloop run`: build one issue after another, and wait for merges, until nothing is left.

Files in autoloop's data folder:
- `run_end.json`: why the last run ended. See `read_last_end`.
- `run-<checkout>.json`: the run of this checkout and what it builds, while it runs.
- `run-<checkout>-stop.json`: what `--stop` writes. It names the run, so it can't end a later one.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Mapping, Set
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import autoloop.implement_issue as impl
from autoloop.config import AutoLoopConfig, RepoContext, SystemicError, default_branch_name
from autoloop.gitlab import GitLabError, _project, ask, check_before_run, say
from autoloop.interrupt import Interrupted, exit_on_signals, first_ctrl_c, signals_held
from autoloop.redact import clean_output
from autoloop.review_queue import parse_dependency_numbers
from autoloop.running import checkout_id, name_issues
from autoloop.shell import own_sessions, run_command, safe_output

LOOK_AGAIN_SECONDS = 5 * 60
RETRY_SECONDS = (5 * 60, 15 * 60, 60 * 60)  # after a failed call of Claude or GitHub
STOP_POLL_SECONDS = 1
GITHUB_SECONDS = 30  # for one call. `--stop` promises an end within a minute
MAX_FAILED_BUILDS = 2  # in a row
MAX_NAMED = 10  # in one line

TIMER_HINT = (
    "If a timer starts `autoloop run`, it starts it again at its next time. To keep it off:\n"
    "  systemctl --user disable --now <name>.timer"
)


# --- Files ---


def _run_file(ctx: RepoContext, suffix: str = "") -> Path:
    # Clones of one repo share the data folder.
    return ctx.data_dir / f"run-{checkout_id(ctx.repo_dir)}{suffix}.json"


def _end_file(ctx: RepoContext) -> Path:
    return ctx.data_dir / "run_end.json"


def _read(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f"{path.name}.{os.getpid()}")
    draft.write_text(json.dumps(data), encoding="utf-8")
    draft.replace(path)  # a reader never sees half a file


def read_last_end(ctx: RepoContext) -> dict | None:
    """Return why the last `autoloop run` of this repo ended: `reason`, `time`, `exit_code`.

    `time` is in ISO format, in UTC. None if there was no run, if it is still running, or if it
    couldn't write the reason, as after `kill -9`.
    """
    return _read(_end_file(ctx))


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _clock(moment: str) -> str:
    """Show a time of `_now` in the local time zone, with the date if it isn't today."""
    local = datetime.fromisoformat(moment).astimezone()
    is_today = local.date() == datetime.now().date()
    return local.strftime("%H:%M" if is_today else "%Y-%m-%d %H:%M")


# --- --stop ---


def _find_run(ctx: RepoContext) -> dict | None:
    """Return the state of the run that holds the lock of this checkout, or None."""
    state = _read(_run_file(ctx))
    try:
        pid = int((ctx.repo_dir / ".autoloop.lock").read_text())
        os.kill(pid, 0)
    except PermissionError:
        pass  # it runs, as another user
    except (OSError, ValueError):
        return None
    return state if state and state["pid"] == pid else None


def request_stop(ctx: RepoContext) -> None:
    """Ask the run of this checkout to end after the current build, and say what that means."""
    run = _find_run(ctx)
    if run:
        _write(_run_file(ctx, "-stop"), {"id": run["id"], "time": _now()})
        # Read after the request was written, so either this shows a build or the run sees the
        # request before it starts one.
        run, asked = _find_run(ctx), run
        if not run or run["id"] != asked["id"]:
            _run_file(ctx, "-stop").unlink(missing_ok=True)
            run = None
    if not run:
        print(f"Nothing to stop: no `autoloop run` is running in {ctx.repo_dir}.")
        return
    if len(run.get("issues", [])) > 1:  # an older version has only `issue`
        print(f"Finishing the builds of {name_issues(run['issues'])} first.")
        print("Then `autoloop run` ends.")
    elif run["issue"]:
        print(
            f"Finishing the build of #{run['issue']} first, which has been running since "
            f"{_clock(run['since'])}. Then `autoloop run` ends."
        )
    else:
        print("No issue is being built. `autoloop run` ends within a minute, or as soon as its")
        print("checks before the next build are done.")
    print(f"To stop it now: kill {run['pid']}")
    print(TIMER_HINT)


# --- What is left to do ---


@dataclass
class Work:
    """What is left in the repo."""

    can_build: bool = False
    waiting: list[str] = field(default_factory=list)  # what the loop waits for
    stuck: list[str] = field(default_factory=list)  # issues that no merge can unblock
    put_aside: list[int] = field(default_factory=list)  # still `ready`, but not built by this run
    exclude: set[int] = field(default_factory=set)


def _gh(what: str, *args: str) -> subprocess.CompletedProcess:
    """Run a `gh` command that reads *what*. Raises SystemicError if it hangs."""
    try:
        return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=GITHUB_SECONDS)
    except subprocess.TimeoutExpired as exc:
        problem = f"no answer within {GITHUB_SECONDS} seconds"
        raise SystemicError(say(f"{what} couldn't be read from GitHub: {problem}")) from exc


def _gh_json(what: str, *args: str) -> list | dict:
    """Return the answer of a `gh` command. Raises SystemicError if there is none."""
    result = _gh(what, *args)
    impl.stop_if_failed(result, f"{what} couldn't be read from GitHub")
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise SystemicError(say(f"{what} couldn't be read from GitHub: {exc}")) from exc


def _names(item: dict) -> set[str]:
    return {label["name"] for label in item.get("labels") or []}


def _person_note(labels: set[str]) -> str:
    """Name the labels that say that a person has to act."""
    found = sorted(labels & {"needs-human", "needs-design"})
    return f" ({', '.join(found)})" if found else ""


def _list_own_prs(cfg: AutoLoopConfig) -> dict[int, dict]:
    """Return autoloop's open pull requests, by the issue that they are for."""
    fields = "number,headRefName,isCrossRepository,labels"
    options = ["--repo", cfg.repo, "--state", "open", "--limit", "500", "--json", fields]
    found = {}
    for pr in _gh_json("The open pull requests", "pr", "list", *options):
        match = re.match(r"autoloop/(\d+)-", pr["headRefName"])
        if match and not pr["isCrossRepository"]:
            found[int(match.group(1))] = pr
    return found


def _list_queue(cfg: AutoLoopConfig) -> dict[int, dict]:
    """Return the open issues that `implement` builds now or once their dependencies are closed."""
    queue = {}
    for label in ("ready", "blocked"):
        options = ["--repo", cfg.repo, "--label", label, "--state", "open"]
        options += ["--limit", str(impl.QUEUE_LIMIT), "--json", "number,title,body,labels"]
        for issue in _gh_json(f"The issues labeled `{label}`", "issue", "list", *options):
            if not impl.PARKED_LABELS & _names(issue):
                queue[issue["number"]] = issue
    return queue


def _read_dependency(number: int, cfg: AutoLoopConfig) -> tuple[str, str]:
    """Return "met", "open" or "dead" (nothing but an edit can help), and words for the message."""
    result = _gh(f"Issue #{number}", "api", f"repos/{cfg.repo}/issues/{number}")
    if result.returncode != 0 and re.search(r"HTTP 4(04|10)", result.stderr or ""):
        return "dead", f"#{number}, which doesn't exist"
    impl.stop_if_failed(result, f"Issue #{number} couldn't be read from GitHub")
    issue = json.loads(result.stdout)
    if issue["state"].lower() == "open":
        return "open", f"#{number}{_person_note(_names(issue))}"
    if (issue.get("state_reason") or "").lower() == "completed":  # as in `dependencies_met`
        return "met", ""
    how = "not by a merge" if cfg.forge == "gitlab" else "not as completed"
    return "dead", f"#{number}, which is closed, but {how}"


def look_for_work(
    cfg: AutoLoopConfig,
    built: Set[int] = frozenset(),
    latest: Mapping[int, bool | None] = {},
    put_aside: Set[int] = frozenset(),
) -> Work:
    """Ask GitHub whether an issue can be built, and if not, what is waited for.

    An issue in *built* had its pull request opened by this run. While that is open, the issue
    isn't built again, even if it is still `ready` because the label couldn't be changed.
    *latest* is what the last build did, a moment ago. GitHub may not show its label and its pull
    request yet, so the issue isn't built again now, and a missing pull request is waited for.
    An issue in *put_aside* needed a person before a build. This run doesn't look at it again.
    Changes nothing, and raises an exception if any answer is missing.
    """
    queue = _list_queue(cfg)
    own_prs = _list_own_prs(cfg)
    work = Work(exclude=(built & own_prs.keys()) | latest.keys() | put_aside)
    work.put_aside = sorted(put_aside & queue.keys())
    queue = {number: issue for number, issue in queue.items() if number not in work.exclude}
    for number, pr in sorted(own_prs.items()):
        note = _person_note(_names(pr))
        work.waiting.append(say(f"pull request #{pr['number']} for issue #{number}{note}"))

    for number in [n for n, is_built in latest.items() if is_built and n not in own_prs]:
        work.waiting.append(say(f"GitHub to list the pull request for issue #{number}"))

    unmet: dict[int, dict[int, tuple[str, str]]] = {}
    known: dict[int, tuple[str, str]] = {number: ("open", f"#{number}") for number in queue}
    for number, issue in sorted(queue.items()):
        unmet[number] = {}
        for dependency in parse_dependency_numbers(issue.get("body") or ""):
            if dependency not in known:
                known[dependency] = _read_dependency(dependency, cfg)
            if known[dependency][0] != "met":
                unmet[number][dependency] = known[dependency]
        if unmet[number]:
            continue
        reason = impl.open_pr_block_reason(number, GITHUB_SECONDS)
        if reason is None:
            work.can_build = True
            work.waiting = [f"#{number}, which looks ready, but wasn't picked"]  # if so
            return work
        if reason.startswith(impl.LOOKUP_FAILED):
            raise SystemicError(f"#{number}: {say(reason)}")
        work.waiting.append(f"#{number}, {say(reason)}")

    # An issue has a chance if each open dependency is outside the queue, where a person or a
    # pull request closes it, or has a chance itself. What is left then waits for itself or for
    # something that never comes.
    hopeful = {number for number in queue if not unmet[number]} | own_prs.keys()
    while new := {
        number
        for number in queue.keys() - hopeful
        if all(
            state == "open" and (dependency not in queue or dependency in hopeful)
            for dependency, (state, _) in unmet[number].items()
        )
    }:
        hopeful |= new
    for number in sorted(n for n in queue if unmet[n]):
        if number in hopeful:
            words = " and ".join(text for _, text in unmet[number].values())
            work.waiting.append(f"#{number}, which depends on {words}")
            continue
        words = [
            text
            for dependency, (state, text) in unmet[number].items()
            if state == "dead" or (dependency in queue and dependency not in hopeful)
        ]
        work.stuck.append(f"#{number} depends on {' and '.join(words)}")
    return work


def _join(items: list[str]) -> str:
    more = [f"{len(items) - MAX_NAMED} more"] if len(items) > MAX_NAMED else []
    return "; ".join(items[:MAX_NAMED] + more)


def _describe_rest(work: Work) -> str:
    """Name the issues that are neither built nor waited for."""
    parts = []
    if work.put_aside:
        numbers = ", ".join(f"#{number}" for number in work.put_aside)
        parts.append(f"Put aside in this run, and still `ready` or `blocked`: {numbers}")
    if work.stuck:
        words = "Some issues can't be built until you change what they depend on"
        parts.append(f"{words}: {_join(work.stuck)}")
    return ". ".join(parts)


# --- The loop ---


class _Run:
    def __init__(self, ctx: RepoContext, cfg: AutoLoopConfig, options: dict, max_parallel: int = 1):
        self.ctx, self.cfg, self.options = ctx, cfg, options
        self.max_parallel = max_parallel
        self.id = uuid.uuid4().hex
        self.issues: dict[int, str] = {}  # the ones that are being built, and since when
        self.stop_time = ""
        self.built: set[int] = set()  # the issues that got a pull request
        self.latest: dict[int, bool | None] = {}  # the outcome of the last build
        self.put_aside: set[int] = set()  # the issues that need a person before a build
        self.unsettled: set[int] = set()

    def set_issues(self, issues: dict[int, str]) -> None:
        """Remember what is being built, also for `--stop` in another terminal."""
        self.issues = issues
        first, since = next(iter(issues.items()), (None, _now()))
        state = {"id": self.id, "pid": os.getpid(), "issue": first, "since": since}
        _write(_run_file(self.ctx), {**state, "issues": list(issues)})

    def on_ctrl_c(self) -> None:
        self.stop_time = _now()
        what = "builds" if len(self.issues) > 1 else "build"
        names = name_issues(self.issues)
        first = f"Finishing the {what} of {names} first." if names else "Ending."
        text = f"\n{first} Press Ctrl-C again to stop now.\n"
        with contextlib.suppress(OSError):
            os.write(1, text.encode())  # `print` can fail in a signal handler

    def is_stopped(self) -> bool:
        if not self.stop_time:
            request = _read(_run_file(self.ctx, "-stop"))
            if request and request.get("id") == self.id:
                self.stop_time = request["time"]
        return bool(self.stop_time)

    def pause(self, seconds: float) -> None:
        """Wait, but not after a stop request."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0 and not self.is_stopped():
            time.sleep(min(left, STOP_POLL_SECONDS))

    def settle(self) -> None:
        """Label the issues of stopped builds, in case GitHub couldn't be reached right then."""
        for number in sorted(self.unsettled):
            if "in-progress" in self.read_labels(number):
                has_pr = number in _list_own_prs(self.cfg)
                labels = ("--remove-label", "in-progress", "--add-label", "in-review")
                labels = labels if has_pr else impl.BACK_TO_READY
                if not impl.change_labels(number, *labels, timeout=GITHUB_SECONDS):
                    raise SystemicError(f"The labels of #{number} couldn't be changed")
            self.unsettled.remove(number)

    def read_labels(self, number: int) -> set[str]:
        """Return the labels of an issue that was built, or none if it has been deleted."""
        if self.cfg.forge != "gitlab":
            fields = ["--repo", self.cfg.repo, "--json", "labels"]
            return _names(_gh_json(f"Issue #{number}", "issue", "view", str(number), *fields))
        # Without `gh`, for which an issue that turned confidential during the build isn't there.
        try:
            return set(ask(f"{_project(self.cfg.repo)}/issues/{number}")["labels"])
        except GitLabError as exc:
            if exc.status != 404:
                raise SystemicError(f"Issue #{number} couldn't be read: {exc}") from exc
        # It looks the same if the login may not see it any more. Then this raises SystemicError.
        check_before_run("run", self.cfg.repo, self.ctx.repo_dir)
        print(f"  #{number} doesn't exist any more.")
        return set()

    def before_build(self, number: int) -> bool:
        self.set_issues({**self.issues, number: _now()})  # first: see `request_stop`
        if self.is_stopped():
            self.after_build(number)
            return False
        return True

    def after_build(self, number: int) -> None:
        self.set_issues({n: since for n, since in self.issues.items() if n != number})

    def build(self, exclude: set[int], is_retry: bool) -> impl.BatchResult:
        """Build one issue, or up to `max_parallel` at the same time, from the newest default branch.

        With several, it waits for all of them, so that nothing is tidied up during a build.
        """
        if self.cfg.forge == "gitlab":
            attacks = self.cfg.review_depth == "attack"
            check_before_run("run", self.cfg.repo, self.ctx.repo_dir, attacks=attacks)
        fetch = ["git", "fetch", "origin", default_branch_name(self.cfg)]
        fetched = run_command(fetch, cwd=self.ctx.repo_dir, capture_output=True, text=True)
        impl.stop_if_failed(fetched, "The default branch couldn't be fetched")
        try:
            result = impl.run_batch(
                self.ctx,
                max_issues=self.max_parallel,
                max_parallel=self.max_parallel,
                exclude=exclude,
                before_build=self.before_build,
                after_build=self.after_build,
                is_retry=is_retry,
                **self.options,
            )
        finally:
            self.set_issues({})
        self.latest = {} if result.stopped else result.outcomes
        for number, is_built in result.outcomes.items():
            stop = result.stops.get(number)
            if is_built or isinstance(stop, impl.ReviewUnfinishedError):
                self.built.add(number)
            else:
                self.built.discard(number)
            if is_built is None:
                self.put_aside.add(number)
            if stop:
                self.unsettled.add(number)
        return result

    def is_session_open(self) -> bool:
        """True if someone uses Claude Code in the folder that a build would change."""
        if self.cfg.implement_isolation == "worktree":
            return False
        return impl.detect_active_claude_session(str(self.ctx.repo_dir)) is True

    def work(self) -> tuple[int, str]:
        """Build and wait until the run has to end. Returns the exit code and the reason."""
        failed: list[int] = []  # the latest builds to end, if they have no pull request
        retries = 0
        said = ""
        while not self.is_stopped():
            try:
                self.settle()
                work = look_for_work(self.cfg, self.built, self.latest, self.put_aside)
                if not work.can_build:
                    if not work.waiting:
                        rest = _describe_rest(work)
                        return 0, f"nothing left. {rest}" if rest else "nothing left"
                elif self.is_session_open():
                    work.waiting = [f"the Claude Code session in {self.ctx.repo_dir} to be closed"]
                else:
                    result = self.build(work.exclude, is_retry=retries > 0)
                    for number, is_built in result.outcomes.items():
                        if number in self.built:
                            failed = []
                        elif is_built is False and number not in result.stops:
                            failed.append(number)
                    if result.stopped:
                        raise result.stopped
                    if len(failed) >= MAX_FAILED_BUILDS:
                        numbers = name_issues(failed[-MAX_FAILED_BUILDS:])
                        return 1, say(f"two builds in a row without a pull request: {numbers}")
                    if result.outcomes:
                        retries, said = 0, ""
                        continue
            except Exception as exc:
                if not isinstance(exc, SystemicError):
                    logging.exception("autoloop run: unexpected error")
                reason = clean_output(str(exc)).strip()
                with contextlib.suppress(Exception):  # the next pass tries it again
                    self.settle()
                if self.is_stopped():
                    break
                if retries == len(RETRY_SECONDS):
                    return 1, reason
                seconds = RETRY_SECONDS[retries]
                retries += 1
                print(f"{reason}\nTrying again in {seconds / 60:.0f} minutes.")
                said = ""
                self.pause(seconds)
                continue
            retries, self.latest = 0, {}
            text = f"Waiting for {_join(work.waiting)}. Looking again every 5 minutes."
            if rest := _describe_rest(work):
                text += f" {rest}."
            if text != said and not self.is_stopped():
                print(text)
                said = text
            self.pause(LOOK_AGAIN_SECONDS)
        return 0, f"stopped by you at {_clock(self.stop_time)}"

    def end(self, code: int, reason: str) -> None:
        """Say why the run ended, and keep that for `read_last_end`."""
        end = {"reason": reason, "time": _now(), "exit_code": code}
        try:
            _write(_end_file(self.ctx), end)
            for suffix in ("", "-stop"):
                _run_file(self.ctx, suffix).unlink(missing_ok=True)
        except OSError as exc:
            logging.warning("The reason for the end couldn't be saved: %s", exc)
        with contextlib.suppress(OSError):  # the output may be a terminal that was closed
            print(f"`autoloop run` ended: {reason}", flush=True)


def run(
    ctx: RepoContext,
    cfg: AutoLoopConfig,
    require_design: bool = False,
    auto_fix: bool = False,
    max_parallel: int = 1,
) -> int:
    """Build issues until nothing is left, and return the exit code."""
    impl.cfg = cfg
    sys.stdout.reconfigure(line_buffering=True)  # the output may be a log that someone reads
    options = {"require_design": require_design, "auto_fix": auto_fix}
    this = _Run(ctx, cfg, options, impl.limit_parallel(max_parallel))
    with safe_output(), exit_on_signals(), first_ctrl_c(this.on_ctrl_c), own_sessions():
        try:
            if not impl.acquire_lock(ctx.repo_dir):
                print("`autoloop run` was not started: only one run or build at a time.")
                return 1
            if impl.has_living_builds(ctx):
                print("`autoloop run` was not started.")
                return 1
            code, reason = 1, "an unknown error"
            try:
                _end_file(ctx).unlink(missing_ok=True)
                this.set_issues({})
                code, reason = this.work()
            except Interrupted as exc:
                code, reason = exc.code, f"stopped at once by {exc.signal_name}"
            except SystemExit as exc:  # a build can't start in this checkout
                code, reason = 1, str(exc.__cause__ or exc)
            except Exception as exc:
                logging.exception("autoloop run failed")
                code, reason = 1, f"{type(exc).__name__}: {exc}"
            finally:
                with signals_held():
                    this.end(code, reason)
            return code
        finally:
            impl.release_lock(ctx.repo_dir)

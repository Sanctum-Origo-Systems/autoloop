"""`autoloop run` builds until nothing is left (#769).

Most of these tests run the whole loop: the real command in real git repos, with stand-ins for
`claude` and `gh`. The stand-in for GitHub knows several pull requests, and a test can merge them.
Only the times between two looks are shorter.
"""

import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from autoloop import implement_issue as impl
from autoloop import interrupt, run_loop, shell
from autoloop.cli import main
from autoloop.config import AutoLoopConfig, RepoContext, SystemicError
from autoloop.interrupt import exit_on_signals, first_ctrl_c
from tests.test_failed_calls import APPROVED, REJECTED, World, _commit, _git, fails, works
from tests.test_interrupted_build import LONG, PAUSE, _finish, _wait_for, helpers

__all__ = ["helpers"]

GH = """\
import fcntl, json, re, sys
from pathlib import Path
world, args = Path(__file__).parent.parent, sys.argv[1:]
what, number = " ".join(args[:2]), args[2] if len(args) > 2 else ""
lock = open(world / "github.lock", "w")
fcntl.flock(lock, fcntl.LOCK_EX)
state = json.loads((world / "github.json").read_text())
state["calls"].append(args)
issues, prs = state["issues"], state["prs"]

def option(name, default=None):
    return args[args.index(name) + 1] if name in args else default

def git(*command):
    import subprocess  # slow to import, and most calls don't need it
    return subprocess.run(["git", *command], check=True, capture_output=True, text=True).stdout

def edit(item):
    names = [label["name"] for label in item["labels"]]
    for flag, name in zip(args, args[1:]):
        if flag == "--remove-label" and name in names:
            names.remove(name)
        elif flag == "--add-label" and name not in names:
            names.append(name)
    item["labels"] = [{"name": name} for name in names]

def reply():
    if any(" ".join(args).startswith(call) for call in state["down"]):
        print("error connecting to api.github.com", file=sys.stderr)
        return 1
    if what == "issue list":
        label, wanted = {"name": option("--label")}, option("--state")
        found = [i for i in issues.values() if label in i["labels"] and i["state"] == wanted]
        if len(found) > 9:
            found.reverse()  # newest first
        print(json.dumps(found[: int(option("--limit", "30"))]))
    elif what == "issue view":
        print(json.dumps({**issues[number], "comments": []}))
    elif what == "issue edit":
        edit(issues[number])
    elif what == "pr list":
        head = option("--head")
        found = [p for p in prs.values() if p["state"] == "OPEN" and head in (None, p["headRefName"])]
        print(json.dumps(found))
    elif what == "pr create":
        new = str(len(prs) + 101)
        url = "https://github.com/acme-corp/widget/pull/" + new
        prs[new] = {"number": int(new), "headRefName": option("--head"), "title": option("--title"),
            "labels": [], "state": "OPEN", "isCrossRepository": False, "url": url}
        print(url)
    elif what == "pr edit":
        edit(prs[number])
    elif what == "pr view" and number in prs:
        head = git("ls-remote", "origin", prs[number]["headRefName"]).split()[0]
        print(json.dumps({**prs[number], "headRefOid": head, "commits": [{"oid": head}],
            "body": "", "comments": [], "mergeable": "MERGEABLE", "statusCheckRollup": []}))
    elif what == "pr diff":
        print(git("diff", "origin/main", "origin/" + prs[number]["headRefName"]))
    elif what == "pr checkout":
        git("checkout", prs[number]["headRefName"])
    elif what == "api graphql":
        issue = re.search(r"number=(\\d+)", " ".join(args))[1]
        nodes = state["other_prs"].get(issue, [])
        issue = {"closedByPullRequestsReferences": {"nodes": nodes}}
        repository = {"nameWithOwner": "acme-corp/widget", "issue": issue}
        print(json.dumps({"data": {"repository": repository}}))
    elif args[0] == "api" and "/issues/" in args[1]:
        issue = issues.get(args[1].rsplit("/", 1)[1])
        if not issue:
            print("gh: Not Found (HTTP 404)", file=sys.stderr)
            return 1
        print(json.dumps(issue))
    return 0

code = reply()
(world / "github.json").write_text(json.dumps(state))
lock.close()
sys.exit(code)
"""

# The real command, with shorter times. Signals that were ignored when this test run started would
# stay ignored.
START = """\
import json, signal, sys
from autoloop import cli, run_loop
for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(signum, signal.SIG_DFL)
settings, *sys.argv = json.loads(sys.argv[1])
if settings.pop("nohup", False):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
for name, value in settings.items():
    setattr(run_loop, name, value)
cli.main()
"""
SHORT = {"LOOK_AGAIN_SECONDS": 0.2, "RETRY_SECONDS": [0.1, 0.1, 0.1], "STOP_POLL_SECONDS": 0.05}
STUCK = {**SHORT, "LOOK_AGAIN_SECONDS": 600, "RETRY_SECONDS": [600]}  # as long as the real ones


def _labels(*names: str) -> list[dict]:
    return [{"name": name} for name in names]


def _issue(number: int, body: str = "", *labels: str, state: str = "open", reason=None) -> dict:
    return {
        "number": number,
        "title": "fix: greet the fox",
        "body": body,
        "labels": _labels(*(labels or ("ready",))),
        "state": state,
        "state_reason": reason,
    }


def _branch(number: int) -> str:
    return f"autoloop/{number}-fix-greet-the-fox"


def _pr(number: int, issue: int, *labels: str, **changes) -> dict:
    return {
        "number": number,
        "headRefName": _branch(issue),
        "labels": _labels(*labels),
        "state": "OPEN",
        "isCrossRepository": False,
        **changes,
    }


class LoopWorld(World):
    """A clone with a bare origin, whose GitHub has any issues and several pull requests."""

    def __init__(self, root: Path, isolation: str):
        super().__init__(root, isolation)
        code = f"#!{sys.executable}\n{PAUSE}{GH}".replace("sys.exit(code)", 'pause("after")')
        (root / "bin" / "gh").write_text(f"{code}\nsys.exit(code)\n")
        self.started: list[subprocess.Popen] = []
        self.set_issues(_issue(1))

    def set_issues(self, *issues: dict, prs=(), other_prs=None) -> None:
        self.github = {
            "issues": {str(issue["number"]): issue for issue in issues},
            "prs": {str(pr["number"]): pr for pr in prs},
            "other_prs": other_prs or {},  # by issue
            "calls": [],
            "down": [],
        }

    @contextmanager
    def change_github(self):
        with open(self.root / "github.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self.github
            yield state
            self.github = state

    @property
    def github(self) -> dict:
        def read():
            try:
                return json.loads((self.root / "github.json").read_text())
            except ValueError:  # it is being written
                return None

        _wait_for(lambda: read() is not None, "Reading the state")
        return read() or self.github

    @github.setter
    def github(self, state: dict) -> None:
        draft = self.root / "github.draft"
        draft.write_text(json.dumps(state))
        draft.replace(self.root / "github.json")

    def set_down(self, *calls: str) -> None:
        with self.change_github() as state:
            state["down"] = list(calls)

    def merge(self, number: int) -> None:
        """Merge the pull request for this issue on GitHub, which also closes the issue."""
        clone = self.root / f"merge-{number}"
        _git(self.root, "clone", "-q", str(self.origin), str(clone))
        _git(clone, "merge", "-q", "--no-ff", "-m", "merge", f"origin/{_branch(number)}")
        _git(clone, "push", "-q", "origin", "HEAD:main")
        with self.change_github() as state:
            for pr in state["prs"].values():
                if pr["headRefName"] == _branch(number):
                    pr["state"] = "MERGED"
            state["issues"][str(number)] |= {"state": "closed", "state_reason": "completed"}

    def start(self, *steps: dict, args=(), settings=SHORT, **options) -> subprocess.Popen:
        """Start `autoloop run`. Each call of Claude does the next one of *steps*."""
        if steps:
            (self.root / "steps.json").write_text(json.dumps(steps))
        proc = subprocess.Popen(
            [sys.executable, "-c", START, json.dumps([settings, "autoloop", "run", *args])],
            cwd=self.repo,
            text=True,
            start_new_session=True,
            **{"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, **options},
        )
        self.started.append(proc)
        return proc

    def autoloop(self, *args: str, cwd: Path | None = None) -> tuple[int, str]:
        done = subprocess.run(
            ["autoloop", *args],
            cwd=cwd or self.repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        return done.returncode, done.stdout

    def steps_left(self) -> int:
        return len(json.loads((self.root / "steps.json").read_text()))

    def wait_labeled(self, number: int, *labels: str) -> None:
        _wait_for(lambda: self.labels(number) == set(labels), f"The labels {labels} of #{number}")

    def wait_looks(self, count: int = 3) -> None:
        """Wait until the loop has asked for the open pull requests again and again."""
        before = len(self.calls("pr", "list"))
        _wait_for(lambda: len(self.calls("pr", "list")) >= before + count, "Another look")

    def wait_state(self, is_building: bool | None = None) -> dict:
        def read():
            try:
                [path] = [p for p in self.data.glob("run-*.json") if "-stop" not in p.name]
                state = json.loads(path.read_text())
            except ValueError:
                return None
            return None if is_building and not state["issue"] else state

        _wait_for(lambda: read() is not None, "The start of the run")
        return read()

    @property
    def data(self) -> Path:
        return RepoContext(self.repo).data_dir

    def end(self) -> dict | None:
        return run_loop.read_last_end(RepoContext(self.repo))

    def assert_ended(self, proc, code: int, reason: str) -> str:
        """The run ended like this, said so, and left nothing behind but the file with that."""
        actual, output = _finish(proc)
        assert actual == code, output
        end = self.end()
        assert re.search(reason, end["reason"]), output
        assert end["exit_code"] == code
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", end["time"])
        assert f"`autoloop run` ended: {end['reason']}" in output
        assert list(self.data.glob("run-*")) == []
        assert not (self.repo / ".autoloop.lock").exists()
        return output


@pytest.fixture(params=["worktree"])
def world(request, tmp_path, monkeypatch):
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "Test Bot")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "bot@example.com")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for var in [name for name in os.environ if name.startswith("AUTOLOOP_")]:
        monkeypatch.delenv(var)
    path = [str(tmp_path / "bin"), str(Path(sys.executable).parent), os.environ["PATH"]]
    monkeypatch.setenv("PATH", os.pathsep.join(path))
    world = LoopWorld(tmp_path, request.param)
    yield world
    for proc in world.started:
        if proc.poll() is None:
            proc.kill()
        with proc:
            pass


both = pytest.mark.parametrize("world", ["worktree", "off"], indirect=True)


def _build(name: str = "fox.txt") -> tuple[dict, dict]:
    return works(_commit(name)), works(result=APPROVED)


NO_CHANGES = works()  # a failed build: the agent did nothing


# --- Building and waiting ---


@both
def test_builds_the_next_issue_after_the_merge(world):
    """Issue 2 depends on issue 1. It is built from the default branch with the merge."""
    world.set_issues(_issue(1), _issue(2, "Depends on: #1"))
    proc = world.start(*_build("fox.txt"), *_build("den.txt"))
    world.wait_labeled(1, "in-review")
    world.wait_looks()
    assert world.steps_left() == 2  # no agent was started
    assert world.labels(2) == {"ready"}

    world.merge(1)
    world.wait_labeled(2, "in-review")
    assert set(world.files(_branch(2))) >= {"fox.txt", "den.txt"}
    world.wait_looks()
    world.merge(2)

    output = world.assert_ended(proc, 0, "^nothing left$")
    waiting = [line for line in output.splitlines() if line.startswith("Waiting")]
    assert waiting == [
        "Waiting for pull request #101 for issue #1; #2, which depends on #1. "
        "Looking again every 5 minutes.",
        "Waiting for pull request #102 for issue #2. Looking again every 5 minutes.",
    ]


def test_builds_a_blocked_issue_after_the_merge(world):
    """Not only the label `ready` counts."""
    world.set_issues(_issue(1), _issue(2, "Depends on: #1", "blocked"))
    proc = world.start(*_build("fox.txt"), *_build("den.txt"))
    world.wait_labeled(1, "in-review")
    world.wait_looks()
    world.merge(1)
    world.wait_labeled(2, "in-review")
    world.merge(2)
    world.assert_ended(proc, 0, "^nothing left$")


def test_nothing_to_do(world):
    world.set_issues(_issue(1, "", "ready", "needs-human"), _issue(2, "", "later"))
    world.assert_ended(world.start(), 0, "^nothing left$")
    assert [call for call in world.github["calls"] if call[1] in ("edit", "comment")] == []


def test_a_failed_build_is_not_repeated(world):
    world.set_issues(_issue(1), _issue(2))
    proc = world.start(NO_CHANGES, *_build())
    world.wait_labeled(2, "in-review")
    assert world.labels(1) == {"ready", "needs-human"}
    world.merge(2)
    world.assert_ended(proc, 0, "^nothing left$")
    assert world.steps_left() == 0


def test_two_failed_builds_in_a_row_end_it(world):
    world.set_issues(*map(_issue, (1, 2, 3)))
    proc = world.start(NO_CHANGES, NO_CHANGES, *_build())
    world.assert_ended(proc, 1, "two builds in a row without a pull request: #1 and #2")
    assert world.labels(3) == {"ready"}


def test_failure_success_and_failure_do_not_end_it(world):
    world.set_issues(*map(_issue, (1, 2, 3, 4)))
    proc = world.start(NO_CHANGES, *_build("a"), NO_CHANGES, *_build("b"))
    world.wait_labeled(4, "in-review")
    world.merge(2)
    world.merge(4)
    world.assert_ended(proc, 0, "^nothing left$")


def test_issues_that_wait_for_a_person_are_no_failed_builds(world):
    """Two with a protected file and two that need a design, and then one that can be built."""
    protected = "**Files:** `autoloop/config.toml`"
    design = ("ready", "design-required")
    world.set_issues(
        *(_issue(n, protected) for n in (1, 2)),
        *(_issue(n, "", *design) for n in (3, 4)),
        _issue(5),
    )
    proc = world.start(works(), works(), *_build())
    world.wait_labeled(5, "in-review")
    assert world.labels(1) == {"ready", "needs-human"}
    assert world.labels(3) == {*design, "needs-design"}
    world.merge(5)
    world.assert_ended(proc, 0, "^nothing left$")


@pytest.mark.parametrize("kind", ["protected", "design"])
def test_put_aside_only_once(world, kind):
    """Regression: with a label that can't be set, the loop went from one issue to the other
    without a pause, for as long as it ran."""
    body = "**Files:** `autoloop/config.toml`" if kind == "protected" else ""
    world.set_issues(_issue(1, body), _issue(2, body))
    world.set_down("issue edit 1", "issue edit 2")
    options = ["--require-design"] if kind == "design" else []
    proc = world.start(works(), works(), args=options)
    output = world.assert_ended(proc, 0, "^nothing left. Put aside in this run, .*: #1, #2$")
    word = "touches protected path" if kind == "protected" else "no design found"
    assert output.count(word) == 2


def test_an_issue_that_stays_ready_is_not_built_again(world):
    """GitHub opens the pull request, but the labels can't be changed at all."""
    world.set_down("issue edit")
    proc = world.start(*_build())
    _wait_for(lambda: world.github["prs"], "The pull request")
    world.wait_looks()
    assert world.labels() == {"ready"}
    assert len(world.calls("pr", "create")) == 1
    world.merge(1)
    world.assert_ended(proc, 0, "^nothing left$")


def test_options_of_implement(world):
    """`--auto-fix` with one round: a review and a fix. The fix changes nothing."""
    proc = world.start(
        works(_commit("fox.txt")),
        *(works(result=REJECTED), works(result=REJECTED), works()),
        args=("--auto-fix", "--max-pr-review-rounds", "1"),
    )
    world.wait_labeled(1, "in-review", "needs-human")
    world.wait_looks()
    assert world.steps_left() == 0
    assert world.autoloop("run", "--stop")[0] == 0
    output = world.assert_ended(proc, 0, "stopped by you")
    assert "Auto-fix round 1/1: review failed" in output
    assert "Waiting for pull request #101 for issue #1 (needs-human). Looking" in output


@pytest.mark.parametrize("world", ["off"], indirect=True)
def test_checkout_that_cannot_be_used(world):
    """The reason is that of `implement`, which stops too."""
    _git(world.repo, "checkout", "-q", "--detach")
    _git(world.repo, "commit", "-q", "--allow-empty", "-m", "on no branch")
    proc = world.start()
    world.assert_ended(proc, 1, ".")
    assert world.labels() == {"ready"}
    assert _git(world.repo, "log", "-1", "--format=%s") == "on no branch"


# --- What is waited for ---


def _look(world, *issues, latest=None, **github) -> run_loop.Work:
    world.set_issues(*issues, **github)
    impl.cfg = cfg = AutoLoopConfig(repo="acme-corp/widget")
    return run_loop.look_for_work(cfg, latest=latest or {})


@pytest.fixture()
def looks(world, monkeypatch):
    monkeypatch.chdir(world.repo)
    monkeypatch.setattr(impl, "cfg", None)  # put back afterwards
    return world


def test_open_dependency_of_a_person(looks):
    """Nobody but a person closes #1, which has no pull request and isn't `ready`."""
    work = _look(looks, _issue(1, "", "later"), _issue(2, "Depends on: #1"))
    assert (work.can_build, work.stuck) == (False, [])
    assert work.waiting == ["#2, which depends on #1"]


def test_dependency_that_needs_a_person_is_named(looks):
    work = _look(looks, _issue(1, "", "ready", "needs-human"), _issue(2, "Depends on: #1"))
    assert work.waiting == ["#2, which depends on #1 (needs-human)"]


@pytest.mark.parametrize("reason", ["not_planned", None])  # a merged pull request has no reason
def test_dependency_closed_as_not_planned(looks, reason):
    closed = _issue(1, state="closed", reason=reason)
    work = _look(looks, closed, _issue(2, "Depends on: #1"), _issue(3, "Depends on: #2"))
    assert (work.can_build, work.waiting) == (False, [])
    assert work.stuck == [
        "#2 depends on #1, which is closed, but not as completed",
        "#3 depends on #2",
    ]


def test_dependency_that_does_not_exist(looks):
    work = _look(looks, _issue(2, "Depends on: #1"))
    assert (work.waiting, work.stuck) == ([], ["#2 depends on #1, which doesn't exist"])


def test_circle_of_dependencies(looks):
    circle = [_issue(1, "Depends on: #3"), _issue(2, "Depends on: #1"), _issue(3, "Depends on: #2")]
    work = _look(looks, *circle, _issue(4, "Depends on: #4", "blocked"))
    assert (work.can_build, work.waiting) == (False, [])
    assert work.stuck == [
        "#1 depends on #3",
        "#2 depends on #1",
        "#3 depends on #2",
        "#4 depends on #4",
    ]


def test_circle_with_a_pull_request_is_none(looks):
    issues = _issue(1, "Depends on: #2"), _issue(2, "Depends on: #1")
    work = _look(looks, *issues, prs=[_pr(7, 1)])
    assert work.stuck == []
    assert "#2, which depends on #1" in work.waiting


def test_only_open_pull_requests_of_autoloop_count(looks):
    prs = [
        _pr(7, 1, "needs-human"),
        _pr(8, 2, isCrossRepository=True),
        _pr(9, 3, headRefName="chore/autoloop-upgrade"),
        _pr(10, 4, headRefName="autoloop/eval-report"),
        _pr(11, 5, state="CLOSED"),
    ]
    work = _look(looks, prs=prs)
    assert work.waiting == ["pull request #7 for issue #1 (needs-human)"]


def test_pull_request_of_a_person_is_waited_for(looks):
    pr = {"number": 9, "url": "https://example.com/9", "state": "OPEN", "headRefName": "fix-it"}
    pr |= {"isCrossRepository": False, "repository": {"nameWithOwner": "acme-corp/widget"}}
    work = _look(looks, _issue(1), other_prs={"1": [pr]})
    assert not work.can_build
    assert work.waiting == [
        "#1, already being fixed by open pull request #9 (https://example.com/9)"
    ]


def test_github_does_not_show_the_last_build_yet(looks):
    """A second build would delete the branch of the pull request."""
    work = _look(looks, _issue(1), _issue(2, "Depends on: #1"), latest={1: True})
    assert not work.can_build
    assert work.waiting == [
        "GitHub to list the pull request for issue #1",
        "#2, which depends on #1",
    ]
    work = _look(looks, _issue(1), latest={1: False})  # it failed, so there is none
    assert (work.can_build, work.waiting) == (False, [])
    assert _look(looks, _issue(1), _issue(2), latest={1: False}).can_build


def test_dependencies_are_read_as_implement_does(looks):
    """Otherwise the loop would start batch runs that build nothing."""
    met = _issue(1, state="closed", reason="completed")
    for body, dependency in [
        ("Depends on: #1", met),
        ("`Depends on: #1`", _issue(1, "", "later")),
        ("Depends on: #1", _issue(1, "", "later")),
        ("Depends on: #1", _issue(1, state="closed", reason="not_planned")),
    ]:
        issue = _issue(2, body)
        work = _look(looks, dependency, issue)
        assert work.can_build == impl.dependencies_met(issue)
    assert _look(looks, met, _issue(2, "Depends on: #1")).can_build


def test_stuck_issues_are_named_at_the_end(world):
    world.set_issues(_issue(1, "Depends on: #2"), _issue(2, "Depends on: #1"))
    world.assert_ended(
        world.start(),
        0,
        "^nothing left. Some issues can't be built until you change what they depend on: "
        "#1 depends on #2; #2 depends on #1$",
    )


@pytest.mark.parametrize("label", ["ready", "blocked"])
def test_oldest_of_many_issues_is_built(world, label):
    """Regression: `implement` read the newest 100 or 50, so the loop waited for one that it had
    seen, and that was never picked."""
    done = _issue(1, state="closed", reason="completed")
    many = [_issue(n, "Depends on: #2", label) for n in range(3, 123)]
    world.set_issues(done, _issue(2, "Depends on: #1", label), *many)
    proc = world.start(*_build())
    world.wait_labeled(2, "in-review")
    world.wait_looks()
    proc.send_signal(signal.SIGTERM)
    world.assert_ended(proc, 143, "SIGTERM")


def test_issue_that_is_not_picked_is_named(world, monkeypatch, capsys):
    monkeypatch.chdir(world.repo)
    monkeypatch.setattr(impl, "cfg", None)
    monkeypatch.setattr(impl, "run_batch", lambda *args, **kwargs: impl.BatchResult())
    monkeypatch.setattr(run_loop._Run, "pause", lambda self, seconds: self.on_ctrl_c())
    assert run_loop.run(RepoContext(world.repo), AutoLoopConfig(repo="acme-corp/widget")) == 0
    assert "Waiting for #1, which looks ready, but wasn't picked." in capsys.readouterr().out


def test_a_long_line_is_cut(looks):
    work = _look(looks, prs=[_pr(100 + n, n) for n in range(1, 13)])
    line = run_loop._join(work.waiting)
    assert "issue #10; 2 more" in line and "issue #11" not in line


# --- Failed calls ---


@pytest.mark.parametrize("call", ["issue list", "pr list", "api repos", "api graphql"])
def test_failed_call_of_github_is_not_nothing_left(looks, call):
    closed = _issue(1, state="closed", reason="completed")
    looks.set_issues(closed, _issue(2, "Depends on: #1"))
    looks.set_down(call)
    impl.cfg = cfg = AutoLoopConfig(repo="acme-corp/widget")
    with pytest.raises(SystemicError, match="error connecting"):
        run_loop.look_for_work(cfg)


def test_unreadable_answer_is_not_nothing_left(looks):
    gh = looks.root / "bin" / "gh"
    gh.write_text("#!/bin/sh\necho '<html>'\n")
    impl.cfg = cfg = AutoLoopConfig(repo="acme-corp/widget")
    with pytest.raises(SystemicError, match="couldn't be read"):
        run_loop.look_for_work(cfg)


@pytest.mark.parametrize("call", ["issue list", "pr list"])
def test_github_cannot_be_reached_for_long(world, call):
    world.set_issues()  # nothing is left, but nobody knows
    world.set_down(call)
    proc = world.start()
    output = world.assert_ended(proc, 1, "couldn't be read from GitHub: error connecting")
    assert output.count("Trying again in") == 3
    assert "nothing left" not in output


def test_failed_fetch_is_no_reason_to_build(world):
    """The issue may depend on one that was merged a moment ago."""
    world.origin.rename(world.root / "gone.git")
    proc = world.start(*_build())
    world.assert_ended(proc, 1, "The default branch couldn't be fetched")
    assert world.steps_left() == 2  # no agent was started
    assert world.labels() == {"ready"}


HANGING = ["issue list", "pr list", "api repos", "api graphql"]


@pytest.mark.parametrize("call", HANGING)
def test_github_does_not_answer(world, helpers, call):
    """Regression: the loop waited for ever, also after `--stop`."""
    closed = _issue(1, state="closed", reason="completed")
    world.set_issues(closed, _issue(2, "Depends on: #1"))
    helpers.pause_gh("before", call, once=False)
    proc = world.start(settings={**SHORT, "GITHUB_SECONDS": 1})
    output = world.assert_ended(proc, 1, "no answer within 1 second")
    assert output.count("Trying again in") == 3


def test_stop_while_github_does_not_answer(world, helpers):
    paused = helpers.pause_gh("before", "issue list", once=False)
    proc = world.start(settings={**STUCK, "GITHUB_SECONDS": 2})
    helpers.wait_paused(paused)
    world.autoloop("run", "--stop")
    world.assert_ended(proc, 0, "stopped by you")


@pytest.mark.parametrize("call", ["issue view", "pr list", "issue edit"])
def test_settling_does_not_hang(world, helpers, monkeypatch, call):
    monkeypatch.chdir(world.repo)
    monkeypatch.setattr(run_loop, "GITHUB_SECONDS", 1)
    world.set_issues(_issue(1, "", "in-progress"))
    monkeypatch.setattr(impl, "cfg", AutoLoopConfig(repo="acme-corp/widget"))
    this = run_loop._Run(RepoContext(world.repo), impl.cfg, {})
    this.unsettled = {1}
    helpers.pause_gh("before", call)
    with pytest.raises(SystemicError):
        this.settle()
    this.settle()
    assert world.labels() == {"ready"}


def test_github_can_be_reached_again(world):
    world.set_issues(_issue(1))
    world.set_down("pr list")
    proc = world.start(*_build(), settings={**SHORT, "RETRY_SECONDS": [0.5] * 100})
    world.wait_looks()
    world.set_down()
    world.wait_labeled(1, "in-review")
    # A look that works starts the count of the retries again.
    world.wait_looks()
    world.merge(1)
    world.assert_ended(proc, 0, "^nothing left$")


def test_claude_cannot_be_reached_for_long(world):
    """All looks work meanwhile, but only a build shows that Claude can be reached again.

    The three retries don't count as three builds that failed one after another, or each time a
    usage limit is reached an issue would get `needs-human`.
    """
    world.set_issues(_issue(1), _issue(2))
    proc = world.start(*[fails()] * 4, *_build())
    output = world.assert_ended(proc, 1, "hit your session limit")
    assert output.count("Trying again in") == 3
    assert world.labels(1) == world.labels(2) == {"ready"}
    assert world.steps_left() == 2

    world.assert_ended(world.start(*[fails()] * 4), 1, "hit your session limit")
    assert world.labels(1) == {"ready"}
    world.assert_ended(world.start(*[fails()] * 4), 1, "hit your session limit")
    assert world.labels(1) == {"ready", "needs-human"}  # as after three runs of `implement`


def test_claude_can_be_reached_again(world):
    proc = world.start(fails(), fails(), *_build())
    world.wait_labeled(1, "in-review")
    world.merge(1)
    world.assert_ended(proc, 0, "^nothing left$")


def test_github_goes_down_during_a_build(world, helpers):
    """The issue can't be labeled `ready` right then. It is done as soon as GitHub answers."""
    settings = {**SHORT, "RETRY_SECONDS": [0.5] * 100}
    failed = fails(helpers.command("agent"))
    proc = world.start(failed, *_build(), settings=settings)
    helpers.wait_ready("agent")
    world.set_down("issue", "pr", "api")
    helpers.stop()
    _wait_for(lambda: world.steps_left() == 2, "The first agent")
    calls = len(world.github["calls"])
    _wait_for(lambda: len(world.github["calls"]) > calls + 10, "Some retries")
    assert world.labels() == {"in-progress"}

    world.set_down()
    world.wait_labeled(1, "in-review")
    world.merge(1)
    world.assert_ended(proc, 0, "^nothing left$")


# --- Stopping ---


def test_stop_during_a_build(world, helpers):
    world.set_issues(_issue(1), _issue(2))
    agent = works(f"{helpers.command('agent')} && {_commit('fox.txt')}")
    proc = world.start(agent, works(result=APPROVED), *_build())
    helpers.wait_ready("agent")
    folder = world.repo / "src" / "deep"
    folder.mkdir(parents=True)

    code, output = world.autoloop("run", "--stop", cwd=folder)

    assert code == 0
    assert re.search(r"Finishing the build of #1 first, .* running since \d\d:\d\d\.", output)
    assert f"kill {proc.pid}\n" in output
    assert "systemctl --user disable --now" in output
    assert proc.poll() is None
    helpers.stop()  # the agent ends
    world.assert_ended(proc, 0, r"^stopped by you at \d\d:\d\d$")
    assert world.labels(1) == {"in-review"}
    assert world.labels(2) == {"ready"}
    assert len(world.calls("pr", "create")) == 1
    assert world.steps_left() == 2


def test_stop_while_waiting(world):
    world.set_issues(prs=[_pr(7, 1)])
    proc = world.start(settings=STUCK)
    world.wait_looks(1)
    code, output = world.autoloop("run", "--stop")
    assert code == 0
    assert "No issue is being built" in output and f"kill {proc.pid}\n" in output
    world.assert_ended(proc, 0, "stopped by you")


def test_stop_while_waiting_for_a_retry(world):
    world.set_down("issue list")
    proc = world.start(settings=STUCK)
    _wait_for(lambda: world.calls("issue", "list"), "The first look")
    world.autoloop("run", "--stop")
    world.assert_ended(proc, 0, "stopped by you")


def test_stop_right_before_a_build(world, helpers):
    """The request comes after the look, while the labels of merged issues are removed."""
    paused = helpers.pause_gh("before", "--label in-review --state closed")
    proc = world.start()
    helpers.wait_paused(paused)
    world.autoloop("run", "--stop")
    helpers.stop()
    output = world.assert_ended(proc, 0, "stopped by you")
    assert "Implementing" not in output
    assert world.labels() == {"ready"}


def test_stop_without_a_run(world):
    code, output = world.autoloop("run", "--stop")
    assert code == 0
    assert "no `autoloop run` is running" in output
    assert not world.data.exists() or list(world.data.glob("run*")) == []


def test_stop_does_not_reach_a_build_of_implement(world, helpers):
    (world.root / "steps.json").write_text(json.dumps([works(helpers.command("agent"))]))
    command = [str(Path(sys.executable).parent / "autoloop"), "implement"]
    proc = subprocess.Popen(command, cwd=world.repo, stdout=subprocess.PIPE, text=True)
    world.started.append(proc)
    helpers.wait_ready("agent")
    assert "no `autoloop run` is running" in world.autoloop("run", "--stop")[1]
    helpers.stop()
    assert _finish(proc)[0] == 0
    assert list(world.data.glob("run-*")) == []


def test_ctrl_c_lets_the_agent_finish(world, helpers):
    world.set_issues(_issue(1), _issue(2))
    agent = works(f"{helpers.command('agent')} && {_commit('fox.txt')}")
    proc = world.start(agent, works(result=APPROVED), *_build())
    helpers.wait_ready("agent")

    os.killpg(proc.pid, signal.SIGINT)  # as the terminal does

    _wait_for(lambda: "Ctrl-C again" in proc.stdout.readline(), "The message")
    helpers.stop()
    output = world.assert_ended(proc, 0, "stopped by you")
    assert "PR created for #1" in output
    assert world.labels(1) == {"in-review"}
    assert world.labels(2) == {"ready"}


@pytest.mark.parametrize("call", ["pr create", "issue edit 1 --repo acme-corp/widget --remove"])
def test_ctrl_c_does_not_reach_a_call_of_github(world, helpers, call):
    """Any program that a build starts would end the build if it got the signal."""
    paused = helpers.pause_gh("before", call)
    proc = world.start(*_build())
    helpers.wait_paused(paused)
    os.killpg(proc.pid, signal.SIGINT)
    helpers.stop()
    world.assert_ended(proc, 0, "stopped by you")
    assert world.labels() == {"in-review"}
    assert len(world.github["prs"]) == 1


@both
@pytest.mark.parametrize("command", ["review-pr", "fix-pr"])
def test_ctrl_c_does_not_reach_the_auto_fix_loop(world, helpers, command):
    """The agent belongs to another autoloop command. Both go on, and the review passes."""
    first = [works(_commit("fox.txt")), works(result=REJECTED)]
    if command == "review-pr":
        steps = [works(helpers.command("agent"), result=APPROVED)]
    else:
        fix = works(f"{helpers.command('agent')} && {_commit('den.txt')}")
        steps = [works(result=REJECTED), fix, works(result=APPROVED)]
    proc = world.start(*first, *steps, args=("--auto-fix",))
    helpers.wait_ready("agent")

    os.killpg(proc.pid, signal.SIGINT)

    _wait_for(lambda: "Ctrl-C again" in proc.stdout.readline(), "The message")
    assert helpers.running() == ["agent"]
    helpers.stop()
    output = world.assert_ended(proc, 0, "stopped by you")
    assert "review passed" in output
    assert world.steps_left() == 0
    assert world.labels() == {"in-review"}
    pushed = _git(world.origin, "ls-tree", "--name-only", _branch(1)).split()
    assert ("den.txt" in pushed) == (command == "fix-pr")


@both
@pytest.mark.parametrize("during", ["build", "review-pr"])
def test_second_ctrl_c_ends_the_agent(world, helpers, during):
    agent = works(helpers.command("agent", "start:own-session"))
    before = [] if during == "build" else [works(_commit("fox.txt")), works(result=REJECTED)]
    proc = world.start(*before, agent, args=("--auto-fix",))
    helpers.wait_ready("agent", "own-session")
    os.killpg(proc.pid, signal.SIGINT)
    _wait_for(lambda: "Ctrl-C again" in proc.stdout.readline(), "The message")
    assert set(helpers.running()) == {"agent", "own-session"}

    os.killpg(proc.pid, signal.SIGINT)

    world.assert_ended(proc, 130, "stopped at once by SIGINT")
    assert helpers.running() == []
    assert world.labels() == ({"ready"} if during == "build" else {"in-review"})


def _is_tee_running(group: int) -> bool:
    command = ["ps", "-A", "-o", "pgid=,stat=,comm="]
    listed = subprocess.run(command, capture_output=True, text=True).stdout
    rows = [line.split(None, 2) for line in listed.splitlines()]
    return any(
        int(row[0]) == group and not row[1].startswith("Z") and row[2].endswith("tee")
        for row in rows
        if len(row) == 3
    )


PIPELINE = {"tee": "| tee log.txt", "both": "2>&1 | tee log.txt"}


@both
@pytest.mark.parametrize("pipe", PIPELINE)
@pytest.mark.parametrize("during", ["agent", "review-pr", "fix-pr"])
def test_ctrl_c_ends_the_program_that_reads_the_output(world, helpers, during, pipe):
    """Regression: in `autoloop run | tee log.txt`, Ctrl-C ends `tee`. The next line of output
    then ended the build, and the issue stayed `in-progress`."""
    (world.repo / ".git" / "info" / "exclude").write_text("log.txt\n")
    agent = works(f"{helpers.command('agent')} && {_commit('den.txt')}")
    first = [works(_commit("fox.txt")), works(result=REJECTED)]
    steps = {
        "agent": [agent, works(result=APPROVED)],
        "review-pr": [*first, works(helpers.command("agent"), result=APPROVED)],
        "fix-pr": [*first, works(result=REJECTED), agent, works(result=APPROVED)],
    }[during]
    world.set_issues(_issue(1), _issue(2))
    (world.root / "steps.json").write_text(json.dumps(steps))
    start = [sys.executable, "-c", START, json.dumps([SHORT, "autoloop", "run", "--auto-fix"])]
    shell_line = f"{shlex.join(start)} {PIPELINE[pipe]}"
    options = {"cwd": world.repo, "start_new_session": True, "stderr": subprocess.DEVNULL}
    # `tee` would keep ignoring a signal that was ignored when this test run started.
    reset = "import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_DFL)"
    reset += "; os.execvp('sh', ['sh', '-c', sys.argv[1]])"
    proc = subprocess.Popen([sys.executable, "-c", reset, shell_line], **options)
    world.started.append(proc)
    helpers.wait_ready("agent")

    assert _is_tee_running(proc.pid)
    os.killpg(proc.pid, signal.SIGINT)
    _wait_for(lambda: not _is_tee_running(proc.pid), "The end of tee")
    helpers.stop()
    _wait_for(lambda: not (world.repo / ".autoloop.lock").exists(), "The end of the run")
    end = world.end()
    assert end["reason"].startswith("stopped by you at"), end
    assert end["exit_code"] == 0
    assert world.steps_left() == 0
    assert world.labels(1) == {"in-review"}
    assert world.labels(2) == {"ready"}
    assert len(world.github["prs"]) == 1


@both
def test_output_breaks_and_the_run_goes_on(world, helpers):
    """As in `autoloop run | head`, without a signal. git writes to the output too."""
    agent = works(f"{helpers.command('agent')} && {_commit('fox.txt')}")
    world.set_issues(_issue(1), _issue(2))
    reader, writer = os.pipe()
    proc = world.start(agent, works(result=APPROVED), *_build("den.txt"), stdout=writer)
    os.close(writer)
    helpers.wait_ready("agent")
    os.close(reader)
    helpers.stop()
    world.wait_labeled(2, "in-review")
    assert world.labels(1) == {"in-review"}
    world.merge(1)
    world.merge(2)
    assert proc.wait(timeout=LONG) == 0
    assert world.end()["reason"] == "nothing left"


def test_stop_after_a_build_that_broke_off(world, helpers):
    """Regression: with a request to stop, nothing corrected the label of the issue."""
    proc = world.start(works(f"{helpers.command('agent')} && {_commit('fox.txt')}"))
    helpers.wait_ready("agent")
    [folder] = world.data.glob("worktrees/autoloop/*")
    world.autoloop("run", "--stop")
    folder.rename(world.root / "gone")  # an error that `implement` doesn't expect
    helpers.stop()
    world.assert_ended(proc, 0, "stopped by you")
    assert world.labels() == {"ready"}


def test_ctrl_c_while_waiting(world):
    world.set_issues(prs=[_pr(7, 1)])
    proc = world.start(settings=STUCK)
    _wait_for(lambda: proc.stdout.readline().startswith("Waiting"), "The message")
    os.killpg(proc.pid, signal.SIGINT)
    world.assert_ended(proc, 0, "stopped by you")


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_kill_stops_at_once(world, helpers, signum):
    proc = world.start(works(helpers.command("agent", "start:own-session")))
    helpers.wait_ready("agent", "own-session")
    proc.send_signal(signum)
    world.assert_ended(proc, 128 + signum, f"stopped at once by {signum.name}")
    assert helpers.running() == []
    assert world.labels() == {"ready"}


def test_hangup_under_nohup(world, helpers):
    agent = works(f"{helpers.command('agent')} && {_commit('fox.txt')}")
    proc = world.start(agent, works(result=APPROVED), settings={**SHORT, "nohup": True})
    helpers.wait_ready("agent")
    os.killpg(proc.pid, signal.SIGHUP)
    helpers.stop()
    world.wait_labeled(1, "in-review")
    os.killpg(proc.pid, signal.SIGHUP)  # while it waits
    world.wait_looks()
    world.merge(1)
    world.assert_ended(proc, 0, "^nothing left$")


# --- One run at a time ---


def test_second_run_and_implement_change_nothing(world):
    world.set_issues(prs=[_pr(7, 1)])
    first = world.start(settings=STUCK)
    _wait_for(lambda: first.stdout.readline().startswith("Waiting"), "The message")
    # From now on there is something to build.
    with world.change_github() as state:
        state["issues"]["2"] = _issue(2)
        state["calls"] = []
    files = {path: path.read_bytes() for path in world.data.iterdir() if path.is_file()}

    code, output = _finish(world.start())
    assert code == 1
    assert f"lock held by PID {first.pid}" in output
    code, output = world.autoloop("implement")
    assert code == 0
    assert f"lock held by PID {first.pid}" in output

    assert world.github["calls"] == []
    assert files == {path: path.read_bytes() for path in world.data.iterdir() if path.is_file()}
    assert (world.repo / ".autoloop.lock").read_text() == str(first.pid)
    assert first.poll() is None
    first.send_signal(signal.SIGTERM)
    world.assert_ended(first, 143, "SIGTERM")


def test_run_goes_on_after_implement_was_started(world):
    world.set_issues(_issue(1), _issue(2, "Depends on: #1"))
    proc = world.start(*_build("fox.txt"), *_build("den.txt"))
    world.wait_labeled(1, "in-review")
    world.wait_looks()
    assert "lock held by PID" in world.autoloop("implement")[1]
    world.merge(1)
    world.wait_labeled(2, "in-review")
    world.merge(2)
    world.assert_ended(proc, 0, "^nothing left$")


def test_new_run_after_kill_9(world):
    """Also with a request to stop that the killed run never saw."""
    world.set_issues(prs=[_pr(7, 1)])
    world.data.mkdir(parents=True)
    (world.data / "run_end.json").write_text('{"reason": "an older one"}')
    slow = {**STUCK, "STOP_POLL_SECONDS": 600}
    first = world.start(settings=slow)
    _wait_for(lambda: first.stdout.readline().startswith("Waiting"), "The message")
    world.autoloop("run", "--stop")
    first.kill()
    first.wait()
    assert world.end() is None  # not the reason of a run before that
    assert len(list(world.data.glob("run-*"))) == 2
    assert "no `autoloop run` is running" in world.autoloop("run", "--stop")[1]

    with world.change_github() as state:
        state["issues"]["2"] = _issue(2)
    second = world.start(*_build())
    world.wait_labeled(2, "in-review")
    second.send_signal(signal.SIGTERM)
    world.assert_ended(second, 143, "SIGTERM")


def test_two_runs_at_the_same_moment(world):
    world.set_issues(prs=[_pr(7, 1)])
    (world.repo / ".autoloop.lock").write_text("999999999")  # of a killed run
    runs = [world.start(settings=STUCK) for _ in range(4)]
    _wait_for(lambda: sum(run.poll() is None for run in runs) <= 1, "The end of the others")
    [winner] = [run for run in runs if run.poll() is None]
    assert [run.returncode for run in runs if run is not winner] == [1, 1, 1]
    world.wait_state()
    winner.send_signal(signal.SIGTERM)
    world.assert_ended(winner, 143, "SIGTERM")


TAKE_LOCK = """\
import sys, time
from pathlib import Path
from autoloop.implement_issue import acquire_lock
folder = Path(sys.argv[1])
print("ready", flush=True)
sys.stdin.readline()
print(acquire_lock(folder), flush=True)
sys.stdin.readline()
"""


@pytest.mark.parametrize("content", [None, "999999999", ""])
def test_only_one_gets_the_lock(tmp_path, content):
    """Regression: of several that started together, more than one could take it."""
    if content is not None:
        (tmp_path / ".autoloop.lock").write_text(content)
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "text": True, "bufsize": 1}
    command = [sys.executable, "-c", TAKE_LOCK, str(tmp_path)]
    procs = [subprocess.Popen(command, **pipes) for _ in range(6)]
    assert {proc.stdout.readline() for proc in procs} == {"ready\n"}
    for proc in procs:
        proc.stdin.write("go\n")
    answers = []
    for proc in procs:
        line = proc.stdout.readline()
        while line.startswith("Skipping"):
            line = proc.stdout.readline()
        answers.append(line.strip())
    for proc in procs:
        proc.communicate("end\n")
    assert sorted(answers) == ["False"] * 5 + ["True"]


# --- The parts ---


@pytest.fixture()
def print_group(tmp_path, monkeypatch):
    """A stand-in for `autoloop` that prints its process group."""
    (tmp_path / "autoloop").write_text(f"#!{sys.executable}\nimport os\nprint(os.getpgrp())\n")
    (tmp_path / "autoloop").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")


def test_commands_of_a_build_get_ctrl_c_only_outside_the_loop(print_group):
    own_group = str(os.getpgrp())
    start = subprocess.Popen
    assert impl._run_autoloop("review-pr", repo_dir=None).stdout.strip() == own_group
    with shell.own_sessions():
        assert impl._run_autoloop("review-pr", repo_dir=None).stdout.strip() != own_group
        result = subprocess.run(["autoloop"], capture_output=True, text=True)
        assert result.stdout.strip() != own_group
    assert subprocess.Popen is start


def test_first_ctrl_c_calls_and_second_raises(monkeypatch):
    monkeypatch.setattr(interrupt, "_first_signal_at", None)
    calls = []
    with pytest.raises(interrupt.Interrupted) as stopped, exit_on_signals():
        with first_ctrl_c(lambda: calls.append(1)):
            interrupt._on_signal(signal.SIGINT, None)
            assert calls == [1]
            interrupt._on_signal(signal.SIGINT, None)
    assert calls == [1]
    assert stopped.value.code == 130


def test_other_signals_do_not_count_as_ctrl_c(monkeypatch):
    monkeypatch.setattr(interrupt, "_first_signal_at", None)
    with pytest.raises(interrupt.Interrupted), first_ctrl_c(lambda: pytest.fail("called")):
        interrupt._on_signal(signal.SIGTERM, None)
    assert interrupt._first_ctrl_c is None


def test_signal_while_the_reason_is_written(world, monkeypatch):
    """The file is written, and nothing of the run is left."""
    monkeypatch.chdir(world.repo)
    monkeypatch.setattr(impl, "cfg", None)
    monkeypatch.setattr(interrupt, "_first_signal_at", None)
    world.set_issues()
    write = run_loop._write

    def interrupted_write(path, data):
        if path.name == "run_end.json":
            interrupt._on_signal(signal.SIGTERM, None)
        write(path, data)

    monkeypatch.setattr(run_loop, "_write", interrupted_write)
    with pytest.raises(interrupt.Interrupted):
        run_loop.run(RepoContext(world.repo), AutoLoopConfig(repo="acme-corp/widget"))
    assert world.end()["reason"] == "nothing left"
    assert list(world.data.glob("run-*")) == []
    assert not (world.repo / ".autoloop.lock").exists()


BREAK_OUTPUT = """\
import os, subprocess, sys
from autoloop.shell import safe_output
with safe_output():
    print("before", flush=True)
    sys.stdin.readline()  # nobody reads the output any more
    done = subprocess.run(["sh", "-c", "echo to stdout; echo to stderr >&2; exit 7"])
    print("after", done.returncode, flush=True)
    open(sys.argv[1], "w").write(str(done.returncode))
"""


@pytest.mark.parametrize("lost", ["stdout", "both"])
def test_lost_output_does_not_end_a_process(tmp_path, lost):
    """Neither this one nor what it starts, which SIGPIPE would end."""
    err = subprocess.STDOUT if lost == "both" else subprocess.PIPE
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": err}
    command = [sys.executable, "-c", BREAK_OUTPUT, str(tmp_path / "code")]
    with subprocess.Popen(command, **pipes) as proc:
        assert proc.stdout.readline() == b"before\n"
        proc.stdout.close()
        proc.stdin.write(b"go\n")
        proc.stdin.close()
        if lost == "stdout":
            assert proc.stderr.read() == b"to stderr\n"
        assert proc.wait(timeout=LONG) == 0
    assert (tmp_path / "code").read_text() == "7"


def test_safe_output_loses_nothing():
    """Also of what comes last, and in the right order."""
    code = """if True:
        import subprocess, sys
        from autoloop.shell import safe_output
        with safe_output():
            for number in range(300):
                print(number, "x" * 1000, flush=True)
                if number % 50 == 0:
                    subprocess.run(["sh", "-c", f"echo child {number} >&2"])
        print("end")
    """
    command = [sys.executable, "-c", code]
    done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    expected = []
    for number in range(300):
        expected += [f"{number} {'x' * 1000}"] + [f"child {number}"] * (number % 50 == 0)
    assert done.stdout.splitlines() == [*expected, "end"]


@pytest.mark.parametrize("content", [None, "", "{", "[]"])
def test_read_last_end_without_a_readable_file(tmp_path, content):
    ctx = RepoContext.for_data_dir(tmp_path)
    if content is not None:
        (tmp_path / "run_end.json").write_text(content)
    assert run_loop.read_last_end(ctx) is None


def test_clones_of_one_repo_do_not_share_a_stop_request(tmp_path):
    """They share the data folder."""
    ctxs = [RepoContext.for_data_dir(tmp_path, repo_dir=tmp_path / name) for name in ("a", "b")]
    assert len({run_loop._run_file(ctx) for ctx in ctxs}) == 2


def test_waiting_for_a_claude_code_session(world, monkeypatch, capsys):
    """Without worktree isolation, a build would change the files that someone works on."""
    monkeypatch.chdir(world.repo)
    monkeypatch.setattr(impl, "cfg", None)
    monkeypatch.setattr(impl, "detect_active_claude_session", lambda folder: True)
    monkeypatch.setattr(impl, "run_batch", lambda *args, **kwargs: pytest.fail("built"))
    pauses = []

    def pause(self, seconds):
        pauses.append(seconds)
        if len(pauses) == 3:
            self.stop_time = run_loop._now()

    monkeypatch.setattr(run_loop._Run, "pause", pause)
    cfg = AutoLoopConfig(repo="acme-corp/widget", implement_isolation="off")
    assert run_loop.run(RepoContext(world.repo), cfg) == 0
    assert pauses == [300] * 3
    assert capsys.readouterr().out.count("Waiting for the Claude Code session in ") == 1


def test_builds_of_which_two_were_stopped(monkeypatch, tmp_path):
    """The one whose pull request is open isn't built again, even if it is still `ready`."""
    stops = {1: impl.ReviewUnfinishedError("PR #101 is open"), 2: SystemicError("no answer")}
    result = impl.BatchResult({1: False, 2: False, 3: True}, stops[1], stops)
    monkeypatch.setattr(impl, "run_batch", lambda *args, **options: result)
    done = subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(run_loop, "run_command", lambda *args, **options: done)
    this = run_loop._Run(RepoContext(tmp_path), AutoLoopConfig(default_branch="main"), {}, 3)
    this.built = {2}
    this.build(set(), is_retry=False)
    assert this.built == {1, 3}
    assert this.unsettled == {1, 2}


def test_times_of_the_retries():
    assert run_loop.GITHUB_SECONDS + run_loop.STOP_POLL_SECONDS < 60
    assert run_loop.RETRY_SECONDS == (5 * 60, 15 * 60, 60 * 60)
    assert run_loop.LOOK_AGAIN_SECONDS == 5 * 60
    assert run_loop.STOP_POLL_SECONDS < 60


def test_options_are_passed_on(monkeypatch, tmp_path):
    seen = {}

    def run(ctx, cfg, **options):
        seen.update(options, rounds=cfg.max_pr_review_rounds)
        return 1

    cfg = SimpleNamespace(max_pr_review_rounds=3)
    monkeypatch.setattr("autoloop.config.load_config", lambda: cfg)
    monkeypatch.setattr(run_loop, "run", run)
    monkeypatch.chdir(tmp_path)
    argv = ["autoloop", "run", "--auto-fix", "--require-design", "--max-pr-review-rounds", "5"]
    argv += ["--max-parallel", "2"]
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(SystemExit) as ended:
        main()
    assert ended.value.code == 1
    assert seen == {"auto_fix": True, "require_design": True, "rounds": 5, "max_parallel": 2}

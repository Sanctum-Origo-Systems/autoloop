"""`--max-parallel`: independent issues are built at the same time (#567).

Most of these tests run the real `autoloop` command, as those of test_run_loop.py do. Here, each
issue has its own list of answers of Claude, because nobody knows which build asks first.
"""

import fcntl
import json
import multiprocessing
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from autoloop import implement_issue as impl
from autoloop import parallel, shell
from autoloop.cli import build_parser, main
from autoloop.config import AutoLoopConfig, RepoContext, SystemicError
from autoloop.integrity import IntegrityReport
from autoloop.jev_log import append_line
from autoloop.running import RunningBuild
from tests.test_attack import answer, finding
from tests.test_failed_calls import APPROVED, _commit, _git, fails, works
from tests.test_failed_calls import world as single
from tests.test_interrupted_build import (
    ADD_CALC,
    LONG,
    _finish,
    _set_mutation,
    _wait_for,
    helpers,
)
from tests.test_mcp_repo_dir import mcp_tools
from tests.test_run_loop import NO_CHANGES, LoopWorld, _branch, _issue

__all__ = ["helpers", "mcp_tools", "single"]

CLAUDE = """\
import json, os, re, subprocess, sys
from pathlib import Path
world = Path(__file__).parent.parent
match = re.search('autoloop/([0-9]+)-', os.getcwd())
# The attack review works in a copy with another name.
number = match[1] if match else Path("one.py").exists() and 1 or 2
path = world / f"steps-{number}.json"
steps = json.loads(path.read_text())
step = steps.pop(0)
path.write_text(json.dumps(steps))
subprocess.run(step.get("do", "true"), shell=True, check=True)
print(step["out"])
print(step.get("err", ""), file=sys.stderr)
sys.exit(step.get("code", 0))
"""
BACK_TO_READY = (
    "gh issue edit 1 --repo acme-corp/widget --remove-label in-progress --add-label ready"
)
START_IMPLEMENT = """\
import signal, sys
from autoloop import cli
for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(signum, signal.SIG_DFL)
cli.main()
"""


def _files(*names: str) -> str:
    return "## Files to Modify\n" + "".join(f"- {name}\n" for name in names)


def _is_locked(path: Path) -> bool:
    with open(path) as file:
        try:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


class ParallelWorld(LoopWorld):
    def __init__(self, root: Path, isolation: str):
        super().__init__(root, isolation)
        (root / "bin" / "claude").write_text(f"#!{sys.executable}\n{CLAUDE}")
        gh = root / "bin" / "gh"
        keep_body = (
            'if "--body-file" in args:\n'
            '            issues[number]["body"] = Path(option("--body-file")).read_text()\n'
            "        edit(issues[number])"
        )
        code = gh.read_text().replace("edit(issues[number])", keep_body)
        all_labels = 'option("--label") is None or label in i["labels"]'
        code = code.replace('if label in i["labels"] and', f"if ({all_labels}) and")
        code = code.replace(
            '"body": "", "comments"', '"baseRefName": "main", "body": "", "comments"'
        )
        code = code.replace(
            "code = reply()",
            'if what == "issue list" and "ready" in args and (world / "garbled").exists():\n'
            "    print((world / 'garbled').read_text())\n"
            "    sys.exit()\n"
            "code = reply()",
        )
        gh.write_text(code)

    def set_steps(self, number: int, *steps: dict) -> None:
        (self.root / f"steps-{number}.json").write_text(json.dumps(steps))

    def implement(self, *args: str, **options) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-c", START_IMPLEMENT, "implement", *args],
            cwd=self.repo,
            text=True,
            start_new_session=True,
            **{"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, **options},
        )
        self.started.append(proc)
        return proc

    def lock_file(self, number: int) -> Path:
        [path] = (self.data / "building").glob(f"*-{number}.json")
        return path

    def is_building(self, number: int) -> bool:
        return _is_locked(self.lock_file(number))

    def pid(self, number: int) -> int:
        """The process that builds this issue. It has the lock, so the PID is still its own."""
        assert self.is_building(number)
        return json.loads(self.lock_file(number).read_text())["pid"]

    def history(self) -> dict[int, dict]:
        lines = (self.data / "run_history.jsonl").read_text().splitlines()
        rows = {row["issue"]: row for row in map(json.loads, lines)}
        assert len(rows) == len(lines)
        return rows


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
    world = ParallelWorld(tmp_path, request.param)
    yield world
    (tmp_path / "helpers").mkdir(exist_ok=True)
    (tmp_path / "helpers" / "stop").touch()  # builds whose parent was killed end by themselves
    for proc in world.started:
        if proc.poll() is None:
            proc.kill()
        with proc:
            pass
    locks = list((world.data / "building").glob("*.json"))
    _wait_for(lambda: not any(map(_is_locked, locks)), "The end of the builds")


@pytest.fixture()
def two(world, helpers):
    """Issues 1 and 2 can be built at once. Their agents wait for `helpers.stop()`."""
    world.set_issues(_issue(1, _files("one.txt")), _issue(2, _files("two.txt")))
    for number, name in ((1, "one"), (2, "two")):
        work = f"{helpers.command(name)} && {_commit(f'{name}.txt')}"
        world.set_steps(number, works(work), works(result=APPROVED))
    return world


# --- Two at once ---


def test_two_builds_at_once(two, helpers, mcp_tools):
    """Both locks exist at the same time. Then both builds end in the same moment."""
    with two.change_github() as state:
        state["issues"]["9"] = _issue(9, "", "review-queue")
        for number, issue in state["issues"].items():
            issue["url"] = f"https://github.com/acme-corp/widget/issues/{number}"
    log = two.root / "log.txt"
    with open(log, "w") as output:
        proc = two.implement("--max-parallel", "2", stdout=output)
    helpers.wait_ready("one", "two")
    assert two.is_building(1) and two.is_building(2)
    assert two.labels(1) == two.labels(2) == {"in-progress"}

    status = json.loads(two.autoloop("status", "--json")[1])
    assert [
        (b["issue"], b["title"]) for b in sorted(status["running"], key=lambda b: b["issue"])
    ] == [
        (1, "fix: greet the fox"),
        (2, "fix: greet the fox"),
    ]
    assert not [entry for entry in status["needs_you"] if "no build" in entry["reason"]]
    text = two.autoloop("status")[1]
    assert "Running: #1 " in text and "Running: #2 " in text
    assert re.search(
        r"Active: implementation of #[12] and #[12]",
        mcp_tools["autoloop_status"](repo_dir=str(two.repo)),
    )

    helpers.stop()
    assert proc.wait(LONG) == 0, log.read_text()
    assert two.labels(1) == two.labels(2) == {"in-review"}
    assert two.history().keys() == {1, 2}
    assert all(row["success"] for row in two.history().values())
    assert set(two.files(_branch(1))) & {"one.txt", "two.txt"} == {"one.txt"}
    [edit] = [call for call in two.calls("issue", "edit") if "--body-file" in call]
    assert edit[2] == "9"
    queue = two.github["issues"]["9"]["body"]
    assert "| #101 |" in queue and "| #102 |" in queue
    lines = log.read_text().splitlines()
    assert "#1 | Implementing #1: fix: greet the fox" in lines
    assert "#2 |   PR created for #2." in lines
    assert "Implemented 2 issue(s), 0 failed this run." in lines


def test_one_at_a_time_as_before(two, helpers):
    """Without the option: no other process, no lock of an issue, the same output."""
    helpers.stop()
    code, output = _finish(two.implement("--max-issues", "2"))
    assert code == 0, output
    assert not (two.data / "building").exists()
    assert "\nImplementing #1: fix: greet the fox\n" in f"\n{output}"
    assert " | " not in output
    assert two.labels(1) == two.labels(2) == {"in-review"}


@pytest.mark.parametrize("world", ["off"], indirect=True)
@pytest.mark.parametrize("command", ["implement", "run"])
def test_without_worktrees_one_at_a_time(world, helpers, command):
    world.set_issues(_issue(1, _files("one.txt")), _issue(2, _files("two.txt")))
    (world.root / "bin" / "claude").write_text(
        f"#!{sys.executable}\n{CLAUDE}".replace(
            "re.search('autoloop/([0-9]+)-', os.getcwd())",
            "re.search('autoloop/([0-9]+)-', subprocess.getoutput('git branch --show-current'))",
        )
    )
    for number in (1, 2):
        world.set_steps(number, works(_commit(f"{number}.txt")), works(result=APPROVED))
    if command == "run":
        proc = world.start(args=["--max-parallel", "2"])
        world.wait_labeled(2, "in-review")
        world.merge(1)
        world.merge(2)
    else:
        proc = world.implement("--max-parallel", "2")
    code, output = _finish(proc)
    assert code == 0, output
    assert "Building one issue at a time: --max-parallel needs worktree isolation" in output
    assert world.labels(1) == world.labels(2) == {"in-review"}
    assert not (world.data / "building").exists()


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_files("src/fox.py"), _files("`src/fox.py` (new)", "docs/fox.md")),
        ("", _files("two.txt")),
        (_files("one.txt"), "Greet it."),
    ],
    ids=["same-file", "first-without-list", "second-without-list"],
)
def test_the_second_waits(world, first, second):
    world.set_issues(_issue(1, first), _issue(2, second))
    busy = shlex.quote(str(world.root / "busy"))
    for number in (1, 2):
        # `mkdir` fails if the other agent is at work.
        work = f"mkdir {busy} && sleep 0.5 && {_commit(f'{number}.txt')} && rmdir {busy}"
        world.set_steps(number, works(work), works(result=APPROVED))
    code, output = _finish(world.implement("--max-parallel", "2"))
    assert code == 0, output
    assert world.labels(1) == world.labels(2) == {"in-review"}
    assert output.index("Run Stats (#1)") < output.index("Implementing #2")


def test_the_next_one_starts_when_one_has_ended(two, helpers):
    """Issue 3 can go beside issue 2, but not beside issue 1."""
    with two.change_github() as state:
        state["issues"]["3"] = _issue(3, _files("one.txt"))
    two.set_steps(1, works(_commit("one.txt")), works(result=APPROVED))
    two.set_steps(3, works(helpers.command("three")), works())
    proc = two.implement("--max-parallel", "2", "--max-issues", "9")
    helpers.wait_ready("two", "three")
    assert two.labels(1) == {"in-review"}
    helpers.stop()
    code, output = _finish(proc)
    assert code == 0, output
    assert "Implemented 2 issue(s), 1 failed this run." in output
    assert output.count("No more ready issues.") == 1


def test_same_file_changed_in_spite_of_the_lists(two, helpers):
    for number, name in ((1, "one"), (2, "two")):
        change = f"echo {name} > {name}.txt && echo {name} > 'füchse & co.txt' && git add ."
        work = f"{helpers.command(name)} && {change} && git commit -qm fox"
        two.set_steps(number, works(work), works(result=APPROVED))
    proc = two.implement("--max-parallel", "2")
    helpers.wait_ready("one", "two")
    helpers.stop()
    code, output = _finish(proc)
    assert code == 0, output
    comments = [call for call in two.calls("pr", "comment") if "at the same time" in call[-1]]
    [comment] = comments
    other = {"101": "102", "102": "101"}[comment[2]]
    assert f"**#{other} was built at the same time and changes the same files:**" in comment[-1]
    assert "`füchse & co.txt`" in comment[-1]
    assert "one.txt" not in comment[-1]


def test_claude_cannot_be_reached_in_one(two, helpers):
    """No new build starts, and the other one finishes."""
    with two.change_github() as state:
        state["issues"]["3"] = _issue(3, _files("three.txt"))
    two.set_steps(1, fails())
    proc = two.implement("--max-parallel", "2", "--max-issues", "9")
    helpers.wait_ready("two")
    two.wait_labeled(1, "ready")
    _wait_for(lambda: not two.is_building(1), "The end of the first build")
    helpers.stop()
    code, output = _finish(proc)
    assert code == 1
    assert "Run stopped: Claude failed: You've hit your session limit" in output.splitlines()[-1]
    assert two.labels(2) == {"in-review"}
    assert two.labels(3) == {"ready"}
    assert "Implementing #3" not in output


@pytest.mark.parametrize("answer", ["<html>oops</html>", "", "null", '[{"title": "no number"}]'])
def test_github_answers_with_something_else(two, helpers, answer):
    """Regression: the builds that were running were stopped."""
    two.set_steps(1, works(helpers.command("one", "polite")))
    paused = helpers.pause_gh(
        "before", "issue edit 2 --repo acme-corp/widget --remove-label in-progress"
    )
    two.set_steps(2, works(_commit("two.txt")), works(result=APPROVED))
    proc = two.implement("--max-parallel", "2", "--max-issues", "9")
    helpers.wait_ready("one")
    helpers.wait_paused(paused)
    os.kill(two.pid(1), signal.SIGTERM)  # so that the parent asks for the next one
    (two.root / "garbled").write_text(answer)
    _wait_for(lambda: not two.is_building(1), "The end of the first build")
    time.sleep(1)
    helpers.stop()
    code, output = _finish(proc)
    assert code == 1, output
    assert output.splitlines()[-1].startswith("Run stopped: The ")
    assert two.labels(2) == {"in-review"}


@pytest.mark.parametrize("answer", ["<html>oops</html>", "", "null"])
def test_an_answer_that_is_not_json_is_a_failed_call(monkeypatch, answer):
    run = lambda command, **kwargs: subprocess.CompletedProcess(command, 0, answer, "")  # noqa: E731
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(impl, "cfg", AutoLoopConfig(repo="acme-corp/widget"))
    for ask in (
        impl.get_top_ready_issue,
        lambda: impl.get_issue_by_number(1),
        lambda: impl.dependencies_met(_issue(1, "Depends on: #2")),
        lambda: parallel._read_dependencies(2),
    ):
        with pytest.raises(SystemicError, match="answer can't be read"):
            ask()


def test_github_cannot_be_asked_for_the_next_one(two, helpers):
    """The builds that are running still end normally."""
    two.set_steps(1, works(_commit("one.txt")), works(result=APPROVED))
    paused = helpers.pause_gh("before", "--add-label in-review")
    proc = two.implement("--max-parallel", "2", "--max-issues", "9")
    helpers.wait_ready("two")
    helpers.wait_paused(paused)
    two.set_down("issue list")
    helpers.stop()
    code, output = _finish(proc)
    assert code == 1
    assert "Run stopped: The ready issues couldn't be read from GitHub" in output
    assert two.labels(1) == two.labels(2) == {"in-review"}


# --- Something is killed ---


@pytest.mark.parametrize("command", ["implement", "implement --issue 3", "run"])
def test_parent_is_killed_and_a_timer_starts_the_next_run(two, helpers, command):
    """The next run changes nothing beside the builds that go on, and says why."""
    with two.change_github() as state:
        state["issues"]["3"] = _issue(3, _files("three.txt"))
    proc = two.implement("--max-parallel", "2")
    helpers.wait_ready("one", "two")
    proc.kill()
    proc.wait()
    proc.stdout.close()  # nobody reads the output any more, which must not end the builds
    before, branches = two.github, two.local_branches()

    code, output = two.autoloop(*command.split())

    assert code == (1 if command == "run" else 0)
    names = [f"#{number} (PID {two.pid(number)})" for number in (1, 2)]
    assert f"builds are still going: {' and '.join(names)}." in output
    assert two.github == before
    assert two.local_branches() == branches
    assert not (two.repo / ".autoloop.lock").exists()
    assert set(helpers.running()) == {"one", "two"}

    helpers.stop()
    _wait_for(lambda: not two.is_building(1) and not two.is_building(2), "The end of the builds")
    assert two.labels(1) == two.labels(2) == {"in-review"}
    assert two.history().keys() == {1, 2}
    two.set_steps(3, NO_CHANGES)
    code, output = two.autoloop("implement")
    assert "Implementing #3" in output


def test_a_build_is_killed(two, helpers):
    """Its agent is ended, its issue is free, and the other build goes on."""
    work = helpers.command("one", "deaf", "start:server")
    two.set_steps(1, works(f"{_commit('one.txt')} && {work}"))
    proc = two.implement("--max-parallel", "2")
    helpers.wait_ready("one", "server", "two")
    os.kill(two.pid(1), signal.SIGKILL)
    two.wait_labeled(1, "ready")
    assert not two.is_building(1)
    assert helpers.running() == ["two"]
    helpers.stop()
    code, output = _finish(proc)
    assert code == 0, output
    assert "The build of #1 ended without a result (exit code -9)." in output
    assert "Implemented 1 issue(s), 1 failed this run." in output
    assert two.labels(2) == {"in-review"}
    assert "one.txt" in two.files(_branch(1))


def test_a_build_is_killed_after_its_pull_request(two, helpers):
    two.set_steps(1, works(_commit("one.txt")), works(result=APPROVED))
    paused = helpers.pause_gh(
        "before", "issue edit 1 --repo acme-corp/widget --remove-label in-progress"
    )
    proc = two.implement("--max-parallel", "2")
    helpers.wait_paused(paused)
    os.kill(two.pid(1), signal.SIGKILL)
    two.wait_labeled(1, "in-review")
    helpers.stop()
    assert _finish(proc)[0] == 0


@pytest.mark.parametrize("does_answer", [True, False])
def test_a_build_is_killed_while_it_claims_the_issue(two, helpers, does_answer):
    """Regression: `gh` went on alone, and the issue stayed `in-progress` without a word."""
    paused = helpers.pause_gh("before", "issue edit 1 --repo acme-corp/widget --remove-label ready")
    two.set_steps(1)
    log = two.root / "log.txt"
    with open(log, "w") as file:
        proc = two.implement("--max-parallel", "2", stdout=file)
    helpers.wait_paused(paused)
    helpers.wait_ready("two")
    os.kill(two.pid(1), signal.SIGKILL)
    if does_answer:
        time.sleep(1)  # the parent has noticed it by then
    else:
        look = ["issue", "view", "1", "--repo", "acme-corp/widget", "--json"]
        look.append("number,title,body,labels")
        _wait_for(lambda: look in two.calls("issue", "view"), "The look at the labels")
    helpers.stop()
    code, output = proc.wait(LONG), log.read_text()
    assert code == 0, output
    assert two.labels(1) == {"ready"}
    assert two.labels(2) == {"in-review"}
    assert ("  #1 is `ready`." in output) == does_answer
    assert f"\n  {BACK_TO_READY}\n" in output


def test_ctrl_c_while_the_call_of_a_killed_build_goes_on(two, helpers):
    """Regression: the issue stayed `in-progress` without a word."""
    paused = helpers.pause_gh("before", "issue edit 1 --repo acme-corp/widget --remove-label ready")
    two.set_steps(1)
    log = two.root / "log.txt"
    with open(log, "w") as file:
        proc = two.implement("--max-parallel", "2", stdout=file)
    helpers.wait_paused(paused)
    helpers.wait_ready("two")
    os.kill(two.pid(1), signal.SIGKILL)
    _wait_for(lambda: BACK_TO_READY in log.read_text(), "The command")
    proc.send_signal(signal.SIGINT)
    assert proc.wait(LONG) == 130, log.read_text()
    helpers.stop()
    two.wait_labeled(1, "in-progress")
    assert two.labels(2) == {"ready"}


def test_a_build_is_killed_while_github_opens_the_pull_request(two, helpers):
    """`gh` goes on alone, and the parent asks for the pull request only after that."""
    two.set_steps(1, works(_commit("one.txt")), works(result=APPROVED))
    paused = helpers.pause_gh("before", "pr create")
    proc = two.implement("--max-parallel", "2")
    helpers.wait_paused(paused)
    os.kill(two.pid(1), signal.SIGKILL)
    time.sleep(1)  # the parent has noticed it by then
    helpers.stop()
    code, output = _finish(proc)
    assert code == 0, output
    assert two.labels(1) == two.labels(2) == {"in-review"}


def test_a_new_process_with_the_pid_of_a_build_is_left_alone(helpers):
    proc = subprocess.Popen(shlex.split(helpers.command("fox")), start_new_session=True)
    helpers.wait_ready("fox")
    shell.wait_for_group(proc.pid, 0)
    assert helpers.running() == ["fox"]
    helpers.stop()
    proc.wait()


def test_what_a_killed_build_left_is_ended_by_the_next_run(two, helpers):
    """The parent was killed too, so nobody could do it right then."""
    two.set_steps(1, works(helpers.command("one", "deaf", "start:server")))
    proc = two.implement("--max-parallel", "2")
    helpers.wait_ready("one", "server", "two")
    build = two.pid(1)
    proc.kill()
    proc.wait()
    os.kill(build, signal.SIGKILL)
    _wait_for(lambda: not two.is_building(1), "The end of the build")
    assert set(helpers.running()) == {"one", "server", "two"}

    _, output = two.autoloop("implement")

    assert f"still going: #2 (PID {two.pid(2)})." in output
    assert helpers.running() == ["two"]


TAKE_LOCK = """\
import sys
from pathlib import Path
from autoloop.parallel import take_lock
print("ready", flush=True)
sys.stdin.readline()
print(take_lock(Path(sys.argv[1])) is not None, flush=True)
sys.stdin.readline()
"""


@pytest.mark.parametrize("content", [None, "", '{"pid": 999999999, "commands": {}}'])
def test_two_takeovers_at_the_same_moment(tmp_path, content):
    path = tmp_path / "building" / "1.json"
    if content is not None:
        path.parent.mkdir()
        path.write_text(content)
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "text": True, "bufsize": 1}
    command = [sys.executable, "-c", TAKE_LOCK, str(path)]
    procs = [subprocess.Popen(command, **pipes) for _ in range(6)]
    assert {proc.stdout.readline() for proc in procs} == {"ready\n"}
    for proc in procs:
        proc.stdin.write("go\n")
    answers = [proc.stdout.readline().strip() for proc in procs]
    for proc in procs:
        proc.communicate("end\n")
    assert sorted(answers) == ["False"] * 5 + ["True"]


# --- Signals ---


def _assert_both_ready(world, helpers, code, output, expected):
    assert code == expected, output
    assert not world.is_building(1) and not world.is_building(2)
    assert helpers.running() == []
    assert world.labels(1) == world.labels(2) == {"ready"}, output
    assert "#1 is `ready`" in output and "#2 is `ready`" in output
    assert not (world.repo / ".autoloop.lock").exists()


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("target", ["parent", "group"])
def test_signal_ends_both_builds(two, helpers, signum, target):
    two.set_steps(1, works(helpers.command("one", "start:server")))
    proc = two.implement("--max-parallel", "2")
    helpers.wait_ready("one", "server", "two")
    (os.killpg if target == "group" else os.kill)(proc.pid, signum)
    _assert_both_ready(two, helpers, *_finish(proc), 128 + signum)
    assert two.calls("pr", "create") == []


def test_a_build_that_does_not_end_after_a_signal(helpers, monkeypatch):
    monkeypatch.setattr(parallel, "_STOP_SECONDS", 0.2)
    procs = [subprocess.Popen(shlex.split(helpers.command("fox", "deaf", "start:server")))]
    helpers.wait_ready("fox", "server")
    parallel._stop([parallel._Build({"number": 1}, proc, None, []) for proc in procs])
    assert helpers.running() == []
    procs[0].wait()


@contextmanager
def _one_waits_for_the_mutation_check(world, helpers):
    """Both builds are at the mutation check: one runs `check`, and the other one waits."""
    busy = shlex.quote(str(world.root / "busy"))  # `mkdir` fails if the other check is running
    check = f"mkdir {busy} && {helpers.command('check')}; code=$?; rmdir {busy}; exit $code"
    _set_mutation(world, test_cmd=check)
    world.set_issues(_issue(1, _files("one.txt")), _issue(2, _files("two.txt")))
    for number in (1, 2):
        world.set_steps(number, works(ADD_CALC), works(result=APPROVED))
    log = world.root / "log.txt"
    with open(log, "w") as output:
        proc = world.implement("--max-parallel", "2", stdout=output)
    helpers.wait_ready("check")
    _wait_for(lambda: "Waiting for the mutation check of another" in log.read_text(), "The wait")
    yield proc, log


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_signal_while_one_waits_for_the_mutation_check(world, helpers, signum):
    with _one_waits_for_the_mutation_check(world, helpers) as (proc, log):
        proc.send_signal(signum)
        code = proc.wait(LONG)
    _assert_both_ready(world, helpers, code, log.read_text(), 128 + signum)


def test_parent_is_killed_while_one_waits_for_the_mutation_check(world, helpers):
    with _one_waits_for_the_mutation_check(world, helpers) as (proc, _):
        proc.kill()
        proc.wait()
        assert "still going: #1 (PID" in world.autoloop("implement")[1]
    helpers.stop()
    _wait_for(lambda: not world.is_building(1) and not world.is_building(2), "The end")
    assert world.labels(1) == world.labels(2) == {"in-review"}


def test_a_build_is_killed_during_its_mutation_check(world, helpers):
    """The other one gets its turn, although the tests of the first one may still run."""
    with _one_waits_for_the_mutation_check(world, helpers) as (proc, log):
        waiting = int(re.search(r"#(\d) \|   Waiting for the mutation check", log.read_text())[1])
        os.kill(world.pid(3 - waiting), signal.SIGKILL)
        world.wait_labeled(3 - waiting, "ready")
        helpers.stop()
        assert proc.wait(LONG) == 0, log.read_text()
    assert world.labels(waiting) == {"in-review"}


# --- `autoloop run` ---


def test_first_ctrl_c_lets_both_builds_finish(two, helpers):
    with two.change_github() as state:
        state["issues"]["3"] = _issue(3, _files("three.txt"))
    proc = two.start(args=["--max-parallel", "2"])
    helpers.wait_ready("one", "two")
    assert "Finishing the builds of #1 and #2 first." in two.autoloop("run", "--stop")[1]
    os.killpg(proc.pid, signal.SIGINT)
    helpers.stop()
    output = two.assert_ended(proc, 0, "^stopped by you at ")
    assert "Finishing the builds of #1 and #2 first. Press Ctrl-C again to stop now." in output
    assert two.labels(1) == two.labels(2) == {"in-review"}
    assert two.labels(3) == {"ready"}


def test_second_ctrl_c_ends_both_builds(two, helpers):
    proc = two.start(args=["--max-parallel", "2"])
    helpers.wait_ready("one", "two")
    os.killpg(proc.pid, signal.SIGINT)
    _wait_for(lambda: "Finishing" in proc.stdout.readline(), "The message")
    os.killpg(proc.pid, signal.SIGINT)
    output = two.assert_ended(proc, 130, "SIGINT")
    _assert_both_ready(two, helpers, 130, output, 130)


def test_run_builds_two_at_once_and_waits_for_the_merges(two, helpers):
    with two.change_github() as state:
        state["issues"]["3"] = _issue(3, f"Depends on: #1, #2\n{_files('three.txt')}")
    two.set_steps(3, works(_commit("three.txt")), works(result=APPROVED))
    proc = two.start(args=["--max-parallel", "2"])
    helpers.wait_ready("one", "two")
    helpers.stop()
    for number in (1, 2):
        two.wait_labeled(number, "in-review")
    two.wait_looks()
    assert two.labels(3) == {"ready"}
    two.merge(1)
    two.merge(2)
    two.wait_labeled(3, "in-review")
    two.wait_looks()
    two.merge(3)
    two.assert_ended(proc, 0, "^nothing left$")


def test_two_failed_builds_end_the_run(two):
    with two.change_github() as state:
        state["issues"]["3"] = _issue(3, _files("three.txt"))
    for number in (1, 2):
        two.set_steps(number, NO_CHANGES)
    proc = two.start(args=["--max-parallel", "2"])
    two.assert_ended(proc, 1, "two builds in a row without a pull request: #[12] and #[12]")
    assert two.labels(3) == {"ready"}


def test_a_failed_and_a_good_build_do_not_end_the_run(world):
    """The good one ends last, both times."""
    world.set_issues(*(_issue(n, _files(f"{n}.txt")) for n in (1, 2, 3, 4)))
    for failed, good in ((1, 2), (3, 4)):
        world.set_steps(failed, NO_CHANGES)
        ended = f"{shlex.quote(sys.executable)} -c {shlex.quote(WAIT_FREE)} {failed}"
        world.set_steps(good, works(f"{ended} && {_commit(f'{good}.txt')}"), works(result=APPROVED))
    proc = world.start(args=["--max-parallel", "2"])
    for good in (2, 4):
        world.wait_labeled(good, "in-review")
    world.merge(2)
    world.merge(4)
    world.assert_ended(proc, 0, "^nothing left$")


# Waits until nobody has the lock of an issue. It runs in the worktree of another one.
WAIT_FREE = """\
import fcntl, sys, time
from pathlib import Path
[path] = (Path.cwd().parents[2] / "building").glob(f"*-{sys.argv[1]}.json")
fcntl.flock(open(path), fcntl.LOCK_SH)
"""


def test_claude_cannot_be_reached_in_both(two):
    """Both are labeled again and tried again."""
    for number, name in ((1, "one"), (2, "two")):
        two.set_steps(number, fails(), works(_commit(f"{name}.txt")), works(result=APPROVED))
    proc = two.start(args=["--max-parallel", "2"])
    for number in (1, 2):
        two.wait_labeled(number, "in-review")
    two.merge(1)
    two.merge(2)
    two.assert_ended(proc, 0, "^nothing left$")


# --- The mutation check ---


def test_one_mutation_check_at_a_time(world, helpers):
    """Waiting doesn't count as time of the mutation check."""
    with _one_waits_for_the_mutation_check(world, helpers) as (proc, log):
        time.sleep(2.5)
        helpers.stop()
        assert proc.wait(LONG) == 0, log.read_text()
    output = log.read_text()
    assert world.labels(1) == world.labels(2) == {"in-review"}, output
    assert "The unmutated tests fail" not in output  # they do if `busy` exists
    [waiting] = re.findall(r"#(\d) \|   Waiting for the mutation check", output)
    phases = {number: row["phases"] for number, row in world.history().items()}
    assert phases[int(waiting)]["other"] >= 2
    assert phases[3 - int(waiting)]["mutation_check"] >= 2


@pytest.mark.parametrize("how", [(), ("--max-parallel", "2")])
def test_lock_of_the_mutation_check_cannot_be_opened(world, how):
    """Regression: the build failed after the agent was paid, and the issue stayed `in-progress`."""
    _set_mutation(world, test_cmd="true")
    world.set_issues(_issue(1, _files("calc.py")))
    world.set_steps(1, works(ADD_CALC), works(result=APPROVED))
    (Path.home() / ".autoloop" / "mutation-check.lock").mkdir(parents=True)
    code, output = _finish(world.implement(*how))
    assert code == 0, output
    assert world.labels(1) == {"in-review"}
    assert output.count("Can't make sure that no other mutation check is running, going on") == 1


def test_normal_tests_run_side_by_side(two, helpers):
    tests = helpers.command("tests") + '-$(basename "$PWD")'
    toml = two.repo / "autoloop.toml"
    toml.write_text(toml.read_text().replace('"true"', json.dumps(tests)))
    for number, name in ((1, "one"), (2, "two")):
        two.set_steps(number, works(_commit(f"{name}.txt")), works(result=APPROVED))
    proc = two.implement("--max-parallel", "2")
    helpers.wait_ready(*(f"tests-{n}-fix-greet-the-fox" for n in (1, 2)))
    helpers.stop()
    code, output = _finish(proc)
    assert code == 0, output
    assert two.labels(1) == two.labels(2) == {"in-review"}


# --- The attack review ---


@pytest.fixture()
def attacks(world, helpers, monkeypatch):
    """Both builds are attacked, and each reviewer finds a fault after `helpers.stop()`."""
    (world.root / "tmp").mkdir()
    monkeypatch.setenv("TMPDIR", str(world.root / "tmp"))
    toml = world.repo / "autoloop.toml"
    toml.write_text(toml.read_text() + '[review]\ndepth = "attack"\n')
    world.set_issues(_issue(1, _files("one.py")), _issue(2, _files("two.py")))
    for number, name in ((1, "one"), (2, "two")):
        change = f"echo \"shutil.rmtree('{name}')\" > {name}.py && git add . && git commit -qm x"
        found = answer(finding(what=f"The fox of {name} is lost."))
        attack = works(helpers.command(f"attack-{name}"), result=found)
        world.set_steps(number, works(change), works(result=APPROVED), attack)
    return world


def _copies(world) -> list[Path]:
    return list((world.root / "tmp").glob("autoloop-attack-*"))


def test_two_attacks_at_once(attacks, helpers):
    """Each has a copy of its own, and keeps its own findings."""
    proc = attacks.implement("--max-parallel", "2")
    helpers.wait_ready("attack-one", "attack-two")
    assert len(_copies(attacks)) == 2
    helpers.stop()
    code, output = _finish(proc)
    assert code == 0, output
    assert _copies(attacks) == []
    assert len(list((attacks.data / "attack").glob("*.json"))) == 2
    for pr in attacks.github["prs"].values():
        name = "one" if pr["headRefName"] == _branch(1) else "two"
        assert pr["labels"] == [{"name": "needs-human"}]
        saved = json.loads((attacks.data / "attack" / f"pr-{pr['number']}.json").read_text())
        assert [f["what"] for f in saved["findings"]] == [f"The fox of {name} is lost."]
        [comment] = [c for c in attacks.calls("pr", "comment", str(pr["number"]))]
        assert f"The fox of {name} is lost." in comment[-1]
    assert {n: row["attack"]["results"] for n, row in attacks.history().items()} == {
        1: ["faults"],
        2: ["faults"],
    }


def test_signal_during_two_attacks(attacks, helpers):
    proc = attacks.implement("--max-parallel", "2")
    helpers.wait_ready("attack-one", "attack-two")
    proc.send_signal(signal.SIGTERM)
    code, output = _finish(proc)
    assert code == 143, output
    assert helpers.running() == []
    assert _copies(attacks) == []
    assert attacks.labels(1) == attacks.labels(2) == {"in-review"}


# --- What builds do together with other parts ---


def test_which_could_be_merged_is_logged_once(two, helpers):
    """Only the parent refreshes the Review Queue, so each pull request gets one line."""
    toml = two.repo / "autoloop.toml"
    toml.write_text(toml.read_text() + '[merge]\nlow_paths = ["docs/"]\n')
    with two.change_github() as state:
        state["issues"]["9"] = _issue(9, "", "review-queue")
    proc = two.implement("--max-parallel", "2")
    helpers.wait_ready("one", "two")
    helpers.stop()
    code, output = _finish(proc)
    assert code == 0, output
    lines = (two.data / "merge_statements.jsonl").read_text().splitlines()
    assert sorted(json.loads(line)["pr"] for line in lines) == [101, 102]
    assert " Merge |" in two.github["issues"]["9"]["body"]


def test_look_at_an_automatic_fix_while_another_build_fetches(monkeypatch):
    """Regression: the lost race was a violation, and the pull request got `needs-human`."""
    lost = "error: cannot lock ref 'refs/remotes/origin/main': is at 1a but expected 2b\n"
    results = [subprocess.CompletedProcess([], 1, "", lost), subprocess.CompletedProcess([], 0)]
    monkeypatch.setattr(impl, "cfg", AutoLoopConfig(repo="acme-corp/x", default_branch="main"))
    monkeypatch.setattr(impl, "run_command", lambda *args, **options: results.pop(0))
    monkeypatch.setattr(impl, "_get_commit_sha", lambda *args: "1a")
    monkeypatch.setattr(impl, "check_test_integrity", lambda *args: IntegrityReport())
    monkeypatch.setattr(impl, "find_protected_changes", lambda *args: [])
    known = IntegrityReport()
    impl.check_automatic_fix("1a", known, [], branch="x", issue_number=1, pr_number=2)
    assert results == []
    assert known.violations == []


# --- One .git folder for all ---

# During `git checkout -B`, someone's fetch brings a merge of another pull request.
MOVE_MAIN = """\
#!/bin/sh
case "$(ps -o args= -p $PPID)" in
    *"checkout "*"-B "*) git update-ref refs/remotes/origin/main refs/heads/merged ;;
esac
"""


@pytest.mark.parametrize("single", ["off", "worktree"], indirect=True)
def test_main_moves_while_git_makes_the_branch(single):
    """Regression: the branch started at the new commit, with the files of the old one. So the
    agent's commit undid the merge, without a conflict."""
    _git(single.repo, "checkout", "-q", "-b", "merged")
    (single.repo / "merged.txt").write_text("merged work\n")
    _git(single.repo, "add", ".")
    _git(single.repo, "commit", "-qm", "merged work")
    _git(single.repo, "checkout", "-q", "main")
    hook = single.repo / ".git" / "hooks" / "post-index-change"
    hook.write_text(MOVE_MAIN)
    hook.chmod(0o755)
    start = _git(single.repo, "rev-parse", "main")

    code, output = single.run(
        works("git add -A && " + _commit("fox.txt")), works(result=APPROVED), args=("--issue", "1")
    )

    assert code == 0, output
    branch = _branch(1)
    assert _git(single.repo, "show", "--format=%P", "--name-only", branch) == f"{start}\n\nfox.txt"


def test_agent_that_merges_a_newer_main(world):
    """What others merged doesn't count as a change of the build. So its base can't simply be the
    commit that the branch started from."""
    toml = world.repo / "autoloop.toml"
    toml.write_text('protected_paths = ["infra/"]\n' + toml.read_text())
    _git(world.repo, "checkout", "-q", "-b", "newer")
    (world.repo / "infra").mkdir()
    (world.repo / "infra" / "den.txt").write_text("den\n")
    _git(world.repo, "add", "infra")
    _git(world.repo, "commit", "-qm", "den")
    _git(world.repo, "checkout", "-q", "main")
    merge = "git push -q origin newer:main && git fetch -q && git merge -q --no-edit origin/main"
    world.set_issues(_issue(1))
    world.set_steps(1, works(f"{_commit('fox.txt')} && {merge}"), works(result=APPROVED))
    code, output = _finish(world.implement())
    assert code == 0, output
    assert "infra/den.txt" in _git(world.repo, "ls-tree", "-r", "--name-only", _branch(1))
    assert "Protected paths changed" not in output
    assert world.labels(1) == {"in-review"}


GIT = """\
#!/bin/sh
# The real git. It leaves a note when it can't get the lock of the settings.
"$REAL_GIT" "$@" 2> "$WORLD/err-$$"
code=$?
cat "$WORLD/err-$$" >&2
if grep -q "could not lock config" "$WORLD/err-$$"; then touch "$WORLD/locked"; fi
rm "$WORLD/err-$$"
exit $code
"""


def test_builds_wait_for_a_lock_file_of_git(two, helpers, monkeypatch):
    """Regression: `git worktree add` failed, and with it the whole run."""
    monkeypatch.setenv("REAL_GIT", shutil.which("git"))
    monkeypatch.setenv("WORLD", str(two.root))
    git = two.root / "bin" / "git"
    git.write_text(GIT)
    git.chmod(0o755)
    helpers.stop()
    lock = two.repo / ".git" / "config.lock"
    lock.touch()
    proc = two.implement("--max-parallel", "2")
    _wait_for((two.root / "locked").exists, "The failed call of git")
    lock.unlink()
    code, output = _finish(proc)
    assert code == 0, output
    assert two.labels(1) == two.labels(2) == {"in-review"}


def test_gc_and_fetch_during_two_builds(two, helpers):
    """Someone tidies up the repo again and again, and the default branch moves."""
    helpers.stop()
    is_done = threading.Event()

    def disturb():
        while not is_done.is_set():
            for command in (["gc", "-q"], ["pack-refs", "--all"], ["fetch", "-q", "origin"]):
                subprocess.run(["git", *command], cwd=two.repo, capture_output=True)

    thread = threading.Thread(target=disturb)
    thread.start()
    try:
        code, output = _finish(two.implement("--max-parallel", "2"))
    finally:
        is_done.set()
        thread.join()
    assert code == 0, output
    assert two.labels(1) == two.labels(2) == {"in-review"}


def test_no_automatic_gc_in_a_build(two):
    work = f"git config --get gc.auto > {shlex.quote(str(two.root / 'seen'))}"
    two.set_steps(1, works(f"{work}; git config --get fox.name >> {two.root / 'seen'}"))
    two.set_steps(2, NO_CHANGES)
    env = {**os.environ, "GIT_CONFIG_COUNT": "1"}
    env |= {"GIT_CONFIG_KEY_0": "fox.name", "GIT_CONFIG_VALUE_0": "quick"}
    _finish(two.implement("--max-parallel", "2", env=env))
    assert (two.root / "seen").read_text() == "0\nquick\n"


@pytest.mark.parametrize("single", ["off", "worktree"], indirect=True)
def test_hook_that_leaves_a_process_in_the_background(single, helpers):
    """Regression: the build waited until that process had ended."""
    hook = single.repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\n{helpers.command('hook')} &\n")
    hook.chmod(0o755)
    single.github = {**single.github, "calls": []}
    (single.root / "steps.json").write_text(
        json.dumps([works(_commit("fox.txt")), works(result=APPROVED)])
    )
    with open(single.root / "log.txt", "w") as output:
        command = ["autoloop", "implement", "--issue", "1"]
        subprocess.run(command, cwd=single.repo, stdout=output, stderr=output, timeout=LONG)
    assert single.labels() == {"in-review"}
    assert helpers.running() == ["hook"]


@pytest.mark.parametrize("capture_output", [True, False])
def test_other_errors_of_git_are_not_repeated(monkeypatch, capsys, capture_output):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        message = "fatal: 'x' is locked, use --force\n"
        if "stderr" in kwargs:
            kwargs["stderr"].write(message.encode())
        return subprocess.CompletedProcess(command, 1, "", message)

    result = shell.wait_for_git_lock(run, ["git", "x"], capture_output=capture_output)
    assert (result.returncode, len(calls)) == (1, 1)
    assert capsys.readouterr().err == ("" if capture_output else result.stderr)
    with pytest.raises(subprocess.CalledProcessError):
        shell.wait_for_git_lock(run, ["git", "x"], check=True)


def test_fetch_that_another_build_overtook(tmp_path):
    """The attack review reads the output of git as bytes."""
    message = b"error: cannot lock ref 'refs/remotes/origin/main': is at 1a but expected 2b\n"
    results = [
        subprocess.CompletedProcess(["git"], 1, b"", message),
        subprocess.CompletedProcess(["git"], 0, b"done", b""),
    ]
    result = shell.wait_for_git_lock(
        lambda command, **kwargs: results.pop(0), ["git"], capture_output=True, text=False
    )
    assert result.stdout == b"done"


def test_a_lock_file_that_nobody_deletes(tmp_path, monkeypatch):
    monkeypatch.setattr(shell, "_GIT_LOCK_SECONDS", 0.5)
    _git(tmp_path, "init", "-q")
    (tmp_path / ".git" / "config.lock").touch()
    command = ["git", "config", "fox.name", "quick"]
    result = shell.wait_for_git_lock(subprocess.run, command, cwd=tmp_path, capture_output=True)
    assert result.returncode != 0


# --- The parts ---

LONG_TEXT = "The quick brown fox. " * 5000  # does not fit into one buffer


def _append(path: Path, writer: int, start) -> None:
    start.wait()
    for number in range(40):
        append_line(path, {"writer": writer, "number": number, "text": LONG_TEXT})


def test_writers_do_not_mix_their_lines(tmp_path):
    path = tmp_path / "data" / "run_history.jsonl"
    context = multiprocessing.get_context("spawn")
    start = context.Barrier(4)
    procs = [context.Process(target=_append, args=(path, n, start)) for n in range(4)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join()
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert sorted((r["writer"], r["number"]) for r in rows) == [
        (writer, number) for writer in range(4) for number in range(40)
    ]


def test_a_writer_waits_for_the_lock(tmp_path):
    path = tmp_path / "run_history.jsonl"
    context = multiprocessing.get_context("spawn")
    start = context.Barrier(2)
    proc = context.Process(target=_append, args=(path, 1, start))
    with open(path, "w") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        proc.start()
        start.wait()
        proc.join(1)
        assert path.read_text() == ""
    proc.join()
    assert len(path.read_text().splitlines()) == 40


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (_files("src/fox.py", "`docs/fox.md`"), {"src/fox.py", "docs/fox.md"}),
        ("## Files to Modify\r\n- src/Fox.py\r\n\r\n## Hints\r\n- den.py", {"src/fox.py"}),
        (
            "### Files to modify:\n\n* `a.py`, `b.py`\n1. c.py and d.py",
            {"a.py", "b.py", "c.py", "d.py"},
        ),
        (_files("`src/fox.py` — greets, see den.md"), {"src/fox.py", "den.md"}),
        (
            _files("[ ] src/fox.py (new)", "./src/den/", "./Makefile"),
            {"src/fox.py", "src/den", "makefile"},
        ),
        (_files("src/fox.py:12", "src/den.py#L3"), {"src/fox.py", "src/den.py"}),
        (_files("src/**/*.py", "docs/fox-*.md"), {"src", "docs"}),
        (_files("*.py"), {"."}),
        (_files("Unknown"), set()),
        (_files("Unknown."), set()),
        (_files("src/fox.py", "_Unknown_"), set()),
        (_files("n/a for now"), set()),
        (_files("N/A (yet)"), set()),
        (_files("_n/a_"), set()),
        (_files("none/unknown"), set()),
        (_files("and/or the lexer"), set()),
        (_files("the parser"), set()),
        (_files("Makefile"), set()),
        (_files("src/fox.py new"), set()),
        (_files("app/[id]/page.tsx", ".env"), {"app/[id]/page.tsx", ".env"}),
        (_files("src/fox.py: greets", "den.c - digs"), {"src/fox.py", "den.c"}),
        (_files("src/fox.py", "The parser, e.g. its errors"), set()),
        (_files("src/fox.py") + "### Tests\n- tests/test_fox.py\n", set()),
        (_files("https://github.com/acme-corp/widget/blob/main/fox.py"), set()),
        (f"```\n{_files('src/fox.py')}```\n", set()),
        ("Change src/fox.py.", set()),
        ("**Files:** `src/fox.py`", set()),
        (None, set()),
    ],
)
def test_list_files(body, expected):
    assert parallel.list_files({"body": body}) == expected


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        (["src/fox.py"], ["src/den.py"], True),
        (["src/fox.py"], ["src/FOX.py"], False),
        (["src/fox"], ["src/fox/den.py"], False),
        (["src/fox/"], ["src/foxes/den.py"], True),
        (["src/fox/den.py"], ["src"], False),
        (["."], ["src/fox.py"], False),
        (["pyproject.toml"], ["src/fox.py"], False),
        (["src/fox.py"], ["src/den.py", "web/package-lock.json"], False),
        (["uv.lock"], ["src/fox.py"], False),
        (["src/fox.py"], ["src/blocks.py", "src/lock.py"], True),
        ([], ["src/fox.py"], False),
        (["src/fox.py"], [], False),
    ],
)
def test_which_issues_go_together(first, second, expected):
    issues = [_issue(n, _files(*files) if files else "") for n, files in ((1, first), (2, second))]
    assert parallel.can_build_beside(issues[1], issues[:1], {}) is expected
    assert parallel.can_build_beside(issues[0], [], {})


@pytest.mark.parametrize(
    ("first", "second", "others", "expected"),
    [
        ("", "Depends on: #1", {}, False),
        ("Depends on: #2", "", {}, False),
        ("", "Depends on: #3", {3: "Depends on: #4", 4: "Depends on: #1"}, False),
        ("Depends on: #3", "", {3: "Depends on: #2"}, False),
        ("Depends on: #3", "Depends on: #3", {3: "Depends on: #4", 4: "Depends on: #3"}, True),
        ("Depends on: #3", "Depends on: #404", {3: None}, True),
    ],
)
def test_issues_that_depend_on_each_other(monkeypatch, first, second, others, expected):
    asked = []

    def run(command, **kwargs):
        number = int(command[-1].rsplit("/", 1)[1])
        asked.append(number)
        if number not in others:
            return subprocess.CompletedProcess(command, 1, "", "gh: Not Found (HTTP 404)")
        return subprocess.CompletedProcess(command, 0, json.dumps({"body": others[number]}), "")

    monkeypatch.setattr(impl, "cfg", AutoLoopConfig(repo="acme-corp/widget"))
    monkeypatch.setattr(subprocess, "run", run)
    one = _issue(1, f"{first}\n{_files('one.txt')}")
    two = _issue(2, f"{second}\n{_files('two.txt')}")
    known = {}
    assert parallel.can_build_beside(two, [one], known) is expected
    assert parallel.can_build_beside(two, [one], known) is expected
    assert len(asked) == len(set(asked))


def test_a_pid_that_belongs_to_another_process_now_is_left_alone(helpers):
    """The note is older than the process, which here is one of this test."""
    proc = subprocess.Popen(shlex.split(helpers.command("fox")))
    helpers.wait_ready("fox")
    shell.end_leftovers({proc.pid: time.time() - 3600})
    assert helpers.running() == ["fox"]
    shell.end_leftovers({proc.pid: time.time()})
    assert helpers.running() == []
    proc.wait()


def test_status_of_one_build_as_before(mcp_tools, tmp_path):
    (tmp_path / "autoloop.toml").write_text('repo = "acme-corp/widget"\n')
    build = RunningBuild(1, RepoContext(tmp_path))
    assert "Active: implementation\n" in mcp_tools["autoloop_status"](repo_dir=str(tmp_path))
    build.close()
    assert "Active: idle\n" in mcp_tools["autoloop_status"](repo_dir=str(tmp_path))


@pytest.mark.parametrize("command", ["implement", "run"])
def test_the_option(command, capsys):
    parser = build_parser()
    assert parser.parse_args([command]).max_parallel == 1
    assert parser.parse_args([command, "--max-parallel", "2"]).max_parallel == 2
    with pytest.raises(SystemExit):
        parser.parse_args([command, "--max-parallel", "0"])


@pytest.mark.parametrize(
    ("options", "issues"),
    [([], 1), (["--max-parallel", "3"], 3), (["--max-parallel", "3", "--max-issues", "2"], 2)],
)
def test_how_many_issues(monkeypatch, tmp_path, options, issues):
    seen = {}
    monkeypatch.setattr("autoloop.config.load_config", lambda: AutoLoopConfig(repo="acme-corp/x"))
    monkeypatch.setattr(impl, "main", lambda ctx, **options: seen.update(options))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["autoloop", "implement", *options])
    main()
    assert seen["max_issues"] == issues

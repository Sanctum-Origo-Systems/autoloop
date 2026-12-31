"""A signal ends a build with all its processes, and the issue can be built again (#768).

These tests run the real `autoloop` command and send it real signals. `claude` and `gh` are the
stand-ins of test_failed_calls.py. The processes that must end are helpers which hold a lock on a
file while they run. So no test needs their PIDs, and one that fails ends them with a file.
"""

import fcntl
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from autoloop import interrupt, shell
from autoloop.claude_runner import run_claude
from autoloop.implement_issue import release_lock
from autoloop.interrupt import Interrupted, exit_on_signals, signals_held
from tests.test_failed_calls import APPROVED, BRANCH, REJECTED, _commit, _git, fails, works, world

__all__ = ["world"]

CODES = {signal.SIGINT: 130, signal.SIGTERM: 143, signal.SIGHUP: 129}
BUILD = (works(_commit("fox.txt")), works(result=APPROVED))
LONG = 60  # only a broken test waits this long

# Runs until the file `stop` is there. `deaf` ignores the signals. `start:NAME` starts another one
# in a session of its own. `polite` notes SIGTERM before it ends.
HELPER = """\
import fcntl, signal, subprocess, sys, time
from pathlib import Path
here, (name, *flags) = Path(__file__).parent, sys.argv[1:]
if "deaf" in flags:
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, signal.SIG_IGN)
if "polite" in flags:
    def end(*args):
        (here / f"{name}.asked").touch()
        sys.exit()
    signal.signal(signal.SIGTERM, end)
lock = open(here / f"{name}.lock", "w")
fcntl.flock(lock, fcntl.LOCK_EX)
for flag in flags:
    if flag.startswith("start:"):
        command = [sys.executable, __file__, flag.removeprefix("start:"), "deaf"]
        subprocess.Popen(command, start_new_session=True)
(here / f"{name}.ready").touch()
end = time.monotonic() + 300
while time.monotonic() < end and not (here / "stop").exists():
    time.sleep(0.05)
"""

# Part of the stand-in for `gh`. The file `pause` says which call waits, and whether before or
# after it did its work. `once`: the next such call doesn't wait.
PAUSE = """\
import json, sys, time
from pathlib import Path
helpers = Path(__file__).parent.parent / "helpers"

def pause(moment):
    for rule in helpers.glob("pause-*.json"):
        when, call, once = json.loads(rule.read_text())
        if when == moment and call in " ".join(sys.argv[1:]):
            if once:
                rule.unlink()
            rule.with_suffix(".reached").touch()
            end = time.monotonic() + 300
            while time.monotonic() < end and not (helpers / "stop").exists():
                time.sleep(0.05)

pause("before")
"""

# Signals that were ignored when this test run started would stay ignored.
START = """\
import os, signal, sys
for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(signum, signal.SIG_DFL)
if sys.argv[1] == "nohup":
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
os.execvp("autoloop", ["autoloop", *sys.argv[2:]])
"""


def _wait_for(condition, what: str) -> None:
    end = time.monotonic() + LONG
    while not condition():
        assert time.monotonic() < end, f"{what} didn't happen"
        time.sleep(0.02)


class Helpers:
    """Processes that run until they are ended, or until `stop`."""

    def __init__(self, folder: Path):
        self.folder = folder
        folder.mkdir()
        (folder / "helper.py").write_text(HELPER)

    def command(self, *args: str) -> str:
        return shlex.join([sys.executable, str(self.folder / "helper.py"), *args])

    def wait_ready(self, *names: str) -> None:
        for name in names:
            _wait_for((self.folder / f"{name}.ready").exists, f"The start of {name}")

    def running(self) -> list[str]:
        """The helpers that have started and still run. A process that ended holds no lock."""
        found = []
        for path in self.folder.glob("*.lock"):
            with open(path) as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    found.append(path.stem)
        return found

    def pause_gh(self, when: str, call: str, once: bool = True) -> str:
        """Let `gh` wait when it is called with *call*. Returns the name for `wait_paused`."""
        name = f"pause-{len(list(self.folder.glob('pause-*')))}"
        (self.folder / f"{name}.json").write_text(json.dumps([when, call, once]))
        return name

    def wait_paused(self, name: str) -> None:
        _wait_for((self.folder / f"{name}.reached").exists, "The call of gh")

    def stop(self) -> None:
        (self.folder / "stop").touch()
        _wait_for(lambda: not self.running(), "The end of the helpers")


@pytest.fixture()
def helpers(tmp_path):
    helpers = Helpers(tmp_path / "helpers")
    yield helpers
    helpers.stop()


@pytest.fixture()
def build(world, helpers):
    """Return a function that starts `autoloop implement` for issue 1."""
    gh = world.root / "bin" / "gh"
    shebang, code = gh.read_text().split("\n", 1)
    gh.write_text(f"{shebang}\n{PAUSE}{code}".replace("sys.exit(code)", 'pause("after")'))
    started = []

    def start(*steps: dict, args=("--issue", "1"), how="", **options) -> subprocess.Popen:
        world.github = {**world.github, "calls": []}
        (world.root / "steps.json").write_text(json.dumps(steps))
        proc = subprocess.Popen(
            [sys.executable, "-c", START, how, "implement", *args],
            cwd=world.repo,
            text=True,
            start_new_session=True,
            **{"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, **options},
        )
        started.append(proc)
        return proc

    yield start
    for proc in started:
        if proc.poll() is None:
            proc.kill()
        with proc:
            pass


def _finish(proc) -> tuple[int, str]:
    output, _ = proc.communicate(timeout=LONG)
    return proc.returncode, output


def _history() -> list[dict]:
    files = Path.home().glob(".autoloop/*/run_history.jsonl")
    return [json.loads(line) for path in files for line in path.read_text().splitlines()]


def _assert_ready_again(world, helpers, code, output, expected_code):
    assert code == expected_code, output
    assert helpers.running() == []
    assert world.labels() == {"ready"}, output
    assert not (world.repo / ".autoloop.lock").exists()
    assert "#1 is `ready`" in output
    assert _history() == []
    assert world.calls("pr", "create") == []
    assert world.local_branches() == [BRANCH.format(1)]
    assert f"The unfinished work is on the branch {BRANCH.format(1)} in " in output


@pytest.mark.parametrize("signum", CODES)
def test_signal_while_the_agent_works(world, helpers, build, signum):
    """Regression: the issue stayed `in-progress`, and the agent's processes went on."""
    work = f"{_commit('fox.txt')} && echo den > den.txt"
    proc = build(works(f"{work} && {helpers.command('agent', 'start:own-session')}"))
    helpers.wait_ready("agent", "own-session")
    assert world.labels() == {"in-progress"}

    proc.send_signal(signum)
    code, output = _finish(proc)

    _assert_ready_again(world, helpers, code, output, CODES[signum])
    branch = BRANCH.format(1)
    commit = _git(world.repo, "rev-parse", branch)
    [folder] = [Path(line.split(" in ")[1]) for line in output.splitlines() if " in /" in line]
    assert (folder / "den.txt").read_text() == "den\n"
    assert _git(folder, "log", "-1", "--format=%s") == "add fox.txt"

    code, output = world.run(
        works(_commit("new.txt")), works(result=APPROVED), args=("--issue", "1")
    )

    assert code == 0, output
    assert world.labels() == {"in-review"}
    kept = [name for name in world.local_branches() if name.startswith(f"{branch}-failed-")]
    assert len(kept) == 1
    _git(world.repo, "merge-base", "--is-ancestor", commit, kept[0])
    if world.isolation == "worktree":
        assert _git(world.repo, "show", f"{kept[0]}:den.txt") == "den"
    else:  # in a person's checkout, new files stay where they are
        assert (world.repo / "den.txt").read_text() == "den\n"


def test_signal_to_a_process_that_ignores_it(world, helpers, build):
    """The agent's own process ignores SIGTERM too, and gets SIGKILL."""
    proc = build(works(helpers.command("agent", "deaf", "start:own-session")))
    helpers.wait_ready("agent", "own-session")
    proc.send_signal(signal.SIGTERM)
    code, _ = _finish(proc)
    assert code == 143
    assert helpers.running() == []


@pytest.mark.parametrize("signum", CODES)
def test_signal_while_the_tests_run(world, helpers, build, signum):
    toml = world.repo / "autoloop.toml"
    command = helpers.command("tests", "start:server")
    toml.write_text(toml.read_text().replace('"true"', json.dumps(command)))
    _git(world.repo, "commit", "-qam", "tests")
    _git(world.repo, "push", "-q")
    proc = build(works(_commit("fox.txt")))
    helpers.wait_ready("tests", "server")

    proc.send_signal(signum)
    code, output = _finish(proc)

    _assert_ready_again(world, helpers, code, output, CODES[signum])


CALC = "def add(a, b):\n    return a + b\n"
ADD_CALC = (
    f"printf %s {shlex.quote(CALC)} > calc.py && touch test_calc.py"
    " && git add calc.py test_calc.py && git commit -qm calc"
)


def _set_mutation(world, **settings) -> None:
    """Let a build of ADD_CALC get to the mutation check."""
    toml = world.repo / "autoloop.toml"
    text = toml.read_text().replace('verify_cmd = "true"', 'verify_cmd = "test -e calc.py"')
    text = text.replace('test_pattern = ""', 'test_pattern = "test_*"')
    lines = [f"{name} = {json.dumps(value)}\n" for name, value in settings.items()]
    toml.write_text(f'{text}[mutation]\nmode = "changed-lines"\n{"".join(lines)}')


@pytest.mark.parametrize("interrupted_run", ["first", "second"])
def test_signal_while_the_unmutated_tests_run(world, helpers, build, interrupted_run):
    """An interrupted first run isn't a failure, so it isn't repeated. The second one ends too."""
    seen = shlex.quote(str(helpers.folder / "seen"))
    first = helpers.command("first", "start:server") if interrupted_run == "first" else "false"
    second = helpers.command("second", "start:server")
    command = f"if [ -e {seen} ]; then {second}; else touch {seen}; {first}; fi"
    _set_mutation(world, test_cmd=command)
    proc = build(works(ADD_CALC))
    helpers.wait_ready(interrupted_run, "server")

    proc.send_signal(signal.SIGTERM)
    code, output = _finish(proc)

    _assert_ready_again(world, helpers, code, output, 143)
    is_second = interrupted_run == "second"
    assert (helpers.folder / "second.ready").exists() == is_second
    assert ("Running them once more" in output) == is_second
    [comment] = world.calls("issue", "comment")
    assert "has started working" in comment[-1]


@pytest.mark.parametrize("interrupted_run", ["alone", "mutant"])
def test_signal_while_the_targeted_tests_run(world, helpers, build, interrupted_run):
    """`mutation.targeted_cmd` first runs on the unmutated code, and then on each mutant."""
    seen = shlex.quote(str(helpers.folder / "seen"))
    wait = helpers.command("targeted", "start:server")
    first = wait if interrupted_run == "alone" else "true"
    command = f"echo {{files}}; if [ -e {seen} ]; then {wait}; else touch {seen}; {first}; fi"
    _set_mutation(world, test_cmd="true", targeted_cmd=command)
    proc = build(works(ADD_CALC))
    helpers.wait_ready("targeted", "server")

    proc.send_signal(signal.SIGTERM)
    code, output = _finish(proc)

    _assert_ready_again(world, helpers, code, output, 143)
    folder = Path(
        output.split("The unfinished work is on the branch ")[1].split(" in ")[1].split("\n")[0]
    )
    assert (folder / "calc.py").read_text() == CALC  # not the mutant
    assert _git(folder, "status", "--porcelain") == ""


def test_time_limit_of_the_agent(world, helpers, build):
    """Ending the agent's processes counts as time of the agent, so the phases still add up."""
    toml = world.repo / "autoloop.toml"
    toml.write_text("impl_timeout = 2\n" + toml.read_text())
    code, output = _finish(build(works(helpers.command("agent", "deaf", "start:own-session"))))
    assert code == 0, output
    assert helpers.running() == []
    assert world.labels() == {"ready", "needs-human"}
    [row] = _history()
    assert row["phases"]["agent"] >= 2
    # Each of the 6 is rounded.
    assert abs(sum(row["phases"].values()) - row["duration_seconds"]) <= 3


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_signal_to_the_whole_group(world, helpers, build, signum):
    """As Ctrl-C in a terminal does. autoloop is the leader of a group that this test made."""
    proc = build(works(f"{_commit('fox.txt')} && {helpers.command('agent', 'start:own-session')}"))
    helpers.wait_ready("agent", "own-session")
    os.killpg(proc.pid, signum)
    code, output = _finish(proc)
    _assert_ready_again(world, helpers, code, output, CODES[signum])


def test_hangup_under_nohup_does_not_end_the_build(world, helpers, build):
    proc = build(
        works(f"{helpers.command('agent')} && {_commit('fox.txt')}"),
        works(result=APPROVED),
        how="nohup",
    )
    helpers.wait_ready("agent")
    proc.send_signal(signal.SIGHUP)
    helpers.stop()  # the agent goes on
    code, output = _finish(proc)
    assert code == 0, output
    assert world.labels() == {"in-review"}


def _add_slow_file(world, helpers) -> None:
    """When git writes slow.txt for the first time, it waits for the helper `checkout`."""
    (world.repo / ".gitattributes").write_text("slow.txt filter=slow\n")
    (world.repo / "slow.txt").write_text("slow\n")
    _git(world.repo, "add", ".")
    _git(world.repo, "commit", "-qm", "slow")
    _git(world.repo, "push", "-q")
    seen = shlex.quote(str(helpers.folder / "seen"))
    wait = f"cat; [ -e {seen} ] || {{ touch {seen}; {helpers.command('checkout')}; }}"
    _git(world.repo, "config", "filter.slow.smudge", wait)


@pytest.mark.parametrize("world", ["worktree"], indirect=True)
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_signal_while_git_makes_the_worktree(world, helpers, build, signum):
    """Regression: git was killed at once. The half-made worktree blocked the next build."""
    _add_slow_file(world, helpers)
    proc = build()
    helpers.wait_ready("checkout")

    proc.send_signal(signum)
    code, output = _finish(proc)

    assert code == CODES[signum], output
    assert helpers.running() == []
    assert world.labels() == {"ready"}
    assert len(_git(world.repo, "worktree", "list").splitlines()) == 1
    helpers.stop()
    code, output = world.run(*BUILD, args=("--issue", "1"))
    assert code == 0, output
    assert world.labels() == {"in-review"}


@pytest.mark.parametrize("world", ["off"], indirect=True)
@pytest.mark.parametrize("during", ["mutation check", "return to main"])
def test_signal_while_git_changes_a_checkout(world, helpers, build, during):
    """Regression: git was killed at once. Its lock file blocked the next build."""
    if during == "mutation check":
        _set_mutation(world, test_cmd="true")
        _git(world.repo, "commit", "-qam", "mutation")
    _add_slow_file(world, helpers)
    change = f"{ADD_CALC} && echo new > slow.txt && git commit -qam slow"
    proc = build(works(change) if during == "mutation check" else fails(change))
    helpers.wait_ready("checkout")

    proc.send_signal(signal.SIGTERM)
    code, output = _finish(proc)

    assert code == 143, output
    assert helpers.running() == []
    assert not (world.repo / ".git" / "index.lock").exists()
    assert world.labels() == {"ready"}
    code, output = world.run(works(change), works(result=APPROVED), args=("--issue", "1"))
    assert code == 0, output
    assert world.labels() == {"in-review"}


def test_signal_while_git_saves_the_edits(world, helpers, build):
    """Regression: git was killed at once. Its lock file blocked the next build of a checkout."""
    # git waits for this when it adds the file.
    _git(world.repo, "config", "filter.slow.clean", f"cat; {helpers.command('add')}")
    (world.repo / ".git" / "info" / "attributes").write_text("slow.txt filter=slow\n")
    proc = build(works("echo slow > slow.txt"))
    helpers.wait_ready("add")

    proc.send_signal(signal.SIGTERM)
    code, output = _finish(proc)

    assert code == 143, output
    assert helpers.running() == []
    assert list((world.repo / ".git").rglob("index.lock")) == []
    helpers.stop()
    code, output = world.run(*BUILD, args=("--issue", "1"))
    assert code == 0, output


def test_signal_after_a_failed_build_was_labeled(world, helpers, build, monkeypatch):
    """The issue isn't this run's any more, so the labels stay as they are."""
    monkeypatch.setenv("AUTOLOOP_MAX_RETRIES", "1")
    paused = helpers.pause_gh("before", "The code of this build is kept")
    proc = build(works(_commit("fox.txt")), works(result=REJECTED))
    helpers.wait_paused(paused)
    labels, edits = world.labels(), world.calls("issue", "edit")
    assert labels == {"ready", "needs-human"}
    proc.send_signal(signal.SIGTERM)
    code, output = _finish(proc)
    assert code == 143, output
    assert world.labels() == labels
    assert world.calls("issue", "edit") == edits


def test_terminal_was_closed(world, helpers, build):
    """The output can't be written any more. That must not keep the label from being changed."""
    reader, writer = os.pipe()
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    proc = build(works(helpers.command("agent")), stdout=writer, env=env)
    os.close(writer)
    helpers.wait_ready("agent")
    os.close(reader)
    proc.send_signal(signal.SIGHUP)
    assert proc.wait(timeout=LONG) == 129
    assert world.labels() == {"ready"}
    assert helpers.running() == []
    assert not (world.repo / ".autoloop.lock").exists()


def test_more_signals_do_not_stop_the_cleanup(world, helpers, build):
    paused = helpers.pause_gh("before", "--add-label ready")
    proc = build(works(helpers.command("agent")))
    helpers.wait_ready("agent")
    proc.send_signal(signal.SIGTERM)
    helpers.wait_paused(paused)
    for signum in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        os.killpg(proc.pid, signum)
    helpers.stop()  # the call goes on
    code, output = _finish(proc)
    assert code == 143
    assert world.labels() == {"ready"}, output


def test_github_hangs(world, helpers, build):
    helpers.pause_gh("before", "--add-label ready", once=False)
    proc = build(works(helpers.command("agent")))
    helpers.wait_ready("agent")
    start = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    code, output = _finish(proc)
    assert time.monotonic() - start < 30  # 10 seconds on a machine that isn't busy
    assert code == 143
    assert world.labels() == {"in-progress"}
    command = "gh issue edit 1 --repo acme-corp/widget --remove-label in-progress --add-label ready"
    assert f"When GitHub can be reached, run:\n  {command}\n" in output
    assert not (world.repo / ".autoloop.lock").exists()


# --- Around the pull request ---


def test_signal_during_the_push(world, helpers, build):
    hook = world.repo / ".git" / "hooks" / "pre-push"
    # The build also pushes the deletion of an old branch.
    hook.write_text(f"#!/bin/sh\ngrep -q '^(delete)' || {helpers.command('hook')}\n")
    hook.chmod(0o755)
    proc = build(*BUILD)
    helpers.wait_ready("hook")
    proc.send_signal(signal.SIGTERM)
    _assert_ready_again(world, helpers, *_finish(proc), 143)
    assert world.remote_branches() == ["main"]


def test_signal_between_the_push_and_the_pull_request(world, helpers, build):
    paused = helpers.pause_gh("before", "pr create")
    proc = build(*BUILD)
    helpers.wait_paused(paused)
    assert world.remote_branches() == [BRANCH.format(1), "main"]

    proc.send_signal(signal.SIGTERM)
    _assert_ready_again(world, helpers, *_finish(proc), 143)

    # The branch on the remote isn't in the way of the next build.
    code, output = world.run(*BUILD, args=("--issue", "1"))
    assert code == 0, output
    assert world.labels() == {"in-review"}


@pytest.mark.parametrize(
    ("when", "call"),
    [
        ("after", "pr create"),
        ("before", "--add-label in-review"),
        ("before", "mergedAt,closedAt,headRefName,files"),
    ],
    ids=["before-gh-answers", "before-the-label", "after-the-label"],
)
def test_signal_after_the_pull_request_was_created(world, helpers, build, when, call):
    toml = world.repo / "autoloop.toml"
    toml.write_text("auto_merge = true\n" + toml.read_text())  # so that a call follows
    paused = helpers.pause_gh(when, call)
    proc = build(*BUILD)
    helpers.wait_paused(paused)
    proc.send_signal(signal.SIGTERM)
    code, output = _finish(proc)
    assert code == 143, output
    assert world.labels() == {"in-review"}, output
    assert "The pull request of #1 is open" in output
    assert not (world.repo / ".autoloop.lock").exists()
    marks = subprocess.run(
        ["git", "config", "--get-regexp", "autoloopissue"], cwd=world.repo, capture_output=True
    )
    assert marks.stdout == b""


def test_signal_while_github_opens_the_pull_request_and_then_hangs(world, helpers, build):
    """Nobody knows whether there is a pull request, so the label stays."""
    paused = helpers.pause_gh("before", "pr create")
    helpers.pause_gh("before", "pr list", once=False)
    proc = build(*BUILD)
    helpers.wait_paused(paused)
    proc.send_signal(signal.SIGTERM)
    code, output = _finish(proc)
    assert code == 143
    assert world.labels() == {"in-progress"}
    command = "gh issue edit 1 --repo acme-corp/widget --remove-label in-progress --add-label ready"
    assert "didn't say whether it opened a pull request" in output
    assert f"\n  {command}\n" in output


def test_signal_during_auto_fix(world, helpers, build):
    """The agent then belongs to another autoloop command, which this one started."""
    proc = build(
        works(_commit("fox.txt")),
        works(result=REJECTED),
        works(helpers.command("reviewer", "start:own-session")),
        args=("--issue", "1", "--auto-fix"),
    )
    helpers.wait_ready("reviewer", "own-session")
    proc.send_signal(signal.SIGTERM)
    code, output = _finish(proc)
    assert code == 143, output
    assert helpers.running() == []
    assert world.labels() == {"in-review"}


# --- No build ---


@pytest.mark.parametrize("signum", CODES)
def test_signal_while_no_build_is_running(world, helpers, build, signum):
    paused = helpers.pause_gh("before", "issue list --repo acme-corp/widget --label ready")
    proc = build(args=())
    helpers.wait_paused(paused)
    proc.send_signal(signum)
    code, output = _finish(proc)
    assert code == CODES[signum], output
    assert world.calls("issue", "edit") == []
    assert world.labels() == {"ready"}
    assert not (world.repo / ".autoloop.lock").exists()


def test_release_lock_leaves_the_lock_of_another_run(tmp_path):
    lock = tmp_path / ".autoloop.lock"
    lock.write_text("1")
    release_lock(tmp_path)
    assert lock.read_text() == "1"


# --- The parts ---


def test_timeout_of_the_agent_ends_what_it_started(helpers, tmp_path, monkeypatch):
    """Regression: only `claude` itself was ended."""
    (tmp_path / "bin").mkdir()
    claude = tmp_path / "bin" / "claude"
    claude.write_text(f"#!/bin/sh\n{helpers.command('agent', 'start:own-session')}\n")
    claude.chmod(0o755)
    monkeypatch.setenv("PATH", f"{claude.parent}{os.pathsep}{os.environ['PATH']}")

    def time_out(proc, timeout, stop):
        helpers.wait_ready("agent", "own-session")
        raise subprocess.TimeoutExpired(proc.args, timeout)

    monkeypatch.setattr(shell, "_communicate", time_out)
    result = run_claude("prompt", "opus", 1)

    assert result.timed_out
    assert helpers.running() == []


def _row(parent, group, started=100):
    return shell._Process(parent, group, True, started)


@pytest.fixture()
def sent(monkeypatch):
    """The signals that would be sent. No real process gets one."""
    sent = []
    monkeypatch.setattr(os, "kill", lambda pid, signum: sent.append((pid, signum)))
    monkeypatch.setattr(os, "killpg", lambda pid, signum: sent.append((-pid, signum)))
    monkeypatch.setattr(shell.time, "sleep", lambda seconds: None)
    return sent


def _show(monkeypatch, *rounds):
    shown = iter(rounds)
    monkeypatch.setattr(shell, "_list_processes", lambda timeout: next(shown))


def test_only_descendants_get_a_signal(monkeypatch, sent):
    """Also not autoloop's own group, such as `tee` in `autoloop implement | tee log`."""
    own, others = os.getpid(), {1: _row(0, 1), 70: _row(1, 70)}
    others |= {own: _row(1, own), 71: _row(1, own), 72: _row(own, own)}
    tree = {80: _row(own, own), 81: _row(80, own), 82: _row(81, 82), 83: _row(1, 82)}
    _show(monkeypatch, others | tree, others)
    shell._end_tree(SimpleNamespace(pid=80, returncode=None), grace=60)
    assert sent == [(pid, signal.SIGTERM) for pid in tree]


def test_own_process_and_the_first_two_get_no_signal(monkeypatch, sent):
    """Whatever `ps` says."""
    own = os.getpid()
    tree = {80: _row(own, 80), 0: _row(80, 80), 1: _row(80, 80), own: _row(80, 80)}
    _show(monkeypatch, tree, {70: _row(2, 70)})
    shell._end_tree(SimpleNamespace(pid=80, returncode=None), grace=60)
    assert sent[0] == (80, signal.SIGTERM)
    assert not {0, 1, own} & {abs(pid) for pid, _ in sent}


def test_without_ps_the_own_group_gets_no_signal(monkeypatch, sent):
    killed = []
    monkeypatch.setattr(shell, "_list_processes", lambda timeout: {})
    monkeypatch.setattr(os, "getpgid", lambda pid: os.getpgrp())
    proc = SimpleNamespace(pid=80, returncode=None, kill=lambda: killed.append(80))
    shell._end_tree(proc, grace=60)
    assert sent == []
    assert killed == [80]


def test_reused_pid_gets_no_signal(monkeypatch, sent):
    root = _row(os.getpid(), 80)
    first = {80: root, 81: _row(80, 81), 82: _row(80, 82)}
    # 81 has ended, and its PID belongs to another process, which has a child. 82 is the same.
    second = {80: root, 81: _row(1, 81, 105), 90: _row(81, 81, 105), 82: _row(1, 82, 101)}
    _show(monkeypatch, first, second, {81: second[81], 90: second[90]})
    shell._end_tree(SimpleNamespace(pid=80, returncode=None), grace=0)
    assert [pid for pid, _ in sent] == [80, 81, 82, 80, 82]
    assert {signum for _, signum in sent} == {signal.SIGKILL}


def test_pid_of_a_command_that_had_ended_gets_no_signal(monkeypatch, sent):
    _show(monkeypatch, {80: _row(1, 80), 81: _row(80, 80)})
    shell._end_tree(SimpleNamespace(pid=80, returncode=0), grace=0)
    monkeypatch.setattr(shell, "_list_processes", lambda timeout: {})
    shell._end_tree(SimpleNamespace(pid=80, returncode=0), grace=0)
    assert sent == []


@pytest.mark.parametrize("own_session", [True, False])
def test_without_ps_at_least_the_command_ends(helpers, monkeypatch, own_session):
    def interrupted(proc, timeout, stop):
        helpers.wait_ready("agent")
        raise Interrupted(signal.SIGTERM)

    monkeypatch.setattr(shell, "_communicate", interrupted)
    monkeypatch.setattr(shell, "_list_processes", lambda timeout: {})
    with pytest.raises(Interrupted):
        shell.run_command(shlex.split(helpers.command("agent")), own_session=own_session)
    assert helpers.running() == []


def test_signal_while_a_process_starts(helpers, monkeypatch):
    """The process is ended too, although `Popen` hadn't returned yet."""
    start = subprocess.Popen

    def interrupted_start(*args, **kwargs):
        monkeypatch.setattr(subprocess, "Popen", start)
        proc = start(*args, **kwargs)
        helpers.wait_ready("agent")
        interrupt._on_signal(signal.SIGTERM, None)
        return proc

    monkeypatch.setattr(interrupt, "_first_signal_at", None)
    monkeypatch.setattr(subprocess, "Popen", interrupted_start)
    with pytest.raises(Interrupted):
        shell.run_command(shlex.split(helpers.command("agent")))
    assert helpers.running() == []


def test_agent_gets_sigterm_first(helpers, monkeypatch):
    """So that git, for example, can remove its lock files."""

    def interrupted(proc, timeout, stop):
        helpers.wait_ready("agent")
        raise Interrupted(signal.SIGTERM)

    monkeypatch.setattr(shell, "_communicate", interrupted)
    monkeypatch.setattr(shell, "_GRACE_SECONDS", LONG)
    with pytest.raises(Interrupted):
        shell.run_command(shlex.split(helpers.command("agent", "polite")))
    assert (helpers.folder / "agent.asked").exists()
    assert helpers.running() == []


def test_list_processes_has_this_one(monkeypatch):
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    row = shell._list_processes(LONG)[os.getpid()]
    assert (row.parent, row.group, row.is_running) == (os.getppid(), os.getpgrp(), True)
    assert 0 <= time.time() - row.started < 24 * 3600


def test_held_signal_is_raised_after_the_step(monkeypatch):
    monkeypatch.setattr(interrupt, "_first_signal_at", None)
    steps = []
    with pytest.raises(Interrupted) as stopped, signals_held():
        interrupt._on_signal(signal.SIGHUP, None)
        interrupt._on_signal(signal.SIGTERM, None)
        steps.append("done")
    assert steps == ["done"]
    assert stopped.value.code == 129
    interrupt._on_signal(signal.SIGTERM, None)  # the cleanup goes on
    monkeypatch.setattr(interrupt, "_first_signal_at", time.monotonic() - 11)
    with pytest.raises(Interrupted):
        interrupt._on_signal(signal.SIGTERM, None)


def test_handlers_are_put_back():
    before = {signum: signal.getsignal(signum) for signum in CODES}
    with exit_on_signals(), exit_on_signals():
        for signum, handler in before.items():
            is_ignored = handler == signal.SIG_IGN
            assert (signal.getsignal(signum) == interrupt._on_signal) != is_ignored
    assert {signum: signal.getsignal(signum) for signum in CODES} == before

"""`run`, `fix-pr`, `--auto-fix` and the attack review for a project on GitLab (#812).

Whole commands in real git repos. `glab` and `claude` are stand-ins, see data/gitlab.
"""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from autoloop import attack, gitlab, implement_issue
from autoloop.config import AutoLoopConfig, RepoContext, SystemicError, load_config
from autoloop.run_loop import _Run, read_last_end
from tests.test_attack import answer, finding
from tests.test_gitlab import (
    BRANCH,
    CLOSED,
    NO_NETWORK,
    PROJECT,
    REPO,
    RESET,
    _autoloop,
    _fail_pipeline,
    _git,
    _lacks,
    _notes,
    _write_toml,
    check_words,
    repo,
    server,
)

__all__ = ["repo", "server"]

# The real command, with shorter times.
RUN = f"""{RESET}
from autoloop import cli, run_loop
run_loop.LOOK_AGAIN_SECONDS, run_loop.STOP_POLL_SECONDS = 0.2, 0.05
run_loop.RETRY_SECONDS = (1, 1, 1)
cli.main()
"""
FOX = "autoloop/4-fix-close-fox"


@pytest.fixture(autouse=True)
def installed(server, monkeypatch) -> None:
    """`--auto-fix` starts `autoloop` by its name."""
    folder = Path(sys.executable).parent
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(server.folder), str(folder), os.environ["PATH"]])
    )


@pytest.fixture()
def start(repo):
    """Start `autoloop run` in a session of its own, as a terminal does."""
    started = []

    def run(*args: str) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-P", "-c", RUN, "run", *args],
            cwd=repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        started.append(proc)
        return proc

    yield run
    for proc in started:
        proc.kill()
        with proc:
            pass


def _end(proc: subprocess.Popen, repo: Path) -> tuple[int, str, str]:
    """Return the exit code, the reason, and the output."""
    out, _ = proc.communicate(timeout=120)
    check_words(out)
    return proc.returncode, read_last_end(RepoContext(repo))["reason"], out


def _commit(server, clone: str, branch: str, **files: str) -> None:
    """Commit files to a branch, in somebody else's clone."""
    folder = server.folder / clone
    if not folder.exists():
        _git(server.folder, "clone", "-q", "origin.git", clone)
    _git(folder, "fetch", "-q")
    _git(folder, "checkout", "-q", "-B", branch, f"origin/{branch}")
    for name, text in files.items():
        (folder / f"{name}.txt").write_text(text, encoding="utf-8")
        _git(folder, "add", f"{name}.txt")
        _git(folder, "commit", "-q", "-m", f"feat: {name}")


def _push(server, clone: str) -> None:
    _git(server.folder / clone, "push", "-q")


def _merge(server, number: int) -> None:
    """Merge a merge request on GitLab, which then closes the issue in its description."""
    branch = server.state["merge_requests"][str(number)]["source_branch"]
    _commit(server, "merges", "trunk")
    _git(server.folder / "merges", "merge", "-q", "--no-ff", "-m", "merge", f"origin/{branch}")
    _push(server, "merges")
    event = {"id": 1, "created_at": "2026-12-31T18:10:00.000Z", "state": "closed"}

    def close(state):
        mr = state["merge_requests"][str(number)]
        mr.update(state="merged", merged_at="2026-12-31T18:09:00.000Z")
        issue = mr["description"].partition("\n")[0].removeprefix("Closes #")
        source = {"source_merge_request_id": mr["id"], "source_commit": None}
        state["issues"][issue].update(state="closed", resource_state_events=[event | source])

    server.change(close)


def _wait_label(server, issue: int, label: str) -> None:
    server.wait_for(lambda: server.state["issues"][str(issue)]["labels"] == [label])


def _wait_looks(server, count: int = 3) -> None:
    """Wait until the loop has asked for the open merge requests again and again."""

    def looks() -> int:
        return sum(
            f"{PROJECT}/merge_requests?state=opened&per" in call[1] for call in server.asked()
        )

    before = looks()
    server.wait_for(lambda: looks() >= before + count)


def _depend(server, issue: int, on: int) -> None:
    server.change(lambda state: state["issues"][str(issue)].update(description=f"Depends on #{on}"))


# --- run ---


@pytest.mark.parametrize("args", [(), ("--max-parallel", "2")])
def test_run_builds_the_next_issue_after_the_merge(server, repo, start, args):
    _depend(server, 4, on=2)
    proc = start(*args)
    _wait_label(server, 2, "in-review")
    _wait_looks(server)
    assert len(server.claude()) == 2  # nothing is paid for while it waits
    assert server.state["issues"]["4"]["labels"] == ["ready"]

    _merge(server, 3)
    _wait_label(server, 4, "in-review")
    # From the default branch with the merge.
    assert "fox2.txt" in _git(server.folder / "origin.git", "ls-tree", "--name-only", FOX)
    _wait_looks(server)
    _merge(server, 4)
    code, reason, out = _end(proc, repo)
    assert (code, reason) == (0, "nothing left"), out
    assert "Waiting for merge request !3 for issue #2; #4, which depends on #2." in out


def test_run_does_not_build_on_an_issue_that_was_closed_by_hand(server, repo, start):
    _depend(server, 4, on=3)
    _depend(server, 2, on=3)
    server.change(lambda state: state["issues"]["3"].update(resource_state_events=[CLOSED]))
    code, reason, _ = _end(start(), repo)
    assert code == 0
    assert "#4 depends on #3, which is closed, but not by a merge" in reason
    assert server.claude() == []
    result = _autoloop(repo, "implement")
    assert result.stderr.count("Dependency #3 is closed, but not by a merge") == 1


def test_stop_and_a_second_run(server, repo, start):
    proc = start()
    _wait_label(server, 4, "in-review")
    _wait_looks(server)
    assert start().wait(timeout=60) == 1
    assert "`autoloop run` ends" in _autoloop(repo, "run", "--stop").stdout
    code, reason, _ = _end(proc, repo)
    assert code == 0 and reason.startswith("stopped by you at")


def test_first_ctrl_c_lets_the_build_finish(server, repo, start):
    (server.folder / "hang").touch()
    proc = start()
    server.wait_for((server.folder / "hanging").exists)
    os.killpg(proc.pid, signal.SIGINT)
    time.sleep(0.5)
    (server.folder / "hang").unlink()
    code, reason, _ = _end(proc, repo)
    assert code == 0 and reason.startswith("stopped by you at")
    labels = [server.state["issues"][number]["labels"] for number in "24"]
    assert labels == [["in-review"], ["ready"]]


def test_kill_during_a_build(server, repo, start):
    (server.folder / "hang").touch()
    proc = start()
    server.wait_for((server.folder / "hanging").exists)
    proc.terminate()
    code, reason, out = _end(proc, repo)
    assert (code, reason) == (143, "stopped at once by SIGTERM"), out
    assert server.state["issues"]["2"]["labels"] == ["ready"]


def test_run_goes_on_after_an_outage(server, repo, start):
    server.change(lambda state: state.update(always=["", NO_NETWORK, 1]))
    proc = start()
    server.wait_for(server.asked)
    server.change(lambda state: state.pop("always"))
    _wait_label(server, 4, "in-review")
    for number in (3, 4):
        _merge(server, number)
    code, reason, out = _end(proc, repo)
    assert (code, reason) == (0, "nothing left")
    assert "GitLab can't be reached" in out and "Trying again in" in out


def test_run_ends_if_the_login_does_not_come_back(server, repo, start):
    _depend(server, 4, on=2)
    proc = start()
    _wait_label(server, 2, "in-review")
    (server.folder / "expired").touch()
    code, reason, _ = _end(proc, repo)
    assert code == 1 and "401 Unauthorized" in reason
    assert len(server.claude()) == 2


def test_run_leaves_an_issue_alone_that_turns_confidential(server, repo, start):
    (server.folder / "turn-confidential").touch()
    proc = start()
    server.wait_for(lambda: server.state["issues"]["2"].get("confidential"))
    (server.folder / "turn-confidential").unlink()
    _wait_label(server, 4, "in-review")
    assert server.state["issues"]["2"]["labels"] == ["ready"]
    _merge(server, 3)
    code, reason, out = _end(proc, repo)
    assert (code, reason) == (0, "nothing left"), out
    assert "Issue #2 is confidential" in out


@pytest.fixture()
def building(server, start) -> subprocess.Popen:
    """A run, in which the agent works on issue 2 as long as the file `hang` is there."""
    (server.folder / "hang").touch()
    proc = start()
    server.wait_for((server.folder / "hanging").exists)
    return proc


def test_label_of_an_issue_that_turned_confidential_is_tried_again(server, building):
    call = f"PUT {PROJECT}/issues/2"
    server.fail(call, "Oh\n", "glab: HTTP 500\n")
    server.change(lambda state: state["issues"]["2"].update(confidential=True))
    before = len(server.asked("PUT"))
    (server.folder / "hang").unlink()
    server.wait_for(lambda: sum("issues/2" in c[1] for c in server.asked("PUT")[before:]) >= 2)
    assert server.state["issues"]["2"]["labels"] == ["in-progress"]
    server.change(lambda state: state["answers"].pop(call))
    _wait_label(server, 2, "ready")
    _wait_label(server, 4, "in-review")


def test_run_goes_on_if_an_issue_is_deleted_during_its_build(server, repo, building):
    server.change(lambda state: state["issues"].pop("2"))
    (server.folder / "hang").unlink()
    _wait_label(server, 4, "in-review")
    _merge(server, 3)
    code, reason, out = _end(building, repo)
    assert (code, reason) == (0, "nothing left"), out
    assert "#2 doesn't exist any more" in out


GONE = ['{"message":"404 Not found"}', "glab: HTTP 404\n", 1]


@pytest.mark.parametrize(
    "answers",
    [
        {f"GET {PROJECT}/issues/2": ["", NO_NETWORK, 1]},
        {f"GET {PROJECT}/issues/2": ["Oh\n", "glab: HTTP 500\n", 1]},
        {f"GET {PROJECT}/issues/2": [_lacks("Work Item: Read"), "glab: HTTP 403\n", 1]},
        {f"GET {PROJECT}/issues/2": GONE, f"GET {PROJECT}": GONE},
        {
            f"GET {PROJECT}/issues/2": GONE,
            f"PUT {PROJECT}/issues/0": [_lacks("Work Item: Update"), "glab: HTTP 403\n", 1],
        },
    ],
    ids=["no network", "500", "403", "no project", "no permission"],
)
def test_only_a_deleted_issue_is_given_up(server, repo, monkeypatch, answers):
    """Everything else can be different the next time."""
    gitlab.replace_gh()
    cfg = AutoLoopConfig(repo=REPO, forge="gitlab")
    monkeypatch.setattr(implement_issue, "cfg", cfg)
    server.change(lambda state: state["issues"]["2"].update(labels=["in-progress"]))
    server.change(lambda state: state["answers"].update(answers))
    this = _Run(RepoContext(repo), cfg, {})
    this.unsettled = {2}
    with pytest.raises(SystemicError):
        this.settle()
    assert this.unsettled == {2}
    server.change(lambda state: [state["answers"].pop(call) for call in answers])
    this.settle()
    assert this.unsettled == set()
    assert server.state["issues"]["2"]["labels"] == ["ready"]


def test_run_checks_the_push_before_it_pays_for_an_agent(server, repo, start):
    _git(repo, "remote", "set-url", "--push", "origin", str(repo / "nowhere"))
    code, reason, _ = _end(start(), repo)
    assert code == 1 and "`git push` doesn't work" in reason
    assert server.claude() == [] and server.asked("PUT") != []  # only the harmless questions
    assert server.state["issues"]["2"]["labels"] == ["ready"]


# --- fix-pr ---


@pytest.fixture()
def built(server, repo) -> Path:
    """Issue 2 is built, and has the merge request !3."""
    assert _autoloop(repo, "implement", "--issue", "2").returncode == 0
    return repo


def _head(server, branch: str = BRANCH) -> str:
    return _git(server.folder / "origin.git", "rev-parse", branch).strip()


def _log(server, branch: str = BRANCH) -> list[str]:
    log = _git(server.folder / "origin.git", "log", "--format=%s", f"trunk..{branch}")
    return log.splitlines()


def _fix_comment(server, number: int = 3) -> str:
    return server.state["notes"][f"merge_requests/{number}"][-1]["body"]


def test_fix_pr_rebases_several_commits_with_conflicts(server, built):
    _commit(server, "other", BRANCH, hen="hen of the branch\n", owl="owl of the branch\n")
    _push(server, "other")
    _commit(server, "merges", "trunk", hen="hen of trunk\n", owl="owl of trunk\n")
    _push(server, "merges")
    conflict = {"detailed_merge_status": "conflict", "has_conflicts": True}
    server.change(lambda state: state["merge_requests"]["3"].update(conflict))

    result = _autoloop(built, "fix-pr", "3")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _log(server) == ["feat: owl", "feat: hen", "feat: fox"]
    origin = server.folder / "origin.git"
    assert _git(origin, "show", f"{BRANCH}:hen.txt") == "hen of trunk\nhen of the branch\n"
    assert _git(origin, "merge-base", "trunk", BRANCH) == _git(origin, "rev-parse", "trunk")
    assert "resolved merge conflicts and rebased on main" in _fix_comment(server)
    again = _autoloop(built, "fix-pr", "3")
    assert "Nothing to fix" in again.stdout


def _fail_test_job(server, *jobs: dict) -> None:
    def fail(state):
        _fail_pipeline(state, *jobs, number=3, sha=head)
        state["traces"] = {"1": "FAILED test_fox.py: the fox is blue\n"}

    head = _head(server)
    server.change(fail)


TEST_JOB = {"name": "test"}


@pytest.mark.parametrize("can_read_log", [True, False])
def test_failed_pipeline_is_shown_to_the_agent(server, built, can_read_log):
    """The same checks pass on this machine."""
    _fail_test_job(server, TEST_JOB)
    if not can_read_log:
        server.fail(f"GET {PROJECT}/jobs/1/trace", "no\n", "glab: HTTP 403\n")
    (server.folder / "fix").write_text('{"approved": true}', encoding="utf-8")

    result = _autoloop(built, "fix-pr", "3")

    assert result.returncode == 0, result.stdout + result.stderr
    prompt = server.claude()[-1]["args"][-1]
    assert "Job `test` failed." in prompt
    assert ("the fox is blue" in prompt) is can_read_log
    assert _log(server) == ["fix: address it", "feat: fox"]


@pytest.mark.parametrize("jobs", [(), (TEST_JOB,)])
def test_failed_pipeline_and_nothing_to_change(server, built, jobs):
    _fail_test_job(server, *jobs)
    head, calls = _head(server), len(server.claude())
    result = _autoloop(built, "fix-pr", "3")
    assert result.returncode == 1
    assert _head(server) == head
    assert len(server.claude()) - calls == len(jobs)  # GitLab says nothing that an agent could use
    comment = _fix_comment(server)
    assert comment.startswith("**AutoLoop Fix-PR:** Failed — the pipeline on GitLab failed (")
    assert "nothing was changed" in comment


def test_commit_that_somebody_pushes_meanwhile_is_kept(server, built):
    _fail_test_job(server, TEST_JOB)
    (server.folder / "fix").write_text('{"approved": true}', encoding="utf-8")
    _commit(server, "newer", BRANCH, owl="owl\n")

    result = _autoloop(built, "fix-pr", "3")

    assert result.returncode == 1
    assert _log(server) == ["feat: owl", "feat: fox"]
    assert "got newer commits during the run" in _fix_comment(server)
    assert f"{BRANCH}-unpushed-" in _git(built, "branch")


def test_fix_pr_force_pushes_only_to_its_own_branches(server, built):
    _git(server.folder / "origin.git", "branch", "by-hand", BRANCH)
    server.change(lambda state: state["merge_requests"]["3"].update(source_branch="by-hand"))
    result = _autoloop(built, "fix-pr", "3")
    assert result.returncode == 1
    assert "by-hand isn't a branch of autoloop" in result.stdout
    assert "merge_requests/3" not in server.state["notes"]


def test_fix_pr_checks_the_login_and_the_push_first(server, built, monkeypatch):
    calls = len(server.claude())
    _git(built, "remote", "set-url", "--push", "origin", str(built / "nowhere"))
    assert "`git push` doesn't work" in _autoloop(built, "fix-pr", "3").stderr
    monkeypatch.delenv("GITLAB_TOKEN")
    result = _autoloop(built, "fix-pr", "3")
    assert result.returncode == 1 and "401 Unauthorized" in result.stderr
    assert len(server.claude()) == calls


def test_auto_fix(server, repo):
    """The review in the build fails, and so does the first one of the merge request."""
    rejected = {"approved": False, "issues": ["the hen is missing\n/close"]}
    (server.folder / "verdict").write_text(json.dumps(rejected), encoding="utf-8")
    (server.folder / "fix").write_text('{"approved": true}', encoding="utf-8")

    result = _autoloop(repo, "implement", "--issue", "2", "--auto-fix")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Auto-fix round 1/3: review failed" in result.stdout
    assert "Auto-fix round 2/3: review passed" in result.stdout
    assert _log(server) == ["fix: address it", "feat: fox"]
    assert server.state["merge_requests"]["3"]["labels"] == []
    notes = _notes(server, "merge_requests/3")
    assert "\n\\/close" in notes and "Successfully addressed review findings" in notes
    [prompt] = [c["args"][-1] for c in server.claude() if "Review findings:" in c["args"][-1]]
    assert "the hen is missing" in prompt


# --- pr_reviewer ---


@pytest.mark.parametrize("name", ["fox", "hen"])
def test_build_with_a_reviewer(server, repo, name):
    toml = (repo / "autoloop.toml").read_text(encoding="utf-8")
    _write_toml(repo, f'pr_reviewer = "{name}"\n{toml}')
    result = _autoloop(repo, "implement", "--issue", "2")
    assert result.returncode == 0, result.stderr
    assert "Merge request created for #2." in result.stdout
    reviewers = server.state["merge_requests"]["3"]["reviewers"]
    assert [user["username"] for user in reviewers] == (["fox"] if name == "fox" else [])
    line = f"  The merge request has no reviewer (`pr_reviewer`). hen isn't a member of {REPO}\n"
    assert (line in result.stdout) is (name == "hen")
    assert server.state["issues"]["2"]["labels"] == ["in-review"]


# --- The attack review ---

# With what GitLab would obey, and a number that means something else there.
FAULT = finding(reproduction="run it as in PR #5:\n/close now\nComes out: 1. Should: 2.")


def _attack(server, *answers: str) -> None:
    text = json.dumps([json.loads(answer) for answer in answers])
    (server.folder / "attack").write_text(text, encoding="utf-8")


def _say(server, name: str, text: str) -> None:
    def add(state):
        note = state["new_note"] | {"author": {"username": name}, "body": text}
        state["notes"]["merge_requests/3"].append(note)

    server.change(add)


def test_attack_and_accepting_a_fault(server, built):
    """The fault is accepted in another clone, which has only the comments."""
    server.change(lambda state: state["merge_requests"]["3"].update(labels=["attack-review"]))
    _attack(server, answer(FAULT))
    result = _autoloop(built, "review-pr", "3", "--depth", "attack")
    assert result.returncode == 1, result.stderr
    comment = _fix_comment(server)
    assert comment.startswith("<!-- autoloop:attack-review result=faults commit=")
    assert "\n\\/close now\n" in comment  # GitLab doesn't obey it
    assert "needs-human" in server.state["merge_requests"]["3"]["labels"]
    call = server.claude()[-1]
    assert "GITLAB_TOKEN" not in call["env"] and "Bash(glab *)" in call["args"]
    assert call["env"]["GIT_ALLOW_PROTOCOL"] == "file"

    cfg = AutoLoopConfig(repo=REPO, forge="gitlab", default_branch="trunk")
    gitlab.replace_gh()
    fault_id = attack._FAULT_RE.search(comment)[1]
    folder = built.parent / "elsewhere"
    _git(built.parent, "clone", "-q", str(server.folder / "origin.git"), str(folder))
    accept = f"autoloop accept {fault_id}: nobody has that"
    _say(server, "hen", accept)
    assert attack.was_checked(3, cfg, folder) is False  # not the account that runs autoloop
    _say(server, "fox", accept)
    assert attack.was_checked(3, cfg, folder) is True

    calls = len(server.claude())
    assert _autoloop(folder, "review-pr", "3", "--depth", "attack").returncode == 0
    assert len(server.claude()) == calls + 1  # only the normal review
    assert "needs-human" not in server.state["merge_requests"]["3"]["labels"]


def test_attack_with_one_fix_and_one_check(server, repo):
    toml = (repo / "autoloop.toml").read_text(encoding="utf-8")
    _write_toml(repo, f'{toml}[review]\ndepth = "attack"\n')
    server.change(lambda state: state["issues"]["2"].update(labels=["ready", "attack-review"]))
    gone = {"number": 1, "still_fails": False, "result": "ran it"}
    _attack(server, answer(FAULT), answer(reproductions=[gone]))
    (server.folder / "fix").write_text('{"approved": true}', encoding="utf-8")

    result = _autoloop(repo, "implement", "--issue", "2", "--auto-fix")

    assert result.returncode == 0, result.stderr
    assert "Attack review: faults, then passed" in result.stdout, result.stdout
    assert _log(server) == ["fix: address it", "feat: fox"]
    assert server.state["merge_requests"]["3"]["labels"] == []


def _hide_account(server) -> None:
    server.fail("GET user", _lacks("User: Read"), "glab: HTTP 403\n")


@pytest.mark.parametrize(
    "command", ["review-pr 3 --depth attack", "review-pr 3", "implement", "run"]
)
def test_attack_without_the_permission_for_the_account_is_not_paid_for(server, built, command):
    """AutoLoop knows by its account which results and accepted faults are its own."""
    if "--depth" not in command:
        toml = (built / "autoloop.toml").read_text(encoding="utf-8")
        _write_toml(built, f'{toml}[review]\ndepth = "attack"\n')
    _hide_account(server)
    before, calls = server.state, len(server.claude())
    if command == "run":
        with pytest.raises(SystemicError, match="The token lacks User: Read. Create one"):
            gitlab.replace_gh()
            _Run(RepoContext(built), load_config(built / "autoloop.toml"), {}).build(set(), False)
    else:
        result = _autoloop(built, *command.split())
        assert result.returncode == 1
        assert "Run stopped: The token lacks User: Read. Create one" in result.stderr
        assert gitlab.GUIDE in result.stderr
    assert len(server.claude()) == calls
    for kind in ("issues", "merge_requests", "notes"):
        assert server.state[kind] == before[kind]


def test_review_without_an_attack_needs_no_account(server, built):
    _hide_account(server)
    assert _autoloop(built, "review-pr", "3").returncode == 0


def test_attack_stops_if_the_account_is_not_known_any_more(server, built):
    _hide_account(server)
    gitlab.replace_gh()
    cfg = AutoLoopConfig(repo=REPO, forge="gitlab", default_branch="trunk")
    with pytest.raises(SystemicError, match="needs the permission User: Read"):
        attack.attack_pr(3, cfg, built, RepoContext(built), [], must_attack=True)
    assert attack.was_checked(3, cfg, built) is False

"""The default branch's tests run under the mutation settings before the first build (#734).

Real git repos with a local bare remote, and real test runs. gh, the agent and its reviewer are
fakes.
"""

import json
import os
import re
import shlex
import subprocess
import sys

import pytest

from autoloop import implement_issue
from autoloop.implement_issue import (
    _default_branch_pass_file,
    check_default_branch,
    describe_default_branch_pass,
    has_default_branch_passed,
    has_issue_to_build,
    print_unmutated_output,
)
from tests.test_failed_builds import ISSUE, _git, world

__all__ = ["world"]

COMMAND = f"{shlex.quote(sys.executable)} tests/check.py"

# Logs each run under the mutation settings, then does what BEHAVIOR says.
CHECK = """\
import os, sys, time
if os.environ.get("PYTHONPYCACHEPREFIX") and os.environ["PYTHONDONTWRITEBYTECODE"] == "1":
    with open(os.environ["FOX_LOG"], "a") as log:
        print(os.getcwd(), file=log)
    with open(os.environ["FOX_LOG"]) as log:
        run = len(log.readlines())
    BEHAVIOR
"""
FAIL = 'sys.exit("FAILED tests/check.py::test_fox")'
BEHAVIORS = {
    "pass": "pass",
    "fail": FAIL,
    "fail-once": f"if run == 1: {FAIL}",
    "slow": "time.sleep(60)",
    "hungry": "x = b'x' * (300 << 20); time.sleep(60)",
    "fail-then-slow": f"if run == 1: {FAIL}\n    time.sleep(60)",
}


class Checked:
    """A `world` whose default branch has a test script, and whose GitHub has issues."""

    def __init__(self, world, tmp_path, monkeypatch):
        self.world, self.ctx, self.cfg, self.repo = world, world.ctx, world.cfg, world.repo
        self.log = tmp_path / "runs.log"
        monkeypatch.setenv("FOX_LOG", str(self.log))
        self.upstream = tmp_path / "upstream"
        _git(tmp_path, "clone", "-q", str(world.origin), str(self.upstream))
        self.cfg.verify_cmd = COMMAND
        self.cfg.test_pattern = "tests/*"
        self.cfg.mutation_mode = "changed-lines"
        self.cfg.mutation_threshold = 50
        self.issues = {"ready": [ISSUE], "blocked": [], "in-review": [{"number": 60}]}
        self.built: list[int] = []

    @property
    def runs(self) -> list[str]:
        """The folder of each run under the mutation settings."""
        return self.log.read_text().splitlines() if self.log.exists() else []

    def push(self, behavior: str) -> str:
        """Push a commit to the default branch, as somebody else would. Returns its ID."""
        path = self.upstream / "tests" / "check.py"
        path.parent.mkdir(exist_ok=True)
        path.write_text(CHECK.replace("BEHAVIOR", BEHAVIORS[behavior]))
        _git(self.upstream, "add", "-A")
        _git(self.upstream, "commit", "-q", "--allow-empty", "-m", f"tests: {behavior}")
        _git(self.upstream, "push", "-q", "origin", "main")
        return _git(self.upstream, "rev-parse", "HEAD")

    def gh(self, cmd):
        if cmd[:3] == ["gh", "issue", "list"]:
            self.world.gh_calls.append(cmd)
            found = json.dumps(self.issues[cmd[cmd.index("--label") + 1]])
            return subprocess.CompletedProcess(cmd, 0, found, "")
        if cmd[:3] == ["gh", "issue", "view"] and "number,title,body,labels" in cmd:
            self.world.gh_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(ISSUE), "")
        return type(self.world).gh(self.world, cmd)

    def changes(self) -> list[list[str]]:
        """The commands that changed or commented on something on GitHub."""
        return [c for c in self.world.gh_calls if c[2] not in ("list", "view")]

    def worktrees(self) -> int:
        """The number of worktrees besides the main checkout."""
        return _git(self.repo, "worktree", "list", "--porcelain").count("worktree ") - 1

    def run_batch(self, **kwargs) -> None:
        implement_issue.main(self.ctx, **kwargs)


@pytest.fixture()
def real_builds(world, tmp_path, monkeypatch):
    checked = Checked(world, tmp_path, monkeypatch)
    world.gh = checked.gh
    # rmtree deletes by bare name, which conftest's WriteGuard takes as relative to the cwd.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(implement_issue, "detect_active_claude_session", lambda *a: False)
    monkeypatch.setattr(implement_issue, "_refresh_review_queue_safely", lambda: None)
    monkeypatch.setattr(implement_issue, "open_pr_block_reason", lambda number: None)
    return checked


@pytest.fixture()
def checked(real_builds, monkeypatch):
    """Like `real_builds`, but a build only records its issue number."""
    monkeypatch.setattr(
        implement_issue,
        "implement_single_issue",
        lambda issue, **kw: real_builds.built.append(issue["number"]) or True,
    )
    return real_builds


worktree_only = pytest.mark.parametrize("world", ["worktree"], indirect=True)
off_only = pytest.mark.parametrize("world", ["off"], indirect=True)


@pytest.mark.parametrize("issue", [None, 42])
def test_failure_gives_a_warning_and_the_run_goes_on(checked, capsys, issue):
    commit = checked.push("fail")

    checked.run_batch(issue=issue)

    assert checked.built == [42]
    assert len(checked.runs) == 2
    assert checked.worktrees() == 0
    out = capsys.readouterr().out
    assert "tests/check.py::test_fox" in out
    assert f"Warning: the tests fail on main ({commit[:7]}), before any change." in out
    assert f'PYTHONDONTWRITEBYTECODE=1 PYTHONPYCACHEPREFIX="$(mktemp -d)" {COMMAND}' in out
    assert not (checked.repo / ".autoloop.lock").exists()


@off_only
def test_files_that_the_tests_change_are_not_taken_for_a_persons_edits(checked, capsys):
    checked.push("pass")
    checked.cfg.verify_cmd = f"echo changed >> README.md; {COMMAND}"
    (checked.repo / "README.md").write_text("a person's edit\n")

    checked.run_batch()

    assert checked.built == [42]
    person, tests = [x for x in capsys.readouterr().out.splitlines() if "are in stash" in x]
    assert "The uncommitted edits in this checkout" in person and "The tests changed" in tests
    stashes = _git(checked.repo, "stash", "list", "--format=%gs").splitlines()
    assert ["the tests changed" in name for name in stashes] == [True, False]
    assert _git(checked.repo, "show", "stash@{1}:README.md") == "a person's edit"
    assert _git(checked.repo, "status", "--porcelain", "-uno") == ""
    # The pass is remembered, so nothing piles up while the default branch stays the same.
    checked.run_batch()
    assert len(_git(checked.repo, "stash", "list").splitlines()) == 2


@off_only
def test_edits_that_cannot_be_saved_stop_the_run_with_a_message(checked, capsys):
    checked.push("pass")
    (checked.repo / "README.md").unlink()
    (checked.repo / "README.md").mkdir()
    (checked.repo / "README.md" / "mine.txt").write_text("mine\n")
    with pytest.raises(SystemExit):
        checked.run_batch()
    assert "git stash would delete README.md/mine.txt" in capsys.readouterr().out
    assert (checked.repo / "README.md" / "mine.txt").exists()
    assert checked.built == [] and checked.changes() == []


def test_failure_is_not_remembered(checked):
    checked.push("fail")
    for expected_runs in (2, 4):
        checked.run_batch()
        assert len(checked.runs) == expected_runs


@pytest.mark.parametrize(
    ("command", "output"),
    [
        # The text depends on the shell: dash on Linux, bash on macOS.
        (".venv/bin/python tests/check.py", "not found|No such file or directory"),
        (f'"{sys.executable}" -m pytest -q tests', "no tests ran"),
    ],
    ids=["ignored-folder-missing", "no-tests-yet"],
)
@worktree_only
def test_healthy_default_branch_that_cannot_pass_is_still_built(checked, capsys, command, output):
    checked.push("pass")
    checked.cfg.verify_cmd = command

    checked.run_batch()

    assert checked.built == [42]
    out = capsys.readouterr().out
    assert re.search(output, out)
    assert "Warning: the tests fail on main" in out


def test_flaky_test_does_not_stop_the_run(checked):
    commit = checked.push("fail-once")
    checked.run_batch()
    assert checked.built == [42]
    assert len(checked.runs) == 2
    assert has_default_branch_passed(commit, checked.ctx)


@pytest.mark.parametrize(
    ("behavior", "limits", "reason", "runs"),
    [
        ("slow", {"mutation_timeout": 2}, "don't finish within 2 seconds (`mutation.timeout`)", 1),
        ("slow", {"test_timeout": 2}, "don't finish within 2 seconds (`test_timeout`)", 1),
        ("hungry", {"mutation_memory_limit": 100}, "use more than 100 MB", 1),
        ("fail-then-slow", {"mutation_timeout": 2}, "don't finish within 2 seconds", 2),
    ],
    ids=["mutation-timeout", "test-timeout", "memory", "timeout-of-second-run"],
)
@worktree_only
def test_a_limit_gives_only_a_warning(checked, capsys, behavior, limits, reason, runs):
    commit = checked.push(behavior)
    if "mutation_memory_limit" not in limits:
        limits = {"test_timeout": 1, "mutation_timeout": 1} | limits  # the larger one counts
    for name, value in limits.items():
        setattr(checked.cfg, name, value)

    checked.run_batch()

    assert checked.built == [42]
    assert len(checked.runs) == runs
    out = capsys.readouterr().out
    assert "Warning: could not check the default branch: the unmutated tests" in out
    assert reason in out
    assert not has_default_branch_passed(commit, checked.ctx)
    assert checked.worktrees() == 0


def test_pass_is_remembered_for_the_same_commit_and_settings(checked):
    checked.push("pass")
    checked.run_batch()
    checked.run_batch()
    checked.run_batch(issue=42)
    assert checked.built == [42] * 3
    assert len(checked.runs) == 1

    checked.push("pass")
    checked.run_batch()
    assert len(checked.runs) == 2

    checked.cfg.mutation_test_cmd = f"{COMMAND} --again"
    checked.run_batch()
    checked.run_batch()
    assert len(checked.runs) == 3

    checked.cfg.mutation_memory_limit -= 1
    checked.run_batch()
    assert len(checked.runs) == 4


@pytest.mark.parametrize("content", ["", "{", "[]", "null"])
def test_damaged_record_is_no_pass(checked, content):
    checked.ctx.data_dir.mkdir(exist_ok=True)
    _default_branch_pass_file(checked.ctx).write_text(content)
    assert not has_default_branch_passed("abc", checked.ctx)


def test_record_that_cannot_be_saved_does_not_stop_the_run(checked, caplog):
    checked.push("pass")
    _default_branch_pass_file(checked.ctx).mkdir(parents=True)
    checked.run_batch()
    assert checked.built == [42]
    assert "Could not save" in caplog.text


@pytest.mark.parametrize(
    "setting",
    [
        {"mutation_threshold": 0},
        {"mutation_mode": ""},
        {"test_pattern": ""},
        {"mutation_max_mutants": 0},
    ],
    ids=lambda setting: next(iter(setting)),
)
def test_nothing_extra_runs_when_the_mutation_check_cannot_fail_a_build(checked, setting):
    checked.push("fail")
    for name, value in setting.items():
        setattr(checked.cfg, name, value)
    checked.run_batch()
    assert checked.built == [42]
    assert checked.runs == []


@worktree_only
@pytest.mark.parametrize("behavior", ["pass", "fail"])
def test_main_checkout_is_unchanged_with_worktree_isolation(checked, behavior):
    checked.push(behavior)
    (checked.repo / "README.md").write_text("work in progress\n")
    (checked.repo / "note.txt").write_text("mine\n")
    before = [_git(checked.repo, *a) for a in (["status", "-b", "--porcelain=2"], ["diff"])]

    check_default_branch(checked.ctx)

    after = [_git(checked.repo, *a) for a in (["status", "-b", "--porcelain=2"], ["diff"])]
    # The fetch is allowed to update origin/main, which shows as "behind".
    assert [t for t in after[0].splitlines() if "branch.ab" not in t] == [
        t for t in before[0].splitlines() if "branch.ab" not in t
    ]
    assert after[1] == before[1]
    assert (checked.repo / "note.txt").read_text() == "mine\n"
    [folder] = set(checked.runs)
    assert folder.startswith(str(checked.ctx.worktree_dir.resolve()))
    assert not os.path.exists(folder)
    assert checked.worktrees() == 0


@worktree_only
def test_folder_of_a_killed_run_is_replaced(checked, monkeypatch):
    checked.push("fail")
    with monkeypatch.context() as patched:
        patched.setattr(implement_issue, "remove_temporary_worktree", lambda *a: None)
        check_default_branch(checked.ctx)
    assert checked.worktrees() == 1

    checked.push("pass")
    check_default_branch(checked.ctx)

    assert len(set(checked.runs)) == 1
    assert checked.worktrees() == 0


@worktree_only
def test_git_failure_gives_only_a_warning(checked, capsys):
    checked.push("fail")
    checked.ctx.worktree_dir.parent.mkdir(parents=True, exist_ok=True)
    checked.ctx.worktree_dir.write_text("a file is in the way\n")
    check_default_branch(checked.ctx)
    assert "Warning: could not check the default branch" in capsys.readouterr().out
    assert checked.runs == []


@off_only
def test_other_branch_is_not_taken_for_the_default_branch(checked, capsys, monkeypatch):
    """If git can't switch branches, the tests of another branch say nothing."""
    checked.push("fail")
    _git(checked.repo, "checkout", "-q", "-b", "other")
    _git(checked.repo, "commit", "-q", "--allow-empty", "-m", "other work")
    monkeypatch.setattr(implement_issue, "ensure_clean_main", lambda repo_dir: None)
    check_default_branch(checked.ctx)
    assert "Warning: could not check the default branch" in capsys.readouterr().out
    assert checked.runs == []


def _issue(number: int, *labels: str, body: str = "") -> dict:
    return {**ISSUE, "number": number, "body": body, "labels": [{"name": n} for n in labels]}


@pytest.mark.parametrize(
    ("ready", "blocked", "expected"),
    [
        ([], [], False),
        ([_issue(1, "ready")], [], True),
        ([_issue(1, "ready", "needs-human")], [], False),
        ([_issue(7, "ready")], [], False),
        ([_issue(7, "ready"), _issue(1, "ready")], [], True),
        ([_issue(1, "ready", body="**File:** `autoloop/config.py`")], [], False),
        ([], [_issue(1, "blocked")], True),
        ([], [_issue(1, "blocked", "needs-human")], False),
        ([], [_issue(1, "blocked", body="Depends on: #9")], False),
        ([], [_issue(7, "blocked")], False),
    ],
    ids=[
        *("none", "ready", "parked", "open-pr", "open-pr-and-ready", "protected"),
        *("unblocked", "unblocked-parked", "still-blocked", "unblocked-open-pr"),
    ],
)
@worktree_only
def test_batch_run_with_nothing_to_build_skips_the_check(
    checked, monkeypatch, ready, blocked, expected
):
    checked.issues |= {"ready": ready, "blocked": blocked}
    monkeypatch.setattr(
        implement_issue, "open_pr_block_reason", lambda number: "taken" if number == 7 else None
    )
    monkeypatch.setattr(
        implement_issue, "dependencies_met", lambda issue: "Depends on" not in issue["body"]
    )

    assert has_issue_to_build() is expected
    assert checked.changes() == []

    checked.push("fail")
    checked.run_batch()
    assert bool(checked.runs) is expected


@pytest.mark.parametrize(
    ("issue", "met", "expected"),
    [
        (_issue(42), True, True),
        (_issue(42), False, False),
        (_issue(42, body="**File:** `autoloop/config.py`"), True, False),
        (None, True, False),
    ],
    ids=["builds", "dependency", "protected", "not-found"],
)
@worktree_only
def test_targeted_issue_that_cannot_be_built(checked, monkeypatch, issue, met, expected):
    monkeypatch.setattr(implement_issue, "get_issue_by_number", lambda number: issue)
    monkeypatch.setattr(implement_issue, "dependencies_met", lambda issue: met)
    assert has_issue_to_build(42) is expected


def _agent_breaks_tests(world):
    """Stand in for an agent whose tests pass, but not under the mutation settings."""

    def agent(issue, previous_errors=None, *, repo_dir=None):
        (repo_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        check = CHECK.replace("BEHAVIOR", FAIL)
        (repo_dir / "tests" / "check.py").write_text(
            f"{check}sys.path.insert(0, '.')\nimport calc\nassert calc.add(1, 2) == 3\n"
        )
        _git(repo_dir, "add", "calc.py", "tests")
        _git(repo_dir, "commit", "-q", "-m", "feat: add")
        world.builds += 1
        return world.claude()

    return agent


def test_comment_says_that_the_default_branch_passed(real_builds, monkeypatch, capsys):
    commit = real_builds.push("pass")
    monkeypatch.setattr(implement_issue, "implement", _agent_breaks_tests(real_builds.world))

    real_builds.run_batch()

    assert real_builds.world.builds == 1
    note = (
        f"The default branch passed the same tests (commit {commit[:7]}), "
        "so the cause is probably in the change."
    )
    [comment] = [c[-1] for c in real_builds.changes() if "Attempt 1 failed" in c[-1]]
    assert "tests/check.py::test_fox" in comment
    assert "Reason: the unmutated tests fail" in comment
    assert note in comment
    assert note in capsys.readouterr().out
    labels = [c for c in real_builds.changes() if c[2] == "edit" and "42" in c][-1]
    assert "needs-human" in labels


def test_note_only_for_the_commit_that_passed(checked):
    checked.push("pass")
    check_default_branch(checked.ctx)
    _git(checked.repo, "branch", "fox", "origin/main")
    assert "The default branch passed" in describe_default_branch_pass(
        "fox", checked.repo, checked.ctx
    )
    assert describe_default_branch_pass("fox", checked.repo, None) == ""
    assert describe_default_branch_pass("missing", checked.repo, checked.ctx) == ""

    checked.push("pass")
    _git(checked.repo, "fetch", "-q", "origin")
    _git(checked.repo, "branch", "-f", "fox", "origin/main")
    assert describe_default_branch_pass("fox", checked.repo, checked.ctx) == ""


def test_print_unmutated_output_shows_the_end(capsys):
    print_unmutated_output("\n".join(f"line {n}" for n in range(100)), "Repeat it")
    out = capsys.readouterr().out
    assert "line 59\n" not in out
    assert "line 60\n" in out and "line 99\n" in out
    assert out.endswith("  Repeat it\n")
    print_unmutated_output("", "")
    assert capsys.readouterr().out == ""

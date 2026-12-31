"""The commits of a failed build stay on a local branch (#733).

These tests use real git repos with a local bare remote. Only gh, the agent and its reviewer
are fakes.
"""

import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from autoloop import implement_issue, prune, shell
from autoloop.claude_runner import ClaudeResult
from autoloop.config import AutoLoopConfig, RepoContext
from autoloop.mutation import MutationResult
from autoloop.unfinished import get_unfinished_issue

ISSUE = {"number": 42, "title": "fix: greet the fox — über", "body": "", "labels": []}
BRANCH = "autoloop/42-fix-greet-the-fox-ber"
DAY = 24 * 3600


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class World:
    """A clone with a bare origin, and stand-ins for GitHub and the agent."""

    def __init__(self, tmp_path: Path, monkeypatch, isolation: str):
        self.origin, self.repo = tmp_path / "origin.git", tmp_path / "repo"
        if not self.repo.exists():
            _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(self.origin))
            _git(tmp_path, "clone", "-q", str(self.origin), str(self.repo))
            _git(self.repo, "checkout", "-q", "-B", "main")
            self.commit(self.repo, "README.md")
            _git(self.repo, "push", "-q", "-u", "origin", "main")
        self.ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=self.repo)
        self.cfg = AutoLoopConfig(
            repo="example-org/fox",
            default_branch="main",
            implement_isolation=isolation,
            verify_cmd="true",
            test_pattern="",
            max_retries=1,
        )
        self.gh_calls: list[list[str]] = []
        self.pr_states: dict[str, list[str]] = {}
        self.pr_heads = {}  # the last commit that the PR of a branch has
        self.issue_state = "OPEN"
        self.builds = 0
        self.agent_commits = 2
        self.timed_out = False
        self.approved = True
        self.leave_edits = lambda repo_dir: None

        real_run = subprocess.run

        def run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd[0] == "gh":
                return self.gh(cmd)
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", run)
        monkeypatch.setattr(implement_issue, "cfg", self.cfg)
        monkeypatch.setattr(implement_issue, "implement", self.agent)
        monkeypatch.setattr(
            implement_issue,
            "review_implementation",
            lambda *a, **kw: (self.approved, "not good", self.claude()),
        )

    def claude(self, timed_out=False) -> ClaudeResult:
        return ClaudeResult(
            text="",
            cost_usd=0.0,
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=0,
            cache_creation_tokens=0,
            success=not timed_out,
            timed_out=timed_out,
        )

    def commit(self, cwd: Path, name: str, age: float = 0) -> str:
        (cwd / name).write_text(f"{name}\n")
        date = f"@{int(time.time() - age)} +0000"
        env = {**os.environ, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date}
        for args in (["add", name], ["commit", "-q", "-m", f"add {name}"]):
            subprocess.run(["git", *args], cwd=cwd, env=env, check=True)
        return _git(cwd, "rev-parse", "HEAD")

    def agent(self, issue, previous_errors=None, *, repo_dir=None):
        self.builds += 1
        for number in range(self.agent_commits):
            self.last_commit = self.commit(repo_dir, f"build{self.builds}-{number}.txt")
        self.leave_edits(repo_dir)
        return self.claude(self.timed_out)

    def gh(self, cmd):
        self.gh_calls.append(cmd)
        out = ""
        if cmd[:3] == ["gh", "pr", "list"]:
            branch = cmd[cmd.index("--head") + 1] if "--head" in cmd else None
            commits = {"headRefOid": self.pr_heads.get(branch)}
            out = json.dumps([{"state": s, **commits} for s in self.pr_states.get(branch, [])])
        elif cmd[:3] == ["gh", "issue", "view"]:
            out = json.dumps({"state": self.issue_state, "labels": [], "comments": []})
        elif cmd[:3] == ["gh", "pr", "create"]:
            branch = cmd[cmd.index("--head") + 1] if "--head" in cmd else BRANCH
            self.pr_states[branch] = ["OPEN"]
            self.pr_heads[branch] = _git(self.origin, "rev-parse", f"refs/heads/{branch}")
            out = "https://github.com/example-org/fox/pull/7\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def build(self) -> bool:
        return implement_issue.implement_single_issue(ISSUE, ctx=self.ctx)

    def branches(self) -> dict[str, str]:
        listed = _git(
            self.repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads"
        )
        found = dict(line.split() for line in listed.splitlines())
        found.pop("main")
        return found

    def remote_branches(self) -> str:
        return _git(self.repo, "ls-remote", "--heads", "origin").split("refs/heads/", 1)[1]

    def kept_comments(self) -> list[str]:
        comments = [c[-1] for c in self.gh_calls if c[:3] == ["gh", "issue", "comment"]]
        return [c for c in comments if "is kept" in c]

    def prune(self, **kwargs) -> dict[str, prune.PruneItem]:
        result = prune.prune(self.ctx, self.cfg, **kwargs)
        return {item.name: item for item in result.items}

    def age_branch(self, branch: str, days: float) -> None:
        """Give *branch* one more commit that is this many days old, and no newer ones."""
        _git(self.repo, "checkout", "-q", branch)
        _git(self.repo, "reset", "-q", "--hard", "origin/main")
        self.commit(self.repo, "old.txt", age=days * DAY)
        _git(self.repo, "checkout", "-q", "main")


@pytest.fixture(params=["off", "worktree"])
def world(request, tmp_path, monkeypatch):
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "Test Bot")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "bot@example.com")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    return World(tmp_path, monkeypatch, request.param)


def _not_scored(*args):
    result = MutationResult(0, 0, None, False, not_scored="the unmutated tests fail")
    raise implement_issue.MutationGateError(implement_issue.MutationReport(result), 50)


def _low_kill_rate(*args):
    result = MutationResult(0, 1, 0.0, False)
    raise implement_issue.MutationGateError(implement_issue.MutationReport(result), 50)


FAILURES = {
    "tests": lambda world, patch: setattr(world.cfg, "verify_cmd", "false"),
    "lint": lambda world, patch: setattr(world.cfg, "lint_command", "false"),
    "review": lambda world, patch: setattr(world, "approved", False),
    "agent-timeout": lambda world, patch: setattr(world, "timed_out", True),
    "not-scored": lambda world, patch: patch.setattr(implement_issue, "mutation_gate", _not_scored),
    "kill-rate": lambda world, patch: patch.setattr(
        implement_issue, "mutation_gate", _low_kill_rate
    ),
}


@pytest.mark.parametrize("failure", FAILURES)
def test_failed_build_keeps_the_branch(world, monkeypatch, failure):
    """Regression: the branch and its reflog were deleted, so the commits were on no branch."""
    FAILURES[failure](world, monkeypatch)

    assert world.build() is False

    assert world.branches() == {BRANCH: world.last_commit}
    assert _git(world.repo, "rev-list", "--count", f"origin/main..{BRANCH}") == "2"
    assert not (world.ctx.worktree_dir / BRANCH).exists()
    assert _git(world.repo, "branch", "--show-current") == "main"
    assert world.remote_branches() == "main"
    [comment] = world.kept_comments()
    assert f"`{BRANCH}`" in comment
    assert f"`{world.last_commit}`" in comment
    labels = [c[6:] for c in world.gh_calls if c[:3] == ["gh", "issue", "edit"]][-1]
    assert labels == [
        *("--remove-label", "in-progress"),
        *("--add-label", "ready"),
        *("--add-label", "needs-human"),
    ]


def test_commands_in_the_comment_work(world):
    world.approved = False
    world.build()

    assert "add build1-1.txt" in _run_commands(world, world.kept_comments()[0])
    folder = world.repo.parent / f"autoloop-42-{world.last_commit[:7]}"
    assert (folder / "build1-1.txt").exists()


def _run_commands(world, comment: str) -> str:
    commands = re.search(r"```bash\n(.*?)```", comment, re.DOTALL)[1]
    return subprocess.run(
        ["sh", "-ec", commands], cwd=world.repo, capture_output=True, text=True, check=True
    ).stdout


def test_commands_of_two_failed_builds_in_a_row_work(world):
    """Regression: the folder of the first one was still there, so the second command failed."""
    world.approved = False
    for number in (1, 2):
        world.build()
        _run_commands(world, world.kept_comments()[-1])
        folder = world.repo.parent / f"autoloop-42-{world.last_commit[:7]}"
        assert (folder / f"build{number}-1.txt").exists()


def test_build_without_commits_leaves_no_branch(world):
    world.agent_commits = 0

    assert world.build() is False

    assert world.branches() == {}
    assert world.kept_comments() == []
    assert "autoloopissue" not in (world.repo / ".git" / "config").read_text()


def test_branch_is_kept_when_git_cannot_say_what_is_on_it(world, monkeypatch):
    implement_issue.create_branch(ISSUE, world.repo)
    monkeypatch.setattr(implement_issue, "default_branch_ref", lambda cfg: "origin/gone")

    assert implement_issue.cleanup_branch(BRANCH, world.repo)

    assert BRANCH in world.branches()


def test_second_failed_build_keeps_both(world):
    world.approved = False
    world.build()
    first = world.last_commit
    world.build()
    second = world.last_commit
    world.build()

    assert world.branches() == {
        BRANCH: world.last_commit,
        f"{BRANCH}-failed-{first[:7]}": first,
        f"{BRANCH}-failed-{second[:7]}": second,
    }
    assert len(world.kept_comments()) == 3
    assert world.remote_branches() == "main"


def test_second_build_that_succeeds_uses_the_normal_name(world):
    world.approved = False
    world.build()
    first = world.last_commit
    world.approved = True

    assert world.build() is True

    assert world.branches() == {
        BRANCH: world.last_commit,
        f"{BRANCH}-failed-{first[:7]}": first,
    }
    assert f"refs/heads/{BRANCH}" in _git(world.repo, "ls-remote", "origin")
    assert "-failed-" not in _git(world.repo, "ls-remote", "origin")
    assert len(world.kept_comments()) == 1


def test_kept_branch_open_in_a_worktree_does_not_stop_the_next_build(world):
    """The comment suggests `git worktree add`, so someone may be looking at the code."""
    world.approved = False
    world.build()
    first = world.last_commit
    elsewhere = world.repo.parent / "elsewhere"
    _git(world.repo, "worktree", "add", "-q", str(elsewhere), BRANCH)
    (elsewhere / "note.txt").write_text("mine\n")

    world.build()

    assert _git(elsewhere, "branch", "--show-current") == f"{BRANCH}-failed-{first[:7]}"
    assert (elsewhere / "note.txt").exists()
    assert world.branches()[BRANCH] == world.last_commit


def test_build_that_crashed_is_kept_by_the_next_one(world, monkeypatch):
    """A crash skips the clean-up. The next build used to reset the branch."""
    with monkeypatch.context() as patch:
        patch.setattr(implement_issue, "is_branch_empty", lambda *a: 1 / 0)
        with pytest.raises(implement_issue.SystemicError):
            world.build()
    crashed = world.last_commit
    # An older PR of this issue must not make prune drop the new commits.
    world.pr_states[BRANCH] = ["MERGED"]
    world.prune()
    assert crashed in world.branches().values()

    world.build()

    # The PR is merged without these commits, so they never expire (#748).
    assert world.branches()[f"{BRANCH}-local-{crashed[:7]}"] == crashed


class TestMarkedBranchWithAPR:
    """The mark stays when a person opens the PR of a failed build. The issue is then built again.

    Prune can't find the PR by the new name of the old branch, so the name has to say it (#748).
    """

    def _rebuild(self, world, prs, pr_has_it=False) -> tuple[str, str]:
        world.approved = False
        world.build()
        world.pr_states[BRANCH] = prs
        world.pr_heads[BRANCH] = world.last_commit
        commit = world.last_commit
        if not pr_has_it:
            _git(world.repo, "checkout", "-q", BRANCH)
            commit = world.commit(world.repo, "extra.txt", age=40 * DAY)
            _git(world.repo, "checkout", "-q", "main")
        if world.cfg.implement_isolation == "worktree":
            implement_issue.create_worktree_branch(ISSUE, world.ctx)
        else:
            implement_issue.create_branch(ISSUE, world.repo)
            _git(world.repo, "checkout", "-q", "main")
        [name] = [name for name, tip in world.branches().items() if tip == commit]
        return name, commit

    @pytest.mark.parametrize(
        "prs", [["MERGED"], ["MERGED", "CLOSED"], ["OPEN", "MERGED"], ["OPEN"], ["gh is down"]]
    )
    def test_commit_that_the_pr_does_not_have_never_expires(self, world, prs):
        name, commit = self._rebuild(world, prs)
        assert name == f"{BRANCH}-local-{commit[:7]}"
        assert get_unfinished_issue(name, world.repo) is None
        assert get_unfinished_issue(BRANCH, world.repo) == 42  # the new build

        world.issue_state = "CLOSED"
        world.age_branch(name, 400)
        assert world.prune()[name].needs_review
        assert name in world.branches()

    @pytest.mark.parametrize(
        ("prs", "pr_has_it"), [([], False), (["CLOSED"], False), (["MERGED"], True)]
    )
    def test_failed_build_expires_as_before(self, world, prs, pr_has_it):
        name, commit = self._rebuild(world, prs, pr_has_it)
        assert name == f"{BRANCH}-failed-{commit[:7]}"
        world.issue_state = "CLOSED"
        world.age_branch(name, 31)
        assert world.prune()[name].removed

    @pytest.mark.parametrize("prs", [["MERGED"], ["OPEN"], ["gh is down"], ["CLOSED"], []])
    def test_the_comment_names_the_branch_as_the_next_build_does(self, world, prs):
        """The PR is an older one of this issue, so it doesn't have the new commits."""
        world.approved = False
        world.pr_states[BRANCH] = prs
        world.build()
        [comment] = world.kept_comments()
        first = world.last_commit
        world.build()
        [name] = [name for name, tip in world.branches().items() if tip == first]
        usual, exception = comment.split("The exception:")
        if prs in ([], ["CLOSED"]):
            assert f"`{name}`" in usual and "30 days" in usual and "-failed-" in name
        else:
            assert f"`{name}`" in exception and "never deleted" in exception
            assert "is open, or was merged without this commit, or GitHub can't" in exception

    def test_mark_stays_if_the_branch_cannot_be_renamed(self, world, monkeypatch):
        monkeypatch.setattr(shell, "_GIT_LOCK_SECONDS", 0.5)  # nobody deletes the lock file
        world.approved = False
        world.build()
        world.pr_states[BRANCH] = ["MERGED"]
        lock = world.repo / ".git" / "refs" / "heads" / f"{BRANCH}.lock"
        lock.touch()
        with pytest.raises(subprocess.CalledProcessError):
            implement_issue.set_aside_earlier_build(BRANCH, 42, world.repo)
        assert get_unfinished_issue(BRANCH, world.repo) == 42
        assert world.branches() == {BRANCH: world.last_commit}


class TestSetAside:
    def test_name_taken_by_another_commit(self, world):
        branch = implement_issue.create_branch(ISSUE, world.repo)
        commit = world.commit(world.repo, "fox.txt")
        _git(world.repo, "checkout", "-q", "main")
        _git(world.repo, "branch", f"{branch}-failed-{commit[:7]}", "main")

        implement_issue.set_aside_earlier_build(branch, 42, world.repo)

        assert world.branches()[f"{branch}-failed-{commit}"] == commit

    def test_commit_that_is_already_set_aside(self, world):
        branch = implement_issue.create_branch(ISSUE, world.repo)
        commit = world.commit(world.repo, "fox.txt")
        _git(world.repo, "checkout", "-q", "main")
        for _ in range(2):
            implement_issue.set_aside_earlier_build(branch, 42, world.repo)
            _git(world.repo, "branch", "-f", branch, commit)

        assert set(world.branches()) == {branch, f"{branch}-failed-{commit[:7]}"}

    def test_branch_without_commits_is_reused(self, world):
        implement_issue.create_branch(ISSUE, world.repo)
        _git(world.repo, "checkout", "-q", "main")
        implement_issue.create_branch(ISSUE, world.repo)

        assert set(world.branches()) == {BRANCH}


class TestPrune:
    @pytest.fixture(autouse=True)
    def two_failed_builds(self, world):
        world.approved = False
        world.build()
        world.build()
        self.names = sorted(world.branches())
        assert len(self.names) == 2

    def _age(self, world, days):
        for name in self.names:
            world.age_branch(name, days)

    @pytest.mark.parametrize("prs", [[], ["MERGED"], ["CLOSED"], ["MERGED", "CLOSED"]])
    @pytest.mark.parametrize(("days", "state"), [(0, "OPEN"), (0, "CLOSED"), (100, "OPEN")])
    def test_kept_while_needed(self, world, prs, days, state):
        """A PR found by the branch name is from an earlier build of the issue."""
        world.pr_states = {name: prs for name in self.names}
        world.issue_state = state
        if days:
            self._age(world, days)

        items = world.prune()

        assert sorted(world.branches()) == self.names
        assert all(items[name].needs_review for name in self.names)

    @pytest.mark.parametrize("prs", [[], ["MERGED"]])
    def test_deleted_when_issue_is_closed_and_commits_are_old(self, world, prs):
        world.issue_state = "CLOSED"
        self._age(world, 30.1)
        world.pr_states = {name: prs for name in self.names}
        world.pr_heads = world.branches() if prs else {}

        planned = world.prune(dry_run=True)
        assert sorted(world.branches()) == self.names
        assert all(planned[name].would_remove for name in self.names)

        items = world.prune()
        assert world.branches() == {}
        assert "#42 is closed" in items[BRANCH].reason

    def test_commit_that_a_merged_pr_does_not_have_never_expires(self, world):
        """The mark stays when a person opens the PR, and later adds a commit (#748)."""
        world.pr_heads = world.branches()
        world.pr_states = {name: ["MERGED"] for name in self.names}
        world.issue_state = "CLOSED"
        self._age(world, 31)

        items = world.prune()

        assert sorted(world.branches()) == self.names
        assert all(items[name].needs_review for name in self.names)
        assert "not in the PR" in items[BRANCH].reason

    def test_kept_until_day_30(self, world):
        world.issue_state = "CLOSED"
        self._age(world, 29.9)
        world.prune()
        assert sorted(world.branches()) == self.names

    def test_a_new_commit_restarts_the_30_days(self, world):
        """Also when someone then adds a commit with an old date on top."""
        world.issue_state = "CLOSED"
        self._age(world, 100)
        _git(world.repo, "checkout", "-q", BRANCH)
        world.commit(world.repo, "new.txt", age=DAY)
        world.commit(world.repo, "rebased.txt", age=200 * DAY)
        _git(world.repo, "checkout", "-q", "main")
        world.prune()
        assert list(world.branches()) == [BRANCH]

    @pytest.mark.parametrize("answer", ["error", "raise", "garbage", "no-state", "list"])
    def test_kept_when_the_issue_cannot_be_looked_up(self, world, monkeypatch, answer):
        self._age(world, 100)
        world.issue_state = "CLOSED"
        real_gh = world.gh

        def gh(cmd):
            if cmd[:3] != ["gh", "issue", "view"]:
                return real_gh(cmd)
            if answer == "raise":
                raise FileNotFoundError("gh")
            out = {"garbage": "<html>", "no-state": "{}", "list": "[]"}.get(answer, "")
            return subprocess.CompletedProcess(cmd, answer == "error", out, "")

        world.gh = gh
        world.prune()
        assert sorted(world.branches()) == self.names

    @pytest.mark.parametrize("prs", [["OPEN"], ["CLOSED"]])
    def test_a_person_opened_a_pr_from_a_kept_branch(self, world, prs):
        world.issue_state = "CLOSED"
        self._age(world, 100)
        world.pr_states = {name: prs for name in self.names}
        world.prune()
        assert sorted(world.branches()) == self.names

    def test_checked_out_branch_is_kept(self, world):
        world.issue_state = "CLOSED"
        self._age(world, 100)
        _git(world.repo, "worktree", "add", "-q", str(world.repo.parent / "here"), BRANCH)
        world.prune()
        assert list(world.branches()) == [BRANCH]

    def test_someones_own_branch_is_never_deleted(self, world):
        """autoloop did not make these, although the names look like it."""
        for name in ("autoloop/42-my-work", f"{BRANCH}-failed-by-hand"):
            _git(world.repo, "branch", name, BRANCH)
            world.age_branch(name, 100)
        world.issue_state = "CLOSED"
        world.prune()
        assert {"autoloop/42-my-work", f"{BRANCH}-failed-by-hand"} <= set(world.branches())


def test_finished_build_is_pruned_after_its_merge_as_before(world):
    assert world.build() is True
    assert world.branches() == {BRANCH: world.last_commit}
    world.prune()
    assert set(world.branches()) == {BRANCH}

    world.pr_states[BRANCH] = ["MERGED"]
    world.prune()

    assert world.branches() == {}


def test_build_whose_pr_could_not_be_created_is_not_pruned(world, monkeypatch):
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: None)
    world.build()
    world.pr_states[BRANCH] = ["MERGED"]

    world.prune()

    assert world.branches() == {BRANCH: world.last_commit}

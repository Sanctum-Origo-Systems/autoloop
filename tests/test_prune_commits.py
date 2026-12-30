"""A branch is only deleted if its merged PR has its last commit (#739).

Real git repos with a local bare remote. Only gh is a fake.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

from autoloop import implement_issue, prune
from autoloop.cli import review_pr
from autoloop.config import AutoLoopConfig, RepoContext, SystemicError
from autoloop.unfinished import mark_unfinished

BRANCH = "autoloop/7-greet-the-fox"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class World:
    """A clone with a bare origin, one autoloop branch, and a fake gh."""

    def __init__(self, tmp_path: Path, monkeypatch, in_worktree: bool):
        self.origin, self.repo = tmp_path / "origin.git", tmp_path / "repo"
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(self.origin))
        _git(tmp_path, "clone", "-q", str(self.origin), str(self.repo))
        _git(self.repo, "checkout", "-q", "-B", "main")
        self.commit("README.md", self.repo)
        _git(self.repo, "push", "-q", "-u", "origin", "main")
        self.ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=self.repo)
        self.cfg = AutoLoopConfig(repo="example-org/fox", default_branch="main")
        self.in_worktree = in_worktree
        self.worktree = self.ctx.worktree_dir / BRANCH
        self.work = self.worktree if in_worktree else self.repo
        if in_worktree:
            _git(self.repo, "worktree", "add", "-q", "-b", BRANCH, str(self.worktree), "main")
        else:
            _git(self.repo, "checkout", "-q", "-b", BRANCH)
        self.prs: list[dict] = []
        self.gh_result: tuple[int, str] | None = None
        self.gh_calls: list[list[str]] = []
        real_run = subprocess.run

        def run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd[0] == "gh":
                return self.gh(cmd)
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", run)
        monkeypatch.setattr(implement_issue, "cfg", self.cfg)

    def gh(self, cmd):
        self.gh_calls.append(cmd)
        if self.gh_result:
            return subprocess.CompletedProcess(cmd, *self.gh_result, "")
        out = ""
        if cmd[:3] == ["gh", "pr", "list"]:
            out = json.dumps(self.prs)
        elif cmd[:3] == ["gh", "pr", "view"]:
            out = json.dumps({"headRefName": BRANCH, **self.prs[-1]})
        elif cmd[:3] == ["gh", "pr", "checkout"]:
            return subprocess.CompletedProcess(cmd, 1, "", "stop here")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def commit(self, name: str, cwd: Path | None = None) -> str:
        cwd = cwd or self.work
        (cwd / name).write_text(f"{name}\n")
        _git(cwd, "add", name)
        _git(cwd, "commit", "-q", "-m", f"add {name}")
        return _git(cwd, "rev-parse", "HEAD")

    def pr(self, *commits: str, state="MERGED") -> None:
        oids = [{"oid": c} for c in commits]
        self.prs.append({"state": state, "headRefOid": commits[-1], "commits": oids})

    def leave(self) -> None:
        """Check out main again, unless the branch is in its own worktree."""
        if not self.in_worktree:
            _git(self.repo, "checkout", "-q", "main")

    def prune(self, **kwargs) -> prune.PruneItem:
        self.leave()
        (item,) = prune.prune(self.ctx, self.cfg, **kwargs).items
        return item

    def tip(self, branch=BRANCH) -> str:
        listed = _git(self.repo, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}")
        return listed

    def assert_kept(self, commit: str) -> None:
        assert self.tip() == commit
        assert self.worktree.exists() == self.in_worktree

    def assert_removed(self) -> None:
        assert self.tip() == ""
        assert not self.worktree.exists()


@pytest.fixture(params=[False, True], ids=["branch", "worktree"])
def world(request, tmp_path, monkeypatch):
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "Test Bot")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "bot@example.com")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    return World(tmp_path, monkeypatch, request.param)


@pytest.mark.parametrize("dry_run", [True, False])
def test_commit_after_the_merged_pr_is_kept(world, dry_run):
    """Regression: a merged PR was enough to delete the branch and the new commit."""
    world.pr(world.commit("pushed.txt"))
    late = [world.commit("late.txt"), world.commit("later — über.txt")]

    item = world.prune(dry_run=dry_run)

    world.assert_kept(late[-1])
    assert item.outcome == "kept (needs human review)" and item.needs_review
    assert "2 commits are not in the PR" in item.reason
    assert not item.removed and not item.would_remove


def test_squash_merged_pr_with_the_same_last_commit_is_removed(world):
    world.pr(world.commit("a.txt"), world.commit("b.txt"))

    assert world.prune(dry_run=True).would_remove
    assert world.tip()
    assert world.prune().removed
    world.assert_removed()


def test_branch_behind_its_merged_pr_is_removed(world):
    """The PR got more commits on GitHub, for example from "Update branch"."""
    local = world.commit("a.txt")
    world.pr(local, "1" * 40, "2" * 40)

    assert world.prune().removed
    world.assert_removed()


def test_force_pushed_pr_without_the_local_commits_is_kept(world):
    local = world.commit("a.txt")
    world.pr("1" * 40)

    assert "1 commit is not in the PR" in world.prune().reason
    world.assert_kept(local)


def test_one_of_two_merged_prs_must_have_the_last_commit(world):
    first = world.commit("a.txt")
    world.pr(first)
    world.pr("1" * 40)
    second = world.commit("b.txt")
    world.prune()
    world.assert_kept(second)

    world.pr(second)
    world.prune()
    world.assert_removed()


@pytest.mark.parametrize("state", ["CLOSED", "OPEN"])
def test_commit_in_an_unmerged_pr_is_no_proof(world, state):
    world.pr("1" * 40)
    local = world.commit("a.txt")
    world.pr(local, state=state)
    world.prune()
    world.assert_kept(local)


@pytest.mark.parametrize(
    "answer",
    [
        (1, ""),
        (0, "<html>"),
        (0, '{"state": "MERGED"}'),
        (0, '["MERGED"]'),
        (0, '[{"state": "MERGED"}]'),
        (0, '[{"state": "MERGED", "headRefOid": null, "commits": null}]'),
        (0, '[{"state": "MERGED", "headRefOid": "", "commits": [{"oid": ""}]}]'),
        (0, '[{"state": "MERGED", "headRefOid": "111", "commits": ["111"]}]'),
    ],
)
def test_failed_or_incomplete_lookup_keeps_everything(world, answer):
    local = world.commit("a.txt")
    world.gh_result = answer
    world.prune()
    world.assert_kept(local)


def test_more_commits_than_github_lists(world):
    """GitHub lists 100 commits per PR. The last one is known from headRefOid."""
    local = world.commit("a.txt")
    world.pr(*(f"{n:040x}" for n in range(100)))
    world.prune()
    world.assert_kept(local)

    world.prs[0]["headRefOid"] = local
    world.prune()
    world.assert_removed()


def test_branch_on_the_default_branch_is_removed_whatever_the_pr_has(world):
    local = world.commit("a.txt")
    _git(world.repo, "push", "-q", "origin", f"{local}:main")
    _git(world.repo, "fetch", "-q")
    world.pr("1" * 40)
    world.prune()
    world.assert_removed()


def test_failed_build_is_kept_even_if_a_merged_pr_has_its_commit(world):
    """The rules from #733 still decide for a build that never got a PR."""
    local = world.commit("a.txt")
    mark_unfinished(BRANCH, 7, world.repo)
    world.pr(local)
    assert world.prune().needs_review
    world.assert_kept(local)


class TestAfterAutoMerge:
    @pytest.fixture(autouse=True)
    def only_in_a_worktree(self, world):
        if not world.in_worktree:
            pytest.skip("the cleanup after an auto-merge is for worktrees")

    def _clean_up(self, world):
        implement_issue.remove_merged_worktree(world.ctx, world.worktree, BRANCH)

    def test_removed_when_the_pr_has_every_commit(self, world):
        world.pr(world.commit("a.txt"))
        self._clean_up(world)
        world.assert_removed()

    def test_late_commit_is_kept(self, world, caplog):
        world.pr(world.commit("a.txt"))
        late = world.commit("late.txt")
        self._clean_up(world)
        world.assert_kept(late)
        assert "Kept worktree" in caplog.text

    def test_uncommitted_change_is_kept(self, world, caplog):
        world.pr(world.commit("a.txt"))
        (world.worktree / "a.txt").write_text("half done\n")
        self._clean_up(world)
        assert (world.worktree / "a.txt").read_text() == "half done\n"
        assert "unsaved work: a.txt" in caplog.text

    def test_failed_lookup_keeps_everything(self, world):
        local = world.commit("a.txt")
        world.gh_result = (1, "")
        self._clean_up(world)
        world.assert_kept(local)


class TestReviewPr:
    """review-pr makes room for a fresh checkout of the PR's branch."""

    def _review(self, world):
        world.leave()
        with pytest.raises(SystemicError, match="stop here"):
            review_pr(5, world.cfg, repo_dir=world.repo, ctx=world.ctx)

    def _others(self, world) -> list[str]:
        names = _git(world.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads")
        return [n for n in names.split() if n not in ("main", BRANCH)]

    def test_stale_branch_is_deleted(self, world):
        local = world.commit("a.txt")
        world.pr(local, "1" * 40, state="OPEN")
        self._review(world)
        assert world.tip() == (local if world.in_worktree else "")
        assert self._others(world) == []

    @pytest.mark.parametrize("failed_build", [False, True])
    def test_local_commits_are_kept_under_another_name(self, world, capsys, failed_build):
        world.pr(world.commit("a.txt"), state="CLOSED")
        late = world.commit("late.txt")
        if failed_build:
            mark_unfinished(BRANCH, 7, world.repo)
        for _ in range(2):
            self._review(world)
        if world.in_worktree:  # checked out: nothing is touched
            world.assert_kept(late)
            assert self._others(world) == []
            return
        name = f"{BRANCH}-{'failed' if failed_build else 'local'}-{late[:7]}"
        assert self._others(world) == [name]
        assert world.tip(name) == late and world.tip() == ""
        assert name in capsys.readouterr().out

    def test_the_same_commit_twice_is_kept_once(self, world):
        world.pr("1" * 40)
        late = world.commit("late.txt")
        self._review(world)
        if not world.in_worktree:
            _git(world.repo, "branch", BRANCH, late)
            self._review(world)
            assert world.tip() == ""
            assert self._others(world) == [f"{BRANCH}-local-{late[:7]}"]

    def test_default_branch_is_never_touched(self, world):
        """A fork's PR can come from its own main."""
        world.leave()
        local = world.commit("mine.txt", world.repo)
        _git(world.repo, "checkout", "-q", "-b", "other")
        world.pr("1" * 40)
        world.prs[0]["headRefName"] = "main"
        self_tip = world.tip("main")
        with pytest.raises(SystemicError, match="stop here"):
            review_pr(5, world.cfg, repo_dir=world.repo, ctx=world.ctx)
        assert world.tip("main") == self_tip == local

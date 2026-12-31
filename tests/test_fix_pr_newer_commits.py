"""fix-pr never overwrites a commit that somebody else pushed to the PR's branch (#755).

Real git repos with a local bare origin. Only gh and Claude are fakes.
"""

import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from autoloop.config import AutoLoopConfig
from autoloop.implement_issue import run_auto_fix_loop
from tests import test_fix_pr_own_files as own_files
from tests.test_fix_pr import _git
from tests.test_fix_pr_own_files import (
    PRIVATE,
    _assert_private,
    _claude,
    _is_stop,
)

world = own_files.world  # the fixture
THEIRS = "work of a colleague"


def _colleague_pushes(world, name="theirs.txt", *options):
    """Somebody else commits to the PR's branch in a clone of their own, and pushes."""
    clone = world.repo.parent / "colleague"
    if not clone.exists():
        _git(world.repo.parent, "clone", "--quiet", "-b", "pr", "origin.git", str(clone))
    _git(clone, "pull", "--quiet", "--rebase", "origin", "pr")
    (clone / name).write_text(f"{THEIRS}\n")
    _git(clone, "add", name)
    _git(clone, "commit", *options, "-m", f"feat: {name}")
    _git(clone, "push", "--quiet", "--force", "origin", "pr")
    return _git(clone, "rev-parse", "HEAD")


def _tip(world) -> str:
    return world.pushed("rev-parse", "pr")


def _local(world, ref="pr") -> str:
    return _git(world.repo, "rev-parse", ref)


@pytest.mark.parametrize("how", ["older", "no local branch", "current"])
def test_commit_from_before_the_run_stays_with_the_fix(world, how):
    """Regression: the older local branch was pushed over it."""
    world.write_private()
    _colleague_pushes(world)
    if how == "no local branch":
        _git(world.repo, "branch", "-D", "pr")
    elif how == "current":
        _git(world.repo, "fetch", "--quiet", "origin")
        _git(world.repo, "branch", "--force", "pr", "origin/pr")
    _claude(world)

    result, [comment] = world.fix()

    assert result is True, comment
    assert {"theirs.txt", "cat.txt", "fixed.txt"} <= world.pushed_files()
    assert world.pushed("show", "pr:theirs.txt") == THEIRS
    subject = world.pushed("log", "--format=%s", "pr").splitlines()
    assert subject.count("feat: theirs.txt") == 1
    _assert_private(world)


def test_newer_commits_are_there_even_if_nothing_needs_a_fix(world):
    """The local branch follows the remote one, and nothing is pushed."""
    _git(world.repo, "checkout", "--quiet", "pr")
    _git(world.repo, "merge", "--quiet", "--no-edit", "main")
    _git(world.repo, "push", "--quiet", "origin", "pr")
    _git(world.repo, "checkout", "--quiet", "main")
    theirs = _colleague_pushes(world)
    assert world.fix() == (True, [])
    assert _tip(world) == theirs == _local(world)


@pytest.mark.parametrize("fetch", [None, "fetch origin", "fetch origin +pr:refs/remotes/origin/pr"])
@pytest.mark.parametrize("options", [[], ["--amend"]], ids=["new", "rewritten"])
def test_commit_from_during_the_run_is_not_overwritten(world, capsys, fetch, options):
    """Regression: `--force-with-lease` compares with what was fetched last."""
    world.write_private()
    pushed = []
    push = lambda folder: pushed.append(_colleague_pushes(world, "theirs.txt", *options))  # noqa: E731
    _claude(world, push, *([fetch] if fetch else []))

    result, [comment] = world.fix()

    assert result is False
    assert _tip(world) == pushed[0]
    [name] = _git(
        world.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/pr-*"
    ).split()
    for text in (comment, capsys.readouterr().out):
        assert "newer commits" in text and name in text
    # The fix is in the folder and on the local branch, and the PR's branch is free again.
    assert _git(world.folder, "branch", "--show-current") == name
    assert (world.folder / "fixed.txt").read_text() == "fixed\n"
    assert _git(world.repo, "show", f"{name}:fixed.txt") == "fixed"
    assert _local(world) == pushed[0]
    _assert_private(world)

    # The next run starts from the newer commit.
    _claude(world)
    result, [comment] = world.fix()
    assert result is True, comment
    assert {"theirs.txt", "fixed.txt"} <= world.pushed_files()
    assert _git(world.repo, "show", f"{name}:fixed.txt") == "fixed"
    _assert_private(world)


def test_rebase_without_newer_commits_is_pushed(world):
    _claude(world)
    assert world.fix()[0] is True
    assert _tip(world) == _local(world) != world.pushed_before
    assert world.pushed("merge-base", "main", "pr") == world.pushed("rev-parse", "main")


def test_push_that_is_refused_for_another_reason(world):
    """There are no newer commits, so the fix stays on the branch for the next run."""
    hook = world.repo.parent / "origin.git" / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    _claude(world)
    result, [comment] = world.fix()
    assert result is False and "newer commits" not in comment
    hook.unlink()
    assert world.fix()[0] is True
    assert "fixed.txt" in world.pushed_files()


def _fail_once(world):
    """A run whose fix fails, so that its commits stay on the local branch."""
    _claude(world, lambda folder: (folder / "half.txt").write_text("half\n"), success=False)
    assert world.fix()[0] is False


def test_unfinished_fix_and_newer_commits_stop_the_run(world, capsys):
    """They can't both be on the branch without a merge, so nothing is changed."""
    world.write_private()
    _fail_once(world)
    half = _local(world)
    theirs = _colleague_pushes(world)
    capsys.readouterr()

    assert _is_stop(world, world.fix())

    out = capsys.readouterr().out
    assert "newer commits" in out and "git branch -m pr " in out
    assert (_tip(world), _local(world)) == (theirs, half)
    _assert_private(world)

    # The advice works, and the unfinished fix is still there.
    _git(world.folder, "branch", "-m", "pr", "pr-unfinished")
    _claude(world)
    assert world.fix()[0] is True
    assert {"theirs.txt", "fixed.txt"} <= world.pushed_files()
    assert _git(world.repo, "show", "pr-unfinished:half.txt") == "half"


def test_unfinished_fix_continues_without_newer_commits(world):
    """The branch was rebased, so the remote commit isn't in it. That is no newer commit."""
    _fail_once(world)
    _claude(world)
    assert world.fix()[0] is True
    assert {"half.txt", "fixed.txt"} <= world.pushed_files()


def test_ignored_file_that_only_the_newer_commit_has(world, capsys):
    """Bringing the branch up to date would overwrite it without asking."""
    (world.repo / ".git" / "info" / "exclude").write_text("theirs.txt\n")
    world.write_private(**{"theirs.txt": "a private file\n"})
    theirs = _colleague_pushes(world)
    assert _is_stop(world, world.fix())
    assert "theirs.txt" in capsys.readouterr().out
    assert (world.folder / "theirs.txt").read_text() == "a private file\n"
    assert _tip(world) == theirs


@pytest.mark.parametrize("when", ["before", "during"])
def test_auto_fix_loop_keeps_newer_commits(world, monkeypatch, when):
    """The review passes once the fix is on the pull request."""
    world.write_private()
    real_run, pushes = subprocess.run, []

    def push(folder):
        if not pushes:
            pushes.append(_colleague_pushes(world))

    def run(cmd, **kwargs):
        done = SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["autoloop", "review-pr"]:
            done.returncode = 0 if "fixed.txt" in world.pushed_files() else 1
            if when == "before":
                push(None)
        elif cmd[:2] == ["autoloop", "fix-pr"]:
            world.fix("- fix it")
        elif cmd[0] == "gh":
            done.stdout = '{"headRefOid": "%s"}' % _tip(world)
        else:
            return real_run(cmd, **kwargs)
        return done

    _claude(world, *([push, "fetch origin"] if when == "during" else []))
    cfg = AutoLoopConfig(repo="acme-corp/widget", max_pr_review_rounds=3)
    with patch("subprocess.run", run):
        passed, reviewed = run_auto_fix_loop(42, {"number": 1, "labels": []}, cfg, world.repo)

    assert passed is True and reviewed == _tip(world)
    assert pushes and {"theirs.txt", "fixed.txt"} <= world.pushed_files()
    assert world.pushed("show", "pr:theirs.txt") == THEIRS
    assert not world.pushed_files() & {*PRIVATE}

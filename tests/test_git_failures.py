"""One failing git command must not cost anybody's work (#748).

Before a build, AutoLoop saves the work that it finds, or moves it aside. Each test lets one git
command after the other fail while that happens. Real git repos; only gh is a fake.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from autoloop import implement_issue
from autoloop.edits import BlockedWorktreeError, UnsavedEditsError, save_leftovers
from autoloop.unfinished import mark_unfinished
from autoloop.unsaved import GitUnclearError
from tests.test_failed_builds import BRANCH, ISSUE, _git
from tests.test_lost_work import make_world

__all__ = ["make_world"]

STOPPED = (
    BlockedWorktreeError,
    GitUnclearError,
    UnsavedEditsError,
    subprocess.CalledProcessError,
)


class FailingGit:
    """Let one git command fail, before or after it ran: call number *number*, counted from 1."""

    def __init__(self, monkeypatch, how: str):
        self.how, self.number, self.calls, self.failed = how, 0, 0, None
        self.real_run = subprocess.run
        monkeypatch.setattr(subprocess, "run", self.run)

    def run(self, cmd, *args, **kwargs):
        if not (isinstance(cmd, list) and cmd[0] == "git" and self.number):
            return self.real_run(cmd, *args, **kwargs)
        self.calls += 1
        if self.calls != self.number:
            return self.real_run(cmd, *args, **kwargs)
        self.failed = cmd
        if self.how == "after it ran":
            self.real_run(cmd, *args, **{**kwargs, "check": False})
        code = 1  # git also says "no" with this one, to some questions
        if kwargs.get("check"):
            raise subprocess.CalledProcessError(code, cmd)
        is_text = kwargs.get("text") or kwargs.get("encoding")
        return subprocess.CompletedProcess(cmd, code, *(("", "broken") if is_text else (b"", b"")))


def _find_lost(world, contents: list[str]) -> list[str]:
    """Return the *contents* that aren't in a file or in a commit of a branch, a tag or the stash.

    A staged version can also still be in the index of a checkout that is there.
    """
    found = b""
    for folder, dirs, files in os.walk(world.repo.parent):
        dirs[:] = [name for name in dirs if name not in (".git", "origin.git")]
        found += b"".join((Path(folder) / name).read_bytes() for name in files)
    refs = _git(world.repo, "for-each-ref", "--format=%(refname)")
    refs = [ref for ref in refs.split() if not ref.startswith("refs/remotes/")]
    blobs = [line[:40] for line in _git(world.repo, "rev-list", "--objects", *refs).splitlines()]
    for line in _git(world.repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            index = _git(Path(line.removeprefix("worktree ")), "ls-files", "--stage")
            blobs += [entry.split()[1] for entry in index.splitlines()]
    cmd = ["git", "cat-file", "--batch"]
    names = "\n".join([*blobs, ""]).encode()
    found += subprocess.run(cmd, cwd=world.repo, input=names, capture_output=True).stdout
    return [content for content in contents if content.encode() not in found]


def _leave_edits(folder, *, can_be_saved=True) -> list[str]:
    """Leave one of each kind. Return the contents."""
    (folder / "README.md").write_text("tracked edit\n")
    (folder / "notes.txt").write_text("untracked file\n")
    (folder / "staged.txt").write_text("staged version\n")
    _git(folder, "add", "staged.txt")
    (folder / "staged.txt").write_text("later version\n")
    if not can_be_saved:
        (folder / "inner").mkdir()
        _git(folder / "inner", "init", "-q")
        (folder / "inner" / "a.txt").write_text("in a repo inside\n")
    contents = ["tracked edit", "untracked file", "staged version", "later version"]
    return contents if can_be_saved else [*contents, "in a repo inside"]


def _rebuild(world):
    implement_issue.create_worktree_branch(ISSUE, world.ctx)


def _build_without_isolation(world):
    implement_issue.ensure_clean_main(world.repo)
    implement_issue.create_branch(ISSUE, world.repo)


def _finish(world):
    save_leftovers(world.ctx.worktree_dir / BRANCH, BRANCH, 42)


def _old_worktree(world, *, marked=False, can_be_saved=True) -> list[str]:
    assert world.build() is True
    world.pr_states[BRANCH] = ["MERGED"]  # and it lacks the next commit
    folder = world.ctx.worktree_dir / BRANCH
    world.commit(folder, "a commit of its own")
    if marked:
        mark_unfinished(BRANCH, 42, world.repo)
    return ["a commit of its own", *_leave_edits(folder, can_be_saved=can_be_saved)]


def _own_checkout(world) -> list[str]:
    _git(world.repo, "branch", BRANCH)
    _git(world.repo, "checkout", "-q", BRANCH)
    world.commit(world.repo, "a commit of its own")
    _git(world.repo, "checkout", "-q", "main")
    contents = _leave_edits(world.repo)
    _git(world.repo, "update-index", "--assume-unchanged", "hidden.txt")
    (world.repo / "hidden.txt").write_text("hidden edit\n")
    return ["a commit of its own", "hidden edit", *contents]


SCENARIOS = {
    "rebuild": ("worktree", _old_worktree, _rebuild),
    "rebuild of a marked branch": (
        "worktree",
        lambda world: _old_worktree(world, marked=True),
        _rebuild,
    ),
    "worktree moved aside": (
        "worktree",
        lambda world: _old_worktree(world, can_be_saved=False),
        _rebuild,
    ),
    "leftovers of a finished build": ("worktree", _old_worktree, _finish),
    "without isolation": ("off", _own_checkout, _build_without_isolation),
}


@pytest.mark.parametrize("how", ["exit code 1", "after it ran"])
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_each_git_command_fails_once(
    make_world, monkeypatch, tmp_path, tmp_path_factory, capfd, scenario, how
):
    isolation, leave, start_build = SCENARIOS[scenario]
    world = make_world(isolation)
    if isolation == "off":
        world.commit(world.repo, "hidden.txt")
        _git(world.repo, "push", "-q", "origin", "main")
    contents = leave(world)
    before = tmp_path_factory.mktemp("before") / "world"
    shutil.copytree(tmp_path, before, symlinks=True)
    git = FailingGit(monkeypatch, how)

    stopped = 0
    for number in range(1, 200):
        git.number, git.calls, git.failed = number, 0, None
        capfd.readouterr()
        try:
            start_build(world)
        except STOPPED as exc:
            stopped += 1
            message = str(exc)
        else:
            message = ""
        failed, git.number = git.failed, 0
        lost = _find_lost(world, contents)
        assert not lost, f"call {number}, {failed}: {message}"
        output = capfd.readouterr().out + message
        if "are in stash" in output or "newest stash" in output:
            stashed = _git(world.repo, "show", "stash@{0}:README.md")
            assert stashed == "tracked edit", failed
        if not failed:
            assert not message, "nothing failed, so the build must be able to start"
            break
        shutil.rmtree(tmp_path)
        shutil.copytree(before, tmp_path, symlinks=True)
    assert number > 15 and stopped > 5

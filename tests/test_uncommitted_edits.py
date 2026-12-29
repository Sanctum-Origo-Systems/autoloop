"""The edits that an agent didn't commit are saved when its build fails (#741).

Real git repos with a local bare remote. gh, the agent and its reviewer are fakes.
"""

import errno
import os
import subprocess

import pytest

from autoloop import implement_issue
from autoloop.edits import WIP_MESSAGE, UnsavedEditsError, has_edits, save_edits
from autoloop.unfinished import get_unfinished_issue
from tests.test_failed_builds import BRANCH, ISSUE, _git, _run_commands, world

__all__ = ["world"]

NAME = "neu — über.txt"


def _show(world, path: str, ref: str = BRANCH) -> str:
    return _git(world.repo, "show", f"{ref}:{path}")


def _files(world, ref: str = BRANCH) -> set[str]:
    out = _git(world.repo, "-c", "core.quotePath=off", "ls-tree", "-r", "--name-only", ref)
    return set(out.splitlines())


def _edit(repo_dir):
    """Change, add, stage, delete and ignore files."""
    (repo_dir / "README.md").write_text("changed\n")
    (repo_dir / NAME).write_text("half done\n")
    (repo_dir / "-n").write_text("a file name like an option\n")
    (repo_dir / "sub").mkdir()
    (repo_dir / "sub" / "new.txt").write_text("staged\n")
    _git(repo_dir, "add", "sub")
    (repo_dir / ".gitignore").write_text(".venv/\n*.log\n")
    (repo_dir / ".venv").mkdir(exist_ok=True)
    (repo_dir / ".venv" / "lib.py").write_text("ignored\n")
    (repo_dir / "run.log").write_text("ignored\n")


@pytest.fixture()
def failing(world):
    world.approved = False
    world.leave_edits = _edit
    return world


def _comments(world) -> list[str]:
    return [c[-1] for c in world.gh_calls if c[:3] == ["gh", "issue", "comment"]]


def test_uncommitted_and_untracked_files_are_on_the_kept_branch(failing):
    assert failing.build() is False

    tip = failing.branches()[BRANCH]
    assert _git(failing.repo, "rev-parse", f"{BRANCH}~1") == failing.last_commit
    assert _git(failing.repo, "log", "-1", "--format=%s", BRANCH) == WIP_MESSAGE
    assert _show(failing, "README.md") == "changed"
    assert _files(failing) == {
        *("README.md", "build1-0.txt", "build1-1.txt"),
        *(NAME, "-n", "sub/new.txt", ".gitignore"),
    }
    [comment] = failing.kept_comments()
    assert tip in comment and WIP_MESSAGE in comment and "unfinished" in comment
    assert f"autoloop-42-{tip[:7]}" in comment
    assert WIP_MESSAGE in _run_commands(failing, comment)
    assert not (failing.ctx.worktree_dir / BRANCH).exists()
    assert _git(failing.repo, "branch", "--show-current") == "main"
    assert _git(failing.repo, "status", "--porcelain", "-uno") == ""


def test_nothing_is_pushed(failing):
    failing.build()
    assert failing.remote_branches() == "main"
    objects = _git(failing.origin, "rev-list", "--all")
    assert failing.branches()[BRANCH] not in objects


def test_only_uncommitted_edits(failing):
    failing.agent_commits = 0

    failing.build()

    assert _show(failing, NAME) == "half done"
    text = "\n".join(_comments(failing))
    assert "No changes were produced" not in text
    assert "changed files, but committed nothing" in text
    assert "hadn't committed anything" in failing.kept_comments()[0]


def test_a_deleted_file(failing):
    failing.leave_edits = lambda repo_dir: (repo_dir / "README.md").unlink()
    failing.build()
    assert "README.md" not in _files(failing)


def test_after_a_timeout(failing):
    failing.timed_out = True
    failing.agent_commits = 0
    failing.build()
    assert _show(failing, NAME) == "half done"


def test_no_edits_and_no_commits_is_as_before(world):
    world.agent_commits = 0
    world.leave_edits = lambda repo_dir: (repo_dir / ".git").exists()

    world.build()

    assert world.branches() == {}
    assert world.kept_comments() == []
    assert any("No changes were produced" in c for c in _comments(world))


def test_only_ignored_files_are_no_edits(world):
    (world.repo / ".gitignore").write_text(".venv/\n")
    _git(world.repo, "add", ".")
    _git(world.repo, "commit", "-q", "-m", "ignore")
    _git(world.repo, "push", "-q", "origin", "main")
    world.agent_commits = 0

    def leave(repo_dir):
        (repo_dir / ".venv").mkdir()
        (repo_dir / ".venv" / "lib.py").write_text("x\n")

    world.leave_edits = leave
    world.build()
    assert world.branches() == {}


def test_no_hooks_run(failing):
    hooks = failing.repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)

    def leave(repo_dir):
        _edit(repo_dir)
        for name in ("pre-commit", "prepare-commit-msg", "commit-msg", "post-commit"):
            (hooks / name).write_text(
                f"#!/bin/sh\ntouch '{failing.repo.parent}/hook-ran'\nexit 1\n"
            )
            (hooks / name).chmod(0o755)

    failing.leave_edits = leave
    failing.build()
    assert _show(failing, NAME) == "half done"
    assert not (failing.repo.parent / "hook-ran").exists()


def test_without_a_git_identity(failing, monkeypatch):
    def leave(repo_dir):
        _edit(repo_dir)
        for person in ("AUTHOR", "COMMITTER"):
            monkeypatch.delenv(f"GIT_{person}_NAME")
            monkeypatch.delenv(f"GIT_{person}_EMAIL")

    failing.leave_edits = leave
    failing.build()
    assert _show(failing, NAME) == "half done"


def test_a_persons_own_files_stay_in_the_checkout(failing):
    """Without isolation, the build runs where a person may have untracked files."""
    (failing.repo / "my notes.txt").write_text("mine\n")
    (failing.repo / "mine").mkdir()
    _git(failing.repo / "mine", "init", "-q")

    failing.build()

    assert (failing.repo / "my notes.txt").read_text() == "mine\n"
    assert (failing.repo / "mine" / ".git").exists()
    assert "my notes.txt" not in _files(failing)
    assert _show(failing, NAME) == "half done"


def test_a_second_build_keeps_the_edits_of_both(failing):
    failing.build()
    first = failing.branches()[BRANCH]
    failing.build()
    assert failing.branches()[f"{BRANCH}-failed-{first[:7]}"] == first
    assert _show(failing, NAME, first) == _show(failing, NAME) == "half done"
    for name in (BRANCH, f"{BRANCH}-failed-{first[:7]}"):
        assert get_unfinished_issue(name, failing.repo) == 42


def test_prune_treats_the_extra_commit_like_any_other(failing):
    failing.agent_commits = 0
    failing.build()
    tip = failing.branches()[BRANCH]
    failing.issue_state = "CLOSED"
    failing.pr_states[BRANCH] = ["MERGED"]

    assert failing.prune()[BRANCH].needs_review
    assert failing.branches() == {BRANCH: tip}

    failing.age_branch(BRANCH, 31)
    failing.pr_states = {}
    failing.prune()
    assert failing.branches() == {}


def test_successful_build_keeps_leftovers_out_of_its_branch(failing):
    failing.approved = True
    assert failing.build() is True
    leftover = f"{BRANCH}-leftover-{failing.last_commit[:7]}"
    branches = failing.branches()
    assert branches.keys() == {BRANCH, leftover} and branches[BRANCH] == failing.last_commit
    assert _show(failing, NAME, leftover) == "half done"
    assert failing.remote_branches().count("autoloop") == 1


class TestWhenTheCommitFails:
    """The worktree stays, or the checkout is left as it is."""

    @pytest.fixture(autouse=True)
    def broken(self, failing, monkeypatch):
        monkeypatch.setenv("HOME", str(failing.repo.parent))
        self.isolated = failing.cfg.implement_isolation == "worktree"
        self.folder = failing.ctx.worktree_dir / BRANCH if self.isolated else failing.repo
        self.locks = []

        def leave(repo_dir):
            _edit(repo_dir)
            lock = _git(repo_dir, "rev-parse", "--path-format=absolute", "--git-path", "index.lock")
            self.locks.append(lock)
            open(lock, "w").close()

        failing.leave_edits = leave

    def test_edits_are_still_there_and_the_comment_says_where(self, failing):
        failing.build()

        assert (self.folder / NAME).read_text() == "half done\n"
        assert (self.folder / "README.md").read_text() == "changed\n"
        assert failing.branches()[BRANCH] == failing.last_commit
        [comment] = failing.kept_comments()
        where = self.folder.relative_to(failing.repo.parent)
        assert f"`~/{where}`" in comment
        assert str(failing.repo.parent) not in comment
        assert "add build1-1.txt" in _run_commands(failing, comment)

    def test_without_any_commit(self, failing):
        failing.agent_commits = 0
        failing.build()
        assert (self.folder / NAME).exists()
        comment = _comments(failing)[-1]
        assert "still in `~/" in comment and "is kept" not in comment
        assert "git worktree add" not in comment

    @pytest.mark.parametrize("commits", [0, 2])
    def test_next_build_and_prune_leave_them_alone(self, failing, commits):
        failing.agent_commits = commits
        if not self.isolated:
            pytest.skip(
                "without isolation, the next build resets the checkout, as the comment says"
            )
        failing.build()
        first = failing.last_commit if commits else ""
        for state in ("MERGED", "CLOSED"):
            failing.pr_states[BRANCH] = [state]
            failing.prune()
            assert (self.folder / NAME).exists()

        failing.leave_edits = lambda repo_dir: None
        failing.agent_commits = 1
        failing.build()

        aside = self.folder.with_name(f"{self.folder.name}-unsaved-1")
        assert (aside / NAME).read_text() == "half done\n"
        assert (aside / "README.md").read_text() == "changed\n"
        old = f"{BRANCH}-failed-{first[:7]}" if commits else f"{BRANCH}-unsaved-1"
        assert _git(aside, "branch", "--show-current") == old
        assert failing.branches().keys() == {BRANCH, old}
        assert not commits or failing.branches()[old] == first
        assert failing.branches()[BRANCH] == failing.last_commit != first
        failing.prune()
        assert (aside / NAME).exists()

    def test_next_build_saves_them_if_it_can(self, failing):
        if not self.isolated:
            pytest.skip(
                "without isolation, the next build resets the checkout, as the comment says"
            )
        failing.build()
        os.unlink(self.locks[0])
        failing.leave_edits = lambda repo_dir: None
        failing.build()
        [kept] = [name for name in failing.branches() if "-failed-" in name]
        assert _show(failing, NAME, kept) == "half done"


def test_edits_of_a_crashed_build_are_saved_by_the_next_one(failing, monkeypatch):
    if failing.cfg.implement_isolation != "worktree":
        pytest.skip("a crashed build without isolation leaves the checkout to its owner")
    with monkeypatch.context() as patch:
        patch.setattr(implement_issue, "is_branch_empty", lambda *a: 1 / 0)
        with pytest.raises(implement_issue.SystemicError):
            failing.build()
    failing.leave_edits = lambda repo_dir: None
    failing.build()
    [kept] = [name for name in failing.branches() if "-failed-" in name]
    assert _show(failing, NAME, kept) == "half done"


class TestSaveEdits:
    @pytest.fixture(autouse=True)
    def on_branch(self, world):
        implement_issue.create_branch(ISSUE, world.repo)

    def _refused(self, world, match):
        before = _git(world.repo, "status", "--porcelain", "--ignored")
        with pytest.raises(UnsavedEditsError, match=match):
            save_edits(world.repo, BRANCH)
        assert _git(world.repo, "status", "--porcelain", "--ignored") == before

    def test_repo_inside(self, world):
        """`git add` would store only a link to its last commit."""
        (world.repo / "inner").mkdir()
        _git(world.repo / "inner", "init", "-q")
        world.commit(world.repo / "inner", "a.txt")
        self._refused(world, "repo inside")

    def test_other_branch_checked_out(self, world):
        (world.repo / "a.txt").write_text("a\n")
        _git(world.repo, "checkout", "-q", "-b", "other")
        self._refused(world, "not checked out")

    def test_detached_head(self, world):
        (world.repo / "a.txt").write_text("a\n")
        _git(world.repo, "checkout", "-q", "--detach")
        self._refused(world, "not checked out")

    def test_commits_on_no_branch(self, world):
        """Nothing is uncommitted, but removing the worktree would lose the commit."""
        _git(world.repo, "checkout", "-q", "--detach")
        world.commit(world.repo, "a.txt")
        self._refused(world, "on no branch")
        _git(world.repo, "branch", "found")
        assert save_edits(world.repo, BRANCH) == ""

    def test_nothing_to_save(self, world):
        head = _git(world.repo, "rev-parse", "HEAD")
        assert save_edits(world.repo, BRANCH) == ""
        assert _git(world.repo, "rev-parse", "HEAD") == head

    def test_not_a_repo(self, tmp_path):
        for folder in (tmp_path, tmp_path / "gone"):
            with pytest.raises(UnsavedEditsError):
                save_edits(folder, BRANCH)

    def _save_names(self, world) -> set[bytes]:
        assert save_edits(world.repo, BRANCH)
        out = subprocess.run(
            ["git", "ls-tree", "-r", "-z", "--name-only", BRANCH],
            cwd=world.repo,
            capture_output=True,
            check=True,
        ).stdout
        assert has_edits(world.repo) is False
        return set(out.split(b"\0"))

    def test_odd_file_names(self, world):
        names = [":(top)x", "*.txt", "a\nb", " lead", "q\"uote'", "tab\t"]
        for name in names:
            (world.repo / name).write_text("x\n")
        assert {n.encode() for n in names} <= self._save_names(world)

    def test_file_name_that_is_not_utf8(self, world):
        try:
            with open(os.fsencode(world.repo) + b"/latin-\xfc", "w") as file:
                file.write("x\n")
        except OSError as exc:
            if exc.errno != errno.EILSEQ:
                raise
            pytest.skip("this file system allows only UTF-8 names, as on macOS")
        assert b"latin-\xfc" in self._save_names(world)

    def test_from_a_subfolder(self, world):
        (world.repo / "sub").mkdir()
        (world.repo / "sub" / "a.txt").write_text("a\n")
        (world.repo / "b.txt").write_text("b\n")
        assert save_edits(world.repo / "sub", BRANCH)
        assert {"sub/a.txt", "b.txt"} <= _files(world)

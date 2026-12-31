"""No path through AutoLoop deletes work that exists nowhere else (#748).

Every path that removes or resets a folder runs against the same kinds of work, in real git repos
with a local bare remote. Only gh, the agent and its reviewer are fakes. Afterwards, the content
must still be in a file, or in a commit that a branch, a stash or a worktree's HEAD has.
"""

import copy
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from autoloop import implement_issue, prune, shell
from autoloop.unfinished import mark_unfinished
from autoloop.unsaved import unsaved_work
from tests.test_failed_builds import BRANCH, DAY, ISSUE, World, _git

WORK = "only here — über\n"


def _write(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(WORK, encoding="utf-8")


def _repo_with_a_commit(folder: Path) -> None:
    """Make a repo whose last commit deleted the file with WORK."""
    folder.mkdir(exist_ok=True)
    _git(folder, "init", "-q")
    _write(folder / "inner.txt")
    _git(folder, "add", "inner.txt")
    _git(folder, "commit", "-q", "-m", "inner")
    _git(folder, "rm", "-q", "inner.txt")
    _git(folder, "commit", "-q", "-m", "delete it")


def _remove_tracked_folder(folder: Path) -> None:
    (folder / "dir" / "a.txt").unlink()
    (folder / "dir").rmdir()


# --- The kinds of work. Each function leaves WORK in *folder*; *tracked* is a committed file. ---


def untracked_file(world, folder, tracked):
    _write(folder / "notes.txt")


def untracked_folder(world, folder, tracked):
    _write(folder / "new" / "deep" / "notes.txt")


def untracked_with_status_off(world, folder, tracked):
    _git(world.repo, "config", "status.showUntrackedFiles", "no")
    _write(folder / "notes.txt")


def repo_inside(world, folder, tracked):
    inner = folder / "inner"
    inner.mkdir()
    _git(inner, "init", "-q")
    _write(inner / "a.txt")
    _git(inner, "add", "a.txt")
    _git(inner, "commit", "-q", "-m", "inner")


def tracked_edit(world, folder, tracked):
    _write(folder / tracked)


def staged_file(world, folder, tracked):
    _write(folder / "staged.txt")
    _git(folder, "add", "staged.txt")


def staged_then_changed(world, folder, tracked):
    staged_file(world, folder, tracked)
    (folder / "staged.txt").write_text("a later version\n")


def staged_then_deleted(world, folder, tracked):
    staged_file(world, folder, tracked)
    (folder / "staged.txt").unlink()


def staged_then_undone(world, folder, tracked):
    """The file is again as in the last commit, so `git diff HEAD` doesn't list it."""
    before = (folder / tracked).read_bytes()
    _write(folder / tracked)
    _git(folder, "add", tracked)
    (folder / tracked).write_bytes(before)


def stash(world, folder, tracked):
    _write(folder / tracked)
    _git(folder, "stash", "push", "-q")


def skip_worktree_edit(world, folder, tracked):
    _git(folder, "update-index", "--skip-worktree", tracked)
    _write(folder / tracked)


def assume_unchanged_edit_in_a_sparse_checkout(world, folder, tracked):
    _git(folder, "sparse-checkout", "set", "--no-cone", "/*", "!/dir/")
    assume_unchanged_edit(world, folder, tracked)


def assume_unchanged_edit(world, folder, tracked):
    _git(folder, "update-index", "--assume-unchanged", tracked)
    _write(folder / tracked)
    (folder / "other.txt").write_text("so that there is something to stash\n")
    _git(folder, "add", "other.txt")


def untracked_in_submodule(world, folder, tracked):
    _git(folder, "submodule", "--quiet", "update", "--init")
    _write(folder / "sub" / "notes.txt")


def commit_in_submodule(world, folder, tracked):
    untracked_in_submodule(world, folder, tracked)
    _git(folder / "sub", "checkout", "-q", "-b", "mine")
    _git(folder / "sub", "add", "notes.txt")
    _git(folder / "sub", "commit", "-q", "-m", "mine")
    _git(folder / "sub", "checkout", "-q", "--detach", "origin/HEAD")


def detached_commit_in_submodule(world, folder, tracked):
    """The usual state of a submodule is a detached HEAD. Here, git also moves it along."""
    _git(world.repo, "config", "submodule.recurse", "true")
    untracked_in_submodule(world, folder, tracked)
    _git(folder / "sub", "checkout", "-q", "--detach")
    _git(folder / "sub", "add", "notes.txt")
    _git(folder / "sub", "commit", "-q", "-m", "mine")


def commit_in_deinitialized_submodule(world, folder, tracked):
    commit_in_submodule(world, folder, tracked)
    _git(folder, "submodule", "--quiet", "deinit", "sub")


def detached_commit_in_deinitialized_submodule(world, folder, tracked):
    commit_in_submodule(world, folder, tracked)
    _git(folder / "sub", "checkout", "-q", "--detach", "mine")
    _git(folder / "sub", "branch", "-q", "-D", "mine")
    _git(folder, "submodule", "--quiet", "deinit", "--force", "sub")


def commit_in_removed_submodule(world, folder, tracked):
    commit_in_submodule(world, folder, tracked)
    _git(folder, "rm", "-q", "sub")
    _git(folder, "commit", "-q", "-m", "remove the submodule")


def file_in_a_submodule_that_is_not_checked_out(world, folder, tracked):
    if (folder / "sub" / ".git").exists():
        _git(folder, "submodule", "--quiet", "deinit", "sub")
    _write(folder / "sub" / "notes.txt")


def submodule_replaced_by_file(world, folder, tracked):
    (folder / "sub").exists() and (folder / "sub").rename(world.repo.parent / "old-sub")
    _write(folder / "sub")


def tag_in_submodule(world, folder, tracked):
    commit_in_submodule(world, folder, tracked)
    _git(folder / "sub", "tag", "mine-too", "mine")
    _git(folder / "sub", "branch", "-q", "-D", "mine")


def untracked_in_a_worktree_inside(world, folder, tracked):
    _git(folder, "worktree", "add", "-q", "-b", "inside", str(folder / "inside"), "main")
    _write(folder / "inside" / "notes.txt")


def extra_commit(world, folder, tracked):
    _write(folder / "extra.txt")
    _git(folder, "add", "extra.txt")
    _git(folder, "commit", "-q", "-m", "extra")


def old_extra_commit(world, folder, tracked):
    world.commit(folder, "extra.txt", age=31 * DAY)
    _write(folder / "extra.txt")
    env = {**os.environ, "GIT_COMMITTER_DATE": _git(folder, "log", "-1", "--format=%cD")}
    amend = ["git", "commit", "-q", "-a", "--amend", "--no-edit"]
    subprocess.run(amend, cwd=folder, env=env, check=True)


def merge_in_progress(world, folder, tracked):
    start = _git(folder, "rev-parse", "--abbrev-ref", "HEAD")
    _git(folder, "checkout", "-q", "-b", "side")
    (folder / tracked).write_text("theirs\n")
    _git(folder, "commit", "-q", "-a", "-m", "theirs")
    _git(folder, "checkout", "-q", start)
    (folder / tracked).write_text("ours\n")
    _git(folder, "commit", "-q", "-a", "-m", "ours")
    assert subprocess.run(["git", "merge", "side"], cwd=folder, capture_output=True).returncode
    _write(folder / tracked)


def staged_then_deleted_in_a_merge(world, folder, tracked):
    merge_in_progress(world, folder, tracked)
    (folder / tracked).write_text("half resolved\n")
    staged_then_deleted(world, folder, tracked)


def rebase_with_autostash(world, folder, tracked):
    extra_commit(world, folder, tracked)
    (folder / "extra.txt").write_text("in the commit\n")
    _git(folder, "commit", "-q", "-a", "--amend", "--no-edit")
    _write(folder / tracked)
    rebase = ["git", "rebase", "--autostash", "--exec", "false", "HEAD~1"]
    assert subprocess.run(rebase, cwd=folder, capture_output=True).returncode


def detached_commit(world, folder, tracked):
    _git(folder, "checkout", "-q", "--detach")
    extra_commit(world, folder, tracked)


def file_replaced_by_folder(world, folder, tracked):
    (folder / tracked).unlink()
    _write(folder / tracked / "new.txt")


def file_replaced_by_folder_and_partly_staged(world, folder, tracked):
    file_replaced_by_folder(world, folder, tracked)
    (folder / tracked / "staged.txt").write_text("staged\n")
    _git(folder, "add", f"{tracked}/staged.txt")


def file_replaced_by_staged_folder(world, folder, tracked):
    """`git checkout` deletes it on the way to a branch that doesn't have the file."""
    file_replaced_by_folder(world, folder, tracked)
    _git(folder, "add", f"{tracked}/new.txt")


def folder_replaced_by_staged_file(world, folder, tracked):
    folder_replaced_by_file(world, folder, tracked)
    _git(folder, "add", "dir")


def file_replaced_by_folder_with_status_off(world, folder, tracked):
    _git(world.repo, "config", "status.showUntrackedFiles", "no")
    file_replaced_by_folder(world, folder, tracked)


def hidden_file_replaced_by_folder(world, folder, tracked):
    _git(folder, "update-index", "--assume-unchanged", tracked)
    file_replaced_by_folder(world, folder, tracked)
    (folder / "other.txt").write_text("so that there is something to stash\n")
    _git(folder, "add", "other.txt")


def file_replaced_by_symlink(world, folder, tracked):
    (folder / tracked).unlink()
    (folder / tracked).symlink_to(WORK.strip())


def file_replaced_by_repo(world, folder, tracked):
    (folder / tracked).unlink()
    _repo_with_a_commit(folder / tracked)


def file_replaced_by_committed_repo(world, folder, tracked):
    """`git status` says that all is clean, and `git checkout` deletes the repo."""
    file_replaced_by_repo(world, folder, tracked)
    _git(folder, "checkout", "-q", "-B", _git(folder, "branch", "--show-current") + "-mine")
    _git(folder, "-c", "advice.addEmbeddedRepo=false", "commit", "-q", "-a", "-m", "a repo")


def folder_replaced_by_file(world, folder, tracked):
    _remove_tracked_folder(folder)
    _write(folder / "dir")


def folder_replaced_by_symlink(world, folder, tracked):
    _remove_tracked_folder(folder)
    (folder / "dir").symlink_to(WORK.strip())


def folder_made_a_repo(world, folder, tracked):
    """The files in it are still tracked, so git status says nothing about the repo."""
    _repo_with_a_commit(folder / "dir")


def folder_made_a_repo_and_not_tracked(world, folder, tracked):
    _git(folder, "rm", "-r", "-q", "--cached", "dir")
    _git(folder / "dir", "init", "-q")
    _write(folder / "dir" / "a.txt")


def not_tracked_any_more_and_edited(world, folder, tracked):
    _git(folder, "rm", "-q", "--cached", tracked)
    _write(folder / tracked)


def intent_to_add(world, folder, tracked):
    untracked_file(world, folder, tracked)
    _git(folder, "add", "--intent-to-add", "notes.txt")


def edit_outside_a_sparse_checkout(world, folder, tracked):
    _git(folder, "sparse-checkout", "set", "--no-cone", "/*", "!/dir/")
    _write(folder / "dir" / "a.txt")


def hidden_edit_outside_a_sparse_checkout(world, folder, tracked):
    _git(world.repo, "config", "sparse.expectFilesOutsideOfPatterns", "true")
    edit_outside_a_sparse_checkout(world, folder, tracked)


def untracked_outside_a_sparse_checkout(world, folder, tracked):
    _git(folder, "sparse-checkout", "set", "--no-cone", "/*", "!/dir/")
    _write(folder / "dir" / "notes.txt")


def locked_worktree(world, folder, tracked):
    untracked_file(world, folder, tracked)
    if folder != world.repo:
        _git(world.repo, "worktree", "lock", "--reason", "my disk", str(folder))


KINDS = [
    untracked_file,
    untracked_folder,
    untracked_with_status_off,
    repo_inside,
    tracked_edit,
    staged_file,
    staged_then_changed,
    staged_then_deleted,
    staged_then_undone,
    stash,
    skip_worktree_edit,
    assume_unchanged_edit,
    untracked_in_submodule,
    commit_in_submodule,
    extra_commit,
    old_extra_commit,
    merge_in_progress,
    staged_then_deleted_in_a_merge,
    rebase_with_autostash,
    detached_commit,
    locked_worktree,
    file_replaced_by_folder,
    file_replaced_by_folder_and_partly_staged,
    file_replaced_by_staged_folder,
    folder_replaced_by_staged_file,
    file_replaced_by_folder_with_status_off,
    hidden_file_replaced_by_folder,
    file_replaced_by_symlink,
    file_replaced_by_repo,
    file_replaced_by_committed_repo,
    folder_replaced_by_file,
    folder_replaced_by_symlink,
    folder_made_a_repo,
    folder_made_a_repo_and_not_tracked,
    not_tracked_any_more_and_edited,
    intent_to_add,
    edit_outside_a_sparse_checkout,
    hidden_edit_outside_a_sparse_checkout,
    assume_unchanged_edit_in_a_sparse_checkout,
    untracked_outside_a_sparse_checkout,
    detached_commit_in_submodule,
    tag_in_submodule,
    untracked_in_a_worktree_inside,
    commit_in_deinitialized_submodule,
    detached_commit_in_deinitialized_submodule,
    commit_in_removed_submodule,
    file_in_a_submodule_that_is_not_checked_out,
    submodule_replaced_by_file,
]


# --- The paths that delete. Each function runs *leave* in the folder that is at risk. ---


def _build_with_pr(world, state: str) -> Path:
    if not getattr(world, "is_built", False):
        assert world.build() is True
    world.pr_states[BRANCH] = [state]
    world.issue_state = "CLOSED"
    return world.ctx.worktree_dir / BRANCH


def prune_merged(world, leave):
    leave(_build_with_pr(world, "MERGED"))
    world.prune()


def prune_closed(world, leave):
    leave(_build_with_pr(world, "CLOSED"))
    world.prune()


def prune_marked(world, leave):
    """A person opened the PR, so the mark of a failed build is still there."""
    folder = _build_with_pr(world, "MERGED")
    mark_unfinished(BRANCH, 42, world.repo)
    leave(folder)
    if not unsaved_work(folder):
        _git(world.repo, "worktree", "remove", str(folder))  # only the branch is left
    world.prune()


def prune_from_implement(world, leave):
    leave(_build_with_pr(world, "MERGED"))
    world.no_ready_issues = True
    implement_issue.main(ctx=world.ctx)


def after_auto_merge(world, leave):
    leave(_build_with_pr(world, "MERGED"))
    implement_issue.remove_merged_worktree(world.ctx, world.ctx.worktree_dir / BRANCH, BRANCH)


def rebuild(world, leave):
    leave(_build_with_pr(world, "CLOSED"))
    world.prune()
    world.build()


def rebuild_after_merge(world, leave):
    leave(_build_with_pr(world, "MERGED"))
    world.prune()
    world.build()


def rebuild_marked(world, leave):
    folder = _build_with_pr(world, "CLOSED")
    mark_unfinished(BRANCH, 42, world.repo)
    leave(folder)
    world.build()
    world.issue_state = "CLOSED"
    world.prune()


def build_without_isolation(world, leave):
    leave(world.repo)
    try:
        world.build()
    except implement_issue.SystemicError:
        pass


def failed_build(world, leave):
    world.approved = False
    world.leave_edits = leave
    world.build()


def finished_build(world, leave):
    world.leave_edits = leave
    assert world.build() is True


def test_gate(world, leave):
    """The gate takes the agent's files away and runs the tests, which must then fail."""
    log = world.repo.parent / "runs.log"
    world.cfg.test_pattern = "tests/*"
    world.cfg.verify_cmd = f"echo run >> '{log}'; test -e build1-0.txt || test -L build1-0.txt"

    def agent(folder):
        (folder / "tests").mkdir()
        world.commit(folder, "tests/test_fox.txt")
        leave(folder)

    world.leave_edits = agent
    if world.build():
        assert log.read_text() == "run\n" * 2  # once as it is, once without the agent's files
    else:
        # A folder in the place of the agent's file can't be taken away.
        assert log.read_text() == "run\n"
        [reason] = [c[-1] for c in world.gh_calls if "Mutation gate error" in c[-1]]
        assert "isn't committed itself" in reason


test_gate.__test__ = False


IN_WORKTREE = [
    prune_merged,
    prune_closed,
    prune_marked,
    prune_from_implement,
    after_auto_merge,
    rebuild,
    rebuild_after_merge,
    rebuild_marked,
]
IN_BOTH = [failed_build, finished_build, test_gate]
PATHS = [
    *((path, "worktree") for path in [*IN_WORKTREE, *IN_BOTH]),
    *((path, "off") for path in [build_without_isolation, *IN_BOTH]),
]


@pytest.fixture()
def make_world(tmp_path, monkeypatch):
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "Test Bot")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "bot@example.com")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    # Submodules from a local folder are off by default.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.file.allow")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "always")
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)
    monkeypatch.setattr(implement_issue, "_refresh_review_queue_safely", lambda: None)
    monkeypatch.setattr(implement_issue, "get_top_ready_issue", lambda exclude=(): None)

    def make(isolation: str, folder: Path = tmp_path) -> World:
        return World(folder, monkeypatch, isolation)

    return make


def _add_submodule(world) -> None:
    """Put a submodule on the default branch, on both sides, without a push."""
    source = world.repo.parent / "source"
    source.mkdir()
    _git(source, "init", "-q")
    world.commit(source, "s.txt")
    _git(world.repo, "submodule", "--quiet", "add", str(source), "sub")
    _git(world.repo, "commit", "-q", "-m", "add a submodule")
    _publish(world)


def _add_folder(world) -> None:
    """Put the folder `dir`, with one file, on the default branch."""
    (world.repo / "dir").mkdir()
    world.commit(world.repo, "dir/a.txt")
    _publish(world)


def _publish(world) -> None:
    """Bring the default branch to the remote, without a push."""
    _git(world.origin, "fetch", "-q", str(world.repo), "main:main")
    _git(world.repo, "fetch", "-q")


def _is_in_a_file(root: Path) -> bool:
    for folder, dirs, files in os.walk(root):
        for path in (Path(folder) / name for name in [*files, *dirs]):
            if path.is_symlink():
                if os.readlink(path) == WORK.strip():
                    return True
            elif path.is_file() and WORK.encode() in path.read_bytes():
                return True
        dirs[:] = [d for d in dirs if d not in (".git", "origin.git")]
    return False


def _is_in_git(root: Path) -> bool:
    """Look in every repo below *root*, also in the submodules that a worktree keeps.

    That is every commit that a ref or the HEAD of a worktree has, the index of each worktree that
    is still there, and the edits that an unfinished `git rebase --autostash` holds.
    """
    for folder, _, files in os.walk(root):
        git_dir = Path(folder)
        if "HEAD" not in files or not (git_dir / "objects").is_dir():
            continue  # not a git folder. A linked worktree has no objects of its own

        def git(*args, where=folder, **kwargs) -> bytes:
            # The settings of a removed submodule name a folder that is gone.
            cmd = ["git", "--git-dir", where, "--work-tree", where, *args]
            return subprocess.run(cmd, cwd=root, capture_output=True, **kwargs).stdout

        worktrees = [git_dir, *git_dir.glob("worktrees/*")]
        names = ("HEAD", "rebase-merge/autostash")
        heads = [w / name for w in worktrees for name in names if (w / name).exists()]
        detached = [text for text in (h.read_text().strip() for h in heads) if "ref:" not in text]
        # Only the newest stash is behind a ref. The others are in its reflog.
        stashes = git("log", "-g", "--format=%H", "refs/stash", "--").decode().split()
        listed = git("rev-list", "--objects", "--all", *detached, *stashes)
        found = [line.split()[0] for line in listed.splitlines()]
        for worktree in worktrees:
            entries = git("ls-files", "--stage", where=str(worktree)).splitlines()
            found += [entry.split()[1] for entry in entries if entry[:6] != b"160000"]
        # Not `git grep`, which doesn't look at symlinks.
        if WORK.strip().encode() in git("cat-file", "--batch", input=b"\n".join(found) + b"\n"):
            return True
    return False


def _is_there(world) -> bool:
    return _is_in_a_file(world.repo.parent) or _is_in_git(world.repo.parent)


def replace_folder(folder: Path, source: Path) -> None:
    """Make *folder* a copy of *source*. `shutil.copytree` needs five times as long as `cp`."""
    if folder.exists():
        shutil.rmtree(folder)
    subprocess.run(["cp", "-a", str(source), str(folder)], check=True)


class Starts:
    """What the tests below start with. Half of their time went into making it again and again.

    The first test that needs a start makes it, with a real build. Each test gets its own copy, all
    in the same place, because git and AutoLoop write down the full paths.
    """

    def __init__(self, folder: Path):
        self.folder, self.place = folder, folder / "world"
        self.saved: dict[tuple, tuple[Path, dict]] = {}

    def get(self, make_world, *key) -> World:
        if key not in self.saved:
            self.saved[key] = self._make(make_world, *key)
        saved, state = self.saved[key]
        replace_folder(self.place, saved)
        world = make_world(key[0], self.place)
        vars(world).update(copy.deepcopy(state))
        # The index has the inode and the times of each file. `git status` writes the new ones.
        for folder in [world.repo, *([world.ctx.worktree_dir / BRANCH] if world.is_built else [])]:
            assert _git(folder, "status", "--porcelain") == ""
        return world

    def _make(self, make_world, isolation, has_submodule, is_built) -> tuple[Path, dict]:
        if self.place.exists():
            shutil.rmtree(self.place)
        self.place.mkdir()
        world = make_world(isolation, self.place)
        _add_folder(world)
        if has_submodule:
            _add_submodule(world)
        if is_built:
            assert world.build() is True
        saved = self.folder / f"start-{len(self.saved)}"
        replace_folder(saved, self.place)
        names = ("gh_calls", "pr_states", "pr_heads", "builds", "last_commit")
        state = {name: value for name, value in vars(world).items() if name in names}
        return saved, {**state, "is_built": is_built}


@pytest.fixture(scope="module")
def starts(tmp_path_factory):
    return Starts(tmp_path_factory.mktemp("starts"))


@pytest.mark.parametrize("kind", KINDS, ids=lambda f: f.__name__)
@pytest.mark.parametrize(("path", "isolation"), PATHS, ids=lambda p: getattr(p, "__name__", p))
def test_work_is_still_there(make_world, starts, path, isolation, kind):
    world = starts.get(make_world, isolation, "submodule" in kind.__name__, path in IN_WORKTREE)
    left = []

    def leave(folder: Path) -> None:
        if left:
            return  # the agent leaves work only in the first build
        # In a build, the file that is both committed and edited is the agent's own.
        own = "build1-0.txt"
        kind(world, folder, own if (folder / own).exists() else "README.md")
        left.append(_is_there(world))

    path(world, leave)

    assert left == [True]
    assert _is_there(world)


# --- What a person sees, and what still gets cleaned up ---


@pytest.fixture()
def world(make_world):
    return make_world("worktree")


@pytest.fixture()
def off(make_world):
    return make_world("off")


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_kept_worktree_is_listed_with_its_file_names(world, capsys, state):
    folder = _build_with_pr(world, state)
    for name in ("a.txt", "b.txt", "c.txt", "d.txt"):
        _write(folder / name)

    for dry_run in (True, False):
        assert prune.main(world.ctx, world.cfg, dry_run=dry_run) == 0

        out = capsys.readouterr().out
        review = out[out.index("Needs human review:") :]
        assert f"PR {state}, unsaved work: a.txt, b.txt, c.txt and 1 more" in review
        assert "0 removed" in out or "0 would remove" in out
        assert folder.exists() and BRANCH in world.branches()


@pytest.mark.parametrize("ignored", [True, False])
def test_clean_worktree_is_still_removed(world, ignored):
    """Also with ignored files, and with the bytecode that a test run leaves."""
    if ignored:
        (world.repo / ".git" / "info" / "exclude").write_text(".venv/\n")
    folder = _build_with_pr(world, "MERGED")
    if ignored:
        _write(folder / ".venv" / "lib.py")
    _write(folder / "pkg" / "__pycache__" / "fox.cpython-313.pyc")

    items = world.prune()

    assert items[BRANCH].removed
    assert not folder.exists() and world.branches() == {}


def test_clean_worktree_with_a_submodule_is_still_removed(world):
    _add_submodule(world)
    folder = _build_with_pr(world, "MERGED")
    _git(folder, "submodule", "--quiet", "update", "--init")
    assert world.prune()[BRANCH].removed


def test_clean_worktree_with_a_deinitialized_submodule_is_still_removed(world):
    _add_submodule(world)
    folder = _build_with_pr(world, "MERGED")
    _git(folder, "submodule", "--quiet", "update", "--init")
    _git(folder, "submodule", "--quiet", "deinit", "sub")
    assert world.prune()[BRANCH].removed
    assert not folder.exists()


def test_commits_of_a_deinitialized_submodule_stop_the_build(world, monkeypatch, capsys):
    """Git refuses to move such a worktree."""
    _add_submodule(world)
    folder = _build_with_pr(world, "CLOSED")
    commit_in_deinitialized_submodule(world, folder, "")

    assert "sub: commits that are not on its remote" in world.prune()[BRANCH].reason
    _batch(world, monkeypatch, ISSUE, OTHER)

    assert "#42 can't be built" in capsys.readouterr().out
    assert _is_there(world)


def test_worktree_whose_folder_is_gone_does_not_stop_prune(world):
    folder = _build_with_pr(world, "MERGED")
    folder.rename(folder.with_name("moved"))
    assert world.prune()[BRANCH].removed


def test_edit_after_a_closed_pr_is_on_a_local_branch_that_never_expires(world):
    folder = _build_with_pr(world, "CLOSED")
    first = world.last_commit
    _write(folder / "README.md")
    _write(folder / "notes.txt")

    world.prune()
    assert world.build() is True

    [name] = [name for name in world.branches() if name != BRANCH]
    assert name == f"{BRANCH}-local-{world.branches()[name][:7]}"
    assert _git(world.repo, "rev-parse", f"{name}~1") == first
    assert "before the next build" in _git(world.repo, "log", "-1", "--format=%s", name)
    for path in ("README.md", "notes.txt"):
        assert _git(world.repo, "show", f"{name}:{path}") == WORK.strip()
    assert "autoloopissue" not in (world.repo / ".git" / "config").read_text()
    # The new build started clean, from the default branch.
    assert _git(world.repo, "rev-list", "--count", f"origin/main..{BRANCH}") == "2"
    assert _git(folder, "status", "--porcelain") == ""

    world.age_branch(name, 400)
    assert world.prune()[name].needs_review
    assert name in world.branches()


def _batch(world, monkeypatch, *issues) -> None:
    waiting = list(issues)
    monkeypatch.setattr(implement_issue, "open_pr_block_reason", lambda number: None)
    monkeypatch.setattr(
        implement_issue, "get_top_ready_issue", lambda exclude=(): waiting.pop(0) if waiting else 0
    )
    implement_issue.main(ctx=world.ctx, max_issues=5)


OTHER = {**ISSUE, "number": 43, "title": "feat: feed the fox"}


@pytest.mark.parametrize("reason", ["", "my disk"])
def test_locked_worktree_fails_only_its_own_issue(world, monkeypatch, capsys, reason):
    folder = _build_with_pr(world, "CLOSED")
    _git(world.repo, "worktree", "lock", "--reason", reason, str(folder))
    first = world.last_commit
    world.gh_calls.clear()

    _batch(world, monkeypatch, ISSUE, OTHER)

    out = capsys.readouterr().out
    assert f"#42 can't be built: the worktree {folder} is still in use" in out
    assert f"it is locked ({reason})" in out if reason else "it is locked" in out
    assert "Implemented 1 issue(s), 1 failed" in out
    assert world.branches()[BRANCH] == first
    assert "autoloop/43-feat-feed-the-fox" in world.branches()
    [comment] = [c for c in world.gh_calls if c[:4] == ["gh", "issue", "comment", "42"]]
    assert "was not built" in comment[-1] and "git worktree unlock" in comment[-1]
    edits = [c for c in world.gh_calls if c[:4] == ["gh", "issue", "edit", "42"]]
    assert "needs-human" in edits[-1]


def test_branch_that_cannot_be_renamed_fails_only_its_own_issue(world, monkeypatch, capsys):
    monkeypatch.setattr(shell, "_GIT_LOCK_SECONDS", 0.5)  # nobody deletes the lock file
    folder = _build_with_pr(world, "CLOSED")
    _git(world.repo, "worktree", "remove", str(folder))
    first = world.last_commit
    (world.repo / ".git" / "refs" / "heads" / f"{BRANCH}.lock").touch()

    _batch(world, monkeypatch, ISSUE, OTHER)

    out = capsys.readouterr().out
    assert "#42 can't be built: its old branch is in the way" in out
    assert "Implemented 1 issue(s), 1 failed" in out
    assert world.branches()[BRANCH] == first
    [comment] = [c[-1] for c in world.gh_calls if "was not built" in c[-1]]
    assert "The branch of an earlier build" in comment and "Folder" not in comment


@pytest.mark.parametrize("kind", [rebase_with_autostash, untracked_in_submodule])
def test_worktree_that_cannot_be_moved_fails_only_its_own_issue(world, monkeypatch, capsys, kind):
    """Git can't rename a branch during a rebase, or move a worktree with submodules."""
    _add_submodule(world)
    folder = _build_with_pr(world, "CLOSED")
    kind(world, folder, "README.md")

    _batch(world, monkeypatch, ISSUE, OTHER)

    out = capsys.readouterr().out
    assert "#42 can't be built" in out and "Implemented 1 issue(s), 1 failed" in out
    assert implement_issue.unsaved_work(folder)
    assert _is_there(world)
    # The issue can be built again once the worktree is gone.
    _git(world.repo, "worktree", "remove", "--force", str(folder))
    assert world.build() is True


def test_kept_worktree_does_not_stop_the_next_build(world):
    folder = _build_with_pr(world, "CLOSED")
    repo_inside(world, folder, "")
    for _ in range(2):
        assert world.build() is True
    aside = folder.with_name(f"{folder.name}-unsaved-1")
    assert (aside / "inner" / "a.txt").read_text(encoding="utf-8") == WORK
    assert len(list(folder.parent.iterdir())) == 2
    world.prune()
    assert (aside / "inner" / "a.txt").exists()


def test_successful_build_says_what_it_left(world, capsys):
    world.leave_edits = lambda folder: _write(folder / "forgotten.txt")
    world.build()
    name = f"{BRANCH}-leftover-{world.last_commit[:7]}"
    assert f"They are on the branch {name}" in capsys.readouterr().out
    assert _git(world.repo, "show", f"{name}:forgotten.txt") == WORK.strip()


class TestWithoutIsolation:
    def test_edits_are_in_a_stash_that_the_output_names(self, off, capsys):
        for name in ("c.txt", "moved.txt", "gone.txt"):
            off.commit(off.repo, name)
        (off.repo / "c.txt").write_text("staged\n")
        _git(off.repo, "add", "c.txt")
        (off.repo / "c.txt").write_text("then changed\n")
        _git(off.repo, "mv", "moved.txt", "new name.txt")
        (off.repo / "gone.txt").unlink()
        staged_file(off, off.repo, "")
        _write(off.repo / "notes.txt")
        _git(off.repo, "update-index", "--assume-unchanged", "README.md")
        _write(off.repo / "README.md")
        before = _git(off.repo, "status", "--porcelain")

        assert off.build() is True

        out = capsys.readouterr().out
        assert "The uncommitted edits in this checkout are in stash" in out
        assert _git(off.repo, "stash", "list").count("\n") == 0
        assert _git(off.repo, "log", "--format=%h", "-1", "refs/stash") in out
        # Not part of the build, and not touched by it.
        assert "staged.txt" not in _git(off.repo, "ls-tree", "-r", "--name-only", BRANCH)
        assert (off.repo / "notes.txt").read_text(encoding="utf-8") == WORK
        assert (off.repo / "README.md").read_text(encoding="utf-8") == WORK
        assert _git(off.repo, "ls-files", "-v", "README.md") == "h README.md"
        _git(off.repo, "stash", "pop", "--index")
        assert _git(off.repo, "status", "--porcelain") == before
        assert (off.repo / "c.txt").read_text() == "then changed\n"

    @pytest.mark.parametrize("kind", [staged_then_undone, staged_then_deleted])
    def test_edit_that_is_only_staged_is_in_the_stash(self, off, kind):
        """Regression: the agent's first commit took it along, and the push made it public."""
        kind(off, off.repo, "README.md")
        staged = _git(off.repo, "diff", "--cached")

        assert off.build() is True

        assert BRANCH in off.remote_branches()
        assert WORK.strip() not in _git(off.origin, "log", "--all", "-p")
        assert _git(off.repo, "status", "--porcelain") == ""
        _git(off.repo, "stash", "apply", "--index")
        assert _git(off.repo, "diff", "--cached") == staged

    def test_nothing_is_stashed_without_edits(self, off, capsys):
        _write(off.repo / "notes.txt")
        off.build()
        assert "stash" not in capsys.readouterr().out
        assert _git(off.repo, "stash", "list") == ""

    @pytest.mark.parametrize(
        "kind",
        [
            file_replaced_by_folder,
            file_replaced_by_folder_and_partly_staged,
            hidden_file_replaced_by_folder,
            file_replaced_by_repo,
            folder_replaced_by_file,
            folder_replaced_by_symlink,
            intent_to_add,
        ],
    )
    def test_build_stops_if_the_stash_would_lose_a_file(self, off, capsys, kind):
        """`git stash` deletes these files and says nothing, or it fails."""
        _add_folder(off)
        kind(off, off.repo, "README.md")
        commands = [("status", "--porcelain", "-uall"), ("ls-files", "-v", "--stage")]
        before = [_git(off.repo, *command) for command in commands]

        with pytest.raises(implement_issue.SystemicError, match="git stash") as error:
            off.build()

        assert "Nothing was changed" in str(error.value)
        assert [_git(off.repo, *command) for command in commands] == before
        assert _git(off.repo, "stash", "list") == "" and off.builds == 0
        assert _is_there(off)
        assert "The uncommitted edits in this checkout are in" not in capsys.readouterr().out

    def test_ignored_file_in_the_place_of_a_tracked_one(self, off):
        (off.repo / ".git" / "info" / "exclude").write_text(".env\n")
        (off.repo / "README.md").unlink()
        _write(off.repo / "README.md" / ".env")
        with pytest.raises(implement_issue.SystemicError, match="README.md/.env"):
            off.build()
        assert (off.repo / "README.md" / ".env").exists()

    def test_other_changes_of_the_kind_of_a_file_are_in_the_stash(self, off, capsys):
        """The files that replace a tracked one are all staged, or git finds them itself."""
        for name in ("link.txt", "run.sh", "config", "crlf.txt"):
            off.commit(off.repo, name)
        _add_folder(off)
        (off.repo / ".gitattributes").write_text("*.txt text eol=crlf\n")
        (off.repo / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
        (off.repo / "link.txt").unlink()
        (off.repo / "link.txt").symlink_to("README.md")
        (off.repo / "run.sh").chmod(0o755)
        (off.repo / "config").unlink()
        _write(off.repo / "config" / "neu — über.txt")
        _remove_tracked_folder(off.repo)
        _write(off.repo / "dir")
        _git(off.repo, "add", ".gitattributes", "config", "dir")
        before = _git(off.repo, "status", "--porcelain")

        assert off.build() is True

        assert "The uncommitted edits in this checkout are in stash" in capsys.readouterr().out
        _git(off.repo, "stash", "pop", "--index")
        assert _git(off.repo, "status", "--porcelain") == before
        assert (off.repo / "dir").read_text(encoding="utf-8") == WORK
        assert (off.repo / "crlf.txt").read_bytes() == b"one\r\ntwo\r\n"

    @pytest.mark.parametrize("kind", [merge_in_progress, detached_commit, rebase_with_autostash])
    def test_build_stops_if_leaving_the_branch_would_lose_work(self, off, kind):
        kind(off, off.repo, "README.md")
        before = _git(off.repo, "status")
        with pytest.raises(implement_issue.SystemicError, match="in progress|on no branch"):
            off.build()
        assert _git(off.repo, "status") == before
        assert off.builds == 0


@pytest.mark.parametrize("to_folder", [True, False])
def test_gate_with_a_committed_change_from_file_to_folder(world, to_folder):
    """The gate brings back the old file, and then the new folder. Or the other way round."""
    _add_folder(world)
    log = world.repo.parent / "runs.log"
    world.cfg.test_pattern = "tests/*"
    new = "README.md/new.txt" if to_folder else "dir"
    world.cfg.verify_cmd = f"echo run >> '{log}'; test -f {new}"

    def agent(folder):
        (folder / "tests").mkdir()
        world.commit(folder, "tests/test_fox.txt")
        if to_folder:
            (folder / "README.md").unlink()
        else:
            _remove_tracked_folder(folder)
        _write(folder / new)
        _git(folder, "add", "-A")
        _git(folder, "commit", "-q", "-m", "change it")

    world.leave_edits = agent
    assert world.build() is True
    assert log.read_text() == "run\n" * 2
    folder = world.ctx.worktree_dir / BRANCH
    assert unsaved_work(folder) == []
    assert (folder / new).read_text(encoding="utf-8") == WORK


def test_a_commit_that_the_open_eval_branch_does_not_have_is_kept(tmp_path, monkeypatch):
    """`eval --publish --pr` adds to the PR's branch on origin, not to the local one."""
    import autoloop.eval as eval_report
    from tests import test_eval as t

    ctx = t._make_split_ctx(tmp_path)
    t._setup_publish_day(ctx, monkeypatch)
    branch = t._EVAL_BRANCH
    t._commit_on_branch(ctx, branch, "pushed.txt", "pushed\n")
    _git(ctx.repo_dir, "push", "-q", "origin", branch)
    _git(ctx.repo_dir, "checkout", "-q", branch)
    _write(ctx.repo_dir / "mine.txt")
    _git(ctx.repo_dir, "add", "mine.txt")
    _git(ctx.repo_dir, "commit", "-q", "-m", "mine")
    mine = _git(ctx.repo_dir, "rev-parse", "HEAD")
    _git(ctx.repo_dir, "checkout", "-q", "main")

    result = subprocess.CompletedProcess([], 0, '[{"state": "OPEN", "url": "u"}]', "")
    real_run = subprocess.run
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **kw: result if cmd[0] == "gh" else real_run(cmd, **kw)
    )
    report = ctx.repo_dir / "EVAL.md"
    report.write_text("# New\n")
    snapshot = ctx.repo_dir / "autoloop" / "eval_snapshots" / "2026-10-02.json"
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_text("{}\n")

    assert "PR updated" in eval_report._publish_via_pr(ctx, snapshot, report, "2026-10-02")

    assert _git(ctx.repo_dir, "rev-parse", branch) == mine
    assert "mine.txt" not in _git(ctx.repo_dir, "ls-tree", "--name-only", f"origin/{branch}")

"""Save edits that nobody committed, before a build removes or resets the folder they are in."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Set
from pathlib import Path

from autoloop.unsaved import (
    GitUnclearError,
    commits_on_no_branch,
    describe_unsaved,
    git_output,
    hidden_edits,
    lock_reason,
    operations_in_progress,
    unsaved_work,
)

WIP_MESSAGE = "wip: uncommitted changes of a failed build"
LEFTOVER_MESSAGE = "wip: uncommitted changes found before the next build"
STAGED_MESSAGE = "wip: staged changes that were changed again later"
STASH_MESSAGE = "autoloop: edits in this checkout before a build"


class UnsavedEditsError(RuntimeError):
    """The edits in a folder can't be saved in a commit, or git can't say if there are any."""


class BlockedWorktreeError(RuntimeError):
    """A worktree is in the way of a build, and can't be used or moved without losing work."""


def _run(args: list[str], cwd: Path, *, ok: tuple[int, ...] = (0,), **kwargs) -> tuple[int, str]:
    """Run git without the repo's hooks. File names that aren't valid UTF-8 survive the trip."""
    cmd = ["git", "-c", "core.hooksPath=/dev/null", *args]
    try:
        result = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
            **kwargs,
        )
    except OSError as exc:
        raise UnsavedEditsError(str(exc)) from exc
    if result.returncode not in ok:
        raise UnsavedEditsError(f"git {args[0]}: {result.stderr.strip()}")
    return result.returncode, result.stdout


def untracked_files(work_dir: Path) -> set[str]:
    """Return the files that git neither tracks nor ignores. A repo inside ends in a slash."""
    _, out = _run(
        ["ls-files", "--others", "--exclude-standard", "--full-name", "-z", ":/"], work_dir
    )
    return {name for name in out.split("\0") if name}


def _find_edits(work_dir: Path, earlier: Set[str] | None) -> tuple[bool, set[str]]:
    """Return whether tracked files changed, and the untracked files that weren't there *earlier*.

    *earlier* is None in a worktree of our own, where every file is the build's.
    """
    changed, _ = _run(["diff", "--quiet", "HEAD"], work_dir, ok=(0, 1))
    new = untracked_files(work_dir)
    if earlier is not None:
        # In a person's checkout. A repo in there can't be saved, but it isn't deleted either.
        new = {name for name in new - earlier if not name.endswith("/")}
    return bool(changed), new


def has_edits(work_dir: Path, earlier: Set[str] | None = None) -> bool:
    """True if the build left edits that aren't committed. See `_find_edits` for *earlier*."""
    changed, new = _find_edits(work_dir, earlier)
    return changed or bool(new)


def save_edits(
    work_dir: Path, branch: str, earlier: Set[str] | None = None, message: str = WIP_MESSAGE
) -> str:
    """Commit the uncommitted edits in *work_dir* to *branch*, which is checked out there.

    Return the commit ID, or "" if there was nothing to save. Ignored files are left out, and no
    hooks run. Raise UnsavedEditsError if anything is, or may be, left behind.
    """
    commit = _commit_edits(work_dir, branch, earlier, message)
    # A worktree of our own is removed or reset next. A person's checkout, with *earlier*, isn't.
    if earlier is None:
        root = Path(_run(["rev-parse", "--show-toplevel"], work_dir)[1].removesuffix("\n"))
        if left := unsaved_work(root):
            raise UnsavedEditsError(describe_unsaved(left))
    return commit


def _commit(work_dir: Path, message: str) -> None:
    """Commit the index. Works without an identity, and even if it equals the last commit."""
    _run(
        ["-c", "user.name=AutoLoop", "-c", "user.email=autoloop@localhost"]
        + ["-c", "commit.gpgSign=false", "commit", "--quiet", "--no-verify", "--allow-empty"]
        + ["-m", message],
        work_dir,
    )


def _has_version_only_in_index(work_dir: Path) -> bool:
    """True if a file was staged and then changed or deleted, so that git has a third version."""

    def changed(*args: str) -> set[str]:
        _, out = _run(["diff", "--name-only", "--no-renames", "-z", *args], work_dir)
        return {name for name in out.split("\0") if name}

    conflicts = changed("--diff-filter=U")
    both = (changed("--cached") & changed()) - conflicts
    if both and conflicts:
        raise UnsavedEditsError("staged files can't be committed before the merge is finished")
    return bool(both)


def _commit_edits(work_dir: Path, branch: str, earlier: Set[str] | None, message: str) -> str:
    changed, new = _find_edits(work_dir, earlier)
    _, head = _run(["symbolic-ref", "--quiet", "HEAD"], work_dir, ok=(0, 1))
    is_on_branch = head.strip() == f"refs/heads/{branch}"
    if not is_on_branch and not _run(["for-each-ref", "--contains", "HEAD"], work_dir)[1]:
        raise UnsavedEditsError("there are commits that are on no branch")
    if not changed and not new:
        return ""
    if repos := sorted(name for name in new if name.endswith("/")):
        raise UnsavedEditsError(f"a git repo inside can't be committed: {repos[0]}")
    if not is_on_branch:
        raise UnsavedEditsError(f"{branch} is not checked out")
    if _has_version_only_in_index(work_dir):
        _commit(work_dir, STAGED_MESSAGE)
    _run(["add", "--update", ":/"], work_dir)
    if new:
        paths = "\0".join(f":(top,literal){name}" for name in sorted(new))
        _run(["add", "--pathspec-from-file=-", "--pathspec-file-nul"], work_dir, input=paths)
    _commit(work_dir, message)
    if has_edits(work_dir, earlier):
        raise UnsavedEditsError("some edits are still not committed")
    return _run(["rev-parse", "HEAD"], work_dir)[1].strip()


def stash_edits(folder: Path) -> str:
    """Put a person's uncommitted edits to tracked files in the stash. Untracked files stay.

    Return a text that says where they are, or "" if there were none. Raise UnsavedEditsError if
    leaving the checked-out branch now would lose something that can't be stashed.
    """
    try:
        folder = Path(git_output(folder, "rev-parse", "--show-toplevel").removesuffix("\n"))
        if blockers := operations_in_progress(folder) + commits_on_no_branch(folder):
            raise UnsavedEditsError(f"{folder} has {' and '.join(blockers)}")
        # `git stash` overwrites a file marked assume-unchanged with the committed version, and
        # doesn't save it. It leaves files marked skip-worktree alone.
        hidden = [name for name, flag in hidden_edits(folder).items() if flag == "h"]
    except (GitUnclearError, OSError, ValueError) as exc:
        raise UnsavedEditsError(f"git can't read {folder}: {exc}") from exc

    def mark(*options: str) -> None:
        for option in options if hidden else ():
            _run(["update-index", "-z", option, "--stdin"], folder, input="\0".join(hidden))

    def last_stash() -> str:
        return _run(["rev-parse", "--verify", "--quiet", "refs/stash"], folder, ok=(0, 1))[1]

    before = last_stash()
    mark("--no-assume-unchanged", "--skip-worktree")
    try:
        _run(["stash", "push", "--quiet", "--message", STASH_MESSAGE], folder)
    finally:
        mark("--no-skip-worktree", "--assume-unchanged")
    if last_stash() == before:
        return ""
    return (
        f'stash@{{0}} ({last_stash()[:7]}, "{STASH_MESSAGE}"). '
        "Get them back with: git stash pop --index"
    )


def keep_detached_commits(folder: Path, branch: str) -> str:
    """Give the commits that only a detached HEAD has a branch. Return its name, or ""."""
    try:
        if not commits_on_no_branch(folder):
            return ""
        commit = git_output(folder, "rev-parse", "HEAD").strip()
        name = f"{branch}-local-{commit[:7]}"
        _run(["branch", name, commit], folder)
    except (GitUnclearError, OSError, ValueError, UnsavedEditsError) as exc:
        logging.warning("Can't tell whether %s has commits that are on no branch: %s", folder, exc)
        return ""
    return name


def move_worktree_aside(wt_path: Path, repo_dir: Path) -> tuple[Path, int]:
    """Move a worktree out of the way of a new build. Return its new folder and its number."""
    number = 1
    while (aside := wt_path.with_name(f"{wt_path.name}-unsaved-{number}")).exists():
        number += 1
    try:
        _run(["worktree", "move", str(wt_path), str(aside)], repo_dir)
    except UnsavedEditsError as exc:
        raise BlockedWorktreeError(str(exc)) from exc
    return aside, number


def check_not_locked(wt_path: Path) -> None:
    """Raise BlockedWorktreeError if somebody locked the worktree at *wt_path*."""
    if reason := lock_reason(wt_path):
        raise BlockedWorktreeError(reason)

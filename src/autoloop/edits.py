"""Save edits that nobody committed, before a build removes or resets the folder they are in."""

from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import Iterator, Set
from pathlib import Path

from autoloop.shell import run_command
from autoloop.unfinished import mark_unfinished
from autoloop.unsaved import (
    GitUnclearError,
    commits_on_no_branch,
    describe_names,
    describe_unsaved,
    git_output,
    hidden_edits,
    lock_reason,
    nested_worktrees,
    operations_in_progress,
    is_bytecode,
    submodule_commits_at_risk,
    same_as_index,
    unsaved_work,
)

WIP_MESSAGE = "wip: uncommitted changes of a failed build"
LEFTOVER_MESSAGE = "wip: uncommitted changes found before the next build"
FINISHED_MESSAGE = "wip: uncommitted changes of a finished build"
STAGED_MESSAGE = "wip: staged changes that were changed again later"
STASH_MESSAGE = "autoloop: edits in this checkout before a build"
CHECK_MESSAGE = "autoloop: files that the tests changed on the default branch"


class UnsavedEditsError(RuntimeError):
    """The edits in a folder can't be saved in a commit, or git can't say if there are any."""


class BlockedWorktreeError(RuntimeError):
    """A worktree is in the way of a build, and can't be used or moved without losing work."""


def _run(args: list[str], cwd: Path, *, ok: tuple[int, ...] = (0,), **kwargs) -> tuple[int, str]:
    """Run git without the repo's hooks. File names that aren't valid UTF-8 survive the trip."""
    cmd = ["git", "-c", "core.hooksPath=/dev/null", *args]
    try:
        # On a signal, git gets the time to remove its lock file, which would block the next build.
        result = run_command(
            cmd,
            own_session=False,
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


def _read(function, *args):
    """Call a function of `unsaved.py`. If git can't say, raise UnsavedEditsError."""
    try:
        return function(*args)
    except (GitUnclearError, OSError, ValueError) as exc:
        raise UnsavedEditsError(f"git can't read {args[0]}: {exc}") from exc


def _changed_files(root: Path) -> set[str]:
    """Return the tracked files that differ from the last commit in more than what git writes."""
    changed = set(_names(root, "diff", "--name-only", "--no-renames", "-z", "HEAD"))
    # A file that was staged and then changed back is only in this list.
    staged = set(_names(root, "diff", "--cached", "--name-only", "--no-renames", "-z"))
    return staged | (changed - _read(same_as_index, root, sorted(changed - staged)))


def _find_edits(work_dir: Path, earlier: Set[str] | None) -> tuple[bool, set[str]]:
    """Return whether tracked files changed, and the untracked files that weren't there *earlier*.

    *earlier* is None in a worktree of our own, where every file is the build's.
    """
    root = Path(_run(["rev-parse", "--show-toplevel"], work_dir)[1].removesuffix("\n"))
    changed = _changed_files(root)
    # A worktree inside stays when git resets this one. `unsaved_work` looks into it.
    new = untracked_files(root) - {f"{name}/" for name in _read(nested_worktrees, root)}
    if earlier is not None:
        # In a person's checkout. A repo in there can't be saved, but it isn't deleted either.
        new = {name for name in new - earlier if not name.endswith("/")}
    return bool(changed), new


def has_edits(work_dir: Path, earlier: Set[str] | None = None) -> bool:
    """True if the build left edits that aren't committed. See `_find_edits` for *earlier*."""
    changed, new = _find_edits(work_dir, earlier)
    return changed or bool(new)


def save_edits(
    work_dir: Path,
    branch: str,
    earlier: Set[str] | None = None,
    message: str = WIP_MESSAGE,
    reset_to: str | None = None,
) -> str:
    """Commit the uncommitted edits in *work_dir* to *branch*, which is checked out there.

    Return the commit ID, or "" if there was nothing to save. Ignored files are left out, and no
    hooks run. Raise UnsavedEditsError if anything is, or may be, left behind. The worktree is removed
    next, or with *reset_to*, reset to that branch.
    """
    commit = _commit_edits(work_dir, branch, earlier, message)
    # A worktree of our own is removed or reset next. A person's checkout, with *earlier*, isn't.
    if earlier is None:
        root = Path(_run(["rev-parse", "--show-toplevel"], work_dir)[1].removesuffix("\n"))
        if left := unsaved_work(root, reset_to):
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


def _unstage(work_dir: Path, earlier: Set[str] | None) -> None:
    """Take a person's untracked files out of the index if the agent staged them, or git commits them.

    They stay in the folder. A file that is in the last commit already isn't touched.
    """
    if not earlier:
        return
    root = Path(_run(["rev-parse", "--show-toplevel"], work_dir)[1].removesuffix("\n"))
    committed = _names(root, "ls-tree", "-r", "-z", "--name-only", "HEAD")
    repos = tuple(name for name in earlier if name.endswith("/"))
    staged = set(_names(root, "ls-files", "-z")).difference(committed)
    if own := [name for name in staged if name in earlier or f"{name}/".startswith(repos)]:
        _run(["update-index", "--force-remove", "-z", "--stdin"], root, input="\0".join(own))


def _commit_edits(work_dir: Path, branch: str, earlier: Set[str] | None, message: str) -> str:
    _unstage(work_dir, earlier)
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


def _newest_stash(folder: Path) -> str:
    # `rev-parse --quiet` has the same exit code for "no stash" and for some errors.
    return _run(["for-each-ref", "--format=%(objectname)", "refs/stash"], folder)[1].strip()


def _names(folder: Path, *args: str, **kwargs) -> list[str]:
    return [name for name in _run(list(args), folder, **kwargs)[1].split("\0") if name]


def _is_on(folder: Path, setting: str) -> bool:
    # Without a default, "not set" has the same exit code as some errors.
    args = ["config", "--type=bool", "--default=false", "--get", setting]
    return _run(args, folder)[1].strip() == "true"


def _commits_at_risk(folder: Path, target: str) -> list[str]:
    """Return the commits on no branch that checking out *target* in *folder* would drop."""
    found = commits_on_no_branch(folder)
    if _is_on(folder, "submodule.recurse"):  # then git also moves the submodules
        found += submodule_commits_at_risk(folder, target)
    return found


def _parents(name: str) -> Iterator[str]:
    while name := os.path.dirname(name):
        yield name


def _not_in_stash(folder: Path, stash: str) -> list[str]:
    """Return the files in *folder*, a checkout, that `git stash` would delete without a copy.

    *stash* is a commit from `git stash create`. Git resets every tracked path to the last commit.
    It doesn't mention what is in the way: a folder in the place of a tracked file, for example.
    """
    # Git leaves files marked skip-worktree alone, but a sparse checkout sets these marks anew.
    marked = [] if _is_on(folder, "core.sparseCheckout") else _names(folder, "ls-files", "-v", "-z")
    skipped = {entry[2:] for entry in marked if entry[0].upper() == "S"}
    reset = set(_names(folder, "ls-files", "-z"))
    for entry in _names(folder, "ls-tree", "-r", "-z", "HEAD"):
        info, name = entry.split("\t", 1)
        # Git leaves the folder of a submodule alone.
        if not (info.startswith("160000 ") and (folder / name).is_dir()):
            reset.add(name)
    handle, index = tempfile.mkstemp(prefix="autoloop-index-")
    os.close(handle)
    os.unlink(index)  # git doesn't accept an empty file
    try:
        # Let git compare the folder with the stash, in an index of its own.
        env = {**os.environ, "GIT_INDEX_FILE": index}
        _run(["read-tree", stash], folder, env=env)
        _run(["update-index", "-q", "--refresh"], folder, env=env, ok=(0, 1))
        differs = _names(
            folder,
            *("diff-files", "--name-only", "-z", "--diff-filter=d", "--ignore-submodules=dirty"),
            env=env,
        )
        others = _names(folder, "ls-files", "--others", "-z", env=env)  # also the ignored ones
    finally:
        Path(index).unlink(missing_ok=True)
    fold = str.casefold if _is_on(folder, "core.ignoreCase") else str
    reset = {fold(name) for name in reset}
    folders = {parent for name in reset for parent in _parents(name)}
    lost = [name for name in differs if name not in skipped]
    for entry in others:
        name = fold(entry.rstrip("/"))  # a repo inside ends in a slash
        if name in reset or name in folders or any(p in reset for p in _parents(name)):
            lost.append(entry)
    return lost


def repos_in_place_of_files(folder: Path, target: str) -> list[str]:
    """Return the submodules and repos in a checkout that are a file on the branch *target*.

    `git checkout` deletes such a repo, with its history, although it refuses to delete files.
    """
    found = []
    for entry in _names(folder, "ls-files", "--stage", "-z", ":/"):
        info, name = entry.split("\t", 1)
        if info.startswith("160000 ") and (folder / name / ".git").exists():
            there = _run(["ls-tree", target, "--", f":(top,literal){name}"], folder)[1]
            if there and there.split()[1] != "commit":
                found.append(name)
    return found


def check_can_switch(folder: Path, target: str) -> None:
    """Raise UnsavedEditsError if checking out *target* would delete work, or if git can't say.

    `git checkout` refuses to delete most edits, but not a staged file in a folder that replaced a
    file, or in the place of a folder.
    """
    folder = Path(_run(["rev-parse", "--show-toplevel"], folder)[1].removesuffix("\n"))
    if found := repos_in_place_of_files(folder, target):
        raise UnsavedEditsError(f"git would delete {describe_names(found)}, a git repo")
    if found := _read(_commits_at_risk, folder, target):
        raise UnsavedEditsError(f"{folder} has {describe_names(found)}")
    changed = ("diff", "--cached", "--name-only", "--no-renames", "-z")
    gone = set(_names(folder, *changed, "--diff-filter=D"))
    folders = {parent for name in gone for parent in _parents(name)}
    new = _names(folder, *changed, "--diff-filter=A")
    if found := [n for n in new if n in folders or any(p in gone for p in _parents(n))]:
        raise UnsavedEditsError(f"git would delete {describe_names(found)}, which isn't committed")


def stash_edits(folder: Path, target: str, message: str = STASH_MESSAGE) -> str:
    """Put a person's uncommitted edits to tracked files in the stash. Untracked files stay.

    The branch *target* is checked out next.

    Return a text that says where they are, or "" if there were none. Raise UnsavedEditsError if
    something can't be stashed, or if leaving the checked-out branch now would lose something.
    Then nothing is removed.
    """
    try:
        folder = Path(git_output(folder, "rev-parse", "--show-toplevel").removesuffix("\n"))
        if blockers := operations_in_progress(folder) + _commits_at_risk(folder, target):
            raise UnsavedEditsError(f"{folder} has {' and '.join(blockers)}")
        # `git stash` overwrites a file marked assume-unchanged with the committed version, and
        # doesn't save it. It leaves files marked skip-worktree alone.
        hidden = [name for name, flag in hidden_edits(folder).items() if flag == "h"]
    except (GitUnclearError, OSError, ValueError) as exc:
        raise UnsavedEditsError(f"git can't read {folder}: {exc}") from exc

    if found := repos_in_place_of_files(folder, target):
        raise UnsavedEditsError(
            f"git would delete {describe_names(found)}, a git repo, when it checks out {target}. "
            f"Move it out of {folder} first"
        )

    def mark(*options: str) -> None:
        for option in options if hidden else ():
            _run(["update-index", "-z", option, "--stdin"], folder, input="\0".join(hidden))

    if not _changed_files(folder):
        # Git may still list files that it would write in the same way. It then doesn't switch.
        if same := _names(folder, "diff", "--name-only", "-z", "HEAD"):
            paths = "\0".join(f":(top,literal){name}" for name in same)
            _run(["checkout", "--pathspec-from-file=-", "--pathspec-file-nul"], folder, input=paths)
        return ""
    before = _newest_stash(folder)
    try:
        try:
            mark("--no-assume-unchanged", "--skip-worktree")
            # This makes the commit of a stash, but changes nothing in the folder.
            try:
                draft = _run(["stash", "create", message], folder)[1].strip()
            except UnsavedEditsError as exc:
                raise UnsavedEditsError(
                    f"{exc}. Commit the edits in {folder} first. Nothing was changed"
                ) from exc
            if not draft:
                return ""
            if lost := _not_in_stash(folder, draft):
                raise UnsavedEditsError(
                    f"git stash would delete {describe_names(lost)} without saving it. Commit it "
                    f"or move it out of {folder} first. Nothing was changed"
                )
            _run(["stash", "push", "--quiet", "--message", message], folder)
        finally:
            mark("--no-skip-worktree", "--assume-unchanged")
        stash = _newest_stash(folder)
    except UnsavedEditsError as exc:
        # The edits can be in the folder, in the stash or in both.
        try:
            is_stashed = _newest_stash(folder) != before
        except UnsavedEditsError:
            where = f"The edits are in {folder} or in its stash: look at git stash list"
            raise UnsavedEditsError(f"{exc}. {where}") from exc
        if is_stashed:
            raise UnsavedEditsError(
                f"{exc}. The edits are in the newest stash of {folder}"
            ) from exc
        raise
    if stash == before:
        raise UnsavedEditsError(f"git stash saved nothing, but there are edits in {folder}")
    # The number of a stash changes with the next one. `git stash pop` takes only a number.
    return f"stash {stash[:12]}. Get them back with: git stash apply --index {stash}"


def save_leftovers(
    work_dir: Path, branch: str, issue_number: int, earlier: Set[str] | None = None
) -> str:
    """Move what a finished build left uncommitted to a branch of its own. Return its name, or "".

    The branch is called `<branch>-leftover-<last commit of the build>` and has the mark of a failed
    build, so prune deletes it some time after the issue is closed. The build's own branch stays as
    it is in the pull request. Raise UnsavedEditsError if something can't be saved. It then stays in
    *work_dir*.
    """
    _unstage(work_dir, earlier)
    changed, new = _find_edits(work_dir, earlier)
    if not changed and all(is_bytecode(name) for name in new):
        return ""
    _, head = _run(["symbolic-ref", "--quiet", "HEAD"], work_dir, ok=(0, 1))
    if head.strip() != f"refs/heads/{branch}":
        raise UnsavedEditsError(f"{branch} is not checked out")
    tip = _run(["rev-parse", "HEAD"], work_dir)[1].strip()
    name = f"{branch}-leftover-{tip[:7]}"
    _run(["branch", name], work_dir)
    try:
        # Both branches have the same commit, so no file changes.
        _run(["symbolic-ref", "HEAD", f"refs/heads/{name}"], work_dir)
        mark_unfinished(name, issue_number, work_dir)
        save_edits(work_dir, name, earlier, FINISHED_MESSAGE)
        check_can_switch(work_dir, branch)
    except UnsavedEditsError:
        # The files are as they were. If there is a commit, it stays on the other branch.
        _run(["symbolic-ref", "HEAD", f"refs/heads/{branch}"], work_dir)
        with contextlib.suppress(UnsavedEditsError):
            _run(["update-ref", "-d", f"refs/heads/{name}", tip], work_dir)
        raise
    _run(["checkout", "--quiet", branch], work_dir)
    return name


def keep_detached_commits(folder: Path, branch: str) -> str:
    """Give the commits that only a detached HEAD has a branch. Return its name, or "".

    Raise UnsavedEditsError if git can't do it, or can't say if there are any.
    """
    try:
        if not commits_on_no_branch(folder):
            return ""
        commit = git_output(folder, "rev-parse", "HEAD").strip()
        name = f"{branch}-local-{commit[:7]}"
        _run(["branch", name, commit], folder)
    except (GitUnclearError, OSError, ValueError) as exc:
        raise UnsavedEditsError(f"{folder} may have commits that are on no branch: {exc}") from exc
    return name


def move_worktree_aside(wt_path: Path, repo_dir: Path) -> tuple[Path, int]:
    """Move a worktree out of the way of a new build. Return its new folder and its number."""
    number = 1
    while (aside := wt_path.with_name(f"{wt_path.name}-unsaved-{number}")).exists():
        number += 1
    try:
        _run(["worktree", "move", str(wt_path), str(aside)], repo_dir)
    except UnsavedEditsError as exc:
        where = f". It is now in {aside}" if aside.exists() else ""
        raise BlockedWorktreeError(f"{exc}{where}") from exc
    return aside, number


def check_not_locked(wt_path: Path) -> None:
    """Raise BlockedWorktreeError if somebody locked the worktree at *wt_path*."""
    if reason := lock_reason(wt_path):
        raise BlockedWorktreeError(reason)

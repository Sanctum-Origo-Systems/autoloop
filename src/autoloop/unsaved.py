"""Find work in a folder that exists nowhere else, before the folder is removed or reset.

`unsaved_work` is the one check for this. Whatever deletes or resets a folder in which a person or
an agent may have worked calls it itself, so that no caller can forget it. If git can't say, that
counts as unsaved.

Not covered: files that git ignores, such as `.venv` or `.env`, and commits that are only in a
reflog, because every amend and rebase leaves some of those.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

# An operation that isn't finished, by the file or folder that it keeps in the git folder.
_IN_PROGRESS = {
    "MERGE_HEAD": "a merge in progress",
    "MERGE_AUTOSTASH": "a merge in progress",
    "CHERRY_PICK_HEAD": "a cherry-pick in progress",
    "REVERT_HEAD": "a revert in progress",
    "rebase-merge": "a rebase in progress",
    "rebase-apply": "a rebase in progress",
}
_NAMES_SHOWN = 3


class GitUnclearError(RuntimeError):
    """Git failed, or answered for another folder."""


def git_output(folder: Path, *args: str, env: dict | None = None, **kwargs) -> str:
    """Run git in *folder* without taking locks, because a person may be working there."""
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
        cwd=folder,
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        env={**os.environ, **env} if env else None,
        **kwargs,
    )
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        raise GitUnclearError(lines[-1] if lines else f"git {args[0]} failed")
    return result.stdout


def _split(output: str) -> list[str]:
    return [entry for entry in output.split("\0") if entry]


def _git_dir(folder: Path) -> Path:
    """Return the git folder of the worktree at *folder*, and make sure that git means this one."""
    root = git_output(folder, "rev-parse", "--show-toplevel").removesuffix("\n")
    if Path(root).resolve() != folder.resolve():
        raise GitUnclearError("it is not a git worktree any more")
    return Path(git_output(folder, "rev-parse", "--absolute-git-dir").removesuffix("\n"))


def operations_in_progress(folder: Path) -> list[str]:
    """Return the merge, rebase, cherry-pick or revert that isn't finished in *folder*."""
    git_dir = _git_dir(folder)
    found = [what for name, what in _IN_PROGRESS.items() if os.path.lexists(git_dir / name)]
    return list(dict.fromkeys(found))


def commits_on_no_branch(folder: Path) -> list[str]:
    """Describe the commits that only the HEAD of this worktree, or a ref of its own, has."""
    refs = ["HEAD", "--glob=refs/worktree/*"]
    elsewhere = ["--not", "--branches", "--tags", "--remotes"]
    count = int(git_output(folder, "rev-list", "--count", *refs, *elsewhere))
    return [f"{count} commit{'s' if count > 1 else ''} on no branch"] if count else []


def hidden_edits(folder: Path) -> dict[str, str]:
    """Return the edited files that `git status` doesn't show, with the flag that hides them.

    That is a file marked `assume-unchanged` (flag "h" or "s") or `skip-worktree` ("S"). A file
    that is missing is no edit: a sparse checkout leaves files out on purpose.
    """
    flags = {}
    for entry in _split(git_output(folder, "ls-files", "-v", "-z")):
        if entry[0] == "S" or entry[0].islower():
            flags[entry[2:]] = entry[0]
    if not flags:
        return {}
    index = git_output(folder, "rev-parse", "--path-format=absolute", "--git-path", "index")
    handle, copy = tempfile.mkstemp(prefix="autoloop-index-")
    os.close(handle)
    try:
        # Take the marks off in a copy of the index, and let git compare.
        shutil.copyfile(index.removesuffix("\n"), copy)
        env, plain = {"GIT_INDEX_FILE": copy}, ("-c", "core.sparseCheckout=false")
        names = "\0".join(flags)
        for option in ("--no-assume-unchanged", "--no-skip-worktree"):
            git_output(
                folder, *plain, "update-index", "-z", option, "--stdin", env=env, input=names
            )
        changed = git_output(
            folder, *plain, "diff-files", "--name-only", "-z", "--diff-filter=d", env=env
        )
    finally:
        os.unlink(copy)
    return {name: flags[name] for name in _split(changed) if name in flags}


def _is_derived(entry: str) -> bool:
    """True for bytecode that Python makes again. It would keep every worktree of some repos."""
    return entry.startswith("?? ") and entry.endswith(".pyc") and "__pycache__/" in entry


def _submodules(folder: Path) -> list[str]:
    """Return the submodules that are checked out in *folder*."""
    entries = _split(git_output(folder, "ls-files", "--stage", "-z"))
    names = [entry.split("\t", 1)[1] for entry in entries if entry.startswith("160000 ")]
    return [name for name in dict.fromkeys(names) if os.path.lexists(folder / name / ".git")]


def _find(folder: Path) -> list[str]:
    found = operations_in_progress(folder) + commits_on_no_branch(folder)
    status = git_output(
        folder,
        *("status", "--porcelain", "-z", "--no-renames"),
        *("--untracked-files=all", "--ignore-submodules=none"),
    )
    found += [entry[3:] for entry in _split(status) if not _is_derived(entry)]
    found += [f"{name} (hidden from git status)" for name in hidden_edits(folder)]
    for name in _submodules(folder):
        inside = _find(folder / name)
        # The commits of a submodule go with the worktree, unless its remote has them.
        if int(git_output(folder / name, "rev-list", "--count", "--all", "--not", "--remotes")):
            inside.append("commits that are not on its remote")
        found += [f"{name}: {what}" for what in dict.fromkeys(inside)]
    return found


def unsaved_work(folder: Path) -> list[str]:
    """List what removing or resetting *folder*, the root of a git worktree, would lose.

    The list has file names and short descriptions, and is empty only if nothing would be lost.
    A folder that doesn't exist has nothing to lose.
    """
    if not os.path.lexists(folder):
        return []
    try:
        return _find(Path(folder))
    except (GitUnclearError, OSError, ValueError, IndexError) as exc:
        return [f"git can't read it: {exc}"]


def describe_unsaved(work: list[str]) -> str:
    """Return the first few entries of `unsaved_work` as text for one line."""
    # A file name can hold line breaks and other characters that would garble a log.
    shown = [name if name.isprintable() else ascii(name) for name in work[:_NAMES_SHOWN]]
    more = len(work) - len(shown)
    return "unsaved work: " + ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def lock_reason(folder: Path) -> str | None:
    """Return why the worktree at *folder* is locked, or None if it isn't."""
    if not os.path.lexists(folder):
        return None
    try:
        lock = _git_dir(folder) / "locked"
        if not lock.exists():
            return None
        reason = lock.read_text(errors="replace").strip()
    except (GitUnclearError, OSError):
        return None  # `unsaved_work` says that git can't read it
    return f"it is locked{f' ({reason})' if reason else ''}"

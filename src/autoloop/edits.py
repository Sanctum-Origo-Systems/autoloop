"""Save the edits that an agent left uncommitted when its build failed."""

from __future__ import annotations

import subprocess
from collections.abc import Set
from pathlib import Path

from autoloop.unfinished import get_unfinished_issue, has_no_own_commits

WIP_MESSAGE = "wip: uncommitted changes of a failed build"


class UnsavedEditsError(RuntimeError):
    """The edits in a folder can't be saved in a commit, or git can't say if there are any."""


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


def save_edits(work_dir: Path, branch: str, earlier: Set[str] | None = None) -> str:
    """Commit the build's uncommitted edits to *branch*, which is checked out in *work_dir*.

    Return the commit ID, or "" if there was nothing to save. Ignored files are left out, and no
    hooks run. Raise UnsavedEditsError if anything is, or may be, left behind.
    """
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
    _run(["add", "--update", ":/"], work_dir)
    if new:
        paths = "\0".join(f":(top,literal){name}" for name in sorted(new))
        _run(["add", "--pathspec-from-file=-", "--pathspec-file-nul"], work_dir, input=paths)
    _run(
        ["-c", "user.name=AutoLoop", "-c", "user.email=autoloop@localhost"]
        + ["-c", "commit.gpgSign=false", "commit", "--quiet", "--no-verify", "-m", WIP_MESSAGE],
        work_dir,
    )
    if has_edits(work_dir, earlier):
        raise UnsavedEditsError("some edits are still not committed")
    return _run(["rev-parse", "HEAD"], work_dir)[1].strip()


def save_leftover_worktree(wt_path: Path, branch: str, base_ref: str, repo_dir: Path) -> None:
    """Save the edits in the worktree of a build that failed or crashed before it is reused.

    If they can't be committed, the worktree is moved aside.
    """
    if not wt_path.exists() or get_unfinished_issue(branch, repo_dir) is None:
        return
    try:
        save_edits(wt_path, branch)
    except UnsavedEditsError as exc:
        number = 1
        while (aside := wt_path.with_name(f"{wt_path.name}-unsaved-{number}")).exists():
            number += 1
        subprocess.run(
            ["git", "worktree", "move", str(wt_path), str(aside)], cwd=repo_dir, check=True
        )
        if has_no_own_commits(branch, base_ref, repo_dir):
            # The new build needs the name. A branch with commits is renamed as a failed build.
            aside_branch = f"{branch}-unsaved-{number}"
            subprocess.run(["git", "branch", "-m", branch, aside_branch], cwd=repo_dir, check=True)
        print(f"  Moved the edits of an earlier build to {aside}: {exc}")

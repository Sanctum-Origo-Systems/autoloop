"""Mark the local branches of builds that have no pull request, so their commits aren't lost.

The mark is the issue number, in the branch's git settings. `implement` sets it when it makes the
branch and removes it when the PR exists. `prune` reads it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from autoloop.shell import wait_for_git_lock
from autoloop.unsaved import GitUnclearError

# prune deletes the commits of a failed build this many days after the last one was made, if the
# issue is closed.
KEEP_FAILED_DAYS = 30


def _git(args: list[str], cwd: Path | None) -> subprocess.CompletedProcess:
    how = {"capture_output": True, "encoding": "utf-8", "errors": "surrogateescape"}
    return wait_for_git_lock(subprocess.run, ["git", *args], cwd=cwd, **how)


def _read(args: list[str], cwd: Path | None) -> str:
    """Return git's answer. Raise GitUnclearError if it failed: "no" and "error" must differ."""
    try:
        result = _git(args, cwd)
    except (OSError, ValueError) as exc:
        raise GitUnclearError(f"git {args[0]}: {exc}") from exc
    if result.returncode != 0 or (result.stderr and not result.stdout):
        raise GitUnclearError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def _unfinished_key(branch: str) -> str:
    # `git branch -m` moves a branch's settings, and `git branch -D` deletes them.
    return f"branch.{branch}.autoloopissue"


def mark_unfinished(branch: str, issue_number: int, repo_dir: Path | None) -> None:
    """Record that *branch* holds a build of this issue that has no PR yet."""
    _git(["config", "--local", _unfinished_key(branch), str(issue_number)], repo_dir)


def clear_unfinished(branch: str, repo_dir: Path | None) -> None:
    """Undo `mark_unfinished`, because the build has a PR now."""
    _git(["config", "--local", "--unset-all", _unfinished_key(branch)], repo_dir)


def get_unfinished_issue(branch: str, repo_dir: Path | None) -> int | None:
    """Return the issue of a build that never got a PR, or None for any other branch.

    Raises GitUnclearError if git can't say.
    """
    # `--get` has the same exit code for "not set" and for some errors.
    settings = _read(["config", "--local", "--list", "--null"], repo_dir)
    values = dict(entry.split("\n", 1) for entry in settings.split("\0") if "\n" in entry)
    value = values.get(_unfinished_key(branch), "")
    return int(value) if value.isdecimal() else None


def get_branch_commit(branch: str, repo_dir: Path | None) -> str:
    """Return the full ID of the last commit on the local *branch*, or "" if there is none.

    Raises GitUnclearError if git can't say.
    """
    # `rev-parse --quiet` has the same exit code for "no such branch" and for some errors.
    ref = f"refs/heads/{branch}"
    listed = _read(["for-each-ref", "--format=%(objectname) %(refname)", ref], repo_dir)
    # The pattern also finds branches in a folder of this name.
    found = {name: commit for commit, _, name in (x.partition(" ") for x in listed.splitlines())}
    return found.get(ref, "")


def set_aside(branch: str, label: str, repo_dir: Path | None) -> str:
    """Make sure that another branch holds the last commit of *branch*. Return its name.

    That branch is called `<branch>-<label>-<commit ID>`. If it doesn't exist yet, *branch* is
    renamed, together with its mark. Raises CalledProcessError if git refuses, and GitUnclearError
    if it can't say what is on a branch.
    """
    commit = get_branch_commit(branch, repo_dir)
    if not commit:
        raise GitUnclearError(f"there is no branch {branch}")
    # A short ID can belong to two commits, so fall back to the full one.
    for commit_id in (commit[:7], commit):
        name = f"{branch}-{label}-{commit_id}"
        found = get_branch_commit(name, repo_dir)
        if found == commit:
            return name
        if not found:
            break
    # A rename also works while the branch is checked out in a worktree.
    rename = ["git", "branch", "-m", branch, name]
    wait_for_git_lock(subprocess.run, rename, cwd=repo_dir, check=True)
    if get_branch_commit(name, repo_dir) != commit:
        raise GitUnclearError(f"{branch} was renamed, but {name} doesn't have its last commit")
    return name


def has_no_own_commits(branch: str, base_ref: str, repo_dir: Path | None) -> bool:
    """True if every commit on the local *branch* is on *base_ref*. False if git can't say."""
    result = _git(["rev-list", "--count", f"{base_ref}..refs/heads/{branch}"], repo_dir)
    return result.returncode == 0 and result.stdout.strip() == "0"

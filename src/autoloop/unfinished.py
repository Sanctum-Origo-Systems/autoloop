"""Mark the local branches of builds that have no pull request, so their commits aren't lost.

The mark is the issue number, in the branch's git settings. `implement` sets it when it makes the
branch and removes it when the PR exists. `prune` reads it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

# prune deletes the commits of a failed build this many days after the last one was made, if the
# issue is closed.
KEEP_FAILED_DAYS = 30


def _git(args: list[str], cwd: Path | None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd)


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
    """Return the issue of a build that never got a PR, or None for any other branch."""
    result = _git(["config", "--local", "--get", _unfinished_key(branch)], repo_dir)
    value = result.stdout.strip()
    return int(value) if result.returncode == 0 and value.isdecimal() else None


def get_branch_commit(branch: str, repo_dir: Path | None) -> str:
    """Return the full ID of the last commit on the local *branch*, or "" if there is none."""
    result = _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo_dir)
    return result.stdout.strip() if result.returncode == 0 else ""


def set_aside(branch: str, label: str, repo_dir: Path | None) -> str:
    """Make sure that another branch holds the last commit of *branch*. Return its name.

    That branch is called `<branch>-<label>-<commit ID>`. If it doesn't exist yet, *branch* is
    renamed, together with its mark. Raises CalledProcessError if git refuses.
    """
    commit = get_branch_commit(branch, repo_dir)
    # A short ID can belong to two commits, so fall back to the full one.
    for commit_id in (commit[:7], commit):
        name = f"{branch}-{label}-{commit_id}"
        found = get_branch_commit(name, repo_dir)
        if found == commit:
            return name
        if not found:
            break
    # A rename also works while the branch is checked out in a worktree.
    subprocess.run(["git", "branch", "-m", branch, name], cwd=repo_dir, check=True)
    return name


def has_no_own_commits(branch: str, base_ref: str, repo_dir: Path | None) -> bool:
    """True if every commit on the local *branch* is on *base_ref*. False if git can't say."""
    result = _git(["rev-list", "--count", f"{base_ref}..refs/heads/{branch}"], repo_dir)
    return result.returncode == 0 and result.stdout.strip() == "0"

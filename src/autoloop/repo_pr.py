"""Apply changes in a temporary worktree and publish them as a pull request."""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from autoloop.config import AutoLoopConfig, default_branch_name, default_branch_ref
from autoloop.redact import publishable

# GitHub's reply when the token may push code but not files under .github/workflows/.
_WORKFLOW_SCOPE_RE = re.compile(
    r"refusing to allow .* to create or update workflow .* without `workflow` scope"
)


class RepoPRError(Exception):
    """The changes could not be published as a pull request."""


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
    """Run a git or gh command; raise RepoPRError with its stderr if it fails."""
    name = " ".join(cmd[:3] if cmd[0] == "gh" else cmd[:2])
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
    except FileNotFoundError as exc:
        raise RepoPRError(f"could not run {name}: {exc}") from exc
    if result.returncode != 0:
        # Some failures, such as those of a commit hook, are only explained on stdout.
        detail = result.stderr.strip() or result.stdout.strip()
        raise RepoPRError(f"{name} failed (exit {result.returncode}): {detail}")
    return result


def _find_open_pr(cfg: AutoLoopConfig, branch: str, repo_dir: Path) -> str | None:
    """Return the URL of the open pull request from *branch*, or None if there is none.

    Raises RepoPRError if GitHub's answer can't be read. Pull requests from a fork's branch of
    the same name don't count.
    """
    result = _run(
        ["gh", "pr", "list", "--repo", cfg.repo, "--head", branch, "--state", "open"]
        + ["--json", "url,isCrossRepository"],
        repo_dir,
    )
    try:
        return next(
            (pr["url"] for pr in json.loads(result.stdout) if not pr.get("isCrossRepository")),
            None,
        )
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as exc:
        raise RepoPRError(f"could not read gh pr list output for {branch}: {exc}") from exc


def outside_pr_problem(cfg: AutoLoopConfig, pr_number: int) -> str:
    """Say why the pull request doesn't count as one from the configured repo, or return ""."""
    try:
        result = _run(
            ["gh", "pr", "view", str(pr_number), "--repo", cfg.repo]
            + ["--json", "isCrossRepository"],
            Path(cfg.project_dir),
        )
        is_outside = json.loads(result.stdout)["isCrossRepository"]
    except (RepoPRError, json.JSONDecodeError, KeyError, TypeError) as exc:
        logging.warning("Could not look up PR #%s: %s", pr_number, exc)
        is_outside = None
    if is_outside is False:
        return ""
    if is_outside is True:
        return f"PR #{pr_number} comes from outside {cfg.repo}"
    return f"GitHub didn't say whether PR #{pr_number} comes from {cfg.repo}"


def _push(branch: str, worktree: Path) -> None:
    """Push *branch* to origin without force, explaining a missing `workflow` token scope."""
    ref = f"refs/heads/{branch}"
    try:
        _run(["git", "push", "origin", f"{ref}:{ref}"], worktree)
    except RepoPRError as exc:
        message = f"could not push branch {branch}: {exc}"
        if _WORKFLOW_SCOPE_RE.search(str(exc)):
            message += (
                "\nYour GitHub token can't change workflow files. "
                "Run `gh auth refresh -s workflow`, then try again."
            )
        raise RepoPRError(message) from exc


def _create_pr(cfg: AutoLoopConfig, branch: str, title: str, body: str, repo_dir: Path) -> str:
    """Open a pull request from the pushed *branch* to the default branch; return its URL."""
    try:
        result = _run(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                cfg.repo,
                "--title",
                publishable(title),
                "--body",
                publishable(body),
            ]
            + ["--head", branch, "--base", default_branch_name(cfg)],
            repo_dir,
        )
        lines = result.stdout.split()
        if not lines:
            raise RepoPRError("gh pr create printed no URL")
    except RepoPRError as exc:
        raise RepoPRError(
            f"{exc}\nBranch {branch} was pushed to origin. Open a pull request from it, "
            "or delete it from origin before trying again."
        ) from exc
    return lines[-1]


def _clean_up(branch: str, worktree: Path, repo_dir: Path) -> None:
    """Remove the temporary worktree and the local branch made for it.

    Problems are logged, not raised, so they can't hide the error that led here.
    """
    remove_worktree = ["git", "worktree", "remove", "--force", str(worktree)]
    try:
        _run(remove_worktree, repo_dir)
    except RepoPRError:
        # Git refuses a damaged worktree, such as one without its .git file, but accepts one
        # whose directory is gone.
        shutil.rmtree(worktree, ignore_errors=True)
        try:
            _run(remove_worktree, repo_dir)
        except RepoPRError as exc:
            logging.warning("Could not remove the temporary worktree for %s: %s", branch, exc)
    try:
        _run(["git", "branch", "-D", branch], repo_dir)
    except RepoPRError as exc:
        logging.warning("Could not delete local branch %s: %s", branch, exc)


def open_repo_pr(
    cfg: AutoLoopConfig,
    branch: str,
    commit_message: str,
    title: str,
    body: str,
    apply_changes: Callable[[Path], object],
) -> str | None:
    """Publish the edits *apply_changes* makes as a pull request and return its URL.

    *apply_changes* gets the root of a temporary worktree of the freshly fetched default branch;
    its return value is ignored. Files that the repo's .gitignore excludes are not committed.

    Returns the URL of the pull request already open from *branch*, if any, without calling
    *apply_changes*. Returns None if *apply_changes* changes nothing.

    The main checkout is never touched. The worktree and the local branch are always removed.
    Raises RepoPRError if a git or gh command fails, or if *branch* already exists locally or on
    origin without an open pull request. Errors from *apply_changes* are passed on unchanged.
    """
    # An empty project_dir means the current directory, as in default_branch_name().
    repo_dir = Path(cfg.project_dir)

    if url := _find_open_pr(cfg, branch, repo_dir):
        return url

    ref = f"refs/heads/{branch}"
    # The pattern also matches branches below it (<branch>/...), so compare the full name.
    local = _run(["git", "for-each-ref", "--format=%(refname)", ref], repo_dir)
    if ref in local.stdout.splitlines():
        raise RepoPRError(
            f"local branch {branch} already exists; rename or delete it, then try again"
        )

    default = default_branch_name(cfg)
    # The explicit refspec updates origin/<default> even in a single-branch clone.
    _run(
        ["git", "fetch", "origin", f"+refs/heads/{default}:refs/remotes/origin/{default}"],
        repo_dir,
    )

    with tempfile.TemporaryDirectory(
        prefix="autoloop-repo-pr-", ignore_cleanup_errors=True
    ) as tmp_root:
        worktree = Path(tmp_root).resolve() / "worktree"
        # Creating the branch separately fails if it exists, so cleanup only deletes our own.
        _run(["git", "branch", "--no-track", branch, default_branch_ref(cfg)], repo_dir)
        try:
            _run(["git", "worktree", "add", str(worktree), branch], repo_dir)
            apply_changes(worktree)

            _run(["git", "add", "--all"], worktree)
            if not _run(["git", "diff", "--cached", "--name-only"], worktree).stdout.strip():
                return None
            # A plain push would fast-forward a leftover branch that is behind the default branch.
            if _run(["git", "ls-remote", "--heads", "origin", ref], worktree).stdout.strip():
                raise RepoPRError(
                    f"branch {branch} already exists on origin without an open pull request; "
                    "delete it there or open a pull request from it, then try again"
                )
            _run(["git", "commit", "-m", commit_message], worktree)
            _push(branch, worktree)
            return _create_pr(cfg, branch, title, body, repo_dir)
        finally:
            _clean_up(branch, worktree, repo_dir)

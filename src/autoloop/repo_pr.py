"""Apply changes in a temporary worktree and publish them as a pull request."""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Collection, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from autoloop.config import AutoLoopConfig, SystemicError, default_branch_name, default_branch_ref
from autoloop.gitlab import asks_gitlab, say
from autoloop.redact import publishable

# GitHub's reply when the token may push code but not files under .github/workflows/.
_WORKFLOW_SCOPE_RE = re.compile(
    r"refusing to allow .* to create or update workflow .* without `workflow` scope"
)


MAX_REPORT_BRANCHES = 20


class RepoPRError(Exception):
    """The changes could not be published as a pull request."""


class BranchTakenError(RepoPRError):
    """The branch already exists, without an open pull request."""


def _run(cmd: list[str], cwd: Path, **options: Any) -> subprocess.CompletedProcess:
    """Run a git or gh command; raise RepoPRError with its stderr if it fails."""
    name = " ".join(cmd[:3] if cmd[0] == "gh" else cmd[:2])
    if cmd[0] == "gh" and asks_gitlab():
        name = "the question to GitLab"
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, **options)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise RepoPRError(f"could not run {name}: {exc}") from exc
    if result.returncode != 0:
        # Some failures, such as those of a commit hook, are only explained on stdout.
        detail = result.stderr.strip() or result.stdout.strip()
        raise RepoPRError(f"{name} failed (exit {result.returncode}): {detail}")
    return result


def _repo_option(cfg: AutoLoopConfig) -> list[str]:
    """Return gh's option for the repo. Without a config file, gh finds the repo by itself."""
    return ["--repo", cfg.repo] if cfg.repo else []


def _find_open_pr(cfg: AutoLoopConfig, branch: str, repo_dir: Path, **options: Any) -> str | None:
    """Return the URL of the open pull request from *branch*, or None if there is none.

    The *options*, such as a timeout, are for `subprocess.run`.

    Raises RepoPRError if GitHub's answer can't be read. Pull requests from a fork's branch of
    the same name don't count.
    """
    result = _run(
        ["gh", "pr", "list", *_repo_option(cfg), "--head", branch, "--state", "open"]
        + ["--json", "url,isCrossRepository"],
        repo_dir,
        **options,
    )
    try:
        return next(
            (pr["url"] for pr in json.loads(result.stdout) if not pr.get("isCrossRepository")),
            None,
        )
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as exc:
        what = "GitLab's answer" if asks_gitlab() else "gh pr list output"
        raise RepoPRError(f"could not read {what} for {branch}: {exc}") from exc


def outside_pr_problem(cfg: AutoLoopConfig, pr_number: int) -> str:
    """Say why the pull request doesn't count as one from the configured repo, or return "".

    Raises SystemicError if GitHub can't say.
    """
    try:
        result = _run(
            ["gh", "pr", "view", str(pr_number), "--repo", cfg.repo]
            + ["--json", "isCrossRepository"],
            Path(cfg.project_dir),
        )
        is_outside = json.loads(result.stdout)["isCrossRepository"]
    except (RepoPRError, json.JSONDecodeError, KeyError, TypeError) as exc:
        logging.warning(say("Could not look up PR #%s: %s"), pr_number, exc)
        is_outside = None
    if is_outside is False:
        return ""
    if is_outside is True:
        return say(f"PR #{pr_number} comes from outside {cfg.repo}")
    raise SystemicError(
        say(
            f"GitHub didn't say whether PR #{pr_number} comes from {cfg.repo}, so its code wasn't "
            "run. Review it by hand instead, or try again later."
        )
    )


def _push(branch: str, worktree: Path, *options: str) -> None:
    """Push to *branch* on origin without force, explaining a missing `workflow` token scope."""
    try:
        _run(["git", "push", *options, "origin", f"HEAD:refs/heads/{branch}"], worktree)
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
                *_repo_option(cfg),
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


def _clean_up(branch: str, worktree: Path, repo_dir: Path, own_branch: bool) -> None:
    """Remove the temporary worktree, and the local branch if it was made for it.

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
    if not own_branch:
        return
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
    if url := _find_open_pr(cfg, branch, Path(cfg.project_dir)):
        return url
    return _publish(cfg, branch, commit_message, title, body, apply_changes)


def _publish(
    cfg: AutoLoopConfig,
    branch: str,
    commit_message: str,
    title: str,
    body: str,
    apply_changes: Callable[[Path], object],
    open_pr: str | None = None,
    files: Collection[str] = (),
) -> str | None:
    """Do the work of `open_repo_pr`, or add a commit to *open_pr*, the pull request of *branch*.

    With *files*, only these are committed, and it is an error if git ignores one of them. They
    are generated, so no hooks check them: a hook can need tools that a new worktree doesn't have.
    A local branch with the name of an open pull request's branch is not used or changed.
    """
    repo_dir = Path(cfg.project_dir)
    ref = f"refs/heads/{branch}"
    no_hooks = ["--no-verify"] if files else []
    if not open_pr:
        # The pattern also matches branches below it (<branch>/...), so compare the full name.
        local = _run(["git", "for-each-ref", "--format=%(refname)", ref], repo_dir)
        if ref in local.stdout.splitlines():
            raise BranchTakenError(
                f"local branch {branch} already exists; rename or delete it, then try again"
            )

    base = branch if open_pr else default_branch_name(cfg)
    # The explicit refspec updates origin/<base> even in a single-branch clone.
    _run(
        ["git", "fetch", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}"],
        repo_dir,
    )

    with tempfile.TemporaryDirectory(
        prefix="autoloop-repo-pr-", ignore_cleanup_errors=True
    ) as tmp_root:
        worktree = Path(tmp_root).resolve() / "worktree"
        if open_pr:
            checkout = ["--detach", str(worktree), f"refs/remotes/origin/{branch}"]
        else:
            checkout = [str(worktree), branch]
            # Creating the branch separately fails if it exists, so cleanup only deletes our own.
            _run(["git", "branch", "--no-track", branch, default_branch_ref(cfg)], repo_dir)
        try:
            _run(["git", "worktree", "add", *checkout], repo_dir)
            apply_changes(worktree)

            _run(["git", "add", *(["--", *files] if files else ["--all"])], worktree)
            if not _run(["git", "diff", "--cached", "--name-only"], worktree).stdout.strip():
                return open_pr
            # A plain push would fast-forward a leftover branch that is behind the default branch.
            in_use = ["git", "ls-remote", "--heads", "origin", ref]
            if not open_pr and _run(in_use, worktree).stdout.strip():
                raise BranchTakenError(
                    f"branch {branch} already exists on origin without an open pull request; "
                    "delete it there or open a pull request from it, then try again"
                )
            _run(["git", "commit", *no_hooks, "-m", commit_message], worktree)
            _push(branch, worktree, *no_hooks)
            return open_pr or _create_pr(cfg, branch, title, body, repo_dir)
        finally:
            _clean_up(branch, worktree, repo_dir, own_branch=not open_pr)


def _take_out(paths: Sequence[Path], repo_dir: Path) -> dict[str, bytes]:
    """Return {name: content} of new report files, and undo them in the main checkout.

    A tracked file gets its content from the index, so what a person has staged stays.
    """
    contents = {path.relative_to(repo_dir).as_posix(): path.read_bytes() for path in paths}
    for name in contents:
        if _run(["git", "ls-files", "--", name], repo_dir).stdout:
            _run(["git", "checkout", "--", name], repo_dir)
        else:
            (repo_dir / name).unlink()
    return contents


def publish_report(
    cfg: AutoLoopConfig, repo_dir: Path, branch: str, title: str, body: str, paths: Sequence[Path]
) -> str:
    """Move the new report files *paths* to a pull request from *branch*. Returns what to print.

    If a pull request is open from *branch*, it gets a commit. If the branch exists without one,
    such as after an earlier failure, `<branch>-2` is next, and so on.
    """
    cfg = replace(cfg, project_dir=str(repo_dir))

    def write(worktree: Path) -> None:
        for name, content in contents.items():
            (worktree / name).parent.mkdir(parents=True, exist_ok=True)
            (worktree / name).write_bytes(content)

    name = branch
    try:
        contents = _take_out(paths, repo_dir)
        for n in range(1, MAX_REPORT_BRANCHES + 1):
            name = branch if n == 1 else f"{branch}-{n}"
            open_pr = _find_open_pr(cfg, name, repo_dir)
            try:
                url = _publish(cfg, name, title, title, body, write, open_pr, contents)
            except BranchTakenError:
                continue
            if not url:
                return f"No change from {default_branch_ref(cfg)}, skipping publish"
            return f"PR {'updated' if open_pr else 'created'}: {url}"
        return f"Error: no free branch name for {branch}"
    except RepoPRError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return f"Error: {exc.__cause__.filename or 'git'} not found"
        # The words that the reports have always used.
        text = str(exc).removeprefix(f"could not push branch {name}: ")
        for command, problem in (
            ("gh pr list failed", f"could not list PRs for {name}"),
            ("git branch failed", f"could not create branch {name}"),
            ("gh pr create failed", "PR creation failed"),
        ):
            text = text.replace(command, problem, 1)
        return "Error: " + re.sub(r" \(exit \d+\): ?", "\n", text, count=1)

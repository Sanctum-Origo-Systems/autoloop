"""Prune stale autoloop worktrees and local branches whose PRs are done.

Never deletes anything it can't prove is safe: worktrees with unsaved work (see `unsaved.py`),
open PRs, failed PR lookups and branches with commits that are neither in a merged PR nor on
origin/<default branch> are always kept. "In a merged PR" means that the branch's last commit is
one of the PR's commits: a merged PR alone says nothing about commits that were added later and
never pushed.

The one exception is a branch with the commits of a build that never got a PR. It is deleted
when its issue is closed and its last commit is more than KEEP_FAILED_DAYS days old, unless a
merged PR from this branch lacks some of its commits.
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from autoloop.config import default_branch_name, default_branch_ref
from autoloop.gitlab import say
from autoloop.shell import wait_for_git_lock
from autoloop.unfinished import (
    KEEP_FAILED_DAYS,
    clear_unfinished,
    get_branch_commit,
    get_unfinished_issue,
    has_no_own_commits,
    mark_unfinished,
    set_aside,
)
from autoloop.unsaved import GitUnclearError, describe_unsaved, unsaved_work

if TYPE_CHECKING:
    from autoloop.config import AutoLoopConfig, RepoContext

BRANCH_PREFIX = "autoloop/"
UNKNOWN = "UNKNOWN"


@dataclass
class PruneItem:
    """Outcome for one worktree or branch."""

    kind: str  # "worktree" or "branch"
    name: str
    outcome: str
    reason: str = ""
    removed: bool = False
    would_remove: bool = False
    needs_review: bool = False

    def line(self) -> str:
        text = f"{self.kind} {self.name}: {say(self.outcome)}"
        return f"{text} — {self.reason}" if self.reason else text


@dataclass
class PruneResult:
    items: list[PruneItem] = field(default_factory=list)
    stale_worktrees: int = 0
    dry_run: bool = False

    @property
    def removed(self) -> int:
        return sum(1 for i in self.items if i.removed)

    @property
    def would_remove(self) -> int:
        return sum(1 for i in self.items if i.would_remove)

    @property
    def kept(self) -> int:
        return sum(1 for i in self.items if not i.removed and not i.would_remove)

    @property
    def needs_review(self) -> int:
        return sum(1 for i in self.items if i.needs_review)


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return wait_for_git_lock(subprocess.run, ["git", *args], capture_output=True, cwd=cwd)


def list_worktrees(ctx: RepoContext) -> list[tuple[Path, str | None]]:
    """Return (path, branch) for every registered worktree, branch None when detached."""
    result = _git(["worktree", "list", "--porcelain"], ctx.repo_dir)
    if result.returncode != 0:
        return []
    worktrees: list[tuple[Path, str | None]] = []
    for block in result.stdout.strip().split("\n\n"):
        path = None
        branch = None
        for line in block.splitlines():
            if line.startswith("worktree "):
                path = Path(line.removeprefix("worktree "))
            elif line.startswith("branch refs/heads/"):
                branch = line.removeprefix("branch refs/heads/")
        if path is not None:
            worktrees.append((path, branch))
    return worktrees


def list_autoloop_branches(ctx: RepoContext) -> list[str]:
    """Return local branch names under the autoloop/ prefix."""
    result = _git(
        ["for-each-ref", "--format=%(refname:short)", f"refs/heads/{BRANCH_PREFIX}"],
        ctx.repo_dir,
    )
    if result.returncode != 0:
        return []
    return [b for b in result.stdout.splitlines() if b.strip()]


@dataclass(frozen=True)
class BranchPRs:
    """The PRs of one branch.

    `state` is None without a PR and UNKNOWN on error. With several PRs, OPEN wins over MERGED
    over CLOSED, so an open PR always protects the branch. `merged_commits` holds the commits
    of the merged PRs. GitHub lists at most 100 per PR, so it can be incomplete.
    """

    state: str | None
    merged_commits: frozenset[str] = frozenset()


def pr_commits(pr: dict) -> set[str]:
    """Return the commit IDs in a PR's `headRefOid` and `commits` fields, as far as gh gave them."""
    oids = [pr.get("headRefOid"), *(c.get("oid") for c in pr.get("commits") or [])]
    return {oid for oid in oids if oid}


def find_prs(branch: str, cfg: AutoLoopConfig) -> BranchPRs:
    """Look up the PRs of *branch* on GitHub."""
    try:
        result = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                cfg.repo,
                "--head",
                branch,
                "--state",
                "all",
                "--json",
                "state,headRefOid,commits",
            ],
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return BranchPRs(UNKNOWN)
    if result.returncode != 0:
        return BranchPRs(UNKNOWN)
    try:
        prs = json.loads(result.stdout)
        states = {pr["state"] for pr in prs}
        merged = frozenset().union(*(pr_commits(pr) for pr in prs if pr["state"] == "MERGED"))
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
        return BranchPRs(UNKNOWN)
    for state in ("OPEN", "MERGED", "CLOSED"):
        if state in states:
            return BranchPRs(state, merged)
    return BranchPRs(UNKNOWN if states else None)


def is_fully_merged(branch: str, ctx: RepoContext, cfg: AutoLoopConfig) -> bool:
    """True if every commit on *branch* is reachable from origin/<default branch>."""
    return has_no_own_commits(branch, default_branch_ref(cfg), ctx.repo_dir)


def is_in_merged_pr(branch: str, prs: BranchPRs, ctx: RepoContext) -> bool:
    """True if the last commit on *branch*, and so every commit, is in a merged PR of it."""
    return get_branch_commit(branch, ctx.repo_dir) in prs.merged_commits


def describe_commits_not_in_pr(
    branch: str, prs: BranchPRs, ctx: RepoContext, cfg: AutoLoopConfig
) -> str:
    """Say how many commits on *branch* are neither in a merged PR nor on the default branch."""
    base_ref = default_branch_ref(cfg)
    result = _git(["rev-list", f"{base_ref}..refs/heads/{branch}"], ctx.repo_dir)
    count = len(set(result.stdout.split()) - prs.merged_commits)
    if result.returncode != 0 or not count:
        return say("its last commit isn't in the PR")
    commits = f"{count} commit{'s are' if count > 1 else ' is'}"
    return f"{commits} {say('not in the PR')} or on {base_ref}"


def why_still_needed(wt_path: Path, branch: str, ctx: RepoContext, cfg: AutoLoopConfig) -> str:
    """Say why a merged PR's worktree and branch must stay, or return "" if nothing would be lost."""
    if work := unsaved_work(wt_path):
        return describe_unsaved(work)
    prs = find_prs(branch, cfg)
    if is_in_merged_pr(branch, prs, ctx) or is_fully_merged(branch, ctx, cfg):
        return ""
    if prs.state == UNKNOWN:
        return "gh lookup failed"
    return describe_commits_not_in_pr(branch, prs, ctx, cfg)


def _is_issue_closed(number: int, cfg: AutoLoopConfig) -> bool:
    """True only if GitHub says that the issue is closed."""
    try:
        result = subprocess.run(
            ["gh", "issue", "view", str(number), "--repo", cfg.repo, "--json", "state"],
            capture_output=True,
            text=True,
        )
        return result.returncode == 0 and json.loads(result.stdout)["state"] == "CLOSED"
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, KeyError, TypeError):
        return False


def is_expired(branch: str, issue_number: int, ctx: RepoContext, cfg: AutoLoopConfig) -> bool:
    """True if nobody needs the commits of an unfinished build any more."""
    # The newest date, not the one of the last commit: a commit can carry an old date.
    result = _git(
        ["rev-list", "--timestamp", f"{default_branch_ref(cfg)}..refs/heads/{branch}"],
        ctx.repo_dir,
    )
    dates = [line.split()[0] for line in result.stdout.splitlines()]
    if result.returncode != 0 or not dates:
        return False
    age_seconds = time.time() - max(map(int, dates))
    return age_seconds > KEEP_FAILED_DAYS * 24 * 3600 and _is_issue_closed(issue_number, cfg)


def delete_branch(branch: str, ctx: RepoContext) -> bool:
    """Delete the local *branch* only; the remote branch is never touched."""
    return _git(["branch", "-D", branch], ctx.repo_dir).returncode == 0


def remove_worktree(wt_path: Path, ctx: RepoContext) -> bool:
    """Remove the worktree at *wt_path*. Refuses, and returns False, if it has unsaved work."""
    if unsaved_work(wt_path):
        return False
    # Without --force, git refuses a worktree with submodules, also a clean one.
    return _git(["worktree", "remove", "--force", str(wt_path)], ctx.repo_dir).returncode == 0


def set_aside_build(branch: str, repo_dir: Path | None, cfg: AutoLoopConfig) -> str:
    """Make room for a new *branch*. Return the name of the branch that has its commits now.

    A failed build is called `<branch>-failed-<commit ID>` and keeps its mark, so prune deletes it
    some time after the issue is closed. Any other branch is called `<branch>-local-<commit ID>`
    and never expires. That includes a marked one with a commit that its merged PR doesn't have:
    prune can't find that PR by the new name. Raises CalledProcessError or GitUnclearError if git
    fails.
    """
    commit = get_branch_commit(branch, repo_dir)
    issue = get_unfinished_issue(branch, repo_dir)
    if (
        issue is not None
        # The failed build is already set aside, and nothing was added to it since.
        or (commit and get_branch_commit(f"{branch}-failed-{commit[:7]}", repo_dir) == commit)
    ):
        prs = find_prs(branch, cfg)
        # An open PR can still be merged, and with UNKNOWN, one can already be.
        if prs.state in (None, "CLOSED") or commit in prs.merged_commits:
            return set_aside(branch, "failed", repo_dir)
    if issue is None:
        return set_aside(branch, "local", repo_dir)
    clear_unfinished(branch, repo_dir)
    try:
        if get_unfinished_issue(branch, repo_dir) is not None:
            raise GitUnclearError(f"git can't remove the mark of a failed build from {branch}")
        return set_aside(branch, "local", repo_dir)
    except (GitUnclearError, OSError, subprocess.SubprocessError):
        mark_unfinished(branch, issue, repo_dir)
        raise


def clear_local_branch(
    branch: str, commits: set[str], ctx: RepoContext, cfg: AutoLoopConfig
) -> None:
    """Make room for a fresh checkout of a PR's *branch*, without losing local commits.

    The local branch is deleted if its last commit is one of the PR's *commits* or on the
    default branch, and renamed otherwise. A branch that is checked out, and the default branch,
    stay as they are.
    """
    try:
        _clear_local_branch(branch, commits, ctx, cfg)
    except (GitUnclearError, subprocess.CalledProcessError) as exc:
        what = say(f"Could not rename {branch}, which can have commits that aren't in the PR")
        print(f"  {what}: {exc}")


def _clear_local_branch(
    branch: str, commits: set[str], ctx: RepoContext, cfg: AutoLoopConfig
) -> None:
    commit = get_branch_commit(branch, ctx.repo_dir)
    if not commit or branch == default_branch_name(cfg):
        return
    if branch in {checked_out for _, checked_out in list_worktrees(ctx)}:
        return
    if commit in commits or is_fully_merged(branch, ctx, cfg):
        delete_branch(branch, ctx)
        return
    name = set_aside_build(branch, ctx.repo_dir, cfg)
    print(say(f"  {branch} has local commits that aren't in the PR. Kept them as {name}."))
    if get_branch_commit(branch, ctx.repo_dir) == commit:
        delete_branch(branch, ctx)  # *name* already had this commit


def _prune_worktree(
    wt_path: Path,
    name: str,
    branch: str | None,
    ctx: RepoContext,
    cfg: AutoLoopConfig,
    dry_run: bool,
) -> tuple[PruneItem, bool]:
    """Decide and apply the outcome for one worktree. Returns (item, is_stale)."""
    if branch is None:
        return PruneItem("worktree", name, "kept (detached)", "no branch checked out"), False

    prs = find_prs(branch, cfg)
    state = prs.state
    if state == UNKNOWN:
        return PruneItem(
            "worktree", name, "kept (unknown PR state)", say("gh lookup failed")
        ), False
    if state == "OPEN":
        return PruneItem("worktree", name, "kept (open PR)"), False
    if state is None:
        return PruneItem("worktree", name, "kept (no PR)"), False

    pr_label = say(f"PR {state}")
    if work := unsaved_work(wt_path):
        # Someone may be working here, so nothing is committed or moved.
        return (
            PruneItem(
                "worktree",
                name,
                "kept (needs human review)",
                f"{pr_label}, {describe_unsaved(work)}",
                needs_review=True,
            ),
            True,
        )

    # An unfinished build's commits are in no PR. A PR found by the branch name is an older one.
    in_merged_pr = (
        state == "MERGED"
        and get_unfinished_issue(branch, ctx.repo_dir) is None
        and is_in_merged_pr(branch, prs, ctx)
    )
    drop_branch = in_merged_pr or is_fully_merged(branch, ctx, cfg)
    if state == "MERGED" and not drop_branch:
        # Someone may be working here, so the worktree stays too.
        return (
            PruneItem(
                "worktree",
                name,
                "kept (needs human review)",
                f"{pr_label}, {describe_commits_not_in_pr(branch, prs, ctx, cfg)}",
                needs_review=True,
            ),
            True,
        )
    if dry_run:
        outcome = "would remove" if drop_branch else "would remove worktree, keep branch"
        return PruneItem("worktree", name, outcome, pr_label, would_remove=True), True

    if not remove_worktree(wt_path, ctx):
        return PruneItem("worktree", name, "kept (remove failed)", "git worktree remove"), True

    if not drop_branch:
        return (
            PruneItem(
                "worktree",
                name,
                "worktree removed, branch kept (needs human review)",
                f"{pr_label}, {branch} has commits not on {default_branch_ref(cfg)}",
                removed=True,
                needs_review=True,
            ),
            True,
        )
    if not delete_branch(branch, ctx):
        return (
            PruneItem(
                "worktree",
                name,
                "worktree removed, branch kept (delete failed)",
                pr_label,
                removed=True,
            ),
            True,
        )
    return PruneItem("worktree", name, "removed", pr_label, removed=True), True


def _prune_branch(branch: str, ctx: RepoContext, cfg: AutoLoopConfig, dry_run: bool) -> PruneItem:
    """Decide and apply the outcome for a local branch with no worktree."""
    prs = find_prs(branch, cfg)
    state = prs.state
    if state == UNKNOWN:
        return PruneItem("branch", branch, "kept (unknown PR state)", say("gh lookup failed"))
    if state == "OPEN":
        return PruneItem("branch", branch, "kept (open PR)")

    pr_label = say(f"PR {state}" if state else "no PR")
    unfinished_issue = get_unfinished_issue(branch, ctx.repo_dir)
    in_merged_pr = (
        state == "MERGED" and unfinished_issue is None and is_in_merged_pr(branch, prs, ctx)
    )
    if not in_merged_pr and not is_fully_merged(branch, ctx, cfg):
        # A PR of a marked branch is an older one, or a person opened it. Commits that a merged
        # one doesn't have were added later, and exist only here.
        may_expire = unfinished_issue is not None and (
            state is None or (state == "MERGED" and is_in_merged_pr(branch, prs, ctx))
        )
        if not may_expire or not is_expired(branch, unfinished_issue, ctx, cfg):
            if state == "MERGED" and not is_in_merged_pr(branch, prs, ctx):
                why = describe_commits_not_in_pr(branch, prs, ctx, cfg)
            else:
                why = f"commits not on {default_branch_ref(cfg)}"
            return PruneItem(
                "branch",
                branch,
                "kept (needs human review)",
                f"{pr_label}, {why}",
                needs_review=True,
            )
        what = "leftovers of a build" if "-leftover-" in branch else "failed build"
        pr_label += (
            f", {what}, #{unfinished_issue} is closed, "
            f"last commit more than {KEEP_FAILED_DAYS} days old"
        )
    if dry_run:
        return PruneItem("branch", branch, "would remove", pr_label, would_remove=True)
    if not delete_branch(branch, ctx):
        return PruneItem("branch", branch, "kept (delete failed)", pr_label)
    return PruneItem("branch", branch, "removed", pr_label, removed=True)


def _unclear(kind: str, name: str, exc: GitUnclearError) -> PruneItem:
    return PruneItem(kind, name, "kept (needs human review)", str(exc), needs_review=True)


def prune(ctx: RepoContext, cfg: AutoLoopConfig, *, dry_run: bool = False) -> PruneResult:
    """Prune autoloop worktrees and local autoloop/* branches whose PRs are done.

    With dry_run, nothing is removed; outcomes and stale_worktrees are still computed.
    """
    result = PruneResult(dry_run=dry_run)
    worktrees = list_worktrees(ctx)
    checked_out = {branch: path for path, branch in worktrees if branch}
    worktree_root = ctx.worktree_dir.resolve()

    handled: set[str] = set()
    for wt_path, branch in worktrees:
        resolved = wt_path.resolve()
        if not resolved.is_relative_to(worktree_root):
            continue
        name = str(resolved.relative_to(worktree_root))
        try:
            item, stale = _prune_worktree(wt_path, name, branch, ctx, cfg, dry_run)
        except GitUnclearError as exc:
            item, stale = _unclear("worktree", name, exc), False
        result.items.append(item)
        result.stale_worktrees += stale
        if branch:
            handled.add(branch)

    for branch in list_autoloop_branches(ctx):
        if branch in handled:
            continue
        if branch in checked_out:
            result.items.append(
                PruneItem("branch", branch, "kept (checked out)", str(checked_out[branch]))
            )
            continue
        try:
            result.items.append(_prune_branch(branch, ctx, cfg, dry_run))
        except GitUnclearError as exc:
            result.items.append(_unclear("branch", branch, exc))

    return result


def format_report(result: PruneResult) -> str:
    """Render one line per item, the needs-review list, and a summary of counts."""
    lines = [item.line() for item in result.items]
    if not lines:
        lines.append("Nothing to prune.")
    review = [i for i in result.items if i.needs_review]
    if review:
        lines.append("")
        lines.append("Needs human review:")
        lines.extend(f"  {i.kind} {i.name}: {i.reason}" for i in review)
    lines.append("")
    if result.dry_run:
        lines.append(
            f"Summary (dry run): {result.would_remove} would remove, {result.kept} kept, "
            f"{result.needs_review} needing review"
        )
    else:
        lines.append(
            f"Summary: {result.removed} removed, {result.kept} kept, "
            f"{result.needs_review} needing review"
        )
    return "\n".join(lines)


def main(ctx: RepoContext, cfg: AutoLoopConfig, *, dry_run: bool = False) -> int:
    """Entry point for `autoloop prune`. Always returns 0; kept items are not an error."""
    result = prune(ctx, cfg, dry_run=dry_run)
    print(format_report(result))
    return 0

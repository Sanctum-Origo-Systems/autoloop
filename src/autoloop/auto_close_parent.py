"""Auto-close a parent issue once all of its sub-issues are complete.

Sub-issues carry a ``Parent issue: #N`` reference in their body. When the last
open sub-issue of a parent is closed, the parent can be closed automatically
with a summary comment. This module exposes the GitHub API helpers that the
cleanup workflow invokes.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterable
from typing import TYPE_CHECKING, Protocol

from autoloop.redact import publishable

if TYPE_CHECKING:
    from autoloop.config import RepoContext


# GitHub decides which issues a pull request closes, whatever the wording. Raw GraphQL because older
# gh releases have no --json field for this.
CLOSING_ISSUES_QUERY = """\
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    nameWithOwner
    pullRequest(number: $number) {
      closingIssuesReferences(first: 100) {
        nodes { number repository { nameWithOwner } }
      }
    }
  }
}"""


class _HasRepo(Protocol):
    repo: str


class GhClient:
    """Thin wrapper over the ``gh`` CLI for issue lookup, close, and comment."""

    def __init__(self, repo: str) -> None:
        self.repo = repo

    def list_open_issues(self) -> list[dict]:
        """Return all open issues as dicts with ``number`` and ``body``."""
        return self._list_issues("open")

    def list_all_issues(self) -> list[dict]:
        """Return all issues (open and closed) as dicts with ``number`` and ``body``."""
        return self._list_issues("all")

    def _list_issues(self, state: str) -> list[dict]:
        result = subprocess.run(
            [
                "gh",
                "issue",
                "list",
                "--repo",
                self.repo,
                "--state",
                state,
                "--json",
                "number,body",
                "--limit",
                "100",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return []
        return json.loads(result.stdout)

    def get_issue_body(self, number: int) -> str:
        """Return the body of the given issue, or an empty string on failure."""
        result = subprocess.run(
            [
                "gh",
                "issue",
                "view",
                str(number),
                "--repo",
                self.repo,
                "--json",
                "body",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return ""
        return json.loads(result.stdout).get("body", "") or ""

    def get_closing_issues(self, pr_number: int) -> list[int]:
        """Return the issues of this repo that the given pull request closes.

        Raises RuntimeError if GitHub gives no readable answer, so that the job fails visibly.
        """
        owner, _, name = self.repo.partition("/")
        cmd = ["gh", "api", "graphql", "-f", f"query={CLOSING_ISSUES_QUERY}"]
        cmd += ["-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={pr_number}"]
        result = subprocess.run(cmd, capture_output=True, text=True)
        problem = f"could not read which issues #{pr_number} closes"
        if result.returncode != 0:
            detail = " ".join((result.stderr or "").split())
            raise RuntimeError(f"{problem}: gh exit {result.returncode}: {detail}")
        try:
            repository = json.loads(result.stdout)["data"]["repository"]
            # Taken from the reply because self.repo may differ in case or predate a rename.
            repo_name = repository["nameWithOwner"]
            issues = repository["pullRequest"]["closingIssuesReferences"]["nodes"]
            return [i["number"] for i in issues if i["repository"]["nameWithOwner"] == repo_name]
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"{problem}: unexpected reply from GitHub") from exc

    def close_issue(self, number: int) -> None:
        """Set the given issue's state to closed."""
        subprocess.run(
            ["gh", "issue", "close", str(number), "--repo", self.repo],
            capture_output=True,
            text=True,
        )

    def comment_issue(self, number: int, body: str) -> None:
        """Post a comment on the given issue."""
        subprocess.run(
            [
                "gh",
                "issue",
                "comment",
                str(number),
                "--repo",
                self.repo,
                "--body",
                publishable(body),
            ],
            capture_output=True,
            text=True,
        )


def parse_parent_ref(body: str) -> int | None:
    """Extract the parent issue number from a ``Parent issue: #N`` reference."""
    if not body:
        return None
    match = re.search(r"Parent issue: #(\d+)", body)
    return int(match.group(1)) if match else None


def all_siblings_closed(gh: GhClient, parent_num: int) -> bool:
    """Return True only when no open issue references ``Parent issue: #parent_num``."""
    for issue in gh.list_open_issues():
        if parse_parent_ref(issue.get("body", "") or "") == parent_num:
            return False
    return True


def count_subissues(gh: GhClient, parent_num: int) -> int:
    """Return the total number of issues referencing ``Parent issue: #parent_num``."""
    return sum(
        1
        for issue in gh.list_all_issues()
        if parse_parent_ref(issue.get("body", "") or "") == parent_num
    )


def close_parent_with_comment(gh: GhClient, parent_num: int, sibling_count: int) -> None:
    """Close the parent issue and post an auto-close summary comment."""
    gh.close_issue(parent_num)
    gh.comment_issue(
        parent_num,
        f"Auto-closed: All {sibling_count} sub-issues are now complete.",
    )


def close_parent_chain(
    gh: GhClient, issue_number: int, max_depth: int = 5, already_closed: Iterable[int] = ()
) -> list[int]:
    """Walk up the parent chain, closing each parent whose sub-issues are all done.

    The walk stops at a parent in *already_closed*, whose own parents were handled with it.
    Returns a list of closed parent issue numbers (innermost first).
    """
    closed = []
    current = issue_number
    seen = set(already_closed)
    for _ in range(max_depth):
        parent_num = parse_parent_ref(gh.get_issue_body(current))
        if parent_num is None or parent_num in seen:
            break
        seen.add(parent_num)
        if not all_siblings_closed(gh, parent_num):
            break
        close_parent_with_comment(gh, parent_num, count_subissues(gh, parent_num))
        closed.append(parent_num)
        current = parent_num
    return closed


def check_and_close_parent(
    ctx: RepoContext,
    pr_number: int,
    gh: GhClient | None = None,
    cfg: _HasRepo | None = None,
) -> int | None:
    """Close parent issues when a merged PR completes its last open sub-issue.

    Walks up the parent chain: if closing parent A reveals that A's parent B
    also has all sub-issues closed, B is closed too. Returns the first closed
    parent number, or None when nothing was modified.
    """
    if gh is None:
        if cfg is None:
            raise ValueError("Either gh or cfg must be provided")
        gh = GhClient(repo=cfg.repo)

    closed: list[int] = []
    for issue in gh.get_closing_issues(pr_number):
        closed += close_parent_chain(gh, issue, already_closed=closed)
    return closed[0] if closed else None


def main():
    import sys
    from pathlib import Path

    from autoloop.config import RepoContext, load_config

    ctx = RepoContext(repo_dir=Path.cwd())
    check_and_close_parent(ctx, int(sys.argv[1]), cfg=load_config())


if __name__ == "__main__":
    main()

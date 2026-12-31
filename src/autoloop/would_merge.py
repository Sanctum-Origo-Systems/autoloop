"""Say which pull requests could be merged without the owner, and why (`[merge]` settings).

This only says it. Nothing here merges, and nothing that merges reads it. In doubt, a pull
request is for the owner.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path

from autoloop import attack
from autoloop import implement_issue as impl
from autoloop.config import (
    AutoLoopConfig,
    RepoContext,
    SystemicError,
    default_branch_name,
    default_branch_ref,
    read_merge_rules,
    touches_protected_path,
)
from autoloop.jev_log import AUTOLOOP_BRANCH_RE, _read_jsonl
from autoloop.review_queue import gh_error, read_list, run_gh

LOW, MEDIUM, HIGH = "low", "medium", "high"
WOULD_MERGE, FOR_THE_OWNER = "would merge", "for the owner"
STATEMENTS_FILE = "merge_statements.jsonl"

_REVIEW_MARKER = "<!-- autoloop:review-pr-passed commit={} patch-id={} -->"
_REVIEW_MARKER_RE = re.compile(_REVIEW_MARKER.format("([0-9a-f]{40,64})", "([0-9a-f]{40,64})"))


# --- Which commit was reviewed ---


def mark_review(pr_number: int, commit: str | None, repo_dir: Path, cfg: AutoLoopConfig) -> str:
    """Return the hidden first line for the comment about a passed review of *commit*.

    It is "" without merge rules, and if *commit* isn't what the pull request would merge now.
    The ID of the change is the one of the attack review's marker.
    """
    if not cfg.has_merge_rules or not commit:
        return ""
    try:
        pr = attack._read_pr(pr_number, cfg)
        change = attack._fetch_change(pr, repo_dir, cfg)
    except SystemicError:
        return ""
    is_same = change.commit == commit and pr["baseRefName"] == default_branch_name(cfg)
    if not is_same or not change.patch_id:
        return ""
    return _REVIEW_MARKER.format(commit, change.patch_id) + "\n"


def _read_reviews(
    pr_number: int, account: str, cfg: AutoLoopConfig
) -> tuple[str, attack.LastResult]:
    """Return the commit of the last review, and what is known from attacks on that change.

    The commit is "" if the last review didn't pass. As for the attack, only comments of
    *account* and GitHub's workflows count, and only their first line. Raises RuntimeError if they
    can't be read.
    """
    result = run_gh(
        *("api", "--paginate", f"repos/{cfg.repo}/issues/{pr_number}/comments?per_page=100"),
        *("--jq", ".[] | {login: .user.login, body: .body}"),
    )
    if result.returncode != 0:
        raise RuntimeError(gh_error(result))
    commit = change = ""
    accounts = {account, attack.GITHUB_BOT} - {""}
    comments = list(map(json.loads, filter(None, result.stdout.split("\n"))))
    for comment in comments:
        line = (comment["body"] or "").split("\n", 1)[0].rstrip()
        if (comment["login"] or "").casefold() not in accounts:
            continue
        if line == impl.REVIEW_FAILURE_MARKER:
            commit = change = ""
        elif marker := _REVIEW_MARKER_RE.fullmatch(line):
            commit, change = marker.groups()
    attacks, _ = attack.read_results(comments, account)
    return commit, attacks.get(change, attack.LastResult())


# --- The statement ---


def _own_issue(pr: dict) -> int | None:
    """Return the issue that autoloop built this pull request for, or None if it isn't its own."""
    branch = AUTOLOOP_BRANCH_RE.match(pr.get("headRefName") or "")
    return int(branch[1]) if branch and pr.get("isCrossRepository") is False else None


def _find_label(names: list[str], pr: dict, issues: dict[int, dict]) -> str:
    """Return the first of these labels and where it is, or "". The case doesn't matter."""
    wanted = {name.casefold() for name in names}
    places = {"the pull request": {label["name"] for label in pr["labels"]}}
    places |= {f"issue #{number}": issue["labels"] for number, issue in issues.items()}
    for place, labels in places.items():
        for name in sorted(labels):
            if name.casefold() in wanted:
                return f"label `{name}` on {place}"
    return ""


class Judge:
    """Says for each pull request whether it could be merged without the owner."""

    def __init__(self, cfg: AutoLoopConfig):
        self.cfg = cfg
        self.rules = self._read_rules()
        self.account = self._find_account() if self.rules else ""

    def _read_rules(self) -> AutoLoopConfig | None:
        """Return the settings on the default branch, so that no pull request can change them."""
        path = f"{default_branch_ref(self.cfg)}:./autoloop.toml"
        try:
            result = subprocess.run(
                ["git", "show", path],
                capture_output=True,
                text=True,
                cwd=self.cfg.project_dir or None,
                timeout=30,
            )
            rules = AutoLoopConfig()
            read_merge_rules(tomllib.loads(result.stdout), rules)
        except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
            return None
        return rules if result.returncode == 0 and rules.has_merge_rules else None

    def _find_account(self) -> str:
        """The account that runs autoloop, or "" if it isn't known, as in a GitHub workflow."""
        if self.rules.merge_account:
            return self.rules.merge_account.casefold()
        result = run_gh("api", "user", "--jq", ".login")
        return result.stdout.strip().casefold() if result.returncode == 0 else ""

    def judge(self, pr: dict, row: dict, issues: dict[int, dict], *, has_ci_run: bool) -> dict:
        """Return the level, the verdict and the first reason for it.

        *row* is the pull request's row in the Review Queue, and *issues* are the ones that it
        closes. *has_ci_run* is False if no CI job ran and passed: skipped ones test nothing.
        """
        rest = ""
        try:
            hold, level, reason = self._find_level(pr, row, issues)
            if not hold and level != HIGH:
                reason, rest = self._find_obstacle(pr, row, level, has_ci_run)
            reason = hold or reason
        except (KeyError, TypeError, AttributeError, ValueError):
            level, reason = HIGH, "GitHub's answer couldn't be read"
        if reason:
            return {"level": level, "verdict": FOR_THE_OWNER, "reason": reason}
        passed = "CI and the review passed"
        if level != LOW or rest:
            passed += ", and so did the attack review" + (f", with {rest}" if rest else "")
        reason = f"only files in `merge.low_paths`, {passed}" if level == LOW else passed
        return {"level": level, "verdict": WOULD_MERGE, "reason": reason}

    def _find_level(self, pr: dict, row: dict, issues: dict[int, dict]) -> tuple[str, str, str]:
        """Return the label that holds the pull request back or "", the level, and why it is high."""
        rules, own_issue = self.rules, _own_issue(pr)
        if rules is None:
            ref = default_branch_ref(self.cfg)
            return "", HIGH, f"there are no `[merge]` settings in `autoloop.toml` on {ref}"
        hold = _find_label([impl.ALWAYS_BLOCKING_LABEL, *rules.auto_merge_block_labels], pr, issues)
        if pr["isCrossRepository"] is not False:
            return hold, HIGH, "it comes from a fork"
        if own_issue is None:
            return hold, HIGH, "autoloop didn't build it"
        if pr["baseRefName"] != default_branch_name(self.cfg):
            return hold, HIGH, "it doesn't go into the default branch"
        if own_issue not in issues:
            return hold, HIGH, f"it doesn't say that it closes issue #{own_issue}"
        for number, issue in issues.items():
            if not issue["has_labels"]:
                return hold, HIGH, f"the labels of issue #{number} couldn't be read"
        if label := _find_label(rules.merge_high_labels, pr, issues):
            return hold, HIGH, label
        level, reason = self._rate_files(pr, row)
        return hold, level, reason

    def _rate_files(self, pr: dict, row: dict) -> tuple[str, str]:
        """Return the level that the changed files give, and why it is high."""
        number, rules = pr["number"], self.rules
        try:
            # `gh pr list` doesn't say what a renamed file was called before.
            files = read_list("api", f"repos/{self.cfg.repo}/pulls/{number}/files?per_page=100")
        except RuntimeError as exc:
            row["unknown"].append(f"files of PR #{number}: {exc}")
            return HIGH, "the changed files couldn't be read"
        if not files or len(files) != pr["changedFiles"]:
            return HIGH, f"GitHub listed {len(files)} of {pr['changedFiles']} changed files"
        paths = [file["filename"] for file in files]
        paths += [
            file["previous_filename"]
            for file in files
            if file["status"] == "renamed" or file.get("previous_filename")
        ]
        for setting, prefixes in (
            ("protected_paths", rules.protected_paths),
            ("merge.high_paths", rules.merge_high_paths),
        ):
            for prefix in prefixes:
                if touches_protected_path(paths, [prefix]):
                    return HIGH, f"it changes `{prefix}` (`{setting}`)"
        is_low = all(touches_protected_path([path], rules.merge_low_paths) for path in paths)
        return LOW if is_low else MEDIUM, ""

    def _find_obstacle(self, pr: dict, row: dict, level: str, has_ci_run: bool) -> tuple[str, str]:
        """Return the first reason why a low or medium one can't be merged now, or "".

        The second text is what the attack review found that doesn't hold it back, or "".
        """
        if row["state"] == "draft":
            return "it is a draft", ""
        if row["state"] != "ready" or "merge status pending" in row["notes"]:
            return row["notes"][0], ""
        if row["ci"] != "pass":
            return row["ci"] if row["ci"] == "no checks" else f"CI {row['ci']}", ""
        if not has_ci_run:
            return "no CI job ran", ""
        number = pr["number"]
        try:
            commit, last = _read_reviews(number, self.account, self.cfg)
        except RuntimeError as exc:
            row["unknown"].append(f"comments of PR #{number}: {exc}")
            return "its comments couldn't be read", ""
        if not commit or commit != pr["headRefOid"]:
            if not self.account:
                return "it isn't known which account runs autoloop (`merge.account`)", ""
            return "no passed review of the newest commit", ""
        if last.result == attack.FAULTS:
            return "the attack review found faults", ""
        if last.result == attack.INCOMPLETE:
            return "the attack review didn't finish", ""
        if level == MEDIUM and last.result != attack.PASSED:
            return "no attack review of this change", ""
        return "", last.describe_rest()


# --- The log ---


def _last_entries(file: Path) -> dict[int, dict]:
    """Return {pull request: its last line in the log, without the time}."""
    last = {}
    for entry in _read_jsonl(file):
        entry.pop("time", None)
        last[entry.get("pr")] = entry
    return last


def _find_outcome(number: int, cfg: AutoLoopConfig) -> dict | None:
    """Return what became of a pull request, or None if it is open or GitHub doesn't say."""
    fields = ("--json", "state,headRefOid")
    result = run_gh("pr", "view", str(number), "--repo", cfg.repo, *fields)
    try:
        pr = json.loads(result.stdout)
        outcome = {"MERGED": "merged", "CLOSED": "closed"}.get(pr["state"])
        return {"pr": number, "commit": pr["headRefOid"], "outcome": outcome} if outcome else None
    except (ValueError, KeyError, TypeError):
        return None


def log_statements(
    prs: list[dict], rows: list[dict], cfg: AutoLoopConfig, ctx: RepoContext | None = None
) -> None:
    """Log what is new about autoloop's own pull requests, and what became of the closed ones.

    *prs* are all open pull requests, and *rows* their rows. A log that can't be written is only
    a warning.
    """
    ctx = ctx or RepoContext(Path(cfg.project_dir or "."))
    file = ctx.data_dir / STATEMENTS_FILE
    commits = {pr["number"]: pr.get("headRefOid") for pr in prs if _own_issue(pr)}
    entries = [
        {"pr": row["pr_number"], "commit": commits[row["pr_number"]], **row["merge"]}
        for row in rows
        if row["pr_number"] in commits
    ]
    try:
        is_open = {pr["number"] for pr in prs}
        for number, last in _last_entries(file).items():
            if number not in is_open and "outcome" not in last:
                entries.append(_find_outcome(number, cfg))
        ctx.data_dir.mkdir(parents=True, exist_ok=True)
        with impl._one_at_a_time(ctx.data_dir):
            last = _last_entries(file)
            time = datetime.now(UTC).isoformat(timespec="seconds")
            new = [entry for entry in entries if entry and entry != last.get(entry["pr"])]
            with open(file, "a", encoding="utf-8") as log:
                log.writelines(json.dumps({"time": time, **entry}) + "\n" for entry in new)
    except (OSError, ValueError) as exc:  # ValueError: what is in it can't be read
        print(f"Warning: {STATEMENTS_FILE} couldn't be written: {exc}", file=sys.stderr)

"""Review-queue module: find issue, fetch CI data, rebuild the review-queue body."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

from autoloop.config import REVIEW_QUEUE_LABEL, AutoLoopConfig
from autoloop.redact import clean_output

_GH_TIMEOUT_SECONDS = 20


def run_gh(*args: str) -> subprocess.CompletedProcess:
    """Ask GitHub, with a time limit. If `gh` can't answer, the result says so as for any error."""
    command = ["gh", *args]
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=_GH_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        reason = f"no answer from GitHub after {_GH_TIMEOUT_SECONDS} seconds"
    except (OSError, UnicodeDecodeError) as exc:
        reason = f"could not run gh: {exc}"
    return subprocess.CompletedProcess(command, 1, "", reason)


def gh_error(result: subprocess.CompletedProcess) -> str:
    """Return on one line why this `gh` command failed."""
    reason = " ".join(clean_output(result.stderr or "").split())
    return reason[:300] or f"gh ended with exit code {result.returncode}"


UNREADABLE = "unreadable answer from gh"


def read_list(*args: str) -> list[dict]:
    """Return the list that this `gh` command prints. Raises RuntimeError if there is none.

    Without any entries, `gh` prints `[]`. So an empty answer means that something went wrong.
    """
    result = run_gh(*args)
    if result.returncode != 0:
        raise RuntimeError(gh_error(result))
    try:
        answer = json.loads(result.stdout)
    except json.JSONDecodeError:
        answer = None
    if not isinstance(answer, list):
        raise RuntimeError(UNREADABLE)
    return answer


def _is_missing(result: subprocess.CompletedProcess) -> bool:
    """True if `gh` failed because there is no issue or pull request with this number."""
    return bool(re.search(r"HTTP 4(04|10)|Could not resolve to an issue", result.stderr or ""))


def find_review_queue_issue(cfg: AutoLoopConfig) -> int:
    """Return the issue number of the first open issue labeled ``review-queue``.

    Raises ``RuntimeError`` when none exists.
    """
    result = subprocess.run(
        [
            "gh",
            "issue",
            "list",
            "--repo",
            cfg.repo,
            "--label",
            REVIEW_QUEUE_LABEL,
            "--state",
            "open",
            "--json",
            "number",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Failed to list review-queue issues: {result.stderr.strip()}")
    issues = json.loads(result.stdout)
    if not issues:
        raise RuntimeError(f"No open issue with label '{REVIEW_QUEUE_LABEL}' found")
    return issues[0]["number"]


# Name of the cleanup workflow job that runs ``autoloop review-queue``. Its own check run
# is ignored, or every PR would show CI as pending while the refresh runs.
REVIEW_QUEUE_CHECK_NAME = "review-queue"


# The job in the link of a check that GitHub Actions ran.
_JOB_LINK_RE = re.compile(r"/actions/runs/(\d+)/job/(\d+)")


STEPS_UNREADABLE = "the steps of the failed job couldn't be read"


def fetch_jobs(run_id: int | str, cfg: AutoLoopConfig) -> list[dict] | None:
    """Return the jobs of a workflow run, or None if GitHub doesn't say.

    In a private repo, a workflow needs `actions: read` for this.
    """
    result = run_gh("api", f"repos/{cfg.repo}/actions/runs/{run_id}/jobs?per_page=100")
    try:
        return json.loads(result.stdout)["jobs"] if result.returncode == 0 else None
    except (ValueError, KeyError, TypeError):
        return None


def ran_no_step(job: dict) -> bool:
    """True if the job ended before its first step, for example because no machine was free."""
    return job.get("steps") == []


def _has_real_failure(checks: list[dict], cfg: AutoLoopConfig, notes: list[str]) -> bool:
    """True if one of these failed checks ran, or if GitHub doesn't say whether it did.

    If its steps couldn't be read, *notes* gets a note about that.
    """
    not_run: dict[str, set[str]] = {}
    for check in checks:
        link = _JOB_LINK_RE.search(check.get("link") or "")
        if not link:
            return True
        run_id, job_id = link.groups()
        if run_id not in not_run:
            jobs = fetch_jobs(run_id, cfg)
            if jobs is None:
                notes.append(STEPS_UNREADABLE)
                return True
            not_run[run_id] = {str(job.get("id")) for job in jobs if ran_no_step(job)}
        if job_id not in not_run[run_id]:
            return True
    return False


def fetch_ci_status(
    pr_number: int,
    cfg: AutoLoopConfig,
    problems: list[str] | None = None,
    notes: list[str] | None = None,
    passed: list[str] | None = None,
) -> str:
    """Return the state of a pull request's checks, as `gh pr checks` lists them.

    It is the first of these that fits: ``fail``, ``not run`` (a job was cancelled, or failed
    without running a step), ``pending``, ``pass``. ``no checks`` means that there are none, and
    ``unknown`` that GitHub can't be asked. The reason for that is added to *problems*.
    A job whose steps can't be read counts as failed, and *notes* says so.
    A skipped job counts as passed. *passed* gets the names of those that ran and passed.

    The ``review-queue`` job's own check run is excluded.
    """
    result = run_gh(
        "pr", "checks", str(pr_number), "--repo", cfg.repo, "--json", "bucket,name,link"
    )
    if result.returncode != 0 and "no checks reported" in (result.stderr or ""):
        return "no checks"
    try:
        checks = json.loads(result.stdout) if result.returncode == 0 else None
    except json.JSONDecodeError:
        checks = None
    if not isinstance(checks, list):
        if problems is not None:
            reason = gh_error(result) if result.returncode else UNREADABLE
            problems.append(f"CI of PR #{pr_number}: {reason}")
        return "unknown"
    checks = [c for c in checks if c.get("name") != REVIEW_QUEUE_CHECK_NAME]
    if passed is not None:
        passed += [c.get("name", "") for c in checks if c.get("bucket") == "pass"]
    if not checks:
        return "no checks"
    failed = [c for c in checks if c.get("bucket") == "fail"]
    if failed and _has_real_failure(failed, cfg, [] if notes is None else notes):
        return "fail"
    buckets = {c.get("bucket", "") for c in checks}
    if failed or "cancel" in buckets:
        return "not run"
    if "pending" in buckets:
        return "pending"
    return "pass"


# An opening code fence, indented or on a list item's first line.
_OPEN_FENCE_RE = re.compile(r"^([ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)*)(`{3,}|~{3,})(.*)$")
_CLOSE_FENCE_RE = re.compile(r"^([ \t]*)(`{3,}|~{3,})[ \t]*$")

# Inline code within one line: a run of backticks up to the next run of the same length.
_INLINE_CODE_RE = re.compile(r"(?<![`\\])(`+)(?!`)[^\n]+?(?<!`)\1(?!`)")

# Stands in for removed code, so that a pattern can't match across it.
_CODE_PLACEHOLDER = "```"


def _split_inline_code(text: str) -> list[tuple[str, bool]]:
    """Split non-fenced *text* into ``(chunk, is_code)`` segments for inline backtick spans."""
    segments: list[tuple[str, bool]] = []
    pos = 0
    for match in _INLINE_CODE_RE.finditer(text):
        if match.start() > pos:
            segments.append((text[pos : match.start()], False))
        segments.append((match.group(0), True))
        pos = match.end()
    if pos < len(text):
        segments.append((text[pos:], False))
    return segments


def iter_markdown_segments(body: str, *, inline: bool = False) -> list[tuple[str, bool]]:
    """Split *body* into ``(text, is_code)`` segments.

    Closed fenced code blocks (backticks or tildes; a fence closes only on the
    same character with at least the same length) are marked ``is_code=True``,
    including fences inside list items.
    An unclosed fence is left as ordinary text so nothing after it is dropped.
    When *inline* is true, backtick inline code spans outside fences are also
    marked ``is_code=True``.
    """
    segments: list[tuple[str, bool]] = []
    plain_buf: list[str] = []
    fence_buf: list[str] = []
    fence: str | None = None
    max_indent = 0

    def _flush_plain() -> None:
        if not plain_buf:
            return
        chunk = "".join(plain_buf)
        plain_buf.clear()
        if inline:
            segments.extend(_split_inline_code(chunk))
        else:
            segments.append((chunk, False))

    for line in body.splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        if fence is None:
            match = _OPEN_FENCE_RE.match(bare)
            if match:
                prefix, marker, info = match.groups()
                if marker[0] != "`" or "`" not in info:
                    fence = marker
                    # A fence indented further than this is part of the sample, not its end.
                    max_indent = len(prefix.expandtabs(4)) + 3
                    fence_buf.append(line)
                    continue
            plain_buf.append(line)
        else:
            fence_buf.append(line)
            closing = _CLOSE_FENCE_RE.match(bare)
            if (
                closing
                and closing.group(2).startswith(fence)
                and len(closing.group(1).expandtabs(4)) <= max_indent
            ):
                _flush_plain()
                segments.append(("".join(fence_buf), True))
                fence_buf.clear()
                fence = None

    # An unclosed fence stays ordinary text so trailing content is never dropped.
    if fence_buf:
        plain_buf.extend(fence_buf)
    _flush_plain()
    return segments


def strip_markdown_code(body: str, *, inline: bool = False) -> str:
    """Return *body* with closed fenced code blocks (and optionally inline code) blanked out.

    Each piece of code becomes three backticks, so the text around it isn't joined up.
    An unclosed fence is left intact so text after it is never dropped.
    """
    parts: list[str] = []
    for text, is_code in iter_markdown_segments(body, inline=inline):
        if is_code:
            text = _CODE_PLACEHOLDER + ("\n" if text.endswith("\n") else "")
        parts.append(text)
    return "".join(parts)


# "Depends on:" followed by a run of #N refs separated by commas, spaces, or "and".
# Separators use [ \t] so a list never spills onto the next line.
_DEPENDS_ON_RE = re.compile(
    r"Depends on:?\s*(#\d+(?:(?:[ \t]*,[ \t]*(?:and[ \t]+)?|[ \t]+and[ \t]+|[ \t]+)#\d+)*)",
    re.IGNORECASE,
)


def parse_dependency_numbers(body: str) -> list[int]:
    """Extract every issue number from all ``Depends on: #A, #B and #C`` lists in *body*.

    Numbers are returned in order of appearance with duplicates removed.
    Dependencies inside fenced code blocks or inline code are ignored.
    """
    numbers: list[int] = []
    for match in _DEPENDS_ON_RE.finditer(strip_markdown_code(body, inline=True)):
        for n in re.findall(r"#(\d+)", match.group(1)):
            if int(n) not in numbers:
                numbers.append(int(n))
    return numbers


# --- Review-queue issue body: Open table built from live PR state ---

_MERGEABLE_RETRIES = 3
_MERGEABLE_RETRY_DELAY = 2.0
_CLOSED_FETCH_LIMIT = 50
_PARALLEL_CALLS = 8
DONE_LIMIT = 10

STATE_ORDER = ("ready", "needs update", "blocked", "draft")
_PRIORITY_LABELS = ("p0", "p1", "p2")

_CLOSES_RE = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s*#(\d+)", re.IGNORECASE)

# Zero-width space inserted after "@" so titles never produce a mention.
_ZWSP = "​"


def _sleep(seconds: float) -> None:
    """Sleep between mergeability re-queries (patched in tests)."""
    time.sleep(seconds)


def parse_closes_numbers(body: str) -> list[int]:
    """Return the issue number of every ``Closes #N`` in a PR *body*, each one once."""
    return list(dict.fromkeys(int(number) for number in _CLOSES_RE.findall(body or "")))


def parse_closes_number(body: str) -> int | None:
    """Return the issue number from the first ``Closes #N`` in a PR *body*, or ``None``."""
    return next(iter(parse_closes_numbers(body)), None)


def escape_cell(text: str) -> str:
    """Make *text* safe for a markdown table cell.

    ``|`` becomes ``\\|``, newlines become spaces, and ``@`` is followed by a zero-width
    space so the body never contains a raw ``@user`` mention.
    """
    text = re.sub(r"\r\n|\r|\n", " ", text or "")
    text = text.replace("|", "\\|")
    return text.replace("@", "@" + _ZWSP)


def _label_names(labels: list[dict] | None) -> set[str]:
    return {label.get("name", "") for label in labels or []}


def _has_labels(issue: dict) -> bool:
    """True if GitHub's answer says which labels the issue has, also if it has none."""
    labels = issue.get("labels")
    return isinstance(labels, list) and all(label.get("name") for label in labels)


def priority_rank(pr_labels: set[str], issue_labels: set[str]) -> int:
    """Return 0/1/2 for p0/p1/p2 (PR labels first, then linked issue), 3 when unlabelled."""
    for labels in (pr_labels, issue_labels):
        for rank, name in enumerate(_PRIORITY_LABELS):
            if name in labels:
                return rank
    return len(_PRIORITY_LABELS)


def list_open_prs(cfg: AutoLoopConfig) -> list[dict]:
    """Return every open PR in the repo, regardless of author."""
    fields = ["number,title,body,url,isDraft,mergeable,labels,files"]
    if cfg.has_merge_rules:
        fields.append("headRefName,headRefOid,baseRefName,isCrossRepository,changedFiles")
    try:
        return read_list(
            *("pr", "list", "--repo", cfg.repo, "--state", "open", "--limit", "500"),
            *("--json", ",".join(fields)),
        )
    except RuntimeError as exc:
        raise RuntimeError(f"Failed to list open PRs: {exc}") from exc


def _list_closed_prs(cfg: AutoLoopConfig) -> list[dict]:
    """Return recently closed (merged or unmerged) PRs, enough to pick the latest few.

    Uses the REST pulls endpoint sorted by last update, so a PR opened long ago but closed
    recently is still included. ``gh pr list`` orders by creation date and would miss it.
    REST fields are mapped to the ``closedAt``/``mergedAt`` keys ``format_done_table`` reads.
    """
    endpoint = (
        f"repos/{cfg.repo}/pulls?state=closed&sort=updated&direction=desc"
        f"&per_page={_CLOSED_FETCH_LIMIT}"
    )
    result = subprocess.run(["gh", "api", endpoint], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"Failed to list closed PRs: {result.stderr.strip()}")
    return [
        {
            "number": pr["number"],
            "title": pr.get("title", ""),
            "body": pr.get("body") or "",
            "closedAt": pr.get("closed_at"),
            "mergedAt": pr.get("merged_at"),
        }
        for pr in json.loads(result.stdout or "[]")
    ]


def _fetch_mergeable(pr_number: int, cfg: AutoLoopConfig, problems: list[str]) -> str:
    """Return the PR's ``mergeable`` value (``MERGEABLE``/``CONFLICTING``/``UNKNOWN``)."""
    result = run_gh("pr", "view", str(pr_number), "--repo", cfg.repo, "--json", "mergeable")
    if result.returncode != 0:
        problems.append(f"merge status of PR #{pr_number}: {gh_error(result)}")
        return "UNKNOWN"
    try:
        return json.loads(result.stdout).get("mergeable") or "UNKNOWN"
    except json.JSONDecodeError:
        problems.append(f"merge status of PR #{pr_number}: {UNREADABLE}")
        return "UNKNOWN"


def resolve_mergeable(
    pr_number: int, initial: str | None, cfg: AutoLoopConfig, problems: list[str] | None = None
) -> str:
    """Re-query an ``UNKNOWN`` mergeable value a few times with a short delay.

    If the last answer couldn't be read, the reason is added to *problems*.
    """
    mergeable = initial or "UNKNOWN"
    failed: list[str] = []
    for _ in range(_MERGEABLE_RETRIES):
        if mergeable != "UNKNOWN":
            break
        _sleep(_MERGEABLE_RETRY_DELAY)
        failed = []
        mergeable = _fetch_mergeable(pr_number, cfg, failed)
    if problems is not None:
        problems += failed
    return mergeable


def _fetch_issue_details(issue_number: int, cfg: AutoLoopConfig, problems: list[str]) -> dict:
    """Return ``{"body": str, "labels": set[str]}`` for an issue (empty on failure).

    ``has_labels`` is False if the answer doesn't say which labels there are.
    """
    result = run_gh("issue", "view", str(issue_number), "--repo", cfg.repo, "--json", "body,labels")
    if result.returncode != 0:
        if not _is_missing(result):
            problems.append(f"issue #{issue_number}: {gh_error(result)}")
        return {"body": "", "labels": set(), "has_labels": False}
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        problems.append(f"issue #{issue_number}: {UNREADABLE}")
        return {"body": "", "labels": set(), "has_labels": False}
    return {
        "body": data.get("body", "") or "",
        "labels": _label_names(data.get("labels")),
        "has_labels": _has_labels(data),
    }


def _is_open(number: int, cfg: AutoLoopConfig, problems: list[str]) -> bool:
    """Return True when issue or PR *number* is open, or when GitHub doesn't say."""
    result = run_gh("api", f"repos/{cfg.repo}/issues/{number}", "--jq", ".state")
    if result.returncode != 0:
        if not _is_missing(result):
            problems.append(f"dependency #{number}: {gh_error(result)}")
        return True
    state = result.stdout.strip().lower()
    if state not in ("open", "closed"):
        problems.append(f"dependency #{number}: {UNREADABLE}")
    return state != "closed"


def find_overlaps(prs: list[dict]) -> dict[int, list[int]]:
    """Map each PR number to the other PRs that change at least one of the same files.

    PRs that share no file with another PR are left out.
    """
    files = {pr["number"]: {f.get("path", "") for f in pr.get("files") or []} for pr in prs}
    overlaps: dict[int, list[int]] = {}
    for number, paths in files.items():
        others = sorted(n for n, p in files.items() if n != number and paths & p)
        if others:
            overlaps[number] = others
    return overlaps


def build_open_rows(
    prs: list[dict], cfg: AutoLoopConfig, open_issues: list[dict] | None = None
) -> list[dict]:
    """Classify each open PR and return rows ordered by state, priority, then PR number.

    State precedence is draft > blocked > needs update > ready. The first ``ready`` row
    whose CI is known and not pending gets ``next=True``. A PR sharing a changed file with
    another open PR gets an ``overlaps #N`` note, which does not affect its state. ``unknown``
    has the reason for everything that couldn't be read.

    *open_issues*, with body and labels, saves asking GitHub about these again.

    With merge rules, ``merge`` says whether the PR could be merged without the owner, and why.
    """
    judge = None
    if cfg.has_merge_rules:
        from autoloop.would_merge import Judge

        judge = Judge(cfg)
    # On GitLab, #5 is always the issue, whatever merge request !5 is.
    is_shared = cfg.forge == "github"
    open_pr_numbers = {pr["number"] for pr in prs} if is_shared else set()
    known = {
        issue["number"]: {
            "body": issue.get("body") or "",
            "labels": _label_names(issue.get("labels")),
            "has_labels": _has_labels(issue),
        }
        for issue in open_issues or []
    }
    overlaps = find_overlaps(prs)
    open_cache: dict[int, bool] = {}

    def dep_is_open(number: int, unknown: list[str]) -> bool:
        if number in open_pr_numbers or number in known:
            return True
        if number not in open_cache:
            open_cache[number] = _is_open(number, cfg, unknown)
        return open_cache[number]

    def build_row(pr: dict) -> dict:
        number = pr["number"]
        pr_body = pr.get("body", "") or ""
        unknown: list[str] = []
        issue_number = parse_closes_number(pr_body)
        if issue_number is None:
            issue = {"body": "", "labels": set()}
        else:
            issue = known.get(issue_number) or _fetch_issue_details(issue_number, cfg, unknown)

        deps = []
        for dep in parse_dependency_numbers(pr_body) + parse_dependency_numbers(issue["body"]):
            if dep not in deps and dep not in (number if is_shared else None, issue_number):
                deps.append(dep)
        blocking = [d for d in deps if dep_is_open(d, unknown)]

        ci_notes: list[str] = []
        passed: list[str] = []
        ci = fetch_ci_status(number, cfg, unknown, ci_notes, passed)
        notes = []
        if pr.get("isDraft"):
            state = "draft"
        elif blocking:
            state = "blocked"
            notes.append("blocked by " + ", ".join(f"#{d}" for d in blocking))
        else:
            mergeable = resolve_mergeable(number, pr.get("mergeable"), cfg, unknown)
            if mergeable == "CONFLICTING":
                notes.append("merge conflict")
            if ci == "fail":
                notes += ["CI failing", *ci_notes]
            elif ci == "not run":
                notes.append("CI not run")
            if notes:
                state = "needs update"
            else:
                state = "ready"
                if mergeable == "UNKNOWN":
                    notes.append("merge status pending")
        if number in overlaps:
            mark = "#" if is_shared else "!"
            notes.append("overlaps " + ", ".join(f"{mark}{n}" for n in overlaps[number]))

        row = {
            "pr_number": number,
            "issue_number": issue_number,
            "title": pr.get("title", ""),
            "url": pr.get("url", ""),
            "state": state,
            "ci": ci,
            "priority": priority_rank(_label_names(pr.get("labels")), issue["labels"]),
            "notes": notes,
            "next": False,
            "unknown": unknown,
        }
        if judge:
            issues = {} if issue_number is None else {issue_number: issue}
            for other in parse_closes_numbers(pr_body)[1:]:
                issues[other] = known.get(other) or _fetch_issue_details(other, cfg, unknown)
            row["merge"] = judge.judge(pr, row, issues, has_ci_run=bool(passed))
        return row

    with ThreadPoolExecutor(_PARALLEL_CALLS) as pool:
        rows = list(pool.map(build_row, prs))
    rows.sort(key=lambda r: (STATE_ORDER.index(r["state"]), r["priority"], r["pr_number"]))
    for row in rows:
        if row["state"] == "ready" and row["ci"] not in ("pending", "unknown"):
            row["next"] = True
            break
    return rows


def describe_merge(merge: dict) -> str:
    """Return on one line whether a PR could be merged without the owner, and why."""
    return f"{merge['level']}, {merge['verdict']}: {merge['reason']}"


def format_open_table(rows: list[dict]) -> str:
    """Return the Open markdown table with columns Next/PR/Issue/Title/State/CI/Notes.

    With merge rules, there is one more, Merge.
    """
    if not rows:
        return "_No open PRs._"
    lines = [
        "| Next | PR | Issue | Title | State | CI | Notes |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    if "merge" in rows[0]:
        lines = [f"{lines[0]} Merge |", f"{lines[1]} --- |"]
    for row in rows:
        issue = f"#{row['issue_number']}" if row["issue_number"] is not None else "-"
        lines.append(
            f"| {'next' if row['next'] else ''} | #{row['pr_number']} | {issue}"
            f" | {escape_cell(row['title'])} | {row['state']} | {row['ci']}"
            f" | {'; '.join(row['notes'])} |"
        )
        if "merge" in row:
            lines[-1] += f" {escape_cell(describe_merge(row['merge']))} |"
    return "\n".join(lines)


def format_done_table(closed_prs: list[dict]) -> str:
    """Return the Done markdown table of the most recently closed PRs, newest first.

    Built only from *closed_prs*, never from a previous body, and capped at ``DONE_LIMIT``.
    """
    latest = sorted(closed_prs, key=lambda pr: pr.get("closedAt") or "", reverse=True)
    latest = latest[:DONE_LIMIT]
    if not latest:
        return "_None yet._"
    lines = [
        "| PR | Issue | Title | Result |",
        "| --- | --- | --- | --- |",
    ]
    for pr in latest:
        issue_number = parse_closes_number(pr.get("body", "") or "")
        issue = f"#{issue_number}" if issue_number is not None else "-"
        merged_at = pr.get("mergedAt")
        result = f"merged {merged_at[:10]}" if merged_at else "closed, not merged"
        lines.append(
            f"| #{pr['number']} | {issue} | {escape_cell(pr.get('title', ''))} | {result} |"
        )
    return "\n".join(lines)


def _section_markers(name: str) -> tuple[str, str]:
    return f"<!-- review-queue:{name}:start -->", f"<!-- review-queue:{name}:end -->"


def read_section(body: str, name: str) -> str | None:
    """Return the text between the ``name`` section markers in *body*, or ``None``."""
    start, end = _section_markers(name)
    pattern = re.escape(start) + r"\n?(.*?)\n?" + re.escape(end)
    match = re.search(pattern, body or "", re.DOTALL)
    return match.group(1) if match else None


def build_queue_body(open_table: str, done: str) -> str:
    """Return the review-queue issue body with marker-wrapped Open and Done sections."""
    open_start, open_end = _section_markers("open")
    done_start, done_end = _section_markers("done")
    return (
        "## Review Queue\n\n"
        "### Open\n\n"
        f"{open_start}\n{open_table}\n{open_end}\n\n"
        "### Done\n\n"
        f"{done_start}\n{done}\n{done_end}\n"
    )


def refresh_review_queue(cfg: AutoLoopConfig) -> None:
    """Rebuild the review-queue issue body from live PR state.

    Does nothing when no review-queue issue exists. The Done section is recomputed from
    the most recently closed PRs on every refresh, even when no PRs are open; the
    current issue body is never read.
    """
    try:
        rq_number = find_review_queue_issue(cfg)
    except RuntimeError:
        return None

    prs = list_open_prs(cfg)
    rows = build_open_rows(prs, cfg)
    if cfg.has_merge_rules:
        from autoloop.would_merge import log_statements

        log_statements(prs, rows, cfg)
    done = format_done_table(_list_closed_prs(cfg))
    body = build_queue_body(format_open_table(rows), done)

    fd, path = tempfile.mkstemp(prefix="review-queue-", suffix=".md")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(body)
        result = subprocess.run(
            ["gh", "issue", "edit", str(rq_number), "--repo", cfg.repo, "--body-file", path],
            capture_output=True,
            text=True,
        )
    finally:
        os.unlink(path)
    if result.returncode != 0:
        raise RuntimeError(f"Failed to edit review-queue issue: {result.stderr.strip()}")
    return None

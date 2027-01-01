"""`autoloop status`: what needs a person, what is running, and what comes next."""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from autoloop import config, implement_issue
from autoloop.config import AutoLoopConfig, RepoContext, SystemicError, default_branch_name
from autoloop.gitlab import as_typed, say
from autoloop.mcp_server import _format_remaining, _read_last_runs
from autoloop.redact import clean_output
from autoloop.review_queue import (
    STEPS_UNREADABLE,
    build_open_rows,
    describe_merge,
    fetch_jobs,
    list_open_prs,
    parse_dependency_numbers,
    ran_no_step,
    read_list,
)
from autoloop.run_loop import read_last_end
from autoloop.running import find_run_without_issue, list_running_builds
from autoloop.would_merge import log_statements

# Labels that say that an issue waits for a person.
WAITING_LABELS = ("needs-human", "needs-design", "question")
_FAILED = ("failure", "timed_out", "startup_failure")
_ISSUE_LIMIT = 1000
_TIMEOUT_SECONDS = 20
_SHOWN_READY = 5


def _plain(text: object) -> str:
    """Return *text* from GitHub on one line, without anything that could control a terminal."""
    line = " ".join(clean_output(str(text or "")).split())
    return "".join(char for char in line if char.isprintable())


def _labels(issue: dict) -> set[str]:
    return {label["name"].casefold() for label in issue.get("labels") or []}


# --- Questions to GitHub ---


def _list_open_issues(cfg: AutoLoopConfig) -> list[dict]:
    issues = read_list(
        *("issue", "list", "--repo", cfg.repo, "--state", "open", "--limit", str(_ISSUE_LIMIT)),
        *("--json", "number,title,body,labels,url"),
    )
    # All fields are read here, so that a strange answer is noticed at once.
    return [{key: i[key] for key in ("number", "title", "body", "labels", "url")} for i in issues]


def _find_failed_ci(cfg: AutoLoopConfig) -> list[dict]:
    """Return an entry for each workflow whose last run for a push to the default branch failed.

    A run that was cancelled says nothing, so the one before it counts.
    """
    branch = default_branch_name(cfg)
    runs = read_list(
        *("run", "list", "--repo", cfg.repo, "--branch", branch, "--event", "push"),
        *("--status", "completed", "--limit", "50"),
        *("--json", "databaseId,workflowDatabaseId,workflowName,conclusion,url"),
    )
    last: dict[int, dict] = {}
    for run in runs:  # newest first
        if run["conclusion"] in ("success", *_FAILED):
            last.setdefault(run["workflowDatabaseId"], run)
    entries = []
    for run in last.values():
        if run["conclusion"] == "success":
            continue
        jobs = fetch_jobs(run["databaseId"], cfg)
        failed = [job for job in jobs or [] if job.get("conclusion") in _FAILED]
        is_not_run = bool(failed) and all(map(ran_no_step, failed))
        reason = f"the last CI run {'did not run' if is_not_run else 'failed'}"
        if jobs is None:
            reason += f"; {STEPS_UNREADABLE}"
        entries.append(
            {
                "type": "default branch",
                "number": None,
                "title": f"{_plain(run['workflowName'])} on {_plain(branch)}",
                "reason": reason,
                "url": run["url"],
                "command": None,
            }
        )
    return entries


def _waits_for_issue(issue: dict, open_numbers: set[int]) -> bool:
    """True if `implement` skips the issue because of a `Depends on:` line."""
    if open_numbers & set(parse_dependency_numbers(issue.get("body") or "")):
        return True
    return not implement_issue.dependencies_met(issue, timeout=_TIMEOUT_SECONDS)


# --- The parts ---


def _pull_request_entry(row: dict, cfg: AutoLoopConfig) -> dict:
    number, notes = row["pr_number"], list(row["notes"])
    page = f"gitlab.com/{cfg.repo}/-/merge_requests" if cfg.forge == "gitlab" else ""
    page = page or f"github.com/{cfg.repo}/pull"
    if row["state"] == "ready":
        ci = {"pass": [], "no checks": ["no checks"]}.get(row["ci"], [f"CI {row['ci']}"])
        notes = ["can be reviewed", *ci, *notes]
    elif row["ci"] == "unknown":
        notes.append("CI unknown")
    can_fix = "merge conflict" in notes or "CI failing" in notes
    entry = {
        "type": "pull request",
        "number": number,
        "title": _plain(row["title"]),
        "reason": "; ".join(notes),
        "url": row["url"] or f"https://{page}/{number}",
        "command": f"autoloop fix-pr {number}" if can_fix else None,
    }
    if "merge" in row:
        entry["merge"] = {key: _plain(value) for key, value in row["merge"].items()}
    return entry


def _issue_entry(issue: dict, reason: str, command: str | None = None) -> dict:
    return {
        "type": "issue",
        "number": issue["number"],
        "title": _plain(issue["title"]),
        "reason": reason,
        "url": issue["url"],
        "command": command,
    }


def _waiting_issues(issues: list[dict], is_running, cfg: AutoLoopConfig) -> list[dict]:
    """Return an entry for each open issue that waits for a person."""
    entries = []
    for issue in sorted(issues, key=lambda i: i["number"]):
        number, labels = issue["number"], _labels(issue)
        reasons, command = [name for name in WAITING_LABELS if name in labels], None
        if "in-progress" in labels and not is_running(number):
            reasons.append("in-progress, but no build is running on this machine")
            change = ["gh", "issue", "edit", str(number), "--repo", cfg.repo]
            command = as_typed([*change, *implement_issue.BACK_TO_READY], cfg.forge)
        if reasons:
            entries.append(_issue_entry(issue, "; ".join(reasons), command))
    return entries


def _list_timers(prefix: str) -> list[str]:
    try:
        result = subprocess.run(
            ["systemctl", "--user", "list-timers"],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SECONDS,
        )
    except OSError:  # no systemd here
        return []
    lines = result.stdout.splitlines() if result.returncode == 0 else []
    return [_plain(line) for line in lines if prefix in line]


def _last_run(run: dict | None, number_key: str) -> dict | None:
    if run is None:
        return None
    return {
        number_key: run.get(number_key),
        "success": bool(run.get("success")),
        "cost_usd": run.get("cost_usd") or 0,
        "timestamp": _plain(run.get("timestamp")),
    }


def _empty_report() -> dict:
    return {
        "needs_you": [],
        "running": [],
        "last_run_end": None,
        "next": {"ready": None, "waiting": None, "timers": []},
        "last_implement": None,
        "last_review": None,
        "unknown": [],
    }


def build_report(cfg: AutoLoopConfig, ctx: RepoContext) -> dict:
    """Return everything that `autoloop status` shows. `--json` prints it as it is.

    `unknown` has what couldn't be read. The lists of issues in `next` are None then.
    """
    report = _empty_report()
    implement_issue.cfg = cfg

    def ask(part: str, question):
        """Return the answer, or None if there is none. The reason goes into `unknown`."""
        try:
            return question()
        except (RuntimeError, SystemicError, OSError, subprocess.TimeoutExpired) as exc:
            reason = say(_plain(exc))
        except (ValueError, KeyError, TypeError, AttributeError):
            reason = "unexpected answer"
        report["unknown"].append({"part": part, "reason": reason})
        return None

    # Looked up before and after, so that a build that starts or ends meanwhile isn't missed.
    builds = list_running_builds(ctx)
    with ThreadPoolExecutor() as pool:
        prs = pool.submit(ask, "pull requests", lambda: list_open_prs(cfg))
        issues = pool.submit(ask, "issues", lambda: _list_open_issues(cfg))
        failed_ci = pool.submit(ask, "CI of the default branch", lambda: _find_failed_ci(cfg))
        timers = pool.submit(ask, "timers", lambda: _list_timers(cfg.timer_prefix))
    prs, issues = prs.result(), issues.result()
    report["next"]["timers"] = timers.result() or []
    if len(issues or []) >= _ISSUE_LIMIT:
        reason = f"only the newest {_ISSUE_LIMIT} were read"
        report["unknown"].append({"part": "issues", "reason": reason})
    now_running = list_running_builds(ctx)
    other_run = find_run_without_issue(ctx.repo_dir, builds + now_running)
    numbers = {build["issue"] for build in builds + now_running}

    rows = ask("pull requests", lambda: build_open_rows(prs or [], cfg, issues)) or []
    if cfg.has_merge_rules and prs is not None:
        log_statements(prs, rows, cfg, ctx)
    for row in rows:
        reasons = [{"part": "pull requests", "reason": say(_plain(why))} for why in row["unknown"]]
        report["unknown"] += reasons
    waiting = ask(
        "issues",
        lambda: _waiting_issues(issues or [], lambda n: other_run or n in numbers, cfg),
    )
    report["needs_you"] = [
        *(failed_ci.result() or []),
        *(_pull_request_entry(r, cfg) for r in rows if r["state"] in ("ready", "needs update")),
        *(waiting or []),
    ]

    titles = {issue["number"]: _plain(issue["title"]) for issue in issues or []}
    report["running"] = [
        {**build, "title": titles.get(build["issue"], "")} for build in now_running
    ]
    if other_run:
        report["running"].append({"issue": None, "pid": other_run, "since": None, "title": ""})

    if end := read_last_end(ctx):
        report["last_run_end"] = {**end, "reason": _plain(end["reason"])}

    if issues is not None:
        # On GitLab, merge requests have numbers of their own.
        numbered_with = prs or [] if cfg.forge == "github" else []
        ask("issues", lambda: report["next"].update(_sort_ready(issues, numbered_with)))
    last_impl, last_review = ask("run history", lambda: _read_last_runs(ctx)) or (None, None)
    report["last_implement"] = _last_run(last_impl, "issue")
    report["last_review"] = _last_run(last_review, "pr_number")
    return report


def _sort_ready(issues: list[dict], prs: list[dict]) -> dict:
    """Return the issues that can be built, by priority, and the ones that wait for another one.

    `implement` makes `blocked` issues `ready` again when nothing blocks them any more.
    """
    open_numbers = {item["number"] for item in [*issues, *prs]}
    chosen = [
        issue
        for issue in issues
        if _labels(issue) & {"ready", "blocked"}
        and not _labels(issue) & implement_issue.PARKED_LABELS
    ]
    chosen.sort(key=lambda i: (implement_issue.priority_rank(i), i["number"]))
    with ThreadPoolExecutor() as pool:
        waits = list(pool.map(lambda issue: _waits_for_issue(issue, open_numbers), chosen))
    entries = [
        {"number": i["number"], "title": _plain(i["title"]), "url": i["url"]} for i in chosen
    ]
    return {
        "ready": [entry for entry, wait in zip(entries, waits, strict=True) if not wait],
        "waiting": [entry for entry, wait in zip(entries, waits, strict=True) if wait],
    }


# --- Output ---


def _print_needs_you(report: dict) -> None:
    entries, unknown = report["needs_you"], report["unknown"]
    print(f"Needs you: {len(entries) or ('unknown' if unknown else 'nothing')}")
    for entry in entries:
        name = {"pull request": say(f"PR #{entry['number']} "), "issue": f"#{entry['number']} "}
        print(f"  {name.get(entry['type'], '')}{entry['title']}: {entry['reason']}")
        if "merge" in entry:
            print(f"    {describe_merge(entry['merge'])}")
        print(f"    {entry['url']}")
        if entry["command"]:
            print(f"    {entry['command']}")
    for item in unknown:
        print(f"  {say(item['part'])}: unknown ({item['reason']})")


def _print_running(report: dict) -> None:
    if not report["running"]:
        end = report["last_run_end"]
        why = ""
        if end:
            time = datetime.fromisoformat(end["time"])
            why = f" (`autoloop run` ended {time:%Y-%m-%d %H:%M} UTC: {end['reason']})"
        print(f"Running: nothing{why}")
    for build in report["running"]:
        if build["issue"] is None:
            print(f"Running: a run with PID {build['pid']}, which is not building an issue now")
            continue
        since = datetime.fromisoformat(build["since"])
        minutes = _format_remaining((datetime.now(UTC) - since).total_seconds())
        name = f"#{build['issue']} {build['title']}".strip()
        print(f"Running: {name}, since {since:%Y-%m-%d %H:%M} UTC ({minutes})")
    for what, key, name in (
        ("Last implement", "issue", "issue"),
        ("Last review", "pr_number", "PR"),
    ):
        if run := report[what.lower().replace(" ", "_")]:
            result = "success" if run["success"] else "failed"
            cost = f"${run['cost_usd']:.2f}"
            run_name = say(f"{what}: {name} #{run[key]}")
            print(f"  {run_name} — {result} — {cost} — {run['timestamp']}")
    if not report["last_implement"] and not report["last_review"]:
        print("  No run history yet.")


def _print_next(report: dict) -> None:
    ready, waiting = report["next"]["ready"], report["next"]["waiting"]
    if ready is None:
        print("Next: unknown")
    else:
        line = f"Next: {len(ready)} ready issue{'s' if len(ready) != 1 else ''}"
        if waiting:
            line += (
                f", {len(waiting)} more wait{'s' if len(waiting) == 1 else ''} for another issue"
            )
        print(line)
        for issue in ready[:_SHOWN_READY]:
            print(f"  #{issue['number']} {issue['title']}")
        if len(ready) > _SHOWN_READY:
            print(f"  and {len(ready) - _SHOWN_READY} more")
    for timer in report["next"]["timers"]:
        print(f"  Timer: {timer}")
    if not report["next"]["timers"]:
        print("  Scheduled timers: none found")


def show_status(repo_dir: Path, as_json: bool = False) -> int:
    """Print the status of the repo in the folder. Return the exit code.

    It is 1 if something couldn't be read.
    """
    try:
        cfg = config.load_config(repo_dir / "autoloop.toml")
    except (config.ConfigNotFoundError, ValueError) as exc:  # ValueError: a setting is wrong
        if not as_json:
            raise
        report = _empty_report()
        report["unknown"].append({"part": "autoloop.toml", "reason": _plain(exc)})
    else:
        report = build_report(cfg, RepoContext(repo_dir))
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        _print_needs_you(report)
        _print_running(report)
        _print_next(report)
    return 1 if report["unknown"] else 0

"""Trial: answer autoloop's `gh` commands for a repo on GitLab (`forge = "gitlab"`).

The rest of autoloop goes on asking in the terms of `gh`. `prepare` makes each `gh` command that
this process starts run this module instead, as a process of its own. So time limits, signals and
exit codes work as with `gh`. It asks GitLab through `glab api`, and prints what `gh` would print.

Only what the commands in COMMANDS ask for is here. Anything else fails with
the reason: a wrong answer would be worse than none.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, urlencode

from autoloop.config import SystemicError
from autoloop.redact import clean_output

COMMANDS = ("implement", "review-pr", "fix-pr", "prune", "status")
PAGE = 100  # GitLab's maximum
# After a push, GitLab updates the merge request in the background.
SETTLE_SECONDS = 60
PARALLEL_CALLS = 8


class GitLabError(Exception):
    """Why there is no answer. The message ends with `(HTTP <code>)` if GitLab gave one."""


# --- In autoloop's own process ---


def prepare(command: str, folder: Path | None = None) -> None:
    """If the repo in *folder* is on GitLab, make this process ask GitLab from now on.

    Raises SystemicError if this autoloop *command* can't do that yet.
    """
    try:
        settings = tomllib.loads(((folder or Path.cwd()) / "autoloop.toml").read_text("utf-8"))
    except (OSError, ValueError):
        return  # loading the config gives the reason
    if settings.get("forge", "github") != "gitlab":
        return
    if command not in COMMANDS:
        raise SystemicError(f"`autoloop {command}` doesn't work with GitLab yet.")
    replace_gh()


def replace_gh() -> None:
    """Run this module whenever this process starts `gh`."""
    start = subprocess.Popen

    class PopenForGitLab(start):
        def __init__(self, args, *others, **kwargs):
            command = args
            if isinstance(args, list) and args[:1] == ["gh"]:
                # -P: the current folder can have a folder `autoloop`.
                command = [sys.executable, "-P", "-X", "utf8", "-m", "autoloop.gitlab", *args[1:]]
            super().__init__(command, *others, **kwargs)
            self.args = args  # for error messages

    subprocess.Popen = PopenForGitLab


def as_typed(command: list[str], forge: str) -> str:
    """Return a `gh issue edit` command that changes labels as a person has to type it."""
    if forge == "gitlab":
        options = {"--add-label": "--label", "--remove-label": "--unlabel"}
        command = ["glab", "issue", "update", *(options.get(word, word) for word in command[3:])]
    return shlex.join(command)


# --- Asking GitLab ---


def _reason(result: subprocess.CompletedProcess) -> str:
    """Say why `glab api` failed. GitLab's reason is in stdout, and the status in stderr."""
    if not result.stdout.strip():
        return "GitLab can't be reached: " + " ".join(clean_output(result.stderr).split())
    try:
        answer = json.loads(result.stdout)
        text = answer.get("error_description") or answer.get("message") or answer["error"]
    except (ValueError, AttributeError, KeyError):
        text = result.stdout[:300]
    text = text if isinstance(text, str) else json.dumps(text)
    # glab leaves the status out if the reason is a list, as when a merge request exists already.
    status = re.search(r"HTTP \d{3}", result.stderr)
    return f"GitLab: {clean_output(text).strip()}" + (f" ({status[0]})" if status else "")


def _glab(path: str, method: str = "GET", data: dict | None = None) -> str:
    # Without --hostname, glab takes the host from the current folder, which can be any.
    host = os.environ.get("GITLAB_HOST") or "gitlab.com"
    command = ["glab", "api", "--hostname", host, "--method", method, path]
    if data is not None:
        command += ["--header", "Content-Type: application/json", "--input", "-"]
    try:
        result = subprocess.run(
            command,
            input=None if data is None else json.dumps(data),
            stdin=subprocess.DEVNULL if data is None else None,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise GitLabError(f"glab, GitLab's command line tool, couldn't be started: {exc}") from exc
    if result.returncode != 0:
        raise GitLabError(_reason(result))
    return result.stdout


def ask(path: str, method: str = "GET", data: dict | None = None) -> dict | list:
    text = _glab(path, method, data)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise GitLabError(f"GitLab's answer can't be read: {text[:200]!r}") from exc


def ask_all(path: str, limit: int | None = None, **options) -> list[dict]:
    """Return the entries of all pages, or the first *limit* ones."""
    found: list[dict] = []
    page = 1
    while limit is None or len(found) < limit:
        answer = ask(f"{path}?{urlencode({**options, 'per_page': PAGE, 'page': page})}")
        if not isinstance(answer, list):
            raise GitLabError("GitLab's answer is not a list")
        found += answer
        if len(answer) < PAGE:
            break
        page += 1
    return found[:limit]


def _project(repo: str) -> str:
    return f"projects/{quote(repo, safe='')}"


def _read_mr(repo: str, number: str, *, settled: bool = False) -> dict:
    """Return a merge request.

    With *settled*, wait until it has the last commit of its branch. Until then, GitLab still
    shows the commit and the diff from before a push, or no diff at all for a new one.
    """
    path = f"{_project(repo)}/merge_requests/{number}"
    end = time.monotonic() + SETTLE_SECONDS
    while True:
        mr = ask(path)
        if not settled or mr["state"] != "opened" or _is_from_outside(mr):
            return mr
        branch = quote(mr["source_branch"], safe="")
        head = ask(f"{_project(repo)}/repository/branches/{branch}")["commit"]["id"]
        if mr["sha"] == head and mr["prepared_at"]:
            return mr
        if time.monotonic() > end:
            raise GitLabError(f"GitLab still hasn't added the last push to !{number}")
        time.sleep(1)


# --- In the form of gh ---


def _is_from_outside(mr: dict) -> bool:
    return mr["source_project_id"] != mr["target_project_id"]


def _comments(path: str) -> list[dict]:
    """Return what people and programs wrote: no notes of GitLab itself, and none on the code."""
    notes = ask_all(f"{path}/notes", sort="asc", order_by="created_at")
    return [note for note in notes if not note["system"] and note["type"] != "DiffNote"]


def _as_gh_comments(path: str) -> list[dict]:
    return [
        {
            "author": {"login": note["author"]["username"]},
            "body": note["body"],
            "createdAt": note["created_at"],
        }
        for note in _comments(path)
    ]


def _mergeable(mr: dict) -> str:
    """Return whether there are conflicts. GitLab's other obstacles aren't in gh's `mergeable`."""
    status = mr["detailed_merge_status"]
    if status == "conflict" or mr["has_conflicts"]:
        return "CONFLICTING"
    # GitLab finds out in the background, and starts when somebody asks.
    return "UNKNOWN" if status in ("unchecked", "checking", "preparing") else "MERGEABLE"


# Of jobs and pipelines. All others are still going on.
_CONCLUSIONS = {
    "success": "SUCCESS",
    "failed": "FAILURE",
    "canceled": "CANCELLED",
    "skipped": "SKIPPED",
    "manual": "NEUTRAL",
}


def _read_jobs(repo: str, pipeline_id: int | str) -> list[dict]:
    """Return the jobs of a pipeline, with gh's `conclusion`, which is "" for a running one."""
    jobs = ask_all(f"{_project(repo)}/pipelines/{pipeline_id}/jobs")
    for job in jobs:
        job["conclusion"] = _CONCLUSIONS.get(job["status"], "")
        if job["conclusion"] == "FAILURE" and job["allow_failure"]:
            job["conclusion"] = "NEUTRAL"
    return jobs


def _checks(mr: dict, repo: str) -> list[dict]:
    """Return the jobs of the newest pipeline as checks. A project without pipelines has none."""
    pipeline = mr["head_pipeline"]
    if not pipeline:
        return []
    conclusion = _CONCLUSIONS.get(pipeline["status"], "")
    whole = [{"name": "pipeline", "conclusion": conclusion, "link": pipeline["web_url"]}]
    if pipeline["sha"] != mr["sha"]:  # the one for the last push isn't there yet
        return [{**whole[0], "conclusion": ""}]
    # Without a job, it failed at the start: a mistake in the file, or an account that GitLab
    # hasn't verified.
    return [
        {"name": job["name"], "conclusion": job["conclusion"], "link": job["web_url"]}
        for job in _read_jobs(repo, pipeline["id"])
    ] or whole


def _changed_files(path: str) -> list[str]:
    return [file["new_path"] for file in ask_all(f"{path}/diffs")]


Field = Callable[[dict, str], object]

_BOTH: dict[str, Field] = {
    "number": lambda item, repo: item["iid"],
    "title": lambda item, repo: item["title"],
    "body": lambda item, repo: item["description"] or "",
    "url": lambda item, repo: item["web_url"],
    "labels": lambda item, repo: [{"name": name} for name in item["labels"]],
}
_ISSUE: dict[str, Field] = _BOTH | {
    "state": lambda issue, repo: "CLOSED" if issue["state"] == "closed" else "OPEN",
    "comments": lambda issue, repo: _as_gh_comments(f"{_project(repo)}/issues/{issue['iid']}"),
}
_MR: dict[str, Field] = _BOTH | {
    # `locked` is a merge request that is being merged right now.
    "state": lambda mr, repo: {"merged": "MERGED", "closed": "CLOSED"}.get(mr["state"], "OPEN"),
    "headRefName": lambda mr, repo: mr["source_branch"],
    "baseRefName": lambda mr, repo: mr["target_branch"],
    "headRefOid": lambda mr, repo: mr["sha"],
    "isCrossRepository": lambda mr, repo: _is_from_outside(mr),
    "mergeable": lambda mr, repo: _mergeable(mr),
    "isDraft": lambda mr, repo: mr["draft"],
    "statusCheckRollup": _checks,
    "files": lambda mr, repo: [
        {"path": path} for path in _changed_files(f"{_project(repo)}/merge_requests/{mr['iid']}")
    ],
    "commits": lambda mr, repo: [
        {"oid": commit["id"]}
        for commit in ask_all(f"{_project(repo)}/merge_requests/{mr['iid']}/commits")
    ],
    "comments": lambda mr, repo: _as_gh_comments(f"{_project(repo)}/merge_requests/{mr['iid']}"),
}
# These change with a push.
_OF_LAST_PUSH = {"headRefOid", "commits", "mergeable", "statusCheckRollup"}


def _pick(item: dict, fields: dict[str, Field], names: list[str], repo: str) -> dict:
    return {name: fields[name](item, repo) for name in names}


def _names(options: dict, fields: dict[str, Field]) -> list[str]:
    names = options["--json"].split(",")
    if unknown := [name for name in names if name not in fields]:
        raise GitLabError(f"the trial for GitLab doesn't know the field(s) {', '.join(unknown)}")
    return names


def _list(kind: str, options: dict) -> str:
    repo, fields = options["--repo"], _ISSUE if kind == "issues" else _MR
    names = _names(options, fields)
    states = {"open": "opened", "closed": "closed", "all": "all"}
    search = {"state": states[options.get("--state", "open")]}
    if label := options.get("--label"):
        search["labels"] = label
    if branch := options.get("--head"):
        search["source_branch"] = branch
    found = ask_all(f"{_project(repo)}/{kind}", int(options.get("--limit", 30)), **search)
    if "statusCheckRollup" in names:
        raise GitLabError("GitLab's list of merge requests has no pipelines")
    with ThreadPoolExecutor(PARALLEL_CALLS) as pool:  # some fields take a question each
        return json.dumps(list(pool.map(lambda item: _pick(item, fields, names, repo), found)))


def _view_issue(options: dict, number: str) -> str:
    repo, names = options["--repo"], _names(options, _ISSUE)
    return json.dumps(_pick(ask(f"{_project(repo)}/issues/{number}"), _ISSUE, names, repo))


def _view_mr(options: dict, number: str) -> str:
    repo, names = options["--repo"], _names(options, _MR)
    mr = _read_mr(repo, number, settled=bool(_OF_LAST_PUSH & set(names)))
    return json.dumps(_pick(mr, _MR, names, repo))


def _edit(kind: str, options: dict, number: str) -> str:
    """Change labels, in one step. GitLab creates a label that doesn't exist yet."""
    data = {
        name: ",".join(labels)
        for name, labels in (
            ("add_labels", options.get("--add-label")),
            ("remove_labels", options.get("--remove-label")),
        )
        if labels
    }
    if not data:
        raise GitLabError("the trial for GitLab can only edit labels")
    return ask(f"{_project(options['--repo'])}/{kind}/{number}", "PUT", data)["web_url"]


def for_gitlab(text: str) -> str:
    """Return a text for GitHub so that it means the same on GitLab.

    Merge requests are written with `!`, because they have numbers of their own: #5 is always the
    issue. And GitLab obeys a line like `/close` or `/merge`, also in the middle of a text.
    """
    text = re.sub(r"\b(PR|pull request) #(?=\d)", r"\1 !", text, flags=re.IGNORECASE)
    return re.sub(r"^([ \t]*)/(?=[a-z_]+(?:\s|$))", r"\1\/", text, flags=re.MULTILINE)


def _comment(kind: str, options: dict, number: str) -> str:
    path = f"{_project(options['--repo'])}/{kind}/{number}/notes"
    ask(path, "POST", {"body": for_gitlab(options["--body"])})
    return ""


def _create_mr(options: dict) -> str:
    data = {
        "source_branch": options["--head"],
        "target_branch": options["--base"],
        "title": options["--title"],
        "description": for_gitlab(options["--body"]),
    }
    if login := options.get("--assignee"):
        people = ask(f"users?{urlencode({'username': login})}")
        if not people:
            raise GitLabError(f"there is no GitLab user {login!r} to assign")
        data["assignee_id"] = people[0]["id"]
    return ask(f"{_project(options['--repo'])}/merge_requests", "POST", data)["web_url"]


def _diff(options: dict, number: str) -> str:
    repo = options["--repo"]
    _read_mr(repo, number, settled=True)
    path = f"{_project(repo)}/merge_requests/{number}"
    if "--name-only" in options:
        return "\n".join(_changed_files(path))
    return _glab(f"{path}/raw_diffs")


def _checkout(options: dict, number: str) -> str:
    """Check out the branch of the merge request in the current folder, as `gh` does."""
    mr = _read_mr(options["--repo"], number)
    if _is_from_outside(mr):
        raise GitLabError(f"!{number} comes from another project")
    branch = mr["source_branch"]
    ref = f"refs/remotes/origin/{branch}"

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], capture_output=True, text=True, errors="replace")

    steps = [["fetch", "origin", f"+refs/heads/{branch}:{ref}"]]
    if git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0:
        steps += [["checkout", branch], ["merge", "--ff-only", ref]]
    else:
        steps += [["checkout", "-b", branch, "--track", f"origin/{branch}"]]
    for step in steps:
        if (result := git(*step)).returncode != 0:
            raise GitLabError(result.stderr.strip() or f"git {step[0]} failed")
    return ""


_BUCKETS = {
    "SUCCESS": "pass",
    "FAILURE": "fail",
    "CANCELLED": "cancel",
    "SKIPPED": "skipping",
    "NEUTRAL": "skipping",
    "": "pending",
}


def _list_checks(options: dict, number: str) -> str:
    repo = options["--repo"]
    mr = _read_mr(repo, number, settled=True)
    checks = [{**check, "bucket": _BUCKETS[check["conclusion"]]} for check in _checks(mr, repo)]
    if not checks:
        raise GitLabError(f"no checks reported on the '{mr['source_branch']}' branch")
    fields = {
        name: lambda check, repo, name=name: check[name] for name in ("bucket", "name", "link")
    }
    names = _names(options, fields)
    return json.dumps([_pick(check, fields, names, repo) for check in checks])


_RUN: dict[str, Field] = {
    "databaseId": lambda pipeline, repo: pipeline["id"],
    # A project has one pipeline for a push, where GitHub can have several workflows.
    "workflowDatabaseId": lambda pipeline, repo: 1,
    "workflowName": lambda pipeline, repo: "Pipeline",
    "conclusion": lambda pipeline, repo: _CONCLUSIONS.get(pipeline["status"], "").lower(),
    "url": lambda pipeline, repo: pipeline["web_url"],
}


def _list_runs(options: dict) -> str:
    if options.get("--event") != "push" or options.get("--status") != "completed":
        raise GitLabError("the trial for GitLab only lists finished pipelines for a push")
    repo, names = options["--repo"], _names(options, _RUN)
    search = {"ref": options["--branch"], "source": "push", "scope": "finished"}
    found = ask_all(f"{_project(repo)}/pipelines", int(options.get("--limit", 20)), **search)
    return json.dumps([_pick(pipeline, _RUN, names, repo) for pipeline in found])


def _closing_mrs(options: dict) -> str:
    """Answer the question which open pull requests close an issue."""
    values = dict(option.split("=", 1) for option in options["-f"] + options.get("-F", []))
    if "closedByPullRequestsReferences" not in values["query"]:
        raise GitLabError("the trial for GitLab doesn't know this GraphQL query")
    path = f"{_project(values['owner'] + '/' + values['name'])}/issues/{values['number']}"
    nodes = [
        {
            "number": mr["iid"],
            "url": mr["web_url"],
            "state": "OPEN",
            "isCrossRepository": _is_from_outside(mr),
            "headRefName": mr["source_branch"],
            "repository": {"nameWithOwner": mr["references"]["full"].split("!")[0]},
        }
        for mr in ask_all(f"{path}/closed_by")
        if mr["state"] in ("opened", "locked")
    ]
    # The project's name as GitLab writes it, because autoloop.toml can have another case.
    name = ask(path)["references"]["full"].split("#")[0]
    issue = {"closedByPullRequestsReferences": {"nodes": nodes}}
    return json.dumps({"data": {"repository": {"nameWithOwner": name, "issue": issue}}})


def _rest_issue(issue: dict) -> dict:
    # GitLab doesn't ask why an issue is closed, so nothing says "not planned".
    is_replaced = issue["moved_to_id"] or issue["_links"].get("closed_as_duplicate_of")
    reason = "not_planned" if is_replaced else "completed"
    is_closed = issue["state"] == "closed"
    return {
        "number": issue["iid"],
        "title": issue["title"],
        "body": issue["description"],
        "labels": [{"name": name} for name in issue["labels"]],
        "state": "closed" if is_closed else "open",
        "state_reason": reason if is_closed else None,
    }


_COMMENTS_JQ = ".[] | {login: .user.login, body: .body}"


def _api(options: dict, path: str) -> str:
    jq = options.get("--jq")
    if path == "graphql":
        return _closing_mrs(options)
    if path == "user" and jq == ".login":
        return ask("user")["username"]
    if match := re.fullmatch(r"repos/(.+)/issues/(\d+)", path):
        issue = _rest_issue(ask(f"{_project(match[1])}/issues/{match[2]}"))
        if jq in (None, ".state"):
            return issue["state"] if jq else json.dumps(issue)
    match = re.fullmatch(r"repos/(.+)/issues/(\d+)/comments\?per_page=100", path)
    if match and jq == _COMMENTS_JQ and "--paginate" in options:
        # Issues and pull requests share this path on GitHub. autoloop only asks for the latter.
        notes = _comments(f"{_project(match[1])}/merge_requests/{match[2]}")
        lines = ({"login": note["author"]["username"], "body": note["body"]} for note in notes)
        return "\n".join(map(json.dumps, lines))
    if match := re.fullmatch(r"repos/(.+)/actions/runs/(\d+)/jobs\?per_page=100", path):
        jobs = [
            {"id": job["id"], "name": job["name"], "conclusion": job["conclusion"].lower()}
            for job in _read_jobs(match[1], match[2])
        ]
        return json.dumps({"jobs": jobs})
    raise GitLabError("the trial for GitLab doesn't know this command")


# --- The command line ---

_LABELS = ("--add-label", "--remove-label")
# For each command: the function, how many arguments it has, and the options.
_COMMANDS: dict[tuple[str, str], tuple[Callable[..., str], int, tuple[str, ...]]] = {
    ("issue", "list"): (
        lambda options: _list("issues", options),
        0,
        ("--label", "--state", "--limit", "--json"),
    ),
    ("issue", "view"): (_view_issue, 1, ("--json",)),
    ("issue", "edit"): (lambda *args: _edit("issues", *args), 1, _LABELS),
    ("issue", "comment"): (lambda *args: _comment("issues", *args), 1, ("--body",)),
    ("pr", "list"): (
        lambda options: _list("merge_requests", options),
        0,
        ("--head", "--state", "--limit", "--json"),
    ),
    ("pr", "view"): (_view_mr, 1, ("--json",)),
    ("pr", "edit"): (lambda *args: _edit("merge_requests", *args), 1, _LABELS),
    ("pr", "comment"): (lambda *args: _comment("merge_requests", *args), 1, ("--body",)),
    ("pr", "create"): (_create_mr, 0, ("--title", "--body", "--head", "--base", "--assignee")),
    ("pr", "diff"): (_diff, 1, ("--name-only",)),
    ("pr", "checkout"): (_checkout, 1, ()),
    ("pr", "checks"): (_list_checks, 1, ("--json",)),
    ("run", "list"): (
        _list_runs,
        0,
        ("--branch", "--event", "--status", "--limit", "--json"),
    ),
    ("api", ""): (_api, 1, ("--jq", "--paginate", "-f", "-F")),
}
_FLAGS = ("--name-only", "--paginate")
_REPEATED = (*_LABELS, "-f", "-F")


def answer(args: list[str]) -> str:
    """Return what `gh` *args* would print. Raises GitLabError if that isn't possible."""
    words = 1 if args[:1] == ["api"] else 2
    name = (args[0], args[1] if words == 2 else "") if len(args) >= words else ("", "")
    if name not in _COMMANDS:
        raise GitLabError("the trial for GitLab doesn't know this command")
    run, count, known = _COMMANDS[name]
    options: dict = {}
    others = []
    rest = iter(args[words:])
    for arg in rest:
        if not arg.startswith("-"):
            others.append(arg)
        elif arg not in known and (arg != "--repo" or name[0] == "api"):
            raise GitLabError(f"the trial for GitLab doesn't know the option {arg}")
        elif arg in _FLAGS:
            options[arg] = True
        elif arg in _REPEATED:
            options.setdefault(arg, []).append(next(rest))
        else:
            options[arg] = next(rest)
    needed = {
        "list": ("--json",),
        "view": ("--json",),
        "checks": ("--json",),
        "comment": ("--body",),
    }.get(name[1], ())
    if name[0] != "api":
        needed += ("--repo",)
    if len(others) != count or not all(option in options for option in needed):
        raise GitLabError("the trial for GitLab needs other arguments")
    if name[0] != "api" and not all(other.isdecimal() for other in others):
        raise GitLabError("the trial for GitLab needs a number")
    return run(options, *others)


def main(args: list[str]) -> int:
    shown = " ".join(args[:2] if args[:1] != ["api"] else args[:1])
    try:
        text = answer(args)
    except GitLabError as exc:
        print(f"{exc} [gh {shown}]", file=sys.stderr)
        return 1
    except (KeyError, TypeError, AttributeError) as exc:
        print(f"GitLab's answer can't be read: {exc!r} [gh {shown}]", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    if text:
        print(text, end="" if text.endswith("\n") else "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Answer autoloop's `gh` commands for a repo on GitLab (`forge = "gitlab"`).

The rest of autoloop goes on asking in the terms of `gh`. `prepare` makes each `gh` command that
this process starts run this module instead, as a process of its own. It asks GitLab through
`glab api`, and prints what `gh` would print. So exit codes and time limits work as with `gh`.

Only what the commands in COMMANDS ask for is here. Anything else fails with the reason: a wrong
answer would be worse than none. NOT_ON_GITLAB names it, and a test compares that with every `gh`
command in the code.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from autoloop.config import AutoLoopConfig, SystemicError
from autoloop.redact import clean_output
from autoloop.review_queue import parse_closes_number
from autoloop.shell import _end_tree, run_command

COMMANDS = ("doctor", "fix-pr", "implement", "init", "prune", "review-pr", "run", "status")
HOST = "gitlab.com"
GUIDE = "https://github.com/Sanctum-Origo-Systems/autoloop/blob/main/docs/gitlab.md"
# Where `glab` finds a login in the environment.
LOGINS = ("GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN", "OAUTH_TOKEN", "CI_JOB_TOKEN")
PAGE = 100  # GitLab's maximum
# After a push, GitLab updates the merge request in the background.
SETTLE_SECONDS = 60
PARALLEL_CALLS = 8
ANSWER_SECONDS = 60  # GitLab itself gives up then
GIT_SECONDS = 120  # git may ask for the passphrase of a key
# How much an agent gets of the log of each failed job, and of how many jobs.
LOG_CHARS = 3000
MAX_LOGS = 3


# The class itself, also if this is imported within `own_sessions`, which puts a subclass there.
_POPEN = subprocess.Popen.__mro__[-2]


class GitLabError(Exception):
    """Why there is no answer. *status* is the HTTP status, or 0 if there was no such answer."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


# --- In autoloop's own process ---


def is_on_gitlab(folder: Path) -> bool:
    """Say whether autoloop.toml in *folder* says so. If it can't be read, loading it says why."""
    try:
        settings = tomllib.loads((folder / "autoloop.toml").read_text("utf-8"))
    except (OSError, ValueError):
        return False
    return settings.get("forge") == "gitlab"


def read_origin(folder: Path) -> tuple[str, str]:
    """Return the host and the path of `origin`, such as gitlab.com and group/name, or "" twice."""
    folder = folder.resolve()
    if not any((parent / ".git").exists() for parent in (folder, *folder.parents)):
        return "", ""  # no repo, so there is nothing to ask git
    try:
        command = ["git", "remote", "get-url", "origin"]
        result = subprocess.run(command, cwd=folder, capture_output=True, text=True)
    except OSError:
        return "", ""
    url = result.stdout.strip() if result.returncode == 0 else ""
    if "://" not in url:  # git@gitlab.com:group/name.git, or a folder
        host, colon, path = url.partition(":")
        url = f"ssh://{host}/{path}" if colon and "/" not in host else ""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return "", ""
    return host, parts.path.strip("/").removesuffix(".git")


def _has_origin_there(folder: Path) -> bool:
    """Say whether `origin` is on gitlab.com. Raises SystemicError for another GitLab server."""
    host, _ = read_origin(folder)
    if host == HOST or host.endswith(f".{HOST}"):  # SSH can go through altssh.gitlab.com
        return True
    if "gitlab" in host:
        raise SystemicError(
            f"`origin` is on {host}, but AutoLoop only works with {HOST} so far. If that is your "
            f'own SSH name for {HOST}, write `forge = "gitlab"` and `repo = "group/name"` into '
            f"autoloop.toml and try again. See {GUIDE}"
        )
    return False


def prepare(command: str, folder: Path) -> bool:
    """If the repo in *folder* is on GitLab, make this process ask GitLab from now on.

    Returns whether it is there. Raises SystemicError if this autoloop *command* can't do that yet.
    The first commands in a repo look at `origin`, because there is no autoloop.toml yet.
    """
    is_there = is_on_gitlab(folder) or (command in ("init", "setup") and _has_origin_there(folder))
    if not is_there:
        return False
    if command not in COMMANDS:
        instead = " Use `autoloop init` instead." if command == "setup" else ""
        raise SystemicError(
            f"`autoloop {command}` doesn't work with GitLab yet.{instead} See {GUIDE}"
        )
    replace_gh()
    return True


def refuse_other_settings(cfg: AutoLoopConfig) -> None:
    """Raise SystemicError, before anything is done, for what a build can't do on GitLab yet."""
    asked = {"`auto_merge`": cfg.auto_merge, "the `[merge]` section": cfg.has_merge_rules}
    if names := [name for name, is_asked in asked.items() if is_asked]:
        raise SystemicError(f"On GitLab, autoloop can't do this yet: {', '.join(names)}.")


def without_logins(env: Mapping[str, str]) -> dict[str, str]:
    return {name: value for name, value in env.items() if name not in LOGINS}


@functools.cache
def _empty_folder() -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix="autoloop-no-login-")


def _agent_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return the environment for Claude, in which neither `glab` nor git finds glab's login."""
    env = without_logins(env)
    number = int(env.get("GIT_CONFIG_COUNT") or 0)
    return env | {
        "GLAB_CONFIG_DIR": _empty_folder().name,
        "GIT_TERMINAL_PROMPT": "0",
        # An empty helper removes all helpers that the user's settings have for this server.
        "GIT_CONFIG_COUNT": str(number + 1),
        f"GIT_CONFIG_KEY_{number}": f"credential.https://{HOST}.helper",
        f"GIT_CONFIG_VALUE_{number}": "",
    }


def _asks_server(command: list[str]) -> bool:
    """True for a git command that talks to the server."""
    words = iter(command[1:])
    for word in words if command[0] == "git" else ():
        if word in ("-C", "-c"):
            next(words, None)
        elif not word.startswith("-"):
            return word in ("fetch", "push", "pull", "ls-remote", "clone")
    return False


def _without_hooks(command: list[str]) -> list[str]:
    """Return the git *command* so that it runs no hook, from the repo's files or from `.git`."""
    return ["git", "-c", f"core.hooksPath={os.devnull}", *command[1:]]


def _translate(command: object, env: Mapping[str, str]) -> tuple[object, Mapping[str, str]]:
    """Return what to start instead of *command*, and its environment.

    What autoloop starts gets no login if it needs none: the agent, and the tests and hooks, which
    run the agent's code. Git would pass the login on to hooks, so there are none where it has it.
    """
    if not isinstance(command, (list, tuple)) or not command:  # for a shell
        return command, without_logins(env)
    if command[0] == "gh":
        # -P: the current folder can have a folder `autoloop`.
        own = [sys.executable, "-P", "-X", "utf8", "-m", "autoloop.gitlab"]
        return [*own, *command[1:]], env
    if command[0] == "claude":
        # As the rule for `gh` in .claude/settings.json. The next option ends the list of rules.
        rules = ["--disallowedTools", "Bash(glab *)"]
        has_options = list(command[1:3]) == ["-p", "--model"]
        return [*command[:2], *rules, *command[2:]] if has_options else command, _agent_env(env)
    if _asks_server(command):
        return _without_hooks(command), env
    is_own = command[0] in ("autoloop", "glab", sys.executable)
    return command, env if is_own else without_logins(env)


def replace_gh() -> None:
    """Run this module whenever this process starts `gh`. Doing it twice changes nothing.

    This changes the class itself. `own_sessions` puts a subclass in its place for a while, and
    so it doesn't matter which of the two comes first or ends first.
    """
    start, kill = _POPEN.__init__, _POPEN.kill
    if asks_gitlab():
        return

    def start_translated(self, args, *others, **kwargs):
        env = kwargs.get("env")
        command, kwargs["env"] = _translate(args, os.environ if env is None else env)
        start(self, command, *others, **kwargs)
        self.args = args  # for error messages
        self._has_children = command is not args and args[0] == "gh"

    def kill_with_glab(self):
        """End `glab` too. `subprocess.run` calls this on a time limit, a signal and Ctrl-C."""
        if getattr(self, "_has_children", False):
            self._has_children = False  # `_end_tree` can call this again
            _end_tree(self, 0)
        else:
            kill(self)

    start_translated.for_gitlab = True
    _POPEN.__init__, _POPEN.kill = start_translated, kill_with_glab


_START, _END = r"(?<![\w/.-])", r"(?![\w/-]|\.\w)"  # no part of a path or of a branch's name
_WORDS = (
    (rf"{_START}GitHub{_END}", "GitLab"),
    (rf"{_START}gh{_END}", "glab"),
    (rf"(?m)(^\s*|\. )(?:PR|Pull request)(?=s?{_END})", r"\1Merge request"),
    (rf"{_START}(?:PR|pull request)(?=s?{_END})", "merge request"),
    (r"\b([Mm]erge requests?) #", r"\1 !"),
)


def asks_gitlab() -> bool:
    """True if this process asks GitLab, because its repo is there."""
    return hasattr(_POPEN.__init__, "for_gitlab")


def say(text: str) -> str:
    """Return *text* in the words of GitLab if this process asks GitLab, and otherwise as it is.

    Only for what autoloop itself says. What is from people, agents or programs, such as the title
    of an issue, has to be added afterwards. A text that starts with "PR" gets a capital letter.
    """
    if asks_gitlab():
        for word, own in _WORDS:
            text = re.sub(word, own, text)
    return text


def show_notes(result: subprocess.CompletedProcess) -> None:
    """Print what a command that worked says on stderr, each line once."""
    for line in (result.stderr or "").splitlines():
        if line not in _shown:
            _shown.add(line)
            print(line)


_shown: set[str] = set()


def as_typed(command: list[str], forge: str) -> str:
    """Return a `gh issue edit` command that changes labels as a person has to type it."""
    if forge == "gitlab":
        options = {"--add-label": "--label", "--remove-label": "--unlabel"}
        command = ["glab", "issue", "update", *(options.get(word, word) for word in command[3:])]
    return shlex.join(command)


# --- Asking GitLab ---


def _split(output: str) -> tuple[int, dict[str, str], str]:
    """Return the status, the headers and the body of what `glab api --include` printed."""
    status = re.match(r"HTTP/\S+ (\d{3})", output)
    if not status:
        return 0, {}, output
    head, _, body = output.partition("\n\n")
    lines = (line.partition(":") for line in head.lower().split("\n")[1:])
    return int(status[1]), {name: value.strip() for name, _, value in lines}, body


def _failure(result: subprocess.CompletedProcess) -> GitLabError:
    """Return why `glab api` failed. GitLab's reason is in stdout, and glab's own in stderr."""
    status, _, body = _split(result.stdout)
    if not status:
        reason = " ".join(clean_output(result.stderr).split())
        if 'oauth2: "' in reason:  # GitLab's answer when glab wanted to renew the login
            return GitLabError(f"GitLab didn't renew the login: {reason}", 401)
        return GitLabError(f"GitLab can't be reached: {reason}")
    try:
        answer = json.loads(body)
        text = answer.get("error_description") or answer.get("message") or answer["error"]
        text = text if isinstance(text, str) else json.dumps(text)
    except (ValueError, AttributeError, KeyError):
        text = _shorten(body)
    return GitLabError(" ".join(f"GitLab: {clean_output(text)} (HTTP {status})".split()), status)


def _shorten(text: str) -> str:
    """Return the start of an answer that isn't what was asked for."""
    return " ".join(clean_output(text).split())[:200] or "it is empty"


def _glab(
    path: str, method: str = "GET", data: dict | None = None, kind: str = "application/json"
) -> str:
    """Return GitLab's answer. Raises GitLabError if there is none of this *kind*."""
    # Without --hostname, glab takes the host from the current folder, which can be any.
    command = ["glab", "api", "--hostname", HOST, "--include", "--method", method, path]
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
            timeout=ANSWER_SECONDS,
        )
    except OSError as exc:
        raise GitLabError(f"glab, GitLab's command line tool, couldn't be started: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitLabError(f"GitLab didn't answer within {ANSWER_SECONDS} seconds") from exc
    status, headers, body = _split(result.stdout)
    # An old glab ends with 0 even if GitLab refused.
    if result.returncode != 0 or status >= 300:
        raise _failure(result)
    # glab follows a redirect to any server, such as one where people sign in. GitLab's own
    # answers have headers such as `X-Gitlab-Meta`.
    is_from_gitlab = any("gitlab" in name for name in headers)
    if not is_from_gitlab or headers.get("content-type", "").split(";")[0].strip() != kind:
        raise GitLabError(f"This isn't GitLab's answer, but maybe a login page: {_shorten(body)}")
    return body


def ask(path: str, method: str = "GET", data: dict | None = None) -> dict | list:
    text = _glab(path, method, data)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise GitLabError(f"GitLab's answer can't be read: {_shorten(text)}") from exc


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


# --- Before a run, and for doctor ---


def _advice(exc: GitLabError, repo: str) -> str:
    """Return what to do about a login that doesn't work."""
    if isinstance(exc.__cause__, OSError):
        return "Install it: https://gitlab.com/gitlab-org/cli#installation"
    if exc.status == 401:
        # The guide has the way that works for a token without the permission User: Read.
        login = f"`glab auth login --hostname {HOST}` (see {GUIDE})"
        # glab takes the first one of these that is set, before a login of its own.
        if name := next((name for name in LOGINS[:3] if os.environ.get(name)), None):
            return f"Put a valid token in the variable {name}, or unset it and run {login}."
        return f"Log in with {login}."
    if exc.status == 403:
        return f"The token lacks {_named_in(exc) or 'a permission'}. {_NEW_TOKEN}"
    if exc.status:
        return "Try again later."
    return f"Check the network, and what `glab api {_project(repo)}` says."


_NEW_TOKEN = f"Create one that also has this for the project, and log in with it (see {GUIDE})."


def _named_in(exc: GitLabError) -> str:
    """Return what the token lacks, if GitLab says so."""
    if "higher privileges than provided" in str(exc):  # a token without single permissions
        return "the scope `api`"
    name = re.search(r"permissions?: \[(.+?)\]", str(exc))
    return name[1] if name else ""


def check_login(repo: str) -> None:
    """Raise GitLabError, with what to do, unless the login works and the project can be reached.

    This is one question, and a second one only if something is wrong.
    """
    try:
        project = ask(_project(repo))
        if not isinstance(project, dict):
            raise GitLabError("GitLab's answer is not a project")
    except GitLabError as exc:
        if exc.status != 404:
            raise GitLabError(f"{exc}. {_advice(exc, repo)}", exc.status) from exc
        problem = f"{HOST} has no project {repo}, or the login may not see it. Check `repo` in "
        problem += "autoloop.toml, and which projects the token is for."
    else:
        # Everybody can see a public project, but only an account has permissions there.
        if "permissions" in project:
            path = clean_output(project.get("path_with_namespace") or "")
            if path.lower() != repo.lower():  # changes don't work with the old address
                raise GitLabError(f"{repo} is now {path}. Change `repo` in autoloop.toml.")
            return
        problem = f"The login may not read {repo}. A token has to be for this project, and to "
        problem += "have the permission Project: Read."
    # Without a login, GitLab gives the same answers.
    try:
        ask("user")
    except GitLabError as exc:
        if exc.status != 403:  # that is a login whose token may not ask this
            raise GitLabError(f"{exc}. {_advice(exc, repo)}", exc.status) from exc
    raise GitLabError(problem)


# How to find out whether a token has a permission without changing anything: nothing has the
# number 0, and GitLab looks at the permission first. So the answer is 403 or 404.
_LABEL = {"add_labels": "ready"}
_NOWHERE = {"source_branch": "0", "target_branch": "0", "title": "0", "target_project_id": 0}
_PERMISSIONS = {
    "Work Item: Read": ("GET", "issues/0", None),
    "Work Item: Create": ("POST", "issues/0/notes", {"body": "0"}),
    "Work Item: Update": ("PUT", "issues/0", _LABEL),
    "Merge Request: Read": ("GET", "merge_requests/0", None),
    "Merge Request: Create": ("POST", "merge_requests", _NOWHERE),
    "Merge Request: Update": ("PUT", "merge_requests/0", _LABEL),
    "Branch: Read": ("GET", "repository/branches/0", None),
}
_GIT = {"fetch": "Code: Download", "push": "Code: Push"}
# A review comments on the merge request, and changes its labels.
_FOR_REVIEW = ("Work Item: Create", "Merge Request: Update")
# A build can do without these: `status` and `fix-pr` look at pipelines.
_FOR_PIPELINES = {
    "Pipeline: Read": ("GET", "pipelines/0/jobs", None),
    "Job: Read": ("GET", "jobs/0/trace", None),
}
NEEDED = ("Project: Read", *_PERMISSIONS, *_FOR_PIPELINES, "Label: Read", *_GIT.values())


def check_permissions(
    repo: str,
    names: Iterable[str] = _PERMISSIONS,
    *,
    for_pipelines: bool = False,
    for_attack: bool = False,
) -> list[str]:
    """Return which permissions couldn't be checked. Raises GitLabError if the login lacks some."""

    def find_problem(question: tuple[str, str, dict | None]) -> GitLabError | None:
        method, path, data = question
        try:
            ask(f"{_project(repo)}/{path}", method, data)
        except GitLabError as exc:
            return exc if exc.status != 404 else None
        return GitLabError("GitLab has something with the number 0")

    questions = {name: _PERMISSIONS[name] for name in names}
    questions |= _FOR_PIPELINES if for_pipelines else {}
    with ThreadPoolExecutor(PARALLEL_CALLS) as pool:
        problems = dict(zip(questions, pool.map(find_problem, questions.values()), strict=True))
    if for_attack:  # it has to know which comments are its own
        try:
            ask("user")
        except GitLabError as exc:
            problems["User: Read"] = exc
    lacking = {
        name: _named_in(exc) or f"{name} ({exc})"
        for name, exc in problems.items()
        if exc and exc.status in (401, 403)
    }
    if lacking:
        names = ", ".join(dict.fromkeys(lacking.values()))
        raise GitLabError(f"The token lacks {names}. {_NEW_TOKEN}", 403)
    return [f"{name} ({exc})" for name, exc in problems.items() if exc]


def try_git(folder: Path, *command: str) -> None:
    """Run a git command that asks `origin`. Raises GitLabError, with what to do, if it fails."""
    name = f"`git {command[0]}`"
    try:
        # It may ask for a password in the terminal, as the push of a build may.
        result = run_command(
            ["git", "-C", str(folder), *command],
            own_session=False,
            timeout=GIT_SECONDS,
            capture_output=True,
            text=True,
            errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        raise GitLabError(
            f"{name} didn't end within {GIT_SECONDS} seconds. Try it by hand."
        ) from exc
    if result.returncode != 0:
        raise GitLabError(
            f"{name} doesn't work: {' '.join(clean_output(result.stderr).split())[-600:]} "
            f"Over HTTPS, git needs a login that has the permission {_GIT[command[0]]}: "
            f"`glab auth login --hostname {HOST}` can set that up. Over SSH, it needs a key that "
            "your account has."
        )


def try_push(folder: Path) -> None:
    """Raise GitLabError, with what to do, if git can't push to a branch of autoloop.

    With --dry-run, git only asks the server what is there and whether it may push.
    """
    target = "HEAD:refs/heads/autoloop/doctor-check"
    try_git(folder, "push", "--dry-run", "--no-verify", "origin", target)


def check_before_run(command: str, repo: str, folder: Path, *, attacks: bool = False) -> None:
    """Raise SystemicError if the login won't do, before an agent is paid for or a label changes.

    With *attacks*, `review.depth` or `--depth` is "attack".
    """
    try:
        check_login(repo)
        if command in ("implement", "run"):
            # What it can't find out is no reason to stop.
            check_permissions(repo, for_attack=attacks)
        if command == "review-pr":
            check_permissions(repo, _FOR_REVIEW, for_attack=attacks)
        if command != "review-pr":
            try_push(folder)
    except GitLabError as exc:
        end = "Nothing was started, and no label was changed."
        raise SystemicError(f"{exc} {end}") from exc


# --- In the form of gh ---


def _is_from_outside(mr: dict) -> bool:
    return mr["source_project_id"] != mr["target_project_id"]


def _is_public(item: dict, *names: str) -> bool:
    """True if GitLab says that an issue or a note is not confidential. In doubt, it is."""
    return all(item.get(name) is False for name in names)


def _comments(path: str) -> list[dict]:
    """Return what people and programs wrote: no notes of GitLab itself, and none on the code.

    Internal notes, which only members of the project can read, are left out.
    """
    notes = ask_all(f"{path}/notes", sort="asc", order_by="created_at")
    notes = [note for note in notes if not note["system"] and note["type"] != "DiffNote"]
    return [note for note in notes if _is_public(note, "internal", "confidential")]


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
    checks = [
        {"name": job["name"], "conclusion": job["conclusion"], "link": job["web_url"]}
        for job in _read_jobs(repo, pipeline["id"])
    ]
    # Without a job, it failed at the start: a mistake in the file, or an account that GitLab
    # hasn't verified. And the pipeline that a job started can be what failed.
    is_explained = conclusion != "FAILURE" or any(c["conclusion"] == "FAILURE" for c in checks)
    return checks if checks and is_explained else checks + whole


def read_failed_pipeline(repo: str, number: int) -> str:
    """Return what GitLab says about the failed pipeline of a merge request, for an agent.

    It is "" if GitLab doesn't say what is wrong, or if the newest pipeline didn't fail. Raises
    GitLabError if there is no answer. A log that can't be read is named instead.
    """
    mr = _read_mr(repo, str(number), settled=True)
    pipeline = mr["head_pipeline"]
    if not pipeline or pipeline["sha"] != mr["sha"] or pipeline["status"] != "failed":
        return ""
    parts = []
    if problem := pipeline.get("yaml_errors"):
        parts.append(f"The settings of the pipeline are wrong: {clean_output(problem)}")
    failed = [job for job in _read_jobs(repo, pipeline["id"]) if job["conclusion"] == "FAILURE"]
    for job in failed[:MAX_LOGS]:
        name = f"Job `{clean_output(job['name'])}`"
        try:
            log = _glab(f"{_project(repo)}/jobs/{job['id']}/trace", kind="text/plain")
        except GitLabError as exc:
            parts.append(f"{name} failed. Its log can't be read. {exc}")
            continue
        # The runner marks the parts of a log with lines that nobody sees on the website.
        log = re.sub(r"section_(?:start|end):\d+:[^\r\n]*\r?", "", log)
        log = clean_output(log).strip()[-LOG_CHARS:] or "(empty)"
        parts.append(f"{name} failed. The end of its log:\n{log}")
    if more := failed[MAX_LOGS:]:
        parts.append(f"Also failed: {', '.join(clean_output(job['name']) for job in more)}")
    return "\n\n".join(parts)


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
    "files": lambda mr, repo: [
        {"path": path} for path in _changed_files(f"{_project(repo)}/merge_requests/{mr['iid']}")
    ],
    "commits": lambda mr, repo: [
        {"oid": commit["id"]}
        for commit in ask_all(f"{_project(repo)}/merge_requests/{mr['iid']}/commits")
    ],
    "comments": lambda mr, repo: _as_gh_comments(f"{_project(repo)}/merge_requests/{mr['iid']}"),
    "statusCheckRollup": lambda mr, repo: [
        {"name": check["name"], "conclusion": check["conclusion"]} for check in _checks(mr, repo)
    ],
}
# These change with a push.
_OF_LAST_PUSH = {"headRefOid", "commits", "mergeable", "statusCheckRollup"}


def _pick(item: dict, fields: dict[str, Field], names: list[str], repo: str) -> dict:
    return {name: fields[name](item, repo) for name in names}


def _list(kind: str, options: dict) -> str:
    repo, names = options["repo"], options["json"]
    fields = _ISSUE if kind == "issues" else _MR
    states = {"open": "opened", "closed": "closed", "all": "all"}
    search = {"state": states[options.get("state", "open")]}
    if label := options.get("label"):
        search["labels"] = label
    if branch := options.get("head"):
        search["source_branch"] = branch
    found = ask_all(f"{_project(repo)}/{kind}", int(options.get("limit", 30)), **search)
    if kind == "issues":
        for issue in found:
            if not _is_public(issue, "confidential"):
                print(_leave_alone(issue["iid"]), file=sys.stderr)
        found = [issue for issue in found if _is_public(issue, "confidential")]
    with ThreadPoolExecutor(PARALLEL_CALLS) as pool:  # some fields take a question each
        return json.dumps(list(pool.map(lambda item: _pick(item, fields, names, repo), found)))


def _leave_alone(number: int | str) -> str:
    """Say that an issue is confidential. What is in it, also its title, must not get out."""
    return f"Issue #{number} is confidential on GitLab, so AutoLoop leaves it alone."


def _read_issue(repo: str, number: str) -> dict:
    """Return an issue. For AutoLoop, a confidential one isn't there, as for other people."""
    issue = ask(f"{_project(repo)}/issues/{number}")
    if not _is_public(issue, "confidential"):
        raise GitLabError(f"{_leave_alone(issue['iid'])} (HTTP 404)")
    return issue


def _view_issue(options: dict, number: str) -> str:
    repo, names = options["repo"], options["json"]
    return json.dumps(_pick(_read_issue(repo, number), _ISSUE, names, repo))


def _view_mr(options: dict, number: str) -> str:
    repo, names = options["repo"], options["json"]
    mr = _read_mr(repo, number, settled=bool(_OF_LAST_PUSH & set(names)))
    return json.dumps(_pick(mr, _MR, names, repo))


def _edit(kind: str, options: dict, number: str) -> str:
    """Change labels, in one step. GitLab creates a label that doesn't exist yet."""
    data = {
        name: ",".join(labels)
        for name, labels in (
            ("add_labels", options.get("add-label")),
            ("remove_labels", options.get("remove-label")),
        )
        if labels
    }
    if not data:
        raise GitLabError("there are no labels to change")
    return ask(f"{_project(options['repo'])}/{kind}/{number}", "PUT", data)["web_url"]


def for_gitlab(text: str) -> str:
    """Return a text for GitHub so that it means the same on GitLab.

    Merge requests are written with `!`, because they have numbers of their own: #5 is always the
    issue. And GitLab obeys a line such as `/close` or `/Merge now`, also in the middle of a text.
    """
    text = re.sub(r"\b(PR|pull request) #(?=\d)", r"\1 !", text, flags=re.IGNORECASE)
    return re.sub(r"^([ \t]*)/(?=[\w-]+(?:\s|$))", r"\1\/", text, flags=re.MULTILINE)


def _from_gitlab(text: str) -> str:
    """Undo `for_gitlab`. The ID of a fault in the attack review is calculated from its text."""
    text = re.sub(r"\b(PR|pull request) !(?=\d)", r"\1 #", text, flags=re.IGNORECASE)
    return re.sub(r"^([ \t]*)\\/(?=[\w-]+(?:\s|$))", r"\1/", text, flags=re.MULTILINE)


def _comment(kind: str, options: dict, number: str) -> str:
    path = f"{_project(options['repo'])}/{kind}/{number}/notes"
    ask(path, "POST", {"body": for_gitlab(options["body"])})["id"]  # there if it was taken
    return ""


def _create_mr(options: dict) -> str:
    if number := parse_closes_number(options["body"]):  # the issue that was built
        _read_issue(options["repo"], str(number))  # it can be confidential by now
    data = {
        "source_branch": options["head"],
        "target_branch": options["base"],
        "title": for_gitlab(options["title"]),
        "description": for_gitlab(options["body"]),
    }
    path = f"{_project(options['repo'])}/merge_requests"
    mr = ask(path, "POST", data)
    if name := options.get("assignee", "").removeprefix("@"):
        # Only now, so that nothing about the reviewer can keep the merge request from being there.
        try:
            _set_reviewer(options["repo"], f"{path}/{mr['iid']}", name)
        except (GitLabError, KeyError, TypeError, AttributeError) as exc:
            reason = exc if isinstance(exc, GitLabError) else "GitLab's answer can't be read"
            print(f"The merge request has no reviewer (`pr_reviewer`). {reason}", file=sys.stderr)
    return mr["web_url"]


def _set_reviewer(repo: str, mr_path: str, name: str) -> None:
    """Make a member of the project the reviewer. Raises GitLabError if that isn't possible."""
    # The path `users` would need a permission for all of GitLab.
    users = ask_all(f"{_project(repo)}/users", search=name)
    ids = [user["id"] for user in users if user["username"].casefold() == name.casefold()]
    if not ids:
        raise GitLabError(f"{name} isn't a member of {repo}")
    mr = ask(mr_path, "PUT", {"reviewer_ids": ids})
    if [user["id"] for user in mr["reviewers"]] != ids:
        raise GitLabError(f"GitLab doesn't accept {name}")


def _diff(options: dict, number: str) -> str:
    repo = options["repo"]
    _read_mr(repo, number, settled=True)
    path = f"{_project(repo)}/merge_requests/{number}"
    if "name-only" in options:
        return "\n".join(_changed_files(path))
    try:
        diff = _glab(f"{path}/raw_diffs", kind="text/plain")
    except GitLabError as exc:
        raise GitLabError(f"GitLab gave no diff for !{number}: {exc}", exc.status) from exc
    if not diff.startswith("diff --git "):  # or the reviewer would find nothing wrong with it
        raise GitLabError(f"GitLab gave no diff for !{number}: {_shorten(diff)}")
    return diff


def _checkout(options: dict, number: str) -> str:
    """Check out the branch of the merge request in the current folder, as `gh` does."""
    mr = _read_mr(options["repo"], number)
    if _is_from_outside(mr):
        raise GitLabError(f"!{number} comes from another project")
    branch = mr["source_branch"]
    ref = f"refs/remotes/origin/{branch}"

    def git(*args: str) -> subprocess.CompletedProcess:
        command, env = _translate(["git", *args], os.environ)
        return subprocess.run(command, env=env, capture_output=True, text=True, errors="replace")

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


_CHECK: dict[str, Field] = {
    "bucket": lambda check, repo: _BUCKETS[check["conclusion"]],
    "name": lambda check, repo: check["name"],
    "link": lambda check, repo: check["link"],
}


def _list_checks(options: dict, number: str) -> str:
    repo = options["repo"]
    mr = _read_mr(repo, number, settled=True)
    checks = _checks(mr, repo)
    if not checks:
        raise GitLabError(f"no checks reported on the '{mr['source_branch']}' branch")
    return json.dumps([_pick(check, _CHECK, options["json"], repo) for check in checks])


_RUN: dict[str, Field] = {
    "databaseId": lambda pipeline, repo: pipeline["id"],
    # A project has one pipeline for a push, where GitHub can have several workflows.
    "workflowDatabaseId": lambda pipeline, repo: 1,
    "workflowName": lambda pipeline, repo: "Pipeline",
    "conclusion": lambda pipeline, repo: _CONCLUSIONS.get(pipeline["status"], "").lower(),
    "url": lambda pipeline, repo: pipeline["web_url"],
}


def _list_runs(options: dict) -> str:
    repo, names = options["repo"], options["json"]
    if options["status"] != "completed":
        raise GitLabError("autoloop can only ask GitLab for finished pipelines")
    search = {"ref": options["branch"], "source": options["event"], "scope": "finished"}
    found = ask_all(f"{_project(repo)}/pipelines", int(options.get("limit", 20)), **search)
    return json.dumps([_pick(pipeline, _RUN, names, repo) for pipeline in found])


def _closing_mrs(options: dict, path: str) -> str:
    """Answer the question which open pull requests close an issue."""
    values = dict(option.split("=", 1) for option in options["f"] + options.get("F", []))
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


def _is_done(issue: dict, repo: str) -> bool:
    """Say whether a merge or a commit closed this issue, or a merge request of autoloop did it.

    GitLab doesn't ask why somebody closes an issue by hand, so that alone says nothing. What was
    before the issue was last reopened doesn't count.
    """
    if issue["moved_to_id"] or issue["_links"].get("closed_as_duplicate_of"):
        return False
    path = f"{_project(repo)}/issues/{issue['iid']}"
    reopened = ""
    is_done = False
    for event in sorted(ask_all(f"{path}/resource_state_events"), key=lambda event: event["id"]):
        if event["state"] == "reopened":
            reopened, is_done = event["created_at"], False
        elif event["state"] == "closed":
            is_done |= bool(event["source_merge_request_id"] or event["source_commit"])
    # A project can turn off that a merge closes issues. Then a person closes them.
    return is_done or any(
        mr["state"] == "merged"
        and mr["source_branch"].startswith(f"autoloop/{issue['iid']}-")
        and mr["source_project_id"] == mr["target_project_id"] == issue["project_id"]
        and (mr["merged_at"] or "") > reopened
        for mr in ask_all(f"{path}/related_merge_requests")
    )


def _rest_issue(issue: dict, repo: str) -> dict:
    """Return an issue that another one depends on. Of a confidential one, only the state."""
    is_public = _is_public(issue, "confidential")
    is_closed = issue["state"] == "closed"
    reason = "completed" if is_closed and _is_done(issue, repo) else "not_planned"
    return {
        "number": issue["iid"],
        "title": issue["title"] if is_public else "",
        "body": issue["description"] if is_public else "",
        "labels": [{"name": name} for name in issue["labels"] if is_public],
        "state": "closed" if is_closed else "open",
        "state_reason": reason if is_closed else None,
    }


def _view_rest_issue(options: dict, repo: str, number: str) -> str:
    issue = ask(f"{_project(repo)}/issues/{number}")
    if "jq" in options:
        return "closed" if issue["state"] == "closed" else "open"
    return json.dumps(_rest_issue(issue, repo))


def _list_rest_comments(options: dict, repo: str, number: str) -> str:
    # Issues and pull requests share this path on GitHub. autoloop only asks for the latter.
    notes = _comments(f"{_project(repo)}/merge_requests/{number}")
    lines = (
        {"login": note["author"]["username"], "body": _from_gitlab(note["body"])} for note in notes
    )
    return "\n".join(map(json.dumps, lines))


def _list_rest_jobs(options: dict, repo: str, pipeline_id: str) -> str:
    jobs = [
        {"id": job["id"], "name": job["name"], "conclusion": job["conclusion"].lower()}
        for job in _read_jobs(repo, pipeline_id)
    ]
    return json.dumps({"jobs": jobs})


# --- The command line ---


@dataclass(frozen=True)
class _Command:
    """A `gh` command that has an answer. *needed* and *other* are its options, without dashes."""

    run: Callable[..., str]
    count: int = 0  # how many arguments it has
    needed: tuple[str, ...] = ()
    other: tuple[str, ...] = ()
    fields: Mapping[str, Field] = field(default_factory=dict)  # for --json


_LABELS = ("add-label", "remove-label")
_FLAGS = ("name-only", "paginate")
_REPEATED = (*_LABELS, "f", "F")

_COMMANDS = {
    "issue list": _Command(
        lambda options: _list("issues", options),
        needed=("repo", "json"),
        other=("label", "state", "limit"),
        fields=_ISSUE,
    ),
    "issue view": _Command(_view_issue, 1, ("repo", "json"), fields=_ISSUE),
    "issue edit": _Command(lambda *args: _edit("issues", *args), 1, ("repo",), _LABELS),
    "issue comment": _Command(lambda *args: _comment("issues", *args), 1, ("repo", "body")),
    "pr list": _Command(
        lambda options: _list("merge_requests", options),
        needed=("repo", "json"),
        other=("head", "state", "limit"),
        fields=_MR,
    ),
    "pr view": _Command(_view_mr, 1, ("repo", "json"), fields=_MR),
    "pr edit": _Command(lambda *args: _edit("merge_requests", *args), 1, ("repo",), _LABELS),
    "pr comment": _Command(lambda *args: _comment("merge_requests", *args), 1, ("repo", "body")),
    "pr create": _Command(
        _create_mr, needed=("repo", "title", "body", "head", "base"), other=("assignee",)
    ),
    "pr diff": _Command(_diff, 1, ("repo",), ("name-only",)),
    "pr checkout": _Command(_checkout, 1, ("repo",)),
    "pr checks": _Command(_list_checks, 1, ("repo", "json"), fields=_CHECK),
    "run list": _Command(
        _list_runs,
        needed=("repo", "json", "branch", "event", "status"),
        other=("limit",),
        fields=_RUN,
    ),
}

# The same for `gh api`: (path, --jq) -> function. It gets the groups of the path.
_REPO = r"repos/([\w.-]+(?:/[\w.-]+)+)"
_API: dict[tuple[str, str | None], Callable[..., str]] = {
    ("user", ".login"): lambda options: ask("user")["username"],
    (rf"{_REPO}/issues/(\d+)", None): _view_rest_issue,
    (rf"{_REPO}/issues/(\d+)", ".state"): _view_rest_issue,
    (
        rf"{_REPO}/issues/(\d+)/comments\?per_page=100",
        ".[] | {login: .user.login, body: .body}",
    ): _list_rest_comments,
    (rf"{_REPO}/actions/runs/(\d+)/jobs\?per_page=100", None): _list_rest_jobs,
}
_QUERIES = {"closedByPullRequestsReferences": _closing_mrs}

# What autoloop asks `gh` and gets no answer for on GitLab, and what it is for.
NOT_ON_GITLAB = {
    "pr merge": "auto-merge",
    "pr list --json changedFiles": "the `[merge]` section",
    "api REPO/pulls/N/files": "the `[merge]` section",
    "issue edit --body-file": "the Review Queue issue",
    "issue pin": "the Review Queue issue",
    "api REPO/pulls": "the Review Queue issue",
    "issue create": "`plan` and `triage`",
    "issue edit --title": "`plan`",
    "issue edit --body": "`plan` and `triage`",
    "issue close": "`triage`",
    "api graphql closingIssuesReferences": "`auto-close-parent`",
    "pr list --json author": "`eval`",
    "pr list --json closedAt": "`eval`",
    "pr list --json mergedAt": "`eval`",
    "pr close": "`jev-report`",
    "pr list without --repo": "`jev-report`",
    "pr list --json createdAt": "`jev-report`",
    "api -H": "`jev-report`",
    "api REPO/compare/N...N": "`jev-report`",
    "auth status": "`doctor`",
    "repo view": "`setup`",
    "label create": "`upgrade`",  # and `init`, which creates them in its own way on GitLab
    "label list": "`upgrade`",
}


def _parse(args: list[str]) -> tuple[Callable[..., str] | None, dict, list[str], list[str]]:
    """Return the function for a `gh` command, its options and arguments, and what is unknown."""
    if args[:1] == ["api"]:
        return _parse_api(args[1:])
    name = " ".join(args[:2])
    command = _COMMANDS.get(name)
    if not command:
        return None, {}, [], [name]
    known = (*command.needed, *command.other)
    options, others, unknown = _parse_options(args[2:], known)
    unknown = [f"{name} {option}" for option in unknown]
    unknown += [f"{name} without --{n}" for n in command.needed if n not in options]
    if len(others) != command.count or not all(other.isdecimal() for other in others):
        unknown.append(f"{name} {' '.join(others)}".strip())
    if "json" in options:
        options["json"] = options["json"].split(",")
        extra = [n for n in options["json"] if n not in command.fields]
        unknown += [f"{name} --json {n}" for n in extra]
    return command.run, options, others, unknown


def _parse_options(args: list[str], known: tuple[str, ...]) -> tuple[dict, list[str], list[str]]:
    """Return the options, the other arguments, and the options that aren't *known*."""
    options: dict = {}
    others, unknown = [], []
    rest = iter(args)
    for arg in rest:
        option = arg.lstrip("-")
        if option == arg:
            others.append(arg)
        elif option in _FLAGS:
            options[option] = True
        elif option in _REPEATED:
            options.setdefault(option, []).append(next(rest, ""))
        else:
            options[option] = next(rest, "")
        if option != arg and option not in known:
            unknown.append(arg)
    return options, others, unknown


def _parse_api(args: list[str]) -> tuple[Callable[..., str] | None, dict, list[str], list[str]]:
    options, others, unknown = _parse_options(args, ("jq", "paginate", "f", "F"))
    unknown = [f"api {option}" for option in unknown]
    path = others[0] if len(others) == 1 else " ".join(others)
    if path == "graphql":
        query = next((o for o in options.get("f", []) if o.startswith("query=")), "")
        name = (re.findall(r"\w+References", query) or ["query"])[0]
        run = _QUERIES.get(name)
        return run, options, others, unknown + ([] if run else [f"api graphql {name}"])
    for (pattern, jq), run in _API.items():
        match = re.fullmatch(pattern, path)
        if match and jq == options.get("jq"):
            return run, options, list(match.groups()), unknown
    # A message has to name it in the same way for all repos and numbers.
    path = re.sub(r"^repos/[^?]+?(?=/(issues|pulls|actions|compare)/|/\w+(\?|$))", "REPO", path)
    path = re.sub(r"(?<=/compare/).+", "N...N", path)
    path = re.sub(r"\d+", "N", path).split("?")[0]
    path += f" --jq {options['jq']}" if "jq" in options else ""
    return None, options, others, [*unknown, f"api {path}"]


def find_unknown(args: list[str]) -> list[str]:
    """Return the parts of a `gh` command that have no answer. NOT_ON_GITLAB names them."""
    return _parse(args)[-1]


def answer(args: list[str]) -> str:
    """Return what `gh` *args* would print. Raises GitLabError if that isn't possible."""
    run, options, others, unknown = _parse(args)
    if run is None or unknown:
        what = ", ".join(
            f"`gh {part}`" + (f" ({NOT_ON_GITLAB[part]})" if part in NOT_ON_GITLAB else "")
            for part in unknown
        )
        raise GitLabError(f"autoloop has no answer from GitLab yet for {what}")
    return run(options, *others)


def main(args: list[str]) -> int:
    shown = " ".join(args[:1] if args[:1] == ["api"] else args[:2])
    shown = re.sub("^pr", "merge request", shown)
    try:
        text = answer(args)
    except GitLabError as exc:
        print(f"{exc} [{shown}]", file=sys.stderr)
        return 1
    except (KeyError, TypeError, AttributeError, IndexError) as exc:
        print(f"GitLab's answer can't be read: {exc!r} [{shown}]", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    if text:
        print(text, end="" if text.endswith("\n") else "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

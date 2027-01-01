"""`gh` commands that are answered by GitLab, and whole builds with them.

`glab` is a stand-in with recorded answers, see data/gitlab. Everything else is real: the
processes, and git with a local bare remote.
"""

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from autoloop import doctor, gitlab, implement_issue
from autoloop.attack import _reviewer_env
from autoloop.config import (
    AutoLoopConfig,
    RepoConfigError,
    RepoContext,
    SystemicError,
    load_config,
)
from autoloop.prune import find_prs
from autoloop.redact import publishable
from autoloop.repo_pr import RepoPRError, _find_open_pr
from autoloop.review_queue import build_open_rows, run_gh
from autoloop.shell import own_sessions, run_command
from autoloop.status import _pull_request_entry, build_report
from scripts import gitlab_round
from tests.conftest import _pid_alive

DATA = Path(__file__).parent / "data" / "gitlab"
REPO = "acme/tools/python/widget"
PROJECT = "projects/acme%2Ftools%2Fpython%2Fwidget"
ISSUES = f"repos/{REPO}/issues"
BRANCH = "autoloop/2-feat-turn-a-title-into-a-slug"
TOKEN = "glpat" + "-" + "quick_brown-fox12345abcdef.01.0a1b2c3d4"
COMMENTS_JQ = ".[] | {login: .user.login, body: .body}"


def _read(name: str):
    return json.loads((DATA / f"{name}.json").read_text(encoding="utf-8"))


class Server:
    """What GitLab knows, and what it was asked."""

    def __init__(self, folder: Path):
        self.folder = folder
        folder.mkdir()
        for name in ("glab", "claude"):
            text = (DATA / f"{name}.py").read_text(encoding="utf-8")
            (folder / name).write_text(f"#!{sys.executable}\n{text}", encoding="utf-8")
            (folder / name).chmod(0o755)
        diff = "diff --git a/fox.py b/fox.py\n"
        parts = {"commits": _read("commits"), "diffs": _read("diffs"), "raw_diffs": diff}
        mr = _read("mr") | parts
        self.save(
            {
                "issues": {
                    "2": _read("issue") | {"closed_by": []},
                    "3": _read("closed_issue") | {"closed_by": []},
                },
                "merge_requests": {"2": mr},
                "notes": {"issues/3": _read("issue_notes"), "merge_requests/2": _read("mr_notes")},
                "new_note": _read("mr_notes")[-1],
                "new_mr": mr,
                "pipelines": _read("pipelines"),
                "jobs": {},
                "traces": {},
                "users": [{"id": 7, "username": "fox"}, {"id": 8, "username": "Red-Fox"}],
                "labels": {},
                "others": {
                    "user": {"id": 7, "username": "fox"},
                    "users": [],
                    PROJECT: {"path_with_namespace": REPO, "permissions": {}},
                },
                "version": "glab 1.141.0 (891223a45)",
                "answers": {
                    f"GET {PROJECT}/repository/branches/autoloop%2F3-feat-median-of-a-list-of-"
                    "numbers": [json.dumps(_read("branch")), "", 0]
                },
            }
        )

    def save(self, state: dict) -> None:
        (self.folder / "state.json").write_text(json.dumps(state), encoding="utf-8")

    @contextmanager
    def _open(self) -> Iterator:
        """Open the state while no `glab` changes it."""
        with open(self.folder / "state.json", "r+", encoding="utf-8") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            yield file

    @property
    def state(self) -> dict:
        with self._open() as file:
            return json.load(file)

    def change(self, change) -> None:
        with self._open() as file:
            state = json.load(file)
            change(state)
            file.seek(0)
            file.truncate()
            json.dump(state, file)

    def fail(self, call: str, stdout: str, stderr: str) -> None:
        self.change(lambda state: state["answers"].update({call: [stdout, stderr, 1]}))

    def _log(self, name: str) -> list:
        path = self.folder / f"{name}.jsonl"
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        return [json.loads(line) for line in text.splitlines()]

    def asked(self, method: str = "") -> list[list]:
        """Return [method, address, data] of each question."""
        return [call for call in self._log("log") if method in ("", call[0])]

    def started(self) -> list[dict]:
        """Return the arguments, the PID and the session of each `glab`."""
        return self._log("started")

    def claude(self) -> list[dict]:
        """Return the arguments and the environment of each `claude`."""
        return self._log("claude")

    def wait_for(self, is_there) -> None:
        end = time.monotonic() + 60
        while not is_there():
            assert time.monotonic() < end, "it never came"
            time.sleep(0.05)


def check_words(text: str) -> None:
    """Fail if *text*, which somebody with a repo on GitLab gets, has words of GitHub.

    The link to the guide is one to GitHub.
    """
    # What a test has in a fault, and the start of a comment by which autoloop knows its own.
    text = re.sub(r"PR [#!]5\b|AutoLoop Fix-PR:", "", text).replace(gitlab.GUIDE, "")
    found = re.search(r".*(?:(?i:github|pull request)|\bPRs?\b|\bgh\b).*", text)
    assert not found, found[0]


@pytest.fixture()
def server(tmp_path, monkeypatch) -> Iterator[Server]:
    server = Server(tmp_path / "server")
    monkeypatch.setenv("PATH", f"{server.folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(gitlab, "SETTLE_SECONDS", 0)
    monkeypatch.setenv("GITLAB_TOKEN", TOKEN)
    for name in ("__init__", "kill"):  # put back at the end
        monkeypatch.setattr(subprocess.Popen, name, getattr(subprocess.Popen, name))
    yield server
    for _, _, data in server.asked("POST"):  # comments and merge requests
        check_words(json.dumps(data))
    for call in server.claude():
        check_words(call["args"][-1])


@pytest.fixture()
def gh(server, capsys):
    """Run a `gh` command in this process. Returns its output, or raises AssertionError."""

    def run(*args: str, repo: bool = True) -> str:
        options = ["--repo", REPO] if repo else []
        code = gitlab.main([*args, *options])
        out, err = capsys.readouterr()
        assert code == 0, err
        return out

    return run


# --- Reading ---


def test_issue_has_the_form_of_gh(gh):
    issue = json.loads(gh("issue", "view", "2", "--json", "number,title,body,labels,state,url"))
    assert issue["number"] == 2  # `iid`, not `id`
    assert issue["body"].startswith("## Context\n")
    assert issue["labels"] == [{"name": "in-review"}]
    assert issue["state"] == "OPEN"


def test_project_in_groups_within_groups_is_one_part_of_the_address(gh, server):
    gh("issue", "view", "2", "--json", "title")
    assert server.asked() == [["GET", f"{PROJECT}/issues/2", None]]


def test_comments_leave_out_what_gitlab_wrote(gh):
    comments = json.loads(gh("issue", "view", "3", "--json", "comments"))["comments"]
    assert [comment["body"][:14] for comment in comments] == ["**AutoLoop:** ", "**AutoLoop Att"]


def test_list_is_filtered_by_gitlab(gh, server):
    server.change(lambda state: state["issues"]["3"].update(labels=["in-review"]))
    found = gh("issue", "list", "--label", "in-review", "--state", "closed", "--json", "number")
    assert json.loads(found) == [{"number": 3}]
    assert server.asked()[0][1] == (
        f"{PROJECT}/issues?state=closed&labels=in-review&per_page=100&page=1"
    )


def test_list_reads_all_pages_up_to_the_limit(gh, server):
    issue = _read("issue")
    many = {str(n): issue | {"iid": n} for n in range(1, 251)}
    server.change(lambda state: state.update(issues=many))
    for limit, count, pages in (("1000", 250, 3), ("120", 120, 2), ("100", 100, 1)):
        before = len(server.asked())
        found = json.loads(gh("issue", "list", "--limit", limit, "--json", "number"))
        assert len({issue["number"] for issue in found}) == count
        assert len(server.asked()) - before == pages


def test_pull_request_has_the_form_of_gh(gh):
    fields = "headRefName,headRefOid,state,isCrossRepository,mergeable,commits,isDraft"
    commit = "0" * 39 + "3"
    assert json.loads(gh("pr", "view", "2", "--json", fields)) == {
        "headRefName": "autoloop/3-feat-median-of-a-list-of-numbers",
        "headRefOid": commit,
        "state": "OPEN",
        "isCrossRepository": False,
        "mergeable": "MERGEABLE",
        "commits": [{"oid": commit}, {"oid": "0" * 39 + "5"}],
        "isDraft": False,
    }


@pytest.mark.parametrize(
    ("status", "has_conflicts", "expected"),
    [
        ("checking", False, "UNKNOWN"),
        ("preparing", False, "UNKNOWN"),
        ("conflict", True, "CONFLICTING"),
        ("draft_status", True, "CONFLICTING"),
        ("ci_must_pass", False, "MERGEABLE"),
        ("not_approved", False, "MERGEABLE"),
    ],
)
def test_mergeable_is_only_about_conflicts(status, has_conflicts, expected):
    mr = _read("mr") | {"detailed_merge_status": status, "has_conflicts": has_conflicts}
    assert gitlab._mergeable(mr) == expected
    assert gitlab._mergeable(_read("mr_with_conflict")) == "CONFLICTING"


def test_merge_request_that_lacks_the_last_push_gives_no_old_answer(server, capsys):
    """After a push, GitLab shows the old commit and the old diff for a moment."""
    old = {"sha": "0" * 39 + "5"}
    server.change(lambda state: state["merge_requests"]["2"].update(old))
    for args in (["view", "2", "--json", "headRefOid"], ["diff", "2"]):
        assert gitlab.main(["pr", *args, "--repo", REPO]) == 1
        out, err = capsys.readouterr()
        assert out == ""
        assert "hasn't added the last push to !2" in err


def test_new_merge_request_without_a_diff_yet_is_waited_for(server, capsys):
    server.change(lambda state: state["merge_requests"]["2"].update(prepared_at=None))
    assert gitlab.main(["pr", "diff", "2", "--repo", REPO]) == 1
    assert capsys.readouterr().out == ""


def test_diff(gh):
    assert gh("pr", "diff", "2") == "diff --git a/fox.py b/fox.py\n"
    assert "src/fox_tools/extra0.py" in gh("pr", "diff", "2", "--name-only").splitlines()


def _event(number: int, state: str, mr: int | None = None, commit: str | None = None) -> dict:
    source = {"source_merge_request_id": mr, "source_commit": commit}
    return {"id": number, "state": state, "created_at": f"2026-12-31T18:{number}:00.000Z"} | source


CLOSED = _event(10, "closed")  # by hand
MERGED = _event(10, "closed", mr=1011)
REOPENED = _event(20, "reopened")
CLOSED_AGAIN = _event(30, "closed")


@pytest.mark.parametrize(
    ("closed", "events", "expected"),
    [
        ({}, [], "not_planned"),
        ({}, [CLOSED], "not_planned"),
        ({}, [MERGED], "completed"),
        ({}, [_event(10, "closed", commit="0" * 40)], "completed"),
        ({}, [CLOSED, REOPENED, _event(30, "closed", mr=1011)], "completed"),
        ({}, [CLOSED_AGAIN, REOPENED, MERGED], "not_planned"),  # in any order
        ({"moved_to_id": 5}, [MERGED], "not_planned"),
        ({"_links": {"closed_as_duplicate_of": "https://gitlab.com/x"}}, [], "not_planned"),
    ],
)
def test_reason_for_closing(gh, server, closed, events, expected):
    """GitLab doesn't say why, so only a merge or a commit says that an issue is done."""
    closed = {**closed, "resource_state_events": events}
    server.change(lambda state: state["issues"]["3"].update(closed))
    issue = json.loads(gh("api", f"{ISSUES}/3", repo=False))
    assert (issue["state"], issue["state_reason"]) == ("closed", expected)


@pytest.mark.parametrize(
    ("mr", "events", "expected"),
    [
        ({}, [CLOSED], "completed"),
        ({}, [CLOSED, REOPENED, CLOSED_AGAIN], "not_planned"),  # it was merged before that
        ({"merged_at": "2026-12-31T18:25:00.000Z"}, [CLOSED, REOPENED, CLOSED_AGAIN], "completed"),
        ({"state": "closed", "merged_at": None}, [CLOSED], "not_planned"),
        ({"source_branch": "autoloop/33-hen"}, [CLOSED], "not_planned"),
        ({"source_branch": "by-hand"}, [CLOSED], "not_planned"),
        ({"source_project_id": 5}, [CLOSED], "not_planned"),
    ],
)
def test_issue_closed_by_hand_after_the_merge_is_done(gh, server, mr, events, expected):
    """A project can turn off that a merge closes issues."""
    merged = {"state": "merged", "merged_at": "2026-12-31T18:09:00.000Z"} | mr

    def close(state):
        state["merge_requests"]["2"].update(merged)
        state["issues"]["3"].update(resource_state_events=events)

    server.change(close)
    assert json.loads(gh("api", f"{ISSUES}/3", repo=False))["state_reason"] == expected


def test_issue_is_not_done_or_undone_if_gitlab_does_not_say(server, capsys):
    server.fail(f"GET {PROJECT}/issues/3/resource_state_events", "Oh\n", "glab: HTTP 500\n")
    assert gitlab.main(["api", f"{ISSUES}/3"]) == 1
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("text", ["Implements #5", "closing: #5", "Resolve #5", "fixed #5"])
def test_words_that_close_an_issue_on_gitlab(monkeypatch, text):
    for forge, expected in (("gitlab", 5), ("github", None)):
        monkeypatch.setattr(implement_issue, "cfg", AutoLoopConfig(repo=REPO, forge=forge))
        assert implement_issue.extract_linked_issue_number("feat: fox", text) == expected
        assert implement_issue.extract_linked_issue_number("", "Closes #5") == 5
        assert implement_issue.extract_linked_issue_number("", "closes acme/hen#5") is None


def test_pull_requests_that_close_an_issue(server, monkeypatch):
    gitlab.replace_gh()
    monkeypatch.setattr(implement_issue, "cfg", AutoLoopConfig(repo=REPO, forge="gitlab"))
    own = _read("closed_by")[0]
    others = own | {"iid": 8, "source_branch": "by-hand"}
    merged = others | {"iid": 9, "state": "merged"}

    def set_closing(mrs):
        server.change(lambda state: state["issues"]["2"].update(closed_by=mrs))

    set_closing([own, merged])
    assert implement_issue.open_pr_block_reason(2) is None
    set_closing([own, others, merged])
    reason = implement_issue.open_pr_block_reason(2)
    assert "!8 (https://gitlab.com/acme/tools/python/widget/-/merge_requests/3)" in reason


def test_comments_of_a_pull_request_in_the_form_of_the_rest_api(gh):
    path = f"{ISSUES}/2/comments?per_page=100"
    lines = gh("api", "--paginate", path, "--jq", COMMENTS_JQ, repo=False).splitlines()
    assert len(lines) == 3
    assert json.loads(lines[0])["login"] == "fox"
    assert gh("api", "user", "--jq", ".login", repo=False) == "fox\n"


# --- Pipelines ---


def test_project_without_pipelines_has_no_checks(server, capsys):
    assert gitlab._checks(_read("mr"), REPO) == []
    assert gitlab.main(["pr", "checks", "2", "--json", "bucket,name", "--repo", REPO]) == 1
    assert "no checks reported" in capsys.readouterr().err


def test_pipeline_that_failed_before_its_first_job_counts_as_failed(server):
    mr = _read("mr_with_failed_pipeline")
    server.change(lambda state: state["jobs"].update({str(mr["head_pipeline"]["id"]): []}))
    [check] = gitlab._checks(mr, REPO)
    assert (check["name"], check["conclusion"]) == ("pipeline", "FAILURE")


def test_jobs_are_checks(server):
    """Not recorded: the test account can't run pipelines. The form is from GitLab's docs."""
    mr = _read("mr_with_failed_pipeline")
    job = {"allow_failure": False, "web_url": "https://gitlab.com/x"}
    jobs = [
        job | {"name": "good", "status": "success"},
        job | {"name": "bad", "status": "failed"},
        job | {"name": "may-fail", "status": "failed", "allow_failure": True},
        job | {"name": "slow", "status": "running"},
    ]
    server.change(lambda state: state["jobs"].update({str(mr["head_pipeline"]["id"]): jobs}))
    found = {check["name"]: check["conclusion"] for check in gitlab._checks(mr, REPO)}
    assert found == {"good": "SUCCESS", "bad": "FAILURE", "may-fail": "NEUTRAL", "slow": ""}
    old = mr | {"sha": "0" * 40}  # there is a newer push
    assert [check["conclusion"] for check in gitlab._checks(old, REPO)] == [""]


def _fail_pipeline(state: dict, *jobs: dict, number: int = 2, **changes) -> None:
    """The last pipeline failed. The form of the jobs is from GitLab's docs."""
    mr = state["merge_requests"][str(number)]
    pipeline = _read("mr_with_failed_pipeline")["head_pipeline"]
    mr["head_pipeline"] = pipeline | {"sha": mr["sha"]} | changes
    job = {"status": "failed", "allow_failure": False, "web_url": "https://gitlab.com/x"}
    state["jobs"][str(pipeline["id"])] = [job | {"id": n} | j for n, j in enumerate(jobs, 1)]


def test_failed_job_and_its_log_for_an_agent(gh, server):
    log = "section_start:1767204116:step\r\x1b[0K\x1b[0;mRunning\x1b[0m\nFAILED test_fox.py\n"

    def fail(state):
        good = {"name": "lint", "status": "success"}
        _fail_pipeline(state, {"name": "test"}, good, {"name": "old"}, {"name": "gone"})
        state["traces"] = {"1": log, "3": "x" * 9000 + "end"}

    server.change(fail)
    text = gitlab.read_failed_pipeline(REPO, 2)
    test, old, gone = text.split("\n\n")
    assert test == "Job `test` failed. The end of its log:\nRunning\nFAILED test_fox.py"
    assert old.endswith("xend") and len(old) < gitlab.LOG_CHARS + 50
    assert gone.startswith("Job `gone` failed. Its log can't be read. GitLab: 404")
    fields = json.loads(gh("pr", "view", "2", "--json", "statusCheckRollup"))["statusCheckRollup"]
    assert {"name": "test", "conclusion": "FAILURE"} in fields


def test_failed_pipeline_without_a_failed_job(gh, server):
    server.change(lambda state: _fail_pipeline(state, yaml_errors="jobs: fox is unknown"))
    assert "are wrong: jobs: fox is unknown" in gitlab.read_failed_pipeline(REPO, 2)
    server.change(_fail_pipeline)
    assert gitlab.read_failed_pipeline(REPO, 2) == ""
    # A pipeline that a job started failed.
    server.change(lambda state: _fail_pipeline(state, {"name": "lint", "status": "success"}))
    checks = json.loads(gh("pr", "checks", "2", "--json", "name,bucket"))
    assert {"name": "pipeline", "bucket": "fail"} in checks
    server.change(lambda state: _fail_pipeline(state, {"name": "a"}, status="running"))
    assert gitlab.read_failed_pipeline(REPO, 2) == ""


# --- Writing ---


def test_labels_change_in_one_step(gh, server):
    options = ("--remove-label", "ready", "--add-label", "in-progress", "--add-label", "p1")
    gh("issue", "edit", "2", *options)
    change = {"add_labels": "in-progress,p1", "remove_labels": "ready"}
    assert server.asked() == [["PUT", f"{PROJECT}/issues/2", change]]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/close", r"\/close"),
        ("/Close now", r"\/Close now"),
        ("fox\n/MERGE\nhen", "fox\n\\/MERGE\nhen"),
        ("/remove_label ~x", r"\/remove_label ~x"),
        ("text\n  /label ~x\n", "text\n  \\/label ~x\n"),
        ("/usr/bin/python: not found", "/usr/bin/python: not found"),
        ("see PR #5 and pull request #6, for #7", "see PR !5 and pull request !6, for #7"),
        ("Closes #3", "Closes #3"),
    ],
)
def test_text_means_the_same_on_gitlab(text, expected):
    """GitLab closes the issue if a comment has the line `/close`, `/CLOSE` or `/Close now`."""
    assert gitlab.for_gitlab(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("  PR #5 is open. PR #6 too", "  Merge request !5 is open. Merge request !6 too"),
        ("The pull request of #2", "The merge request of #2"),
        ("open PRs: pull request #3 for #2", "open merge requests: merge request !3 for #2"),
        ("no answer from GitHub.", "no answer from GitLab."),
        ("GitHub's answer (gh exit 1)", "GitLab's answer (glab exit 1)"),
        ("could not look up PR #%s: %s", "could not look up merge request !%s: %s"),
        # Names of folders, branches, files and projects.
        ("~/GitHub/fox autoloop/2-fix-gh-pr gh.py acme/GitHub-PR `fix-pr`", None),
    ],
)
def test_words_of_gitlab(server, text, expected):
    assert gitlab.say(text) == text
    gitlab.replace_gh()
    assert gitlab.say(text) == (expected or text)


def test_create_prints_the_address(gh, server):
    options = ("--title", "/close fox", "--body", "Closes #2\n/merge", "--head", "a", "--base", "b")
    assert gh("pr", "create", *options).endswith("/-/merge_requests/3\n")
    [[_, path, data]] = server.asked("POST")
    assert path == f"{PROJECT}/merge_requests"
    assert data == {
        "source_branch": "a",
        "target_branch": "b",
        "title": "\\/close fox",
        "description": "Closes #2\n\\/merge",
    }


CREATE = ("--title", "fox", "--body", "hen", "--head", "a", "--base", "b", "--assignee")


@pytest.mark.parametrize("name", ["fox", "red-fox", "@fox"])
def test_reviewer(gh, server, name):
    gh("pr", "create", *CREATE, name)
    wanted = {"id": 8, "username": "Red-Fox"} if "red" in name else {"id": 7, "username": "fox"}
    assert server.state["merge_requests"]["3"]["reviewers"] == [wanted]


def _lacks(name: str) -> str:
    text = f"requires a fine-grained personal access token with the following project permissions: [{name}]."
    return json.dumps({"error": "insufficient_granular_scope", "error_description": text})


@pytest.mark.parametrize(
    ("name", "answers", "expected"),
    [
        ("hen", {}, f"hen isn't a member of {REPO}"),
        ("fox", {"GET users": [_lacks("Project: Read"), "glab: HTTP 403\n", 1]}, "Project: Read"),
        ("fox", {"GET users": ["", "no network", 1]}, "GitLab can't be reached"),
        ("fox", {"GET users": ['[{"id": 7}]', "", 0]}, "GitLab's answer can't be read"),
        ("fox", {"PUT merge_requests/3": ['{"reviewers": []}', "", 0]}, "doesn't accept fox"),
    ],
)
def test_without_a_reviewer_the_merge_request_is_there(server, capsys, name, answers, expected):
    calls = {call.replace(" ", f" {PROJECT}/"): value for call, value in answers.items()}
    server.change(lambda state: state["answers"].update(calls))
    assert gitlab.main(["pr", "create", "--repo", REPO, *CREATE, name]) == 0
    out, err = capsys.readouterr()
    assert out.endswith("/-/merge_requests/3\n")
    assert err.startswith("The merge request has no reviewer (`pr_reviewer`). ")
    assert expected in err and err.count("\n") == 1


# --- Failures ---

NO_NETWORK = 'ERROR  \n\n  Get "https://gitlab.com/x": dial tcp: \n  no such host.\n'
NO_RIGHT = json.dumps(
    {
        "error": "insufficient_granular_scope",
        "error_description": "Access denied: This operation requires a fine-grained personal "
        "access token with the following project permissions: [Member: Read].",
    }
)
LOGIN_PAGE = "<!DOCTYPE html>\n<html><body>Sign in</body></html>"
# (stdout, stderr, exit code) of `glab api`, and what autoloop makes of it
FAILURES = {
    "network": ("", NO_NETWORK, 1, "GitLab can't be reached: ERROR Get"),
    "401": ('{"message":"401 Unauthorized"}', "glab: (HTTP 401)\n", 1, "Unauthorized (HTTP 401)"),
    "403": (NO_RIGHT, "glab: HTTP 403\n", 1, "permissions: [Member: Read]. (HTTP 403)"),
    "404": ('{"message":"404 Not found"}', "glab: 404 Not found (HTTP 404)", 1, "(HTTP 404)"),
    "429": ("Retry later\n", "glab: HTTP 429\n", 1, "GitLab: Retry later (HTTP 429)"),
    "429-empty": ("", "glab: HTTP 429\n", 1, "GitLab: it is empty (HTTP 429)"),
    "empty": ("", "", 0, "it is empty"),
    "page": (LOGIN_PAGE, "", 0, "<!DOCTYPE html>"),
    "null": ("null", "", 0, "GitLab's answer"),
    "other-form": ('{"message": "maintenance"}', "", 0, "GitLab's answer"),
}


@pytest.fixture(params=FAILURES)
def failure(request, server) -> str:
    """Every question gets the same bad answer. Returns what the message has to say."""
    *answer, expected = FAILURES[request.param]
    server.change(lambda state: state.update(always=answer))
    return expected


@pytest.mark.parametrize(
    "command",
    [
        "issue view 2 --json title",
        "issue view 2 --json comments",
        "issue list --state open --label ready --json number",
        "issue edit 2 --add-label ready",
        "issue comment 2 --body fox",
        "pr list --head fox --state open --json url,isCrossRepository",
        "pr view 2 --json headRefOid,commits",
        "pr diff 2",
        "pr diff 2 --name-only",
        "pr checks 2 --json bucket",
        "pr checkout 2",
        "pr create --title fox --body fox --head fox --base main",
        "run list --branch main --event push --status completed --json conclusion",
    ],
)
def test_bad_answer_is_an_error_with_the_reason(failure, capsys, command):
    assert gitlab.main([*command.split(), "--repo", REPO]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert failure in err
    assert "no checks" not in err
    assert err.count("\n") == 1


def test_bad_answer_never_means_that_there_is_nothing(failure, server, monkeypatch, tmp_path):
    gitlab.replace_gh()
    cfg = AutoLoopConfig(repo=REPO, forge="gitlab", project_dir=str(tmp_path))
    monkeypatch.setattr(implement_issue, "cfg", cfg)
    with pytest.raises(SystemicError):
        implement_issue.get_top_ready_issue()
    with pytest.raises(SystemicError):
        implement_issue.get_issue_by_number(2)
    with pytest.raises(SystemicError):
        implement_issue.has_design_comment(2)
    with pytest.raises(RepoPRError):
        _find_open_pr(cfg, BRANCH, tmp_path)
    assert implement_issue.LOOKUP_FAILED in implement_issue.open_pr_block_reason(2)
    assert find_prs(BRANCH, cfg).state == "UNKNOWN"
    if "404" in failure:  # only this says that there is no such issue
        assert implement_issue.dependencies_met({"body": "Depends on #3"}) is False
    else:
        with pytest.raises(SystemicError):
            implement_issue.dependencies_met({"body": "Depends on #3"})


@pytest.mark.parametrize("answer", ["", "\n", LOGIN_PAGE, "null"])
def test_only_a_diff_is_a_diff(server, capsys, answer):
    """A reviewer would find nothing wrong with an empty one."""
    path = f"GET {PROJECT}/merge_requests/2/raw_diffs"
    server.change(lambda state: state["answers"].update({path: [answer, "", 0]}))
    assert gitlab.main(["pr", "diff", "2", "--repo", REPO]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "GitLab gave no diff for !2" in err


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["pr", "merge", "2", "--repo", REPO], "`gh pr merge` (auto-merge)"),
        (["pr", "list", "--repo", REPO, "--search", "x", "--json", "number"], "pr list --search"),
        (["pr", "view", "2", "--repo", REPO, "--json", "number,milestone"], "--json milestone"),
        (["pr", "view", "2", "--repo", REPO], "pr view without --json"),
        (["pr", "view", "some-branch", "--repo", REPO, "--json", "url"], "pr view some-branch"),
        (["pr", "view", "2", "--json", "number"], "pr view without --repo"),
        (["api", f"repos/{REPO}/pulls"], "`gh api REPO/pulls`"),
        (["api", "graphql", "-f", "query={ viewer { login } }"], "api graphql query"),
        (["api", f"{ISSUES}/2", "--jq", ".title"], "api REPO/issues/N --jq .title"),
        (["auth", "status"], "`gh auth status` (`doctor`)"),
        ([], "no answer from GitLab yet"),
    ],
    ids=lambda value: value[:30] if isinstance(value, str) else "",
)
def test_what_has_no_answer_fails(server, capsys, args, expected):
    assert gitlab.main(args) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert expected in err
    assert server.asked() == []


# --- In the place of gh ---

VIEW = ["gh", "issue", "view", "2", "--repo", REPO, "--json", "number"]


def _show_session(server) -> bool:
    """Run a `gh` command. Returns whether it had a session of its own."""
    result = subprocess.run(VIEW, capture_output=True, text=True)
    assert (result.returncode, result.stdout) == (0, '{"number": 2}\n')
    return server.started()[-1]["session"] != os.getsid(0)


def test_gh_is_replaced_in_every_order_with_own_sessions(server):
    """`autoloop run` replaces `subprocess.Popen` too, and takes that back at its end."""
    original = subprocess.Popen
    gitlab.replace_gh()
    assert _show_session(server) is False
    with own_sessions():
        assert _show_session(server) is True
        gitlab.replace_gh()  # the second time, it changes nothing
        assert _show_session(server) is True
    assert subprocess.Popen is original
    assert _show_session(server) is False


def test_gh_replaced_within_own_sessions_stays_replaced(server):
    with own_sessions():
        gitlab.replace_gh()
        assert _show_session(server) is True
    assert _show_session(server) is False


def test_gh_is_replaced_in_a_process_of_its_own(server, tmp_path):
    """Also in a folder with a package `autoloop`, as in autoloop's own repo."""
    (tmp_path / "autoloop").mkdir()
    (tmp_path / "autoloop" / "__init__.py").write_text("raise SystemExit(9)")
    gitlab.replace_gh()
    for run in (subprocess.run, run_command):
        result = run(VIEW, capture_output=True, text=True, cwd=tmp_path)
        assert (result.returncode, result.stdout) == (0, '{"number": 2}\n')
        assert result.args == VIEW
    result = run_gh("api", f"{ISSUES}/99")
    assert result.returncode == 1
    assert "(HTTP 404)" in result.stderr
    assert subprocess.run(["echo", "gh"], capture_output=True, text=True).stdout == "gh\n"
    assert subprocess.run("echo gh", shell=True, capture_output=True).stdout == b"gh\n"


def test_gh_is_replaced_if_this_is_imported_within_own_sessions(server):
    code = f"""import subprocess
from autoloop.shell import own_sessions
with own_sessions():
    from autoloop import gitlab
gitlab.replace_gh()
print(subprocess.run({VIEW}, capture_output=True, text=True).stdout)"""
    result = subprocess.run([sys.executable, "-P", "-c", code], capture_output=True, text=True)
    assert result.stdout == '{"number": 2}\n\n', result.stderr


def _hang(server) -> None:
    server.change(lambda state: state.update(always=["", "", 0], seconds=600))


def _wait_for_end(server) -> None:
    """Fail if a `glab` is still running."""
    end = time.monotonic() + 30
    while any(_pid_alive(call["pid"]) for call in server.started()):
        assert time.monotonic() < end, "glab is still running"
        time.sleep(0.05)


@pytest.mark.parametrize("run", [subprocess.run, run_command])
def test_time_limit_ends_glab(server, run):
    """`subprocess.run` only kills the process that it has started, which isn't `glab`."""
    gitlab.replace_gh()
    _hang(server)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        run(VIEW, timeout=5, capture_output=True)
    assert caught.value.cmd == VIEW
    _wait_for_end(server)


# In the background and under `nohup`, some signals are ignored, and children inherit that.
RESET = """
import signal
for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(signum, signal.SIG_DFL)
"""
CALL = f"""{RESET}
import subprocess
from autoloop import gitlab
from autoloop.interrupt import exit_on_signals
from autoloop.shell import own_sessions, run_command
gitlab.replace_gh()
with exit_on_signals(), SESSIONS:
    RUN({VIEW!r}, capture_output=True)
"""


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("run", ["subprocess.run", "run_command"])
@pytest.mark.parametrize("sessions", ["own_sessions()", "exit_on_signals()"])
def test_signal_ends_glab(server, signum, run, sessions):
    """Ctrl-C reaches all processes of the terminal, and `kill` only autoloop itself."""
    _hang(server)
    code = CALL.replace("SESSIONS", sessions).replace("RUN", run)
    proc = subprocess.Popen([sys.executable, "-P", "-c", code], start_new_session=True)
    try:
        server.wait_for(server.started)
        send = os.killpg if signum == signal.SIGINT else os.kill
        send(proc.pid, signum)
        assert proc.wait(timeout=60) == 128 + signum
        _wait_for_end(server)
    finally:
        proc.kill()


# --- Which repo, and what doesn't work yet ---


def _write_toml(folder: Path, text: str) -> Path:
    path = folder / "autoloop.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_only_a_repo_on_gitlab_changes_anything(server, tmp_path):
    original = subprocess.Popen.__init__, subprocess.Popen.kill
    for text in ("", f'repo = "{REPO}"', 'forge = "github"', "not toml ["):
        _write_toml(tmp_path, text)
        for command in ("triage", "implement"):
            gitlab.prepare(command, tmp_path)
    _write_toml(tmp_path, 'forge = "gitlab"')
    others = ("eval", "plan", "setup", "triage", "upgrade")
    for command in others:
        message = f"`autoloop {command}` doesn't work with GitLab.* See {gitlab.GUIDE}$"
        with pytest.raises(SystemicError, match=message):
            gitlab.prepare(command, tmp_path)
    assert (subprocess.Popen.__init__, subprocess.Popen.kill) == original
    gitlab.prepare("implement", tmp_path)
    assert subprocess.Popen.__init__ is not original[0]


@pytest.mark.parametrize(
    ("args", "toml", "expected"),
    [
        ("implement", "auto_merge = true", "`auto_merge`"),
        ("run", "auto_merge = true", "`auto_merge`"),
        ("fix-pr 2", "auto_merge = true", "`auto_merge`"),
        ("implement", '[merge]\nlow_paths = ["docs/"]', "the `[merge]` section"),
    ],
)
def test_what_a_build_cannot_do_yet_is_refused_first(server, tmp_path, args, toml, expected):
    _write_toml(tmp_path, f'forge = "gitlab"\nrepo = "{REPO}"\n{toml}\n')
    result = _autoloop(tmp_path, *args.split())
    assert result.returncode == 1
    assert f"On GitLab, autoloop can't do this yet: {expected}." in result.stderr
    assert server.asked() == []


def _autoloop(folder: Path, *args: str) -> subprocess.CompletedProcess:
    result = _autoloop_with_any_words(folder, *args)
    check_words(result.stdout + result.stderr)
    return result


def _autoloop_with_any_words(folder: Path, *args: str) -> subprocess.CompletedProcess:
    env = {name: value for name, value in os.environ.items() if name != "AUTOLOOP_REVIEWER"}
    command = [sys.executable, "-P", "-m", "autoloop.cli", *args]
    return subprocess.run(command, cwd=folder, env=env, capture_output=True, text=True)


def test_groups_within_groups_are_only_for_gitlab(tmp_path):
    assert load_config(_write_toml(tmp_path, f'forge = "gitlab"\nrepo = "{REPO}"')).repo == REPO
    for text in (f'repo = "{REPO}"', 'forge = "gitlab"\nrepo = "widget"'):
        with pytest.raises(RepoConfigError):
            load_config(_write_toml(tmp_path, text))
    with pytest.raises(ValueError, match="forge must be"):
        load_config(_write_toml(tmp_path, f'forge = "other"\nrepo = "{REPO}"'))


def test_command_for_a_person_is_for_glab():
    command = ["gh", "issue", "edit", "2", "--repo", REPO, "--add-label", "ready"]
    assert gitlab.as_typed(command, "github") == " ".join(command)
    expected = f"glab issue update 2 --repo {REPO} --label ready"
    assert gitlab.as_typed(command, "gitlab") == expected


# --- The login ---


def test_token_with_dots_is_masked_as_a_whole(monkeypatch):
    for name in gitlab.LOGINS:
        monkeypatch.delenv(name, raising=False)
    assert publishable(f"Token {TOKEN}, or {TOKEN}.") == "Token ***, or ***."


def test_token_in_an_error_is_masked(server, capsys):
    server.change(lambda state: state.update(always=[f"<b>{TOKEN}", f"Header: {TOKEN}", 1]))
    assert gitlab.main(VIEW[1:]) == 1
    server.change(lambda state: state.update(always=["", f"Header: {TOKEN}", 1]))
    assert gitlab.main(VIEW[1:]) == 1
    server.change(lambda state: state.update(always=[f"<b>{TOKEN}", "", 0]))
    assert gitlab.main(VIEW[1:]) == 1
    err = capsys.readouterr().err
    assert err.count("***") == 3
    assert "quick_brown" not in err and "0a1b2c3d4" not in err


@pytest.mark.parametrize(
    ("command", "has_login"),
    [
        (["gh", "issue", "view"], True),
        (["git", "push", "origin", "fox"], True),
        (["git", "-C", "push", "-c", "a=b", "fetch"], True),
        (["git", "-C", "push", "commit"], False),  # its hooks can run the agent's code
        (["git", "stash", "push"], False),
        (["git"], False),
        (["claude", "-p", "--model", "x", "fox"], False),
        (["uv", "run", "pytest"], False),
        ("uv run pytest", False),
        ([sys.executable, "-P", "-c", "a build of --max-parallel"], True),
    ],
    ids=str,
)
def test_only_what_talks_to_gitlab_gets_the_login(command, has_login):
    env = {"HOME": "/home/fox"} | dict.fromkeys(gitlab.LOGINS, TOKEN)
    _, given = gitlab._translate(command, env)
    assert (set(gitlab.LOGINS) <= set(given)) is has_login
    assert has_login or not set(gitlab.LOGINS) & set(given)
    assert given["HOME"] == "/home/fox"


def _ask_git_for_login(env: dict[str, str], tmp_path: Path) -> str:
    env = env | {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true"}
    question = "protocol=https\nhost=gitlab.com\npath=acme/widget.git\n\n"
    command = ["git", "credential", "fill"]
    result = subprocess.run(
        command, input=question, env=env, cwd=tmp_path, capture_output=True, text=True
    )
    return result.stdout


@pytest.mark.parametrize("name", ["credential.helper", "credential.https://gitlab.com.helper"])
def test_agent_and_reviewer_find_no_login(tmp_path, monkeypatch, name):
    """Neither in the environment, nor in glab's config, nor through git's credential helper."""
    for variable in gitlab.LOGINS:
        monkeypatch.setenv(variable, TOKEN)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    # As `glab auth login` sets it up.
    helper = f"!f() {{ echo username=fox; echo password={TOKEN}; }}; f"
    _git(tmp_path, "config", "--global", name, helper)
    assert TOKEN in _ask_git_for_login(dict(os.environ), tmp_path)

    _, agent = gitlab._translate(["claude", "-p", "--model", "x", "fox"], os.environ)
    no_login = tmp_path / "no-login"
    no_login.mkdir()
    _, reviewer = gitlab._translate(["claude", "-p", "--model", "x"], _reviewer_env(no_login))
    for env in (agent, reviewer):
        assert not set(gitlab.LOGINS) & set(env)
        assert list(Path(env["GLAB_CONFIG_DIR"]).iterdir()) == []
        assert TOKEN not in _ask_git_for_login(dict(env), tmp_path)


def test_agent_may_not_run_glab():
    command = ["claude", "-p", "--model", "x", "--output-format", "json", "fox"]
    started, _ = gitlab._translate(command, {})
    rule = ["--disallowedTools", "Bash(glab *)"]
    assert started == ["claude", "-p", *rule, "--model", "x", "--output-format", "json", "fox"]
    assert gitlab._translate(["claude", "--version"], {})[0] == ["claude", "--version"]


# --- Numbers: #2 is the issue, and !2 something else ---


def test_issue_and_merge_request_with_the_same_number(server):
    gitlab.replace_gh()
    cfg = AutoLoopConfig(repo=REPO, forge="gitlab")
    pr = {
        "number": 2,
        "title": "feat: hen",
        "body": "Closes #3",
        "url": "https://gitlab.com/x",
        "mergeable": "MERGEABLE",
        "labels": [],
        "files": [],
    }
    issue = {"number": 3, "title": "feat: hen", "body": "Depends on #2", "labels": []}

    [row] = build_open_rows([pr], cfg, [issue])
    assert (row["state"], row["notes"]) == ("blocked", ["blocked by #2"])

    server.change(lambda state: state["issues"]["2"].update(state="closed"))
    [row] = build_open_rows([pr], cfg, [issue])
    assert (row["state"], row["ci"], row["unknown"]) == ("ready", "no checks", [])


def test_status_without_any_pipeline(server, tmp_path):
    gitlab.replace_gh()

    def waiting(state):
        state["pipelines"] = []
        state["issues"]["4"] = _read("issue") | {
            "iid": 4,
            "labels": ["ready"],
            # Closed. The open merge request !2 has nothing to do with it.
            "description": "Depends on #3",
        }
        state["issues"]["3"]["resource_state_events"] = [MERGED]
        state["merge_requests"]["3"] = state["merge_requests"].pop("2") | {"iid": 3}

    server.change(waiting)
    repo = tmp_path / "repo"
    repo.mkdir()
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=repo)

    cfg = AutoLoopConfig(repo=REPO, forge="gitlab", default_branch="main", project_dir=str(repo))
    report = build_report(cfg, ctx)

    assert report["unknown"] == []
    [entry] = report["needs_you"]
    assert (entry["number"], entry["reason"]) == (3, "can be reviewed; no checks")
    assert [issue["number"] for issue in report["next"]["ready"]] == [4]


# --- Whole builds ---


def _git(cwd: Path, *args: str) -> str:
    command = ["git", *args]
    return subprocess.run(command, cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture()
def repo(server, tmp_path, monkeypatch) -> Path:
    """A clone of a project in nested groups, with another default branch, and no pipeline."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test Bot")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "bot@example.com")
    for name in ("JEV_MODE", "AUTOLOOP_REVIEWER", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    origin, repo = server.folder / "origin.git", tmp_path / "repo"
    _git(tmp_path, "init", "-q", "--bare", "-b", "trunk", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(repo))
    _git(repo, "checkout", "-q", "-B", "trunk")
    _write_toml(
        repo,
        f'repo = "{REPO}"\nforge = "gitlab"\ntest_pattern = ""\nmax_retries = 1\n'
        f"verify_cmd = \"env > '{server.folder}/env-of-tests'\"\n"
        '[implement]\nisolation = "worktree"\n',
    )
    _git(repo, "add", "autoloop.toml")
    _git(repo, "commit", "-q", "-m", "first")
    _git(repo, "push", "-q", "-u", "origin", "trunk")
    _git(repo, "remote", "set-head", "origin", "trunk")

    def prepare(state):
        state["origin"] = True
        state["pipelines"] = []
        state["merge_requests"]["2"]["state"] = "merged"
        state["issues"]["2"]["labels"] = ["ready"]
        text = "Fox.\n\n## Files to Modify\n- `fox{}.txt`\n"
        state["issues"]["2"]["description"] = text.format(2)
        fourth = {"iid": 4, "labels": ["ready"], "description": text.format(4)}
        state["issues"]["4"] = state["issues"]["2"] | fourth | {"title": "fix: /close fox"}

    server.change(prepare)
    return repo


def _notes(server, item: str) -> str:
    return "\n".join(note["body"] for note in server.state["notes"].get(item, []))


def test_build_of_a_ready_issue(server, repo):
    server.change(lambda state: state["issues"].pop("4"))
    result = _autoloop(repo, "implement")

    assert result.returncode == 0, result.stderr
    assert "Merge request created for #2." in result.stdout
    state = server.state
    assert list(state["merge_requests"]) == ["2", "3"]
    mr = state["merge_requests"]["3"]
    assert (mr["source_branch"], mr["target_branch"]) == (BRANCH, "trunk")
    assert mr["title"] == "feat: turn a title into a slug (#2)"
    assert mr["description"].startswith("Closes #2\n")
    assert state["issues"]["2"]["labels"] == ["in-review"]
    assert "has started working" in _notes(server, "issues/2")
    assert BRANCH in _git(server.folder / "origin.git", "branch")

    status = _autoloop(repo, "status")
    assert status.returncode == 0, status.stdout
    assert "can be reviewed; no checks" in status.stdout


def test_only_the_layer_has_the_token(server, repo):
    _git(repo, "config", "credential.https://gitlab.com.helper", "!glab auth git-credential")
    result = _autoloop(repo, "implement", "--issue", "2")

    assert result.returncode == 0, result.stderr
    agent, reviewer = server.claude()
    tests = (server.folder / "env-of-tests").read_text(encoding="utf-8")
    for text in (json.dumps(agent), json.dumps(reviewer), tests, result.stdout, result.stderr):
        assert "GLAB" not in text or "GLAB_CONFIG_DIR" in text
        assert "GITLAB_TOKEN" not in text and "quick_brown" not in text
    assert "Bash(glab *)" in agent["args"] and "Bash(glab *)" in reviewer["args"]
    assert "quick_brown" not in json.dumps([server.started(), server.state])
    for folder in (repo, Path.home()):
        for path in folder.rglob("*"):
            assert not path.is_file() or b"quick_brown" not in path.read_bytes(), path


def test_failed_build_and_its_comments(server, repo):
    """What the reviewer writes can't close the issue."""
    verdict = {"approved": False, "issues": ["fox\n/close\n/Label ~hen"]}
    (server.folder / "verdict").write_text(json.dumps(verdict), encoding="utf-8")
    result = _autoloop(repo, "implement", "--issue", "2")

    assert "All retries exhausted" in result.stdout
    state = server.state
    assert list(state["merge_requests"]) == ["2"]
    assert state["issues"]["2"]["labels"] == ["needs-human", "ready"]
    notes = _notes(server, "issues/2")
    assert "is kept" in notes
    assert "\n\\/close\n\\/Label ~hen" in notes
    assert "autoloop/" not in _git(server.folder / "origin.git", "branch")


def test_title_of_an_issue_is_no_command_in_the_merge_request(server, repo):
    server.change(lambda state: state["issues"]["4"].update(title="/close fox"))
    assert _autoloop(repo, "implement", "--issue", "4").returncode == 0
    description = server.state["merge_requests"]["3"]["description"]
    assert "\n\\/close fox\n" in description
    assert "\n/close" not in description


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_interrupted_build_and_the_next_one(server, repo, signum):
    (server.folder / "hang").touch()
    code = f"{RESET}\nfrom autoloop.cli import main; main()"
    command = [sys.executable, "-P", "-c", code, "implement", "--issue", "2"]
    with subprocess.Popen(
        command, cwd=repo, stdout=subprocess.PIPE, text=True, start_new_session=True
    ) as proc:
        server.wait_for((server.folder / "hanging").exists)
        (os.killpg if signum == signal.SIGINT else os.kill)(proc.pid, signum)
        out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 128 + signum, out
    assert server.state["issues"]["2"]["labels"] == ["ready"]
    assert "#2 is `ready`" in out

    (server.folder / "hang").unlink()
    result = _autoloop(repo, "implement", "--issue", "2")
    assert "Kept the earlier build of #2" in result.stdout
    assert server.state["issues"]["2"]["labels"] == ["in-review"]


def test_build_finds_its_merge_request_if_there_is_one(server, repo):
    """As after an answer that got lost: GitLab refuses a second one for the branch."""
    for _ in range(2):
        assert _autoloop(repo, "implement", "--issue", "2").returncode == 0
        assert list(server.state["merge_requests"]) == ["2", "3"]
        assert server.state["issues"]["2"]["labels"] == ["in-review"]


def test_two_builds_at_once(server, repo):
    """Each one is a process of its own, which has to ask GitLab too."""
    result = _autoloop(repo, "implement", "--max-parallel", "2")

    assert "Implemented 2 issue(s), 0 failed" in result.stdout, result.stdout + result.stderr
    state = server.state
    branches = {mr["source_branch"] for mr in state["merge_requests"].values()}
    assert {BRANCH, "autoloop/4-fix-close-fox"} <= branches
    assert [state["issues"][n]["labels"] for n in "24"] == [["in-review"], ["in-review"]]
    assert "#4 | " in result.stdout
    assert not any("GITLAB_TOKEN" in call["env"] for call in server.claude())


def test_build_without_network_changes_nothing(server, repo):
    server.change(lambda state: state.update(always=["", NO_NETWORK, 1]))
    for args in (["--issue", "2"], []):
        result = _autoloop(repo, "implement", *args)
        assert result.returncode == 1
        assert "GitLab can't be reached" in result.stderr
    assert server.asked("PUT") + server.asked("POST") == []
    assert server.claude() == []


def test_labels_that_cannot_be_changed_are_named_for_glab(server, repo):
    server.fail(f"PUT {PROJECT}/issues/2", "", NO_NETWORK)
    result = _autoloop(repo, "implement", "--issue", "2")
    expected = f"glab issue update 2 --repo {REPO} --unlabel in-progress --label in-review"
    assert expected in result.stdout


@pytest.mark.parametrize("approved", [True, False])
def test_review_of_a_merge_request(server, repo, approved):
    """In another clone, and then again in the same one."""
    assert _autoloop(repo, "implement", "--issue", "2").returncode == 0
    folder = repo.parent / "elsewhere"
    _git(repo.parent, "clone", "-q", str(server.folder / "origin.git"), str(folder))
    verdict = {"approved": approved, "issues": ["hen"], "summary": "Fine."}
    (server.folder / "verdict").write_text(json.dumps(verdict), encoding="utf-8")
    for _ in range(2):
        result = _autoloop(folder, "review-pr", "3")
        assert result.returncode == (0 if approved else 1), result.stderr
        assert server.claude()[-1]["args"][-1].count("diff --git") == 1
        labels = server.state["merge_requests"]["3"]["labels"]
        assert labels == ([] if approved else ["needs-human"])
        words = "**Review passed:**" if approved else "**Semantic review failed:**"
        assert words in server.state["notes"]["merge_requests/3"][-1]["body"]


def test_prune_asks_about_the_merge_request(server, repo):
    assert _autoloop(repo, "implement", "--issue", "2").returncode == 0
    assert f"worktree {BRANCH}: kept (open merge request)" in _autoloop(repo, "prune").stdout
    server.change(lambda state: state["merge_requests"]["3"].update(state="merged"))
    head = _git(repo, "rev-parse", BRANCH).strip()
    server.change(lambda state: state["merge_requests"]["3"].update(commits=[{"id": head}]))
    result = _autoloop(repo, "prune")
    assert "0 kept" in result.stdout, result.stdout
    assert BRANCH not in _git(repo, "branch")


# --- The login, before a run ---

NO_LOGIN = "GitLab: 401 Unauthorized (HTTP 401)."
# What GitLab's docs say about the kind of token that has no single permissions.
NO_API_SCOPE = json.dumps(
    {
        "error": "insufficient_scope",
        "error_description": "The request requires higher privileges than provided by the access "
        "token.",
        "scope": "api",
    }
)
RENEWAL = 'ERROR  \n\n  oauth2: "invalid_grant" "The provided authorization grant is invalid".\n'


def _question(name: str) -> str:
    method, path, _ = gitlab._PERMISSIONS[name]
    return f"{method} {PROJECT}/{path}"


def _expect_no_start(server, result: subprocess.CompletedProcess, *expected: str) -> None:
    assert result.returncode == 1, result.stdout
    assert result.stderr.startswith("Run stopped: ")
    for text in expected:
        assert text in result.stderr
    assert "Nothing was started, and no label was changed." in result.stderr
    assert server.claude() == []
    state = server.state
    assert [state["issues"][n]["labels"] for n in "24"] == [["ready"], ["ready"]]
    assert "issues/2" not in state["notes"]
    assert "autoloop/" not in _git(server.folder / "origin.git", "branch")


@pytest.mark.parametrize("command", ["implement", "implement --issue 2", "review-pr 2"])
def test_nothing_starts_without_a_login(server, repo, monkeypatch, command):
    monkeypatch.delenv("GITLAB_TOKEN")
    result = _autoloop(repo, *command.split())
    _expect_no_start(server, result, NO_LOGIN, "Log in with `glab auth login")


def test_nothing_starts_with_an_expired_token(server, repo):
    (server.folder / "expired").touch()
    result = _autoloop(repo, "implement")
    _expect_no_start(server, result, NO_LOGIN, "Put a valid token in the variable GITLAB_TOKEN")


@pytest.mark.parametrize("name", gitlab._PERMISSIONS)
def test_nothing_starts_if_the_token_lacks_a_permission(server, repo, name):
    server.fail(_question(name), _lacks(name), "glab: HTTP 403\n")
    _expect_no_start(server, _autoloop(repo, "implement"), f"The token lacks {name}. Create one")


def test_nothing_starts_if_git_may_not_push(server, repo):
    _git(repo, "remote", "set-url", "--push", "origin", str(repo / "nowhere"))
    result = _autoloop(repo, "implement")
    _expect_no_start(server, result, "`git push` doesn't work: fatal:", "Code: Push")


def test_login_is_checked_once_for_a_run_and_nothing_is_changed(server, repo):
    assert "Implemented 2 issue(s)" in _autoloop(repo, "implement", "--max-issues", "2").stdout
    asked = [f"{method} {path}" for method, path, _ in server.asked()]
    assert asked[0] == f"GET {PROJECT}"
    for question in (f"GET {PROJECT}", *map(_question, gitlab._PERMISSIONS)):
        builds = 2 if question.endswith("/merge_requests") else 0  # they ask the same
        assert asked.count(question) == 1 + builds
    assert "doctor-check" not in _git(server.folder / "origin.git", "branch")


def test_review_only_asks_for_the_project_and_two_permissions_first(server, repo):
    assert _autoloop(repo, "implement", "--issue", "2").returncode == 0
    before = len(server.asked())
    assert _autoloop(repo, "review-pr", "3").returncode == 0
    asked = [f"{method} {path}" for method, path, _ in server.asked()[before:]]
    assert asked[0] == f"GET {PROJECT}" and asked.count(asked[0]) == 1
    questions = sorted(map(_question, gitlab._FOR_REVIEW))
    assert sorted(asked[1:3]) == questions == sorted(path for path in asked if "/0" in path)


@pytest.mark.parametrize("name", ["Work Item: Create", "Merge Request: Update"])
def test_review_that_could_not_say_its_result_is_not_paid_for(server, repo, name):
    """GitLab wants the first one for a comment on a merge request, too."""
    server.fail(_question(name), _lacks(name), "glab: HTTP 403\n")
    result = _autoloop(repo, "review-pr", "2", "--json")
    _expect_no_start(server, result, f"The token lacks {name}. Create one")


@pytest.mark.parametrize("answer", ["401", "renewal"])
def test_login_that_ends_when_the_merge_request_is_created(server, repo, monkeypatch, answer):
    gitlab.replace_gh()
    monkeypatch.setattr(implement_issue, "cfg", AutoLoopConfig(repo=REPO, forge="gitlab"))
    answers = {"401": ['{"message":"401 Unauthorized"}', "glab: HTTP 401\n", 1]}
    server.change(lambda state: state.update(always=answers.get(answer, ["", RENEWAL, 1])))
    issue = {"number": 2, "title": "fox", "body": ""}
    with pytest.raises(SystemicError, match="The merge request couldn't be created") as error:
        implement_issue.create_pr(issue, BRANCH, repo_dir=repo)
    assert not isinstance(error.value, implement_issue.UnclearPRError)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (["", NO_NETWORK, 1], "GitLab can't be reached: ERROR Get"),
        (["", RENEWAL, 1], "GitLab didn't renew the login"),
        ([_lacks("Project: Read"), "glab: HTTP 403\n", 1], "The token lacks Project: Read."),
        ([NO_API_SCOPE, "glab: HTTP 403\n", 1], "The token lacks the scope `api`."),
        (["Retry later\n", "glab: HTTP 429\n", 1], "(HTTP 429). Try again later."),
        ([LOGIN_PAGE, "", 0], "maybe a login page"),
        ([json.dumps([]), "", 0], "not a project"),
        # A public project, and a token for another one.
        ([json.dumps({"path_with_namespace": REPO}), "", 0], f"may not read {REPO}."),
        (['{"message":"404 Not found"}', "glab: HTTP 404\n", 1], f"has no project {REPO}"),
        (
            [json.dumps({"path_with_namespace": "acme/hen", "permissions": {}}), "", 0],
            "is now acme/hen. Change `repo`",
        ),
    ],
)
def test_reason_why_the_login_does_not_do(server, answer, expected):
    server.change(lambda state: state["answers"].update({f"GET {PROJECT}": answer}))
    with pytest.raises(gitlab.GitLabError) as caught:
        gitlab.check_login(REPO)
    assert expected in str(caught.value)


def test_public_project_does_not_hide_that_nobody_is_logged_in(server):
    public = [json.dumps({"path_with_namespace": REPO}), "", 0]
    (server.folder / "expired").touch()
    server.change(lambda state: state["answers"].update({f"GET {PROJECT}": public}))
    server.fail("GET user", '{"message":"401 Unauthorized"}', "glab: HTTP 401\n")
    (server.folder / "expired").unlink()
    with pytest.raises(gitlab.GitLabError, match="401 Unauthorized"):
        gitlab.check_login(REPO)


def test_token_that_may_not_ask_for_its_account_is_a_login(server):
    server.fail(f"GET {PROJECT}", '{"message":"404 Not found"}', "glab: HTTP 404\n")
    server.fail("GET user", _lacks("User: Read"), "glab: HTTP 403\n")
    with pytest.raises(gitlab.GitLabError, match="has no project"):
        gitlab.check_login(REPO)


def test_what_cannot_be_found_out_is_not_called_missing(server):
    server.fail(_question("Work Item: Update"), "Oh\n", "glab: HTTP 500\n")
    [unknown] = gitlab.check_permissions(REPO)
    assert unknown == "Work Item: Update (GitLab: Oh (HTTP 500))"


def test_missing_glab_is_named(server, monkeypatch):
    monkeypatch.setenv("PATH", str(server.folder.parent))
    with pytest.raises(gitlab.GitLabError, match="couldn't be started.*Install it: https"):
        gitlab.check_login(REPO)


@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Type": "text/html"},
        {"Content-Type": ""},
        {"X-Gitlab-Meta": "", "Content-Type": "text/csv"},
    ],
)
@pytest.mark.parametrize("args", [["view", "2", "--json", "title"], ["diff", "2"]])
def test_answer_of_another_kind_is_an_error(server, capsys, headers, args):
    """Also if its text looks right."""
    calls = {
        f"GET {PROJECT}/merge_requests/2": [json.dumps(_read("mr")), "", 0],
        f"GET {PROJECT}/merge_requests/2/raw_diffs": ["diff --git a/fox b/fox\n", "", 0],
    }
    [call] = [call for call in calls if call.endswith("raw_diffs") is (args[0] == "diff")]
    server.change(lambda state: state["answers"].update({call: [*calls[call], headers]}))
    assert gitlab.main(["pr", *args, "--repo", REPO]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "This isn't GitLab's answer" in err


@pytest.mark.parametrize("kind", ["application/json", "text/plain"])
def test_answer_of_another_server_is_an_error(monkeypatch, kind):
    """glab follows a redirect to it, and doesn't say so."""
    output = f"HTTP/2.0 200 OK\nContent-Type: {kind}\nServer: fox\n\n[]"
    result = subprocess.CompletedProcess([], 0, output, "")
    monkeypatch.setattr(gitlab.subprocess, "run", lambda *args, **kwargs: result)
    with pytest.raises(gitlab.GitLabError, match="This isn't GitLab's answer"):
        gitlab._glab("projects/1", kind=kind)


def test_refusal_counts_also_if_glab_ends_with_0(monkeypatch):
    """glab 1.33 does that."""
    output = 'HTTP/2.0 404 Not Found\nContent-Type: application/json\nX-Gitlab-Meta: x\n\n{"message":"No"}'
    result = subprocess.CompletedProcess([], 0, output, "glab: No (HTTP 404)")
    monkeypatch.setattr(gitlab.subprocess, "run", lambda *args, **kwargs: result)
    with pytest.raises(gitlab.GitLabError, match=r"^GitLab: No \(HTTP 404\)$") as caught:
        gitlab.ask("projects/1")
    assert caught.value.status == 404


@pytest.mark.parametrize(
    ("end", "what"),
    [
        (None, "#2: could not fetch issue"),  # autoloop looks at it again right before the push
        ("echo 'HTTP Basic: Access denied'; exit 1", "The branch couldn't be pushed"),
        ("exit 0", "The merge request couldn't be created"),
    ],
    ids=["before the push", "at the push", "after the push"],
)
def test_login_that_runs_out_during_a_build(server, repo, end, what):
    hook = server.folder / "origin.git" / "hooks" / "pre-receive"
    if end:
        hook.write_text(f"#!/bin/sh\ntouch '{server.folder}/expired'\n{end}\n", encoding="utf-8")
        hook.chmod(0o755)
    else:
        (server.folder / "expires").touch()
    result = _autoloop(repo, "implement", "--max-issues", "2")

    assert result.returncode == 1
    assert f"Run stopped: {what}" in result.stderr
    assert "Access denied" in result.stderr or NO_LOGIN[:-1] in result.stderr
    assert len(server.claude()) == 2  # the agent and the reviewer of #2, and nothing for #4
    assert list(server.state["merge_requests"]) == ["2"]
    assert "fox2.txt" in _git(repo, "show", "--stat", BRANCH)
    # GitLab lets nobody change the label now, so a person gets the command.
    command = f"glab issue update 2 --repo {REPO} --unlabel in-progress --label ready"
    assert command in result.stdout

    for file in (server.folder / "expires", server.folder / "expired", hook):
        file.unlink(missing_ok=True)
    server.change(lambda state: state["issues"]["2"].update(labels=["ready"]))
    result = _autoloop(repo, "implement", "--issue", "2")
    assert "Kept the earlier build of #2" in result.stdout, result.stdout + result.stderr
    assert server.state["issues"]["2"]["labels"] == ["in-review"]


# --- doctor ---


def _has_part_of_token(text: str) -> bool:
    return any(TOKEN[n : n + 8] in text for n in range(len("glpat-"), len(TOKEN) - 7))


def _doctor(repo: Path) -> tuple[int, dict[str, str]]:
    """Return the exit code, and the line of each check with its mark in front."""
    result = _autoloop(repo, "doctor")
    assert result.stderr == ""
    assert not _has_part_of_token(result.stdout)
    lines = re.findall(r"^\x1b\[\d+m(.)\x1b\[0m (.+?): (.*)", result.stdout, re.MULTILINE)
    return result.returncode, {name: f"{mark} {text}" for mark, name, text in lines}


@pytest.fixture()
def ready_repo(server, repo) -> Path:
    """A repo in which doctor finds nothing wrong."""
    (repo / ".claude").mkdir()
    rules = {"permissions": {"allow": ["Bash(git rm *)"]}}
    (repo / ".claude" / "settings.json").write_text(json.dumps(rules), encoding="utf-8")
    (repo / ".gitignore").write_text(".autoloop.lock\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "files")
    _git(repo, "push", "-q")
    server.change(lambda state: state.update(labels=dict.fromkeys(doctor.GITLAB_LABELS, {})))
    text = '#!/bin/sh\necho "2.1.358 --settings"\n'
    (server.folder / "claude").write_text(text, encoding="utf-8")
    return repo


GITLAB_CHECKS = {
    "settings for GitLab",
    "glab CLI",
    "GitLab login and project",
    "GitLab permissions",
    "git fetch and push",
    "GitLab labels",
    "closing issues",
}


def test_doctor_with_a_working_login(server, ready_repo):
    branches = _git(server.folder / "origin.git", "for-each-ref")
    before = _git(ready_repo, "for-each-ref")
    code, checks = _doctor(ready_repo)
    assert code == 0, checks
    assert {name for name, line in checks.items() if line[0] == "✓"} >= GITLAB_CHECKS
    assert not [name for name in checks if "gh CLI" in name]
    assert "Not checked: when the login expires" in checks["GitLab permissions"]
    assert "Not checked: whether rules" in checks["git fetch and push"]
    assert {"verify_cmd", "default branch", "CLAUDE.md", "Worktree isolation"} <= set(checks)
    assert _git(server.folder / "origin.git", "for-each-ref") == branches
    assert _git(ready_repo, "for-each-ref") == before
    changes = [path for method, path, _ in server.asked() if method != "GET"]
    assert all("/0" in path or path.endswith("/merge_requests") for path in changes)
    assert list(server.state["merge_requests"]) == ["2"]


@pytest.mark.parametrize("kind", ["no login", "expired", "no network"])
def test_doctor_names_the_reason_and_what_to_do(server, ready_repo, monkeypatch, kind):
    if kind == "no login":
        monkeypatch.delenv("GITLAB_TOKEN")
    elif kind == "expired":
        (server.folder / "expired").touch()
    else:
        server.change(lambda state: state.update(always=["", NO_NETWORK, 1]))
    code, checks = _doctor(ready_repo)
    assert code == 1
    reason, advice = {
        "no login": (NO_LOGIN, "Log in with `glab auth login --hostname gitlab.com`"),
        "expired": (NO_LOGIN, "Put a valid token in the variable GITLAB_TOKEN"),
        "no network": ("GitLab can't be reached", "Check the network"),
    }[kind]
    line = checks["GitLab login and project"]
    assert line[0] == "✗" and reason in line and advice in line
    for name in ("GitLab permissions", "GitLab labels"):
        assert checks[name] == f"! {doctor.NO_LOGIN}"
    assert checks["git fetch and push"][0] == "✓"  # this one needs no `glab`


def test_doctor_names_missing_permissions_and_labels(server, ready_repo):
    names = "Merge Request: Create", "Work Item: Update"
    for name in names:
        server.fail(_question(name), _lacks(name), "glab: HTTP 403\n")
    server.change(lambda state: state["labels"].pop("in-review"))
    code, checks = _doctor(ready_repo)
    assert code == 1
    assert checks["GitLab permissions"][0] == "✗"
    assert all(name in checks["GitLab permissions"] for name in names)
    assert checks["GitLab labels"] == "! missing: in-review"


def test_doctor_names_the_permission_that_only_an_attack_needs(server, ready_repo):
    server.fail("GET user", _lacks("User: Read"), "glab: HTTP 403\n")
    assert _doctor(ready_repo)[0] == 0
    toml = (ready_repo / "autoloop.toml").read_text(encoding="utf-8")
    _write_toml(ready_repo, f'{toml}[review]\ndepth = "attack"\n')
    code, checks = _doctor(ready_repo)
    assert code == 1
    assert checks["GitLab permissions"].startswith("✗ The token lacks User: Read.")


def test_doctor_says_that_a_merge_does_not_close_issues(server, ready_repo):
    off = {"autoclose_referenced_issues": False}
    server.change(lambda state: state["others"][PROJECT].update(off))
    code, checks = _doctor(ready_repo)
    assert (code, checks["closing issues"][0]) == (0, "!")


def test_doctor_says_what_it_could_not_check(server, ready_repo):
    server.fail(_question("Work Item: Update"), "Oh\n", "glab: HTTP 500\n")
    server.fail(f"GET {PROJECT}/labels", _lacks("Label: Read"), "glab: HTTP 403\n")
    code, checks = _doctor(ready_repo)
    assert code == 0
    assert checks["GitLab permissions"].startswith("! couldn't be checked: Work Item: Update (")
    assert checks["GitLab labels"].startswith("! couldn't be checked: ")
    assert "[Label: Read]" in checks["GitLab labels"]


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("glab version 1.33.0", "✓ glab CLI installed (1.33.0)"),
        ("Current glab version: 1.53.0", "✓ glab CLI installed (1.53.0)"),
        ("glab 1.32.0 (2024-01-01)", "✗ glab CLI 1.32.0 is too old; 1.33 is needed"),
        ("glab DEV", "! glab CLI installed, but it doesn't say its version; 1.33 is needed"),
    ],
)
def test_doctor_looks_at_the_version_of_glab(server, version, expected):
    server.change(lambda state: state.update(version=version))
    status, text = doctor.check_glab()
    assert f"{ {True: '✓', False: '✗', doctor.WARN: '!'}[status] } {text}" == expected


def test_doctor_without_glab_or_git_access(server, ready_repo, monkeypatch):
    (server.folder / "glab").unlink()
    folders = [f for f in os.environ["PATH"].split(os.pathsep) if not (Path(f) / "glab").exists()]
    monkeypatch.setenv("PATH", os.pathsep.join(folders))
    url = f"https://fox:{TOKEN}@localhost:1/widget.git"
    _git(ready_repo, "remote", "set-url", "origin", url)
    code, checks = _doctor(ready_repo)
    assert code == 1
    assert checks["glab CLI"] == "✗ glab CLI not found"
    assert "Install it: https://" in checks["GitLab login and project"]
    assert checks["git fetch and push"].startswith("✗ `git fetch` doesn't work: ")
    assert "Code: Download" in checks["git fetch and push"]


def test_doctor_shows_no_part_of_a_token(server, ready_repo):
    """Only the end of the tests' output is shown, and that can start within a token."""
    tail = "x" * 480
    toml = (ready_repo / "autoloop.toml").read_text(encoding="utf-8")
    command = f'verify_cmd = "echo {TOKEN} {tail}; false"'
    toml = re.sub("^verify_cmd = .*$", command, toml, flags=re.MULTILINE)
    _write_toml(ready_repo, toml)
    code, checks = _doctor(ready_repo)
    assert code == 1
    assert f'echo *** {tail}; false" → exit 1)' in checks["verify_cmd"]


def test_doctor_names_settings_that_every_build_refuses(server, ready_repo):
    toml = (ready_repo / "autoloop.toml").read_text(encoding="utf-8")
    _write_toml(ready_repo, f"auto_merge = true\n{toml}")
    code, checks = _doctor(ready_repo)
    assert code == 1
    assert "`auto_merge`" in checks["settings for GitLab"]


# --- Confidential issues ---

SECRET = "the secret of the hen"


def _make_confidential(server, number: str, **fields) -> None:
    """Without the field, as with `confidential=None`, it isn't known, so it counts too."""

    def change(state):
        issue = state["issues"][number]
        text = {"title": SECRET, "description": SECRET}
        issue.update({"confidential": True, **text, **fields})
        if issue["confidential"] is None:
            del issue["confidential"]

    server.change(change)


@pytest.fixture(params=[True, None], ids=["confidential", "not known"])
def secret_issue(request, server, repo) -> None:
    _make_confidential(server, "4", confidential=request.param)


def _public(server) -> str:
    """Return all that a visitor of a public project sees, with every commit that was pushed."""
    state, origin = server.state, server.folder / "origin.git"
    notes = {key: value for key, value in state["notes"].items() if key != "issues/4"}
    issues = {key: value for key, value in state["issues"].items() if key != "4"}
    listed = _git(origin, "cat-file", "--batch-all-objects", "--batch-check").splitlines()
    objects = [_git(origin, "cat-file", "-p", line.split()[0]) for line in listed]
    branches = _git(origin, "branch", "--all")
    return json.dumps([state["merge_requests"], notes, issues, objects, branches])


def _assert_secret(server, *results: subprocess.CompletedProcess) -> None:
    shown = "".join(result.stdout + result.stderr for result in results)
    prompts = "".join(call["args"][-1] for call in server.claude())
    for text in (_public(server), shown, prompts):
        assert SECRET not in text
        assert "secret-of-the-hen" not in text


def test_confidential_issue_is_not_built(server, repo, secret_issue):
    server.change(lambda state: state["issues"].pop("2"))
    batch = _autoloop(repo, "implement")
    named = _autoloop(repo, "implement", "--issue", "4")

    assert batch.returncode == 0
    assert batch.stdout.count("Issue #4 is confidential") == 1
    assert "No more ready issues" in batch.stdout
    assert named.returncode == 1
    assert "Issue #4 is confidential" in named.stderr
    assert list(server.state["merge_requests"]) == ["2"]
    changes = [call for call in server.asked() if call[0] != "GET"]
    tries = [call for call in changes if "/0" in call[1] or call[2] == gitlab._NOWHERE]
    assert changes == tries  # only the questions about the permissions, which change nothing
    assert server.claude() == []
    _assert_secret(server, batch, named)


def test_confidential_issues_do_not_stop_the_others(server, repo, secret_issue):
    result = _autoloop(repo, "implement", "--max-issues", "3")
    assert "Implemented 1 issue(s), 0 failed" in result.stdout, result.stderr
    assert "Merge request created for #2." in result.stdout
    _assert_secret(server, result)


@pytest.mark.parametrize("state", ["opened", "closed"])
def test_dependency_that_is_confidential_shows_only_its_number(server, repo, secret_issue, state):
    text = "Parent: #4\n\nDepends on #4\n"
    server.change(lambda s: s["issues"]["2"].update(description=text))
    closed = {"resource_state_events": [MERGED] if state == "closed" else []}
    server.change(lambda s: s["issues"]["4"].update(state=state, **closed))
    result, status = _autoloop(repo, "implement", "--issue", "2"), _autoloop(repo, "status")
    assert ("Merge request created for #2." in result.stdout) is (state == "closed"), result.stdout
    assert ("#2: dependencies not met" in result.stdout) is (state == "opened")
    assert status.returncode == 0, status.stdout
    _assert_secret(server, result, status)


def test_issue_that_turns_confidential_is_not_pushed(server, repo):
    server.change(lambda state: state["issues"]["4"].update(title=SECRET))
    (server.folder / "turn-confidential").touch()
    result = _autoloop(repo, "implement", "--issue", "4")

    assert result.returncode == 1
    assert "Issue #4 is confidential" in result.stderr
    assert list(server.state["merge_requests"]) == ["2"]
    assert "secret-of-the-hen" not in _public(server) and SECRET not in _public(server)
    assert "feat: fox" not in _public(server)  # also not for a moment


def test_state_of_a_confidential_issue_is_all_that_is_told(gh, server):
    _make_confidential(server, "2", state="closed", resource_state_events=[MERGED])
    issue = json.loads(gh("api", f"{ISSUES}/2", repo=False))
    assert (issue["state"], issue["state_reason"], issue["number"]) == ("closed", "completed", 2)
    assert (issue["title"], issue["body"], issue["labels"]) == ("", "", [])


def test_issue_that_turns_confidential_after_the_push_gets_no_merge_request(gh, server):
    _make_confidential(server, "2")
    options = ("--title", "fox", "--head", "a", "--base", "b", "--repo", REPO, "--body")
    assert gitlab.main(["pr", "create", *options, "Closes #2\n\nfixes #3"]) == 1
    assert server.asked("POST") == []
    # A number in the text is only a number, whatever it belongs to.
    assert gitlab.main(["pr", "create", *options, "Closes #3\n\nfixes #2, fixes #99"]) == 0


def test_review_and_status_with_a_confidential_issue(server, repo):
    """A person can open a merge request that closes one."""
    assert _autoloop(repo, "implement", "--issue", "4").returncode == 0
    _make_confidential(server, "4", labels=["in-progress", "needs-human"])
    review, status = _autoloop(repo, "review-pr", "3"), _autoloop(repo, "status")
    assert review.returncode == 0, review.stderr
    assert status.returncode == 0, status.stdout
    assert "fetching issue #4 failed" in _notes(server, "merge_requests/3")
    _assert_secret(server, review, status)


@pytest.mark.parametrize("fields", [{"internal": True}, {"confidential": True}, None])
@pytest.mark.parametrize("item", ["issues/2", "merge_requests/2"])
def test_internal_notes_are_not_passed_on(gh, server, item, fields):
    def change(state):
        notes = [dict(note) for note in _read("mr_notes") if not note["system"]][:2]
        notes[0]["body"] = SECRET
        if fields:
            notes[0].update(fields)
        else:
            del notes[0]["internal"], notes[0]["confidential"]
        state["notes"][item] = notes

    server.change(change)
    kind = "issue" if item.startswith("issues") else "pr"
    [comment] = json.loads(gh(kind, "view", "2", "--json", "comments"))["comments"]
    assert comment["body"] != SECRET
    path = f"{ISSUES}/2/comments?per_page=100"
    out = gh("api", "--paginate", path, "--jq", COMMENTS_JQ, repo=False)
    assert SECRET not in out


# --- Hooks, forks, and the server that is asked ---

HOOKS = (
    *("pre-push", "reference-transaction", "post-checkout", "post-merge", "pre-commit"),
    *("post-commit", "post-rewrite", "post-index-change", "pre-auto-gc"),
)


@pytest.mark.parametrize("is_in_repo", [True, False])
def test_no_hook_gets_the_token(server, repo, is_in_repo):
    """With `core.hooksPath`, the hooks are files of the repo, which the agent can change."""
    folder = repo / ".hooks" if is_in_repo else repo / ".git" / "hooks"
    folder.mkdir(exist_ok=True)
    log = server.folder / "hooks.log"
    for name in HOOKS:
        text = f'#!/bin/sh\necho "{name} token=$GITLAB_TOKEN" >> "{log}"\n'
        (folder / name).write_text(text, encoding="utf-8")
        (folder / name).chmod(0o755)
    if is_in_repo:
        _git(repo, "add", ".hooks")
        _git(repo, "commit", "-q", "-m", "hooks")
        _git(repo, "push", "-q")
        _git(repo, "config", "core.hooksPath", ".hooks")

    assert _autoloop(repo, "implement", "--issue", "2").returncode == 0
    assert _autoloop(repo, "review-pr", "3").returncode == 0

    lines = set(log.read_text(encoding="utf-8").splitlines())
    assert not [line for line in lines if not line.endswith("token=")]
    # The hooks of the agent's commits, and of a checkout, run as before.
    assert {"pre-commit token=", "post-checkout token="} <= lines
    assert "pre-push token=" not in lines


@pytest.mark.parametrize("source", [5, None])
def test_merge_request_of_a_fork_is_not_reviewed(gh, server, repo, source):
    """None: the fork was deleted."""
    server.change(lambda s: s["merge_requests"]["2"].update(source_project_id=source))
    view = json.loads(gh("pr", "view", "2", "--json", "isCrossRepository"))
    assert view == {"isCrossRepository": True}
    result = _autoloop(repo, "review-pr", "2")
    assert result.returncode == 1
    assert "Merge request !2 comes from outside" in result.stderr
    assert server.claude() == []
    assert gitlab.main(["pr", "checkout", "2", "--repo", REPO]) == 1


def test_only_gitlab_com_is_asked(server, repo, monkeypatch):
    """Without the option, glab takes the server from the folder or from GITLAB_HOST."""
    monkeypatch.setenv("GITLAB_HOST", "gitlab.example.com")
    assert _autoloop(repo, "implement", "--issue", "2").returncode == 0
    for call in server.started():
        assert call["args"][:3] == ["api", "--hostname", "gitlab.com"]


def test_comments_and_files_are_read_to_the_last_page(gh, server):
    note = [note for note in _read("mr_notes") if not note["system"]][0]
    file = _read("diffs")[0]

    def change(state):
        state["notes"]["issues/2"] = [note | {"body": str(n)} for n in range(230)]
        state["merge_requests"]["2"]["diffs"] = [file | {"new_path": str(n)} for n in range(230)]

    server.change(change)
    comments = json.loads(gh("issue", "view", "2", "--json", "comments"))["comments"]
    assert [comment["body"] for comment in comments] == [str(n) for n in range(230)]
    assert len(gh("pr", "diff", "2", "--name-only").splitlines()) == 230


def test_builds_side_by_side_name_the_merge_request_and_not_an_issue(server, repo):
    """`#3` in the comment on !4 left a note on the issue #3, which has nothing to do with it."""
    (server.folder / "same-file").touch()
    result = _autoloop(repo, "implement", "--max-parallel", "2")
    assert "Implemented 2 issue(s)" in result.stdout, result.stderr
    notes = _notes(server, "merge_requests/3") + _notes(server, "merge_requests/4")
    assert re.search(r"\*\*![34] was built at the same time", notes)
    descriptions = [server.state["merge_requests"][n]["description"] for n in "34"]
    for text in (notes, *descriptions):
        assert set(re.findall(r"#(\d+)", text)) <= {"2", "4"}
    assert "#3" not in notes and "#4" not in notes


# --- The words ---


def test_whole_build_and_status_in_the_words_of_gitlab(server, repo):
    """What must not be there is looked for after each command, see `check_words`."""
    (server.folder / "same-file").touch()
    build = _autoloop(repo, "implement", "--max-parallel", "2").stdout
    assert "Merge request created for #2." in build
    assert re.search(r"^!([34]) and !(?!\1)[34] change the same files: `hen.txt`", build, re.M)
    assert "It will open a merge request when" in _notes(server, "issues/2")
    agent = next(c["args"][-1] for c in server.claude() if "Implement" in c["args"][-1])
    assert "Implement GitLab issue #" in agent
    assert "state the assumption in the merge request body" in agent

    assert _autoloop(repo, "review-pr", "3").returncode == 0
    reviewer = server.claude()[-1]["args"][-1]
    assert "Files changed in this merge request (" in reviewer
    assert "Merge request description (written by the merge request author" in reviewer

    status = _autoloop(repo, "status").stdout
    assert re.search(r"^  Merge request !3 \w+: .+: can be reviewed; .*overlaps !4$", status, re.M)
    assert "Last review: merge request !3 — success" in status
    assert "https://gitlab.com/" in status


def test_failed_build_in_the_words_of_gitlab(server, repo):
    verdict = {"approved": False, "issues": ["hen"]}
    (server.folder / "verdict").write_text(json.dumps(verdict), encoding="utf-8")
    assert "All retries exhausted" in _autoloop(repo, "implement", "--issue", "2").stdout
    notes = _notes(server, "issues/2")
    assert "There is no merge request, but the agent" in notes
    assert "if a merge request from this branch is open" in notes
    assert "or GitLab can't be asked" in notes


def test_hints_name_no_command_that_does_not_work_with_gitlab(server, repo):
    (server.folder / "claude").write_text("#!/bin/sh\necho '{}'\n", encoding="utf-8")
    result = _autoloop(repo, "implement", "--issue", "2")
    assert "No changes were produced" in result.stdout, result.stderr
    assert "permissions (run: autoloop init to scaffold)" in _notes(server, "issues/2")
    _write_toml(repo, 'forge = "gitlab"\n')
    no_repo = _autoloop(repo, "implement")
    assert 'Add repo = "owner/name".\n' in no_repo.stderr
    for text in (result.stdout, _notes(server, "issues/2"), no_repo.stderr):
        assert not re.search(r"autoloop (setup|upgrade|triage|plan)\b", text), text


def test_what_a_person_wrote_keeps_its_words(server, repo):
    title = "fix: the GitHub badge of a pull request"
    server.change(lambda state: state["issues"]["2"].update(title=title))
    result = _autoloop_with_any_words(repo, "implement", "--issue", "2")
    assert f"Implementing #2: {title}\n" in result.stdout, result.stderr
    assert server.state["merge_requests"]["3"]["title"] == f"{title} (#2)"
    agent, reviewer = (call["args"][-1] for call in server.claude())
    assert f"Implement GitLab issue #2: {title}\n" in agent
    assert f"Issue #2: {title}\n" in reviewer

    diff = "diff --git a/fox b/fox\n+PR #5 on GitHub\n"
    server.change(lambda state: state["merge_requests"]["3"].update(raw_diffs=diff))
    assert _autoloop_with_any_words(repo, "review-pr", "3").returncode == 0
    reviewer = server.claude()[-1]["args"][-1]
    assert f"Issue #2: {title}\n" in reviewer and diff in reviewer
    (server.folder / "claude.jsonl").unlink()  # the fixture would find the title
    (server.folder / "log.jsonl").unlink()


def test_prune_keeps_the_names_of_files(server, repo):
    assert _autoloop(repo, "implement", "--issue", "2").returncode == 0
    server.change(lambda state: state["merge_requests"]["3"].update(state="merged"))
    listed = _git(repo, "worktree", "list", "--porcelain")
    [folder] = re.findall(r"^worktree (.+)\nHEAD .+\nbranch .+/2-", listed, re.M)
    for name in ("PR notes.md", "gh"):
        (Path(folder) / name).touch()
    out = _autoloop_with_any_words(repo, "prune").stdout
    assert "Merge request MERGED, unsaved work: " in out
    assert "PR notes.md" in out and re.search(r"\bgh\b", out), out


def test_lost_answer_about_the_merge_request_in_the_words_of_gitlab(server, repo):
    server.fail(f"POST {PROJECT}/merge_requests", "", NO_NETWORK)
    server.fail(f"GET {PROJECT}/merge_requests", "", NO_NETWORK)
    result = _autoloop(repo, "implement", "--issue", "2")
    assert "GitLab didn't say whether it opened a merge request for #2" in result.stderr
    assert "If there is no merge request, open one from the branch" in result.stderr
    assert "Failed to list open merge requests" in _autoloop(repo, "status").stdout


def test_link_to_a_merge_request_if_gitlab_gives_none():
    row = {"pr_number": 3, "notes": [], "state": "ready", "ci": "pass", "title": "fox", "url": ""}
    cfg = AutoLoopConfig(repo=REPO, forge="gitlab")
    url = _pull_request_entry(row, cfg)["url"]
    assert url == f"https://gitlab.com/{REPO}/-/merge_requests/3"
    url = _pull_request_entry(row, AutoLoopConfig(repo="acme/widget"))["url"]
    assert url == "https://github.com/acme/widget/pull/3"


# --- The script for a real round ---


@pytest.fixture()
def marked(server) -> None:
    project = {"visibility": "private", "default_branch": "main"}

    def mark(state):
        state["others"][PROJECT].update(project)
        state["labels"] = {"autoloop-test-project": {"description": REPO}}

    server.change(mark)


def _run_round(capsys) -> tuple[int, str]:
    code = gitlab_round.main()
    return code, capsys.readouterr().err


def test_round_accepts_a_marked_project(marked):
    assert gitlab_round.check_project(REPO)["default_branch"] == "main"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda state: state["others"][PROJECT].update(visibility="public"), "isn't private"),
        (lambda state: state["labels"].clear(), "isn't marked as a test project"),
        # A copy, which has the label of the original.
        (
            lambda state: state["labels"]["autoloop-test-project"].update(description="acme/fox"),
            "isn't marked as a test project",
        ),
        (lambda state: state["others"].update({PROJECT: {}}), "The project can't be read"),
        (lambda state: state.update(always=["", NO_NETWORK, 1]), "GitLab can't be reached"),
    ],
)
def test_round_refuses_other_projects(server, marked, monkeypatch, capsys, change, expected):
    monkeypatch.setenv("GITLAB_TEST_PROJECT", REPO)
    server.change(change)
    code, err = _run_round(capsys)
    assert code == 1
    assert expected in err
    assert server.asked("POST") + server.asked("PUT") == []


def test_round_needs_an_address_and_a_token(server, monkeypatch, capsys):
    monkeypatch.delenv("GITLAB_TEST_PROJECT", raising=False)
    assert _run_round(capsys) == (1, "Set GITLAB_TEST_PROJECT and GITLAB_TOKEN.\n")
    assert server.started() == []


@pytest.fixture()
def round_env(server, repo, marked) -> dict[str, str]:
    """The script clones from a folder here. Its project is the one of the whole builds."""
    link = server.folder / "projects" / f"{REPO}.git"
    link.parent.mkdir(parents=True)
    link.symlink_to(server.folder / "origin.git")
    server.change(lambda state: state["others"][PROJECT].update(default_branch="trunk"))
    server.change(lambda state: state["issues"].pop("4"))
    return dict(os.environ) | {"GITLAB_TEST_PROJECT": REPO}


ROUND = f"""{RESET}
import sys
from scripts import gitlab_round
gitlab_round.SERVER = sys.argv[1]
gitlab_round.CLAUDE = sys.argv[2] or gitlab_round.CLAUDE
sys.exit(gitlab_round.main())
"""
HANGING = """#!{python}
import os, pathlib, time
pathlib.Path("PLACE").write_text(str(os.getpid()))  # {verdict!r}
time.sleep(600)
"""


def _start_round(server, env, claude: str = "") -> subprocess.Popen:
    command = [sys.executable, "-c", ROUND, str(server.folder / "projects"), claude]
    root = Path(__file__).parent.parent
    pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True}
    return subprocess.Popen(command, cwd=root, env=env, start_new_session=True, **pipes)


def _open(server, kind: str) -> list[str]:
    return [number for number, item in server.state[kind].items() if item["state"] == "opened"]


def test_two_rounds(server, round_env):
    """The second one uses the issue again, and closes what a killed one has left."""
    for _ in range(2):
        with _start_round(server, round_env) as proc:
            out, _ = proc.communicate(timeout=120)
        assert proc.returncode == 0, out
        assert "The round passed." in out
        assert "quick_brown" not in out
        assert (_open(server, "issues"), _open(server, "merge_requests")) == (["2"], [])
        # As if the script had been killed right after the build.
        server.change(lambda state: state["merge_requests"]["3"].update(state="opened"))
        server.change(lambda state: state["issues"]["4"].update(state="opened"))
    assert list(server.state["issues"]) == ["2", "3", "4"]


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_signal_ends_the_build_of_a_round(server, round_env, signum):
    place = server.folder / "agent.pid"
    with _start_round(server, round_env, HANGING.replace("PLACE", str(place))) as proc:
        server.wait_for(lambda: place.exists() and place.read_text())
        agent = int(place.read_text())
        proc.send_signal(signum)
        out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 128 + signum, out
    server.wait_for(lambda: not _pid_alive(agent))
    assert (_open(server, "issues"), _open(server, "merge_requests")) == (["2"], [])

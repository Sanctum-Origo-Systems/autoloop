"""`autoloop status`: what needs a person, what is running and what comes next (#770)."""

import json
import signal
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from autoloop import implement_issue, review_queue, run_loop, triage_issues
from autoloop.cli import main
from autoloop.config import AutoLoopConfig, RepoContext
from autoloop.implement_issue import get_top_ready_issue, wait_for_ci
from autoloop.review_queue import build_open_rows, fetch_ci_status, format_open_table
from autoloop.running import RunningBuild, list_running_builds
from tests.test_failed_calls import APPROVED, _commit, works, world
from tests.test_interrupted_build import build, helpers

__all__ = ["build", "helpers", "world"]

REPO = "acme-corp/widget"
SITE = f"https://github.com/{REPO}"
DOWN = "error connecting to api.github.com"
REAL_RUN = subprocess.run


def _issue(number, *labels, title="Greet the fox", body=""):
    return {
        "number": number,
        "title": title,
        "body": body,
        "labels": [{"name": name} for name in labels],
        "url": f"{SITE}/issues/{number}",
    }


def _pr(number, mergeable="MERGEABLE", title="Greet the den", body="", draft=False):
    return {
        "number": number,
        "title": title,
        "body": body,
        "url": f"{SITE}/pull/{number}",
        "isDraft": draft,
        "mergeable": mergeable,
        "labels": [],
        "files": [{"path": f"src/{number}.py"}],
    }


def _check(bucket, job=0, name="test", run=5):
    return {"bucket": bucket, "name": name, "link": f"{SITE}/actions/runs/{run}/job/{job}"}


def _run(conclusion, workflow=1, number=5):
    return {
        "databaseId": number,
        "workflowDatabaseId": workflow,
        "workflowName": f"CI {workflow}",
        "conclusion": conclusion,
        "url": f"{SITE}/actions/runs/{number}",
    }


class GitHub:
    """Stands in for `gh`. A command that starts with a text in `down` fails with that reason."""

    def __init__(self):
        self.prs, self.issues, self.runs = [], [], []
        self.checks: dict[int, list[dict]] = {}  # by pull request; one that passes if missing
        self.jobs: dict[int, dict] = {}  # by run
        self.closed: dict[int, str] = {}  # issue: reason
        self.down: dict[str, str] = {}
        self.slow = ""
        self.odd = self.odd_answer = ""  # a call that gets this answer with exit code 0
        self.on_issue_list = lambda: None
        self.calls: list[str] = []

    def run(self, command, **options):
        if command[0] == "systemctl":
            raise FileNotFoundError("systemctl")
        if command[0] != "gh":
            return REAL_RUN(command, **options)
        assert options.get("timeout"), command
        call = " ".join(command[1:])
        self.calls.append(call)
        if self.slow and call.startswith(self.slow):
            raise subprocess.TimeoutExpired(command, options["timeout"])
        for start, reason in self.down.items():
            if call.startswith(start):
                return subprocess.CompletedProcess(command, 1, "", reason)
        if self.odd and call.startswith(self.odd):
            return subprocess.CompletedProcess(command, 0, self.odd_answer, "")
        if call.startswith("issue list") and "--label" not in call:
            self.on_issue_list()
        out = self._answer(command[1:], call)
        if isinstance(out, subprocess.CompletedProcess):
            return out
        return subprocess.CompletedProcess(command, 0, json.dumps(out), "")

    def _answer(self, args, call):
        def missing(reason):
            return subprocess.CompletedProcess(args, 1, "", reason)

        if call.startswith("pr list"):
            return self.prs
        if call.startswith("issue list"):
            if "--label" in args:
                name = args[args.index("--label") + 1]
                return [i for i in self.issues if {"name": name} in i["labels"]]
            return self.issues
        if call.startswith("run list"):
            return self.runs
        if call.startswith("pr checks"):
            checks = self.checks.get(int(args[2]), [_check("pass")])
            return checks or missing("no checks reported on the 'fox' branch\n")
        if call.startswith("issue view"):
            return missing("GraphQL: Could not resolve to an issue or pull request with the number")
        number = args[1].rsplit("/", 1)[-1]
        if number.startswith("jobs"):
            run = int(args[1].split("/")[-2])
            return self.jobs[run] if run in self.jobs else missing("gh: HTTP 403")
        if int(number) in self.closed:
            if "--jq" in args:
                return subprocess.CompletedProcess(args, 0, "closed\n", "")
            return {"state": "closed", "state_reason": self.closed[int(number)]}
        return missing("gh: Not Found (HTTP 404)")


@pytest.fixture()
def github(monkeypatch, tmp_path):
    github = GitHub()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "autoloop.toml").write_text(f'repo = "{REPO}"\ndefault_branch = "main"\n')
    monkeypatch.chdir(repo)
    monkeypatch.setattr(subprocess, "run", github.run)
    monkeypatch.setattr(review_queue, "_sleep", lambda seconds: None)
    monkeypatch.setattr(implement_issue, "cfg", AutoLoopConfig(repo=REPO))
    return github


@pytest.fixture()
def status(monkeypatch, capsys):
    """Return a function that runs `autoloop status` and returns its exit code and output."""

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["autoloop", "status", *args])
        with pytest.raises(SystemExit) as end:
            main()
        out = capsys.readouterr().out
        return end.value.code, json.loads(out) if "--json" in args else out

    return run


def _parts(out: str) -> dict[str, str]:
    """Split the output at the lines that aren't indented."""
    parts, name = {}, ""
    for line in out.splitlines():
        if not line.startswith(" "):
            name = line.split(":")[0]
        parts[name] = parts.get(name, "") + line + "\n"
    assert list(parts) == ["Needs you", "Running", "Next"]
    return parts


# --- What needs a person ---


def test_what_needs_a_person_comes_first(github, status):
    github.prs = [_pr(11), _pr(12, "CONFLICTING"), _pr(13, draft=True)]
    github.issues = [_issue(1, "needs-human"), _issue(2, "ready", title="Paint the den")]

    code, out = status()

    parts = _parts(out)
    assert code == 0
    assert parts["Needs you"] == (
        "Needs you: 3\n"
        "  PR #11 Greet the den: can be reviewed\n"
        f"    {SITE}/pull/11\n"
        "  PR #12 Greet the den: merge conflict\n"
        f"    {SITE}/pull/12\n"
        "    autoloop fix-pr 12\n"
        "  #1 Greet the fox: needs-human\n"
        f"    {SITE}/issues/1\n"
    )
    assert parts["Next"].startswith("Next: 1 ready issue\n  #2 Paint the den\n")


def test_nothing_needs_a_person(github, status):
    code, out = status()
    assert (code, out.splitlines()[0]) == (0, "Needs you: nothing")
    assert _parts(out)["Running"].startswith("Running: nothing\n")
    assert _parts(out)["Next"].startswith("Next: 0 ready issues\n")


@pytest.mark.parametrize("label", ["needs-human", "needs-design", "question", "Question"])
def test_labels_that_wait_for_a_person(github, status, label):
    github.issues = [_issue(1, label, "ready")]
    code, report = status("--json")
    assert [(e["number"], e["reason"]) for e in report["needs_you"]] == [(1, label.lower())]
    assert code == 0


def test_the_rows_are_those_of_the_review_queue(github, status):
    github.prs = [_pr(11, body="Closes #1"), _pr(12, body="Depends on: #11"), _pr(13)]
    github.issues = [_issue(1, "in-review", body="Depends on: #2"), _issue(2)]
    github.checks = {13: [_check("pending")]}
    with_issues = build_open_rows(github.prs, implement_issue.cfg, github.issues)

    _, report = status("--json")

    assert [(r["pr_number"], r["state"]) for r in with_issues] == [
        *((13, "ready"), (11, "blocked"), (12, "blocked"))
    ]
    assert [(e["number"], e["reason"]) for e in report["needs_you"]] == [
        (13, "can be reviewed; CI pending")
    ]


def test_an_issue_that_was_put_off_is_left_alone(github, status):
    github.issues = [_issue(1, "later")]
    cfg = AutoLoopConfig(repo=REPO, triage_labels=["ready", "later"])
    code, report = status("--json")
    assert (code, report["needs_you"]) == (0, [])
    assert (report["next"]["ready"], report["next"]["waiting"]) == ([], [])
    replies = subprocess.CompletedProcess([], 0, json.dumps(github.issues), "")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(subprocess, "run", lambda *args, **options: replies)
        assert triage_issues.list_untriaged_issues(cfg) == []
        assert triage_issues.list_untriaged_issues(AutoLoopConfig(repo=REPO)) != []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(subprocess, "run", lambda *a, **how: github.run(*a, **{**how, "timeout": 1}))
        assert get_top_ready_issue() is None


# --- The default branch ---


@pytest.mark.parametrize(
    ("runs", "reasons"),
    [
        (["success", "failure"], []),
        (["failure", "success"], ["the last CI run failed"]),
        (["cancelled", "failure"], ["the last CI run failed"]),
        (["cancelled", "success", "failure"], []),
        (["startup_failure"], ["the last CI run failed"]),
    ],
)
def test_ci_of_the_default_branch(github, status, runs, reasons):
    github.runs = [_run(conclusion, number=9 - i) for i, conclusion in enumerate(runs)]
    github.jobs = dict.fromkeys(range(10), {"jobs": []})
    code, report = status("--json")
    assert [entry["reason"] for entry in report["needs_you"]] == reasons
    assert code == 0
    assert any("--branch main --event push" in call for call in github.calls)


def test_each_workflow_of_the_default_branch_counts(github, status):
    github.runs = [_run("success", 1), _run("failure", 2, number=7)]
    github.jobs = {7: {"jobs": []}}
    _, out = status()
    assert f"  CI 2 on main: the last CI run failed\n    {SITE}/actions/runs/7\n" in out


def test_default_branch_without_a_free_machine(github, status):
    github.runs = [_run("failure")]
    github.jobs = {5: {"jobs": [{"id": 1, "conclusion": "failure", "steps": []}]}}
    _, report = status("--json")
    assert [entry["reason"] for entry in report["needs_you"]] == ["the last CI run did not run"]


# --- The states of CI ---

FOUND = [{"name": "Set up job", "conclusion": "success"}]


def _ci(github, *checks, jobs=None):
    github.checks = {11: list(checks)}
    github.jobs = {5: {"jobs": jobs}} if jobs is not None else {}
    return fetch_ci_status(11, implement_issue.cfg)


def test_cancelled_job_is_not_run(github):
    """Regression: it counted as passed."""
    assert _ci(github, _check("pass"), _check("cancel")) == "not run"
    assert _ci(github, _check("pending"), _check("cancel")) == "not run"
    assert _ci(github, _check("fail"), _check("cancel")) == "fail"


def test_skipped_job_counts_as_before(github):
    assert _ci(github, _check("pass"), _check("skipping")) == "pass"


def test_failed_job_without_steps_is_not_run(github):
    empty = {"id": 1, "conclusion": "failure", "steps": []}
    failed = {"id": 2, "conclusion": "failure", "steps": FOUND}
    assert _ci(github, _check("pass"), _check("fail", 1), jobs=[empty]) == "not run"
    assert _ci(github, _check("fail", 1), _check("fail", 2), jobs=[empty, failed]) == "fail"
    assert _ci(github, _check("fail", 3), jobs=[empty]) == "fail"
    unclear = {"id": 1, "conclusion": "failure"}  # GitHub didn't say anything about steps
    assert _ci(github, _check("fail", 1), jobs=[unclear]) == "fail"


def test_failed_job_whose_steps_cannot_be_read_is_failed(github):
    """Without `actions: read`, GitHub refuses. A check of another service has no such job."""
    assert _ci(github, _check("fail", 1)) == "fail"
    other = {"bucket": "fail", "name": "scan", "link": "https://ci.example.com/7"}
    assert _ci(github, other, jobs=[]) == "fail"


@pytest.mark.parametrize("odd_answer", [None, "", "{}", "half {"])
def test_note_that_the_steps_could_not_be_read(github, status, odd_answer):
    """The job is shown as failed. That isn't `unknown`, so the exit code stays 0."""
    github.prs, github.checks = [_pr(11)], {11: [_check("fail", 1)]}
    github.runs = [_run("failure")]
    if odd_answer is not None:
        github.odd, github.odd_answer = "api repos/acme-corp/widget/actions", odd_answer
    code, report = status("--json")
    note = "the steps of the failed job couldn't be read"
    assert [entry["reason"] for entry in report["needs_you"]] == [
        f"the last CI run failed; {note}",
        f"CI failing; {note}",
    ]
    assert report["needs_you"][1]["command"] == "autoloop fix-pr 11"
    assert (code, report["unknown"]) == (0, [])


def test_one_question_for_all_failed_jobs_of_a_run(github):
    jobs = [{"id": n, "conclusion": "failure", "steps": []} for n in range(1, 9)]
    assert _ci(github, *(_check("fail", n) for n in range(1, 9)), jobs=jobs) == "not run"
    assert len(github.calls) == 2


def test_no_checks_is_not_an_error(github, status):
    github.prs, github.checks = [_pr(11)], {11: []}
    code, out = status()
    assert code == 0
    assert "  PR #11 Greet the den: can be reviewed; no checks\n" in out
    assert "unknown" not in out


def test_not_run_in_status_and_in_the_review_queue(github, status):
    github.prs = [_pr(11), _pr(12)]
    github.checks = {11: [_check("cancel")]}
    code, out = status()
    assert code == 0
    assert f"  PR #11 Greet the den: CI not run\n    {SITE}/pull/11\n" in out
    assert "fix-pr" not in out  # it can't start a job again

    rows = build_open_rows(github.prs, implement_issue.cfg)
    table = format_open_table(rows)
    assert "| #11 | - | Greet the den | needs update | not run | CI not run |" in table
    assert [row["pr_number"] for row in rows if row["next"]] == [12]


def test_a_pull_request_with_unknown_ci_is_never_next(github):
    github.prs, github.down = [_pr(11)], {"pr checks": DOWN}
    [row] = build_open_rows(github.prs, implement_issue.cfg)
    assert (row["state"], row["ci"], row["next"]) == ("ready", "unknown", False)


@pytest.mark.parametrize(
    ("checks", "merges"),
    [
        ([_check("pass"), _check("skipping")], True),
        ([_check("pass"), _check("cancel")], False),
        ([_check("cancel")], False),
        ([_check("pass"), _check("fail", 1)], False),  # also if it ran no step
        ([_check("pass"), _check("cancel", name="review-queue")], True),
        ([_check("pass"), _check("fail", name="review-queue")], False),
    ],
)
def test_auto_merge_needs_every_job_to_run(monkeypatch, checks, merges):
    replies = subprocess.CompletedProcess([], 0, json.dumps(checks), "")
    monkeypatch.setattr(implement_issue, "cfg", AutoLoopConfig(repo=REPO))
    monkeypatch.setattr(subprocess, "run", lambda *args, **options: replies)
    assert wait_for_ci(11) is merges


def test_auto_merge_does_not_merge_without_checks(monkeypatch):
    """As before: CI may not have started yet, so it waits, and then gives up."""
    reply = subprocess.CompletedProcess([], 1, "", "no checks reported on the 'fox' branch")
    monkeypatch.setattr(implement_issue, "cfg", AutoLoopConfig(repo=REPO))
    monkeypatch.setattr(subprocess, "run", lambda *args, **options: reply)
    assert wait_for_ci(11, timeout=0.05, poll_interval=0.01) is False


# --- What can't be read ---


@pytest.mark.parametrize(
    ("call", "line"),
    [
        ("pr list", f"  pull requests: unknown (Failed to list open PRs: {DOWN})\n"),
        ("issue list", f"  issues: unknown ({DOWN})\n"),
        ("run list", f"  CI of the default branch: unknown ({DOWN})\n"),
        ("pr checks", f"  pull requests: unknown (CI of PR #11: {DOWN})\n"),
        ("api repos/acme-corp/widget/issues/8", "  issues: unknown (Dependency #8 couldn't be"),
    ],
)
def test_one_question_fails(github, status, call, line):
    github.prs = [_pr(11)]
    github.issues = [_issue(1, "needs-human"), _issue(2, "ready", body="Depends on: #8")]
    github.runs = [_run("failure")]
    github.closed = {8: "completed"}
    github.down = {call: DOWN}

    code, out = status()

    parts = _parts(out)
    assert code == 1
    assert line in parts["Needs you"]
    assert ("PR #11 " in out) == (call != "pr list")
    assert ("#1 Greet the fox: needs-human" in out) == (call != "issue list")
    assert ("CI 1 on main" in out) == (call != "run list")
    is_next_known = call not in ("issue list", "api repos/acme-corp/widget/issues/8")
    assert parts["Next"].startswith("Next: 1 ready issue\n" if is_next_known else "Next: unknown\n")

    code, report = status("--json")
    assert code == 1
    assert len(report["unknown"]) == 1
    assert (report["next"]["ready"] is None) == (not is_next_known)


def test_without_network(github, status):
    github.down = {"": DOWN}
    code, out = status()
    assert code == 1
    assert out.startswith("Needs you: unknown\n")
    assert "Running: nothing\n" in out
    assert "Next: unknown\n" in out
    assert status("--json")[0] == 1


def test_gh_does_not_answer(github, status):
    github.slow = "issue list"
    code, out = status()
    assert code == 1
    assert "  issues: unknown (no answer from GitHub after 20 seconds)\n" in out


@pytest.mark.parametrize("answer", ["", "{}", "[1]", "not json", "null", '[{"number": 1}]'])
def test_strange_answers(github, status, monkeypatch, answer):
    reply = subprocess.CompletedProcess([], 0, answer, "")
    monkeypatch.setattr(subprocess, "run", lambda *args, **options: reply)
    code, report = status("--json")
    assert code == 1
    assert report["unknown"]


@pytest.mark.parametrize("answer", ["", "{}", "half ["])
@pytest.mark.parametrize("call", ["pr list", "issue list", "run list", "pr checks"])
def test_broken_answer_to_one_question(github, status, call, answer):
    """Regression: with exit code 0 and no text, it said that nothing needs a person."""
    github.prs = [_pr(11)]
    github.odd, github.odd_answer = call, answer
    code, report = status("--json")
    assert code == 1
    [unknown] = report["unknown"]
    assert unknown["reason"].endswith("unreadable answer from gh")
    github.prs = []
    if call != "pr checks":
        assert status()[1].startswith("Needs you: unknown\n")


@pytest.mark.parametrize("answer", ["", "null", "half {"])
def test_broken_answer_about_a_dependency(github, status, answer):
    """Regression: the pull request was hidden as blocked, and nothing said why."""
    github.odd, github.odd_answer = "api repos/acme-corp/widget/issues/90", answer
    github.prs = [_pr(11, body="Depends on: #90")]
    code, out = status()
    assert code == 1
    assert "  pull requests: unknown (dependency #90: unreadable answer from gh)\n" in out
    github.prs, github.issues = [], [_issue(1, "ready", body="Depends on: #90")]
    code, out = status()
    assert (code, "Next: unknown\n" in out) == (1, True)


@pytest.mark.parametrize("toml", [None, "", 'repo = "fox"\n', "= broken"])
def test_json_without_usable_settings(github, status, tmp_path, toml):
    path = tmp_path / "repo" / "autoloop.toml"
    path.unlink()
    if toml is not None:
        path.write_text(toml)
    code, report = status("--json")
    assert code == 1
    assert [item["part"] for item in report["unknown"]] == ["autoloop.toml"]
    assert github.calls == []


def test_too_many_issues(github, status, monkeypatch):
    monkeypatch.setattr("autoloop.status._ISSUE_LIMIT", 2)
    github.issues = [_issue(1, "needs-human"), _issue(2)]
    code, out = status()
    assert code == 1
    assert "#1 Greet the fox: needs-human" in out
    assert "  issues: unknown (only the newest 2 were read)\n" in out


def test_closes_a_number_that_does_not_exist(github, status):
    github.prs = [_pr(11, body="Fixes #999")]
    code, out = status()
    assert (code, "PR #11 " in out) == (0, True)


def test_control_characters_are_removed(github, status):
    title = "Greet\x1b[31m the\x07 fox\x9b2J\r\n\u202eden\x00"
    github.prs = [_pr(11, title=title)]
    github.issues = [_issue(1, "needs-human", title=title), _issue(2, "ready", title=title)]
    github.runs = [_run("failure") | {"workflowName": title}]
    github.down = {"pr checks": f"bad\x1b]0;x\x07 {DOWN}"}
    _, out = status()
    assert all(char.isprintable() or char == "\n" for char in out)
    assert out.count("Greet the fox2J den") == 4
    _, report = status("--json")
    assert {entry["title"] for entry in report["needs_you"]} >= {"Greet the fox2J den"}


# --- What comes next ---


def test_issues_that_wait_for_another_one(github, status):
    github.issues = [
        _issue(1, "ready", body="Depends on: #2"),
        _issue(2, "ready", "p0"),
        _issue(3, "ready", body="Depends on: #90"),
        _issue(4, "ready", body="Depends on: #91"),  # closed as not planned
        _issue(5, "blocked", body="Depends on: #2"),
        _issue(6, "ready", "external"),
        _issue(7, "ready", "needs-human"),
        _issue(8, "ready", "p1"),
    ]
    github.closed = {90: "completed", 91: "not_planned"}

    code, report = status("--json")

    assert code == 0
    assert [issue["number"] for issue in report["next"]["ready"]] == [2, 8, 3]
    assert [issue["number"] for issue in report["next"]["waiting"]] == [1, 4, 5]
    assert "Next: 3 ready issues, 3 more wait for another issue\n" in status()[1]
    # An open issue is known without asking.
    assert not any(call.endswith("issues/2") for call in github.calls)


def test_a_long_list_is_cut(github, status):
    github.issues = [_issue(number, "ready") for number in range(1, 9)]
    _, out = status()
    assert out.count("  #") == 5
    assert "  and 3 more\n" in out


# --- What is running ---


def test_running_build(github, status, tmp_path):
    ctx = RepoContext(tmp_path / "repo")
    github.issues = [_issue(1, "in-progress"), _issue(2, "in-progress")]
    note = RunningBuild(1, ctx)

    code, out = status()

    assert code == 0
    assert "Running: #1 Greet the fox, since 20" in out
    assert " UTC (0min)\n" in out
    assert "#2 Greet the fox: in-progress, but no build is running on this machine\n" in out
    assert f"gh issue edit 2 --repo {REPO} --remove-label in-progress --add-label ready\n" in out
    assert "#1 Greet the fox: in-progress" not in out

    note.close()
    assert list_running_builds(ctx) == []
    assert [entry["number"] for entry in status("--json")[1]["needs_you"]] == [1, 2]


def test_why_the_last_run_ended(github, status, tmp_path, monkeypatch):
    ctx = RepoContext(tmp_path / "repo")
    monkeypatch.setattr(run_loop, "_now", lambda: "2026-01-31T09:00:00+00:00")
    run_loop._Run(ctx, AutoLoopConfig(repo=REPO), {}).end(1, "two builds\x1b[31m in a row\nfailed")
    code, out = status()
    reason = "two builds in a row failed"
    assert f"Running: nothing (`autoloop run` ended 2026-01-31 09:00 UTC: {reason})\n" in out
    assert code == 0
    _, report = status("--json")
    assert report["last_run_end"]["reason"] == reason
    assert report["last_run_end"]["exit_code"] == 1


def test_a_build_that_starts_during_the_query(github, status, tmp_path):
    github.issues = [_issue(1, "in-progress")]
    started = []
    ctx = RepoContext(tmp_path / "repo")
    github.on_issue_list = lambda: started.append(RunningBuild(1, ctx))
    _, report = status("--json")
    assert [build["issue"] for build in report["running"]] == [1]
    assert report["needs_you"] == []
    started[0].close()


def test_a_build_that_ends_during_the_query(github, status, tmp_path):
    github.issues = [_issue(1, "in-progress")]
    github.on_issue_list = RunningBuild(1, RepoContext(tmp_path / "repo")).close
    _, report = status("--json")
    assert (report["running"], report["needs_you"]) == ([], [])


def test_a_run_of_another_user(github, status, tmp_path, monkeypatch):
    def refuse(pid, signum):
        raise PermissionError

    github.issues = [_issue(1, "in-progress")]
    (tmp_path / "repo" / ".autoloop.lock").write_text("4711")
    monkeypatch.setattr("autoloop.running.os.kill", refuse)
    _, report = status("--json")
    assert ([run["pid"] for run in report["running"]], report["needs_you"]) == ([4711], [])


def test_a_run_without_an_issue(github, status, tmp_path):
    """The run of an earlier version doesn't say what it builds, so nothing is wrong with #1."""
    github.issues = [_issue(1, "in-progress")]
    sleeper = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    (tmp_path / "repo" / ".autoloop.lock").write_text(str(sleeper.pid))
    with sleeper:
        _, out = status()
        sleeper.kill()
    assert out.startswith("Needs you: nothing\n")
    assert f"Running: a run with PID {sleeper.pid}, " in out
    assert status()[1].startswith("Needs you: 1\n")


def test_a_note_that_cannot_be_written_does_not_stop_the_build(tmp_path):
    ctx = RepoContext.for_data_dir(tmp_path / "data", tmp_path)
    (tmp_path / "data").write_text("not a folder")
    RunningBuild(1, ctx).close()
    assert list_running_builds(ctx) == []


def _real_status(world) -> tuple[int, dict]:
    """Run the real command with the stand-in for `gh`, which knows only what a build asks."""
    gh = world.root / "bin" / "gh"
    code = gh.read_text()
    if "--search-all" not in code:
        gh.write_text(
            code.replace(
                "def reply():\n",
                "def reply():  # --search-all\n"
                '    if what == "issue list" and "--label" not in args:\n'
                '        print(json.dumps([{"url": "", **i} for i in state["issues"].values()]))\n'
                "        return 0\n"
                '    if what == "run list" or what == "pr list" and "--head" not in args:\n'
                '        print("[]")\n'
                "        return 0\n",
            )
        )
    result = subprocess.run(
        ["autoloop", "status", "--json"], cwd=world.repo, capture_output=True, text=True
    )
    assert result.stdout, result.stderr
    return result.returncode, json.loads(result.stdout)


def test_during_a_build_and_after_kill_9(world, helpers, build):
    started = datetime.now(UTC) - timedelta(seconds=2)
    proc = build(works(helpers.command("agent")), works(result=APPROVED))
    helpers.wait_ready("agent")

    code, report = _real_status(world)
    assert code == 0, report
    [running] = report["running"]
    assert (running["issue"], running["pid"]) == (1, proc.pid)
    assert datetime.fromisoformat(running["since"]) >= started
    assert report["needs_you"] == []

    proc.send_signal(signal.SIGKILL)
    proc.wait()

    code, report = _real_status(world)
    assert code == 0, report
    assert report["running"] == []
    [entry] = report["needs_you"]
    assert (entry["number"], entry["command"].split()[:4]) == (1, ["gh", "issue", "edit", "1"])


def test_after_a_build(world):
    code, output = world.run(
        works(_commit("fox.txt")), works(result=APPROVED), args=("--issue", "1")
    )
    assert code == 0, output
    assert list(Path.home().glob(".autoloop/*/running/*")) == []
    code, report = _real_status(world)
    assert (code, report["running"], report["needs_you"]) == (0, [], [])
    assert report["last_implement"]["issue"] == 1

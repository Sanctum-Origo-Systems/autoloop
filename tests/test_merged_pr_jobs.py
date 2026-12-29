"""The jobs that run after a merge, also of a pull request from a fork (#730)."""

# `commands` and `repo` are fixtures, which ruff takes for unused and redefined names.
# ruff: noqa: F401, F811

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from autoloop.init import WORKFLOW_TEMPLATE
from autoloop.upgrade import (
    Message,
    fork_condition,
    merged_pr_jobs,
    review_queue_job,
    workflow_pins,
)
from autoloop.upgrade_workflow import (
    FORK_CONDITION,
    MERGED_PR_JOBS,
    NOT_ON_TARGET,
    WORKFLOW_PATH,
    MergedPRJobs,
    add_fork_condition,
    handles_merged_prs,
    merged_pr_jobs_paste,
    move_merged_pr_jobs,
    review_queue_paste,
    runs_merged_pr_jobs,
)
from tests.test_upgrade import TOML, _committed, _git, _publish, _run_cli, commands, repo
from tests.test_upgrade_workflow import UP_TO_DATE, VERSION, FakeState, releases

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = {
    "init": WORKFLOW_TEMPLATE,
    "template": (ROOT / "templates" / "autoloop-cleanup.yml").read_text(),
    "own": (ROOT / WORKFLOW_PATH).read_text(),
}
# What earlier releases wrote.
RELEASED = {path.stem: path.read_text() for path in (ROOT / "tests/data/workflows").glob("*.yml")}
OLD = RELEASED["v0.30.2"]
TARGET = "pull_request_target"
DEFAULT_BRANCH = "${{ github.event.repository.default_branch }}"

every_workflow = pytest.mark.parametrize("text", WORKFLOWS.values(), ids=WORKFLOWS)


def _load(text: str) -> dict:
    """Parse a workflow. YAML 1.1 reads its `on` key as true, so that is renamed."""
    data = yaml.safe_load(text)
    data["on"] = data.pop(True)
    return data


# --- What starts the jobs ---


def _runs(job: dict, event: str, *, merged: bool = False, fork: bool = False) -> bool:
    """Evaluate the job's `if:` the way GitHub does for one event."""
    head = SimpleNamespace(
        repo=SimpleNamespace(full_name="someone/widget" if fork else "acme/widget")
    )
    github = SimpleNamespace(
        event_name=event,
        repository="acme/widget",
        event=SimpleNamespace(pull_request=SimpleNamespace(merged=merged, head=head)),
    )
    code = job["if"].replace("&&", "and").replace("||", "or").replace("== true", "== True")
    return eval(code, {"github": github})


@every_workflow
def test_events(text):
    events = _load(text)["on"]
    assert events[TARGET] == {"types": ["closed"]}


@every_workflow
@pytest.mark.parametrize("name", MERGED_PR_JOBS)
@pytest.mark.parametrize("fork", [False, True])
def test_jobs_run_once_for_a_merged_pull_request(text, name, fork):
    job = _load(text)["jobs"][name]
    assert _runs(job, TARGET, merged=True, fork=fork)
    assert not _runs(job, TARGET, merged=False, fork=fork)
    assert not _runs(job, "pull_request", merged=True, fork=fork)
    assert not _runs(job, "workflow_run") and not _runs(job, "workflow_dispatch")


@every_workflow
def test_no_other_job_reacts_to_the_new_event(text):
    others = {k: v for k, v in _load(text)["jobs"].items() if k not in MERGED_PR_JOBS}
    for job in others.values():
        assert not any(_runs(job, TARGET, merged=True, fork=fork) for fork in (False, True))
        assert _runs(job, "pull_request") and not _runs(job, "pull_request", fork=True)
        assert _runs(job, "workflow_run") and _runs(job, "workflow_dispatch")


@every_workflow
def test_each_job_only_has_the_permissions_it_needs(text):
    data = _load(text)
    assert data["permissions"] == {}
    assert data["jobs"]["cleanup"]["permissions"] == {"issues": "write", "pull-requests": "read"}
    assert data["jobs"]["auto-close-parent"]["permissions"] == {
        "contents": "read",
        "issues": "write",
        "pull-requests": "read",
    }


def test_every_copy_has_the_same_jobs():
    copies = [
        [re.sub(r"autoloop@[\w.]+", "autoloop@x", json.dumps(_load(text)["jobs"][name]))]
        for name in MERGED_PR_JOBS
        for text in WORKFLOWS.values()
    ]
    assert copies[0] == copies[1] == copies[2]
    assert copies[3] == copies[4] == copies[5]


# --- No code or text of the pull request may run ---


def _unsafe_parts(text: str) -> list[str]:
    """Return what could run a pull request's code or text in a workflow on pull_request_target."""
    data = _load(text)
    if TARGET not in data["on"]:
        return []
    found = []
    for name, job in data["jobs"].items():
        for step in job.get("steps", []):
            options = step.get("with", {})
            script = f"{step.get('run', '')}\n{options.get('script', '')}"
            # Values belong in `env:`, where a shell or JavaScript doesn't read them as code.
            if "${{" in script:
                found.append(f"{name}: expression in a script")
            if re.search(r"\bpr checkout\b|\bgit (fetch|pull|checkout|switch)\b|\bpull/", script):
                found.append(f"{name}: gets code in a script")
            if step.get("uses", "").startswith("actions/checkout@"):
                if options.get("ref") != DEFAULT_BRANCH or "repository" in options:
                    found.append(f"{name}: checks out something else than the default branch")
    return found


@pytest.mark.parametrize(
    "path",
    [*(ROOT / ".github" / "workflows").glob("*.yml"), *(ROOT / "templates").glob("*.yml")],
    ids=lambda path: f"{path.parent.name}-{path.stem}",
)
def test_no_workflow_file_runs_code_of_a_pull_request(path):
    assert _unsafe_parts(path.read_text()) == []


def test_new_repos_never_run_code_of_a_pull_request():
    assert _unsafe_parts(WORKFLOW_TEMPLATE) == []


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (DEFAULT_BRANCH, "${{ github.event.pull_request.head.sha }}"),
        (f"          ref: {DEFAULT_BRANCH}\n", "          fetch-depth: 0\n"),
        (
            f"          ref: {DEFAULT_BRANCH}\n",
            f"          ref: {DEFAULT_BRANCH}\n          repository: someone/widget\n",
        ),
        ('"$PR_NUMBER"', '"${{ github.event.pull_request.title }}"'),
        ('"$PR_NUMBER"', '"${{ github.event.pull_request.body }}"'),
        ('"$PR_NUMBER"', '"${{ github.head_ref }}"'),
        ('"$PR_NUMBER"', '"$PR_NUMBER" && gh pr checkout "$PR_NUMBER"'),
        ("const labels = [", "const title = '${{ github.event.pull_request.title }}'; ["),
    ],
)
def test_the_safety_check_finds_each_mistake(before, after):
    changed = WORKFLOW_TEMPLATE.replace(before, after, 1)
    assert changed != WORKFLOW_TEMPLATE
    assert len(_unsafe_parts(changed)) == 1


# --- The label step ---

# Runs the script as actions/github-script does, with a fake GitHub.
HARNESS = """
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const removed = [];
const github = {
  graphql: async (query, variables) => {
    const asked = [variables.owner, variables.repo, variables.number].join(' ');
    if (!query.includes('closingIssuesReferences') || asked !== 'acme widget 5') {
      throw new Error('unexpected query');
    }
    return { repository: {
      nameWithOwner: 'Acme/widget',
      pullRequest: { closingIssuesReferences: { nodes: input.nodes } },
    } };
  },
  rest: { issues: { removeLabel: async (options) => {
    removed.push([options.owner, options.repo, options.issue_number, options.name]);
    const status = input.errors[options.name];
    if (status) throw Object.assign(new Error(`HTTP ${status}`), { status });
  } } },
};
const context = {
  repo: { owner: 'acme', repo: 'widget' },
  payload: { pull_request: { number: 5, body: input.body } },
};
const AsyncFunction = (async () => {}).constructor;
new AsyncFunction('github', 'context', input.script)(github, context).then(
  () => console.log(JSON.stringify(removed)),
  (error) => { console.error(error.message); process.exit(1); }
);
"""
LABELS = ["ready", "rejected", "needs-decomposition", "in-progress", "in-review", "needs-human"]
LABELS += ["p0", "p1", "p2"]


def _node(number: int, repo: str = "Acme/widget") -> dict:
    return {"number": number, "repository": {"nameWithOwner": repo}}


def _run_label_step(nodes: list[dict], body: str = "", errors: dict | None = None):
    script = _load(WORKFLOW_TEMPLATE)["jobs"]["cleanup"]["steps"][0]["with"]["script"]
    data = {"script": script, "nodes": nodes, "body": body, "errors": errors or {}}
    return subprocess.run(
        ["node", "-e", HARNESS], input=json.dumps(data), capture_output=True, text=True
    )


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


@needs_node
@pytest.mark.parametrize("body", ["Closes #12", "Fixes #12", "closes #12", "Resolves #12", ""])
def test_labels_are_removed_whatever_the_wording(body):
    result = _run_label_step([_node(12)], body)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [["acme", "widget", 12, name] for name in LABELS]


@needs_node
def test_every_linked_issue_of_this_repo_is_cleaned():
    result = _run_label_step([_node(12), _node(13, "acme/other"), _node(14)], "Closes #99")
    assert {call[2] for call in json.loads(result.stdout)} == {12, 14}


@needs_node
def test_missing_label_is_ignored():
    result = _run_label_step([_node(12)], errors={"ready": 404, "p2": 404})
    assert result.returncode == 0, result.stderr
    assert len(json.loads(result.stdout)) == len(LABELS)


@needs_node
@pytest.mark.parametrize("status", [403, 500])
def test_any_other_error_fails_the_job(status):
    result = _run_label_step([_node(12)], errors={"p1": status})
    assert result.returncode == 1
    assert f"HTTP {status}" in result.stderr


# --- autoloop upgrade ---


def _pinned(text: str) -> str:
    """The workflow as `autoloop upgrade` leaves it if every install line is pinned."""
    return re.sub(r"autoloop@(main|v[\d.]+)\b", f"autoloop@v{VERSION}", text)


def test_v0_30_2_becomes_the_current_template():
    assert merged_pr_jobs(FakeState(OLD)) == MergedPRJobs()
    after = move_merged_pr_jobs(OLD)
    assert after == WORKFLOW_TEMPLATE
    assert merged_pr_jobs(FakeState(after)) is None
    assert move_merged_pr_jobs(after) == after


def test_v0_21_0_gets_the_fork_condition_from_the_other_step():
    text = RELEASED["v0.21.0"]
    assert merged_pr_jobs(FakeState(text)) == MergedPRJobs()
    after = move_merged_pr_jobs(add_fork_condition(text))
    assert _load(after) == _load(WORKFLOW_TEMPLATE)


def test_review_queue_stays_off_the_event_if_the_fork_step_is_skipped():
    after = move_merged_pr_jobs(RELEASED["v0.21.0"])
    condition = _load(after)["jobs"]["review-queue"]["if"]
    assert condition == NOT_ON_TARGET.removeprefix("if: ")
    assert merged_pr_jobs(FakeState(after)) is None


def test_v0_1_0_becomes_the_template_file():
    text = RELEASED["v0.1.0"]
    assert merged_pr_jobs(FakeState(text)) == MergedPRJobs()
    after = move_merged_pr_jobs(text)
    assert "autoloop@v0.1.0" in after
    assert _pinned(after) == _pinned(WORKFLOWS["template"])
    assert merged_pr_jobs(FakeState(after)) is None


def test_windows_line_endings_are_kept():
    after = move_merged_pr_jobs(OLD.replace("\n", "\r\n"))
    assert after == WORKFLOW_TEMPLATE.replace("\n", "\r\n")


def test_other_triggers_and_comments_are_kept():
    run = '  workflow_run:\n    workflows: ["Tests"]  # ours\n    types: [completed]\n'
    text = OLD.replace("  workflow_dispatch:\n", f"{run}  workflow_dispatch:\n")
    text = text.replace("  review-queue:\n", "  # Our queue\n  review-queue:\n")
    after = move_merged_pr_jobs(text)
    assert run in after and "\n\n  # Our queue\n  review-queue:\n" in after
    assert _unsafe_parts(after) == []


def test_a_job_of_the_repo_blocks_the_move_until_it_is_kept_off_the_event():
    job = "\n  deploy:\n{}    runs-on: ubuntu-latest\n    steps:\n      - run: make deploy\n"
    message = merged_pr_jobs(FakeState(OLD + job.format("")))
    assert isinstance(message, Message)
    assert "has a `deploy` job that could also run on `pull_request_target`" in message.text
    assert f"Add `{NOT_ON_TARGET}` to every other job" in message.text

    # A comment is not a condition.
    commented = OLD + job.format("    if: always()\n    # not on pull_request_target\n")
    assert isinstance(merged_pr_jobs(FakeState(commented)), Message)

    text = OLD + job.format(f"    {NOT_ON_TARGET}\n")
    assert merged_pr_jobs(FakeState(text)) == MergedPRJobs()
    after = move_merged_pr_jobs(text)
    assert merged_pr_jobs(FakeState(after)) is None
    # That job has no permissions of its own, so the ones at the top stay.
    assert _load(after)["permissions"] == _load(OLD)["permissions"]


@pytest.mark.parametrize(
    ("before", "after", "reason"),
    [
        ("'p0', 'p1', 'p2'", "'p0', 'p1', 'p2', 'mine'", "`cleanup` job that was edited"),
        ('python-version: "3.13"', 'python-version: "3.14"', "`auto-close-parent` job that was"),
        ("  cleanup:\n", "  labels:\n", "has a `labels` job that could also run on"),
        ("github.event_name != 'pull_request' ||", "always() ||", "has a `review-queue` job that"),
        ("      - converted_to_draft\n", "    branches: [main]\n", "has a `pull_request` trigger"),
        ("      - closed\n", "", "has a `pull_request` trigger"),
        ("  pull_request:\n", "  pull_request_review:\n", "has a `pull_request` trigger"),
        ("\non:\n", "\ntrue:\n", "has no `on:` section"),
        ("  workflow_dispatch:\n", f"  {TARGET}:\n", "but not when a pull request is closed"),
        ("jobs:\n", "jobs: &jobs\n", "has no `jobs:` section"),
    ],
)
def test_edited_workflow_needs_a_person(before, after, reason):
    text = OLD.replace(before, after, 1)
    assert text != OLD
    message = merged_pr_jobs(FakeState(text))
    assert isinstance(message, Message)
    assert reason in message.text
    pasted = _load(message.paste)
    template = _load(WORKFLOW_TEMPLATE)
    assert pasted["on"] == {TARGET: {"types": ["closed"]}}
    assert pasted["jobs"] == {name: template["jobs"][name] for name in MERGED_PR_JOBS}
    with pytest.raises(ValueError):
        move_merged_pr_jobs(text)


def test_following_the_advice_settles_it():
    text = OLD.replace("'p2'", "'p2', 'mine'")
    paste = merged_pr_jobs(FakeState(text)).paste
    trigger = paste.partition("on:\n")[2].partition("\n\njobs:")[0]
    jobs = paste.partition("jobs:\n")[2]
    start, end = text.index("  cleanup:\n"), text.index("\n  review-queue:\n")
    done = f"{text[:start]}{jobs}\n{text[end:]}".replace("on:\n", f"on:\n{trigger}\n", 1)
    # The review-queue job is still the old one, and that is all that is left to do.
    assert merged_pr_jobs(FakeState(done)) == MergedPRJobs()
    done = move_merged_pr_jobs(done)
    assert handles_merged_prs(done)
    assert f"    {FORK_CONDITION}\n" in done


def test_paste_is_pinned_like_the_file():
    assert "autoloop@main" in merged_pr_jobs_paste(OLD, VERSION)
    assert f"autoloop@v{VERSION}" in merged_pr_jobs_paste(RELEASED["v0.1.0"], VERSION)


def test_workflow_without_these_jobs_needs_nothing():
    assert merged_pr_jobs(FakeState(None)) is None
    text = "on: push\njobs:\n  a:\n    # no auto-close-parent here\n    runs-on: x\n"
    assert not runs_merged_pr_jobs(text)
    assert merged_pr_jobs(FakeState(text)) is None


def test_review_queue_paste_leaves_the_event_out():
    """The old jobs in the file would run on both events."""
    assert TARGET not in _load(review_queue_paste("", VERSION))["on"]


@pytest.mark.parametrize("version", RELEASED)
def test_upgrade_of_a_released_workflow(repo, commands, monkeypatch, capsys, version):
    """One run brings it up to date, and the next one has nothing to change."""
    _publish(repo, UP_TO_DATE, workflow=RELEASED[version])
    assert _run_cli(monkeypatch, "--yes") == 0
    assert f"    {MergedPRJobs().summary[0]}\n" in capsys.readouterr().out
    after = _committed(repo, WORKFLOW_PATH)
    current = WORKFLOWS["template"] if version == "v0.1.0" else WORKFLOW_TEMPLATE
    jobs = _load(_pinned(after))["jobs"]
    assert (_load(after)["on"], jobs) == (_load(current)["on"], _load(_pinned(current))["jobs"])
    assert _unsafe_parts(after) == []

    state = FakeState(after)
    assert [fork_condition(state), merged_pr_jobs(state), workflow_pins(state)] == [None, None, []]


def test_edited_workflow_is_not_changed(repo, commands, monkeypatch, capsys):
    _publish(repo, UP_TO_DATE, workflow=OLD.replace("'p2'", "'p2', 'mine'"))
    assert _run_cli(monkeypatch, "--yes") == 0
    out = capsys.readouterr().out
    assert "Will change" not in out
    assert "`cleanup` job that was edited" in out.partition("Needs a person:")[2]
    commands.assert_nothing_published()


def test_step_can_be_skipped(repo, commands, monkeypatch, capsys):
    toml = f'{TOML}[upgrade]\nskip = ["merged-pr-jobs"]\n'
    _publish(repo, UP_TO_DATE, toml, workflow=OLD)
    assert _run_cli(monkeypatch, "--dry-run") == 0
    assert "Nothing to do." in capsys.readouterr().out

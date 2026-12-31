"""The jobs that run after a merge (#730, #786)."""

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

from autoloop import upgrade
from autoloop.init import WORKFLOW_TEMPLATE
from autoloop.upgrade import (
    Message,
    fork_condition,
    merged_pr_jobs,
    review_queue_job,
    workflow_pins,
)
from autoloop.upgrade_workflow import (
    MERGED_PR_JOBS,
    NOT_ON_TARGET,
    WORKFLOW_PATH,
    MergedPRJobs,
    add_fork_condition,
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
# What `autoloop init` of earlier releases wrote, and what `autoloop upgrade` of v0.32.0 made of it.
# v0.32.0 writes the same new file as v0.31.0, and turns the one of v0.30.2 into that, too.
RELEASED = {path.stem: path.read_text() for path in (ROOT / "tests/data/workflows").glob("*.yml")}
OLD = RELEASED["v0.31.0"]
# `autoloop upgrade` doesn't add the permission that the review-queue job got after v0.33.0.
ACTIONS_LINE = re.search(r"      actions: read.*\n", WORKFLOW_TEMPLATE)[0]
WITHOUT_ACTIONS = WORKFLOW_TEMPLATE.replace(ACTIONS_LINE, "")
ON_TARGET = ["v0.31.0", "v0.1.0-upgraded-by-v0.32.0", "v0.21.0-upgraded-by-v0.32.0"]
BEFORE = ["v0.1.0", "v0.21.0", "v0.30.2"]
TARGET = "pull_request_target"
DEFAULT_BRANCH = "${{ github.event.repository.default_branch }}"

every_workflow = pytest.mark.parametrize("text", WORKFLOWS.values(), ids=WORKFLOWS)


def _load(text: str) -> dict:
    """Parse a workflow. YAML 1.1 reads its `on` key as true, so that is renamed."""
    data = yaml.safe_load(text)
    data["on"] = data.pop(True)
    return data


# --- What starts the jobs ---


def _runs(
    job: dict, event: str, action: str = "", *, merged: bool = False, fork: bool = False
) -> bool:
    """Evaluate the job's `if:` the way GitHub does for one event."""
    head = SimpleNamespace(
        repo=SimpleNamespace(full_name="someone/widget" if fork else "acme/widget")
    )
    github = SimpleNamespace(
        event_name=event,
        repository="acme/widget",
        event=SimpleNamespace(
            action=action, pull_request=SimpleNamespace(merged=merged, head=head)
        ),
    )
    code = job["if"].replace("&&", "and").replace("||", "or").replace("== true", "== True")
    return eval(code, {"github": github})


@every_workflow
def test_events(text):
    assert TARGET not in text
    assert "closed" in _load(text)["on"]["pull_request"]["types"]


@every_workflow
def test_no_braces_are_doubled(text):
    assert "{{{" not in text and "}}}" not in text


def test_no_workflow_of_this_repo_uses_the_blocked_event():
    for path in (ROOT / ".github" / "workflows").glob("*.yml"):
        assert TARGET not in _load(path.read_text())["on"], path.name


@every_workflow
@pytest.mark.parametrize("name", MERGED_PR_JOBS)
def test_jobs_run_once_for_a_merged_pull_request(text, name):
    job = _load(text)["jobs"][name]
    assert _runs(job, "pull_request", "closed", merged=True)
    assert not _runs(job, "pull_request", "closed", merged=False)
    # Somebody edits the description after the merge.
    assert not _runs(job, "pull_request", "edited", merged=True)
    assert not _runs(job, "workflow_run", "completed") and not _runs(job, "workflow_dispatch")


@every_workflow
@pytest.mark.parametrize("name", MERGED_PR_JOBS)
@pytest.mark.parametrize("merged", [False, True])
def test_jobs_are_skipped_for_a_fork(text, name, merged):
    job = _load(text)["jobs"][name]
    assert not _runs(job, "pull_request", "closed", merged=merged, fork=True)


@every_workflow
def test_review_queue_runs_on_every_event_but_not_for_forks(text):
    if job := _load(text)["jobs"].get("review-queue"):
        for action in ("opened", "synchronize", "closed"):
            assert _runs(job, "pull_request", action)
            assert not _runs(job, "pull_request", action, fork=True)
        assert _runs(job, "workflow_run", "completed") and _runs(job, "workflow_dispatch")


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


def test_only_the_review_queue_job_may_read_jobs():
    for text in WORKFLOWS.values():
        jobs = _load(text)["jobs"]
        may = [name for name, job in jobs.items() if "actions" in job["permissions"]]
        assert may == (["review-queue"] if "review-queue" in jobs else [])
        assert all(jobs[name]["permissions"]["actions"] == "read" for name in may)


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
    """Return what could run a pull request's code or text in the cleanup workflow."""
    found = []
    for name, job in _load(text)["jobs"].items():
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


@every_workflow
def test_no_job_runs_code_of_a_pull_request(text):
    assert _unsafe_parts(text) == []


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


def test_v0_31_0_becomes_the_current_template():
    assert merged_pr_jobs(FakeState(OLD)) == MergedPRJobs()
    after = move_merged_pr_jobs(OLD)
    assert after == WITHOUT_ACTIONS
    assert merged_pr_jobs(FakeState(after)) is None
    assert move_merged_pr_jobs(after) == after


def test_upgraded_v0_21_0_becomes_the_current_template():
    after = move_merged_pr_jobs(RELEASED["v0.21.0-upgraded-by-v0.32.0"])
    # That upgrade added the condition without the comment.
    comment = "    # Skip pull requests from forks: their token is read-only, so the refresh"
    template = re.sub(rf"{comment}.*\n", "", WITHOUT_ACTIONS)
    assert after == template != WITHOUT_ACTIONS


def test_upgraded_v0_1_0_becomes_the_template_file():
    """That workflow had only pull_request_target, so it gets pull_request instead."""
    after = move_merged_pr_jobs(RELEASED["v0.1.0-upgraded-by-v0.32.0"])
    # The template has the pin of the newest release. This step keeps the installed version.
    assert after == re.sub(r"autoloop@v[\d.]+", "autoloop@v0.32.0", WORKFLOWS["template"])


@pytest.mark.parametrize("ref", ["v0.31.0", "v0.32.0", "my-branch"])
def test_the_installed_version_is_kept(ref):
    after = move_merged_pr_jobs(OLD.replace("autoloop@main", f"autoloop@{ref}"))
    assert after == WITHOUT_ACTIONS.replace("autoloop@main", f"autoloop@{ref}")


def test_workflow_without_the_permission_needs_nothing():
    """What `autoloop init` of v0.33.0 wrote is still recognized."""
    state = FakeState(WITHOUT_ACTIONS)
    assert WITHOUT_ACTIONS != WORKFLOW_TEMPLATE
    assert [step(state) for step in (merged_pr_jobs, fork_condition, review_queue_job)] == [
        None
    ] * 3
    assert move_merged_pr_jobs(WITHOUT_ACTIONS) == WITHOUT_ACTIONS


@pytest.mark.parametrize("version", BEFORE)
def test_workflow_from_before_v0_31_0_needs_nothing(version):
    assert merged_pr_jobs(FakeState(RELEASED[version])) is None
    assert move_merged_pr_jobs(RELEASED[version]) == RELEASED[version]


def test_condition_from_the_upgrade_without_the_fork_step_is_removed():
    """v0.32.0 added it to a workflow like v0.21.0's if `fork-condition` was turned off."""
    new = f"  review-queue:\n    {NOT_ON_TARGET}\n"
    text = re.sub(r"  review-queue:\n.*\n    if: .*\n", new, OLD)
    assert new in text
    after = move_merged_pr_jobs(text)
    assert TARGET not in after
    assert "if" not in _load(after)["jobs"]["review-queue"]
    assert merged_pr_jobs(FakeState(after)) is None


def test_jobs_are_moved_if_somebody_removed_the_trigger():
    """Without it, they would never run."""
    trigger = OLD[OLD.index(f"  {TARGET}:\n") : OLD.index("  # Refresh the review queue when")]
    assert move_merged_pr_jobs(OLD.replace(trigger, "")) == WITHOUT_ACTIONS


def test_windows_line_endings_are_kept():
    after = move_merged_pr_jobs(OLD.replace("\n", "\r\n"))
    assert after == WITHOUT_ACTIONS.replace("\n", "\r\n")


def test_other_triggers_and_comments_are_kept():
    def edited(text: str) -> str:
        run = '  workflow_run:\n    workflows: ["Tests"]  # ours\n    types: [completed]\n'
        text = text.replace("  workflow_dispatch:\n", f"{run}  workflow_dispatch:\n")
        return text.replace("  review-queue:\n", "  # Our queue\n  review-queue:\n")

    assert move_merged_pr_jobs(edited(OLD)) == edited(WITHOUT_ACTIONS)


DEPLOY = "\n  deploy:\n{}    runs-on: ubuntu-latest\n    steps:\n      - run: make deploy\n"


@pytest.mark.parametrize(
    "condition",
    [
        "",
        f"    if: github.event_name == '{TARGET}'\n",
        f"    if: github.event_name != '{TARGET}' || always()\n",
        f"    if: always() && !(github.actor == 'me' && github.event_name != '{TARGET}')\n",
        f"    if: always()\n    # github.event_name != '{TARGET}'\n",
    ],
)
def test_own_job_that_may_need_the_event_blocks_the_change(condition):
    text = OLD + DEPLOY.format(condition)
    message = merged_pr_jobs(FakeState(text))
    assert isinstance(message, Message)
    assert "has a `deploy` job that could also run on `pull_request_target`" in message.text
    assert "belongs in another workflow file" in message.text
    with pytest.raises(ValueError):
        move_merged_pr_jobs(text)


@pytest.mark.parametrize(
    "condition",
    [
        f"    {NOT_ON_TARGET}\n",
        f"    if: github.event_name != '{TARGET}' && (always() || failure())  # ours\n",
        f"    if: >-\n      github.event.pull_request.merged &&\n"
        f"      github.event_name != '{TARGET}'\n",
    ],
)
def test_own_job_that_is_off_the_event_stays_as_it_is(condition):
    """The advice for v0.31.0 was to add that condition."""
    job = DEPLOY.format(condition)
    assert merged_pr_jobs(FakeState(OLD + job)) == MergedPRJobs()
    after = move_merged_pr_jobs(OLD + job)
    assert after == WITHOUT_ACTIONS + job
    assert merged_pr_jobs(FakeState(after)) is None


def test_own_trigger_in_an_older_workflow_is_left_alone():
    """The jobs of v0.30.2 don't need the event, so there is nothing to do."""
    text = RELEASED["v0.30.2"].replace("on:\n", f"on:\n  {TARGET}:\n    types: [labeled]\n", 1)
    text += DEPLOY.format(f"    if: github.event_name == '{TARGET}'\n")
    assert merged_pr_jobs(FakeState(text)) is None


@pytest.mark.parametrize(
    ("before", "after", "reason"),
    [
        ("'p0', 'p1', 'p2'", "'p0', 'p1', 'p2', 'mine'", "`cleanup` job that was edited"),
        ('python-version: "3.13"', 'python-version: "3.14"', "`auto-close-parent` job that was"),
        ("merged == true", "merged", "`cleanup` job that was edited"),
        ("  cleanup:\n", "  labels:\n", "has a `labels` job that could also run on"),
        ("&& (github.event_name", "|| (github.event_name", "has a `review-queue` job that could"),
        ("      - converted_to_draft\n", "    branches: [main]\n", "has a `pull_request` trigger"),
        ("      - closed\n", "", "has a `pull_request` trigger"),
        ("    types: [closed]\n", "    types: [closed, labeled]\n", f"has a `{TARGET}` trigger"),
        ("\non:\n", "\ntrue:\n", "has no `on:` section"),
        ("jobs:\n", "jobs: &jobs\n", "has no `jobs:` section"),
    ],
)
def test_edited_workflow_needs_a_person(before, after, reason):
    text = OLD.replace(before, after, 1)
    assert text != OLD
    message = merged_pr_jobs(FakeState(text))
    assert isinstance(message, Message)
    assert reason in message.text
    assert f"Remove the `{TARGET}` trigger" in message.text
    pasted = _load(message.paste)
    template = _load(WITHOUT_ACTIONS)
    assert pasted["on"] == {"pull_request": {"types": ["closed"]}}
    assert pasted["jobs"] == {name: template["jobs"][name] for name in MERGED_PR_JOBS}
    with pytest.raises(ValueError):
        move_merged_pr_jobs(text)


@pytest.mark.parametrize("events", [f"[pull_request, {TARGET}]", f"\n  - {TARGET}", TARGET])
def test_events_in_another_layout_need_a_person(events):
    text = re.sub(r"\non:\n.*?\n\n", f"\non: {events}\n\n", OLD, count=1, flags=re.DOTALL)
    message = merged_pr_jobs(FakeState(text))
    assert "has no `on:` section that autoloop recognises" in message.text


def test_following_the_advice_settles_it():
    text = OLD.replace("'p2'", "'p2', 'mine'")
    jobs = merged_pr_jobs(FakeState(text)).paste.partition("jobs:\n")[2]
    start, end = text.index("  cleanup:\n"), text.index("\n  review-queue:\n")
    done = f"{text[:start]}{jobs}\n{text[end:]}"
    # The trigger and the condition of review-queue are left, which autoloop can do itself.
    assert merged_pr_jobs(FakeState(done)) == MergedPRJobs()
    assert move_merged_pr_jobs(done) == WITHOUT_ACTIONS


def test_paste_is_pinned_like_the_file():
    assert "autoloop@main" in merged_pr_jobs_paste(OLD, VERSION)
    assert f"autoloop@v{VERSION}" in merged_pr_jobs_paste(RELEASED["v0.1.0"], VERSION)


def test_workflow_without_these_jobs_needs_nothing():
    assert merged_pr_jobs(FakeState(None)) is None
    text = "on: push\njobs:\n  a:\n    # no auto-close-parent here\n    runs-on: x\n"
    assert not runs_merged_pr_jobs(text)
    assert merged_pr_jobs(FakeState(text)) is None


def test_review_queue_paste_leaves_the_event_out():
    assert TARGET not in review_queue_paste("", VERSION)


@pytest.mark.parametrize("version", ON_TARGET)
def test_upgrade_of_a_workflow_on_the_blocked_event(repo, commands, monkeypatch, capsys, version):
    """One run brings it up to date, and the next one has nothing to change."""
    monkeypatch.setattr(upgrade, "__version__", "0.33.0")
    monkeypatch.setattr(upgrade, "_release_exists", lambda repo_dir, version: True)
    _publish(repo, UP_TO_DATE, workflow=RELEASED[version])
    assert _run_cli(monkeypatch, "--yes") == 0
    assert f"    {MergedPRJobs().summary[0]}\n" in capsys.readouterr().out
    after = _committed(repo, WORKFLOW_PATH)
    current = WORKFLOWS["template"] if "v0.1.0" in version else WITHOUT_ACTIONS
    assert _load(after) == _load(re.sub(r"autoloop@v[\d.]+", "autoloop@v0.33.0", current))
    assert TARGET not in after

    state = FakeState(after)
    assert [fork_condition(state), merged_pr_jobs(state), workflow_pins(state)] == [None, None, []]


@pytest.mark.parametrize("version", BEFORE)
def test_upgrade_of_an_older_workflow(repo, commands, monkeypatch, capsys, version):
    """It keeps its jobs and never gets the blocked event."""
    _publish(repo, UP_TO_DATE, workflow=RELEASED[version])
    assert _run_cli(monkeypatch, "--yes") == 0
    out = capsys.readouterr().out
    assert TARGET not in out
    if "Will change" in out:
        before, after = _load(RELEASED[version]), _load(_committed(repo, WORKFLOW_PATH))
        assert TARGET not in after["on"] and after["on"] == before["on"]
        for name in MERGED_PR_JOBS:
            old = json.loads(_pinned(json.dumps(before["jobs"][name])))
            assert json.loads(_pinned(json.dumps(after["jobs"][name]))) == old
            assert _runs(after["jobs"][name], "pull_request", "closed", merged=True)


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

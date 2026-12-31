"""Tests for the workflow steps of `autoloop upgrade`."""

# `commands` and `repo` are fixtures, which ruff takes for unused and redefined names.
# ruff: noqa: F401, F811

from __future__ import annotations

import difflib
import json
from pathlib import Path

import pytest
import yaml

from autoloop import upgrade
from autoloop.init import DENY_LIST, WORKFLOW_TEMPLATE
from autoloop.upgrade import (
    GIT_RM_RULE,
    SETTINGS_PATH,
    Message,
    fork_condition,
    review_queue_job,
    workflow_pins,
)
from autoloop.upgrade_workflow import (
    FORK_CONDITION,
    WORKFLOW_PATH,
    ForkCondition,
    NewPins,
    add_fork_condition,
    find_job,
    old_pins,
    parse_version,
    raise_pins,
    review_queue_paste,
)
from tests.test_upgrade import (
    BRANCH,
    PR_URL,
    TOML,
    _assert_checkout_unchanged,
    _committed,
    _dirty_checkout,
    _git,
    _publish,
    _run_cli,
    _settings,
    commands,
    repo,
)

VERSION = "0.27.0"
INSTALL = "pip install git+https://github.com/Sanctum-Origo-Systems/autoloop"
UP_TO_DATE = _settings([GIT_RM_RULE])
CONDITION_LINE = f"    {FORK_CONDITION}\n"

# A workflow with a job of its own, old pins, and comments that must survive.
OLD = f"""\
name: Autoloop Cleanup
on:
  pull_request:
    types: [closed]

jobs:
  # Résumé — nicht ändern
  my-own-job:
    if: github.event_name == 'push'
    runs-on: ubuntu-latest
    steps:
      - run: |
          echo "jobs:"
          echo "review: # not a comment"
      # was {INSTALL}@v0.0.9
      - run: {INSTALL}@v0.1.0  # keep me

  review-queue:
    runs-on: ubuntu-latest
    needs:
    - my-own-job
    steps:
      - name: Install
        run: {INSTALL}@v0.21.0
      - run: autoloop review-queue
"""


class FakeState:
    """A RepoState whose cleanup workflow has the given content."""

    def __init__(self, workflow: str | None):
        self.workflow = workflow
        self.cfg = upgrade.AutoLoopConfig(repo="acme-corp/widget")

    def read(self, path: str) -> bytes | None:
        assert path == WORKFLOW_PATH
        return None if self.workflow is None else self.workflow.encode()


@pytest.fixture(autouse=True)
def releases(monkeypatch) -> list[str]:
    """Install version 0.27.0 and return the list of released versions; no test asks GitHub."""
    released = [VERSION]
    monkeypatch.setattr(upgrade, "__version__", VERSION)
    monkeypatch.setattr(upgrade, "_release_exists", lambda repo_dir, version: version in released)
    return released


def _diff(before: str, after: str) -> list[str]:
    """Return the removed and added lines."""
    lines = difflib.ndiff(before.splitlines(keepends=True), after.splitlines(keepends=True))
    return [line for line in lines if line[0] in "+-"]


# --- Reading jobs ---


def test_find_job():
    job = find_job(OLD, "my-own-job")
    lines = OLD.split("\n")
    assert lines[job.start] == "  my-own-job:"
    assert job.condition == "    if: github.event_name == 'push'"
    assert find_job(OLD, "review-queue").condition is None
    assert find_job(OLD, "review") is None
    assert find_job(OLD, "steps") is None


def test_find_job_reads_a_condition_on_several_lines():
    text = "jobs:\n  a:\n    if: >-\n      x &&\n      y\n    runs-on: z\n"
    assert find_job(text, "a").condition == "    if: >-\n      x &&\n      y"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "name: x\n",
        "jobs: {review-queue: {runs-on: x}}\n",
        "jobs:\n",
        "jobs:\n\treview-queue:\n\t\truns-on: x\n",
        "jobs:\n  a:\n    runs-on: x\njobs:\n  b:\n    runs-on: x\n",
        "jobs:\n  review-queue: {runs-on: x}\n",
        "jobs:\n  review-queue:\n",
        "jobs:\n  review-queue:\n    <<: *base\n    runs-on: x\n",
        "jobs:\n    a:\n      runs-on: x\n  review-queue:\n    runs-on: x\n",
    ],
)
def test_find_job_refuses_other_layouts(text):
    with pytest.raises(ValueError):
        find_job(text, "review-queue")


# --- fork-condition ---


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_fork_condition_adds_one_line(newline):
    text = OLD.replace("\n", newline)
    assert fork_condition(FakeState(text)) == ForkCondition()

    after = add_fork_condition(text)

    assert _diff(text, after) == [f"+ {CONDITION_LINE}".replace("\n", newline)]
    jobs = yaml.safe_load(after)["jobs"]
    assert jobs["review-queue"]["if"] == FORK_CONDITION.removeprefix("if: ")
    assert jobs["my-own-job"] == yaml.safe_load(text)["jobs"]["my-own-job"]
    assert fork_condition(FakeState(after)) is None


@pytest.mark.parametrize(
    "condition",
    [
        FORK_CONDITION,
        "if: github.event.pull_request.head.repo.fork == false",
        "if: >-\n      github.event_name != 'pull_request' ||\n"
        "      github.event.pull_request.head.repo.full_name == github.repository",
    ],
)
def test_job_that_handles_forks_needs_nothing(condition):
    text = OLD.replace("  review-queue:\n", f"  review-queue:\n    {condition}\n")
    assert fork_condition(FakeState(text)) is None


def test_workflow_from_init_needs_nothing():
    state = FakeState(WORKFLOW_TEMPLATE)
    assert [fork_condition(state), workflow_pins(state), review_queue_job(state)] == [
        None,
        [],
        None,
    ]


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (
            OLD.replace("  review-queue:\n", "  review-queue:\n    if: github.actor != 'me'\n"),
            "has its own `if:`",
        ),
        (OLD.replace("  review-queue:\n", "  refresh:\n"), "in a job with another name"),
        ("jobs: {review-queue: {runs-on: x}}\n", "has no `jobs:` section"),
        ("jobs:\n  review-queue: {runs-on: x}\n", "in a layout that autoloop doesn't recognise"),
    ],
)
def test_fork_condition_by_hand(text, reason):
    message = fork_condition(FakeState(text))
    assert isinstance(message, Message)
    assert reason in message.text
    assert message.paste == FORK_CONDITION
    with pytest.raises(ValueError):
        add_fork_condition(text)
    # The job is there, so there is only one message about it.
    assert review_queue_job(FakeState(text)) is None


# --- workflow-pins ---


def test_old_pins_are_raised():
    [change] = workflow_pins(FakeState(OLD))
    assert [change] == workflow_pins(FakeState(OLD))
    assert change == NewPins(("v0.1.0", "v0.21.0"), (0, 27, 0))
    assert change.summary == ("pin v0.1.0, v0.21.0 -> v0.27.0 (2 places)",)

    after = raise_pins(OLD, (0, 27, 0))

    assert [line for line in _diff(OLD, after)] == [
        f"-       - run: {INSTALL}@v0.1.0  # keep me\n",
        f"+       - run: {INSTALL}@v0.27.0  # keep me\n",
        f"-         run: {INSTALL}@v0.21.0\n",
        f"+         run: {INSTALL}@v0.27.0\n",
    ]
    assert workflow_pins(FakeState(after)) == []


def test_pin_summary_counts_places():
    assert NewPins(("v0.1.0",), (1, 0, 0)).summary == ("pin v0.1.0 -> v1.0.0 (1 place)",)
    twice = NewPins(("v0.1.0", "v0.1.0"), (1, 0, 0))
    assert twice.summary == ("pin v0.1.0 -> v1.0.0 (2 places)",)


@pytest.mark.parametrize(
    "target",
    [
        f"{INSTALL}@main",
        f"{INSTALL}@my-branch",
        f"{INSTALL}@3b18e512dba79e4c8300dd08aeb37f8e728b8dad",
        f"{INSTALL}@v0.27.0",
        f"{INSTALL}@v0.100.0",
        f"{INSTALL}@v0.21.0-fork",
        f"{INSTALL}@v0.21",
        INSTALL,
        "pip install git+https://github.com/acme-corp/autoloop@v0.21.0",
        "echo autoloop@v0.21.0",
        f"true # {INSTALL}@v0.21.0",
    ],
)
def test_other_pins_are_left_alone(target):
    text = f"jobs:\n  a:\n    steps:\n      - run: {target}\n"
    assert workflow_pins(FakeState(text)) == []
    assert raise_pins(text, (0, 27, 0)) == text


@pytest.mark.parametrize(
    "target",
    [
        '"autoloop[mcp] @ git+https://github.com/Sanctum-Origo-Systems/autoloop.git@{}"',
        "git+ssh://git@github.com/sanctum-origo-systems/autoloop@{}#egg=autoloop",
    ],
)
def test_other_ways_to_write_an_install_are_recognised(target):
    text = f"run: uv tool install {target}\r\n"
    assert old_pins(text.format("v0.9.10"), (0, 27, 0)) == ["v0.9.10"]
    assert raise_pins(text.format("v0.9.10"), (0, 27, 0)) == text.format("v0.27.0")


def test_pins_stay_when_the_installed_version_has_no_release(releases, monkeypatch):
    releases.clear()
    assert workflow_pins(FakeState(OLD)) == []
    monkeypatch.setattr(upgrade, "__version__", "0.28.0.dev1")
    releases.append("0.28.0.dev1")
    assert workflow_pins(FakeState(OLD)) == []


@pytest.mark.parametrize(
    ("output", "expected"), [(b"abc\trefs/tags/v0.27.0\n", True), (b"", False)]
)
def test_release_exists(monkeypatch, tmp_path, output, expected):
    monkeypatch.undo()
    calls = []

    def git(repo_dir, *args):
        calls.append(args)
        return output

    monkeypatch.setattr(upgrade, "_git", git)
    assert upgrade._release_exists(tmp_path, VERSION) is expected
    url = "https://github.com/Sanctum-Origo-Systems/autoloop.git"
    assert calls == [("ls-remote", "--tags", url, "refs/tags/v0.27.0")]


@pytest.mark.parametrize(
    "target",
    [
        "https://github.com/Sanctum-Origo-Systems/autoloop/archive/refs/tags/v0.9.0.tar.gz",
        '"https://github.com/Sanctum-Origo-Systems/autoloop/archive/v0.9.0.zip"',
        "https://github.com/Sanctum-Origo-Systems/autoloop@v0.9.0",
    ],
)
def test_old_version_in_another_form_gives_the_install_target(target):
    text = f"jobs:\n  a:\n    steps:\n      - run: pip install {target}\n"
    [message] = workflow_pins(FakeState(text))
    assert isinstance(message, Message)
    assert message.paste == "git+https://github.com/Sanctum-Origo-Systems/autoloop@v0.27.0"
    assert raise_pins(text, (0, 27, 0)) == text
    # Next to a pin that can be raised, both are reported.
    both = workflow_pins(FakeState(f"{text}      - run: {INSTALL}@v0.9.0\n"))
    assert both == [NewPins(("v0.9.0",), (0, 27, 0)), message]
    for newer in ("0.27.0", "0.100.0"):
        assert workflow_pins(FakeState(text.replace("0.9.0", newer))) == []


def test_changes_are_applied_to_the_file_as_it_is_now(tmp_path):
    """The two workflow steps edit the same file, and a person may have edited it too."""
    file = tmp_path / WORKFLOW_PATH
    file.parent.mkdir(parents=True)
    [pins] = workflow_pins(FakeState(OLD))
    file.write_text(OLD.replace("ubuntu-latest", "edited-later"))
    for change in (pins, fork_condition(FakeState(OLD))):
        change.apply(tmp_path)
    after = file.read_text()
    assert after.count("edited-later") == 2
    assert after.count("@v0.27.0") == 2
    assert after.count(CONDITION_LINE) == 1


def test_condition_on_a_step_is_not_one_on_the_job():
    text = OLD.replace("      - name: Install\n", "      - name: Install\n        if: always()\n")
    assert fork_condition(FakeState(text)) == ForkCondition()
    assert _diff(text, add_fork_condition(text)) == [f"+ {CONDITION_LINE}"]


def test_parse_version():
    assert parse_version("0.26.0") == (0, 26, 0)
    for other in ("0.26", "v0.26.0", "0.26.0.dev1", "0.26.0rc1", ""):
        assert parse_version(other) is None


# --- review-queue-job ---


@pytest.mark.parametrize(("pin", "expected"), [("@v0.21.0", "@v0.27.0"), ("@main", "@main")])
def test_missing_job_gives_the_job_to_paste(pin, expected):
    text = (
        f"jobs:\n  cleanup:\n    steps:\n      # no review-queue yet\n      - run: {INSTALL}{pin}\n"
    )
    message = review_queue_job(FakeState(text))
    assert isinstance(message, Message)
    assert "has no `review-queue` job" in message.text
    pasted = yaml.safe_load(message.paste)
    assert list(pasted["jobs"]) == ["review-queue"]
    assert pasted["jobs"]["review-queue"]["if"] == FORK_CONDITION.removeprefix("if: ")
    assert f"{INSTALL}{expected}\n" in message.paste
    assert "opened" in pasted[True]["pull_request"]["types"]  # YAML reads `on` as true
    assert "workflow_dispatch" in pasted[True]
    assert fork_condition(FakeState(text)) is None
    # Following the advice settles it.
    done = text + message.paste.partition("jobs:\n")[2] + "\n"
    assert review_queue_job(FakeState(done)) is None
    assert fork_condition(FakeState(done)) is None


def test_missing_workflow_gives_one_message():
    results = [step(FakeState(None)) for step in (fork_condition, workflow_pins, review_queue_job)]
    assert results[:2] == [None, []]
    assert "is missing on the default branch" in results[2].text
    assert results[2].paste == "autoloop init --repo acme-corp/widget"


def test_paste_matches_the_template():
    job = yaml.safe_load(review_queue_paste("", VERSION))["jobs"]["review-queue"]
    assert job == yaml.safe_load(WORKFLOW_TEMPLATE)["jobs"]["review-queue"]


# --- The command ---


def test_both_edits_go_into_one_file(repo, commands, monkeypatch, capsys):
    _publish(repo, UP_TO_DATE, workflow=OLD)

    assert _run_cli(monkeypatch, "--yes") == 0

    assert (
        f"Will change:\n  {WORKFLOW_PATH}\n"
        "    skip review-queue on pull requests from forks\n"
        "    pin v0.1.0, v0.21.0 -> v0.27.0 (2 places)\n\n"
    ) in capsys.readouterr().out
    expected = OLD.replace("@v0.1.0", "@v0.27.0").replace("@v0.21.0", "@v0.27.0")
    expected = expected.replace("  review-queue:\n", f"  review-queue:\n{CONDITION_LINE}")
    assert _committed(repo, WORKFLOW_PATH) == expected
    assert "Permission changes" not in commands.created_pr()["--body"]


@pytest.mark.parametrize("workflow", ["jobs: {review-queue: {runs-on: x}}\n", "jobs:\n  a: x\n"])
def test_unrecognised_workflow_is_left_alone(
    repo,
    commands,
    monkeypatch,
    capsys,
    workflow,
):
    _publish(repo, UP_TO_DATE, workflow=workflow)
    assert _run_cli(monkeypatch, "--yes") == 0
    out = capsys.readouterr().out
    assert "Will change" not in out
    assert f"    {FORK_CONDITION}\n" in out.partition("Needs a person:")[2]
    commands.assert_nothing_published()


def test_workflow_that_is_not_utf8(repo, commands, monkeypatch, capsys):
    _publish(repo, UP_TO_DATE)
    seed = repo.parent / "seed"
    (seed / WORKFLOW_PATH).write_bytes(b"jobs: \xff\n")
    _git(seed, "commit", "-am", "break it")
    _git(seed, "push", "origin", "main")
    assert _run_cli(monkeypatch, "--yes") == 1
    assert "is not valid UTF-8" in capsys.readouterr().err
    commands.assert_nothing_published()


@pytest.mark.parametrize("name", ["fork-condition", "workflow-pins", "review-queue-job"])
def test_workflow_steps_can_be_skipped(repo, commands, monkeypatch, capsys, name):
    monkeypatch.setitem(upgrade.STEPS, name, lambda state: pytest.fail("step ran"))
    toml = f'{TOML}[upgrade]\nskip = ["{name}"]\n'
    _publish(repo, UP_TO_DATE, toml, workflow=OLD)
    assert _run_cli(monkeypatch, "--dry-run") == 0


def test_unknown_step_error_names_the_workflow_steps(
    repo,
    commands,
    monkeypatch,
    capsys,
):
    _publish(repo, UP_TO_DATE, f'{TOML}[upgrade]\nskip = ["pins"]\n')
    assert _run_cli(monkeypatch, "--dry-run") == 1
    error = capsys.readouterr().err
    assert "Valid steps: git-rm-rule, deny-rules, external-label, fork-condition, " in error
    assert "workflow-pins, review-queue-job, question-label\n" in error


def test_token_without_workflow_scope(repo, commands, monkeypatch, capsys):
    commands.failures["git push"] = (
        "! [remote rejected] (refusing to allow an OAuth App to create or update workflow "
        f"`{WORKFLOW_PATH}` without `workflow` scope)"
    )
    _publish(repo, UP_TO_DATE, workflow=OLD)
    before = _dirty_checkout(repo)

    assert _run_cli(monkeypatch, "--yes") == 1

    assert "gh auth refresh -s workflow" in capsys.readouterr().err
    _assert_checkout_unchanged(repo, before)


def _origin_file(repo: Path, path: str) -> str:
    return _git(repo.parent / "origin.git", "show", f"main:{path}")


def test_repo_from_v0_21_0_end_to_end(repo, commands, monkeypatch, capsys):
    """One run opens one pull request with every step, and after the merge there is nothing left."""
    commands.labels = ["ready", "rejected"]
    settings = {"permissions": {"allow": ["Read", "Edit"], "deny": ["Bash(rm -rf*)"]}}
    toml = (
        'repo = "acme-corp/widget"\nimpl_model = "claude-old-1"  # Résumé — nicht ändern\n'
        'triage_labels = [\n    "ready",\n    "rejected",\n]\n'
    )
    workflow = (Path(__file__).parent / "data" / "workflows" / "v0.21.0.yml").read_text()
    workflow = workflow.replace("@main", "@v0.21.0").replace("@v0.21.0", "@v0.1.0", 1)
    _publish(repo, json.dumps(settings, indent=2), toml, workflow=workflow)
    before = _dirty_checkout(repo)

    assert _run_cli(monkeypatch, "--yes") == 0

    out = capsys.readouterr().out
    assert out.index(GIT_RM_RULE) < out.index("permissions.deny") < out.index("autoloop.toml")
    assert 'impl_model = "claude-old-1" (the default is now' in out
    assert "Needs a person" not in out
    assert out.endswith(f"Pull request: {PR_URL}\n")
    body = commands.created_pr()["--body"]
    assert body.startswith("## Permission changes\n")
    assert [cmd[3] for cmd in commands.label_writes()] == ["external", "question"]
    _assert_checkout_unchanged(repo, before)

    _git(repo.parent / "origin.git", "update-ref", "refs/heads/main", BRANCH)
    settings["permissions"]["allow"].append(GIT_RM_RULE)
    settings["permissions"]["deny"] += [r for r in DENY_LIST if r != "Bash(rm -rf*)"]
    assert json.loads(_origin_file(repo, SETTINGS_PATH)) == settings
    entry = '    "rejected",\n'
    assert _origin_file(repo, "autoloop.toml") + "\n" == toml.replace(
        entry, f'{entry}    "external",\n'
    )
    after = _origin_file(repo, WORKFLOW_PATH) + "\n"
    assert _diff(workflow, after)[-1].startswith("+") and after.count("@v0.27.0") == 2
    expected = workflow.replace("@v0.21.0", "@v0.27.0").replace("@v0.1.0", "@v0.27.0")
    assert after == expected.replace("  review-queue:\n", f"  review-queue:\n{CONDITION_LINE}")

    commands.calls.clear()
    assert _run_cli(monkeypatch, "--yes") == 0
    out = capsys.readouterr().out
    assert "Will change" not in out and "Needs a person" not in out
    assert out.endswith("Nothing to do.\n")
    commands.assert_nothing_published()

"""Tests for the CI workflow matrix configuration."""

import json
import subprocess
from pathlib import Path

import pytest
import yaml

CI_WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"
SRC_DIR = Path(__file__).resolve().parent.parent / "src" / "autoloop"

PATH_CWD_WHITELIST = [
    "cli.py",
    "config.py",
    "implement_issue.py",
    "init.py",
    "triage_issues.py",
    "auto_close_parent.py",
    "create_issue.py",
]


def _read_ci():
    return CI_WORKFLOW.read_text()


def _read_triggers():
    """Map each event in the `on:` block to the stripped lines nested under it."""
    lines = _read_ci().splitlines()
    assert "on:" in lines, "CI workflow triggers must be a block mapping under 'on:'"
    triggers = {}
    event = None
    for line in lines[lines.index("on:") + 1 :]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            break
        if indent == 2:
            event = stripped
            triggers[event] = []
        else:
            triggers[event].append(stripped)
    return triggers


def test_ci_workflow_exists():
    assert CI_WORKFLOW.exists()


REPO = "acme/widget"


def _matrix_os(event_name, *, title="", head_repo=REPO):
    """Evaluate the matrix ``os`` expression the way GitHub does for one event."""
    expr = yaml.safe_load(_read_ci())["jobs"]["test"]["strategy"]["matrix"]["os"]
    assert expr.startswith("${{") and expr.endswith("}}")
    code = " ".join(expr[3:-2].split()).replace("&&", "and").replace("||", "or")
    # A pull_request payload is missing on other events, where GitHub yields an empty value.
    is_pr = event_name == "pull_request"
    for name, value in {
        "github.event.pull_request.head.repo.full_name": head_repo if is_pr else "",
        "github.event.pull_request.title": title if is_pr else "",
        "github.event_name": event_name,
        "github.repository": REPO,
    }.items():
        code = code.replace(name, repr(value))
    functions = {
        "fromJSON": json.loads,
        "startsWith": lambda text, prefix: text.lower().startswith(prefix.lower()),
    }
    return eval(code, {"__builtins__": {}}, functions)


@pytest.mark.parametrize(
    ("event_name", "pull_request"),
    [
        ("push", {}),
        ("merge_group", {}),
        ("pull_request", {"title": "fix: read every dependency — über (#123)"}),
        ("pull_request", {"title": "docs: explain chore: release v1.2.3"}),
        ("pull_request", {"title": "chore: release v1.2.3", "head_repo": "jordan/widget"}),
    ],
)
def test_ordinary_runs_use_ubuntu_only(event_name, pull_request):
    assert _matrix_os(event_name, **pull_request) == ["ubuntu-latest"]


@pytest.mark.parametrize(
    ("event_name", "pull_request"),
    [
        ("workflow_dispatch", {}),
        ("pull_request", {"title": "chore: release v1.2.3"}),
        ("pull_request", {"title": "chore: release v1.2.3 (#123)"}),
    ],
)
def test_release_runs_add_macos(event_name, pull_request):
    assert _matrix_os(event_name, **pull_request) == ["ubuntu-latest", "macos-latest"]


def test_required_check_name_is_stable():
    """The branch rules require ``test (ubuntu-latest)``, so the job must keep that name."""
    job = yaml.safe_load(_read_ci())["jobs"]["test"]
    assert "name" not in job
    assert "if" not in job
    assert list(job["strategy"]["matrix"]) == ["os"]


def test_macos_failure_does_not_cancel_ubuntu():
    assert yaml.safe_load(_read_ci())["jobs"]["test"]["strategy"]["fail-fast"] is False


def test_manual_run_checks_out_the_requested_ref():
    checkout = yaml.safe_load(_read_ci())["jobs"]["test"]["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {"ref": "${{ inputs.ref }}"}


def test_runs_on_uses_matrix_os():
    content = _read_ci()
    assert "${{ matrix.os }}" in content


def test_ci_runs_pytest():
    content = _read_ci()
    assert "pytest" in content


def test_ci_runs_ruff_check():
    content = _read_ci()
    assert "ruff check" in content


def test_ci_runs_ruff_format_check():
    content = _read_ci()
    assert "ruff format --check" in content


def test_ci_push_trigger_limited_to_main():
    # An unfiltered push trigger duplicates every pull_request and merge_group run (#642).
    assert _read_triggers().get("push:") == ["branches: [main]"]


def test_ci_triggers_on_pull_request_without_filter():
    assert _read_triggers().get("pull_request:") == []


def test_ci_triggers_on_merge_group_without_filter():
    assert _read_triggers().get("merge_group:") == []


def test_ci_can_be_run_by_hand():
    assert "workflow_dispatch:" in _read_triggers()


# --- check-path-cwd gate ---


def test_check_path_cwd_step_exists():
    content = _read_ci()
    assert "check-path-cwd" in content


def test_check_path_cwd_excludes_whitelisted_files():
    content = _read_ci()
    for f in PATH_CWD_WHITELIST:
        assert f"--exclude={f}" in content


def _run_grep(src_dir):
    return subprocess.run(
        ["grep", "-rn", "--include=*.py", r"Path\.cwd()", str(src_dir)]
        + [f"--exclude={f}" for f in PATH_CWD_WHITELIST],
        capture_output=True,
        text=True,
    )


def test_check_path_cwd_passes_when_only_whitelisted(tmp_path):
    src = tmp_path / "src" / "autoloop"
    src.mkdir(parents=True)
    for f in PATH_CWD_WHITELIST:
        (src / f).write_text("x = Path.cwd()\n")
    (src / "other.py").write_text("x = 1\n")

    result = _run_grep(src)
    assert result.returncode == 1


def test_check_path_cwd_fails_when_non_whitelisted(tmp_path):
    src = tmp_path / "src" / "autoloop"
    src.mkdir(parents=True)
    for f in PATH_CWD_WHITELIST:
        (src / f).write_text("x = Path.cwd()\n")
    (src / "other.py").write_text("x = Path.cwd()\n")

    result = _run_grep(src)
    assert result.returncode == 0
    assert "other.py" in result.stdout


def test_check_path_cwd_no_false_positives_on_current_codebase():
    result = _run_grep(SRC_DIR)
    assert result.returncode == 1, f"Disallowed Path.cwd() usage found:\n{result.stdout}"

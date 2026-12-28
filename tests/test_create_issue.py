from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from autoloop import create_issue
from autoloop.config import RepoContext
from autoloop.create_issue import (
    DEFAULT_ACCEPTANCE,
    VALID_TYPES,
    build_issue,
    build_issue_body,
    create_issues_from_spec,
    extract_files_from_spec,
    extract_problem_from_spec,
    extract_type_from_spec,
    fetch_issue,
    find_text_outside_tasks,
    get_rejection_reason,
    parse_issue_sections,
    parse_spec_enhancements,
    prompt_multiline,
    prompt_optional,
    prompt_required,
    spec_to_issue_fields,
    suggest_fields,
    update_issue,
)


def _cfg(**overrides):
    defaults = {"repo": "test-owner/test-repo", "triage_model": "sonnet"}
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


@pytest.fixture()
def ctx(tmp_path):
    """Construct a RepoContext with a tmp_path-based repo_dir."""
    fake_home = tmp_path / "ctx_home"
    fake_home.mkdir()
    repo_dir = tmp_path / "ctx_repo"
    repo_dir.mkdir()

    def mock_git_remote(cmd, **kwargs):
        if cmd == ["git", "remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: no remote")
        return subprocess.run(cmd, **kwargs)

    with (
        patch("autoloop.config.Path.home", return_value=fake_home),
        patch("autoloop.config.subprocess.run", side_effect=mock_git_remote),
    ):
        return RepoContext(repo_dir=repo_dir)


# --- Pure function tests: build_issue_body ---


def test_build_issue_body_feature_all_sections():
    body = build_issue_body(
        summary="Add verbose flag",
        issue_type="feature",
        files="src/patina/cli.py",
        current_behavior="",
        expected="Prints one line per message",
        extra_criteria="CLI shows output",
        hints="Follow --dry-run pattern",
        deps="Depends on #43",
        context="See issue #40",
    )
    assert "## Summary\nAdd verbose flag" in body
    assert "## Type\nfeature" in body
    assert "## Files to Modify\n- src/patina/cli.py" in body
    assert "## Expected Behavior\nPrints one line per message" in body
    assert "## Acceptance Criteria" in body
    assert "## Implementation Hints\nFollow --dry-run pattern" in body
    assert "## Dependencies\nDepends on #43" in body
    assert "## Context\nSee issue #40" in body
    assert "## Story Points" in body


def test_build_issue_body_bug_includes_current_behavior():
    body = build_issue_body(
        summary="Fix crash",
        issue_type="bug",
        files="",
        current_behavior="It crashes on ingest",
        expected="No crash",
        extra_criteria="",
        hints="",
        deps="",
        context="",
    )
    assert "## Current Behavior\nIt crashes on ingest" in body


def test_build_issue_body_feature_omits_current_behavior():
    body = build_issue_body(
        summary="Add flag",
        issue_type="feature",
        files="",
        current_behavior="",
        expected="Flag works",
        extra_criteria="",
        hints="",
        deps="",
        context="",
    )
    assert "## Current Behavior" not in body


def test_build_issue_body_blank_files_shows_unknown():
    body = build_issue_body(
        summary="X",
        issue_type="feature",
        files="",
        current_behavior="",
        expected="Y",
        extra_criteria="",
        hints="",
        deps="",
        context="",
    )
    assert "## Files to Modify\nUnknown" in body


def test_build_issue_body_always_includes_default_acceptance():
    body = build_issue_body(
        summary="X",
        issue_type="feature",
        files="",
        current_behavior="",
        expected="Y",
        extra_criteria="",
        hints="",
        deps="",
        context="",
    )
    for criterion in DEFAULT_ACCEPTANCE:
        assert f"- [ ] {criterion}" in body


def test_build_issue_body_extra_criteria_appended():
    body = build_issue_body(
        summary="X",
        issue_type="feature",
        files="",
        current_behavior="",
        expected="Y",
        extra_criteria="API returns 200\nLatency < 100ms",
        hints="",
        deps="",
        context="",
    )
    assert "- [ ] API returns 200" in body
    assert "- [ ] Latency < 100ms" in body
    for criterion in DEFAULT_ACCEPTANCE:
        assert f"- [ ] {criterion}" in body


def test_build_issue_body_optional_sections_omitted_when_empty():
    body = build_issue_body(
        summary="X",
        issue_type="feature",
        files="",
        current_behavior="",
        expected="Y",
        extra_criteria="",
        hints="",
        deps="",
        context="",
    )
    assert "## Implementation Hints" not in body
    assert "## Dependencies" not in body
    assert "## Context" not in body


def test_build_issue_body_story_points_always_blank():
    body = build_issue_body(
        summary="X",
        issue_type="feature",
        files="",
        current_behavior="",
        expected="Y",
        extra_criteria="",
        hints="",
        deps="",
        context="",
    )
    assert "## Story Points\n<!-- Triage bot will estimate -->" in body


# --- Pure function tests: parse_issue_sections ---


def test_parse_issue_sections_basic():
    body = "## Summary\nFix crash\n\n## Type\nbug\n\n## Expected Behavior\nNo crash"
    sections = parse_issue_sections(body)
    assert sections["Summary"] == "Fix crash"
    assert sections["Type"] == "bug"
    assert sections["Expected Behavior"] == "No crash"


def test_parse_issue_sections_multiline_content():
    body = "## Summary\nFix crash\n\n## Acceptance Criteria\n- [ ] Tests pass\n- [ ] Lint clean"
    sections = parse_issue_sections(body)
    assert "- [ ] Tests pass" in sections["Acceptance Criteria"]
    assert "- [ ] Lint clean" in sections["Acceptance Criteria"]


def test_parse_issue_sections_empty_body():
    assert parse_issue_sections("") == {}


# --- Pure function tests: get_rejection_reason ---


def test_get_rejection_reason_found():
    issue_data = {
        "comments": [
            {"body": "**Auto-triage — Rejected:** Expected Behavior is vague"},
        ],
    }
    assert get_rejection_reason(issue_data) == "Expected Behavior is vague"


def test_get_rejection_reason_not_found():
    issue_data = {"comments": [{"body": "Some other comment"}]}
    assert get_rejection_reason(issue_data) is None


def test_get_rejection_reason_no_comments():
    assert get_rejection_reason({"comments": []}) is None
    assert get_rejection_reason({}) is None


# --- Pure function tests: parse_spec_enhancements ---

SAMPLE_SPEC = """\
# My Spec

## Context

Some context here.

---

## Task 1: Feed Errors Back

**Problem:** Errors are lost on retry.

**File:** `autoloop/implement_issue.py`

**Change:** Pass errors forward.

---

## Task 2: Increase Timeout

**Problem:** Timeout too short.

**File:** `autoloop/implement_issue.py` and `autoloop/triage_issues.py`

**Change:** Make timeout configurable.

---

## Summary of Changes

| Task | File |
|------|------|
"""

SAMPLE_SPEC_LEGACY = """\
# My Spec

## Enhancement 1: Feed Errors Back

**Problem:** Errors are lost on retry.

**File:** `autoloop/implement_issue.py`

---

## Enhancement 2: Increase Timeout

**Problem:** Timeout too short.

**File:** `autoloop/implement_issue.py` and `autoloop/triage_issues.py`

---

## Summary of Changes

| Enhancement | File |
|-------------|------|
"""


def test_parse_spec_enhancements_from_file(tmp_path):
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(SAMPLE_SPEC)
    enhancements = parse_spec_enhancements(str(spec_file))
    assert len(enhancements) == 2
    assert enhancements[0]["title"] == "Feed Errors Back"
    assert enhancements[1]["title"] == "Increase Timeout"
    assert "Errors are lost" in enhancements[0]["body"]
    assert "Timeout too short" in enhancements[1]["body"]


def test_parse_spec_enhancements_stops_at_summary(tmp_path):
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(SAMPLE_SPEC)
    enhancements = parse_spec_enhancements(str(spec_file))
    for enh in enhancements:
        assert "Summary of Changes" not in enh["body"]


def test_parse_spec_enhancements_empty_file(tmp_path):
    spec_file = tmp_path / "spec.md"
    spec_file.write_text("# No enhancements here\n\nJust text.")
    assert parse_spec_enhancements(str(spec_file)) == []


STRAY_SECTION_SPEC = """\
# Workstream spec
Shared context every task relies on.

## Task 1: First thing
Do the first thing.

### Design
Use a small helper.

## Notes
Background for the reader.

## Task 2: Second thing
Do the second thing.
"""


def test_parse_spec_enhancements_non_task_heading_ends_task(tmp_path):
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(STRAY_SECTION_SPEC)
    enhancements = parse_spec_enhancements(str(spec_file))
    assert len(enhancements) == 2
    assert "Background for the reader" not in enhancements[0]["body"]
    assert "## Notes" not in enhancements[0]["body"]
    assert "Background for the reader" not in enhancements[1]["body"]
    assert "Shared context" not in enhancements[0]["body"]


def test_parse_spec_enhancements_keeps_subheadings_in_task(tmp_path):
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(STRAY_SECTION_SPEC)
    enhancements = parse_spec_enhancements(str(spec_file))
    assert "### Design\nUse a small helper." in enhancements[0]["body"]


def test_parse_spec_enhancements_ignores_headings_in_code_fence(tmp_path):
    spec = "## Task 1: Document it\n\n```markdown\n## Example\nSample.\n```\n\nAfter the fence.\n"
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(spec)
    enhancements = parse_spec_enhancements(str(spec_file))
    assert len(enhancements) == 1
    assert "## Example" in enhancements[0]["body"]
    assert "After the fence." in enhancements[0]["body"]


def test_find_text_outside_tasks_lists_intro_and_stray_sections(tmp_path):
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(STRAY_SECTION_SPEC)
    assert find_text_outside_tasks(str(spec_file)) == ["text before the first task", "## Notes"]


def test_find_text_outside_tasks_ignores_title_rules_and_empty_sections(tmp_path):
    spec = "# Title only\n\n---\n\n## Task 1: Thing\nBody.\n\n## Empty\n\n---\n"
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(spec)
    assert find_text_outside_tasks(str(spec_file)) == []


def test_create_issues_from_spec_notes_text_outside_tasks(tmp_path, monkeypatch, capsys, ctx):
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(STRAY_SECTION_SPEC)
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    create_issues_from_spec(ctx, str(spec_file), skip=[], cfg=_cfg(), dry_run=True)
    out = capsys.readouterr().out
    note = (
        "Text outside `## Task` sections is not copied into issues: "
        "text before the first task, ## Notes."
    )
    assert out.count(note) == 1


def test_create_issues_from_spec_no_note_when_all_text_in_tasks(tmp_path, monkeypatch, capsys, ctx):
    spec_file = tmp_path / "spec.md"
    spec_file.write_text("# Spec\n\n## Task 1: Thing\n\nBody.\n")
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    create_issues_from_spec(ctx, str(spec_file), skip=[], cfg=_cfg(), dry_run=True)
    assert "Text outside" not in capsys.readouterr().out


TYPED_SPEC = """\
## Task 1: Write the Makefile

**Type:** chore

**Problem:** No shortcut for dev commands.

## Task 2: Add the widget endpoint

**Problem:** No widget endpoint.
"""


def test_create_issues_from_spec_honors_task_type(tmp_path, monkeypatch, capsys, ctx):
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(TYPED_SPEC)
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    create_issues_from_spec(ctx, str(spec_file), skip=[], cfg=_cfg(), dry_run=True)
    out = capsys.readouterr().out
    task1, task2 = out.split("--- Task 2:")
    assert "## Type\nchore" in task1
    assert "## Type\nfeature" in task2


def test_create_issues_from_spec_chore_body_detected_as_chore(tmp_path, monkeypatch, ctx):
    from autoloop.implement_issue import detect_issue_type

    spec_file = tmp_path / "spec.md"
    spec_file.write_text(TYPED_SPEC)
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    bodies: list[str] = []

    def fake_run(cmd, **_kwargs):
        if cmd[:3] == ["gh", "issue", "create"]:
            bodies.append(cmd[cmd.index("--body") + 1])
        return SimpleNamespace(returncode=0, stdout="https://github.com/o/r/issues/1", stderr="")

    with patch("autoloop.create_issue.subprocess.run", side_effect=fake_run):
        create_issues_from_spec(ctx, str(spec_file), skip=[], cfg=_cfg())

    assert detect_issue_type(bodies[0], "Write the Makefile") == "chore"
    assert detect_issue_type(bodies[1], "Add the widget endpoint") == "feat"


def test_create_issues_from_spec_unknown_type_falls_back_to_feature(
    tmp_path, monkeypatch, capsys, ctx
):
    spec_file = tmp_path / "spec.md"
    spec_file.write_text("## Task 1: Thing\n\n**Type:** epic\n\n**Problem:** Missing thing.\n")
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    create_issues_from_spec(ctx, str(spec_file), skip=[], cfg=_cfg(), dry_run=True)
    out = capsys.readouterr().out
    assert "## Type\nfeature" in out
    assert "unknown Type 'epic', using 'feature'" in out


@pytest.mark.parametrize("issue_type", ["chore", "docs"])
def test_valid_types_include_chore_and_docs(issue_type):
    assert issue_type in VALID_TYPES


# --- Pure function tests: extract_type_from_spec ---


def test_extract_type_from_spec_lowercases_value():
    assert extract_type_from_spec("**Problem:** x\n\n**Type:** Docs\n") == "docs"


def test_extract_type_from_spec_accepts_backticks():
    assert extract_type_from_spec("**Type:** `refactor`") == "refactor"


def test_extract_type_from_spec_missing_returns_none():
    assert extract_type_from_spec("**Problem:** x\n") is None


def test_extract_type_from_spec_empty_line_returns_none():
    assert extract_type_from_spec("**Type:**\n\n**Problem:** x\n") is None


# --- Pure function tests: extract_files_from_spec ---


def test_extract_files_single():
    body = "**File:** `autoloop/implement_issue.py`"
    assert extract_files_from_spec(body) == ["autoloop/implement_issue.py"]


def test_extract_files_multiple_with_and():
    body = "**File:** `autoloop/implement_issue.py` and `autoloop/triage_issues.py`"
    assert extract_files_from_spec(body) == [
        "autoloop/implement_issue.py",
        "autoloop/triage_issues.py",
    ]


def test_extract_files_none():
    assert extract_files_from_spec("No files mentioned") == []


def test_extract_files_ignores_fenced_code_and_keeps_inline_paths():
    body = (
        "## Steps to reproduce\n\n"
        "```python\n"
        'body = "The quick brown fox — über.\\n\\nDepends on: #633\\n"\n'
        "```\n\n"
        "```markdown\n"
        "**Files:** `config/app.toml`\n"
        "```\n\n"
        "**Files:** `src/fox/jump.py`\n"
    )
    assert extract_files_from_spec(body) == ["src/fox/jump.py"]


def test_extract_files_does_not_read_past_a_fence():
    """Text after a fenced block isn't taken as the value of a bare **Files:** line."""
    body = "**Files:**\n```\nsrc/a.py\n```\n\nLeave `config/app.toml` alone."
    assert extract_files_from_spec(body) == []


# --- Pure function tests: extract_problem_from_spec ---


def test_extract_problem():
    body = "**Problem:** Errors are lost on retry.\n\n**File:** `x.py`"
    assert extract_problem_from_spec(body) == "Errors are lost on retry."


def test_extract_problem_multiline():
    body = "**Problem:** Errors are lost.\nThis wastes retries.\n\n**Change:** Fix it."
    result = extract_problem_from_spec(body)
    assert "Errors are lost" in result
    assert "wastes retries" in result


def test_extract_problem_none():
    assert extract_problem_from_spec("No problem here") == ""


# --- I/O tests: prompt functions ---


def test_prompt_required_rejects_empty_then_accepts(monkeypatch):
    inputs = iter(["", "  ", "actual value"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    result = prompt_required("Summary")
    assert result == "actual value"


def test_prompt_optional_returns_empty_on_enter(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    result = prompt_optional("Hints", "optional")
    assert result == ""


def test_prompt_optional_returns_value(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt="": "some hint")
    result = prompt_optional("Hints")
    assert result == "some hint"


def test_prompt_multiline_collects_until_blank(monkeypatch):
    inputs = iter(["line one", "line two", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    result = prompt_multiline("Files")
    assert result == "line one\nline two"


def test_prompt_multiline_empty_immediately(monkeypatch):
    inputs = iter([""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    result = prompt_multiline("Files")
    assert result == ""


# --- Fenced replies parse like bare ones (#634) ---

_FENCE = "`" * 3


def _model_reply_fields(caller, stdout, monkeypatch, ctx):
    """Return the fields *caller* parses when the claude CLI prints *stdout*."""
    result = SimpleNamespace(returncode=0, stdout=stdout)
    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/claude")
    with patch("autoloop.create_issue.subprocess.run", return_value=result):
        if caller == "suggest":
            return suggest_fields("Fix something", "bug", _cfg(), ctx)
        return spec_to_issue_fields({"title": "T", "body": "B"}, _cfg())


@pytest.mark.parametrize("caller", ["suggest", "spec"])
@pytest.mark.parametrize("info", ["", "json", "JSON"])
def test_field_callers_fenced_reply_equals_bare_reply(caller, info, monkeypatch, ctx):
    """Regression (#634): fenced replies lost every "json" and broke on an inner fence."""
    fields = {
        "files": ["package.json", "src/json_writer.py"],
        "expected_behavior": f"`--json` writes `fox.jsonl`\n{_FENCE}bash\nfox --json\n{_FENCE}",
        "acceptance_criteria": ["`json.loads(line)` works"],
    }
    bare = json.dumps(fields)
    fenced = f"{_FENCE}{info}\n{bare}\n{_FENCE}"
    assert _model_reply_fields(caller, bare, monkeypatch, ctx) == fields
    assert _model_reply_fields(caller, fenced, monkeypatch, ctx) == fields
    assert _model_reply_fields(caller, f"Sure:\n{fenced}\nDone.", monkeypatch, ctx) == fields


@pytest.mark.parametrize("caller", ["suggest", "spec"])
def test_field_callers_no_json_returns_none(caller, monkeypatch, ctx):
    assert _model_reply_fields(caller, "no fields here", monkeypatch, ctx) is None


# --- cfg.triage_model tests ---


def test_suggest_fields_uses_cfg_triage_model(monkeypatch, ctx):
    cfg = _cfg(triage_model="opus")
    captured = {}
    call_count = [0]

    class FakeFind:
        returncode = 0
        stdout = "src/patina/store.py\n"

    class FakeClaude:
        returncode = 0
        stdout = json.dumps(
            {
                "files": ["src/patina/store.py"],
                "current_behavior": "",
                "expected_behavior": "works",
                "acceptance_criteria": [],
                "implementation_hints": "",
            }
        )

    def selective_run(cmd, **kwargs):
        call_count[0] += 1
        if call_count[0] == 1:
            return FakeFind()
        captured["cmd"] = cmd
        return FakeClaude()

    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/claude")
    with patch("autoloop.create_issue.subprocess.run", side_effect=selective_run):
        suggest_fields("Fix something", "bug", cfg, ctx)

    assert "--model" in captured["cmd"]
    assert captured["cmd"][captured["cmd"].index("--model") + 1] == "opus"


def test_suggest_fields_returns_parsed_json(monkeypatch, ctx):
    cfg = _cfg()
    suggestion_json = json.dumps(
        {
            "files": ["src/patina/agent/runtime.py"],
            "current_behavior": "PROFILE.md not loaded",
            "expected_behavior": "PROFILE.md loaded into system prompt",
            "acceptance_criteria": ["system_prompt includes profile content"],
            "implementation_hints": "Mirror load_soul() pattern in config.py",
        }
    )

    class FakeResult:
        returncode = 0
        stdout = suggestion_json

    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/claude")
    with patch("autoloop.create_issue.subprocess.run", return_value=FakeResult()):
        result = suggest_fields("Fix profile loading", "bug", cfg, ctx)
    assert result is not None
    assert result["files"] == ["src/patina/agent/runtime.py"]
    assert "Mirror load_soul" in result["implementation_hints"]


def test_suggest_fields_returns_none_when_no_claude(monkeypatch, ctx):
    cfg = _cfg()
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    assert suggest_fields("Fix something", "bug", cfg, ctx) is None


def test_suggest_fields_returns_none_on_bad_json(monkeypatch, ctx):
    cfg = _cfg()

    class FakeResult:
        returncode = 0
        stdout = "not json at all"

    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/claude")
    with patch("autoloop.create_issue.subprocess.run", return_value=FakeResult()):
        assert suggest_fields("Fix something", "bug", cfg, ctx) is None


def test_suggest_fields_uses_ctx_repo_dir_not_process_cwd(monkeypatch, tmp_path):
    """Process cwd differs from ctx.repo_dir; subprocess.run cwd must equal ctx.repo_dir."""
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir()
    monkeypatch.chdir(scratch_dir)

    fake_home = tmp_path / "sf_home"
    fake_home.mkdir()
    repo_dir = tmp_path / "sf_repo"
    repo_dir.mkdir()

    def mock_git_remote(cmd, **kwargs):
        if cmd == ["git", "remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: no remote")
        return subprocess.run(cmd, **kwargs)

    with (
        patch("autoloop.config.Path.home", return_value=fake_home),
        patch("autoloop.config.subprocess.run", side_effect=mock_git_remote),
    ):
        repo_ctx = RepoContext(repo_dir=repo_dir)

    cfg = _cfg()
    captured_kwargs = {}

    class FakeResult:
        returncode = 0
        stdout = json.dumps(
            {
                "files": [],
                "current_behavior": "",
                "expected_behavior": "works",
                "acceptance_criteria": [],
                "implementation_hints": "",
            }
        )

    def capturing_run(cmd, **kwargs):
        if cmd[0] == "find":
            captured_kwargs.update(kwargs)
        return FakeResult()

    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/claude")
    with patch("autoloop.create_issue.subprocess.run", side_effect=capturing_run):
        suggest_fields("Fix something", "bug", cfg, repo_ctx)

    assert captured_kwargs["cwd"] == repo_ctx.repo_dir
    assert captured_kwargs["cwd"] != scratch_dir


def test_suggest_fields_returns_none_on_timeout(monkeypatch, ctx):
    cfg = _cfg()
    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/claude")

    class FakeFind:
        returncode = 0
        stdout = "src/patina/store.py\n"

    call_count = 0

    def selective_run(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return FakeFind()
        raise subprocess.TimeoutExpired(cmd="claude", timeout=30)

    with patch("autoloop.create_issue.subprocess.run", side_effect=selective_run):
        assert suggest_fields("Fix something", "bug", cfg, ctx) is None


# --- cfg.repo tests ---


def test_fetch_issue_uses_cfg_repo():
    cfg = _cfg(repo="acme/widgets")
    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = json.dumps({"title": "test", "body": "", "labels": [], "comments": []})

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    with patch("autoloop.create_issue.subprocess.run", side_effect=fake_run):
        fetch_issue(42, cfg)

    assert len(calls) == 1
    assert "--repo" in calls[0]
    assert calls[0][calls[0].index("--repo") + 1] == "acme/widgets"


def test_update_issue_uses_cfg_repo():
    cfg = _cfg(repo="acme/widgets")
    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    with patch("autoloop.create_issue.subprocess.run", side_effect=fake_run):
        update_issue(7, "title", "body", cfg)

    assert len(calls) == 2
    for call in calls:
        assert "--repo" in call
        assert call[call.index("--repo") + 1] == "acme/widgets"


def test_create_issues_from_spec_uses_cfg_repo(tmp_path, monkeypatch, ctx):
    cfg = _cfg(repo="acme/widgets")
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(
        "## Task 1: Add feature\n\n**Problem:** Missing feature.\n\n**File:** `src/foo.py`\n"
    )

    monkeypatch.setattr("shutil.which", lambda cmd: None)
    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    with patch("autoloop.create_issue.subprocess.run", side_effect=fake_run):
        create_issues_from_spec(ctx, str(spec_file), skip=[], cfg=cfg)

    gh_calls = [c for c in calls if c[0] == "gh"]
    assert len(gh_calls) >= 1
    for call in gh_calls:
        assert "--repo" in call
        assert call[call.index("--repo") + 1] == "acme/widgets"


# --- No bare constants ---


def test_no_bare_repo_constant():
    import autoloop.create_issue as mod

    assert not hasattr(mod, "REPO"), "Module should not have a bare REPO constant"


def test_no_bare_triage_model_constant():
    import autoloop.create_issue as mod

    assert not hasattr(mod, "TRIAGE_MODEL"), "Module should not have a bare TRIAGE_MODEL constant"


# --- I/O tests: build_issue ---


def test_build_issue_feature_happy_path(monkeypatch, ctx):
    cfg = _cfg()
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    inputs = iter(
        [
            "Add verbose flag",
            "feature",
            "src/patina/cli.py",
            "",
            "Prints one line per message",
            "",
            "",
            "",
            "",
        ]
    )
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    title, body = build_issue(ctx, cfg)
    assert title == "Add verbose flag"
    assert "## Type\nfeature" in body


def test_build_issue_type_from_arg_skips_prompt(monkeypatch, ctx):
    cfg = _cfg()
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    inputs = iter(
        [
            "Refactor extraction",
            "",
            "Cleaner code",
            "",
            "",
            "",
            "",
        ]
    )
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    title, body = build_issue(ctx, cfg, issue_type="refactor")
    assert title == "Refactor extraction"
    assert "## Type\nrefactor" in body


def test_build_issue_bug_prompts_current_behavior(monkeypatch, ctx):
    cfg = _cfg()
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    inputs = iter(
        [
            "Fix crash on ingest",
            "bug",
            "",
            "It crashes with IndexError",
            "",
            "No crash",
            "",
            "",
            "",
            "",
        ]
    )
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    title, body = build_issue(ctx, cfg)
    assert "## Current Behavior\nIt crashes with IndexError" in body


def test_example_paths_use_a_neutral_project_name(monkeypatch, ctx):
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    hints = {}

    def fake_multiline(label, hint=""):
        hints[label] = hint
        return ""

    monkeypatch.setattr(create_issue, "prompt_multiline", fake_multiline)
    monkeypatch.setattr("builtins.input", lambda prompt="": "Add verbose flag")
    build_issue(ctx, _cfg(), issue_type="feature")
    assert hints["Files to Modify"] == "one per line, e.g. src/fox/example.py"
    assert '"files": ["src/fox/example.py", ' in create_issue.SUGGEST_PROMPT


# --- main: a config without a valid repo (#725) ---


def test_main_without_repo_prints_the_message_and_starts_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("AUTOLOOP_REPO", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "autoloop.toml").write_text('verify_cmd = "true"\n')
    monkeypatch.setattr("sys.argv", ["create_issue"])
    with patch("subprocess.run") as run, pytest.raises(SystemExit) as exc:
        create_issue.main()
    assert exc.value.code == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("repo is not set in autoloop.toml.") and err.count("\n") == 1
    run.assert_not_called()


def test_main_help_needs_no_config(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["create_issue", "--help"])
    with pytest.raises(SystemExit) as exc:
        create_issue.main()
    assert exc.value.code == 0
    assert "--from-spec" in capsys.readouterr().out


# --- Backward compatibility: ## Enhancement still works ---


def test_parse_spec_enhancements_legacy_tag(tmp_path):
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(SAMPLE_SPEC_LEGACY)
    enhancements = parse_spec_enhancements(str(spec_file))
    assert len(enhancements) == 2
    assert enhancements[0]["title"] == "Feed Errors Back"
    assert enhancements[1]["title"] == "Increase Timeout"


def test_parse_spec_enhancements_mixed_tags(tmp_path):
    spec = "## Task 1: First Item\n\nBody one.\n\n## Enhancement 2: Second Item\n\nBody two.\n"
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(spec)
    enhancements = parse_spec_enhancements(str(spec_file))
    assert len(enhancements) == 2
    assert enhancements[0]["title"] == "First Item"
    assert enhancements[1]["title"] == "Second Item"


def test_parse_spec_enhancements_without_number(tmp_path):
    spec = "## Task: Add auth\n\nBody here.\n"
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(spec)
    enhancements = parse_spec_enhancements(str(spec_file))
    assert len(enhancements) == 1
    assert enhancements[0]["title"] == "Add auth"


def test_parse_spec_enhancements_legacy_prints_notice(tmp_path, capsys):
    spec = "## Enhancement 1: Old Style\n\nBody.\n"
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(spec)
    parse_spec_enhancements(str(spec_file))
    captured = capsys.readouterr()
    assert "'## Enhancement' is supported but '## Task' is preferred" in captured.out


def test_parse_spec_enhancements_task_no_notice(tmp_path, capsys):
    spec = "## Task 1: New Style\n\nBody.\n"
    spec_file = tmp_path / "spec.md"
    spec_file.write_text(spec)
    parse_spec_enhancements(str(spec_file))
    captured = capsys.readouterr()
    assert "Enhancement" not in captured.out

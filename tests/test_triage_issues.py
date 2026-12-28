from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from autoloop.claude_runner import ClaudeResult
from autoloop.triage_issues import (
    FILE_DISCOVERY_PROMPT,
    REWRITE_PROMPT,
    SUB_ISSUE_PROMPT,
    _extract_dependency_notes,
    _extract_files_from_body,
    _extract_parent_dependency_numbers,
    _extract_keywords,
    _extract_parent_number,
    _merge_steps,
    build_decomposition_comment,
    build_sub_issue_summary_comment,
    build_triage_prompt,
    detect_duplicate_issues,
    fetch_issue_body,
    fetch_issue_comments,
    fetch_single_issue,
    format_comments_for_prompt,
    get_decomposition_depth,
    jev_triage,
    load_project_context,
    log_run,
    parse_duplicate_confirmation,
    parse_file_discovery_response,
    parse_rewritten_body,
    parse_sub_issue_response,
    parse_triage_response,
    suggest_sub_issue_fields,
    validate_decomposition,
    validate_discovered_files,
)


def _mock_ctx(repo_dir=None, data_dir=None):
    """Build a minimal mock RepoContext without triggering __post_init__."""
    ctx = SimpleNamespace()
    ctx.repo_dir = repo_dir or Path("/fake/repo")
    ctx.data_dir = data_dir or Path("/fake/data")
    ctx.worktree_dir = ctx.data_dir / "worktrees"
    return ctx


def _cfg(**overrides):
    defaults = {
        "repo": "test-owner/test-repo",
        "triage_model": "sonnet",
        "triage_timeout": 90,
        "max_story_points": 2,
        "max_decomposition_depth": 2,
        "verify_cmd": "uv run pytest",
        "lint_command": "uv run ruff check && uv run ruff format --check",
        "tree_truncation": 3000,
        "comment_truncation": 4000,
        "spec_truncation": 4000,
        "context_truncation": 4000,
        "context_paths": [],
        "tree_paths": [],
        "protected_paths": ["autoloop/"],
        "triage_labels": [
            "ready",
            "rejected",
            "needs-decomposition",
            "in-progress",
            "in-review",
            "needs-human",
        ],
        "jev_mode": "off",
        "jev_api_key_env": "OPENROUTER_API_KEY",
        "jev_model": "typesafe/jev-1.13",
        "jev_timeout_seconds": 10,
        "jev_gate_low": 0.15,
        "jev_gate_high": 0.85,
        "jev_bands": {"triage": {"needs_decomposition": {"low": 0.35}}},
        "project_dir": "",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


# --- Fenced replies parse like bare ones (#634) ---

_FENCE = "`" * 3
_JSON_TEXT = "Write `run/settings.json` and `fox.jsonl`; `--json` prints `json.loads(line)`"
_FENCED_TEXT = f"{_JSON_TEXT}\n{_FENCE}bash\nfox --json\n{_FENCE}\nand more"
_FENCE_CASES = [
    (parse_triage_response, lambda text: {"verdict": "ready", "reason": text}),
    (parse_duplicate_confirmation, lambda text: {"duplicate": True, "reason": text}),
    (
        parse_file_discovery_response,
        lambda text: {"files_to_modify": [{"path": "src/json_writer.py", "reason": text}]},
    ),
    (
        parse_sub_issue_response,
        lambda text: {"expected_behavior": text, "acceptance_criteria": [text]},
    ),
]


@pytest.mark.parametrize("text", [_JSON_TEXT, _FENCED_TEXT])
@pytest.mark.parametrize(("parse", "build"), _FENCE_CASES)
def test_parsers_fenced_reply_equals_bare_reply(parse, build, text):
    """Regression (#634): fenced replies lost every "json" and broke on an inner fence."""
    reply = build(text)
    expected = reply.get("files_to_modify", reply)
    bare = json.dumps(reply)
    assert parse(bare) == expected
    for info in ("", "json", "JSON"):
        fenced = f"{_FENCE}{info}\n{bare}\n{_FENCE}"
        assert parse(fenced) == expected
        assert parse(f"Here it is:\n{fenced}\nDone.") == expected


# --- Pure function tests: parse_triage_response ---


def test_parse_triage_response_valid_json():
    stdout = json.dumps({"verdict": "ready", "points": 1, "priority": "p1", "reason": "ok"})
    result = parse_triage_response(stdout)
    assert result["verdict"] == "ready"
    assert result["points"] == 1


def test_parse_triage_response_code_fence():
    stdout = '```json\n{"verdict": "rejected", "reason": "vague"}\n```'
    result = parse_triage_response(stdout)
    assert result["verdict"] == "rejected"
    assert result["reason"] == "vague"


def test_parse_triage_response_invalid_json():
    result = parse_triage_response("not json")
    assert result["verdict"] == "rejected"
    assert "Failed to parse" in result["reason"]


def test_parse_triage_response_empty():
    result = parse_triage_response("")
    assert result["verdict"] == "rejected"


# --- Pure function tests: parse_file_discovery_response ---


def test_parse_file_discovery_response_valid():
    data = {"files_to_modify": [{"path": "src/x.py", "reason": "main"}]}
    result = parse_file_discovery_response(json.dumps(data))
    assert len(result) == 1
    assert result[0]["path"] == "src/x.py"


def test_parse_file_discovery_response_code_fence():
    data = {"files_to_modify": [{"path": "src/y.py", "reason": "test"}]}
    stdout = f"```json\n{json.dumps(data)}\n```"
    result = parse_file_discovery_response(stdout)
    assert len(result) == 1


def test_parse_file_discovery_response_invalid():
    assert parse_file_discovery_response("garbage") == []


def test_parse_file_discovery_response_empty():
    assert parse_file_discovery_response("") == []


# --- Pure function tests: validate_discovered_files ---


def test_validate_discovered_files_existing(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "real.py").touch()
    files = [
        {"path": "src/real.py", "reason": "exists"},
        {"path": "src/fake.py", "reason": "missing"},
    ]
    result = validate_discovered_files(files, tmp_path)
    assert len(result) == 1
    assert result[0]["path"] == "src/real.py"


def test_validate_discovered_files_test_files_pass(tmp_path):
    files = [{"path": "tests/test_new.py", "reason": "new test"}]
    result = validate_discovered_files(files, tmp_path)
    assert len(result) == 1


# --- Pure function tests: parse_sub_issue_response ---


def test_parse_sub_issue_response_valid():
    data = {
        "expected_behavior": "works correctly",
        "acceptance_criteria": ["test passes"],
    }
    result = parse_sub_issue_response(json.dumps(data))
    assert result is not None
    assert result["expected_behavior"] == "works correctly"


def test_parse_sub_issue_response_code_fence():
    data = {"expected_behavior": "ok", "acceptance_criteria": []}
    stdout = f"```json\n{json.dumps(data)}\n```"
    result = parse_sub_issue_response(stdout)
    assert result is not None


def test_parse_sub_issue_response_missing_field():
    assert parse_sub_issue_response(json.dumps({"other": "data"})) is None


def test_parse_sub_issue_response_invalid():
    assert parse_sub_issue_response("not json") is None


def test_parse_sub_issue_response_not_dict():
    assert parse_sub_issue_response(json.dumps([1, 2, 3])) is None


# --- Pure function tests: parse_rewritten_body ---


def test_parse_rewritten_body_plain():
    body = "## Summary\nFixed the thing\n\n## Type\nfeature"
    assert parse_rewritten_body(body) == body


def test_parse_rewritten_body_code_fence():
    body = "```markdown\n## Summary\nFixed\n```"
    result = parse_rewritten_body(body)
    assert result is not None
    assert "## Summary" in result


def test_parse_rewritten_body_no_headers():
    assert parse_rewritten_body("Just some text, no headers") is None


def test_parse_rewritten_body_empty():
    assert parse_rewritten_body("") is None


# --- Pure function tests: build_decomposition_comment ---


def test_build_decomposition_comment_basic():
    result = {
        "points": 5,
        "decomposition": [
            {
                "order": 1,
                "title": "Add model",
                "points": 2,
                "depends_on": [],
                "files": ["src/model.py"],
                "why_first": "Foundation",
            },
            {
                "order": 2,
                "title": "Add API",
                "points": 3,
                "depends_on": [1],
                "files": ["src/api.py"],
                "why_after": "Needs model",
            },
        ],
    }
    comment = build_decomposition_comment(result)
    assert "5 points" in comment
    assert "Add model" in comment
    assert "Add API" in comment
    assert "Step 1" in comment
    assert "Foundation" in comment


def test_build_decomposition_comment_no_deps():
    result = {
        "points": 3,
        "decomposition": [
            {
                "order": 1,
                "title": "Step A",
                "points": 3,
                "depends_on": [],
                "files": [],
            },
        ],
    }
    comment = build_decomposition_comment(result)
    assert "—" in comment


# --- Pure function tests: build_sub_issue_summary_comment ---


def test_build_sub_issue_summary_comment():
    comment = build_sub_issue_summary_comment(10, [11, 12, 13])
    assert "#10" in comment
    assert "#11" in comment
    assert "#12" in comment
    assert "#13" in comment
    assert "3 sub-issue(s)" in comment


def test_build_sub_issue_summary_comment_single():
    comment = build_sub_issue_summary_comment(5, [6])
    assert "1 sub-issue(s)" in comment


# --- build_triage_prompt uses cfg values ---


def test_build_triage_prompt_uses_max_story_points():
    cfg = _cfg(max_story_points=3)
    prompt = build_triage_prompt(cfg)
    assert "≤3 points" in prompt
    assert ">3 points" in prompt
    assert "≤2 points" not in prompt


def test_build_triage_prompt_default_threshold():
    cfg = _cfg(max_story_points=2)
    prompt = build_triage_prompt(cfg)
    assert "≤2 points" in prompt
    assert ">2 points" in prompt


def test_build_triage_prompt_uses_verify_cmd():
    cfg = _cfg(verify_cmd="make test")
    prompt = build_triage_prompt(cfg)
    assert "make test" in prompt
    assert "uv run pytest" not in prompt


def test_build_triage_prompt_lists_chore_and_docs_types():
    prompt = build_triage_prompt(_cfg())
    assert "Type (bug/feature/refactor/chore/docs)" in prompt


def test_rewrite_prompt_lists_chore_and_docs_types():
    assert "Type (bug/feature/refactor/chore/docs)" in REWRITE_PROMPT


def test_build_triage_prompt_uses_lint_command():
    cfg = _cfg(lint_command="make lint")
    prompt = build_triage_prompt(cfg)
    assert "make lint" in prompt
    assert "uv run ruff" not in prompt


def test_build_triage_prompt_includes_project_commands_section():
    cfg = _cfg()
    prompt = build_triage_prompt(cfg)
    assert "PROJECT COMMANDS:" in prompt
    assert "Test:" in prompt
    assert "Lint:" in prompt


# --- No bare constants at module level ---


def test_no_module_level_repo_dir():
    import autoloop.triage_issues as mod

    assert not hasattr(mod, "REPO_DIR"), "Module should not import or define REPO_DIR"


def test_no_module_level_log_file():
    import autoloop.triage_issues as mod

    assert not hasattr(mod, "LOG_FILE"), (
        "LOG_FILE should be computed at call time, not module level"
    )


def test_no_bare_repo_constant():
    import autoloop.triage_issues as mod

    assert not hasattr(mod, "REPO"), "Module should not have a bare REPO constant"


def test_no_bare_triage_model_constant():
    import autoloop.triage_issues as mod

    assert not hasattr(mod, "TRIAGE_MODEL"), "Module should not have a bare TRIAGE_MODEL constant"


def test_no_bare_triage_labels_constant():
    import autoloop.triage_issues as mod

    assert not hasattr(mod, "TRIAGE_LABELS"), "Module should not have a bare TRIAGE_LABELS constant"


def test_no_bare_triage_prompt_constant():
    import autoloop.triage_issues as mod

    assert not hasattr(mod, "TRIAGE_PROMPT"), (
        "Module should not have a bare TRIAGE_PROMPT constant; use build_triage_prompt(cfg)"
    )


# --- Subprocess functions use cfg.repo ---


def test_list_untriaged_issues_uses_cfg_repo():
    cfg = _cfg(repo="acme/widgets")
    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = json.dumps([])

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import list_untriaged_issues

        list_untriaged_issues(cfg)

    assert len(calls) == 1
    assert "--repo" in calls[0]
    assert calls[0][calls[0].index("--repo") + 1] == "acme/widgets"


def test_list_untriaged_issues_filters_by_cfg_triage_labels():
    cfg = _cfg(triage_labels=["custom-label"])
    labeled = [
        {
            "number": 1,
            "title": "A",
            "body": "",
            "labels": [{"name": "custom-label"}],
        },
        {"number": 2, "title": "B", "body": "", "labels": []},
    ]

    class FakeResult:
        returncode = 0
        stdout = json.dumps(labeled)

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        from autoloop.triage_issues import list_untriaged_issues

        result = list_untriaged_issues(cfg)

    assert len(result) == 1
    assert result[0]["number"] == 2


def test_list_untriaged_issues_always_skips_review_queue():
    """Regression #522: the Review Queue issue is skipped even if triage_labels omits it."""
    cfg = _cfg(triage_labels=["ready", "rejected"])
    issues = [
        {
            "number": 1,
            "title": "Review Queue",
            "body": "",
            "labels": [{"name": "review-queue"}],
        },
        {"number": 2, "title": "B", "body": "", "labels": []},
    ]

    class FakeResult:
        returncode = 0
        stdout = json.dumps(issues)

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        from autoloop.triage_issues import list_untriaged_issues

        result = list_untriaged_issues(cfg)

    assert [i["number"] for i in result] == [2]


def test_reject_issue_uses_cfg_repo():
    cfg = _cfg(repo="acme/widgets")
    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import reject_issue

        reject_issue(42, "bad issue", cfg)

    assert len(calls) == 2
    for call in calls:
        assert "--repo" in call
        assert call[call.index("--repo") + 1] == "acme/widgets"


def test_approve_issue_uses_cfg_repo():
    cfg = _cfg(repo="acme/widgets")
    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import approve_issue

        approve_issue(42, "p1", "looks good", cfg)

    assert len(calls) == 2
    for call in calls:
        assert "--repo" in call
        assert call[call.index("--repo") + 1] == "acme/widgets"


def test_enrich_issue_with_files_uses_cfg_repo():
    cfg = _cfg(repo="acme/widgets")
    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import enrich_issue_with_files

        enrich_issue_with_files(42, [{"path": "src/x.py", "reason": "main"}], cfg)

    assert len(calls) == 1
    assert "--repo" in calls[0]
    assert calls[0][calls[0].index("--repo") + 1] == "acme/widgets"


def test_apply_rewrite_uses_cfg_repo():
    cfg = _cfg(repo="acme/widgets")
    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import apply_rewrite

        apply_rewrite(42, "new body", cfg)

    assert len(calls) == 3
    for call in calls:
        assert "--repo" in call
        assert call[call.index("--repo") + 1] == "acme/widgets"


def test_create_sub_issues_uses_cfg_repo(monkeypatch):
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    result = {
        "decomposition": [
            {
                "order": 1,
                "title": "Step 1",
                "points": 1,
                "depends_on": [],
                "files": ["src/x.py"],
            },
        ],
    }

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import create_sub_issues

        created = create_sub_issues(10, result, cfg)

    assert len(created) == 1
    gh_calls = [c for c in calls if c[0] == "gh"]
    for call in gh_calls:
        assert "--repo" in call
        assert call[call.index("--repo") + 1] == "acme/widgets"


def test_create_sub_issues_inherits_parent_type(monkeypatch):
    """Sub-issues inherit the parent's issue type instead of hardcoding 'feature'."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    bodies: list[str] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        if cmd[0] == "gh" and cmd[2] == "create":
            body_idx = cmd.index("--body") + 1
            bodies.append(cmd[body_idx])
        return FakeResult()

    result = {
        "decomposition": [
            {
                "order": 1,
                "title": "Step 1",
                "points": 2,
                "depends_on": [],
                "files": ["pyproject.toml"],
            },
        ],
    }

    parent_body = "## Summary\nMigrate to uv\n\n## Type\nrefactor"
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import create_sub_issues

        created = create_sub_issues(10, result, cfg, parent_summary=parent_body)

    assert len(created) == 1
    assert "## Type\nrefactor" in bodies[0]
    assert "## Type\nfeature" not in bodies[0]


def test_create_sub_issues_migration_parent_inherits_refactor(monkeypatch):
    """A migration parent produces sub-issues with type refactor."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    bodies: list[str] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        if cmd[0] == "gh" and cmd[2] == "create":
            body_idx = cmd.index("--body") + 1
            bodies.append(cmd[body_idx])
        return FakeResult()

    result = {
        "decomposition": [
            {
                "order": 1,
                "title": "Step 1",
                "points": 2,
                "depends_on": [],
                "files": ["pyproject.toml"],
            },
        ],
    }

    parent_body = "## Summary\nMigrate backend\n\n## Type\nmigration"
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import create_sub_issues

        created = create_sub_issues(10, result, cfg, parent_summary=parent_body)

    assert len(created) == 1
    assert "## Type\nrefactor" in bodies[0]


# --- Claude calls use cfg.triage_model ---


def test_evaluate_issue_uses_cfg_triage_model(monkeypatch):
    cfg = _cfg(triage_model="opus")
    captured = {}

    def fake_load(repo_dir, tree_paths=()):
        return "src/patina/store.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        captured["model"] = model
        captured["timeout"] = timeout
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "ready",
                    "points": 1,
                    "priority": "p1",
                    "reason": "ok",
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    from autoloop.triage_issues import evaluate_issue

    issue = {"number": 1, "title": "Test", "body": "body"}
    evaluate_issue(issue, cfg, Path("/fake/repo"))

    assert captured["model"] == "opus"
    assert captured["timeout"] == 90


def test_evaluate_issue_uses_cfg_triage_timeout(monkeypatch):
    cfg = _cfg(triage_timeout=45)

    def fake_load(repo_dir, tree_paths=()):
        return "src/patina/store.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    captured = {}

    def fake_run_claude(prompt, model, timeout, **kwargs):
        captured["timeout"] = timeout
        return ClaudeResult(
            json.dumps({"verdict": "ready", "points": 1, "priority": "p1", "reason": "ok"}),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    from autoloop.triage_issues import evaluate_issue

    evaluate_issue({"number": 1, "title": "T", "body": "b"}, cfg, Path("/fake/repo"))
    assert captured["timeout"] == 45


def test_evaluate_issue_uses_cfg_tree_truncation(monkeypatch):
    cfg = _cfg(tree_truncation=10)
    long_tree = "a" * 100

    def fake_load(repo_dir, tree_paths=()):
        return long_tree, "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    captured = {}

    def fake_run_claude(prompt, model, timeout, **kwargs):
        captured["prompt"] = prompt
        return ClaudeResult(
            json.dumps({"verdict": "ready", "points": 1, "priority": "p1", "reason": "ok"}),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    from autoloop.triage_issues import evaluate_issue

    evaluate_issue({"number": 1, "title": "T", "body": "b"}, cfg, Path("/fake/repo"))
    assert "a" * 100 not in captured["prompt"]
    assert "a" * 10 in captured["prompt"]


# --- log_run resolves path at call time ---


def test_log_run_resolves_path_from_data_dir(tmp_path):
    """log_run writes to the given data_dir, not a frozen module-level constant."""
    log_run(1, True, 1, 1.0, 0.01, tmp_path, model="model-a")

    second_dir = tmp_path / "other"
    second_dir.mkdir()
    log_run(2, True, 1, 1.0, 0.01, second_dir, model="model-a")

    log1 = tmp_path / "run_history.jsonl"
    log2 = second_dir / "run_history.jsonl"
    assert log1.exists()
    assert log2.exists()
    assert json.loads(log1.read_text().strip())["issue"] == 1
    assert json.loads(log2.read_text().strip())["issue"] == 2


def test_log_run_writes_jsonl(tmp_path):
    log_run(42, True, 1, 10.0, 0.05, tmp_path, model="model-a")

    log_file = tmp_path / "run_history.jsonl"
    lines = log_file.read_text().strip().split("\n")
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["issue"] == 42
    assert entry["success"] is True


def test_log_run_includes_cache_creation_tokens(tmp_path):
    log_run(42, True, 1, 10.0, 0.05, tmp_path, 1000, 200, 500, 300, model="model-a")

    log_file = tmp_path / "run_history.jsonl"
    entry = json.loads(log_file.read_text().strip())
    assert entry["input_tokens"] == 1000
    assert entry["output_tokens"] == 200
    assert entry["cache_read_tokens"] == 500
    assert entry["cache_creation_tokens"] == 300


def test_log_run_triage_writes_type_and_issues_triaged(tmp_path):
    log_run(0, True, 0, 5.0, 0.10, tmp_path, run_type="triage", issues_triaged=3, model="model-t")

    log_file = tmp_path / "run_history.jsonl"
    entry = json.loads(log_file.read_text().strip())
    assert entry["type"] == "triage"
    assert entry["model"] == "model-t"
    assert entry["issue"] == 0
    assert entry["attempts"] == 0
    assert entry["issues_triaged"] == 3


def test_log_run_default_type_is_implement(tmp_path):
    log_run(1, True, 1, 10.0, 0.05, tmp_path, model="model-a")

    log_file = tmp_path / "run_history.jsonl"
    entry = json.loads(log_file.read_text().strip())
    assert entry["type"] == "implement"
    assert "issues_triaged" not in entry


# --- _merge_steps ---


def test_merge_steps_combines_files():
    a = {"order": 1, "title": "Add X", "points": 2, "files": ["src/a.py"], "why_first": "base"}
    b = {"order": 3, "title": "Add Y", "points": 1, "files": ["src/b.py"], "why_after": "depends"}
    merged = _merge_steps(a, b)
    assert set(merged["files"]) == {"src/a.py", "src/b.py"}
    assert merged["points"] == 3
    assert merged["title"] == "Add X + Add Y"
    assert merged["order"] == 1
    assert merged["depends_on"] == []


def test_merge_steps_deduplicates_shared_files():
    a = {"order": 1, "title": "A", "points": 1, "files": ["f.py", "g.py"]}
    b = {"order": 2, "title": "B", "points": 1, "files": ["f.py"]}
    merged = _merge_steps(a, b)
    assert merged["files"] == ["f.py", "g.py"]


def test_merge_steps_combines_why():
    a = {"order": 2, "title": "A", "points": 1, "files": [], "why_after": "reason A"}
    b = {"order": 3, "title": "B", "points": 1, "files": [], "why_after": "reason B"}
    merged = _merge_steps(a, b)
    assert "reason A" in merged["why_after"]
    assert "reason B" in merged["why_after"]


# --- validate_decomposition ---


def test_validate_decomposition_empty():
    assert validate_decomposition([]) == []


def test_validate_decomposition_single_step():
    steps = [{"order": 1, "title": "Only step", "points": 3, "files": ["a.py"]}]
    result = validate_decomposition(steps)
    assert len(result) == 1
    assert result[0]["title"] == "Only step"


def test_validate_decomposition_merges_shared_files():
    steps = [
        {"order": 1, "title": "Add fixture", "points": 1, "files": ["tests/conftest.py"]},
        {"order": 2, "title": "Add another fixture", "points": 1, "files": ["tests/conftest.py"]},
        {"order": 3, "title": "Unrelated work", "points": 3, "files": ["src/main.py"]},
    ]
    result = validate_decomposition(steps)
    assert len(result) == 2
    conftest_step = [s for s in result if "tests/conftest.py" in s["files"]][0]
    assert conftest_step["points"] == 2


def test_validate_decomposition_shared_file_respects_points_ceiling():
    """Regression #453: steps sharing a file stay split when merging would exceed 5 points."""
    steps = [
        {
            "order": 1,
            "title": "Storage foundation",
            "points": 5,
            "files": ["src/store.py", "src/migrations.py"],
            "depends_on": [],
        },
        {
            "order": 2,
            "title": "Write-path wiring",
            "points": 3,
            "files": ["src/store.py", "src/pipeline.py"],
            "depends_on": [],
        },
    ]
    result = validate_decomposition(steps)
    assert len(result) == 2
    assert [s["title"] for s in result] == ["Storage foundation", "Write-path wiring"]
    assert result[0]["depends_on"] == []
    assert result[1]["depends_on"] == [1]


def test_validate_decomposition_shared_file_small_steps_still_merge():
    steps = [
        {"order": 1, "title": "A", "points": 2, "files": ["src/shared.py"]},
        {"order": 2, "title": "B", "points": 2, "files": ["src/shared.py"]},
    ]
    result = validate_decomposition(steps)
    assert len(result) == 1
    assert result[0]["points"] == 4


def test_validate_decomposition_shared_file_no_cycle_with_existing_dep():
    """An unmerged earlier step that already depends on the later one gets no back-edge."""
    steps = [
        {"order": 1, "title": "A", "points": 4, "files": ["x.py"], "depends_on": [2]},
        {"order": 2, "title": "B", "points": 4, "files": ["x.py"], "depends_on": []},
    ]
    result = validate_decomposition(steps)
    assert len(result) == 2
    assert result[0]["depends_on"] == [2]
    assert result[1]["depends_on"] == []


def test_validate_decomposition_small_step_prefers_neighbor_within_ceiling():
    steps = [
        {"order": 1, "title": "Small base", "points": 2, "files": ["a.py"]},
        {"order": 2, "title": "Tiny", "points": 1, "files": ["b.py"]},
        {"order": 3, "title": "Big", "points": 5, "files": ["c.py"]},
    ]
    result = validate_decomposition(steps)
    assert len(result) == 2
    assert result[0]["points"] == 3
    assert result[1]["points"] == 5


def test_validate_decomposition_small_step_still_absorbed_over_ceiling():
    """With no neighbor under the ceiling, a tiny step is still absorbed (smallest neighbor)."""
    steps = [
        {"order": 1, "title": "Big A", "points": 6, "files": ["a.py"]},
        {"order": 2, "title": "Tiny", "points": 1, "files": ["b.py"]},
        {"order": 3, "title": "Big B", "points": 5, "files": ["c.py"]},
    ]
    result = validate_decomposition(steps)
    assert len(result) == 2
    assert result[0]["title"] == "Big A"
    assert result[1]["title"] == "Big B + Tiny"
    assert result[1]["points"] == 6


def test_validate_decomposition_merges_small_steps():
    steps = [
        {"order": 1, "title": "Tiny fix", "points": 1, "files": ["a.py"]},
        {"order": 2, "title": "Normal work", "points": 3, "files": ["b.py"]},
    ]
    result = validate_decomposition(steps)
    assert len(result) == 1
    assert result[0]["points"] == 4


def test_validate_decomposition_caps_at_max():
    steps = [
        {"order": i, "title": f"Step {i}", "points": 2, "files": [f"file{i}.py"]}
        for i in range(1, 21)
    ]
    result = validate_decomposition(steps, max_sub_issues=12)
    assert len(result) <= 12


def test_validate_decomposition_renumbers_orders():
    steps = [
        {"order": 5, "title": "A", "points": 3, "files": ["a.py"], "depends_on": []},
        {"order": 10, "title": "B", "points": 3, "files": ["b.py"], "depends_on": [5]},
    ]
    result = validate_decomposition(steps)
    assert result[0]["order"] == 1
    assert result[1]["order"] == 2
    assert result[0]["depends_on"] == []
    assert result[1]["depends_on"] == [1]


def test_validate_decomposition_already_valid():
    steps = [
        {"order": 1, "title": "Core module", "points": 3, "files": ["src/core.py"]},
        {"order": 2, "title": "API layer", "points": 3, "files": ["src/api.py"]},
        {"order": 3, "title": "Tests", "points": 2, "files": ["tests/test_core.py"]},
    ]
    result = validate_decomposition(steps)
    assert len(result) == 3
    for i, step in enumerate(result, 1):
        assert step["order"] == i


def test_validate_decomposition_transitive_file_merge():
    steps = [
        {"order": 1, "title": "A", "points": 1, "files": ["x.py", "y.py"]},
        {"order": 2, "title": "B", "points": 1, "files": ["y.py", "z.py"]},
        {"order": 3, "title": "C", "points": 1, "files": ["z.py"]},
    ]
    result = validate_decomposition(steps)
    assert len(result) == 1
    assert set(result[0]["files"]) == {"x.py", "y.py", "z.py"}


def test_validate_decomposition_remaps_deps_after_merge():
    """Dependencies should be remapped to the absorbing step's new index."""
    steps = [
        {"order": 1, "title": "Install packages", "points": 1, "files": ["setup.py"]},
        {"order": 2, "title": "Configure deps", "points": 1, "files": ["setup.py"]},
        {
            "order": 3,
            "title": "Add endpoint",
            "points": 3,
            "files": ["src/api.py"],
            "depends_on": [2],
        },
    ]
    result = validate_decomposition(steps)
    assert len(result) == 2
    api_step = [s for s in result if "src/api.py" in s.get("files", [])][0]
    setup_step = [s for s in result if "setup.py" in s.get("files", [])][0]
    assert setup_step["order"] in api_step["depends_on"]


def test_validate_decomposition_drops_self_references():
    """A step should not depend on itself after a merge."""
    steps = [
        {"order": 1, "title": "Base model", "points": 1, "files": ["src/model.py"]},
        {
            "order": 2,
            "title": "Model validation",
            "points": 1,
            "files": ["src/model.py"],
            "depends_on": [1],
        },
        {"order": 3, "title": "API layer", "points": 3, "files": ["src/api.py"], "depends_on": [2]},
    ]
    result = validate_decomposition(steps)
    for step in result:
        assert step["order"] not in step["depends_on"]


def test_validate_decomposition_preserves_chain():
    """A dependency chain (1 -> 2 -> 3) with no merges should be preserved."""
    steps = [
        {
            "order": 1,
            "title": "Schema migration",
            "points": 3,
            "files": ["db/schema.py"],
            "depends_on": [],
        },
        {
            "order": 2,
            "title": "Data migration",
            "points": 3,
            "files": ["db/migrate.py"],
            "depends_on": [1],
        },
        {
            "order": 3,
            "title": "API update",
            "points": 3,
            "files": ["src/api.py"],
            "depends_on": [2],
        },
    ]
    result = validate_decomposition(steps)
    assert len(result) == 3
    assert result[0]["depends_on"] == []
    assert result[1]["depends_on"] == [1]
    assert result[2]["depends_on"] == [2]


def test_validate_decomposition_remaps_multiple_deps():
    """A step depending on multiple others should have all remapped correctly."""
    steps = [
        {"order": 1, "title": "Step A", "points": 3, "files": ["a.py"], "depends_on": []},
        {"order": 2, "title": "Step B", "points": 3, "files": ["b.py"], "depends_on": []},
        {"order": 3, "title": "Step C", "points": 3, "files": ["c.py"], "depends_on": [1, 2]},
    ]
    result = validate_decomposition(steps)
    assert len(result) == 3
    assert result[2]["depends_on"] == [1, 2]


def test_validate_decomposition_no_internal_metadata_leak():
    """The _original_orders tracking field should not appear in the output."""
    steps = [
        {"order": 1, "title": "A", "points": 3, "files": ["a.py"], "depends_on": []},
        {"order": 2, "title": "B", "points": 3, "files": ["b.py"], "depends_on": [1]},
    ]
    result = validate_decomposition(steps)
    for step in result:
        assert "_original_orders" not in step


def test_validate_decomposition_regression_20_criteria():
    """A 20-criterion spec with 5 logical components should produce 5-10 sub-issues."""
    decomposition = [
        # Component 1: Build system (3 criteria, 1 file)
        {
            "order": 1,
            "title": "Add SDK dependency",
            "points": 1,
            "depends_on": [],
            "files": ["pyproject.toml"],
        },
        {
            "order": 2,
            "title": "Update build config",
            "points": 1,
            "depends_on": [],
            "files": ["pyproject.toml"],
        },
        {
            "order": 3,
            "title": "Add dev dependencies",
            "points": 1,
            "depends_on": [],
            "files": ["pyproject.toml"],
        },
        # Component 2: New module (4 criteria, 1 file)
        {
            "order": 4,
            "title": "Add create_agent function",
            "points": 1,
            "depends_on": [],
            "files": ["src/agents.py"],
        },
        {
            "order": 5,
            "title": "Add run_agent function",
            "points": 1,
            "depends_on": [],
            "files": ["src/agents.py"],
        },
        {
            "order": 6,
            "title": "Add stop_agent function",
            "points": 1,
            "depends_on": [],
            "files": ["src/agents.py"],
        },
        {
            "order": 7,
            "title": "Add list_agents function",
            "points": 1,
            "depends_on": [],
            "files": ["src/agents.py"],
        },
        # Component 3: Integration (2 criteria, 2 files with overlap)
        {
            "order": 8,
            "title": "Wire agent pipeline",
            "points": 1,
            "depends_on": [],
            "files": ["src/pipeline.py"],
        },
        {
            "order": 9,
            "title": "Add error handling",
            "points": 1,
            "depends_on": [],
            "files": ["src/pipeline.py", "src/errors.py"],
        },
        # Component 4: Tests (8 criteria, 3 files)
        {
            "order": 10,
            "title": "Add mock_agent fixture",
            "points": 1,
            "depends_on": [],
            "files": ["tests/conftest.py"],
        },
        {
            "order": 11,
            "title": "Add mock_pipeline fixture",
            "points": 1,
            "depends_on": [],
            "files": ["tests/conftest.py"],
        },
        {
            "order": 12,
            "title": "Test create_agent",
            "points": 1,
            "depends_on": [],
            "files": ["tests/test_agents.py"],
        },
        {
            "order": 13,
            "title": "Test run_agent",
            "points": 1,
            "depends_on": [],
            "files": ["tests/test_agents.py"],
        },
        {
            "order": 14,
            "title": "Test stop_agent",
            "points": 1,
            "depends_on": [],
            "files": ["tests/test_agents.py"],
        },
        {
            "order": 15,
            "title": "Test list_agents",
            "points": 1,
            "depends_on": [],
            "files": ["tests/test_agents.py"],
        },
        {
            "order": 16,
            "title": "Test pipeline wiring",
            "points": 1,
            "depends_on": [],
            "files": ["tests/test_pipeline.py"],
        },
        {
            "order": 17,
            "title": "Test error handling",
            "points": 1,
            "depends_on": [],
            "files": ["tests/test_pipeline.py"],
        },
        # Component 5: Cleanup (3 criteria, no shared files)
        {
            "order": 18,
            "title": "Delete legacy agent module",
            "points": 1,
            "depends_on": [],
            "files": ["src/old_agent.py"],
        },
        {
            "order": 19,
            "title": "Delete legacy pipeline",
            "points": 1,
            "depends_on": [],
            "files": ["src/old_pipeline.py"],
        },
        {
            "order": 20,
            "title": "Update imports",
            "points": 1,
            "depends_on": [],
            "files": ["src/main.py"],
        },
    ]
    result = validate_decomposition(decomposition)
    assert len(result) <= 10, f"Expected ≤10 sub-issues, got {len(result)}"
    assert len(result) >= 5, f"Expected ≥5 sub-issues, got {len(result)}"
    for step in result:
        assert step["points"] >= 2, (
            f"Sub-issue '{step['title']}' is too small ({step['points']} pts)"
        )


# --- Decomposition constraints in triage prompt ---


def test_build_triage_prompt_includes_decomposition_constraints():
    cfg = _cfg()
    prompt = build_triage_prompt(cfg)
    assert "DECOMPOSITION CONSTRAINTS" in prompt
    assert "LOGICAL UNIT OF CHANGE" in prompt
    assert "same file" in prompt
    assert "12 sub-issues" in prompt
    assert "2 story points" in prompt


def test_build_triage_prompt_has_one_size_scale_without_tests():
    prompt = build_triage_prompt(_cfg(max_story_points=5))
    assert "Count only new or changed source lines. Tests, fixtures and docs do not add" in prompt
    assert "number of acceptance criteria or test cases is not a measure of size" in prompt
    for points in (1, 2, 3, 5, 8):
        lines = [
            line for line in prompt.splitlines() if re.match(rf"- {points}\+? points?\b", line)
        ]
        assert len(lines) == 1, points
    assert "150 lines" not in prompt
    assert "only split if clearly separable" not in prompt


@pytest.mark.parametrize(
    ("max_points", "depth", "limit"), [(5, 0, 5), (3, 0, 3), (8, 0, 8), (3, 1, 5), (8, 2, 8)]
)
def test_build_triage_prompt_never_asks_to_split_at_or_below_the_limit(max_points, depth, limit):
    prompt = build_triage_prompt(_cfg(max_story_points=max_points), depth)
    assert set(re.findall(r"≤(\d+) points", prompt)) == {str(limit)}
    assert set(re.findall(r"BUT >(\d+) points", prompt)) == {str(limit)}


def test_build_triage_prompt_states_depth_only_for_a_sub_issue():
    cfg = _cfg(max_story_points=5)
    assert "already one part of a larger issue" not in build_triage_prompt(cfg)
    assert "larger issue that was split (depth 2)" in build_triage_prompt(cfg, 2)
    assert "do that only above 5 points" in build_triage_prompt(cfg, 2)


def test_build_triage_prompt_includes_self_check():
    cfg = _cfg()
    prompt = build_triage_prompt(cfg)
    assert "self-check" in prompt.lower()
    assert "re-decompose" in prompt


# --- decompose_issue uses validate_decomposition ---


def test_decompose_issue_validates_decomposition(monkeypatch):
    """decompose_issue should consolidate micro-issues before creating sub-issues."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    created_titles = []
    calls = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        if cmd[1] == "issue" and cmd[2] == "create":
            title_idx = cmd.index("--title") + 1
            created_titles.append(cmd[title_idx])
        return FakeResult()

    result = {
        "points": 5,
        "decomposition": [
            {
                "order": 1,
                "title": "Fix A",
                "points": 1,
                "depends_on": [],
                "files": ["src/x.py"],
                "why_first": "start",
            },
            {
                "order": 2,
                "title": "Fix B",
                "points": 1,
                "depends_on": [],
                "files": ["src/x.py"],
                "why_after": "same file",
            },
            {
                "order": 3,
                "title": "Fix C",
                "points": 3,
                "depends_on": [],
                "files": ["src/y.py"],
                "why_after": "separate",
            },
        ],
    }

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import decompose_issue

        decompose_issue(10, result, cfg, "parent summary")

    assert len(created_titles) == 2
    merged_title = [t for t in created_titles if "Fix A" in t and "Fix B" in t]
    assert len(merged_title) == 1


# --- fetch_issue_body ---


def test_fetch_issue_body_success():
    cfg = _cfg(repo="acme/widgets")

    class FakeResult:
        returncode = 0
        stdout = json.dumps({"body": "Issue body text here"})

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        result = fetch_issue_body(42, cfg)

    assert result == "Issue body text here"


def test_fetch_issue_body_failure():
    cfg = _cfg(repo="acme/widgets")

    class FakeResult:
        returncode = 1
        stdout = ""

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        result = fetch_issue_body(42, cfg)

    assert result == ""


def test_fetch_issue_body_null_body():
    cfg = _cfg(repo="acme/widgets")

    class FakeResult:
        returncode = 0
        stdout = json.dumps({"body": None})

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        result = fetch_issue_body(42, cfg)

    assert result == ""


# --- _extract_parent_number ---


def test_extract_parent_number_parent_issue():
    assert _extract_parent_number("## Context\nParent issue: #42") == "42"


def test_extract_parent_number_sub_issue():
    assert _extract_parent_number("Sub-issue of #7. Some details.") == "7"


def test_extract_parent_number_prefers_parent_issue():
    body = "Sub-issue of #5.\n## Context\nParent issue: #10"
    assert _extract_parent_number(body) == "10"


def test_extract_parent_number_none():
    assert _extract_parent_number("Just a regular issue.") is None


# --- get_decomposition_depth ---


def test_get_decomposition_depth_root_issue():
    cfg = _cfg()
    issue = {"number": 1, "body": "Just a regular issue body."}
    assert get_decomposition_depth(issue, cfg) == 0


def test_get_decomposition_depth_direct_child():
    cfg = _cfg()
    issue = {"number": 2, "body": "## Context\nParent issue: #1"}

    class FakeResult:
        returncode = 0
        stdout = json.dumps({"body": "Root issue with no parent reference."})

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        assert get_decomposition_depth(issue, cfg) == 1


def test_get_decomposition_depth_direct_child_legacy_marker():
    """Sub-issue of # marker (legacy) is still recognized."""
    cfg = _cfg()
    issue = {"number": 2, "body": "Sub-issue of #1. Some details."}

    class FakeResult:
        returncode = 0
        stdout = json.dumps({"body": "Root issue with no parent reference."})

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        assert get_decomposition_depth(issue, cfg) == 1


def test_get_decomposition_depth_grandchild():
    cfg = _cfg()
    issue = {"number": 3, "body": "## Context\nParent issue: #2"}
    bodies = {
        "2": "## Context\nParent issue: #1",
        "1": "Root issue.",
    }

    class FakeResult:
        def __init__(self, body_text):
            self.returncode = 0
            self.stdout = json.dumps({"body": body_text})

    def fake_run(cmd, **_kwargs):
        num = cmd[cmd.index("view") + 1]
        return FakeResult(bodies.get(num, ""))

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        assert get_decomposition_depth(issue, cfg) == 2


def test_get_decomposition_depth_great_grandchild():
    """Depth 3: walks the full chain, not just one level up."""
    cfg = _cfg()
    issue = {"number": 4, "body": "## Context\nParent issue: #3"}
    bodies = {
        "3": "## Context\nParent issue: #2",
        "2": "## Context\nParent issue: #1",
        "1": "Root issue.",
    }

    class FakeResult:
        def __init__(self, body_text):
            self.returncode = 0
            self.stdout = json.dumps({"body": body_text})

    def fake_run(cmd, **_kwargs):
        num = cmd[cmd.index("view") + 1]
        return FakeResult(bodies.get(num, ""))

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        assert get_decomposition_depth(issue, cfg) == 3


def test_get_decomposition_depth_no_body():
    cfg = _cfg()
    issue = {"number": 1, "body": None}
    assert get_decomposition_depth(issue, cfg) == 0


def test_get_decomposition_depth_cycle_protection():
    """Circular parent references don't cause infinite loop."""
    cfg = _cfg()
    issue = {"number": 2, "body": "## Context\nParent issue: #1"}

    class FakeResult:
        returncode = 0
        stdout = json.dumps({"body": "## Context\nParent issue: #2"})

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        depth = get_decomposition_depth(issue, cfg)
        assert depth == 2


# --- triage_issue caps depth ---


def test_triage_issue_caps_depth_2_routes_to_needs_human(monkeypatch):
    """A depth-2 sub-issue with needs-decomposition verdict should be labeled needs-human."""
    cfg = _cfg()

    def fake_load(repo_dir, tree_paths=()):
        return "src/module.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "needs-decomposition",
                    "points": 8,
                    "priority": "p1",
                    "reason": "large issue",
                    "decomposition": [
                        {"order": 1, "title": "Part A", "points": 4, "depends_on": [], "files": []},
                        {"order": 2, "title": "Part B", "points": 4, "depends_on": [], "files": []},
                    ],
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    def fake_get_depth(issue, cfg):
        return 2

    monkeypatch.setattr("autoloop.triage_issues.get_decomposition_depth", fake_get_depth)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    ctx = _mock_ctx()
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, {"number": 5, "title": "Test", "body": "Sub-issue of #3."}, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("needs-human" in c[c.index("--add-label") + 1] for c in label_calls)
    comment_calls = [c for c in calls if "comment" in c]
    assert any("decomposition depth" in c[-1] for c in comment_calls)
    create_calls = [c for c in calls if "create" in c]
    assert len(create_calls) == 0


def test_triage_issue_caps_depth_1_small_points_routes_to_ready(monkeypatch):
    """A depth-1 sub-issue with <=5 points should be approved instead of decomposed."""
    cfg = _cfg()

    def fake_load(repo_dir, tree_paths=()):
        return "src/module.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "needs-decomposition",
                    "points": 5,
                    "priority": "p1",
                    "reason": "medium issue",
                    "decomposition": [
                        {"order": 1, "title": "Part A", "points": 3, "depends_on": [], "files": []},
                        {"order": 2, "title": "Part B", "points": 2, "depends_on": [], "files": []},
                    ],
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    def fake_get_depth(issue, cfg):
        return 1

    monkeypatch.setattr("autoloop.triage_issues.get_decomposition_depth", fake_get_depth)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    ctx = _mock_ctx()
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, {"number": 6, "title": "Test", "body": "Sub-issue of #1."}, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("ready" in c[c.index("--add-label") + 1] for c in label_calls)
    create_calls = [c for c in calls if "create" in c]
    assert len(create_calls) == 0
    comment_bodies = [c[c.index("--body") + 1] for c in calls if "comment" in c]
    assert any("approved at depth 1" in b.lower() for b in comment_bodies)
    assert any("sub-issue size limit is 5 points" in b for b in comment_bodies)


def _triage_with_verdict(monkeypatch, points, body, parents=None, **cfg_kwargs):
    """Triage an issue the model wants to split. Return its labels, comments, sub-issues, prompt."""
    monkeypatch.setattr(
        "autoloop.triage_issues.load_project_context", lambda *_a, **_k: ("", "# CLAUDE.md")
    )
    prompts = []
    verdict = {"verdict": "needs-decomposition", "priority": "p1", "reason": "medium — über"}
    if points is not None:
        verdict["points"] = points

    def fake_run_claude(prompt, *_a, **_k):
        prompts.append(prompt)
        return ClaudeResult(json.dumps(verdict), 0.01, 100, 50, 0, 0, True)

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)
    monkeypatch.setattr(
        "autoloop.triage_issues.fetch_issue_body", lambda n, _cfg: (parents or {}).get(int(n), "")
    )
    split = []
    monkeypatch.setattr("autoloop.triage_issues.decompose_issue", lambda *a, **k: split.append(a))
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    from autoloop.triage_issues import triage_issue

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        triage_issue(_mock_ctx(), {"number": 9, "title": "Jump", "body": body}, _cfg(**cfg_kwargs))
    labels = [c[c.index("--add-label") + 1] for c in calls if "--add-label" in c]
    comments = [c[c.index("--body") + 1] for c in calls if "comment" in c]
    return labels, comments, split, prompts[0]


@pytest.mark.parametrize(
    ("depth", "parents"),
    [
        (1, {}),
        (2, {8: "Sub-issue of #7."}),
        (3, {8: "Sub-issue of #7.", 7: "Parent issue: #6"}),
    ],
)
def test_five_point_sub_issue_is_approved_at_any_depth(monkeypatch, depth, parents):
    """Regression (#702): at the depth limit, 5 points went to needs-human instead of ready."""
    body = "Sub-issue of #8.\n\nThe quick brown fox — über."
    labels, comments, split, prompt = _triage_with_verdict(monkeypatch, 5, body, parents)

    assert any("ready" in label for label in labels)
    assert not any("needs-human" in label for label in labels)
    assert any(f"Approved at depth {depth}" in c for c in comments)
    assert split == []
    assert f"larger issue that was split (depth {depth})" in prompt


@pytest.mark.parametrize("points", [8, None])
def test_large_or_unsized_sub_issue_at_the_depth_limit_needs_a_human(monkeypatch, points):
    parents = {8: "Sub-issue of #7."}
    labels, comments, split, _ = _triage_with_verdict(
        monkeypatch, points, "Sub-issue of #8.", parents
    )

    assert any("needs-human" in label for label in labels)
    assert not any("ready" in label for label in labels)
    assert any("decomposition depth 2 >= max 2" in c for c in comments)
    assert split == []


def test_root_issue_keeps_the_limit_from_its_own_config(monkeypatch):
    labels, _, split, prompt = _triage_with_verdict(
        monkeypatch, 5, "The quick brown fox.", max_story_points=3
    )

    assert len(split) == 1
    assert labels == []
    assert "≤3 points" in prompt
    assert "already one part of a larger issue" not in prompt


def test_triage_issue_allows_decomposition_depth_0(monkeypatch):
    """A root issue (depth 0) should still be decomposed normally."""
    cfg = _cfg()

    def fake_load(repo_dir, tree_paths=()):
        return "src/module.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "needs-decomposition",
                    "points": 8,
                    "priority": "p1",
                    "reason": "large issue",
                    "decomposition": [
                        {"order": 1, "title": "Part A", "points": 4, "depends_on": [], "files": []},
                        {"order": 2, "title": "Part B", "points": 4, "depends_on": [], "files": []},
                    ],
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    def fake_get_depth(issue, cfg):
        return 0

    monkeypatch.setattr("autoloop.triage_issues.get_decomposition_depth", fake_get_depth)
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    ctx = _mock_ctx()
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, {"number": 7, "title": "Test", "body": "Root issue."}, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("needs-decomposition" in c[c.index("--add-label") + 1] for c in label_calls)


def test_triage_issue_custom_max_decomposition_depth(monkeypatch):
    """max_decomposition_depth=3 allows depth-2 to decompose, blocks depth-3."""
    cfg = _cfg(max_decomposition_depth=3)

    def fake_load(repo_dir, tree_paths=()):
        return "src/module.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "needs-decomposition",
                    "points": 8,
                    "priority": "p1",
                    "reason": "large issue",
                    "decomposition": [
                        {"order": 1, "title": "Part A", "points": 4, "depends_on": [], "files": []},
                        {"order": 2, "title": "Part B", "points": 4, "depends_on": [], "files": []},
                    ],
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    # depth 2 < max 3: should decompose
    monkeypatch.setattr("autoloop.triage_issues.get_decomposition_depth", lambda issue, cfg: 2)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    ctx = _mock_ctx()
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, {"number": 8, "title": "Test", "body": "Depth-2 issue."}, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("needs-decomposition" in c[c.index("--add-label") + 1] for c in label_calls)

    # depth 3 >= max 3: should label needs-human
    calls.clear()
    monkeypatch.setattr("autoloop.triage_issues.get_decomposition_depth", lambda issue, cfg: 3)

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        triage_issue(ctx, {"number": 9, "title": "Test", "body": "Depth-3 issue."}, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("needs-human" in c[c.index("--add-label") + 1] for c in label_calls)


def test_sub_issues_reference_immediate_parent(monkeypatch):
    """Sub-issues must reference their immediate parent, not the root ancestor."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/200"

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    result = {
        "points": 5,
        "decomposition": [
            {
                "order": 1,
                "title": "Step 1",
                "points": 3,
                "depends_on": [],
                "files": ["src/a.py"],
            },
        ],
    }

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import create_sub_issues

        created = create_sub_issues(126, result, cfg, parent_summary="Fix depth issue")

    assert len(created) == 1
    create_calls = [c for c in calls if "create" in c]
    assert len(create_calls) == 1
    body = create_calls[0][create_calls[0].index("--body") + 1]
    assert "Parent issue: #126" in body
    assert "Sub-issue of #126" in body


# --- decompose_issue closes parent ---


def test_decompose_issue_closes_parent_after_children(monkeypatch):
    """decompose_issue should close the parent issue after filing sub-issues."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    result = {
        "points": 5,
        "decomposition": [
            {
                "order": 1,
                "title": "Step 1",
                "points": 3,
                "depends_on": [],
                "files": ["src/a.py"],
            },
            {
                "order": 2,
                "title": "Step 2",
                "points": 2,
                "depends_on": [],
                "files": ["src/b.py"],
            },
        ],
    }

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import decompose_issue

        decompose_issue(10, result, cfg, "parent summary")

    close_calls = [c for c in calls if c[0] == "gh" and "close" in c]
    assert len(close_calls) == 1
    close_cmd = close_calls[0]
    assert "10" in close_cmd
    assert "--repo" in close_cmd
    assert close_cmd[close_cmd.index("--repo") + 1] == "acme/widgets"
    comment_idx = close_cmd.index("--comment") + 1
    assert "Decomposed into" in close_cmd[comment_idx]
    assert "sub-issues" in close_cmd[comment_idx]


# --- SUB_ISSUE_PROMPT uses project commands ---


def test_decompose_issue_collapsed_to_one_approves_instead(monkeypatch):
    """When validation merges all steps into 1, decompose_issue should approve the parent."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = ""

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    result = {
        "points": 5,
        "priority": "p1",
        "reason": "large issue",
        "decomposition": [
            {
                "order": 1,
                "title": "Fix A",
                "points": 1,
                "depends_on": [],
                "files": ["src/x.py"],
            },
            {
                "order": 2,
                "title": "Fix B",
                "points": 1,
                "depends_on": [],
                "files": ["src/x.py"],
            },
        ],
    }

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import decompose_issue

        decompose_issue(10, result, cfg, "parent summary")

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert len(label_calls) == 1
    label_value = label_calls[0][label_calls[0].index("--add-label") + 1]
    assert "ready" in label_value
    assert "p1" in label_value
    assert "needs-decomposition" not in label_value

    comment_calls = [c for c in calls if "comment" in c and "--body" in c]
    assert len(comment_calls) == 1
    body = comment_calls[0][comment_calls[0].index("--body") + 1]
    assert "collapsed to a single unit" in body

    create_calls = [c for c in calls if "create" in c]
    assert len(create_calls) == 0

    close_calls = [c for c in calls if "close" in c]
    assert len(close_calls) == 0


def test_decompose_issue_collapsed_uses_default_priority(monkeypatch):
    """When result has no priority, collapsed decomposition defaults to p2."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = ""

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    result = {
        "points": 5,
        "decomposition": [
            {"order": 1, "title": "All work", "points": 1, "depends_on": [], "files": ["a.py"]},
            {"order": 2, "title": "Same file", "points": 1, "depends_on": [], "files": ["a.py"]},
        ],
    }

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import decompose_issue

        decompose_issue(10, result, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    label_value = label_calls[0][label_calls[0].index("--add-label") + 1]
    assert "p2" in label_value


def test_decompose_issue_two_steps_still_decomposes(monkeypatch):
    """When validation keeps 2+ steps, decompose_issue should proceed normally."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    result = {
        "points": 5,
        "decomposition": [
            {
                "order": 1,
                "title": "Step 1",
                "points": 3,
                "depends_on": [],
                "files": ["src/a.py"],
            },
            {
                "order": 2,
                "title": "Step 2",
                "points": 2,
                "depends_on": [],
                "files": ["src/b.py"],
            },
        ],
    }

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import decompose_issue

        decompose_issue(10, result, cfg, "parent summary")

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("needs-decomposition" in c[c.index("--add-label") + 1] for c in label_calls)

    create_calls = [c for c in calls if "create" in c]
    assert len(create_calls) == 2


def test_triage_issue_collapsed_decomposition_routes_to_ready(monkeypatch):
    """End-to-end: triage_issue with decomposition that collapses to 1 step."""
    cfg = _cfg()

    def fake_load(repo_dir, tree_paths=()):
        return "src/module.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "needs-decomposition",
                    "points": 5,
                    "priority": "p1",
                    "reason": "needs splitting",
                    "decomposition": [
                        {
                            "order": 1,
                            "title": "Part A",
                            "points": 1,
                            "depends_on": [],
                            "files": ["src/shared.py"],
                        },
                        {
                            "order": 2,
                            "title": "Part B",
                            "points": 1,
                            "depends_on": [],
                            "files": ["src/shared.py"],
                        },
                        {
                            "order": 3,
                            "title": "Part C",
                            "points": 1,
                            "depends_on": [],
                            "files": ["src/shared.py"],
                        },
                    ],
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    def fake_get_depth(issue, cfg):
        return 0

    monkeypatch.setattr("autoloop.triage_issues.get_decomposition_depth", fake_get_depth)
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = ""

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    ctx = _mock_ctx()
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, {"number": 42, "title": "Big issue", "body": "Root issue."}, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("ready" in c[c.index("--add-label") + 1] for c in label_calls)
    assert not any("needs-decomposition" in c[c.index("--add-label") + 1] for c in label_calls)

    create_calls = [c for c in calls if "create" in c]
    assert len(create_calls) == 0

    close_calls = [c for c in calls if "close" in c]
    assert len(close_calls) == 0

    comment_calls = [c for c in calls if "comment" in c and "--body" in c]
    body_texts = [c[c.index("--body") + 1] for c in comment_calls]
    assert any("collapsed to a single unit" in b for b in body_texts)


# --- SUB_ISSUE_PROMPT uses project commands ---


def test_sub_issue_prompt_has_no_hardcoded_python_commands():
    assert "uv run pytest" not in SUB_ISSUE_PROMPT
    assert "uv run ruff" not in SUB_ISSUE_PROMPT


def test_sub_issue_prompt_includes_verify_and_lint_placeholders():
    assert "{verify_cmd}" in SUB_ISSUE_PROMPT
    assert "{lint_cmd}" in SUB_ISSUE_PROMPT


def test_sub_issue_prompt_renders_with_node_commands():
    rendered = SUB_ISSUE_PROMPT.format(
        parent_number=1,
        parent_summary="Parent summary",
        step_title="Add widget",
        step_files="src/widget.ts",
        step_reason="core module",
        verify_cmd="npm run build",
        lint_cmd="",
    )
    assert "npm run build" in rendered
    assert "uv run pytest" not in rendered
    assert "uv run ruff" not in rendered


def test_sub_issue_prompt_renders_with_python_commands():
    rendered = SUB_ISSUE_PROMPT.format(
        parent_number=1,
        parent_summary="Parent summary",
        step_title="Add parser",
        step_files="src/parser.py",
        step_reason="core module",
        verify_cmd="uv run pytest",
        lint_cmd="uv run ruff check && uv run ruff format --check",
    )
    assert "uv run pytest" in rendered
    assert "uv run ruff check" in rendered


def test_suggest_sub_issue_fields_passes_project_commands(monkeypatch):
    cfg = _cfg(verify_cmd="npm test", lint_command="eslint .")
    captured = {}

    def fake_run_claude(prompt, model, timeout, **kwargs):
        captured["prompt"] = prompt
        return ClaudeResult(
            json.dumps(
                {
                    "expected_behavior": "works",
                    "acceptance_criteria": ["tests pass"],
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)
    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/claude")

    step = {"title": "Add feature", "files": ["src/app.js"], "why_first": "needed"}
    suggest_sub_issue_fields(10, "parent summary", step, cfg)

    assert "npm test" in captured["prompt"]
    assert "eslint ." in captured["prompt"]
    assert "uv run pytest" not in captured["prompt"]
    assert "uv run ruff" not in captured["prompt"]


# --- _extract_files_from_body ---


def test_extract_files_from_body_basic():
    body = "## Summary\nDo stuff\n\n## Files to Modify\n- src/config.py\n- tests/test_config.py\n\n## Expected Behavior\nIt works"
    result = _extract_files_from_body(body)
    assert result == ["src/config.py", "tests/test_config.py"]


def test_extract_files_from_body_backtick_paths():
    body = "## Files to Modify\n- `src/main.py`\n- `tests/test_main.py`\n\n## Type\nfeature"
    result = _extract_files_from_body(body)
    assert result == ["src/main.py", "tests/test_main.py"]


def test_extract_files_from_body_unknown():
    body = "## Files to Modify\nUnknown\n\n## Expected Behavior\nIt works"
    assert _extract_files_from_body(body) == []


def test_extract_files_from_body_no_section():
    body = "## Summary\nJust a summary\n\n## Expected Behavior\nIt works"
    assert _extract_files_from_body(body) == []


def test_extract_files_from_body_empty():
    assert _extract_files_from_body("") == []


def test_extract_files_from_body_at_end_of_body():
    body = "## Summary\nStuff\n\n## Files to Modify\n- src/app.py"
    result = _extract_files_from_body(body)
    assert result == ["src/app.py"]


# --- _extract_keywords ---


def test_extract_keywords_basic():
    result = _extract_keywords("add review_model field to AutoLoopConfig")
    assert "review_model" in result
    assert "autoloopconfig" in result
    assert "field" in result


def test_extract_keywords_filters_stopwords():
    result = _extract_keywords("add fix update remove the config")
    assert "add" not in result
    assert "fix" not in result
    assert "update" not in result
    assert "remove" not in result
    assert "config" in result


def test_extract_keywords_filters_short_words():
    result = _extract_keywords("go to do it on")
    assert len(result) == 0


def test_extract_keywords_empty():
    assert _extract_keywords("") == set()


def test_extract_keywords_underscored_identifiers():
    result = _extract_keywords("test_gate_skip_types config fields")
    assert "test_gate_skip_types" in result
    assert "config" in result
    assert "fields" in result


def test_extract_keywords_filters_generic_component_words():
    """Regression for #433: component/verb words appear in many unrelated titles."""
    generic = ["doctor", "implement", "eval", "triage", "fix", "feat", "add", "run", "check"]
    result = _extract_keywords(" ".join(generic + ["test", "autoloop", "stale", "worktree"]))
    assert result == {"stale", "worktree"}


# --- detect_duplicate_issues ---


def test_detect_duplicate_file_and_keyword_overlap():
    existing = [
        {
            "number": 89,
            "title": "add review_model and test_gate_skip_types config fields",
            "body": "## Files to Modify\n- src/autoloop/config.py\n- tests/test_config.py\n\n## Type\nfeature",
        },
    ]
    result = detect_duplicate_issues(
        "add review_model config field to AutoLoopConfig and TOML loader",
        ["src/autoloop/config.py"],
        existing,
    )
    assert len(result) == 1
    assert result[0]["number"] == 89
    assert "src/autoloop/config.py" in result[0]["reason"]
    assert "review_model" in result[0]["reason"]


def test_detect_duplicate_keyword_only_high_overlap():
    existing = [
        {
            "number": 50,
            "title": "implement mutation_gate verification in pipeline",
            "body": "## Files to Modify\n- src/other.py\n\n## Type\nfeature",
        },
    ]
    result = detect_duplicate_issues(
        "mutation_gate verification pipeline integration",
        ["src/different.py"],
        existing,
    )
    assert len(result) == 1
    assert result[0]["number"] == 50
    assert "shared keywords" in result[0]["reason"]


def test_detect_duplicate_no_overlap():
    existing = [
        {
            "number": 10,
            "title": "refactor database connection pooling",
            "body": "## Files to Modify\n- src/db.py\n\n## Type\nrefactor",
        },
    ]
    result = detect_duplicate_issues(
        "add review_model config field",
        ["src/autoloop/config.py"],
        existing,
    )
    assert result == []


def test_detect_duplicate_file_only_no_keyword_no_match():
    existing = [
        {
            "number": 20,
            "title": "refactor database connection pooling",
            "body": "## Files to Modify\n- src/autoloop/config.py\n\n## Type\nrefactor",
        },
    ]
    result = detect_duplicate_issues(
        "add review_model config field",
        ["src/autoloop/config.py"],
        existing,
    )
    assert result == []


def test_detect_duplicate_shared_file_and_generic_word_not_flagged():
    """Regression for #433: one shared file plus the word "doctor" is not a duplicate."""
    existing = [
        {
            "number": 412,
            "title": "feat: doctor checks run_claude gets merged settings",
            "body": "## Files to Modify\n- src/autoloop/doctor.py\n- tests/test_doctor.py",
        },
    ]
    result = detect_duplicate_issues(
        "fix: doctor reports missing gh scopes",
        ["src/autoloop/doctor.py", "tests/test_doctor.py"],
        existing,
    )
    assert result == []


def test_detect_duplicate_shared_file_and_one_specific_word_not_flagged():
    existing = [
        {
            "number": 30,
            "title": "prune stale branches after merge",
            "body": "## Files to Modify\n- src/autoloop/prune.py",
        },
    ]
    result = detect_duplicate_issues(
        "prune ignores locked directories",
        ["src/autoloop/prune.py"],
        existing,
    )
    assert result == []


def test_detect_duplicate_shared_file_and_two_specific_words_flagged():
    existing = [
        {
            "number": 31,
            "title": "fix: clean up stale worktree after failed run",
            "body": "## Files to Modify\n- src/autoloop/implement_issue.py",
        },
    ]
    result = detect_duplicate_issues(
        "implement: remove stale worktree before branching",
        ["src/autoloop/implement_issue.py"],
        existing,
    )
    assert len(result) == 1
    assert result[0]["number"] == 31
    assert "src/autoloop/implement_issue.py" in result[0]["reason"]
    assert "stale, worktree" in result[0]["reason"]


def test_detect_duplicate_empty_existing():
    result = detect_duplicate_issues("add some feature", ["src/main.py"], [])
    assert result == []


def test_detect_duplicate_multiple_matches():
    existing = [
        {
            "number": 10,
            "title": "add review_model config field",
            "body": "## Files to Modify\n- src/config.py\n\n## Type\nfeature",
        },
        {
            "number": 11,
            "title": "add review_model to TOML loader",
            "body": "## Files to Modify\n- src/config.py\n\n## Type\nfeature",
        },
    ]
    result = detect_duplicate_issues(
        "add review_model config to TOML loader",
        ["src/config.py"],
        existing,
    )
    assert len(result) == 2
    numbers = {d["number"] for d in result}
    assert numbers == {10, 11}


# --- list_issues_with_labels ---


def test_list_issues_with_labels_uses_cfg_repo():
    cfg = _cfg(repo="acme/widgets")
    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = json.dumps([])

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import list_issues_with_labels

        list_issues_with_labels(cfg, ["ready", "in-progress"])

    assert len(calls) == 2
    for call in calls:
        assert "--repo" in call
        assert call[call.index("--repo") + 1] == "acme/widgets"
        assert "--label" in call


def test_list_issues_with_labels_deduplicates():
    cfg = _cfg(repo="acme/widgets")

    issue_a = {"number": 1, "title": "A", "body": "", "labels": [{"name": "ready"}]}
    issue_b = {"number": 2, "title": "B", "body": "", "labels": [{"name": "in-progress"}]}

    def fake_run(cmd, **_kwargs):
        label_idx = cmd.index("--label") + 1
        label = cmd[label_idx]

        class FakeResult:
            returncode = 0

        if label == "ready":
            FakeResult.stdout = json.dumps([issue_a, issue_b])
        else:
            FakeResult.stdout = json.dumps([issue_b])
        return FakeResult()

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import list_issues_with_labels

        result = list_issues_with_labels(cfg, ["ready", "in-progress"])

    assert len(result) == 2
    numbers = {i["number"] for i in result}
    assert numbers == {1, 2}


def test_list_issues_with_labels_handles_failure():
    cfg = _cfg(repo="acme/widgets")

    class FakeResult:
        returncode = 1
        stdout = ""

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        from autoloop.triage_issues import list_issues_with_labels

        result = list_issues_with_labels(cfg, ["ready"])

    assert result == []


# --- flag_duplicate ---


def test_flag_duplicate_uses_cfg_repo():
    cfg = _cfg(repo="acme/widgets")
    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import flag_duplicate

        flag_duplicate(
            42,
            [{"number": 89, "reason": "both target `src/config.py` and describe review_model"}],
            cfg,
        )

    assert len(calls) == 2
    for call in calls:
        assert "--repo" in call
        assert call[call.index("--repo") + 1] == "acme/widgets"

    edit_call = [c for c in calls if "edit" in c][0]
    assert "needs-human" in edit_call[edit_call.index("--add-label") + 1]

    comment_call = [c for c in calls if "comment" in c][0]
    body = comment_call[comment_call.index("--body") + 1]
    assert "potential duplicate" in body.lower()
    assert "#89" in body


# --- triage_issue duplicate detection integration ---


def test_triage_issue_detects_duplicate_routes_to_needs_human(monkeypatch):
    """When a ready issue overlaps with an existing ready issue, route to needs-human."""
    cfg = _cfg()

    def fake_load(repo_dir, tree_paths=()):
        return "src/autoloop/config.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "ready",
                    "points": 2,
                    "priority": "p1",
                    "reason": "template complete and feasible",
                    "files_missing": False,
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    existing_issue = {
        "number": 89,
        "title": "add review_model and test_gate_skip_types config fields",
        "body": "## Files to Modify\n- src/autoloop/config.py\n\n## Type\nfeature",
        "labels": [{"name": "ready"}],
    }

    def fake_list_labeled(cfg, labels):
        return [existing_issue]

    monkeypatch.setattr("autoloop.triage_issues.list_issues_with_labels", fake_list_labeled)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    candidate = {
        "number": 92,
        "title": "add review_model config field to AutoLoopConfig and TOML loader",
        "body": "## Files to Modify\n- src/autoloop/config.py\n\n## Type\nfeature",
    }

    ctx = _mock_ctx()
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, candidate, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("needs-human" in c[c.index("--add-label") + 1] for c in label_calls)
    assert not any("ready" in c[c.index("--add-label") + 1] for c in label_calls)

    comment_calls = [c for c in calls if "comment" in c and "--body" in c]
    body_texts = [c[c.index("--body") + 1] for c in comment_calls]
    assert any("duplicate" in b.lower() for b in body_texts)
    assert any("#89" in b for b in body_texts)


def test_triage_issue_no_duplicate_approves_normally(monkeypatch):
    """When no duplicate exists, a ready issue is approved as usual."""
    cfg = _cfg()

    def fake_load(repo_dir, tree_paths=()):
        return "src/autoloop/config.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "ready",
                    "points": 2,
                    "priority": "p1",
                    "reason": "template complete and feasible",
                    "files_missing": False,
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    def fake_list_labeled(cfg, labels):
        return []

    monkeypatch.setattr("autoloop.triage_issues.list_issues_with_labels", fake_list_labeled)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    candidate = {
        "number": 99,
        "title": "detect duplicate issues at triage",
        "body": "## Files to Modify\n- src/autoloop/triage_issues.py\n\n## Type\nfeature",
    }

    ctx = _mock_ctx()
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, candidate, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("ready" in c[c.index("--add-label") + 1] for c in label_calls)
    assert not any("needs-human" in c[c.index("--add-label") + 1] for c in label_calls)


def test_triage_issue_duplicate_check_excludes_self(monkeypatch):
    """The candidate issue should not be flagged as a duplicate of itself."""
    cfg = _cfg()

    def fake_load(repo_dir, tree_paths=()):
        return "src/autoloop/config.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "ready",
                    "points": 2,
                    "priority": "p1",
                    "reason": "ok",
                    "files_missing": False,
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    candidate = {
        "number": 99,
        "title": "add review_model config field",
        "body": "## Files to Modify\n- src/autoloop/config.py\n\n## Type\nfeature",
    }

    def fake_list_labeled(cfg, labels):
        return [
            {
                "number": 99,
                "title": "add review_model config field",
                "body": "## Files to Modify\n- src/autoloop/config.py\n\n## Type\nfeature",
                "labels": [{"name": "ready"}],
            },
        ]

    monkeypatch.setattr("autoloop.triage_issues.list_issues_with_labels", fake_list_labeled)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    ctx = _mock_ctx()
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, candidate, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("ready" in c[c.index("--add-label") + 1] for c in label_calls)
    assert not any("needs-human" in c[c.index("--add-label") + 1] for c in label_calls)


def test_triage_issue_uses_discovered_files_for_duplicate_check(monkeypatch):
    """Discovered files from file discovery should be used in duplicate detection."""
    cfg = _cfg()

    def fake_load(repo_dir, tree_paths=()):
        return "src/autoloop/config.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "ready",
                    "points": 2,
                    "priority": "p1",
                    "reason": "ok",
                    "files_missing": True,
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    def fake_discover(issue, cfg, repo_dir):
        return [{"path": "src/autoloop/config.py", "reason": "main"}], ClaudeResult(
            "ok", 0.01, 50, 25, 0, 0, True
        )

    monkeypatch.setattr("autoloop.triage_issues.discover_files", fake_discover)

    existing_issue = {
        "number": 89,
        "title": "add review_model config fields",
        "body": "## Files to Modify\n- src/autoloop/config.py\n\n## Type\nfeature",
        "labels": [{"name": "ready"}],
    }

    def fake_list_labeled(cfg, labels):
        return [existing_issue]

    monkeypatch.setattr("autoloop.triage_issues.list_issues_with_labels", fake_list_labeled)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    candidate = {
        "number": 92,
        "title": "add review_model config to TOML loader",
        "body": "",
    }

    ctx = _mock_ctx()
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, candidate, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("needs-human" in c[c.index("--add-label") + 1] for c in label_calls)


def test_triage_issue_excludes_sibling_sub_issues_from_duplicate_check(monkeypatch):
    """Sub-issues sharing a parent should not flag each other as duplicates."""
    cfg = _cfg()

    def fake_load(repo_dir, tree_paths=()):
        return "src/autoloop/config.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "ready",
                    "points": 2,
                    "priority": "p1",
                    "reason": "template complete",
                    "files_missing": False,
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    sibling_issue = {
        "number": 310,
        "title": "thread RepoContext through config.py",
        "body": (
            "## Files to Modify\n- src/autoloop/config.py\n\n## Type\nrefactor\n\n"
            "## Context\nParent issue: #300\nSub-issue of #300."
        ),
        "labels": [{"name": "ready"}],
    }

    def fake_list_labeled(cfg, labels):
        return [sibling_issue]

    monkeypatch.setattr("autoloop.triage_issues.list_issues_with_labels", fake_list_labeled)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    candidate = {
        "number": 311,
        "title": "thread RepoContext through triage_issues.py and config.py",
        "body": (
            "## Files to Modify\n- src/autoloop/config.py\n- src/autoloop/triage_issues.py\n\n"
            "## Type\nrefactor\n\n## Context\nParent issue: #300\nSub-issue of #300."
        ),
    }

    ctx = _mock_ctx()
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, candidate, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("ready" in c[c.index("--add-label") + 1] for c in label_calls)
    assert not any("needs-human" in c[c.index("--add-label") + 1] for c in label_calls)


def test_triage_issue_genuine_duplicate_still_fires_without_shared_parent(monkeypatch):
    """Issues with no shared parent that overlap should still be flagged as duplicates."""
    cfg = _cfg()

    def fake_load(repo_dir, tree_paths=()):
        return "src/autoloop/config.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "ready",
                    "points": 2,
                    "priority": "p1",
                    "reason": "template complete",
                    "files_missing": False,
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    existing_issue = {
        "number": 50,
        "title": "thread RepoContext through config.py",
        "body": (
            "## Files to Modify\n- src/autoloop/config.py\n\n## Type\nrefactor\n\n"
            "## Context\nParent issue: #40"
        ),
        "labels": [{"name": "ready"}],
    }

    def fake_list_labeled(cfg, labels):
        return [existing_issue]

    monkeypatch.setattr("autoloop.triage_issues.list_issues_with_labels", fake_list_labeled)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    candidate = {
        "number": 60,
        "title": "thread RepoContext through config.py",
        "body": (
            "## Files to Modify\n- src/autoloop/config.py\n\n## Type\nrefactor\n\n"
            "## Context\nParent issue: #55"
        ),
    }

    ctx = _mock_ctx()
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, candidate, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("needs-human" in c[c.index("--add-label") + 1] for c in label_calls)
    assert not any("ready" in c[c.index("--add-label") + 1] for c in label_calls)


def test_triage_issue_duplicate_assigns_priority_label(monkeypatch):
    """Priority label should be assigned even when routing to needs-human for duplicates."""
    cfg = _cfg()

    def fake_load(repo_dir, tree_paths=()):
        return "src/autoloop/config.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "ready",
                    "points": 2,
                    "priority": "p0",
                    "reason": "template complete",
                    "files_missing": False,
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    existing_issue = {
        "number": 89,
        "title": "add review_model config fields",
        "body": "## Files to Modify\n- src/autoloop/config.py\n\n## Type\nfeature",
        "labels": [{"name": "ready"}],
    }

    def fake_list_labeled(cfg, labels):
        return [existing_issue]

    monkeypatch.setattr("autoloop.triage_issues.list_issues_with_labels", fake_list_labeled)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    candidate = {
        "number": 92,
        "title": "add review_model config field to AutoLoopConfig",
        "body": "## Files to Modify\n- src/autoloop/config.py\n\n## Type\nfeature",
    }

    ctx = _mock_ctx()
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, candidate, cfg)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert len(label_calls) == 1
    label_value = label_calls[0][label_calls[0].index("--add-label") + 1]
    assert "needs-human" in label_value
    assert "p0" in label_value


# --- duplicate confirmation (#545) ---


def test_parse_duplicate_confirmation_valid():
    from autoloop.triage_issues import parse_duplicate_confirmation

    out = parse_duplicate_confirmation('{"duplicate": false, "reason": "different fixes"}')
    assert out == {"duplicate": False, "reason": "different fixes"}


def test_parse_duplicate_confirmation_fenced():
    from autoloop.triage_issues import parse_duplicate_confirmation

    out = parse_duplicate_confirmation('```json\n{"duplicate": true, "reason": "same"}\n```')
    assert out == {"duplicate": True, "reason": "same"}


def test_parse_duplicate_confirmation_unparseable():
    from autoloop.triage_issues import parse_duplicate_confirmation

    assert parse_duplicate_confirmation("not json at all") is None
    assert parse_duplicate_confirmation('{"verdict": "ready"}') is None
    assert parse_duplicate_confirmation('{"duplicate": "yes"}') is None


def test_confirm_duplicate_prompt_includes_both_issues(monkeypatch):
    from autoloop.triage_issues import confirm_duplicate

    cfg = _cfg()
    seen: dict = {}

    def fake_run_claude(prompt, model, timeout, **kwargs):
        seen["prompt"] = prompt
        seen["model"] = model
        return ClaudeResult('{"duplicate": false, "reason": "no"}', 0.01, 1, 1, 0, 0, True)

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    answer, result = confirm_duplicate(
        {"number": 517, "title": "plan honors per-task Type", "body": "BODY-A"},
        {"number": 521, "title": "plan folds stray sections", "body": "BODY-B"},
        "shared `src/widget.py`",
        cfg,
    )
    assert answer == {"duplicate": False, "reason": "no"}
    assert result.success
    assert seen["model"] == "sonnet"
    for text in ("#517", "#521", "plan honors per-task Type", "plan folds stray sections"):
        assert text in seen["prompt"]
    assert "BODY-A" in seen["prompt"]
    assert "BODY-B" in seen["prompt"]


def test_confirm_duplicate_failed_call_returns_none(monkeypatch):
    from autoloop.triage_issues import confirm_duplicate

    monkeypatch.setattr(
        "autoloop.triage_issues.run_claude",
        lambda *a, **k: ClaudeResult("", 0.0, 0, 0, 0, 0, False),
    )
    answer, result = confirm_duplicate(
        {"number": 1, "title": "a", "body": ""},
        {"number": 2, "title": "b", "body": ""},
        "overlap",
        _cfg(),
    )
    assert answer is None
    assert not result.success


_DUP_EXISTING = {
    "number": 521,
    "title": "plan --from-spec folds stray sections into the previous task",
    "body": "## Files to Modify\n- src/widget/create_issue.py\n\n## Type\nbug",
    "labels": [{"name": "ready"}],
}

_DUP_CANDIDATE = {
    "number": 517,
    "title": "plan --from-spec honors a per-task Type",
    "body": "## Files to Modify\n- src/widget/create_issue.py\n\n## Type\nbug",
}


def _run_triage_with_confirm(monkeypatch, confirm_text, existing=None):
    """Run triage_issue where the eval call is ready and later calls answer confirm_text."""
    cfg = _cfg()
    monkeypatch.setattr(
        "autoloop.triage_issues.load_project_context",
        lambda repo_dir, tree_paths=(): ("tree", "# CLAUDE.md"),
    )
    prompts: list[str] = []

    def fake_run_claude(prompt, model, timeout, **kwargs):
        prompts.append(prompt)
        if len(prompts) == 1:
            text = json.dumps(
                {
                    "verdict": "ready",
                    "points": 2,
                    "priority": "p1",
                    "reason": "template complete",
                    "files_missing": False,
                }
            )
        else:
            text = confirm_text
        return ClaudeResult(text, 0.02, 100, 50, 0, 0, True)

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)
    monkeypatch.setattr(
        "autoloop.triage_issues.list_issues_with_labels",
        lambda cfg, labels: [_DUP_EXISTING] if existing is None else existing,
    )
    flagged: list = []
    monkeypatch.setattr(
        "autoloop.triage_issues.flag_duplicate",
        lambda number, dups, cfg, priority="": flagged.append((number, dups)),
    )
    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        results = triage_issue(_mock_ctx(), dict(_DUP_CANDIDATE), cfg)
    return results, prompts, flagged, calls


def test_triage_issue_confirm_not_duplicate_approves(monkeypatch):
    results, prompts, flagged, calls = _run_triage_with_confirm(
        monkeypatch, '{"duplicate": false, "reason": "they fix unrelated parser bugs"}'
    )
    assert flagged == []
    assert len(prompts) == 2
    assert len(results) == 2  # eval + confirm both counted in run stats

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("ready" in c[c.index("--add-label") + 1] for c in label_calls)
    assert not any("needs-human" in c[c.index("--add-label") + 1] for c in label_calls)

    bodies = [c[c.index("--body") + 1] for c in calls if "comment" in c and "--body" in c]
    assert len(bodies) == 1
    overlap_lines = [ln for ln in bodies[0].splitlines() if ln.startswith("Overlaps #521")]
    assert len(overlap_lines) == 1
    assert "src/widget/create_issue.py" in overlap_lines[0]
    assert "not a duplicate: they fix unrelated parser bugs" in overlap_lines[0]


def test_triage_issue_confirm_duplicate_flags_candidate(monkeypatch):
    results, prompts, flagged, calls = _run_triage_with_confirm(
        monkeypatch, '{"duplicate": true, "reason": "same change"}'
    )
    assert len(flagged) == 1
    number, dups = flagged[0]
    assert number == 517
    assert [d["number"] for d in dups] == [521]
    assert len(results) == 2
    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert not any("ready" in c[c.index("--add-label") + 1] for c in label_calls)


def test_triage_issue_confirm_unparseable_keeps_candidate(monkeypatch):
    _results, _prompts, flagged, calls = _run_triage_with_confirm(
        monkeypatch, "I think maybe they are related?"
    )
    assert len(flagged) == 1
    assert [d["number"] for d in flagged[0][1]] == [521]
    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert not any("ready" in c[c.index("--add-label") + 1] for c in label_calls)


def test_triage_issue_confirm_skipped_without_candidates(monkeypatch):
    results, prompts, flagged, calls = _run_triage_with_confirm(
        monkeypatch, '{"duplicate": true, "reason": "should not be asked"}', existing=[]
    )
    assert len(prompts) == 1  # only the eval call
    assert len(results) == 1
    assert flagged == []
    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("ready" in c[c.index("--add-label") + 1] for c in label_calls)


def test_flag_duplicate_includes_priority_label():
    """flag_duplicate should add the priority label alongside needs-human."""
    cfg = _cfg(repo="acme/widgets")
    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import flag_duplicate

        flag_duplicate(
            42,
            [{"number": 89, "reason": "overlapping scope"}],
            cfg,
            priority="p1",
        )

    edit_call = [c for c in calls if "edit" in c][0]
    label_value = edit_call[edit_call.index("--add-label") + 1]
    assert "needs-human" in label_value
    assert "p1" in label_value


def test_flag_duplicate_no_priority_omits_it():
    """flag_duplicate with no priority should only add needs-human."""
    cfg = _cfg(repo="acme/widgets")
    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import flag_duplicate

        flag_duplicate(42, [{"number": 89, "reason": "overlap"}], cfg)

    edit_call = [c for c in calls if "edit" in c][0]
    label_value = edit_call[edit_call.index("--add-label") + 1]
    assert label_value == "needs-human"


# --- fetch_single_issue ---


def test_fetch_single_issue_success():
    cfg = _cfg(repo="acme/widgets")
    issue_data = {"number": 42, "title": "Test issue", "body": "Issue body", "labels": []}

    class FakeResult:
        returncode = 0
        stdout = json.dumps(issue_data)

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()) as mock_run:
        result = fetch_single_issue(42, cfg)

    assert result is not None
    assert result["number"] == 42
    assert result["title"] == "Test issue"
    cmd = mock_run.call_args[0][0]
    assert "--repo" in cmd
    assert cmd[cmd.index("--repo") + 1] == "acme/widgets"
    assert "42" in cmd


def test_fetch_single_issue_not_found():
    cfg = _cfg(repo="acme/widgets")

    class FakeResult:
        returncode = 1
        stdout = ""

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        result = fetch_single_issue(99, cfg)

    assert result is None


def test_fetch_single_issue_invalid_json():
    cfg = _cfg(repo="acme/widgets")

    class FakeResult:
        returncode = 0
        stdout = "not json"

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        result = fetch_single_issue(42, cfg)

    assert result is None


# --- main() with --issue ---


def test_main_with_issue_triages_single_issue(monkeypatch):
    """main(issue=42) should fetch and triage only that issue."""
    cfg = _cfg()
    monkeypatch.setattr("autoloop.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "autoloop.implement_issue.detect_active_claude_session",
        lambda project_dir=None: False,
    )

    fetched_issue = {"number": 42, "title": "Test issue", "body": "body", "labels": []}

    def fake_fetch(issue_number, cfg):
        assert issue_number == 42
        return fetched_issue

    monkeypatch.setattr("autoloop.triage_issues.fetch_single_issue", fake_fetch)

    triaged = []

    def fake_triage_issue(ctx, issue, cfg):
        triaged.append(issue["number"])
        return [ClaudeResult("ok", 0.01, 100, 50, 0, 0, True)]

    monkeypatch.setattr("autoloop.triage_issues.triage_issue", fake_triage_issue)

    def fake_log_run(*args, **kwargs):
        pass

    monkeypatch.setattr("autoloop.triage_issues.log_run", fake_log_run)

    from autoloop.triage_issues import main

    main(issue=42, ctx=_mock_ctx())

    assert triaged == [42]


def test_main_logs_triage_model(monkeypatch, tmp_path):
    """The triage row records triage_model, even when impl and review models differ."""
    cfg = _cfg(triage_model="model-t", impl_model="model-a", review_model="model-b")
    monkeypatch.setattr("autoloop.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "autoloop.implement_issue.detect_active_claude_session",
        lambda project_dir=None: False,
    )
    monkeypatch.setattr(
        "autoloop.triage_issues.fetch_single_issue",
        lambda issue_number, cfg: {"number": 42, "title": "T", "body": "b", "labels": []},
    )
    monkeypatch.setattr(
        "autoloop.triage_issues.triage_issue",
        lambda ctx, issue, cfg: [ClaudeResult("ok", 0.01, 100, 50, 0, 0, True)],
    )

    from autoloop.triage_issues import main

    main(issue=42, ctx=_mock_ctx(repo_dir=tmp_path, data_dir=tmp_path / "data"))

    entry = json.loads((tmp_path / "data" / "run_history.jsonl").read_text().strip())
    assert entry["type"] == "triage"
    assert entry["model"] == "model-t"


def test_main_with_issue_not_found(monkeypatch, capsys):
    """main(issue=99) should print not-found message when issue doesn't exist."""
    cfg = _cfg()
    monkeypatch.setattr("autoloop.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "autoloop.implement_issue.detect_active_claude_session",
        lambda project_dir=None: False,
    )

    def fake_fetch(issue_number, cfg):
        return None

    monkeypatch.setattr("autoloop.triage_issues.fetch_single_issue", fake_fetch)

    from autoloop.triage_issues import main

    main(issue=99, ctx=_mock_ctx())

    output = capsys.readouterr().out
    assert "Issue #99 not found" in output


def test_main_without_issue_uses_list_untriaged(monkeypatch):
    """main() without issue arg should call list_untriaged_issues as before."""
    cfg = _cfg()
    monkeypatch.setattr("autoloop.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "autoloop.implement_issue.detect_active_claude_session",
        lambda project_dir=None: False,
    )

    list_called = []

    def fake_list(cfg):
        list_called.append(True)
        return []

    monkeypatch.setattr("autoloop.triage_issues.list_untriaged_issues", fake_list)

    from autoloop.triage_issues import main

    main(ctx=_mock_ctx())

    assert len(list_called) == 1


# --- drain mode ---


def test_main_drain_converges_in_two_passes(monkeypatch, capsys):
    """Drain loops until no untriaged issues remain, printing per-pass stats."""
    cfg = _cfg()
    monkeypatch.setattr("autoloop.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "autoloop.implement_issue.detect_active_claude_session",
        lambda project_dir=None: False,
    )

    call_count = {"n": 0}

    def fake_list(cfg):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return [{"number": 50, "title": "Big issue", "body": "body", "labels": []}]
        elif call_count["n"] == 2:
            return [
                {"number": 51, "title": "Sub 1", "body": "body", "labels": []},
                {"number": 52, "title": "Sub 2", "body": "body", "labels": []},
            ]
        return []

    monkeypatch.setattr("autoloop.triage_issues.list_untriaged_issues", fake_list)

    def fake_triage_issue(ctx, issue, cfg, _pass_stats=None):
        if issue["number"] == 50 and _pass_stats is not None:
            _pass_stats["decomposed"] += 1
        return [ClaudeResult("ok", 0.01, 100, 50, 0, 0, True)]

    monkeypatch.setattr("autoloop.triage_issues.triage_issue", fake_triage_issue)
    monkeypatch.setattr("autoloop.triage_issues.log_run", lambda *a, **k: None)

    from autoloop.triage_issues import main

    main(drain=True, ctx=_mock_ctx())

    output = capsys.readouterr().out
    assert "Pass 1" in output
    assert "1 decomposed" in output
    assert "Pass 2" in output
    assert "0 decomposed" in output
    assert "Done in 2 passes" in output


def test_main_drain_hits_max_rounds(monkeypatch, capsys):
    """Drain exits with a warning when max rounds is reached."""
    cfg = _cfg()
    monkeypatch.setattr("autoloop.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "autoloop.implement_issue.detect_active_claude_session",
        lambda project_dir=None: False,
    )

    call_count = {"n": 0}

    def fake_list(cfg):
        call_count["n"] += 1
        return [
            {
                "number": call_count["n"],
                "title": f"Issue {call_count['n']}",
                "body": "body",
                "labels": [],
            }
        ]

    monkeypatch.setattr("autoloop.triage_issues.list_untriaged_issues", fake_list)

    def fake_triage_issue(ctx, issue, cfg, _pass_stats=None):
        return [ClaudeResult("ok", 0.01, 100, 50, 0, 0, True)]

    monkeypatch.setattr("autoloop.triage_issues.triage_issue", fake_triage_issue)
    monkeypatch.setattr("autoloop.triage_issues.log_run", lambda *a, **k: None)

    from autoloop.triage_issues import main

    main(drain=True, max_rounds=3, ctx=_mock_ctx())

    output = capsys.readouterr().out
    assert "Pass 1" in output
    assert "Pass 2" in output
    assert "Pass 3" in output
    assert "Warning: reached max rounds (3)" in output


def test_main_drain_no_issues_initially(monkeypatch, capsys):
    """Drain with no untriaged issues prints the standard message and exits."""
    cfg = _cfg()
    monkeypatch.setattr("autoloop.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "autoloop.implement_issue.detect_active_claude_session",
        lambda project_dir=None: False,
    )

    monkeypatch.setattr("autoloop.triage_issues.list_untriaged_issues", lambda cfg: [])

    from autoloop.triage_issues import main

    main(drain=True, ctx=_mock_ctx())

    output = capsys.readouterr().out
    assert "No untriaged issues found" in output


def test_main_drain_default_max_rounds_is_five(monkeypatch, capsys):
    """Without --max-rounds, drain defaults to 5 rounds."""
    cfg = _cfg()
    monkeypatch.setattr("autoloop.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "autoloop.implement_issue.detect_active_claude_session",
        lambda project_dir=None: False,
    )

    call_count = {"n": 0}

    def fake_list(cfg):
        call_count["n"] += 1
        return [
            {
                "number": call_count["n"] + 100,
                "title": f"Issue {call_count['n']}",
                "body": "body",
                "labels": [],
            }
        ]

    monkeypatch.setattr("autoloop.triage_issues.list_untriaged_issues", fake_list)

    def fake_triage_issue(ctx, issue, cfg, _pass_stats=None):
        return [ClaudeResult("ok", 0.01, 100, 50, 0, 0, True)]

    monkeypatch.setattr("autoloop.triage_issues.triage_issue", fake_triage_issue)
    monkeypatch.setattr("autoloop.triage_issues.log_run", lambda *a, **k: None)

    from autoloop.triage_issues import main

    main(drain=True, ctx=_mock_ctx())

    output = capsys.readouterr().out
    assert "Pass 5" in output
    assert "Warning: reached max rounds (5)" in output


def test_main_without_drain_unchanged(monkeypatch, capsys):
    """Without --drain, main() runs a single pass as before."""
    cfg = _cfg()
    monkeypatch.setattr("autoloop.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "autoloop.implement_issue.detect_active_claude_session",
        lambda project_dir=None: False,
    )

    list_calls = {"n": 0}

    def fake_list(cfg):
        list_calls["n"] += 1
        if list_calls["n"] == 1:
            return [{"number": 10, "title": "Issue", "body": "body", "labels": []}]
        return []

    monkeypatch.setattr("autoloop.triage_issues.list_untriaged_issues", fake_list)

    def fake_triage_issue(ctx, issue, cfg, _pass_stats=None):
        return [ClaudeResult("ok", 0.01, 100, 50, 0, 0, True)]

    monkeypatch.setattr("autoloop.triage_issues.triage_issue", fake_triage_issue)
    monkeypatch.setattr("autoloop.triage_issues.log_run", lambda *a, **k: None)

    from autoloop.triage_issues import main

    main(ctx=_mock_ctx())

    assert list_calls["n"] == 1
    output = capsys.readouterr().out
    assert "Triaging #10" in output
    assert "Pass" not in output


def test_main_drain_skips_already_triaged_issue(monkeypatch, capsys):
    """Drain loop skips issues already triaged in an earlier round of the same run."""
    cfg = _cfg()
    monkeypatch.setattr("autoloop.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "autoloop.implement_issue.detect_active_claude_session",
        lambda project_dir=None: False,
    )

    call_count = {"n": 0}
    issue_50 = {"number": 50, "title": "Sticky issue", "body": "body", "labels": []}

    def fake_list(cfg):
        call_count["n"] += 1
        if call_count["n"] <= 2:
            return [issue_50]
        return []

    monkeypatch.setattr("autoloop.triage_issues.list_untriaged_issues", fake_list)

    triaged_numbers = []

    def fake_triage_issue(ctx, issue, cfg, _pass_stats=None):
        triaged_numbers.append(issue["number"])
        return [ClaudeResult("ok", 0.01, 100, 50, 0, 0, True)]

    monkeypatch.setattr("autoloop.triage_issues.triage_issue", fake_triage_issue)
    monkeypatch.setattr("autoloop.triage_issues.log_run", lambda *a, **k: None)

    from autoloop.triage_issues import main

    main(drain=True, ctx=_mock_ctx())

    assert triaged_numbers == [50]


def test_main_drain_picks_up_new_sub_issues(monkeypatch, capsys):
    """Sub-issues created by decomposition ARE picked up in subsequent rounds."""
    cfg = _cfg()
    monkeypatch.setattr("autoloop.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "autoloop.implement_issue.detect_active_claude_session",
        lambda project_dir=None: False,
    )

    call_count = {"n": 0}

    def fake_list(cfg):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return [{"number": 50, "title": "Parent", "body": "body", "labels": []}]
        elif call_count["n"] == 2:
            return [
                {"number": 50, "title": "Parent", "body": "body", "labels": []},
                {"number": 51, "title": "Sub 1", "body": "body", "labels": []},
                {"number": 52, "title": "Sub 2", "body": "body", "labels": []},
            ]
        return []

    monkeypatch.setattr("autoloop.triage_issues.list_untriaged_issues", fake_list)

    triaged_numbers = []

    def fake_triage_issue(ctx, issue, cfg, _pass_stats=None):
        triaged_numbers.append(issue["number"])
        if issue["number"] == 50 and _pass_stats is not None:
            _pass_stats["decomposed"] += 1
        return [ClaudeResult("ok", 0.01, 100, 50, 0, 0, True)]

    monkeypatch.setattr("autoloop.triage_issues.triage_issue", fake_triage_issue)
    monkeypatch.setattr("autoloop.triage_issues.log_run", lambda *a, **k: None)

    from autoloop.triage_issues import main

    main(drain=True, ctx=_mock_ctx())

    assert triaged_numbers == [50, 51, 52]
    assert triaged_numbers.count(50) == 1


def test_main_drain_aggregates_stats(monkeypatch, capsys):
    """Drain mode aggregates stats across all passes."""
    cfg = _cfg()
    monkeypatch.setattr("autoloop.config.load_config", lambda: cfg)
    monkeypatch.setattr(
        "autoloop.implement_issue.detect_active_claude_session",
        lambda project_dir=None: False,
    )

    call_count = {"n": 0}

    def fake_list(cfg):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return [{"number": 1, "title": "A", "body": "", "labels": []}]
        elif call_count["n"] == 2:
            return [{"number": 2, "title": "B", "body": "", "labels": []}]
        return []

    monkeypatch.setattr("autoloop.triage_issues.list_untriaged_issues", fake_list)

    def fake_triage_issue(ctx, issue, cfg, _pass_stats=None):
        return [ClaudeResult("ok", 0.05, 200, 100, 0, 0, True)]

    monkeypatch.setattr("autoloop.triage_issues.triage_issue", fake_triage_issue)
    monkeypatch.setattr("autoloop.triage_issues.log_run", lambda *a, **k: None)

    from autoloop.triage_issues import main

    main(drain=True, ctx=_mock_ctx())

    output = capsys.readouterr().out
    assert "Claude calls: 2" in output
    assert "$0.10" in output


# --- Jev shadow-mode helpers ---


def test_jev_triage_calls_jev_module(monkeypatch):
    cfg = _cfg(
        jev_mode="shadow",
        jev_api_key_env="AI_GATEWAY_API_KEY",
        jev_timeout_seconds=10,
        jev_gate_low=0.15,
        jev_gate_high=0.85,
    )
    issue = {"number": 10, "title": "Test issue", "body": "Issue body"}

    captured = {}

    def fake_triage(issue_text, *, api_key_env, model, timeout, gate_low, gate_high, bands, mode):
        captured["issue_text"] = issue_text
        captured["api_key_env"] = api_key_env
        captured["timeout"] = timeout
        captured["bands"] = bands
        captured["mode"] = mode
        return {"well_formed": 0.9, "needs_decomposition": 0.1}

    monkeypatch.setattr("autoloop.jev.triage", fake_triage)

    result = jev_triage(issue, cfg)

    assert "Test issue" in captured["issue_text"]
    assert "Issue body" in captured["issue_text"]
    assert captured["api_key_env"] == "AI_GATEWAY_API_KEY"
    assert captured["mode"] == "shadow"
    assert captured["bands"] == {"triage": {"needs_decomposition": {"low": 0.35}}}
    assert result["well_formed"] == 0.9


def test_jev_triage_propagates_error(monkeypatch):
    from autoloop.jev import JevError

    cfg = _cfg(
        jev_api_key_env="OPENROUTER_API_KEY",
        jev_timeout_seconds=10,
        jev_gate_low=0.15,
        jev_gate_high=0.85,
    )
    issue = {"number": 10, "title": "Test", "body": "body"}

    def fake_triage(issue_text, **kwargs):
        raise JevError("connection refused")

    monkeypatch.setattr("autoloop.jev.triage", fake_triage)

    with pytest.raises(JevError):
        jev_triage(issue, cfg)


# --- triage_issue Jev integration ---


def test_triage_issue_jev_off_no_jev_call(monkeypatch, tmp_path):
    """With jev_mode='off', no Jev calls are made and no log is written."""
    cfg = _cfg(jev_mode="off")

    def fake_load(repo_dir, tree_paths=()):
        return "src/module.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "ready",
                    "points": 2,
                    "priority": "p1",
                    "reason": "ok",
                    "files_missing": False,
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)
    monkeypatch.setattr("autoloop.triage_issues.list_issues_with_labels", lambda cfg, labels: [])

    jev_called = []
    monkeypatch.setattr(
        "autoloop.triage_issues.jev_triage",
        lambda issue, cfg: jev_called.append(True) or {},
    )

    class FakeResult:
        returncode = 0

    ctx = _mock_ctx(repo_dir=tmp_path, data_dir=tmp_path / "data")
    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, {"number": 1, "title": "Test", "body": "body"}, cfg)

    assert len(jev_called) == 0
    log_file = tmp_path / "autoloop" / "jev_decisions.jsonl"
    assert not log_file.exists()


def test_triage_issue_jev_shadow_logs_decision(monkeypatch, tmp_path):
    """With jev_mode='shadow', Jev is called and the decision is logged."""
    cfg = _cfg(jev_mode="shadow", jev_api_key_env="OPENROUTER_API_KEY")

    def fake_load(repo_dir, tree_paths=()):
        return "src/module.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "ready",
                    "points": 2,
                    "priority": "p1",
                    "reason": "ok",
                    "files_missing": False,
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)
    monkeypatch.setattr("autoloop.triage_issues.list_issues_with_labels", lambda cfg, labels: [])
    monkeypatch.setattr("autoloop.triage_issues.Path.cwd", lambda: tmp_path)

    jev_response = {
        "well_formed": 0.85,
        "needs_decomposition": 0.1,
        "latency": 0.05,
        "cost": 0.000014,
        "would_fallback": False,
    }
    monkeypatch.setattr("autoloop.triage_issues.jev_triage", lambda issue, cfg: jev_response)

    class FakeResult:
        returncode = 0

    ctx = _mock_ctx(repo_dir=tmp_path, data_dir=tmp_path / "data")
    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, {"number": 5, "title": "Test", "body": "body"}, cfg)

    log_file = ctx.data_dir / "jev_decisions.jsonl"
    assert log_file.exists()
    entry = json.loads(log_file.read_text().strip())
    assert entry["point"] == "triage"
    assert entry["issue"] == 5
    assert entry["incumbent_call"]["verdict"] == "ready"
    assert entry["jev_call"] == {
        **jev_response,
        "band": {
            "well_formed": {"low": 0.15, "high": 0.85},
            "needs_decomposition": {"low": 0.35, "high": 0.85},
        },
    }
    assert entry["outcome"] == "incumbent"
    assert entry["ttft"] == 0.05
    assert entry["cost"] == 0.000014


def test_triage_issue_jev_shadow_uses_incumbent_verdict(monkeypatch, tmp_path):
    """With jev_mode='shadow', the pipeline outcome is determined by the incumbent only."""
    cfg = _cfg(jev_mode="shadow", jev_api_key_env="OPENROUTER_API_KEY")

    def fake_load(repo_dir, tree_paths=()):
        return "src/module.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps({"verdict": "rejected", "reason": "template incomplete"}),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)
    monkeypatch.setattr("autoloop.triage_issues.Path.cwd", lambda: tmp_path)

    jev_response = {
        "well_formed": 0.95,
        "needs_decomposition": 0.05,
        "latency": 0.05,
        "cost": 0.000014,
        "would_fallback": False,
    }
    monkeypatch.setattr("autoloop.triage_issues.jev_triage", lambda issue, cfg: jev_response)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    ctx = _mock_ctx(repo_dir=tmp_path, data_dir=tmp_path / "data")
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, {"number": 7, "title": "Test", "body": "body"}, cfg, auto_fix=False)

    label_calls = [c for c in calls if "edit" in c and "--add-label" in c]
    assert any("rejected" in c[c.index("--add-label") + 1] for c in label_calls)
    assert not any("ready" in c[c.index("--add-label") + 1] for c in label_calls)


def test_triage_issue_jev_shadow_failure_continues(monkeypatch, tmp_path):
    """Jev failure in shadow mode does not affect the triage pipeline."""
    cfg = _cfg(jev_mode="shadow", jev_api_key_env="OPENROUTER_API_KEY")

    def fake_load(repo_dir, tree_paths=()):
        return "src/module.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "ready",
                    "points": 2,
                    "priority": "p1",
                    "reason": "ok",
                    "files_missing": False,
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)
    monkeypatch.setattr("autoloop.triage_issues.list_issues_with_labels", lambda cfg, labels: [])
    monkeypatch.setattr("autoloop.triage_issues.Path.cwd", lambda: tmp_path)

    def fake_jev_triage(issue, cfg):
        raise TimeoutError("jev endpoint timed out")

    monkeypatch.setattr("autoloop.triage_issues.jev_triage", fake_jev_triage)

    class FakeResult:
        returncode = 0

    ctx = _mock_ctx(repo_dir=tmp_path, data_dir=tmp_path / "data")
    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        from autoloop.triage_issues import triage_issue

        results = triage_issue(ctx, {"number": 9, "title": "Test", "body": "body"}, cfg)

    assert len(results) > 0

    log_file = ctx.data_dir / "jev_decisions.jsonl"
    assert log_file.exists()
    entry = json.loads(log_file.read_text().strip())
    assert entry["point"] == "triage"
    assert entry["issue"] == 9
    assert "timed out" in entry["jev_call"]["error"]
    assert entry["incumbent_call"]["verdict"] == "ready"
    assert entry["outcome"] == "incumbent"


# --- _extract_dependency_notes ---


def test_extract_dependency_notes_with_section():
    body = "## Summary\nDo stuff\n\n## Dependencies\nDepends on: #305\n\n## Context\nSome context"
    assert _extract_dependency_notes(body) == "Depends on: #305"


def test_extract_dependency_notes_multiple_deps():
    body = "## Dependencies\nDepends on: #305, #306\nDepends on: #310\n\n## Context\nctx"
    result = _extract_dependency_notes(body)
    assert "Depends on: #305, #306" in result
    assert "Depends on: #310" in result


def test_extract_dependency_notes_at_end_of_body():
    body = "## Summary\nStuff\n\n## Dependencies\nDepends on: #42"
    assert _extract_dependency_notes(body) == "Depends on: #42"


def test_extract_dependency_notes_no_section():
    body = "## Summary\nJust a summary\n\n## Context\nSome context"
    assert _extract_dependency_notes(body) == ""


def test_extract_dependency_notes_empty():
    assert _extract_dependency_notes("") == ""


# --- create_sub_issues inherits blocked label ---


def test_create_sub_issues_inherits_blocked_label(monkeypatch):
    """Children inherit the parent's blocked label."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    result = {
        "decomposition": [
            {
                "order": 1,
                "title": "Step 1",
                "points": 2,
                "depends_on": [],
                "files": ["src/a.py"],
            },
            {
                "order": 2,
                "title": "Step 2",
                "points": 2,
                "depends_on": [],
                "files": ["src/b.py"],
            },
        ],
    }

    parent_labels = [{"name": "blocked"}, {"name": "p1"}]
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import create_sub_issues

        created = create_sub_issues(
            10, result, cfg, parent_summary="parent body", parent_labels=parent_labels
        )

    assert len(created) == 2
    edit_calls = [c for c in calls if c[0] == "gh" and "edit" in c and "--add-label" in c]
    assert len(edit_calls) == 2
    for call in edit_calls:
        assert call[call.index("--add-label") + 1] == "blocked"


def test_create_sub_issues_no_blocked_label_no_edit(monkeypatch):
    """Without blocked label on parent, no label-edit calls are made."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    result = {
        "decomposition": [
            {
                "order": 1,
                "title": "Step 1",
                "points": 2,
                "depends_on": [],
                "files": ["src/a.py"],
            },
        ],
    }

    parent_labels = [{"name": "p1"}]
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import create_sub_issues

        created = create_sub_issues(
            10, result, cfg, parent_summary="parent body", parent_labels=parent_labels
        )

    assert len(created) == 1
    edit_calls = [c for c in calls if c[0] == "gh" and "edit" in c and "--add-label" in c]
    assert len(edit_calls) == 0


def test_create_sub_issues_no_labels_no_edit(monkeypatch):
    """With no parent_labels at all (None), no label-edit calls are made."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    calls: list[list[str]] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return FakeResult()

    result = {
        "decomposition": [
            {
                "order": 1,
                "title": "Step 1",
                "points": 2,
                "depends_on": [],
                "files": ["src/a.py"],
            },
        ],
    }

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import create_sub_issues

        created = create_sub_issues(10, result, cfg, parent_summary="parent body")

    assert len(created) == 1
    edit_calls = [c for c in calls if c[0] == "gh" and "edit" in c and "--add-label" in c]
    assert len(edit_calls) == 0


# --- create_sub_issues inherits dependency notes ---


def test_create_sub_issues_inherits_parent_dependency_notes(monkeypatch):
    """Children inherit dependency notes from the parent body."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    bodies: list[str] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        if cmd[0] == "gh" and cmd[2] == "create":
            body_idx = cmd.index("--body") + 1
            bodies.append(cmd[body_idx])
        return FakeResult()

    result = {
        "decomposition": [
            {
                "order": 1,
                "title": "Step 1",
                "points": 2,
                "depends_on": [],
                "files": ["src/a.py"],
            },
        ],
    }

    parent_body = (
        "## Summary\nFix something\n\n## Type\nfix\n\n"
        "## Dependencies\nDepends on: #305\n\n## Context\nSome context"
    )
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import create_sub_issues

        created = create_sub_issues(10, result, cfg, parent_summary=parent_body)

    assert len(created) == 1
    assert "Depends on: #305" in bodies[0]


def test_create_sub_issues_merges_parent_and_step_deps(monkeypatch):
    """Parent deps and inter-step deps are both included in child body."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    bodies: list[str] = []
    issue_counter = {"n": 98}

    class FakeResult:
        returncode = 0

        @property
        def stdout(self):
            return f"https://github.com/acme/widgets/issues/{issue_counter['n']}"

    def fake_run(cmd, **_kwargs):
        if cmd[0] == "gh" and cmd[2] == "create":
            issue_counter["n"] += 1
            body_idx = cmd.index("--body") + 1
            bodies.append(cmd[body_idx])
        return FakeResult()

    result = {
        "decomposition": [
            {
                "order": 1,
                "title": "Step 1",
                "points": 2,
                "depends_on": [],
                "files": ["src/a.py"],
            },
            {
                "order": 2,
                "title": "Step 2",
                "points": 2,
                "depends_on": [1],
                "files": ["src/b.py"],
            },
        ],
    }

    parent_body = "## Summary\nFix\n\n## Dependencies\nDepends on: #305"
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import create_sub_issues

        created = create_sub_issues(10, result, cfg, parent_summary=parent_body)

    assert len(created) == 2
    assert "Depends on: #305" in bodies[1]
    assert "#99" in bodies[1]


def test_create_sub_issues_no_parent_deps_no_change(monkeypatch):
    """Without parent deps, child body has no extra dependency notes."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    bodies: list[str] = []

    class FakeResult:
        returncode = 0
        stdout = "https://github.com/acme/widgets/issues/99"

    def fake_run(cmd, **_kwargs):
        if cmd[0] == "gh" and cmd[2] == "create":
            body_idx = cmd.index("--body") + 1
            bodies.append(cmd[body_idx])
        return FakeResult()

    result = {
        "decomposition": [
            {
                "order": 1,
                "title": "Step 1",
                "points": 2,
                "depends_on": [],
                "files": ["src/a.py"],
            },
        ],
    }

    parent_body = "## Summary\nNo deps here\n\n## Type\nfix"
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import create_sub_issues

        created = create_sub_issues(10, result, cfg, parent_summary=parent_body)

    assert len(created) == 1
    assert "## Dependencies" not in bodies[0]


# --- Parent dependency carry-over (bare lines, de-dup, closed filtering) ---


def test_extract_parent_dependency_numbers_bare_line():
    body = "## Summary\nDo stuff\n\nDepends on: #305\n\n## Context\nctx"
    assert _extract_parent_dependency_numbers(body) == [305]


def test_extract_parent_dependency_numbers_section_without_prefix():
    body = "## Dependencies\n- #305\n- #306\n\n## Context\nctx"
    assert _extract_parent_dependency_numbers(body) == [305, 306]


def test_extract_parent_dependency_numbers_both_forms_deduplicated():
    body = "## Summary\nDepends on: #305\n\n## Dependencies\nDepends on: #305, #306"
    assert _extract_parent_dependency_numbers(body) == [305, 306]


def test_extract_parent_dependency_numbers_none():
    assert _extract_parent_dependency_numbers("## Summary\nNo deps") == []


def _fake_gh(states: dict[int, str], bodies: list[str], first_issue: int = 99):
    """Fake subprocess.run: `gh issue create` records bodies, `gh issue view` returns *states*."""
    counter = {"n": first_issue - 1}

    def fake_run(cmd, **_kwargs):
        if cmd[:3] == ["gh", "issue", "view"]:
            state = states.get(int(cmd[3]))
            if state is None:
                return SimpleNamespace(returncode=1, stdout="", stderr="not found")
            return SimpleNamespace(returncode=0, stdout=json.dumps({"state": state}))
        if cmd[:3] == ["gh", "issue", "create"]:
            counter["n"] += 1
            bodies.append(cmd[cmd.index("--body") + 1])
            return SimpleNamespace(
                returncode=0, stdout=f"https://github.com/acme/widgets/issues/{counter['n']}"
            )
        return SimpleNamespace(returncode=0, stdout="")

    return fake_run


def _two_step_decomposition() -> dict:
    return {
        "decomposition": [
            {"order": 1, "title": "Step 1", "points": 2, "depends_on": [], "files": ["src/a.py"]},
            {"order": 2, "title": "Step 2", "points": 2, "depends_on": [1], "files": ["src/b.py"]},
        ],
    }


def _depends_on_lines(body: str) -> list[str]:
    return [line for line in body.split("\n") if line.lower().startswith("depends on")]


def test_filter_open_issues_drops_closed_keeps_open_and_unknown():
    cfg = _cfg(repo="acme/widgets")
    fake = _fake_gh({305: "OPEN", 306: "CLOSED"}, [])
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake):
        from autoloop.triage_issues import _filter_open_issues

        assert _filter_open_issues([305, 306, 307], cfg) == [305, 307]


def test_create_sub_issues_carries_bare_depends_on_line(monkeypatch):
    """A bare `Depends on:` line anywhere in the parent body reaches the sub-issue."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    bodies: list[str] = []
    result = {"decomposition": _two_step_decomposition()["decomposition"][:1]}
    parent_body = "## Summary\nFix something\n\nDepends on: #305\n\n## Type\nfix"
    with patch(
        "autoloop.triage_issues.subprocess.run", side_effect=_fake_gh({305: "OPEN"}, bodies)
    ):
        from autoloop.triage_issues import create_sub_issues

        create_sub_issues(10, result, cfg, parent_summary=parent_body)

    assert _depends_on_lines(bodies[0]) == ["Depends on: #305"]


def test_create_sub_issues_combines_parent_and_step_deps_in_one_line(monkeypatch):
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    bodies: list[str] = []
    parent_body = "## Summary\nFix\n\n## Dependencies\nDepends on: #305"
    with patch(
        "autoloop.triage_issues.subprocess.run", side_effect=_fake_gh({305: "OPEN"}, bodies)
    ):
        from autoloop.triage_issues import create_sub_issues

        create_sub_issues(10, _two_step_decomposition(), cfg, parent_summary=parent_body)

    assert _depends_on_lines(bodies[1]) == ["Depends on: #305, #99"]


def test_create_sub_issues_deduplicates_parent_deps_in_both_forms(monkeypatch):
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    bodies: list[str] = []
    parent_body = "## Summary\nFix\n\nDepends on: #305\n\n## Dependencies\nDepends on: #305, #306"
    states = {305: "OPEN", 306: "OPEN"}
    with patch("autoloop.triage_issues.subprocess.run", side_effect=_fake_gh(states, bodies)):
        from autoloop.triage_issues import create_sub_issues

        create_sub_issues(10, _two_step_decomposition(), cfg, parent_summary=parent_body)

    assert _depends_on_lines(bodies[0]) == ["Depends on: #305, #306"]
    assert _depends_on_lines(bodies[1]) == ["Depends on: #305, #306, #99"]


def test_create_sub_issues_drops_closed_parent_deps(monkeypatch):
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    bodies: list[str] = []
    parent_body = "## Summary\nFix\n\nDepends on: #305, #306"
    states = {305: "CLOSED", 306: "OPEN"}
    with patch("autoloop.triage_issues.subprocess.run", side_effect=_fake_gh(states, bodies)):
        from autoloop.triage_issues import create_sub_issues

        create_sub_issues(10, _two_step_decomposition(), cfg, parent_summary=parent_body)

    assert _depends_on_lines(bodies[0]) == ["Depends on: #306"]
    assert _depends_on_lines(bodies[1]) == ["Depends on: #306, #99"]


def test_create_sub_issues_all_parent_deps_closed_omits_section(monkeypatch):
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    bodies: list[str] = []
    parent_body = "## Summary\nFix\n\nDepends on: #305"
    with patch(
        "autoloop.triage_issues.subprocess.run", side_effect=_fake_gh({305: "CLOSED"}, bodies)
    ):
        from autoloop.triage_issues import create_sub_issues

        create_sub_issues(10, _two_step_decomposition(), cfg, parent_summary=parent_body)

    assert "## Dependencies" not in bodies[0]
    assert _depends_on_lines(bodies[1]) == ["Depends on: #99"]


def test_create_sub_issues_regression_bare_dep_two_steps(monkeypatch):
    """Regression (#499): a parent with a bare `Depends on:` line split into two steps."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    bodies: list[str] = []
    parent_body = (
        "## Summary\nAdd a calibration section\n\n## Type\nfeature\n\n"
        "## Files to Modify\n- src/report.py\n\nDepends on: #400\n\n## Context\nctx"
    )
    with patch(
        "autoloop.triage_issues.subprocess.run",
        side_effect=_fake_gh({400: "OPEN"}, bodies, first_issue=410),
    ):
        from autoloop.triage_issues import create_sub_issues

        created = create_sub_issues(401, _two_step_decomposition(), cfg, parent_summary=parent_body)

    assert created == [410, 411]
    assert _depends_on_lines(bodies[0]) == ["Depends on: #400"]
    assert _depends_on_lines(bodies[1]) == ["Depends on: #400, #410"]


# --- Session detection in triage main ---


def test_file_discovery_prompt_uses_a_neutral_project_name():
    assert '"path": "src/fox/example.py"' in FILE_DISCOVERY_PROMPT


def test_triage_main_uses_the_given_config():
    cfg = _cfg(project_dir="/fox")
    with (
        patch("autoloop.config.load_config") as load,
        patch(
            "autoloop.implement_issue.detect_active_claude_session", return_value=False
        ) as detect,
        patch("autoloop.triage_issues.list_untriaged_issues", return_value=[]) as listed,
    ):
        from autoloop.triage_issues import main as triage_main

        triage_main(ctx=_mock_ctx(), cfg=cfg)
    load.assert_not_called()
    detect.assert_called_once_with("/fox")
    listed.assert_called_once_with(cfg)


def test_triage_main_aborts_when_active_session_detected(capsys):
    """triage main() aborts immediately when an active Claude session is detected."""
    with (
        patch("autoloop.config.load_config", return_value=_cfg(project_dir="")),
        patch(
            "autoloop.implement_issue.detect_active_claude_session",
            return_value=True,
        ),
    ):
        from autoloop.triage_issues import main as triage_main

        with pytest.raises(SystemExit) as exc_info:
            triage_main(ctx=_mock_ctx())
        assert exc_info.value.code == 1

    out = capsys.readouterr().out
    assert "Active Claude Code session detected" in out


def test_triage_main_proceeds_when_session_not_detected(capsys):
    """triage main() proceeds normally when no active session is detected."""
    with (
        patch("autoloop.config.load_config", return_value=_cfg(project_dir="")),
        patch(
            "autoloop.implement_issue.detect_active_claude_session",
            return_value=False,
        ),
        patch("autoloop.triage_issues.list_untriaged_issues", return_value=[]),
    ):
        from autoloop.triage_issues import main as triage_main

        triage_main(ctx=_mock_ctx())

    out = capsys.readouterr().out
    assert "Active Claude Code session" not in out


# --- RepoContext threading ---


def test_load_project_context_uses_repo_dir(tmp_path):
    """load_project_context reads tree and CLAUDE.md from the given repo_dir."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "app.py").touch()
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_app.py").touch()
    (tmp_path / "CLAUDE.md").write_text("# Test project")

    tree, claude_md = load_project_context(tmp_path)

    assert "app.py" in tree
    assert "test_app.py" in tree
    assert claude_md == "# Test project"


# --- project tree from git ls-files ---

_TRACKED = ["app/main.ts", "lib/util.py", "src/x.py", "tests/test_x.py", ".github/workflows/ci.yml"]


def _git_tree_repo(tmp_path):
    """Make a git repo with tracked files of several kinds, one untracked and one ignored."""
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "CLAUDE.md").write_text("# Test project")
    (tmp_path / ".gitignore").write_text("__pycache__/\n")
    for rel in _TRACKED:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).touch()
    subprocess.run(["git", "add", *_TRACKED], cwd=tmp_path, check=True)
    (tmp_path / "src" / "__pycache__").mkdir()
    (tmp_path / "src" / "__pycache__" / "x.cpython-313.pyc").touch()
    (tmp_path / "scratch.txt").touch()
    return tmp_path


def test_load_project_context_lists_tracked_files_sorted(tmp_path):
    repo = _git_tree_repo(tmp_path)
    tree, _ = load_project_context(repo)
    assert tree.splitlines() == sorted(_TRACKED)


def test_load_project_context_skips_untracked_and_ignored(tmp_path):
    repo = _git_tree_repo(tmp_path)
    tree, _ = load_project_context(repo)
    assert "__pycache__" not in tree
    assert "scratch.txt" not in tree
    assert ".gitignore" not in tree


def test_load_project_context_limited_to_tree_paths(tmp_path):
    repo = _git_tree_repo(tmp_path)
    tree, _ = load_project_context(repo, ["app/"])
    assert tree == "app/main.ts\n"


def test_load_project_context_non_python_layout_outside_git(tmp_path):
    """Outside a git repo the old find over src/ and tests/ .py files is used."""
    (tmp_path / "CLAUDE.md").write_text("# Test project")
    for rel in ["app/main.ts", "lib/util.py", "src/b.py", "src/a.py", "src/notes.md"]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).touch()
    tree, _ = load_project_context(tmp_path, ["app/"])
    assert tree == "src/a.py\nsrc/b.py\n"


def test_list_project_files_falls_back_when_git_missing(tmp_path, monkeypatch):
    import subprocess

    from autoloop.triage_issues import list_project_files

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").touch()
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if cmd[0] == "git":
            raise FileNotFoundError("git")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr("autoloop.triage_issues.subprocess.run", fake_run)
    assert list_project_files(tmp_path) == ["src/a.py"]


def test_truncate_tree_unchanged_within_limit():
    from autoloop.triage_issues import truncate_tree

    tree = "a.py\nb.py\n"
    assert truncate_tree(tree, len(tree)) == tree


def test_truncate_tree_cuts_on_line_and_counts_omitted():
    from autoloop.triage_issues import truncate_tree

    tree = "a.py\nb.py\nc.py\nd.py\n"
    assert truncate_tree(tree, 12) == "a.py\nb.py\n... 2 more files not shown\n"


def test_truncate_tree_single_long_line():
    from autoloop.triage_issues import truncate_tree

    assert truncate_tree("a" * 100, 10) == "a" * 10 + "\n... 1 more files not shown\n"


def test_evaluate_issue_notes_files_cut_from_tree(monkeypatch):
    cfg = _cfg(tree_truncation=10, tree_paths=["app/"])
    seen = {}

    def fake_load(repo_dir, tree_paths=()):
        seen["tree_paths"] = tree_paths
        return "app/a.ts\napp/b.ts\napp/c.ts\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)
    monkeypatch.setattr("autoloop.triage_issues.fetch_issue_comments", lambda n, c: [])

    def fake_run_claude(prompt, model, timeout, **kwargs):
        seen["prompt"] = prompt
        return ClaudeResult(
            json.dumps({"verdict": "ready", "points": 1, "priority": "p1", "reason": "ok"}),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    from autoloop.triage_issues import evaluate_issue

    evaluate_issue({"number": 1, "title": "T", "body": "b"}, cfg, Path("/fake/repo"))
    assert seen["tree_paths"] == ["app/"]
    assert "PROJECT STRUCTURE:\napp/a.ts\n... 2 more files not shown\n" in seen["prompt"]


def test_discover_files_notes_files_cut_from_tree(monkeypatch):
    from autoloop.triage_issues import discover_files

    cfg = _cfg(tree_truncation=10, tree_paths=["app/"])
    seen = {}

    def fake_load(repo_dir, tree_paths=()):
        seen["tree_paths"] = tree_paths
        return "app/a.ts\napp/b.ts\napp/c.ts\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        seen["prompt"] = prompt
        return ClaudeResult(json.dumps({"files_to_modify": []}), 0.01, 100, 50, 0, 0, True)

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    discover_files({"number": 1, "title": "T", "body": "b"}, cfg, Path("/fake/repo"))
    assert seen["tree_paths"] == ["app/"]
    assert "Project structure:\napp/a.ts\n... 2 more files not shown\n" in seen["prompt"]


def test_triage_issue_accepts_repo_context(tmp_path, monkeypatch):
    """triage_issue accepts a RepoContext as its first parameter and threads repo_dir."""
    cfg = _cfg()
    captured = {}

    def fake_load(repo_dir, tree_paths=()):
        captured["repo_dir"] = repo_dir
        return "src/module.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "ready",
                    "points": 2,
                    "priority": "p1",
                    "reason": "ok",
                    "files_missing": False,
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)
    monkeypatch.setattr("autoloop.triage_issues.list_issues_with_labels", lambda cfg, labels: [])

    class FakeResult:
        returncode = 0

    ctx = _mock_ctx(repo_dir=tmp_path)
    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, {"number": 1, "title": "Test", "body": "body"}, cfg)

    assert captured["repo_dir"] == tmp_path


def test_triage_issue_repo_context_overrides_cwd(tmp_path, monkeypatch):
    """File operations target RepoContext.repo_dir, not the process cwd."""
    cfg = _cfg()
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    cwd_dir = tmp_path / "cwd"
    cwd_dir.mkdir()

    captured = {}

    def fake_load(repo_dir, tree_paths=()):
        captured["repo_dir"] = repo_dir
        return "src/module.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)
    monkeypatch.chdir(cwd_dir)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps(
                {
                    "verdict": "ready",
                    "points": 2,
                    "priority": "p1",
                    "reason": "ok",
                    "files_missing": False,
                }
            ),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)
    monkeypatch.setattr("autoloop.triage_issues.list_issues_with_labels", lambda cfg, labels: [])

    class FakeResult:
        returncode = 0

    ctx = _mock_ctx(repo_dir=repo_dir)
    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        from autoloop.triage_issues import triage_issue

        triage_issue(ctx, {"number": 1, "title": "Test", "body": "body"}, cfg)

    assert captured["repo_dir"] == repo_dir
    assert captured["repo_dir"] != cwd_dir


def test_discover_files_uses_repo_dir(tmp_path, monkeypatch):
    """discover_files passes repo_dir to validate_discovered_files, not Path.cwd()."""
    cfg = _cfg()
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "src").mkdir()
    (repo_dir / "src" / "real.py").touch()

    def fake_load(rd, tree_paths=()):
        return "src/real.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_run_claude(prompt, model, timeout, **kwargs):
        return ClaudeResult(
            json.dumps({"files_to_modify": [{"path": "src/real.py", "reason": "main"}]}),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    from autoloop.triage_issues import discover_files

    files, result = discover_files({"number": 1, "title": "T", "body": "b"}, cfg, repo_dir)
    assert len(files) == 1
    assert files[0]["path"] == "src/real.py"


def test_log_run_uses_data_dir(tmp_path):
    """log_run writes to data_dir, not Path.cwd()."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    log_run(1, True, 1, 1.0, 0.01, data_dir, model="model-a")

    log_file = data_dir / "run_history.jsonl"
    assert log_file.exists()
    entry = json.loads(log_file.read_text().strip())
    assert entry["issue"] == 1


def test_no_bare_path_cwd_in_triage_functions():
    """No function (except main's fallback) should call Path.cwd() directly."""
    import inspect

    import autoloop.triage_issues as mod

    for name, func in inspect.getmembers(mod, inspect.isfunction):
        if name == "main":
            continue
        if func.__module__ != "autoloop.triage_issues":
            continue
        source = inspect.getsource(func)
        assert "Path.cwd()" not in source, (
            f"{name}() contains Path.cwd() — use repo_dir or data_dir parameter instead"
        )


# --- fetch_issue_comments ---


def test_fetch_issue_comments_success():
    cfg = _cfg(repo="acme/widgets")
    comments_data = {
        "comments": [
            {"body": "First comment", "authorAssociation": "OWNER"},
            {"body": "Second comment", "authorAssociation": "MEMBER"},
        ]
    }

    class FakeResult:
        returncode = 0
        stdout = json.dumps(comments_data)

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        result = fetch_issue_comments(42, cfg)

    assert result == ["First comment", "Second comment"]


def test_fetch_issue_comments_failure():
    cfg = _cfg(repo="acme/widgets")

    class FakeResult:
        returncode = 1
        stdout = ""

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        result = fetch_issue_comments(42, cfg)

    assert result == []


def test_fetch_issue_comments_empty():
    cfg = _cfg(repo="acme/widgets")

    class FakeResult:
        returncode = 0
        stdout = json.dumps({"comments": []})

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        result = fetch_issue_comments(42, cfg)

    assert result == []


def test_fetch_issue_comments_skips_empty_bodies():
    cfg = _cfg(repo="acme/widgets")
    comments_data = {
        "comments": [
            {"body": "Real comment", "authorAssociation": "OWNER"},
            {"body": "", "authorAssociation": "OWNER"},
            {"body": "Another comment", "authorAssociation": "COLLABORATOR"},
        ]
    }

    class FakeResult:
        returncode = 0
        stdout = json.dumps(comments_data)

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        result = fetch_issue_comments(42, cfg)

    assert result == ["Real comment", "Another comment"]


def test_fetch_issue_comments_filters_non_collaborator():
    """Comments with authorAssociation NONE are excluded from the result."""
    cfg = _cfg(repo="acme/widgets")
    comments_data = {
        "comments": [
            {"body": "Trusted comment", "authorAssociation": "OWNER"},
            {"body": "Spam from outsider", "authorAssociation": "NONE"},
            {"body": "Collaborator note", "authorAssociation": "COLLABORATOR"},
            {"body": "Random contributor", "authorAssociation": "CONTRIBUTOR"},
            {"body": "Member note", "authorAssociation": "MEMBER"},
        ]
    }

    class FakeResult:
        returncode = 0
        stdout = json.dumps(comments_data)

    with patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()):
        result = fetch_issue_comments(42, cfg)

    assert result == ["Trusted comment", "Collaborator note", "Member note"]
    assert "Spam from outsider" not in result
    assert "Random contributor" not in result


def test_fetch_issue_comments_logs_skipped_count(caplog):
    """Skipped non-collaborator comments are reported via logging."""
    import logging

    cfg = _cfg(repo="acme/widgets")
    comments_data = {
        "comments": [
            {"body": "Keeper", "authorAssociation": "OWNER"},
            {"body": "Dropped", "authorAssociation": "NONE"},
            {"body": "Also dropped", "authorAssociation": "CONTRIBUTOR"},
        ]
    }

    class FakeResult:
        returncode = 0
        stdout = json.dumps(comments_data)

    with (
        patch("autoloop.triage_issues.subprocess.run", return_value=FakeResult()),
        caplog.at_level(logging.INFO),
    ):
        result = fetch_issue_comments(42, cfg)

    assert len(result) == 1
    assert "skipped 2 non-collaborator" in caplog.text


# --- format_comments_for_prompt ---


def test_format_comments_for_prompt_with_comments():
    result = format_comments_for_prompt(["First", "Second"])
    assert "--- Issue Comments ---" in result
    assert "Comment 1:\nFirst" in result
    assert "Comment 2:\nSecond" in result


def test_format_comments_for_prompt_empty():
    assert format_comments_for_prompt([]) == ""


def test_format_comments_for_prompt_truncates_at_max_chars():
    long_comment = "x" * 500
    result = format_comments_for_prompt([long_comment], max_chars=100)
    assert len(result) <= 100 + len("\n\n[Comments truncated.]")
    assert "[Comments truncated.]" in result
    assert "x" * 500 not in result


def test_format_comments_for_prompt_no_truncation_within_budget():
    result = format_comments_for_prompt(["Short"], max_chars=1000)
    assert "[Comments truncated.]" not in result
    assert "Short" in result


# --- evaluate_issue includes comments ---


def test_evaluate_issue_includes_comments_in_prompt(monkeypatch):
    """Comments fetched from the issue should appear in the triage prompt."""
    cfg = _cfg()

    def fake_load(repo_dir, tree_paths=()):
        return "src/module.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    def fake_fetch_comments(issue_number, cfg):
        return ["Scope narrowed to module X only", "Reviewer correction: skip Y"]

    monkeypatch.setattr("autoloop.triage_issues.fetch_issue_comments", fake_fetch_comments)

    captured = {}

    def fake_run_claude(prompt, model, timeout, **kwargs):
        captured["prompt"] = prompt
        return ClaudeResult(
            json.dumps({"verdict": "ready", "points": 1, "priority": "p1", "reason": "ok"}),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    from autoloop.triage_issues import evaluate_issue

    issue = {"number": 1, "title": "Test", "body": "Issue body here"}
    evaluate_issue(issue, cfg, Path("/fake/repo"))

    assert "--- Issue Comments ---" in captured["prompt"]
    assert "Scope narrowed to module X only" in captured["prompt"]
    assert "Reviewer correction: skip Y" in captured["prompt"]


def test_evaluate_issue_comment_changes_requirement_appears_verbatim(monkeypatch):
    """When a comment changes a requirement, it must appear verbatim in the prompt."""
    cfg = _cfg()

    def fake_load(repo_dir, tree_paths=()):
        return "src/module.py\n", "# CLAUDE.md"

    monkeypatch.setattr("autoloop.triage_issues.load_project_context", fake_load)

    requirement_comment = (
        "Update: the feature should only apply to public methods, "
        "not private ones. The acceptance criteria in the body are outdated."
    )

    def fake_fetch_comments(issue_number, cfg):
        return [requirement_comment]

    monkeypatch.setattr("autoloop.triage_issues.fetch_issue_comments", fake_fetch_comments)

    captured = {}

    def fake_run_claude(prompt, model, timeout, **kwargs):
        captured["prompt"] = prompt
        return ClaudeResult(
            json.dumps({"verdict": "ready", "points": 1, "priority": "p1", "reason": "ok"}),
            0.01,
            100,
            50,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    from autoloop.triage_issues import evaluate_issue

    issue = {"number": 10, "title": "Add method filter", "body": "Original body"}
    evaluate_issue(issue, cfg, Path("/fake/repo"))

    assert requirement_comment in captured["prompt"]


# --- decomposed parent: redirect dependents, close as not planned (#531) ---


def test_last_sub_issues_sequential_chain_keeps_only_last():
    from autoloop.triage_issues import last_sub_issues

    decomposition = _two_step_decomposition()["decomposition"]
    assert last_sub_issues(decomposition, {1: 41, 2: 42}) == [42]


def test_last_sub_issues_independent_steps_keeps_all():
    from autoloop.triage_issues import last_sub_issues

    decomposition = [
        {"order": 1, "title": "A", "depends_on": []},
        {"order": 2, "title": "B", "depends_on": []},
        {"order": 3, "title": "C", "depends_on": [1]},
    ]
    assert last_sub_issues(decomposition, {1: 41, 2: 42, 3: 43}) == [42, 43]


def test_last_sub_issues_ignores_edges_from_uncreated_steps():
    from autoloop.triage_issues import last_sub_issues

    decomposition = _two_step_decomposition()["decomposition"]
    assert last_sub_issues(decomposition, {1: 41}) == [41]


def test_replace_dependency_swaps_parent_for_sub_issues():
    from autoloop.triage_issues import replace_dependency

    body = "## Summary\nDo X\n\nDepends on: #3, #500 and #7\n\nSee #500 for context."
    result = replace_dependency(body, 500, [501, 502])
    assert "Depends on: #3, #501, #502, #7" in result
    assert "See #500 for context." in result


def test_replace_dependency_no_duplicates_and_leaves_other_numbers():
    from autoloop.triage_issues import replace_dependency

    assert replace_dependency("Depends on: #502, #500", 500, [502]) == "Depends on: #502"
    assert replace_dependency("Depends on: #5000", 500, [502]) == "Depends on: #5000"


def test_replace_dependency_leaves_code_samples_unchanged():
    from autoloop.triage_issues import replace_dependency

    body = (
        "Example:\n\n"
        "```python\n"
        'sample = "The quick brown fox — über.\\nDepends on: #500\\n"\n'
        "```\n\n"
        "Inline `Depends on: #500` stays.\n\n"
        "Depends on: #500\n"
    )
    result = replace_dependency(body, 500, [501, 502])
    assert 'sample = "The quick brown fox — über.\\nDepends on: #500\\n"' in result
    assert "Inline `Depends on: #500` stays." in result
    assert result.endswith("Depends on: #501, #502\n")


def test_replace_dependency_leaves_samples_unchanged_with_crlf():
    """Only the real line is rewritten; samples keep their numbers (#645)."""
    from autoloop.triage_issues import replace_dependency

    body = (
        "Quote `Depends on: #500` — über\r\n\r\n```python\r\nDepends on: #500\r\n```\r\n\r\n"
        "Depends on: {}\r\n\r\n~~~\r\nDepends on: #500\r\n~~~\r\n"
    )
    result = replace_dependency(body.format("#3 and #500"), 500, [501, 502])
    assert result == body.format("#3, #501, #502")


def test_extract_parent_dependency_numbers_ignores_fenced_sample():
    """Sub-issues must not inherit a dependency from the parent's sample (#645)."""
    sample = "```markdown\n## Dependencies\nDepends on: #305\n```\n\n"
    assert _extract_parent_dependency_numbers(sample) == []
    body = sample + "## Dependencies\n- `#306`\n"
    assert _extract_parent_dependency_numbers(body) == [306]


@pytest.mark.parametrize("fenced", [True, False])
def test_triage_issue_protected_path_in_fenced_sample(monkeypatch, fenced):
    """Only a **Files:** line outside a code fence routes to needs-human (#645)."""
    cfg = _cfg(protected_paths=["config/"])
    monkeypatch.setattr(
        "autoloop.triage_issues.load_project_context", lambda *_a, **_k: ("", "# CLAUDE.md")
    )
    verdict = {"verdict": "ready", "points": 1, "priority": "p1", "reason": "ok"}
    monkeypatch.setattr(
        "autoloop.triage_issues.run_claude",
        lambda *_a, **_k: ClaudeResult(json.dumps(verdict), 0.01, 100, 50, 0, 0, True),
    )
    monkeypatch.setattr("autoloop.triage_issues.list_issues_with_labels", lambda *_a: [])
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    line = "**Files:** `config/app.toml`"
    body = f"```markdown\n{line}\n```\n" if fenced else line
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import triage_issue

        triage_issue(_mock_ctx(), {"number": 60, "title": "Jump", "body": body}, cfg)

    labels = [c[c.index("--add-label") + 1] for c in calls if "--add-label" in c]
    assert any("needs-human" in label for label in labels) is not fenced
    assert any("ready" in label for label in labels) is fenced


def test_build_dependency_rewrite_comment_names_parent_and_sub_issues():
    from autoloop.triage_issues import build_dependency_rewrite_comment

    comment = build_dependency_rewrite_comment(500, [502])
    assert "#500" in comment
    assert "Depends on: #502" in comment


def _two_step_triage_result() -> dict:
    return {"points": 5, **_two_step_decomposition()}


def _fake_gh_with_open_issues(open_issues: list[dict], calls: list[list[str]]):
    counter = {"n": 600}

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        if cmd[:3] == ["gh", "issue", "list"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(open_issues))
        if cmd[:3] == ["gh", "issue", "create"]:
            counter["n"] += 1
            return SimpleNamespace(
                returncode=0, stdout=f"https://github.com/acme/widgets/issues/{counter['n']}"
            )
        return SimpleNamespace(returncode=0, stdout="")

    return fake_run


def test_list_open_dependents_filters_by_depends_on():
    cfg = _cfg(repo="acme/widgets")
    open_issues = [
        {"number": 1, "body": "Depends on: #500"},
        {"number": 2, "body": "Mentions #500 only"},
        {"number": 3, "body": None},
    ]
    calls: list[list[str]] = []
    fake = _fake_gh_with_open_issues(open_issues, calls)
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake):
        from autoloop.triage_issues import list_open_dependents

        assert [i["number"] for i in list_open_dependents(500, cfg)] == [1]
    assert calls[0][calls[0].index("--repo") + 1] == "acme/widgets"


def test_list_open_dependents_empty_when_gh_fails():
    cfg = _cfg()
    fail = SimpleNamespace(returncode=1, stdout="", stderr="boom")
    with patch("autoloop.triage_issues.subprocess.run", return_value=fail):
        from autoloop.triage_issues import list_open_dependents

        assert list_open_dependents(500, cfg) == []


def test_redirect_dependents_edits_and_comments_changed_issues():
    cfg = _cfg(repo="acme/widgets")
    open_issues = [
        {"number": 1, "body": "Depends on: #500"},
        {"number": 601, "body": "Depends on: #500"},
    ]
    calls: list[list[str]] = []
    fake = _fake_gh_with_open_issues(open_issues, calls)
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake):
        from autoloop.triage_issues import redirect_dependents

        assert redirect_dependents(500, [602], cfg, exclude=[601]) == [1]

    edits = [c for c in calls if c[:3] == ["gh", "issue", "edit"]]
    assert len(edits) == 1
    assert edits[0][3] == "1"
    assert edits[0][edits[0].index("--body") + 1] == "Depends on: #602"
    comments = [c for c in calls if c[:3] == ["gh", "issue", "comment"]]
    assert [c[3] for c in comments] == ["1"]


def test_redirect_dependents_skips_comment_when_edit_fails():
    cfg = _cfg()
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        if cmd[:3] == ["gh", "issue", "list"]:
            return SimpleNamespace(
                returncode=0, stdout=json.dumps([{"number": 1, "body": "Depends on: #500"}])
            )
        if cmd[:3] == ["gh", "issue", "edit"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")
        return SimpleNamespace(returncode=0, stdout="")

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake_run):
        from autoloop.triage_issues import redirect_dependents

        assert redirect_dependents(500, [602], cfg) == []
    assert not [c for c in calls if c[:3] == ["gh", "issue", "comment"]]


def test_decompose_issue_rewrites_dependents_to_last_sub_issue(monkeypatch):
    """Decomposing #P into #A then #B rewrites another issue's `Depends on: #P` to #B."""
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    open_issues = [{"number": 400, "body": "## Summary\nLater work\n\nDepends on: #500"}]
    calls: list[list[str]] = []
    fake = _fake_gh_with_open_issues(open_issues, calls)

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake):
        from autoloop.triage_issues import decompose_issue

        decompose_issue(500, _two_step_triage_result(), cfg, "parent summary")

    # Sub-issues are #601 (step 1) and #602 (step 2, depends on step 1).
    edits = [c for c in calls if c[:4] == ["gh", "issue", "edit", "400"]]
    assert len(edits) == 1
    new_body = edits[0][edits[0].index("--body") + 1]
    assert "Depends on: #602" in new_body
    assert "#500" not in new_body
    assert "#601" not in new_body
    assert any(c[:4] == ["gh", "issue", "comment", "400"] for c in calls)


def test_decompose_issue_closes_parent_as_not_planned(monkeypatch):
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    calls: list[list[str]] = []
    fake = _fake_gh_with_open_issues([], calls)

    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake):
        from autoloop.triage_issues import decompose_issue

        decompose_issue(500, _two_step_triage_result(), cfg, "parent summary")

    close_calls = [c for c in calls if c[:3] == ["gh", "issue", "close"]]
    assert len(close_calls) == 1
    assert close_calls[0][close_calls[0].index("--reason") + 1] == "not planned"


def test_create_sub_issues_by_step_maps_order_to_issue(monkeypatch):
    cfg = _cfg(repo="acme/widgets")
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    fake = _fake_gh_with_open_issues([], [])
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake):
        from autoloop.triage_issues import create_sub_issues_by_step

        assert create_sub_issues_by_step(500, _two_step_decomposition(), cfg) == {1: 601, 2: 602}


# --- Spec section references and oversized bodies (#578) ---


_SPEC_DOC = """\
# Design

## Storage Layer
Rows are written to the ledger table.

## Retry Policy
Retries back off exponentially.

## Metrics
Counters are exported hourly.
"""


def _spec_repo(tmp_path: Path) -> Path:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "design.md").write_text(_SPEC_DOC)
    (tmp_path / "notes.md").write_text(_SPEC_DOC)
    return tmp_path


def _build_prompt(issue: dict, cfg, repo_dir: Path) -> str:
    from autoloop.triage_issues import build_evaluation_prompt

    return build_evaluation_prompt(issue, cfg, repo_dir, "src/app.py\n", "# CLAUDE.md", "")


def test_resolve_spec_sections_parses_like_implement(tmp_path, caplog):
    import logging

    from autoloop.triage_issues import resolve_spec_sections

    repo = _spec_repo(tmp_path)
    cfg = _cfg(context_paths=["docs/*.md"])
    body = (
        "**Spec:** docs/design.md#storage-layer\n"
        "Spec: docs/design.md#retry-policy\n"
        "Spec: docs/design.md\n"
    )
    issue = {"number": 7, "title": "T", "body": body}

    with caplog.at_level(logging.WARNING):
        sections = resolve_spec_sections(issue, cfg, repo)

    assert len(sections) == 2
    assert "Rows are written to the ledger table." in sections[0]
    assert "Retries back off exponentially." in sections[1]
    # A Spec: line without #section is not a reference, as in implement.
    assert caplog.text == ""


def test_resolve_spec_sections_shares_budget_across_references(tmp_path):
    from autoloop.triage_issues import resolve_spec_sections

    repo = _spec_repo(tmp_path)
    cfg = _cfg(context_paths=["docs/*.md"], context_truncation=30)
    body = "Spec: docs/design.md#retry-policy\nSpec: docs/design.md#storage-layer"
    issue = {"number": 7, "title": "T", "body": body}

    sections = resolve_spec_sections(issue, cfg, repo)

    # The first section uses the whole budget, so the second is not added.
    assert len(sections) == 1
    assert len(sections[0].split(" ---\n", 1)[1]) <= 30


def test_build_evaluation_prompt_includes_only_referenced_section(tmp_path):
    repo = _spec_repo(tmp_path)
    cfg = _cfg(context_paths=["docs/*.md"])
    issue = {"number": 7, "title": "T", "body": "Spec: docs/design.md#retry-policy"}

    prompt = _build_prompt(issue, cfg, repo)

    assert "## Retry Policy\nRetries back off exponentially." in prompt
    assert "Rows are written to the ledger table." not in prompt
    assert "Counters are exported hourly." not in prompt


def test_resolve_spec_sections_missing_section_warns_without_raising(tmp_path, caplog):
    import logging

    repo = _spec_repo(tmp_path)
    cfg = _cfg(context_paths=["docs/*.md"])
    issue = {"number": 7, "title": "T", "body": "Spec: docs/design.md#no-such-section"}

    with caplog.at_level(logging.WARNING):
        prompt = _build_prompt(issue, cfg, repo)

    assert "docs/design.md#no-such-section" in caplog.text
    assert "REFERENCED SPEC SECTIONS" not in prompt


def test_resolve_spec_sections_path_outside_context_paths_warns(tmp_path, caplog):
    import logging

    repo = _spec_repo(tmp_path)
    cfg = _cfg(context_paths=["docs/*.md"])
    issue = {"number": 7, "title": "T", "body": "Spec: notes.md#retry-policy"}

    with caplog.at_level(logging.WARNING):
        prompt = _build_prompt(issue, cfg, repo)

    assert "notes.md#retry-policy" in caplog.text
    assert "outside context_paths" in caplog.text
    assert "Retries back off exponentially." not in prompt


def test_build_evaluation_prompt_unchanged_without_context_paths(tmp_path, caplog):
    import logging

    from autoloop.triage_issues import build_evaluation_prompt

    repo = _spec_repo(tmp_path)
    cfg = _cfg()
    tree, claude_md, comments_text = "src/app.py\n", "# CLAUDE.md", "\n\nComment 1:\nhi"
    for body in ["plain body", "Spec: docs/design.md#retry-policy\nmore text"]:
        issue = {"number": 7, "title": "T", "body": body}
        legacy = (
            build_triage_prompt(cfg)
            + "\n\nPROJECT STRUCTURE:\n"
            + tree[: cfg.tree_truncation]
            + "\n\nCLAUDE.md:\n"
            + claude_md
            + f"\n\nIssue #{issue['number']}: {issue['title']}\n\n"
            + body
            + comments_text
        )
        with caplog.at_level(logging.WARNING):
            prompt = build_evaluation_prompt(issue, cfg, repo, tree, claude_md, comments_text)
        assert prompt == legacy
    assert caplog.text == ""


def test_flag_oversized_body_boundary(caplog):
    import logging

    from autoloop.triage_issues import flag_oversized_body

    cfg = _cfg(spec_truncation=50)
    with caplog.at_level(logging.WARNING):
        assert flag_oversized_body({"number": 11, "body": "x" * 50}, cfg) is False
    assert caplog.text == ""

    with caplog.at_level(logging.WARNING):
        assert flag_oversized_body({"number": 12, "body": "x" * 51}, cfg) is True
    assert "#12" in caplog.text
    assert "spec_truncation" in caplog.text


def test_flag_oversized_body_disabled_when_limit_not_positive():
    from autoloop.triage_issues import flag_oversized_body

    assert flag_oversized_body({"number": 1, "body": "x" * 10}, _cfg(spec_truncation=0)) is False


def test_evaluate_issue_warns_for_oversized_body(monkeypatch, caplog):
    import logging

    cfg = _cfg(spec_truncation=5)
    monkeypatch.setattr(
        "autoloop.triage_issues.load_project_context",
        lambda repo_dir, tree_paths=(): ("", "# CLAUDE.md"),
    )
    monkeypatch.setattr("autoloop.triage_issues.fetch_issue_comments", lambda n, c: [])
    monkeypatch.setattr(
        "autoloop.triage_issues.run_claude",
        lambda *a, **k: ClaudeResult(
            json.dumps({"verdict": "ready", "points": 1, "priority": "p1", "reason": "ok"}),
            0.0,
            0,
            0,
            0,
            0,
            True,
        ),
    )
    from autoloop.triage_issues import evaluate_issue

    with caplog.at_level(logging.WARNING):
        evaluate_issue({"number": 21, "title": "T", "body": "123456"}, cfg, Path("/fake/repo"))
    assert "#21" in caplog.text


def test_load_project_context_without_claude_md(tmp_path):
    """No CLAUDE.md: load_project_context returns the missing-file note instead of raising."""
    from autoloop.implement_issue import NO_CONVENTIONS_NOTE

    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.ts").write_text("export {}\n")

    _tree, claude_md = load_project_context(tmp_path)

    assert claude_md == NO_CONVENTIONS_NOTE


def test_evaluate_issue_without_claude_md_puts_note_in_prompt(tmp_path, monkeypatch):
    from autoloop.implement_issue import NO_CONVENTIONS_NOTE
    from autoloop.triage_issues import evaluate_issue

    captured = {}

    def fake_run_claude(prompt, *a, **k):
        captured["prompt"] = prompt
        return ClaudeResult(
            json.dumps({"verdict": "ready", "points": 1, "priority": "p1", "reason": "ok"}),
            0.0,
            0,
            0,
            0,
            0,
            True,
        )

    monkeypatch.setattr("autoloop.triage_issues.fetch_issue_comments", lambda n, c: [])
    monkeypatch.setattr("autoloop.triage_issues.run_claude", fake_run_claude)

    verdict, _ = evaluate_issue({"number": 1, "title": "T", "body": ""}, _cfg(), tmp_path)

    assert verdict["verdict"] == "ready"
    assert f"CLAUDE.md:\n{NO_CONVENTIONS_NOTE}" in captured["prompt"]


# --- Sub-issues keep the parent's Spec: lines and labels (#635) ---


_SPEC_PARENT_BODY = (
    "## Summary\nfeat: jump\n\nSpec: SPEC.md#jumping\nSpec: SPEC.md#landing\n\nDepends on: #7\n"
)
_JUMP_STEP = {"order": 1, "title": "feat: jump", "files": ["src/fox/jump.py"]}


def _split_issue(monkeypatch, body: str, labels: list[dict] | None) -> list[list[str]]:
    """Split a parent into one sub-issue and return every command that was run."""
    from autoloop.triage_issues import create_sub_issues_by_step

    calls: list[list[str]] = []
    fake = _fake_gh_with_open_issues([], calls)
    monkeypatch.setattr("autoloop.triage_issues._filter_open_issues", lambda nums, cfg: nums)
    monkeypatch.setattr(
        "autoloop.triage_issues.suggest_sub_issue_fields", lambda *args, **kwargs: None
    )
    with patch("autoloop.triage_issues.subprocess.run", side_effect=fake):
        create_sub_issues_by_step(
            42, {"decomposition": [_JUMP_STEP]}, _cfg(repo="acme/widgets"), body, labels
        )
    return calls


def _created_body(call: list[str]) -> str:
    return call[call.index("--body") + 1]


def _created_labels(call: list[str]) -> list[str]:
    return [call[i + 1] for i, arg in enumerate(call) if arg == "--label"]


def _named(*names: str) -> list[dict]:
    return [{"name": name} for name in names]


def test_inherited_labels_skips_triage_state():
    from autoloop.triage_issues import inherited_labels

    state = ["ready", "needs-decomposition", "needs-human", "in-progress", "review-queue"]
    labels = _named("security", *state, "p0", "p1", "p2", "p3", "blocked", "enhancement")

    assert inherited_labels(labels, _cfg()) == ["security", "enhancement"]
    assert inherited_labels(None, _cfg()) == []


def test_inherited_labels_uses_configured_triage_labels():
    from autoloop.triage_issues import inherited_labels

    cfg = _cfg(triage_labels=["triaged"])
    assert inherited_labels(_named("triaged", "security"), cfg) == ["security"]


def test_label_args_quotes_names_gh_would_split():
    from autoloop.triage_issues import _label_args

    assert _label_args(["needs owner", "a11y, i18n", 'say "hi"']) == [
        "--label",
        "needs owner",
        "--label",
        '"a11y, i18n"',
        "--label",
        '"say ""hi"""',
    ]


def test_sub_issue_keeps_parent_spec_lines_and_labels(monkeypatch):
    from autoloop.implement_issue import parse_spec_references

    calls = _split_issue(
        monkeypatch, _SPEC_PARENT_BODY, _named("enhancement", "needs-owner-review", "p1")
    )

    assert len(calls) == 1  # labels are set by the create call, not added afterwards
    body = _created_body(calls[0])
    assert "\nSpec: SPEC.md#jumping\nSpec: SPEC.md#landing\n" in body
    assert parse_spec_references(body) == parse_spec_references(_SPEC_PARENT_BODY)
    assert _depends_on_lines(body) == ["Depends on: #7"]
    assert _extract_parent_number(body) == "42"
    assert _created_labels(calls[0]) == ["enhancement", "needs-owner-review"]


def test_sub_issue_of_plain_parent_has_no_spec_lines_or_labels(monkeypatch):
    calls = _split_issue(monkeypatch, "## Summary\nfeat: jump", None)

    assert len(calls) == 1
    body = _created_body(calls[0])
    assert calls[0] == [
        *["gh", "issue", "create", "--repo", "acme/widgets"],
        *["--title", "feat: jump", "--body", body],
    ]
    assert "Spec:" not in body
    assert "## Context\nParent issue: #42\n\n## Story Points" in body


def test_splitting_sub_issue_again_keeps_spec_lines_and_labels(monkeypatch):
    from autoloop.implement_issue import parse_spec_references

    labels = _named("enhancement", "needs-owner-review")
    first = _split_issue(monkeypatch, _SPEC_PARENT_BODY, labels)[0]
    second = _split_issue(monkeypatch, _created_body(first), _named(*_created_labels(first)))[0]

    assert parse_spec_references(_created_body(second)) == ["SPEC.md#jumping", "SPEC.md#landing"]
    assert _created_labels(second) == ["enhancement", "needs-owner-review"]


def test_blocked_is_still_added_after_creation(monkeypatch):
    create, edit = _split_issue(monkeypatch, "## Summary\nx", _named("blocked", "security"))

    assert _created_labels(create) == ["security"]
    assert edit[:4] == ["gh", "issue", "edit", "601"]
    assert edit[edit.index("--add-label") + 1] == "blocked"


def test_sub_issue_resolves_same_context_block_as_parent(monkeypatch, tmp_path):
    from autoloop import implement_issue
    from autoloop.config import AutoLoopConfig

    (tmp_path / "SPEC.md").write_text(
        "# Fox\n\n## Jumping\nThe fox jumps.\n\n## Landing\nThe fox lands.\n"
    )
    monkeypatch.setattr(implement_issue, "cfg", AutoLoopConfig(context_paths=["SPEC.md"]))
    body = _created_body(_split_issue(monkeypatch, _SPEC_PARENT_BODY, None)[0])

    block = implement_issue.build_context_block(body, tmp_path)

    assert "The fox jumps." in block
    assert "The fox lands." in block
    assert block == implement_issue.build_context_block(_SPEC_PARENT_BODY, tmp_path)

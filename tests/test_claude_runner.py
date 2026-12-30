from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import autoloop.claude_runner as claude_runner
from autoloop.claude_runner import ClaudeResult, extract_json_object, run_claude
from autoloop.config import AutoLoopConfig

_F = "`" * 3
_REPLY = {
    "verdict": "ready",
    "reason": f"Write `a.json`, `b.jsonl`; `--json`, `json.loads(x)`\n{_F}json\n{{}}\n{_F}",
}


@pytest.mark.parametrize("indent", [None, 2])
@pytest.mark.parametrize(
    "template",
    [
        "@",
        f"{_F}\n@\n{_F}",
        f"{_F}json\n@\n{_F}",
        f"{_F}JSON\n@\n{_F}",
        f"Here is the verdict:\n\n{_F}json\n@\n{_F}\n\nThe {{path}} is a guess.",
        "Verdict: @ Done.",
    ],
)
def test_extract_json_object_ignores_wrapping(template, indent):
    """Regression (#634): a wrapped reply parses to the same value as the bare JSON."""
    text = template.replace("@", json.dumps(_REPLY, indent=indent))
    assert extract_json_object(text, "verdict") == _REPLY


def test_extract_json_object_skips_stray_objects_in_prose():
    text = f'The default is {{}} or {{"a": 1}}, not {{x}}.\n{_F}json\n{json.dumps(_REPLY)}\n{_F}'
    assert extract_json_object(text, "verdict") == _REPLY


def test_extract_json_object_returns_first_match_on_any_key():
    assert extract_json_object('{"b": 1} {"a": 2}', "a", "b") == {"b": 1}


def test_extract_json_object_truncated_reply_does_not_return_inner_object():
    text = '{"verdict": "needs-decomposition", "decomposition": [{"order": 1}, {"ord'
    assert extract_json_object(text, "verdict") is None


@pytest.mark.parametrize("text", ["", "not json", "[1, 2]", '{"other": 1}', f"{_F}json\n{_F}"])
def test_extract_json_object_none_without_match(text):
    assert extract_json_object(text, "verdict") is None


_FULL_RESPONSE = {
    "result": "the response text",
    "total_cost_usd": 0.03978475,
    "usage": {
        "input_tokens": 2335,
        "cache_read_input_tokens": 16832,
        "cache_creation_input_tokens": 2903,
        "output_tokens": 62,
    },
}


def _fake_run(stdout="", returncode=0, raises=None):
    """Build a fake subprocess.run capturing the command it received."""
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        if raises is not None:
            raise raises
        return type("R", (), {"returncode": returncode, "stdout": stdout, "stderr": ""})()

    return fake_run, captured


def test_run_claude_parses_full_json(monkeypatch):
    fake_run, _ = _fake_run(stdout=json.dumps(_FULL_RESPONSE))
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    result = run_claude("do the thing", "opus", 900)

    assert result.success is True
    assert result.text == "the response text"
    assert result.cost_usd == 0.03978475
    assert result.input_tokens == 2335
    assert result.output_tokens == 62
    assert result.cache_read_tokens == 16832
    assert result.cache_creation_tokens == 2903


def test_run_claude_invokes_json_output_format(monkeypatch):
    fake_run, captured = _fake_run(stdout=json.dumps(_FULL_RESPONSE))
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    run_claude("prompt text", "sonnet", 90)

    cmd = captured["cmd"]
    assert cmd[:2] == ["claude", "-p"]
    assert cmd[cmd.index("--model") + 1] == "sonnet"
    assert cmd[cmd.index("--output-format") + 1] == "json"
    assert cmd[-1] == "prompt text"
    assert captured["kwargs"]["timeout"] == 90


def test_run_claude_missing_usage_defaults_to_zero(monkeypatch):
    fake_run, _ = _fake_run(stdout=json.dumps({"result": "hi", "total_cost_usd": 1.5}))
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    result = run_claude("p", "opus", 10)

    assert result.success is True
    assert result.text == "hi"
    assert result.cost_usd == 1.5
    assert result.input_tokens == 0
    assert result.output_tokens == 0
    assert result.cache_read_tokens == 0
    assert result.cache_creation_tokens == 0


def test_run_claude_parses_permission_denials(monkeypatch):
    denial = {"tool_name": "Bash", "tool_input": {"command": "git push nowhere-remote HEAD"}}
    response = {**_FULL_RESPONSE, "permission_denials": [denial]}
    fake_run, _ = _fake_run(stdout=json.dumps(response))
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    result = run_claude("p", "opus", 10)

    assert result.permission_denials == [denial]


def test_run_claude_missing_permission_denials_defaults_to_empty(monkeypatch):
    fake_run, _ = _fake_run(stdout=json.dumps(_FULL_RESPONSE))
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    result = run_claude("p", "opus", 10)

    assert result.permission_denials == []


def test_run_claude_defaults_cwd_to_none(monkeypatch):
    fake_run, captured = _fake_run(stdout=json.dumps(_FULL_RESPONSE))
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    run_claude("p", "opus", 10)

    assert captured["kwargs"]["cwd"] is None


def test_run_claude_no_module_level_repo_dir():
    """claude_runner should not have a module-level REPO_DIR attribute."""
    assert not hasattr(claude_runner, "REPO_DIR"), (
        "claude_runner should not have REPO_DIR; cwd is resolved at call time"
    )


def test_run_claude_uses_repo_dir_as_cwd(tmp_path, monkeypatch):
    """run_claude should pass repo_dir through to subprocess as cwd."""
    fake_run, captured = _fake_run(stdout=json.dumps(_FULL_RESPONSE))
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    run_claude("p", "opus", 10, repo_dir=tmp_path)

    assert captured["kwargs"]["cwd"] == tmp_path


def test_run_claude_timeout_returns_failure(monkeypatch):
    fake_run, _ = _fake_run(raises=subprocess.TimeoutExpired(cmd="claude", timeout=1))
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    result = run_claude("p", "opus", 1)

    assert result == ClaudeResult("", 0, 0, 0, 0, 0, success=False, timed_out=True)
    assert result.timed_out is True


def test_run_claude_nonzero_exit_returns_failure(monkeypatch):
    fake_run, _ = _fake_run(stdout="boom", returncode=1)
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    result = run_claude("p", "opus", 10)

    assert result.success is False
    assert result.timed_out is False
    assert result.cost_usd == 0
    assert result.input_tokens == 0


_LIMIT = "You've hit your session limit · resets 3pm"
_API_ERROR = {"type": "result", "subtype": "success", "is_error": True, "result": _LIMIT}
_MAX_TURNS = {"type": "result", "subtype": "error_max_turns", "is_error": True}


@pytest.mark.parametrize(
    ("stdout", "stderr", "returncode", "reason"),
    [
        (json.dumps(_API_ERROR), "", 1, _LIMIT),
        (json.dumps(_API_ERROR), "", 0, _LIMIT),
        (json.dumps(_MAX_TURNS | {"errors": ["Reached 5 turns"]}), "", 1, "Reached 5 turns"),
        (json.dumps(_MAX_TURNS), "", 1, "error_max_turns"),
        ("\n", "error: unknown option '--fox'\n", 1, "error: unknown option '--fox'"),
        ("boom", "", 1, "boom"),
        ("[]", "Killed", 137, "[]"),
        ("", "", 143, "exit code 143"),
    ],
)
def test_run_claude_keeps_the_reason_of_a_failure(monkeypatch, stdout, stderr, returncode, reason):
    done = subprocess.CompletedProcess([], returncode, stdout, stderr)
    monkeypatch.setattr(claude_runner.subprocess, "run", lambda *a, **kw: done)

    result = run_claude("p", "opus", 10)

    assert (result.success, result.timed_out, result.text) == (False, False, "")
    assert result.error == f"Claude failed: {reason}"


def test_run_claude_counts_the_cost_of_a_failure(monkeypatch):
    fake_run, _ = _fake_run(stdout=json.dumps(_FULL_RESPONSE | _API_ERROR), returncode=1)
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)
    result = run_claude("p", "opus", 10)
    assert (result.success, result.cost_usd, result.output_tokens) == (False, 0.03978475, 62)


def test_run_claude_has_no_secret_in_the_reason(monkeypatch):
    token = "ghp_" + "a1B2" * 9
    fake_run, _ = _fake_run(stdout=f"bad token {token}", returncode=1)
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)
    assert run_claude("p", "opus", 10).error == "Claude failed: bad token ***"


def test_run_claude_that_cannot_be_started(monkeypatch):
    fake_run, _ = _fake_run(raises=FileNotFoundError(2, "No such file or directory", "claude"))
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)
    result = run_claude("p", "opus", 10)
    assert result.success is False
    assert result.error.startswith("Claude couldn't be started: ")


def test_run_claude_does_not_raise_on_timeout(monkeypatch):
    fake_run, _ = _fake_run(raises=subprocess.TimeoutExpired(cmd="claude", timeout=1))
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    result = run_claude("p", "opus", 1)
    assert isinstance(result, ClaudeResult)


def test_run_claude_invalid_json_falls_back_to_text(monkeypatch):
    fake_run, _ = _fake_run(stdout="plain text, not json")
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    result = run_claude("p", "opus", 10)

    assert result.success is True
    assert result.text == "plain text, not json"
    assert result.cost_usd == 0
    assert result.input_tokens == 0
    assert result.output_tokens == 0
    assert result.cache_read_tokens == 0
    assert result.cache_creation_tokens == 0


# --- Settings via --settings tests ---

_SETTINGS_JSON = json.dumps({"permissions": {"allow": ["Edit", "Write"]}})


def _fake_run_routed(
    *,
    git_stdout=None,
    git_returncode=0,
    git_raises=None,
    claude_stdout="",
    claude_returncode=0,
    claude_raises=None,
):
    """Build a fake subprocess.run that routes git vs claude calls."""
    call_log = []
    captured_settings = {}

    def fake_run(cmd, **kwargs):
        call_log.append({"cmd": list(cmd), "kwargs": kwargs})

        if cmd[0] == "git":
            if git_raises is not None:
                raise git_raises
            return type(
                "R",
                (),
                {
                    "returncode": git_returncode,
                    "stdout": git_stdout or "",
                    "stderr": "",
                },
            )()

        if "--settings" in cmd:
            idx = cmd.index("--settings")
            path = Path(cmd[idx + 1])
            if path.exists():
                captured_settings["path"] = path
                captured_settings["content"] = path.read_text()

        if claude_raises is not None:
            raise claude_raises
        return type(
            "R",
            (),
            {
                "returncode": claude_returncode,
                "stdout": claude_stdout,
                "stderr": "",
            },
        )()

    return fake_run, call_log, captured_settings


def test_settings_passed_when_git_show_succeeds(tmp_path, monkeypatch):
    """With valid origin/main settings, claude gets --settings pointing outside repo_dir."""
    fake_run, call_log, captured = _fake_run_routed(
        git_stdout=_SETTINGS_JSON,
        claude_stdout=json.dumps(_FULL_RESPONSE),
    )
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    run_claude("do stuff", "opus", 900, repo_dir=tmp_path)

    claude_call = next(c for c in call_log if c["cmd"][0] == "claude")
    cmd = claude_call["cmd"]
    assert "--settings" in cmd
    settings_path = Path(cmd[cmd.index("--settings") + 1])
    assert not str(settings_path).startswith(str(tmp_path))
    assert captured["content"] == _SETTINGS_JSON
    assert not settings_path.exists()


def test_settings_uses_origin_main_content(tmp_path, monkeypatch):
    """The --settings file contains origin/main content, not the working tree's."""
    main_settings = json.dumps({"permissions": {"allow": ["Edit"]}})
    fake_run, _, captured = _fake_run_routed(
        git_stdout=main_settings,
        claude_stdout=json.dumps(_FULL_RESPONSE),
    )
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    run_claude("p", "opus", 10, repo_dir=tmp_path)

    assert captured["content"] == main_settings


def test_no_settings_when_git_show_fails(tmp_path, monkeypatch):
    """When git show fails, command matches today's format with no --settings."""
    fake_run, call_log, _ = _fake_run_routed(
        git_returncode=128,
        claude_stdout=json.dumps(_FULL_RESPONSE),
    )
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    run_claude("p", "opus", 10, repo_dir=tmp_path)

    claude_call = next(c for c in call_log if c["cmd"][0] == "claude")
    assert claude_call["cmd"] == ["claude", "-p", "--model", "opus", "--output-format", "json", "p"]


def test_no_settings_when_git_returns_invalid_json(tmp_path, monkeypatch):
    """When git show returns non-JSON, command matches today's format."""
    fake_run, call_log, _ = _fake_run_routed(
        git_stdout="not valid json",
        claude_stdout=json.dumps(_FULL_RESPONSE),
    )
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    run_claude("p", "opus", 10, repo_dir=tmp_path)

    claude_call = next(c for c in call_log if c["cmd"][0] == "claude")
    assert claude_call["cmd"] == ["claude", "-p", "--model", "opus", "--output-format", "json", "p"]


def test_settings_file_removed_on_timeout(tmp_path, monkeypatch):
    """Temp settings file is deleted even when claude times out."""
    settings_path_holder = {}

    def fake_run(cmd, **kwargs):
        if cmd[0] == "git":
            return type("R", (), {"returncode": 0, "stdout": _SETTINGS_JSON, "stderr": ""})()
        if "--settings" in cmd:
            idx = cmd.index("--settings")
            path = Path(cmd[idx + 1])
            settings_path_holder["path"] = path
            assert path.exists()
        raise subprocess.TimeoutExpired(cmd="claude", timeout=1)

    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    result = run_claude("p", "opus", 1, repo_dir=tmp_path)

    assert result.timed_out is True
    assert not settings_path_holder["path"].exists()


def test_prompt_is_last_argv_with_settings(tmp_path, monkeypatch):
    """Prompt is always the final argv element, even with --settings."""
    fake_run, call_log, _ = _fake_run_routed(
        git_stdout=_SETTINGS_JSON,
        claude_stdout=json.dumps(_FULL_RESPONSE),
    )
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    run_claude("the prompt", "opus", 10, repo_dir=tmp_path)

    claude_call = next(c for c in call_log if c["cmd"][0] == "claude")
    assert claude_call["cmd"][-1] == "the prompt"


# --- Default branch resolution (#604) ---


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, check=True)


def _make_trunk_clone(tmp_path: Path, monkeypatch, *, set_origin_head: bool) -> Path:
    """Bare origin on trunk holding .claude/settings.json, plus a work clone."""
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "Test Bot")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "bot@example.com")
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "trunk", str(origin)], capture_output=True, check=True
    )
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "trunk")
    (seed / ".claude").mkdir()
    (seed / ".claude" / "settings.json").write_text(_SETTINGS_JSON)
    _git(seed, "add", ".claude/settings.json")
    _git(seed, "commit", "-m", "init")
    _git(seed, "push", str(origin), "trunk")
    work = tmp_path / "work"
    subprocess.run(["git", "clone", str(origin), str(work)], capture_output=True, check=True)
    if set_origin_head:
        _git(work, "remote", "set-head", "origin", "--auto")
    else:
        _git(work, "remote", "set-head", "origin", "--delete")
    return work


def test_fetch_settings_from_configured_trunk(tmp_path, monkeypatch):
    work = _make_trunk_clone(tmp_path, monkeypatch, set_origin_head=False)
    monkeypatch.chdir(work)

    content = claude_runner._fetch_main_settings(Path("."), AutoLoopConfig(default_branch="trunk"))

    assert content is not None
    assert json.loads(content) == json.loads(_SETTINGS_JSON)


def test_fetch_settings_from_detected_origin_head(tmp_path, monkeypatch):
    work = _make_trunk_clone(tmp_path, monkeypatch, set_origin_head=True)
    monkeypatch.chdir(work)

    content = claude_runner._fetch_main_settings(Path("."))

    assert content is not None
    assert json.loads(content) == json.loads(_SETTINGS_JSON)


def test_fetch_settings_unset_without_origin_head_misses_trunk(tmp_path, monkeypatch):
    """Without config or origin/HEAD the lookup falls back to origin/main, absent here."""
    work = _make_trunk_clone(tmp_path, monkeypatch, set_origin_head=False)

    assert claude_runner._fetch_main_settings(work) is None


def _fake_git_show(origin_head: str | None):
    """Fake subprocess.run answering origin/HEAD lookups and recording git show refs."""
    shown = []

    def fake_run(cmd, **kwargs):
        if "symbolic-ref" in cmd:
            if origin_head is None:
                return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=f"origin/{origin_head}\n", stderr="")
        shown.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, stdout=_SETTINGS_JSON, stderr="")

    return fake_run, shown


def test_fetch_settings_requests_configured_trunk_ref(tmp_path, monkeypatch):
    fake_run, shown = _fake_git_show(origin_head=None)
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    claude_runner._fetch_main_settings(tmp_path, AutoLoopConfig(default_branch="trunk"))

    assert shown == ["origin/trunk:.claude/settings.json"]


def test_fetch_settings_requests_detected_trunk_ref(tmp_path, monkeypatch):
    fake_run, shown = _fake_git_show(origin_head="trunk")
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    claude_runner._fetch_main_settings(tmp_path)

    assert shown == ["origin/trunk:.claude/settings.json"]


def test_fetch_settings_falls_back_to_origin_main_ref(tmp_path, monkeypatch):
    fake_run, shown = _fake_git_show(origin_head=None)
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    claude_runner._fetch_main_settings(tmp_path)

    assert shown == ["origin/main:.claude/settings.json"]


def test_run_claude_passes_trunk_settings(tmp_path, monkeypatch):
    """Regression (#604): trunk repos keep their allow/deny rules via --settings."""
    work = _make_trunk_clone(tmp_path, monkeypatch, set_origin_head=False)
    real_run = subprocess.run
    captured = {}

    def fake_run(cmd, **kwargs):
        if cmd[0] == "git":
            return real_run(cmd, **kwargs)
        captured["cmd"] = list(cmd)
        captured["content"] = Path(cmd[cmd.index("--settings") + 1]).read_text()
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(_FULL_RESPONSE), stderr="")

    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    run_claude("p", "opus", 10, repo_dir=work, cfg=AutoLoopConfig(default_branch="trunk"))

    assert "--settings" in captured["cmd"]
    assert json.loads(captured["content"]) == json.loads(_SETTINGS_JSON)


def test_no_hardcoded_origin_main_in_source():
    source = Path(claude_runner.__file__).read_text()
    assert "origin/main" not in source
    assert '"main"' not in source

"""Tests for autoloop fix-pr command."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from autoloop.fix_pr import (
    COMMENT_PREFIX,
    PrState,
    _get_unmerged_files,
    _parse_conflicting_files,
    abort_rebase,
    build_fix_checks_prompt,
    checkout_branch,
    commit_fixes,
    continue_rebase,
    ensure_pr_worktree,
    fix_pr,
    force_push,
    get_pr_info,
    has_staged_changes,
    is_behind_main,
    lint_check,
    post_pr_comment,
    rebase_on_main,
    restore_main,
    run_lint_fix,
    update_main,
    verify,
)

_REPO_DIR = Path("/fake/repo")


def _cfg(**overrides):
    defaults = {
        "repo": "acme-corp/widget",
        "impl_model": "opus",
        "impl_timeout": 600,
        "test_timeout": 60,
        "verify_cmd": "echo ok",
        "lint_command": "echo lint-ok",
        "implement_isolation": "off",
        "default_branch": "main",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _ctx(repo_dir=_REPO_DIR, data_dir=None):
    ns = SimpleNamespace(repo_dir=repo_dir)
    ns.data_dir = data_dir or repo_dir / ".autoloop-data"
    return ns


def _ok(stdout="", returncode=0):
    return type("R", (), {"returncode": returncode, "stdout": stdout, "stderr": ""})()


# --- No module-level REPO_DIR ---


def test_no_module_level_repo_dir():
    import autoloop.fix_pr as mod

    assert not hasattr(mod, "REPO_DIR"), "fix_pr should not have a module-level REPO_DIR"


# --- No Path.cwd() calls ---


def test_no_path_cwd_in_source():
    import inspect

    import autoloop.fix_pr as mod

    source = inspect.getsource(mod)
    assert "Path.cwd()" not in source, "fix_pr.py must not contain bare Path.cwd() calls"


# --- get_pr_info ---


def test_get_pr_info_returns_state():
    data = {
        "headRefName": "autoloop/42-fix",
        "state": "OPEN",
        "mergeable": "CONFLICTING",
        "statusCheckRollup": [
            {"name": "test", "conclusion": "FAILURE", "status": "COMPLETED"},
            {"name": "lint", "conclusion": "SUCCESS", "status": "COMPLETED"},
        ],
    }

    def fake_run(cmd, **kwargs):
        return _ok(stdout=json.dumps(data))

    import json

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        pr = get_pr_info(42, "acme/repo")

    assert pr.branch == "autoloop/42-fix"
    assert pr.state == "OPEN"
    assert pr.has_conflicts is True
    assert pr.failing_checks == ["test"]


def test_get_pr_info_no_failures():
    import json

    data = {
        "headRefName": "branch",
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [
            {"name": "test", "conclusion": "SUCCESS", "status": "COMPLETED"},
        ],
    }

    def fake_run(cmd, **kwargs):
        return _ok(stdout=json.dumps(data))

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        pr = get_pr_info(1, "acme/repo")

    assert pr.has_conflicts is False
    assert pr.failing_checks == []


def test_get_pr_info_returns_none_on_failure():
    def fake_run(cmd, **kwargs):
        return _ok(returncode=1)

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert get_pr_info(42, "acme/repo") is None


def test_get_pr_info_uses_repo():
    import json

    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return _ok(
            stdout=json.dumps(
                {
                    "headRefName": "b",
                    "state": "OPEN",
                    "mergeable": "MERGEABLE",
                    "statusCheckRollup": [],
                }
            )
        )

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        get_pr_info(42, "my-org/my-repo")

    assert captured["cmd"][captured["cmd"].index("--repo") + 1] == "my-org/my-repo"


# --- checkout_branch ---


def test_checkout_branch_returns_true_on_success():
    def fake_run(cmd, **kwargs):
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert checkout_branch("feature-branch", _REPO_DIR) is True


def test_checkout_branch_returns_false_on_failure():
    calls = [0]

    def fake_run(cmd, **kwargs):
        calls[0] += 1
        if calls[0] == 1:
            return _ok()
        return _ok(returncode=1)

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert checkout_branch("bad-branch", _REPO_DIR) is False


def test_checkout_branch_fetches_first():
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        checkout_branch("my-branch", _REPO_DIR)

    assert calls[0][:2] == ["git", "fetch"]
    assert "my-branch" in calls[0]
    assert calls[1][:2] == ["git", "checkout"]


# --- update_main ---


def test_update_main_fetches_origin():
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        update_main(_REPO_DIR, _cfg())

    assert calls[0] == ["git", "fetch", "origin", "main"]


# --- is_behind_main ---


def test_is_behind_main_true():
    def fake_run(cmd, **kwargs):
        return _ok(stdout="3\n")

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert is_behind_main("my-branch", _REPO_DIR, _cfg()) is True


def test_is_behind_main_false():
    def fake_run(cmd, **kwargs):
        return _ok(stdout="0\n")

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert is_behind_main("my-branch", _REPO_DIR, _cfg()) is False


def test_is_behind_main_handles_failure():
    def fake_run(cmd, **kwargs):
        return _ok(returncode=1)

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert is_behind_main("my-branch", _REPO_DIR, _cfg()) is False


# --- default branch resolution ---


def _record_default_branch_commands(cfg):
    """Run the four default-branch helpers against a fake git and return their commands."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok(stdout="0\n")

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        update_main(_REPO_DIR, cfg)
        is_behind_main("my-branch", _REPO_DIR, cfg)
        rebase_on_main(_REPO_DIR, cfg)
        restore_main(_REPO_DIR, cfg)
    return calls


def test_default_branch_helpers_use_configured_branch():
    from autoloop.config import AutoLoopConfig

    calls = _record_default_branch_commands(AutoLoopConfig(default_branch="trunk"))

    assert calls == [
        ["git", "fetch", "origin", "trunk"],
        ["git", "rev-list", "--count", "my-branch..origin/trunk"],
        ["git", "rebase", "origin/trunk"],
        ["git", "checkout", "trunk"],
    ]


def test_default_branch_helpers_fall_back_to_main_when_unset():
    from autoloop.config import AutoLoopConfig

    cfg = AutoLoopConfig()
    with patch("autoloop.config._detect_default_branch", return_value=""):
        calls = _record_default_branch_commands(cfg)

    assert calls == [
        ["git", "fetch", "origin", "main"],
        ["git", "rev-list", "--count", "my-branch..origin/main"],
        ["git", "rebase", "origin/main"],
        ["git", "checkout", "main"],
    ]


@pytest.mark.parametrize("module", ["fix_pr", "prune"])
def test_no_hardcoded_main_branch_in_source(module):
    source = (Path(__file__).parents[1] / "src" / "autoloop" / f"{module}.py").read_text()

    assert "origin/main" not in source
    assert '"main"' not in source
    assert "'main'" not in source


# --- _parse_conflicting_files ---


def test_parse_conflicting_files_merge_conflict():
    output = "CONFLICT (content): Merge conflict in src/main.py\nauto-merging src/ok.py\n"
    assert _parse_conflicting_files(output) == ["src/main.py"]


def test_parse_conflicting_files_multiple():
    output = (
        "CONFLICT (content): Merge conflict in src/a.py\n"
        "CONFLICT (content): Merge conflict in src/b.py\n"
    )
    assert _parse_conflicting_files(output) == ["src/a.py", "src/b.py"]


def test_parse_conflicting_files_no_conflicts():
    assert _parse_conflicting_files("Successfully rebased") == []


# --- _get_unmerged_files ---


def test_get_unmerged_files_finds_uu():
    def fake_run(cmd, **kwargs):
        return _ok(stdout="UU src/conflict.py\nM  src/clean.py\n")

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert _get_unmerged_files(_REPO_DIR) == ["src/conflict.py"]


def test_get_unmerged_files_finds_aa():
    def fake_run(cmd, **kwargs):
        return _ok(stdout="AA src/both_added.py\n")

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert _get_unmerged_files(_REPO_DIR) == ["src/both_added.py"]


def test_get_unmerged_files_empty():
    def fake_run(cmd, **kwargs):
        return _ok(stdout="M  src/clean.py\n")

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert _get_unmerged_files(_REPO_DIR) == []


# --- rebase_on_main ---


def test_rebase_clean():
    def fake_run(cmd, **kwargs):
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        clean, files = rebase_on_main(_REPO_DIR, _cfg())

    assert clean is True
    assert files == []


def test_rebase_with_conflicts_from_output():
    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "rebase"]:
            return _ok(
                returncode=1,
                stdout="CONFLICT (content): Merge conflict in src/main.py\n",
            )
        return _ok(stdout="")

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        clean, files = rebase_on_main(_REPO_DIR, _cfg())

    assert clean is False
    assert files == ["src/main.py"]


def test_rebase_falls_back_to_unmerged_files():
    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "rebase"]:
            return _ok(returncode=1, stdout="error: could not apply\n")
        if cmd[:2] == ["git", "status"]:
            return _ok(stdout="UU src/conflict.py\n")
        return _ok(stdout="")

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        clean, files = rebase_on_main(_REPO_DIR, _cfg())

    assert clean is False
    assert files == ["src/conflict.py"]


# --- continue_rebase ---


def test_continue_rebase_succeeds():
    def fake_run(cmd, **kwargs):
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert continue_rebase(_REPO_DIR) is True


def test_continue_rebase_fails_with_unresolved():
    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["git", "rebase", "--continue"]:
            return _ok(returncode=1)
        if cmd[:2] == ["git", "status"]:
            return _ok(stdout="UU src/conflict.py\n")
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert continue_rebase(_REPO_DIR) is False


def test_continue_rebase_respects_max_rounds(tmp_path):
    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["git", "rebase", "--continue"]:
            return _ok(returncode=1)
        if cmd[:2] == ["git", "status"]:
            return _ok(stdout="")
        return _ok()

    (tmp_path / ".git" / "rebase-merge").mkdir(parents=True)
    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert continue_rebase(tmp_path, max_rounds=3) is False


# --- run_lint_fix ---


def test_run_lint_fix_succeeds():
    def fake_run(cmd, **kwargs):
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        fixed, output = run_lint_fix(_cfg(), _REPO_DIR)

    assert fixed is True


def test_run_lint_fix_fails():
    calls = [0]

    def fake_run(cmd, **kwargs):
        calls[0] += 1
        if calls[0] == 3:
            return _ok(returncode=1, stdout="lint error")
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        fixed, output = run_lint_fix(_cfg(), _REPO_DIR)

    assert fixed is False


# --- verify ---


def test_verify_passes():
    def fake_run(cmd, **kwargs):
        return _ok(stdout="all tests passed")

    with patch("autoloop.fix_pr.run_shell", fake_run):
        passed, output = verify(_cfg(), _REPO_DIR)

    assert passed is True
    assert "all tests passed" in output


def test_verify_fails():
    def fake_run(cmd, **kwargs):
        return _ok(returncode=1, stdout="FAILED test_x")

    with patch("autoloop.fix_pr.run_shell", fake_run):
        passed, output = verify(_cfg(), _REPO_DIR)

    assert passed is False


def test_verify_uses_cfg_verify_cmd():
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _ok()

    with patch("autoloop.fix_pr.run_shell", fake_run):
        verify(_cfg(verify_cmd="make test"), _REPO_DIR)

    assert captured["cmd"] == "make test"
    assert captured["kwargs"]["cwd"] == _REPO_DIR


def test_verify_uses_cfg_test_timeout():
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["timeout"] = kwargs.get("timeout")
        return _ok()

    with patch("autoloop.fix_pr.run_shell", fake_run):
        verify(_cfg(test_timeout=30), _REPO_DIR)

    assert captured["timeout"] == 30


def test_verify_timeout_kills_test_process(orphan_probe, tmp_path):
    cfg = _cfg(verify_cmd=orphan_probe.command("grandchild"), test_timeout=2)

    with pytest.raises(subprocess.TimeoutExpired):
        verify(cfg, tmp_path)

    assert orphan_probe.alive() == []


# --- lint_check ---


def test_lint_check_passes():
    def fake_run(cmd, **kwargs):
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        passed, _ = lint_check(_cfg(), _REPO_DIR)

    assert passed is True


def test_lint_check_fails():
    def fake_run(cmd, **kwargs):
        return _ok(returncode=1, stdout="ruff error")

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        passed, output = lint_check(_cfg(), _REPO_DIR)

    assert passed is False
    assert "ruff error" in output


# --- has_staged_changes ---


def test_has_staged_changes_true():
    def fake_run(cmd, **kwargs):
        return _ok(stdout="M  src/file.py\n")

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert has_staged_changes(_REPO_DIR) is True


def test_has_staged_changes_false():
    def fake_run(cmd, **kwargs):
        return _ok(stdout="")

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert has_staged_changes(_REPO_DIR) is False


# --- commit_fixes ---


def test_commit_fixes_success():
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert commit_fixes(_REPO_DIR) is True

    assert calls[0][:2] == ["git", "add"]
    assert calls[1][:2] == ["git", "commit"]


# --- force_push ---


def test_force_push_success():
    def fake_run(cmd, **kwargs):
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert force_push("my-branch", _REPO_DIR) is True


def test_force_push_failure():
    def fake_run(cmd, **kwargs):
        return _ok(returncode=1)

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        assert force_push("my-branch", _REPO_DIR) is False


def test_force_push_uses_force_with_lease():
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        force_push("my-branch", _REPO_DIR)

    assert "--force-with-lease" in captured["cmd"]
    assert "my-branch" in captured["cmd"]


# --- abort_rebase ---


def test_abort_rebase_calls_git():
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        abort_rebase(_REPO_DIR)

    assert calls[0][:3] == ["git", "rebase", "--abort"]


# --- restore_main ---


def test_restore_main_checks_out_main():
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        restore_main(_REPO_DIR, _cfg())

    assert calls[0][:3] == ["git", "checkout", "main"]


# --- fix_pr orchestration ---


def _fake_pr_info(
    branch="autoloop/42-fix",
    state="OPEN",
    mergeable="MERGEABLE",
    has_conflicts=False,
    failing_checks=None,
):
    return PrState(
        number=42,
        branch=branch,
        state=state,
        mergeable=mergeable,
        has_conflicts=has_conflicts,
        failing_checks=failing_checks or [],
    )


def test_fix_pr_clean_rebase_no_check_failures(capsys):
    cfg = _cfg()
    ctx = _ctx()

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, str):
            return _ok(stdout="ok")
        return _ok()

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
        patch("autoloop.fix_pr.is_behind_main", return_value=True),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is True
    out = capsys.readouterr().out
    assert "Rebased cleanly" in out
    assert "fixed and pushed" in out


def test_fix_pr_nothing_to_fix(capsys):
    cfg = _cfg()
    ctx = _ctx()

    def fake_run(cmd, **kwargs):
        return _ok()

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
        patch("autoloop.fix_pr.is_behind_main", return_value=False),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is True
    out = capsys.readouterr().out
    assert "Nothing to fix" in out


def test_fix_pr_pr_not_found(capsys):
    cfg = _cfg()
    ctx = _ctx()

    with patch("autoloop.fix_pr.get_pr_info", return_value=None):
        result = fix_pr(ctx, 42, cfg)

    assert result is False
    out = capsys.readouterr().out
    assert "Could not find" in out


def test_fix_pr_pr_already_merged(capsys):
    cfg = _cfg()
    ctx = _ctx()

    with patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info(state="MERGED")):
        result = fix_pr(ctx, 42, cfg)

    assert result is False
    out = capsys.readouterr().out
    assert "merged" in out


def test_fix_pr_conflicts_resolved(capsys):
    cfg = _cfg()
    ctx = _ctx()

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["git", "rebase"]:
            if "--abort" in cmd or "--continue" in cmd:
                return _ok()
            return _ok(
                returncode=1,
                stdout="CONFLICT (content): Merge conflict in src/a.py\n",
            )
        if isinstance(cmd, list) and cmd[:2] == ["git", "status"]:
            return _ok(stdout="")
        if isinstance(cmd, str):
            return _ok(stdout="ok")
        return _ok()

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info(has_conflicts=True)),
        patch("autoloop.fix_pr.is_behind_main", return_value=True),
        patch("autoloop.fix_pr.resolve_conflicts_with_claude", return_value=True),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is True
    out = capsys.readouterr().out
    assert "Conflicts resolved" in out


def test_fix_pr_conflict_resolution_fails(capsys):
    cfg = _cfg()
    ctx = _ctx()

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["git", "rebase"]:
            if "--abort" in cmd:
                return _ok()
            return _ok(
                returncode=1,
                stdout="CONFLICT (content): Merge conflict in src/a.py\n",
            )
        if isinstance(cmd, list) and cmd[:2] == ["git", "status"]:
            return _ok(stdout="UU src/a.py\n")
        return _ok()

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info(has_conflicts=True)),
        patch("autoloop.fix_pr.is_behind_main", return_value=True),
        patch("autoloop.fix_pr.resolve_conflicts_with_claude", return_value=False),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is False
    out = capsys.readouterr().out
    assert "could not resolve" in out


def test_fix_pr_lint_failure_auto_fixed(capsys):
    cfg = _cfg()
    ctx = _ctx()
    lint_calls = [0]

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, str) and cfg.lint_command in cmd:
            lint_calls[0] += 1
            if lint_calls[0] == 1:
                return _ok(returncode=1, stdout="ruff error")
            return _ok()
        if isinstance(cmd, str):
            return _ok(stdout="ok")
        return _ok()

    with (
        patch(
            "autoloop.fix_pr.get_pr_info",
            return_value=_fake_pr_info(failing_checks=["lint"]),
        ),
        patch("autoloop.fix_pr.is_behind_main", return_value=False),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is True
    out = capsys.readouterr().out
    assert "Lint auto-fixed" in out


def test_fix_pr_test_failure_claude_fixes(capsys):
    cfg = _cfg()
    ctx = _ctx()
    verify_calls = [0]

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, str) and cfg.verify_cmd in cmd:
            verify_calls[0] += 1
            if verify_calls[0] <= 1:
                return _ok(returncode=1, stdout="FAILED test_x")
            return _ok(stdout="ok")
        if isinstance(cmd, str):
            return _ok()
        return _ok()

    with (
        patch(
            "autoloop.fix_pr.get_pr_info",
            return_value=_fake_pr_info(failing_checks=["test"]),
        ),
        patch("autoloop.fix_pr.is_behind_main", return_value=False),
        patch("autoloop.fix_pr.fix_checks_with_claude", return_value=True),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is True
    out = capsys.readouterr().out
    assert "Asking Claude to fix" in out


def test_fix_pr_push_failure(capsys):
    cfg = _cfg()
    ctx = _ctx()

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and "push" in cmd:
            return _ok(returncode=1)
        if isinstance(cmd, str):
            return _ok(stdout="ok")
        return _ok()

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
        patch("autoloop.fix_pr.is_behind_main", return_value=True),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is False
    out = capsys.readouterr().out
    assert "Push failed" in out


# --- review findings ---

_FINDING = "The quick brown fox is not handled"


def _recording_run(calls, *, dirty=False, verify_fail_first=False):
    """Fake subprocess.run/run_shell that records list commands and simulates git state."""
    verify_calls = [0]

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list):
            calls.append(cmd)
            if cmd[:2] == ["git", "status"] and dirty:
                return _ok(stdout=" M src/a.py\n")
            return _ok()
        if cmd == "echo ok":
            verify_calls[0] += 1
            if verify_fail_first and verify_calls[0] == 1:
                return _ok(returncode=1, stdout="FAILED test_widget_spins")
        return _ok(stdout="ok")

    return fake_run


def test_fix_pr_findings_run_claude_on_green_up_to_date_pr(capsys):
    cfg = _cfg()
    ctx = _ctx()
    calls = []
    fake_run = _recording_run(calls)

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
        patch("autoloop.fix_pr.is_behind_main", return_value=False),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
        patch(
            "autoloop.claude_runner.run_claude", return_value=SimpleNamespace(success=True)
        ) as mock_claude,
    ):
        result = fix_pr(ctx, 42, cfg, findings=_FINDING)

    assert result is True
    mock_claude.assert_called_once()
    assert _FINDING in mock_claude.call_args[0][0]
    assert "Nothing to fix" not in capsys.readouterr().out


@pytest.mark.parametrize("findings", [None, "", "  \n\t "])
def test_fix_pr_no_findings_green_pr_does_nothing(findings, capsys):
    cfg = _cfg()
    ctx = _ctx()
    calls = []
    fake_run = _recording_run(calls)

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
        patch("autoloop.fix_pr.is_behind_main", return_value=False),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
        patch("autoloop.claude_runner.run_claude") as mock_claude,
    ):
        result = fix_pr(ctx, 42, cfg, findings=findings)

    assert result is True
    assert "Nothing to fix." in capsys.readouterr().out
    mock_claude.assert_not_called()
    assert not any("push" in c for c in calls)


def test_fix_pr_findings_with_changes_pushes_and_returns_true(capsys):
    cfg = _cfg()
    ctx = _ctx()
    calls = []
    fake_run = _recording_run(calls, dirty=True)

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
        patch("autoloop.fix_pr.is_behind_main", return_value=False),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
        patch("autoloop.claude_runner.run_claude", return_value=SimpleNamespace(success=True)),
    ):
        result = fix_pr(ctx, 42, cfg, findings=_FINDING)

    assert result is True
    assert ["git", "push", "--force-with-lease", "origin", "autoloop/42-fix"] in calls
    comments = [c for c in calls if c[:3] == ["gh", "pr", "comment"]]
    assert "addressed review findings" in comments[-1][-1]
    assert "fixed and pushed" in capsys.readouterr().out


def test_fix_pr_findings_claude_failure_returns_false(capsys):
    cfg = _cfg()
    ctx = _ctx()
    calls = []
    fake_run = _recording_run(calls)

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
        patch("autoloop.fix_pr.is_behind_main", return_value=False),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
        patch("autoloop.claude_runner.run_claude", return_value=SimpleNamespace(success=False)),
    ):
        result = fix_pr(ctx, 42, cfg, findings=_FINDING)

    assert result is False
    assert not any("push" in c for c in calls)
    comments = [c for c in calls if c[:3] == ["gh", "pr", "comment"]]
    assert "could not address review findings" in comments[-1][-1]
    assert "could not address review findings" in capsys.readouterr().out


def test_fix_pr_findings_with_failing_checks_prompt_has_both():
    cfg = _cfg()
    ctx = _ctx()
    calls = []
    fake_run = _recording_run(calls, verify_fail_first=True)

    with (
        patch(
            "autoloop.fix_pr.get_pr_info",
            return_value=_fake_pr_info(failing_checks=["test"]),
        ),
        patch("autoloop.fix_pr.is_behind_main", return_value=False),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
        patch(
            "autoloop.claude_runner.run_claude", return_value=SimpleNamespace(success=True)
        ) as mock_claude,
    ):
        result = fix_pr(ctx, 42, cfg, findings=_FINDING)

    assert result is True
    mock_claude.assert_called_once()
    prompt = mock_claude.call_args[0][0]
    assert _FINDING in prompt
    assert "FAILED test_widget_spins" in prompt


def test_build_fix_checks_prompt_includes_findings():
    prompt = build_fix_checks_prompt("", _cfg(), findings=_FINDING)
    assert _FINDING in prompt
    assert "fix: address review findings" in prompt


def test_build_fix_checks_prompt_includes_errors_alongside_findings():
    prompt = build_fix_checks_prompt("FAILED test_widget_spins", _cfg(), findings=_FINDING)
    assert _FINDING in prompt
    assert "FAILED test_widget_spins" in prompt
    assert "echo ok" in prompt
    assert "echo lint-ok" in prompt


@pytest.mark.parametrize("findings", [None, "", "   "])
def test_build_fix_checks_prompt_without_findings_unchanged(findings):
    prompt = build_fix_checks_prompt("FAILED test_widget_spins", _cfg(), findings=findings)
    assert "FAILED test_widget_spins" in prompt
    assert "Review findings" not in prompt
    assert "fix: resolve failing checks after rebase" in prompt


# --- post_pr_comment ---


def test_post_pr_comment_calls_gh():
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        post_pr_comment(42, "acme-corp/widget", "Test message")

    assert calls[0][:3] == ["gh", "pr", "comment"]
    assert "42" in calls[0]
    assert "--repo" in calls[0]
    assert "acme-corp/widget" in calls[0]
    assert "--body" in calls[0]
    assert "Test message" in calls[0]


# --- fix_pr comment posting ---


def test_fix_pr_posts_success_comment_on_rebase(capsys):
    cfg = _cfg()
    ctx = _ctx()
    comments = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, str):
            return _ok(stdout="ok")
        return _ok()

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
        patch("autoloop.fix_pr.is_behind_main", return_value=True),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
        patch("autoloop.fix_pr.post_pr_comment", side_effect=lambda *a: comments.append(a)),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is True
    assert len(comments) == 1
    pr_num, repo, msg = comments[0]
    assert pr_num == 42
    assert repo == "acme-corp/widget"
    assert COMMENT_PREFIX in msg
    assert "Successfully" in msg
    assert "rebased on main" in msg
    assert "CI should pass now" in msg


def test_fix_pr_posts_success_comment_with_conflict_resolution(capsys):
    cfg = _cfg()
    ctx = _ctx()
    comments = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["git", "rebase"]:
            if "--abort" in cmd or "--continue" in cmd:
                return _ok()
            return _ok(
                returncode=1,
                stdout="CONFLICT (content): Merge conflict in src/a.py\n",
            )
        if isinstance(cmd, list) and cmd[:2] == ["git", "status"]:
            return _ok(stdout="")
        if isinstance(cmd, str):
            return _ok(stdout="ok")
        return _ok()

    with (
        patch(
            "autoloop.fix_pr.get_pr_info",
            return_value=_fake_pr_info(has_conflicts=True),
        ),
        patch("autoloop.fix_pr.is_behind_main", return_value=True),
        patch("autoloop.fix_pr.resolve_conflicts_with_claude", return_value=True),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
        patch("autoloop.fix_pr.post_pr_comment", side_effect=lambda *a: comments.append(a)),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is True
    assert len(comments) == 1
    _, _, msg = comments[0]
    assert "resolved merge conflicts" in msg


def test_fix_pr_posts_success_comment_with_check_fix(capsys):
    cfg = _cfg()
    ctx = _ctx()
    comments = []
    verify_calls = [0]

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, str) and cfg.verify_cmd in cmd:
            verify_calls[0] += 1
            if verify_calls[0] <= 1:
                return _ok(returncode=1, stdout="FAILED test_x")
            return _ok(stdout="ok")
        if isinstance(cmd, str):
            return _ok()
        if isinstance(cmd, list) and cmd[:2] == ["git", "status"]:
            return _ok(stdout="M  src/file.py\n")
        return _ok()

    with (
        patch(
            "autoloop.fix_pr.get_pr_info",
            return_value=_fake_pr_info(failing_checks=["test"]),
        ),
        patch("autoloop.fix_pr.is_behind_main", return_value=False),
        patch("autoloop.fix_pr.fix_checks_with_claude", return_value=True),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
        patch("autoloop.fix_pr.post_pr_comment", side_effect=lambda *a: comments.append(a)),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is True
    assert len(comments) == 1
    _, _, msg = comments[0]
    assert "fixed failing checks" in msg


def test_fix_pr_posts_failure_comment_on_checkout_fail(capsys):
    cfg = _cfg()
    ctx = _ctx()
    comments = []

    with (
        patch(
            "autoloop.fix_pr.get_pr_info",
            return_value=_fake_pr_info(branch="broken-branch"),
        ),
        patch("autoloop.fix_pr.checkout_branch", return_value=False),
        patch("autoloop.fix_pr.post_pr_comment", side_effect=lambda *a: comments.append(a)),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is False
    assert len(comments) == 1
    _, _, msg = comments[0]
    assert COMMENT_PREFIX in msg
    assert "Failed" in msg
    assert "checkout" in msg
    assert "broken-branch" in msg


def test_fix_pr_posts_failure_comment_on_rebase_fail(capsys):
    cfg = _cfg()
    ctx = _ctx()
    comments = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["git", "rebase"]:
            if "--abort" in cmd:
                return _ok()
            return _ok(returncode=1, stdout="error: could not apply\n")
        if isinstance(cmd, list) and cmd[:2] == ["git", "status"]:
            return _ok(stdout="")
        return _ok()

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
        patch("autoloop.fix_pr.is_behind_main", return_value=True),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
        patch("autoloop.fix_pr.post_pr_comment", side_effect=lambda *a: comments.append(a)),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is False
    assert len(comments) == 1
    _, _, msg = comments[0]
    assert COMMENT_PREFIX in msg
    assert "Failed" in msg
    assert "rebase" in msg


def test_fix_pr_posts_failure_comment_on_rebase_fail_with_conflicts(capsys):
    cfg = _cfg()
    ctx = _ctx()
    comments = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["git", "rebase"]:
            if "--abort" in cmd:
                return _ok()
            return _ok(
                returncode=1,
                stdout="CONFLICT (content): Merge conflict in src/a.py\n",
            )
        if isinstance(cmd, list) and cmd[:2] == ["git", "status"]:
            return _ok(stdout="UU src/a.py\n")
        return _ok()

    with (
        patch(
            "autoloop.fix_pr.get_pr_info",
            return_value=_fake_pr_info(has_conflicts=True),
        ),
        patch("autoloop.fix_pr.is_behind_main", return_value=True),
        patch("autoloop.fix_pr.resolve_conflicts_with_claude", return_value=False),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
        patch("autoloop.fix_pr.post_pr_comment", side_effect=lambda *a: comments.append(a)),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is False
    assert len(comments) == 1
    _, _, msg = comments[0]
    assert "Merge conflicts could not be resolved" in msg


def test_fix_pr_posts_failure_comment_on_checks_fail(capsys):
    cfg = _cfg()
    ctx = _ctx()
    comments = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, str):
            return _ok(returncode=1, stdout="ruff error")
        return _ok()

    with (
        patch(
            "autoloop.fix_pr.get_pr_info",
            return_value=_fake_pr_info(failing_checks=["lint", "test"]),
        ),
        patch("autoloop.fix_pr.is_behind_main", return_value=False),
        patch("autoloop.fix_pr.fix_checks_with_claude", return_value=False),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
        patch("autoloop.fix_pr.post_pr_comment", side_effect=lambda *a: comments.append(a)),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is False
    assert len(comments) == 1
    _, _, msg = comments[0]
    assert COMMENT_PREFIX in msg
    assert "failing checks" in msg
    assert "lint, test" in msg
    assert "Manual intervention" in msg


def test_fix_pr_posts_failure_comment_on_push_fail(capsys):
    cfg = _cfg()
    ctx = _ctx()
    comments = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and "push" in cmd:
            return _ok(returncode=1)
        if isinstance(cmd, str):
            return _ok(stdout="ok")
        return _ok()

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
        patch("autoloop.fix_pr.is_behind_main", return_value=True),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
        patch("autoloop.fix_pr.post_pr_comment", side_effect=lambda *a: comments.append(a)),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is False
    assert len(comments) == 1
    _, _, msg = comments[0]
    assert COMMENT_PREFIX in msg
    assert "force push" in msg
    assert "rejected" in msg


def test_fix_pr_posts_failure_comment_on_unexpected_error(capsys):
    cfg = _cfg()
    ctx = _ctx()
    comments = []

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
        patch("autoloop.fix_pr.checkout_branch", return_value=True),
        patch("autoloop.fix_pr.update_main", side_effect=RuntimeError("disk full")),
        patch("autoloop.fix_pr.restore_main"),
        patch("autoloop.fix_pr.post_pr_comment", side_effect=lambda *a: comments.append(a)),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is False
    assert len(comments) == 1
    _, _, msg = comments[0]
    assert COMMENT_PREFIX in msg
    assert "unexpected error" in msg
    assert "disk full" in msg


def test_fix_pr_no_comment_when_nothing_to_fix(capsys):
    cfg = _cfg()
    ctx = _ctx()
    comments = []

    def fake_run(cmd, **kwargs):
        return _ok()

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
        patch("autoloop.fix_pr.is_behind_main", return_value=False),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
        patch("autoloop.fix_pr.post_pr_comment", side_effect=lambda *a: comments.append(a)),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is True
    assert len(comments) == 0


def test_fix_pr_no_comment_when_pr_not_found():
    cfg = _cfg()
    ctx = _ctx()
    comments = []

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=None),
        patch("autoloop.fix_pr.post_pr_comment", side_effect=lambda *a: comments.append(a)),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is False
    assert len(comments) == 0


# --- RepoContext threading: ctx.repo_dir used instead of cwd ---


def test_fix_pr_uses_ctx_repo_dir_not_cwd(tmp_path, capsys):
    """Verify that git/file operations target ctx.repo_dir, not the process cwd."""
    repo_dir = tmp_path / "actual-repo"
    repo_dir.mkdir()
    cwd_dir = tmp_path / "wrong-cwd"
    cwd_dir.mkdir()

    ctx = _ctx(repo_dir=repo_dir)
    cfg = _cfg()

    captured_cwds = []

    def fake_run(cmd, **kwargs):
        if "cwd" in kwargs and kwargs["cwd"] is not None:
            captured_cwds.append(Path(kwargs["cwd"]))
        if isinstance(cmd, str):
            return _ok(stdout="ok")
        return _ok()

    import os

    orig_cwd = os.getcwd()
    try:
        os.chdir(cwd_dir)
        with (
            patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
            patch("autoloop.fix_pr.is_behind_main", return_value=False),
            patch("autoloop.fix_pr.subprocess.run", fake_run),
        ):
            result = fix_pr(ctx, 42, cfg)
    finally:
        os.chdir(orig_cwd)

    assert result is True
    for cwd_used in captured_cwds:
        assert cwd_used == repo_dir, (
            f"Expected cwd={repo_dir}, got cwd={cwd_used}. "
            "fix_pr should use ctx.repo_dir, not the process cwd."
        )
    assert cwd_dir not in captured_cwds


def test_checkout_branch_uses_repo_dir(tmp_path):
    """Verify checkout_branch passes repo_dir as cwd to subprocess."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    captured_cwds = []

    def fake_run(cmd, **kwargs):
        captured_cwds.append(kwargs.get("cwd"))
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        checkout_branch("my-branch", repo_dir)

    for cwd in captured_cwds:
        assert cwd == repo_dir


# --- ensure_pr_worktree ---


def test_ensure_pr_worktree_creates_new(tmp_path):
    """ensure_pr_worktree creates a detached worktree when it doesn't exist."""
    ctx = SimpleNamespace(
        repo_dir=tmp_path / "repo",
        worktree_dir=tmp_path / "worktrees",
    )
    ctx.repo_dir.mkdir()

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs))
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        result = ensure_pr_worktree(ctx, "autoloop/42-fix")

    assert result == tmp_path / "worktrees" / "autoloop/42-fix"
    assert (tmp_path / "worktrees").exists()
    assert len(calls) == 1
    assert calls[0][0][:3] == ["git", "worktree", "add"]
    assert "--detach" in calls[0][0]
    # Regression #407: without --quiet, "HEAD is now at ..." leaks into review-pr --json stdout
    assert "--quiet" in calls[0][0]
    assert str(result) in calls[0][0]


def test_ensure_pr_worktree_reuses_existing(tmp_path):
    """ensure_pr_worktree returns existing path without creating a new worktree."""
    wt_path = tmp_path / "worktrees" / "autoloop/42-fix"
    wt_path.mkdir(parents=True)
    ctx = SimpleNamespace(
        repo_dir=tmp_path / "repo",
        worktree_dir=tmp_path / "worktrees",
    )

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _ok()

    with patch("autoloop.fix_pr.subprocess.run", fake_run):
        result = ensure_pr_worktree(ctx, "autoloop/42-fix")

    assert result == wt_path
    assert len(calls) == 0


# --- fix_pr worktree isolation ---


def test_fix_pr_worktree_uses_worktree_path(tmp_path, capsys):
    """When implement_isolation='worktree', fix_pr uses worktree path for all cwd."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    wt_dir = tmp_path / "worktrees"
    wt_path = wt_dir / "autoloop/42-fix"
    wt_path.mkdir(parents=True)

    ctx = SimpleNamespace(repo_dir=repo_dir, worktree_dir=wt_dir)
    cfg = _cfg(implement_isolation="worktree")

    captured_cwds = []

    def fake_run(cmd, **kwargs):
        if "cwd" in kwargs and kwargs["cwd"] is not None:
            captured_cwds.append(Path(kwargs["cwd"]))
        if isinstance(cmd, str):
            return _ok(stdout="ok")
        return _ok()

    with (
        patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info()),
        patch("autoloop.fix_pr.is_behind_main", return_value=False),
        patch("autoloop.fix_pr.subprocess.run", fake_run),
        patch("autoloop.fix_pr.run_shell", fake_run),
    ):
        result = fix_pr(ctx, 42, cfg)

    assert result is True
    for cwd_used in captured_cwds:
        assert cwd_used == wt_path, (
            f"Expected cwd={wt_path}, got cwd={cwd_used}. "
            "fix_pr with worktree isolation should use worktree path."
        )


# --- No session detection in fix_pr ---


def test_no_session_detection_in_fix_pr_module():
    """fix_pr.py must not reference detect_active_claude_session."""
    import inspect

    import autoloop.fix_pr as mod

    source = inspect.getsource(mod)
    assert "detect_active_claude_session" not in source


# --- implement_issue session detection skipped when worktree ---


def test_implement_main_skips_session_detection_when_worktree(tmp_path):
    """implement_issue.main() skips session detection when isolation is 'worktree'."""
    import autoloop.implement_issue as impl
    from autoloop.config import AutoLoopConfig

    old_cfg = impl.cfg
    try:
        cfg = AutoLoopConfig(implement_isolation="worktree")
        impl.cfg = cfg
        ctx = SimpleNamespace(repo_dir=tmp_path)

        with (
            patch.object(impl, "detect_active_claude_session") as mock_detect,
            patch.object(impl, "acquire_lock", return_value=True),
            patch.object(impl, "release_lock"),
            patch.object(impl, "cleanup_merged_labels"),
            patch.object(impl, "unblock_ready_issues"),
            patch.object(impl, "get_top_ready_issue", return_value=None),
        ):
            impl.main(ctx=ctx, max_issues=1)

        mock_detect.assert_not_called()
    finally:
        impl.cfg = old_cfg


def test_implement_main_runs_session_detection_when_off(tmp_path):
    """implement_issue.main() runs session detection when isolation is 'off'."""
    import autoloop.implement_issue as impl
    from autoloop.config import AutoLoopConfig

    old_cfg = impl.cfg
    try:
        cfg = AutoLoopConfig(implement_isolation="off")
        impl.cfg = cfg
        ctx = SimpleNamespace(repo_dir=tmp_path)

        with (
            patch.object(impl, "detect_active_claude_session", return_value=False) as mock_detect,
            patch.object(impl, "acquire_lock", return_value=True),
            patch.object(impl, "release_lock"),
            patch.object(impl, "cleanup_merged_labels"),
            patch.object(impl, "unblock_ready_issues"),
            patch.object(impl, "get_top_ready_issue", return_value=None),
        ):
            impl.main(ctx=ctx, max_issues=1)

        mock_detect.assert_called_once()
    finally:
        impl.cfg = old_cfg

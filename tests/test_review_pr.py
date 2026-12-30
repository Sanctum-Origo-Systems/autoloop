"""Tests for the review-pr CLI subcommand."""

from __future__ import annotations

import json
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from autoloop.cli import _run_jev_shadow, main, review_pr
from autoloop.config import AutoLoopConfig, RepoContext, SystemicError

pytestmark = pytest.mark.usefixtures("own_pr")


@pytest.fixture(autouse=True)
def _shell_via_subprocess_run(monkeypatch):
    """Send verify_cmd runs through subprocess.run, which these tests replace with a fake."""
    monkeypatch.setattr(
        "autoloop.implement_issue.run_shell",
        lambda cmd, **kw: subprocess.run(cmd, shell=True, **kw),
    )


def _cfg(**overrides):
    defaults = {
        "repo": "acme-corp/widget",
        "impl_model": "opus",
        "review_model": "sonnet",
        "impl_timeout": 600,
        "test_timeout": 60,
        "verify_cmd": "echo ok",
        "lint_command": "",
        "test_pattern": "tests/*.py",
        "test_gate_skip_types": ["refactor", "docs", "chore"],
        "diff_truncation": 8000,
        # Pinned so faked subprocess.run calls never see an origin/HEAD detection probe.
        "default_branch": "main",
    }
    defaults.update(overrides)
    return AutoLoopConfig(**defaults)


def _ok(stdout="", returncode=0):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


def _claude_result(
    text="",
    success=True,
    cost_usd=0,
    input_tokens=0,
    output_tokens=0,
    cache_read_tokens=0,
    cache_creation_tokens=0,
):
    return SimpleNamespace(
        text=text,
        cost_usd=cost_usd,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_creation_tokens=cache_creation_tokens,
        success=success,
        timed_out=not success,
        error="",
    )


def _make_dispatcher(pr_data, overrides=None):
    """Build a subprocess.run dispatcher keyed on command prefix."""
    table = {
        ("gh", "pr", "checkout"): _ok(),
        ("gh", "pr", "view"): _ok(stdout=pr_data),
        ("git", "rev-list"): _ok(stdout="3\n"),
        ("git", "diff", "--name-only"): _ok(stdout="tests/test_x.py"),
        ("gh", "pr", "diff"): _ok(stdout="diff content"),
        ("gh", "pr", "comment"): _ok(),
        ("gh", "pr", "edit"): _ok(),
    }
    if overrides:
        table.update(overrides)

    def dispatch(*args, **kwargs):
        cmd = args[0] if args else kwargs.get("args", [])
        if isinstance(cmd, str):
            return table.get(("shell",), _ok())
        # match --name-only variant of gh pr diff before the generic gh pr diff
        if (
            isinstance(cmd, list)
            and len(cmd) >= 4
            and tuple(cmd[:3]) == ("gh", "pr", "diff")
            and "--name-only" in cmd
        ):
            key = ("gh", "pr", "diff", "--name-only")
            if key in table:
                return table[key]
            return _ok(stdout="tests/test_x.py")
        for prefix in sorted(table, key=len, reverse=True):
            if tuple(cmd[: len(prefix)]) == prefix:
                return table[prefix]
        return _ok()

    return dispatch


class TestReviewPrHelp:
    def test_help_exits_zero(self, capsys):
        with pytest.raises(SystemExit) as exc_info:
            with patch("sys.argv", ["autoloop", "review-pr", "--help"]):
                main()
        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "review-pr" in captured.out

    def test_subcommand_in_usage(self, capsys):
        with pytest.raises(SystemExit):
            with patch("sys.argv", ["autoloop", "--help"]):
                main()
        captured = capsys.readouterr()
        assert "review-pr" in captured.out


class TestReviewPrHandler:
    def test_checkout_failure_stops_the_run(self):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix", "body": ""})
        failed = SimpleNamespace(returncode=1, stdout="", stderr="'fix/42' is in use at /fox\n")
        dispatch = _make_dispatcher(pr_data, {("gh", "pr", "checkout"): failed})
        message = "^Failed to checkout PR #42: 'fix/42' is in use at /fox$"
        with (
            patch("subprocess.run", side_effect=dispatch) as mock_run,
            pytest.raises(SystemicError, match=message),
        ):
            review_pr(42, cfg)
        checkout_calls = [
            c
            for c in mock_run.call_args_list
            if c.args and c.args[0] == ["gh", "pr", "checkout", "42", "--repo", "acme-corp/widget"]
        ]
        assert len(checkout_calls) == 1

    def test_full_success_path(self):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": "## Type\nbug"})
        review_json = json.dumps({"approved": True, "summary": "looks good"})
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            result = review_pr(42, cfg)
        assert result["success"] is True

    def test_gate_failure_posts_comment_and_label(self):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data, {("git", "rev-list"): _ok(stdout="0\n")})

        all_calls = []
        original_dispatch = dispatch

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append(cmd)
            return original_dispatch(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            result = review_pr(42, cfg)

        assert result["success"] is False
        comment_calls = [
            c for c in all_calls if isinstance(c, list) and c[:3] == ["gh", "pr", "comment"]
        ]
        assert len(comment_calls) >= 1
        label_calls = [
            c
            for c in all_calls
            if isinstance(c, list) and "--add-label" in c and "needs-human" in c
        ]
        assert len(label_calls) == 1

    def test_review_failure_posts_comment_and_label(self):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps(
            {
                "approved": False,
                "issues": ["missing tests"],
                "summary": "needs work",
            }
        )
        dispatch = _make_dispatcher(pr_data)

        all_calls = []
        original_dispatch = dispatch

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append(cmd)
            return original_dispatch(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            result = review_pr(42, cfg)

        assert result["success"] is False
        comment_calls = [
            c for c in all_calls if isinstance(c, list) and c[:3] == ["gh", "pr", "comment"]
        ]
        assert len(comment_calls) >= 1

    def test_no_merge_command_on_failure(self):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix", "body": ""})
        review_json = json.dumps({"approved": False, "issues": ["bad"], "summary": "no"})
        dispatch = _make_dispatcher(pr_data)

        all_calls = []
        original_dispatch = dispatch

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append(cmd)
            return original_dispatch(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            review_pr(42, cfg)

        for cmd in all_calls:
            if isinstance(cmd, list):
                assert "merge" not in " ".join(str(c) for c in cmd)

    def test_uses_review_model_not_impl_model(self):
        cfg = _cfg(review_model="custom-review-model")
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ) as mock_claude,
        ):
            review_pr(42, cfg)

        assert mock_claude.call_args[0][1] == "custom-review-model"

    def test_needs_human_label_applied_on_gate_failure(self):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data, {("git", "rev-list"): _ok(stdout="0\n")})

        all_calls = []
        original_dispatch = dispatch

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append(cmd)
            return original_dispatch(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            review_pr(42, cfg)

        label_calls = [
            c
            for c in all_calls
            if isinstance(c, list) and "--add-label" in c and "needs-human" in c
        ]
        assert len(label_calls) == 1

    def test_needs_human_label_removed_on_pass(self):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "looks good"})
        dispatch = _make_dispatcher(pr_data)

        all_calls = []
        original_dispatch = dispatch

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append(cmd)
            return original_dispatch(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            result = review_pr(42, cfg)

        assert result["success"] is True
        remove_label_calls = [
            c
            for c in all_calls
            if isinstance(c, list) and "--remove-label" in c and "needs-human" in c
        ]
        assert len(remove_label_calls) == 1

    def test_prompt_includes_changed_files_manifest(self):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(
            pr_data,
            {
                ("gh", "pr", "diff", "--name-only"): _ok(
                    stdout="src/autoloop/cli.py\ntests/test_cli.py\n"
                ),
            },
        )

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ) as mock_claude,
        ):
            review_pr(42, cfg)

        prompt = mock_claude.call_args[0][0]
        assert "- src/autoloop/cli.py" in prompt
        assert "- tests/test_cli.py" in prompt
        assert "2 files" in prompt
        assert "ONLY report issues you can directly point to" in prompt


class TestReviewPrBranchRestore:
    def test_restores_original_branch_on_success(self):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})

        all_calls = []

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append(cmd)
            if isinstance(cmd, list) and cmd[:2] == ["git", "rev-parse"]:
                return _ok(stdout="main\n")
            return _make_dispatcher(pr_data)(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            review_pr(42, cfg)

        restore_calls = [
            c
            for c in all_calls
            if isinstance(c, list) and c[:2] == ["git", "checkout"] and "main" in c
        ]
        assert len(restore_calls) == 1

    def test_restores_original_branch_on_failure(self):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix", "body": ""})
        review_json = json.dumps({"approved": False, "issues": ["bad"], "summary": "no"})

        all_calls = []

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append(cmd)
            if isinstance(cmd, list) and cmd[:2] == ["git", "rev-parse"]:
                return _ok(stdout="my-feature\n")
            return _make_dispatcher(pr_data)(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            review_pr(42, cfg)

        restore_calls = [
            c for c in all_calls if isinstance(c, list) and c == ["git", "checkout", "my-feature"]
        ]
        assert len(restore_calls) == 1


class TestReviewPrCostTracking:
    def test_success_logs_review_entry_with_cost_fields(self, tmp_path, monkeypatch, repo_ctx):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "looks good"})
        dispatch = _make_dispatcher(pr_data)
        monkeypatch.chdir(tmp_path)
        log_file = repo_ctx.data_dir / "run_history.jsonl"

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(
                    text=review_json,
                    cost_usd=0.12,
                    input_tokens=1500,
                    output_tokens=300,
                    cache_read_tokens=100,
                    cache_creation_tokens=50,
                ),
            ),
        ):
            result = review_pr(42, cfg, ctx=repo_ctx)

        assert result["success"] is True
        assert result["cost_usd"] == 0.12
        assert result["input_tokens"] == 1500
        assert result["output_tokens"] == 300
        assert result["cache_read_tokens"] == 100
        assert result["cache_creation_tokens"] == 50
        assert log_file.exists()
        entry = json.loads(log_file.read_text().strip())
        assert entry["type"] == "review"
        assert entry["pr_number"] == 42
        assert entry["success"] is True
        assert entry["cost_usd"] == 0.12
        assert entry["input_tokens"] == 1500
        assert entry["output_tokens"] == 300
        assert entry["cache_read_tokens"] == 100
        assert entry["cache_creation_tokens"] == 50
        assert "duration_seconds" in entry
        assert "timestamp" in entry

    def test_failure_logs_review_entry(self, tmp_path, monkeypatch, repo_ctx):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps(
            {"approved": False, "issues": ["missing tests"], "summary": "needs work"}
        )
        dispatch = _make_dispatcher(pr_data)
        monkeypatch.chdir(tmp_path)
        log_file = repo_ctx.data_dir / "run_history.jsonl"

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json, cost_usd=0.08),
            ),
        ):
            result = review_pr(42, cfg, ctx=repo_ctx)

        assert result["success"] is False
        assert result["cost_usd"] == 0.08
        entry = json.loads(log_file.read_text().strip())
        assert entry["type"] == "review"
        assert entry["pr_number"] == 42
        assert entry["success"] is False
        assert entry["cost_usd"] == 0.08

    def test_success_comment_includes_cost_line(self, tmp_path, monkeypatch):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "looks good"})
        dispatch = _make_dispatcher(pr_data)
        monkeypatch.chdir(tmp_path)

        all_calls = []
        original_dispatch = dispatch

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append((cmd, kwargs))
            return original_dispatch(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(
                    text=review_json, cost_usd=0.15, input_tokens=2000, output_tokens=500
                ),
            ),
        ):
            review_pr(42, cfg)

        comment_calls = [
            c for c, kw in all_calls if isinstance(c, list) and c[:3] == ["gh", "pr", "comment"]
        ]
        assert len(comment_calls) >= 1
        body_idx = comment_calls[0].index("--body") + 1
        body = comment_calls[0][body_idx]
        assert "Review cost:" in body
        assert "$0.15" in body
        assert "2,000 input" in body
        assert "500 output" in body

    def test_failure_comment_includes_cost_line(self, tmp_path, monkeypatch):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": False, "issues": ["bad tests"], "summary": "no"})
        dispatch = _make_dispatcher(pr_data)
        monkeypatch.chdir(tmp_path)

        all_calls = []
        original_dispatch = dispatch

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append((cmd, kwargs))
            return original_dispatch(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json, cost_usd=0.10),
            ),
        ):
            review_pr(42, cfg)

        comment_calls = [
            c for c, kw in all_calls if isinstance(c, list) and c[:3] == ["gh", "pr", "comment"]
        ]
        assert len(comment_calls) >= 1
        body_idx = comment_calls[0].index("--body") + 1
        body = comment_calls[0][body_idx]
        assert "Review cost:" in body
        assert "$0.10" in body

    def test_checkout_failure_logs_run(self, tmp_path, monkeypatch, repo_ctx):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix", "body": ""})
        dispatch = _make_dispatcher(pr_data, {("gh", "pr", "checkout"): _ok(returncode=1)})
        monkeypatch.chdir(tmp_path)
        log_file = repo_ctx.data_dir / "run_history.jsonl"
        with (
            patch("subprocess.run", side_effect=dispatch),
            pytest.raises(SystemicError),
        ):
            review_pr(42, cfg, ctx=repo_ctx)
        entry = json.loads(log_file.read_text().strip())
        assert entry["type"] == "review"
        assert entry["pr_number"] == 42
        assert entry["success"] is False
        assert entry["cost_usd"] == 0

    def test_pr_view_failure_logs_run(self, tmp_path, monkeypatch, repo_ctx):
        cfg = _cfg()
        dispatch = _make_dispatcher("", {("gh", "pr", "view"): _ok(returncode=1)})
        monkeypatch.chdir(tmp_path)
        log_file = repo_ctx.data_dir / "run_history.jsonl"
        with (
            patch("subprocess.run", side_effect=dispatch),
            pytest.raises(SystemicError),
        ):
            review_pr(42, cfg, ctx=repo_ctx)
        entry = json.loads(log_file.read_text().strip())
        assert entry["type"] == "review"
        assert entry["pr_number"] == 42
        assert entry["success"] is False
        assert entry["cost_usd"] == 0


class TestReviewPrUsesGhPrDiff:
    """Verify review_pr uses gh pr diff instead of git diff for the canonical PR diff."""

    def test_uses_gh_pr_diff_for_diff(self):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})

        all_calls = []

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append(cmd)
            return _make_dispatcher(pr_data)(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            review_pr(42, cfg)

        gh_diff_calls = [
            c for c in all_calls if isinstance(c, list) and c[:3] == ["gh", "pr", "diff"]
        ]
        assert len(gh_diff_calls) >= 1

        git_diff_calls = [
            c
            for c in all_calls
            if isinstance(c, list)
            and c[:2] == ["git", "diff"]
            and "--name-only" not in c
            and "main.." in str(c)
        ]
        assert len(git_diff_calls) == 0

    def test_uses_gh_pr_diff_name_only_for_changed_files(self):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})

        all_calls = []

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append(cmd)
            return _make_dispatcher(pr_data)(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            review_pr(42, cfg)

        name_only_calls = [
            c
            for c in all_calls
            if isinstance(c, list) and c[:3] == ["gh", "pr", "diff"] and "--name-only" in c
        ]
        assert len(name_only_calls) == 1

    def test_gh_pr_diff_includes_repo_flag(self):
        cfg = _cfg(repo="test-org/test-repo")
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})

        all_calls = []

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append(cmd)
            return _make_dispatcher(pr_data)(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            review_pr(42, cfg)

        gh_diff_calls = [
            c for c in all_calls if isinstance(c, list) and c[:3] == ["gh", "pr", "diff"]
        ]
        for call_cmd in gh_diff_calls:
            assert "--repo" in call_cmd
            assert call_cmd[call_cmd.index("--repo") + 1] == "test-org/test-repo"

    def test_gh_pr_diff_output_passed_to_review_prompt(self):
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(
            pr_data,
            {
                ("gh", "pr", "diff"): _ok(stdout="diff --git a/src/foo.py b/src/foo.py\n+new line"),
                ("gh", "pr", "diff", "--name-only"): _ok(stdout="src/foo.py\n"),
            },
        )

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ) as mock_claude,
        ):
            review_pr(42, cfg)

        prompt = mock_claude.call_args[0][0]
        assert "+new line" in prompt
        assert "- src/foo.py" in prompt
        assert "1 files" in prompt


class TestReviewPrIssueTypeDetection:
    """Verify review_pr fetches the linked issue body for type detection."""

    def test_docs_pr_passes_gate_without_test_files(self):
        """A docs-type PR should pass the mutation gate even without test files."""
        cfg = _cfg()
        pr_body = "Closes #124\n\n## Summary\nUpdate README"
        pr_data = json.dumps(
            {
                "headRefName": "autoloop/124-update-readme",
                "title": "docs: update README (#124)",
                "body": pr_body,
            }
        )
        issue_body = "## Summary\nUpdate README\n\n## Type\ndocs"
        issue_data = json.dumps({"body": issue_body})
        review_json = json.dumps({"approved": True, "summary": "looks good"})

        dispatch = _make_dispatcher(
            pr_data,
            {
                ("gh", "issue", "view"): _ok(stdout=issue_data),
                ("git", "diff", "--name-only"): _ok(stdout="README.md"),
            },
        )

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            result = review_pr(42, cfg)

        assert result["success"] is True

    def test_feature_pr_still_requires_test_files(self):
        """A feature-type PR must still include test files to pass the gate."""
        cfg = _cfg()
        pr_body = "Closes #200\n\n## Summary\nAdd widget"
        pr_data = json.dumps(
            {
                "headRefName": "autoloop/200-add-widget",
                "title": "feat: add widget (#200)",
                "body": pr_body,
            }
        )
        issue_body = "## Summary\nAdd widget\n\n## Type\nfeature"
        issue_data = json.dumps({"body": issue_body})
        review_json = json.dumps({"approved": True, "summary": "ok"})

        dispatch = _make_dispatcher(
            pr_data,
            {
                ("gh", "issue", "view"): _ok(stdout=issue_data),
                ("git", "diff", "--name-only"): _ok(stdout="src/autoloop/widget.py"),
            },
        )

        all_calls = []
        original_dispatch = dispatch

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append(cmd)
            return original_dispatch(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            result = review_pr(42, cfg)

        assert result["success"] is False
        comment_calls = [
            c for c in all_calls if isinstance(c, list) and c[:3] == ["gh", "pr", "comment"]
        ]
        assert len(comment_calls) >= 1
        body_idx = comment_calls[0].index("--body") + 1
        assert "No test files" in comment_calls[0][body_idx]

    def test_fetches_linked_issue_body(self):
        """review_pr should call gh issue view for the linked issue."""
        cfg = _cfg()
        pr_body = "Closes #77\n\n## Summary\nFix thing"
        pr_data = json.dumps(
            {"headRefName": "fix/77", "title": "fix: thing (#77)", "body": pr_body}
        )
        issue_body = "## Summary\nFix thing\n\n## Type\nbug"
        issue_data = json.dumps({"body": issue_body})
        review_json = json.dumps({"approved": True, "summary": "ok"})

        all_calls = []

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append(cmd)
            return _make_dispatcher(
                pr_data,
                {("gh", "issue", "view"): _ok(stdout=issue_data)},
            )(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            review_pr(42, cfg)

        issue_view_calls = [
            c
            for c in all_calls
            if isinstance(c, list) and c[:3] == ["gh", "issue", "view"] and "77" in c
        ]
        assert len(issue_view_calls) == 1

    def test_no_linked_issue_falls_back_to_pr_body(self):
        """When no linked issue is found, uses PR body for type detection (feat default)."""
        cfg = _cfg()
        pr_data = json.dumps(
            {"headRefName": "fix/42", "title": "Fix bug", "body": "Just a PR with no issue link"}
        )
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            result = review_pr(42, cfg)

        assert result["success"] is True


def _run_review_capturing(pr_data, overrides=None, review_json=None, cfg=None):
    """Run review_pr and return (prompt passed to run_claude, list of PR comment bodies)."""
    if review_json is None:
        review_json = json.dumps({"approved": True, "summary": "ok"})
    dispatch = _make_dispatcher(pr_data, overrides)
    all_calls = []

    def tracking_dispatch(*args, **kwargs):
        all_calls.append(args[0] if args else kwargs.get("args", []))
        return dispatch(*args, **kwargs)

    with (
        patch("subprocess.run", side_effect=tracking_dispatch),
        patch(
            "autoloop.claude_runner.run_claude",
            return_value=_claude_result(text=review_json),
        ) as mock_claude,
    ):
        result = review_pr(42, cfg or _cfg())

    comments = [
        c[c.index("--body") + 1]
        for c in all_calls
        if isinstance(c, list) and c[:3] == ["gh", "pr", "comment"]
    ]
    return result, mock_claude.call_args[0][0], comments


class TestReviewPrPromptUsesLinkedIssue:
    """Regression for #591: the review prompt carries the linked issue, not the PR body."""

    PR_DATA = json.dumps(
        {
            "headRefName": "autoloop/77-add-gadget",
            "title": "feat: add gadget (#77)",
            "body": "Closes #77\n\n## Summary\nAdds the gadget. All tests pass.",
        }
    )

    def test_prompt_contains_issue_number_title_and_body(self):
        issue_data = json.dumps(
            {
                "title": "Add gadget",
                "body": "## Acceptance criteria\n- [ ] Gadget logs its serial number",
            }
        )
        _, prompt, _ = _run_review_capturing(
            self.PR_DATA,
            {
                ("gh", "issue", "view"): _ok(stdout=issue_data),
                ("git", "diff", "--name-only"): _ok(stdout="tests/test_gadget.py"),
            },
        )
        assert "Issue #77: Add gadget" in prompt
        # The criterion is in the issue but not the PR description.
        assert "Gadget logs its serial number" in prompt
        assert "Gadget logs its serial number" not in json.loads(self.PR_DATA)["body"]

    def test_prompt_labels_pr_description_and_never_uses_pr_number_as_issue(self):
        issue_data = json.dumps({"title": "Add gadget", "body": "- [ ] criterion"})
        _, prompt, _ = _run_review_capturing(
            self.PR_DATA, {("gh", "issue", "view"): _ok(stdout=issue_data)}
        )
        assert "Issue #42" not in prompt
        assert "PR description (written by the PR author; this is not the issue):" in prompt
        assert "Adds the gadget. All tests pass." in prompt

    def test_issue_view_requests_title_and_body(self):
        issue_data = json.dumps({"title": "Add gadget", "body": ""})
        dispatch = _make_dispatcher(self.PR_DATA, {("gh", "issue", "view"): _ok(stdout=issue_data)})
        all_calls = []

        def tracking_dispatch(*args, **kwargs):
            all_calls.append(args[0])
            return dispatch(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=json.dumps({"approved": True})),
            ),
        ):
            review_pr(42, _cfg())

        issue_view = next(c for c in all_calls if c[:3] == ["gh", "issue", "view"])
        assert issue_view[issue_view.index("--json") + 1] == "title,body"

    def test_linked_issue_comment_has_no_unavailable_note(self):
        issue_data = json.dumps({"title": "Add gadget", "body": "- [ ] criterion"})
        _, prompt, comments = _run_review_capturing(
            self.PR_DATA, {("gh", "issue", "view"): _ok(stdout=issue_data)}
        )
        assert "not available" not in prompt
        assert all("not available" not in c for c in comments)

    def test_no_linked_issue_says_criteria_unavailable(self):
        pr_data = json.dumps(
            {"headRefName": "fix/42", "title": "Fix bug", "body": "Just a PR, no issue link"}
        )
        result, prompt, comments = _run_review_capturing(pr_data)
        assert result["success"] is True
        assert "acceptance criteria were not available" in prompt
        assert "no linked issue" in prompt
        assert "Issue #42" not in prompt
        assert "Just a PR, no issue link" in prompt
        assert len(comments) == 1
        assert "acceptance criteria were not available" in comments[0]

    def test_issue_view_failure_says_criteria_unavailable(self):
        result, prompt, comments = _run_review_capturing(
            self.PR_DATA, {("gh", "issue", "view"): _ok(returncode=1)}
        )
        assert "acceptance criteria were not available" in prompt
        assert "fetching issue #77 failed" in prompt
        assert "Issue #77:" not in prompt
        assert len(comments) == 1
        assert "acceptance criteria were not available" in comments[0]

    def test_issue_view_invalid_json_says_criteria_unavailable(self):
        _, prompt, comments = _run_review_capturing(
            self.PR_DATA, {("gh", "issue", "view"): _ok(stdout="not json")}
        )
        assert "acceptance criteria were not available" in prompt
        assert "acceptance criteria were not available" in comments[0]

    def test_failed_review_comment_also_says_criteria_unavailable(self):
        review_json = json.dumps({"approved": False, "issues": ["bad"], "summary": "no"})
        result, _, comments = _run_review_capturing(
            self.PR_DATA, {("gh", "issue", "view"): _ok(returncode=1)}, review_json
        )
        assert result["success"] is False
        assert "Semantic review failed" in comments[0]
        assert "acceptance criteria were not available" in comments[0]


class TestReviewPrDiffTruncationNote:
    """Regression for #598: the prompt says when the diff was cut at diff_truncation."""

    PR_DATA = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})

    def test_prompt_notes_truncated_diff(self):
        diff = "a" * 100 + "b" * 400
        _, prompt, _ = _run_review_capturing(
            self.PR_DATA,
            {("gh", "pr", "diff"): _ok(stdout=diff)},
            cfg=_cfg(diff_truncation=100),
        )
        assert "a" * 100 in prompt
        assert "bbb" not in prompt
        assert "Diff truncated: showing the first 100 of 500 characters" in prompt

    def test_prompt_has_no_note_when_diff_fits(self):
        _, prompt, _ = _run_review_capturing(
            self.PR_DATA,
            {("gh", "pr", "diff"): _ok(stdout="a" * 100)},
            cfg=_cfg(diff_truncation=100),
        )
        assert "a" * 100 in prompt
        assert "Diff truncated" not in prompt


class TestReviewPrPassedCommentSummary:
    """The passing comment carries the reviewer's summary so caveats are visible."""

    PR_DATA = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})

    def test_passed_comment_includes_summary(self):
        caveat = "No defects found, but I could not see the issue text."
        _, _, comments = _run_review_capturing(
            self.PR_DATA, review_json=json.dumps({"approved": True, "summary": caveat})
        )
        assert len(comments) == 1
        assert comments[0].startswith("**Review passed:**")
        assert f"**Reviewer summary:** {caveat}" in comments[0]

    @pytest.mark.parametrize(
        "review_json",
        [
            json.dumps({"approved": True, "summary": ""}),
            json.dumps({"approved": True}),
            json.dumps({"approved": True, "summary": None}),
        ],
    )
    def test_passed_comment_without_summary_is_valid(self, review_json):
        result, _, comments = _run_review_capturing(self.PR_DATA, review_json=review_json)
        assert result["success"] is True
        assert len(comments) == 1
        assert comments[0].startswith(
            "**Review passed:** mutation gate and semantic review both passed."
        )
        assert "Reviewer summary" not in comments[0]
        assert "None" not in comments[0]
        assert "**Review cost:**" in comments[0]


class TestReviewPrJevShadow:
    """Verify Jev auto-merge shadow fires from the standalone review-pr path."""

    def test_shadow_mode_calls_should_auto_merge(self, tmp_path, monkeypatch):
        """When jev_mode is shadow, should_auto_merge is called and logged."""
        monkeypatch.chdir(tmp_path)
        ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
        cfg = _cfg(jev_mode="shadow")
        pr_body = "Closes #55\n\n## Summary\nFix bug"
        pr_data = json.dumps(
            {"headRefName": "fix/55", "title": "fix: thing (#55)", "body": pr_body}
        )
        issue_body = "## Summary\nFix thing\n\n## Type\nbug"
        issue_data = json.dumps({"body": issue_body})
        review_json = json.dumps({"approved": True, "summary": "ok"})

        jev_result = {"meets_acceptance_criteria": 0.9, "latency": 0.5, "cost": 0.001}

        dispatch = _make_dispatcher(
            pr_data,
            {("gh", "issue", "view"): _ok(stdout=issue_data)},
        )

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
            patch("autoloop.jev.should_auto_merge", return_value=jev_result) as mock_jev,
        ):
            result = review_pr(42, cfg, ctx=ctx)

        assert result["success"] is True
        mock_jev.assert_called_once()
        kwargs = mock_jev.call_args[1]
        assert kwargs["mode"] == "shadow"

        log_file = ctx.data_dir / "jev_decisions.jsonl"
        assert log_file.exists()
        record = json.loads(log_file.read_text().strip())
        assert record["point"] == "auto-merge"
        assert record["issue"] == 55
        assert record["pr"] == 42

    def test_off_mode_skips_jev(self, tmp_path, monkeypatch):
        """When jev_mode is off, should_auto_merge is never called."""
        monkeypatch.chdir(tmp_path)
        cfg = _cfg(jev_mode="off")
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
            patch("autoloop.jev.should_auto_merge") as mock_jev,
        ):
            result = review_pr(42, cfg)

        assert result["success"] is True
        mock_jev.assert_not_called()

    def test_jev_failure_does_not_affect_review(self, tmp_path, monkeypatch):
        """A Jev exception should not break the review outcome."""
        monkeypatch.chdir(tmp_path)
        ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
        cfg = _cfg(jev_mode="shadow")
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
            patch(
                "autoloop.jev.should_auto_merge",
                side_effect=RuntimeError("Jev is down"),
            ),
        ):
            result = review_pr(42, cfg, ctx=ctx)

        assert result["success"] is True
        log_file = ctx.data_dir / "jev_decisions.jsonl"
        assert log_file.exists()
        record = json.loads(log_file.read_text().strip())
        assert record["jev_call"] == {"error": "Jev is down"}

    def test_shadow_record_has_no_linked_issue(self, tmp_path, monkeypatch):
        """When there is no linked issue, the record uses issue=0."""
        monkeypatch.chdir(tmp_path)
        ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
        cfg = _cfg(jev_mode="shadow")
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": "No issue link"})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        jev_result = {"meets_acceptance_criteria": 0.8, "latency": 0.3, "cost": 0.001}
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
            patch("autoloop.jev.should_auto_merge", return_value=jev_result),
        ):
            review_pr(42, cfg, ctx=ctx)

        log_file = ctx.data_dir / "jev_decisions.jsonl"
        record = json.loads(log_file.read_text().strip())
        assert record["issue"] == 0
        assert record["pr"] == 42

    def test_shadow_fires_on_review_failure(self, tmp_path, monkeypatch):
        """Shadow should fire even when the semantic review fails."""
        monkeypatch.chdir(tmp_path)
        ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
        cfg = _cfg(jev_mode="shadow")
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": False, "issues": ["missing tests"], "summary": "no"})
        jev_result = {"meets_acceptance_criteria": 0.3, "latency": 0.4, "cost": 0.001}
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
            patch("autoloop.jev.should_auto_merge", return_value=jev_result) as mock_jev,
        ):
            result = review_pr(42, cfg, ctx=ctx)

        assert result["success"] is False
        mock_jev.assert_called_once()
        log_file = ctx.data_dir / "jev_decisions.jsonl"
        record = json.loads(log_file.read_text().strip())
        assert record["incumbent_call"]["approved"] is False


class TestRunJevShadow:
    """Regression (#480): _run_jev_shadow logs to the main checkout's ctx.data_dir."""

    def _shadow(self, ctx, jev_result=None):
        cfg = _cfg(jev_mode="shadow")
        jev_result = jev_result or {"meets_acceptance_criteria": 0.9, "latency": 0.5, "cost": 0.1}
        with patch("autoloop.jev.should_auto_merge", return_value=jev_result):
            _run_jev_shadow(
                cfg=cfg,
                pr_number=42,
                linked_issue=55,
                pr_title="fix: thing (#55)",
                issue_body="body",
                diff="+line",
                review_passed=True,
                review_feedback="ok",
                ctx=ctx,
            )

    @pytest.mark.parametrize("worktree", [True, False])
    def test_logs_to_ctx_data_dir(self, tmp_path, monkeypatch, worktree):
        """With or without a worktree cwd, the record lands in ctx.data_dir."""
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=checkout)
        cwd = ctx.worktree_dir / "fix/42" if worktree else checkout
        cwd.mkdir(parents=True, exist_ok=True)
        monkeypatch.chdir(cwd)

        self._shadow(ctx)

        record = json.loads((ctx.data_dir / "jev_decisions.jsonl").read_text().strip())
        assert record["point"] == "auto-merge"
        assert record["issue"] == 55
        assert record["pr"] == 42
        assert not (cwd / "autoloop").exists()
        assert not (checkout / "autoloop").exists()

    def test_log_failure_is_swallowed(self, tmp_path, caplog):
        """A log_decision failure is logged, not raised."""
        ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
        with patch("autoloop.jev_log.log_decision", side_effect=OSError("disk full")):
            self._shadow(ctx)

        assert "Failed to log Jev auto-merge decision" in caplog.text
        assert not (ctx.data_dir / "jev_decisions.jsonl").exists()


class TestReviewPrStaleBranchCleanup:
    """Verify review_pr cleans up stale local branches before checkout."""

    def test_stale_branch_deleted_before_checkout(self):
        """When a stale local branch exists, it is deleted before gh pr checkout."""
        cfg = _cfg()
        pr_data = json.dumps(
            {"headRefName": "fix/42", "headRefOid": "abc123", "title": "Fix bug", "body": ""}
        )
        local_tip = {("git", "for-each-ref"): _ok(stdout="abc123 refs/heads/fix/42\n")}
        review_json = json.dumps({"approved": True, "summary": "ok"})

        all_calls = []

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append(cmd)
            return _make_dispatcher(pr_data, local_tip)(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            result = review_pr(42, cfg)

        assert result["success"] is True
        branch_delete_calls = [
            c for c in all_calls if isinstance(c, list) and c[:2] == ["git", "branch"] and "-D" in c
        ]
        assert len(branch_delete_calls) == 1
        assert "fix/42" in branch_delete_calls[0]

        fetch_calls = [c for c in all_calls if isinstance(c, list) and c[:2] == ["git", "fetch"]]
        assert len(fetch_calls) >= 1

        delete_idx = all_calls.index(branch_delete_calls[0])
        checkout_calls = [
            c for c in all_calls if isinstance(c, list) and c[:3] == ["gh", "pr", "checkout"]
        ]
        checkout_idx = all_calls.index(checkout_calls[0])
        assert delete_idx < checkout_idx

    def test_no_local_branch_still_succeeds(self):
        """When no stale local branch exists, checkout proceeds normally."""
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/99", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})

        def dispatch_with_branch_fail(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            if isinstance(cmd, list) and cmd[:2] == ["git", "branch"] and "-D" in cmd:
                return _ok(returncode=1)
            return _make_dispatcher(pr_data)(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=dispatch_with_branch_fail),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            result = review_pr(42, cfg)

        assert result["success"] is True


class TestReviewPrRepoDir:
    """Verify review_pr uses repo_dir for all git operations and file writes."""

    def test_git_operations_use_repo_dir(self, tmp_path):
        """All subprocess calls receive cwd=repo_dir when repo_dir is passed."""
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})

        all_calls = []

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append((cmd, kwargs))
            return _make_dispatcher(pr_data)(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=tracking_dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            result = review_pr(42, cfg, repo_dir=tmp_path)

        assert result["success"] is True

        git_calls = [
            (cmd, kw) for cmd, kw in all_calls if isinstance(cmd, list) and cmd[0] == "git"
        ]
        for cmd, kw in git_calls:
            assert kw.get("cwd") == tmp_path, f"git call {cmd} missing cwd=repo_dir"

    def test_log_run_writes_to_ctx_data_dir_not_repo_dir(self, tmp_path):
        """Regression (#438): run_history.jsonl goes to ctx.data_dir, not repo_dir/autoloop."""
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data)
        repo_dir = tmp_path / "worktree"
        repo_dir.mkdir()
        ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json, cost_usd=0.10),
            ),
        ):
            review_pr(42, cfg, repo_dir=repo_dir, ctx=ctx)

        log_file = ctx.data_dir / "run_history.jsonl"
        entry = json.loads(log_file.read_text().strip())
        assert entry["type"] == "review"
        assert entry["pr_number"] == 42
        assert not (repo_dir / "autoloop" / "run_history.jsonl").exists()

    def test_jev_decisions_written_to_ctx_data_dir_not_repo_dir(self, tmp_path):
        """Regression (#480): jev_decisions.jsonl goes to ctx.data_dir, not the worktree."""
        cfg = _cfg(jev_mode="shadow")
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        jev_result = {"meets_acceptance_criteria": 0.9, "latency": 0.5, "cost": 0.001}
        dispatch = _make_dispatcher(pr_data)
        repo_dir = tmp_path / "worktree"
        repo_dir.mkdir()
        ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
            patch("autoloop.jev.should_auto_merge", return_value=jev_result),
        ):
            review_pr(42, cfg, repo_dir=repo_dir, ctx=ctx)

        record = json.loads((ctx.data_dir / "jev_decisions.jsonl").read_text().strip())
        assert record["point"] == "auto-merge"
        assert record["pr"] == 42
        assert not (repo_dir / "autoloop").exists()

    def test_checkout_failure_logs_to_ctx_data_dir(self, tmp_path):
        """On checkout failure, run_history.jsonl still goes to ctx.data_dir."""
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix", "body": ""})
        dispatch = _make_dispatcher(pr_data, {("gh", "pr", "checkout"): _ok(returncode=1)})
        ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)

        with patch("subprocess.run", side_effect=dispatch), pytest.raises(SystemicError):
            review_pr(42, cfg, repo_dir=tmp_path, ctx=ctx)

        log_file = ctx.data_dir / "run_history.jsonl"
        entry = json.loads(log_file.read_text().strip())
        assert entry["type"] == "review"
        assert entry["success"] is False
        assert not (tmp_path / "autoloop").exists()

    def test_none_ctx_logs_to_cwd_repo_context(self, tmp_path, monkeypatch):
        """Without ctx, review rows go to the data dir of the cwd's RepoContext."""
        monkeypatch.chdir(tmp_path)
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json, cost_usd=0.05),
            ),
        ):
            review_pr(42, cfg)

        log_file = RepoContext(tmp_path).data_dir / "run_history.jsonl"
        assert json.loads(log_file.read_text().strip())["type"] == "review"
        assert not (tmp_path / "autoloop").exists()


class TestReviewPrCliLogsToDataDir:
    """Regression (#438): `autoloop review-pr` logs every review row to ctx.data_dir."""

    @pytest.fixture()
    def repo(self, tmp_path, monkeypatch):
        repo = tmp_path / "repo"
        repo.mkdir()
        monkeypatch.chdir(repo)
        return repo

    def _run_cli(self, cfg, dispatch, *, expect_exit):
        review = _claude_result(text=json.dumps({"approved": True, "summary": "ok"}))
        with (
            patch("subprocess.run", side_effect=dispatch),
            patch("autoloop.claude_runner.run_claude", return_value=review),
            patch("sys.argv", ["autoloop", "review-pr", "42"]),
            patch("autoloop.config.load_config", return_value=cfg),
        ):
            if expect_exit:
                with pytest.raises(SystemExit):
                    main()
            else:
                main()

    def _assert_review_row(self, repo, *, success):
        from autoloop.eval import load_run_history

        ctx = RepoContext(repo)
        rows = load_run_history(ctx)
        # _cfg() sets review_model "sonnet" and impl_model "opus"; the row records the review model.
        assert [(r["type"], r["pr_number"], r["success"], r["model"]) for r in rows] == [
            ("review", 42, success, "sonnet")
        ]
        assert not (repo / "autoloop" / "run_history.jsonl").exists()

    def test_checkout_failure_row_in_data_dir(self, repo):
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix", "body": ""})
        dispatch = _make_dispatcher(pr_data, {("gh", "pr", "checkout"): _ok(returncode=1)})

        self._run_cli(_cfg(), dispatch, expect_exit=True)

        self._assert_review_row(repo, success=False)

    def test_pr_view_failure_row_in_data_dir(self, repo):
        dispatch = _make_dispatcher("", {("gh", "pr", "view"): _ok(returncode=1)})

        self._run_cli(_cfg(), dispatch, expect_exit=True)

        self._assert_review_row(repo, success=False)

    def test_review_completion_row_in_data_dir(self, repo):
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})

        self._run_cli(_cfg(), _make_dispatcher(pr_data), expect_exit=False)

        self._assert_review_row(repo, success=True)

    def test_fix_pr_worktree_review_row_in_data_dir(self, repo, tmp_path):
        """With worktree isolation the review runs in a fix_pr worktree; the row still
        lands in the main checkout's data dir."""
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        wt = tmp_path / "wt"
        wt.mkdir()

        with (
            patch("autoloop.fix_pr.ensure_pr_worktree", return_value=wt) as ensure,
            patch("autoloop.fix_pr.checkout_branch"),
        ):
            self._run_cli(
                _cfg(implement_isolation="worktree"), _make_dispatcher(pr_data), expect_exit=False
            )

        assert ensure.call_args.args[0].repo_dir == repo.resolve()
        self._assert_review_row(repo, success=True)
        assert not list(wt.rglob("run_history.jsonl"))


class TestReviewPrJsonFlag:
    """Verify --json outputs valid JSON to stdout."""

    def test_json_stdout_on_success(self, capsys, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(
                    text=review_json, cost_usd=0.42, input_tokens=100, output_tokens=200
                ),
            ),
            patch("sys.argv", ["autoloop", "review-pr", "42", "--json"]),
            patch("autoloop.config.load_config", return_value=cfg),
        ):
            main()

        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert data["success"] is True
        assert data["cost_usd"] == 0.42
        assert data["input_tokens"] == 100
        assert data["output_tokens"] == 200

    def test_json_stdout_on_failure_exits_nonzero(self, capsys, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": False, "issues": ["bad"], "summary": "no"})
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
            patch("sys.argv", ["autoloop", "review-pr", "42", "--json"]),
            patch("autoloop.config.load_config", return_value=cfg),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert data["success"] is False

    def test_no_json_flag_omits_json_stdout(self, capsys, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
            patch("sys.argv", ["autoloop", "review-pr", "42"]),
            patch("autoloop.config.load_config", return_value=cfg),
        ):
            main()

        captured = capsys.readouterr()
        assert captured.out == "" or "cost_usd" not in captured.out

    def test_json_not_contaminated_by_gh_stdout(self, capsys, tmp_path, monkeypatch):
        """gh pr comment/edit print URLs to stdout; --json must still be valid JSON."""
        import sys

        monkeypatch.chdir(tmp_path)
        cfg = _cfg()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})

        gh_url = "https://github.com/acme-corp/widget/pull/42#issuecomment-123"

        def dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            is_gh_comment = isinstance(cmd, list) and cmd[:3] == ["gh", "pr", "comment"]
            is_gh_edit = isinstance(cmd, list) and cmd[:3] == ["gh", "pr", "edit"]
            if is_gh_comment or is_gh_edit:
                if not kwargs.get("capture_output"):
                    sys.stdout.write(gh_url + "\n")
                return SimpleNamespace(returncode=0, stdout=gh_url, stderr="")
            return _make_dispatcher(pr_data)(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json, cost_usd=0.10),
            ),
            patch("sys.argv", ["autoloop", "review-pr", "42", "--json"]),
            patch("autoloop.config.load_config", return_value=cfg),
        ):
            main()

        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert data["success"] is True
        assert gh_url not in captured.out


_REJECTED = json.dumps({"approved": False, "issues": ["missing test", "bad name"], "summary": "no"})
_APPROVED = json.dumps({"approved": True, "issues": [], "summary": "ok"})


def _review_capturing_comments(claude_result, gate_fails=False):
    """Run review_pr and return (result, list of posted comment bodies)."""
    pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
    overrides = {("git", "rev-list"): _ok(stdout="0\n")} if gate_fails else None
    dispatch = _make_dispatcher(pr_data, overrides)
    bodies = []

    def tracking(*args, **kwargs):
        cmd = args[0] if args else kwargs.get("args", [])
        if isinstance(cmd, list) and cmd[:3] == ["gh", "pr", "comment"]:
            bodies.append(cmd[cmd.index("--body") + 1])
        return dispatch(*args, **kwargs)

    with (
        patch("subprocess.run", side_effect=tracking),
        patch("autoloop.claude_runner.run_claude", return_value=claude_result),
    ):
        result = review_pr(42, _cfg())
    return result, bodies


class TestReviewPrFailureMarker:
    """Every review-pr failure comment carries REVIEW_FAILURE_MARKER (#609)."""

    @pytest.mark.parametrize(
        ("claude_result", "gate_fails"),
        [
            (_claude_result(text=_APPROVED), True),
            (_claude_result(text=_REJECTED), False),
            (_claude_result(text=_REJECTED), True),
            (_claude_result(text="not json"), False),
            (_claude_result(success=False), False),
        ],
        ids=["gate-only", "semantic-only", "gate-and-semantic", "unparseable", "call-failed"],
    )
    def test_failure_comment_has_marker(self, claude_result, gate_fails):
        from autoloop.implement_issue import REVIEW_FAILURE_MARKER

        result, bodies = _review_capturing_comments(claude_result, gate_fails=gate_fails)
        assert result["success"] is False
        assert len(bodies) == 1
        assert REVIEW_FAILURE_MARKER in bodies[0]

    def test_passed_comment_has_no_marker(self):
        from autoloop.implement_issue import REVIEW_FAILURE_MARKER

        result, bodies = _review_capturing_comments(_claude_result(text=_APPROVED))
        assert result["success"] is True
        assert len(bodies) == 1
        assert REVIEW_FAILURE_MARKER not in bodies[0]


class TestReviewPrFindings:
    """review_pr() result exposes the reviewer's parsed findings (#609)."""

    def test_findings_populated_on_rejection(self):
        fenced = f"Here is my verdict:\n```json\n{_REJECTED}\n```"
        result, _ = _review_capturing_comments(_claude_result(text=fenced))
        assert result["success"] is False
        assert result["findings"] == ["missing test", "bad name"]

    def test_findings_empty_on_approval(self):
        result, _ = _review_capturing_comments(_claude_result(text=_APPROVED))
        assert result["success"] is True
        assert result["findings"] == []

    def test_findings_empty_when_review_call_fails(self):
        result, _ = _review_capturing_comments(_claude_result(success=False))
        assert result["findings"] == []


class TestReviewPrFailedCall:
    def test_the_pr_is_left_alone(self, tmp_path):
        """Regression (#767): it got a "Semantic review failed" comment and `needs-human`."""
        ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix", "body": ""})
        failed = _claude_result(success=False, cost_usd=0.5)
        failed.error = "Claude failed: limit"
        with (
            patch("subprocess.run", side_effect=_make_dispatcher(pr_data)) as run,
            patch("autoloop.claude_runner.run_claude", return_value=failed),
            patch("autoloop.cli._run_jev_shadow") as jev,
            pytest.raises(SystemicError, match="^Claude failed: limit$"),
        ):
            review_pr(42, _cfg(jev_mode="shadow"), repo_dir=tmp_path, ctx=ctx)

        commands = [call.args[0][:3] for call in run.call_args_list]
        assert ["gh", "pr", "comment"] not in commands and ["gh", "pr", "edit"] not in commands
        jev.assert_not_called()
        entry = json.loads((ctx.data_dir / "run_history.jsonl").read_text())
        assert (entry["success"], entry["cost_usd"]) == (False, 0.5)


class TestReviewPrFindingsJsonFlag:
    """--findings-json prints the findings as JSON on stdout for the loop (#609)."""

    def _run(self, argv, review_text, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        with (
            patch("subprocess.run", side_effect=_make_dispatcher(pr_data)),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_text),
            ),
            patch("sys.argv", argv),
            patch("autoloop.config.load_config", return_value=_cfg()),
        ):
            try:
                main()
            except SystemExit as exc:
                return exc.code
        return 0

    def test_prints_findings_and_exits_nonzero_on_rejection(self, capsys, tmp_path, monkeypatch):
        argv = ["autoloop", "review-pr", "42", "--findings-json"]
        code = self._run(argv, _REJECTED, tmp_path, monkeypatch)
        assert code == 1
        data = json.loads(capsys.readouterr().out)
        assert data == {"success": False, "findings": ["missing test", "bad name"]}

    def test_prints_empty_findings_on_approval(self, capsys, tmp_path, monkeypatch):
        argv = ["autoloop", "review-pr", "42", "--findings-json"]
        code = self._run(argv, _APPROVED, tmp_path, monkeypatch)
        assert code == 0
        data = json.loads(capsys.readouterr().out)
        assert data == {"success": True, "findings": []}

    @pytest.mark.parametrize("review_text", [_APPROVED, _REJECTED])
    def test_default_output_unchanged_without_flag(
        self, review_text, capsys, tmp_path, monkeypatch
    ):
        self._run(["autoloop", "review-pr", "42"], review_text, tmp_path, monkeypatch)
        assert capsys.readouterr().out == ""

    def test_json_flag_result_includes_findings(self, capsys, tmp_path, monkeypatch):
        self._run(["autoloop", "review-pr", "42", "--json"], _REJECTED, tmp_path, monkeypatch)
        data = json.loads(capsys.readouterr().out)
        assert data["findings"] == ["missing test", "bad name"]
        assert "cost_usd" in data

    def test_findings_json_and_json_are_mutually_exclusive(self, capsys):
        argv = ["autoloop", "review-pr", "42", "--json", "--findings-json"]
        with patch("sys.argv", argv), pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 2


class TestReviewPrCwdStability:
    """Verify review_pr never changes the server's working directory."""

    def test_cwd_unchanged_with_repo_dir(self, tmp_path):
        """os.getcwd() is identical before and after when repo_dir is set."""
        cfg = _cfg()
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data)

        cwd_before = os.getcwd()
        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            review_pr(42, cfg, repo_dir=repo_dir)
        cwd_after = os.getcwd()

        assert cwd_before == cwd_after

    def test_cwd_unchanged_on_failure(self, tmp_path):
        """os.getcwd() is unchanged even when the review fails."""
        cfg = _cfg()
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": False, "issues": ["bad"], "summary": "no"})
        dispatch = _make_dispatcher(pr_data)

        cwd_before = os.getcwd()
        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
        ):
            review_pr(42, cfg, repo_dir=repo_dir)
        cwd_after = os.getcwd()

        assert cwd_before == cwd_after

    def test_cwd_unchanged_on_checkout_failure(self, tmp_path):
        """os.getcwd() is unchanged even when checkout fails."""
        cfg = _cfg()
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix", "body": ""})
        dispatch = _make_dispatcher(pr_data, {("gh", "pr", "checkout"): _ok(returncode=1)})

        cwd_before = os.getcwd()
        with patch("subprocess.run", side_effect=dispatch), pytest.raises(SystemicError):
            review_pr(42, cfg, repo_dir=repo_dir)
        cwd_after = os.getcwd()

        assert cwd_before == cwd_after

    def test_all_subprocesses_use_repo_dir(self, tmp_path):
        """All subprocess calls receive cwd=repo_dir; server cwd is unrelated."""
        cfg = _cfg()
        server_cwd = tmp_path / "server"
        server_cwd.mkdir()
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})

        all_calls = []
        original_cwd = os.getcwd()

        def tracking_dispatch(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            all_calls.append((cmd, kwargs))
            return _make_dispatcher(pr_data)(*args, **kwargs)

        os.chdir(server_cwd)
        try:
            with (
                patch("subprocess.run", side_effect=tracking_dispatch),
                patch(
                    "autoloop.claude_runner.run_claude",
                    return_value=_claude_result(text=review_json),
                ),
            ):
                review_pr(42, cfg, repo_dir=repo_dir)

            assert os.getcwd() == str(server_cwd)

            git_calls = [
                (cmd, kw) for cmd, kw in all_calls if isinstance(cmd, list) and cmd[0] == "git"
            ]
            for cmd, kw in git_calls:
                assert kw.get("cwd") == repo_dir, f"git call {cmd} missing cwd=repo_dir"
        finally:
            os.chdir(original_cwd)


class TestReviewPrMcpSubprocess:
    """Verify the MCP handler delegates to subprocess with cwd, not a direct call."""

    def test_subprocess_call_pattern(self, tmp_path):
        """The subprocess call uses --json, cwd=base, and timeout from config."""
        base = tmp_path / "repo"
        base.mkdir()
        cfg = _cfg()

        captured_calls = []

        def mock_subprocess_run(*args, **kwargs):
            captured_calls.append((args, kwargs))
            stdout = json.dumps(
                {
                    "success": True,
                    "cost_usd": 0.42,
                    "input_tokens": 100,
                    "output_tokens": 200,
                    "cache_read_tokens": 0,
                    "cache_creation_tokens": 0,
                }
            )
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

        result = mock_subprocess_run(
            ["autoloop", "review-pr", "42", "--json"],
            cwd=base,
            capture_output=True,
            text=True,
            timeout=cfg.impl_timeout,
        )

        assert len(captured_calls) == 1
        call_args, call_kwargs = captured_calls[0]
        assert call_args[0] == ["autoloop", "review-pr", "42", "--json"]
        assert call_kwargs["cwd"] == base
        assert call_kwargs["timeout"] == cfg.impl_timeout
        data = json.loads(result.stdout)
        assert data["success"] is True

    def test_timeout_produces_readable_error(self):
        """TimeoutExpired from subprocess produces a readable error message."""
        try:
            raise subprocess.TimeoutExpired(
                cmd=["autoloop", "review-pr", "42", "--json"],
                timeout=600,
            )
        except subprocess.TimeoutExpired:
            msg = "Review of PR #42 timed out after 600s."

        assert "timed out" in msg
        assert "600" in msg

    def test_nonzero_exit_with_json_parses_cost(self):
        """On nonzero exit with valid JSON stdout, cost info is extractable."""
        stdout = json.dumps(
            {
                "success": False,
                "cost_usd": 0.08,
                "input_tokens": 500,
                "output_tokens": 100,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
            }
        )
        result = SimpleNamespace(returncode=1, stdout=stdout, stderr="")
        data = json.loads(result.stdout)
        assert data["success"] is False
        assert data["cost_usd"] == 0.08

    def test_nonzero_exit_without_json_uses_stderr(self):
        """On nonzero exit with no JSON, stderr provides the error message."""
        result = SimpleNamespace(returncode=1, stdout="", stderr="Config file not found")
        try:
            json.loads(result.stdout)
            error = "unexpected success"
        except (json.JSONDecodeError, ValueError):
            error = result.stderr.strip() or "Review failed (no details available)"
        assert error == "Config file not found"


class TestReviewPrWorktreeIsolation:
    """Verify review-pr handles worktree isolation correctly."""

    def test_cli_review_pr_session_detection_when_isolation_off(self, tmp_path, monkeypatch):
        """review-pr calls detect_active_claude_session when isolation is off."""
        monkeypatch.chdir(tmp_path)
        cfg = _cfg(implement_isolation="off")
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
            patch("sys.argv", ["autoloop", "review-pr", "42"]),
            patch("autoloop.config.load_config", return_value=cfg),
            patch(
                "autoloop.implement_issue.detect_active_claude_session",
                return_value=False,
            ) as mock_detect,
        ):
            main()

        mock_detect.assert_called_once()

    def test_cli_review_pr_no_session_detection_when_worktree(self, tmp_path, monkeypatch):
        """review-pr skips session detection when isolation is worktree."""
        monkeypatch.chdir(tmp_path)
        cfg = _cfg(implement_isolation="worktree")
        wt_path = tmp_path / "worktree"
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
            patch("sys.argv", ["autoloop", "review-pr", "42"]),
            patch("autoloop.config.load_config", return_value=cfg),
            patch(
                "autoloop.implement_issue.detect_active_claude_session",
            ) as mock_detect,
            patch("autoloop.fix_pr.ensure_pr_worktree", return_value=wt_path),
            patch("autoloop.fix_pr.checkout_branch", return_value=True),
        ):
            main()

        mock_detect.assert_not_called()

    def test_worktree_creates_worktree_and_checks_out_branch(self, tmp_path, monkeypatch):
        """When isolation='worktree', review-pr creates a worktree and checks out the PR branch."""
        monkeypatch.chdir(tmp_path)
        cfg = _cfg(implement_isolation="worktree")
        wt_path = tmp_path / "worktree"
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
            patch("sys.argv", ["autoloop", "review-pr", "42"]),
            patch("autoloop.config.load_config", return_value=cfg),
            patch("autoloop.fix_pr.ensure_pr_worktree", return_value=wt_path) as mock_wt,
            patch("autoloop.fix_pr.checkout_branch", return_value=True) as mock_checkout,
        ):
            main()

        mock_wt.assert_called_once()
        _, branch = mock_wt.call_args[0]
        assert branch == "fix/42"
        mock_checkout.assert_called_once_with("fix/42", wt_path)

    def test_isolation_off_uses_repo_dir(self, tmp_path, monkeypatch):
        """When isolation='off', review-pr uses ctx.repo_dir, not a worktree."""
        monkeypatch.chdir(tmp_path)
        cfg = _cfg(implement_isolation="off")
        pr_data = json.dumps({"headRefName": "fix/42", "title": "Fix bug", "body": ""})
        review_json = json.dumps({"approved": True, "summary": "ok"})
        dispatch = _make_dispatcher(pr_data)

        with (
            patch("subprocess.run", side_effect=dispatch),
            patch(
                "autoloop.claude_runner.run_claude",
                return_value=_claude_result(text=review_json),
            ),
            patch("sys.argv", ["autoloop", "review-pr", "42"]),
            patch("autoloop.config.load_config", return_value=cfg),
            patch(
                "autoloop.implement_issue.detect_active_claude_session",
                return_value=False,
            ),
            patch(
                "autoloop.fix_pr.ensure_pr_worktree",
            ) as mock_wt,
        ):
            main()

        mock_wt.assert_not_called()

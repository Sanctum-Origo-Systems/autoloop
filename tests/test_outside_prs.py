"""`review-pr` and `fix-pr` refuse pull requests that don't come from the configured repo."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from autoloop.cli import main
from autoloop.config import AutoLoopConfig


def _done(stdout="", returncode=0):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


def _run_cli(monkeypatch, tmp_path, isolation, command, answer):
    """Run the command. Returns its exit code, and every command that it started."""
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "view"]:
            if "isCrossRepository" in cmd:
                return answer
            return _done(json.dumps({"headRefName": "fix/42", "title": "Fix", "body": ""}))
        if cmd[0] == "claude":
            return _done(json.dumps({"result": '{"approved": true, "summary": "ok"}'}))
        return _done()

    cfg = AutoLoopConfig(
        repo="acme-corp/widget",
        project_dir=str(tmp_path),
        default_branch="main",
        implement_isolation=isolation,
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["autoloop", command, "42"])
    code = 0
    with (
        patch("subprocess.run", run),
        patch("autoloop.config.load_config", return_value=cfg),
        patch("autoloop.implement_issue.detect_active_claude_session", return_value=False),
        patch("autoloop.implement_issue.verify_implementation", return_value=(True, "")),
        patch("autoloop.fix_pr.fix_pr", side_effect=lambda *a, **kw: calls.append(["fix"])),
    ):
        try:
            main()
        except SystemExit as stop:
            code = stop.code
    return code, calls


@pytest.mark.parametrize("isolation", ["off", "worktree"])
@pytest.mark.parametrize("command", ["review-pr", "fix-pr"])
@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (_done('{"isCrossRepository": true}'), "PR #42 comes from outside acme-corp/widget"),
        (_done(returncode=1), "GitHub didn't say"),
        (_done("not json"), "GitHub didn't say"),
        (_done("[]"), "GitHub didn't say"),
        (_done("{}"), "GitHub didn't say"),
        (_done('{"isCrossRepository": null}'), "GitHub didn't say"),
    ],
    ids=["outside", "gh-fails", "no-json", "list", "no-answer", "null"],
)
def test_refused_before_anything_is_fetched(
    monkeypatch, tmp_path, capsys, isolation, command, answer, reason
):
    code, calls = _run_cli(monkeypatch, tmp_path, isolation, command, answer)

    assert code == 1
    # The configured repo's name can come from the URL of origin, which is only read.
    commands = [cmd[:4] for cmd in calls if cmd[:3] != ["git", "remote", "get-url"]]
    assert commands == [["gh", "pr", "view", "42"]]
    captured = capsys.readouterr()
    assert reason in captured.err and "Review it by hand" in captured.err
    assert captured.out == ""  # --json prints only results there


@pytest.mark.parametrize("isolation", ["off", "worktree"])
def test_own_pr_is_reviewed(monkeypatch, tmp_path, isolation):
    own = _done('{"isCrossRepository": false}')
    code, calls = _run_cli(monkeypatch, tmp_path, isolation, "review-pr", own)
    assert code == 0
    assert ["gh", "pr", "checkout", "42", "--repo", "acme-corp/widget"] in calls
    assert [cmd[0] for cmd in calls].count("claude") == 1


@pytest.mark.parametrize("isolation", ["off", "worktree"])
def test_own_pr_is_fixed(monkeypatch, tmp_path, isolation):
    own = _done('{"isCrossRepository": false}')
    _, calls = _run_cli(monkeypatch, tmp_path, isolation, "fix-pr", own)
    assert ["fix"] in calls

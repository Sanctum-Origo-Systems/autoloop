from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from autoloop.cli import build_parser, main

pytestmark = pytest.mark.usefixtures("own_pr")


def test_implement_auto_fix_flag():
    parser = build_parser()
    args = parser.parse_args(["implement", "--auto-fix"])
    assert args.auto_fix is True


def test_implement_no_auto_fix_by_default():
    parser = build_parser()
    args = parser.parse_args(["implement"])
    assert args.auto_fix is False


def test_implement_max_pr_review_rounds_flag():
    parser = build_parser()
    args = parser.parse_args(["implement", "--max-pr-review-rounds", "5"])
    assert args.max_pr_review_rounds == 5


def test_implement_max_pr_review_rounds_default_is_none():
    parser = build_parser()
    args = parser.parse_args(["implement"])
    assert args.max_pr_review_rounds is None


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("0", "must be at least 1, got 0"),
        ("-1", "must be at least 1, got -1"),
        ("two", "invalid int value: 'two'"),
    ],
)
def test_implement_max_pr_review_rounds_refuses_bad_value(capsys, value, message):
    with pytest.raises(SystemExit) as exc_info:
        build_parser().parse_args(["implement", "--max-pr-review-rounds", value])
    assert exc_info.value.code == 2
    assert f"argument --max-pr-review-rounds: {message}" in capsys.readouterr().err


def test_implement_max_pr_review_rounds_accepts_one():
    args = build_parser().parse_args(["implement", "--max-pr-review-rounds", "1"])
    assert args.max_pr_review_rounds == 1


def test_implement_auto_fix_with_max_rounds():
    parser = build_parser()
    args = parser.parse_args(["implement", "--auto-fix", "--max-pr-review-rounds", "10"])
    assert args.auto_fix is True
    assert args.max_pr_review_rounds == 10


def test_implement_existing_flags_unchanged():
    parser = build_parser()
    args = parser.parse_args(["implement", "--issue", "42", "--max-issues", "3", "--auto-fix"])
    assert args.issue == 42
    assert args.max_issues == 3
    assert args.auto_fix is True
    assert args.require_design is False
    assert args.ignore_open_prs is False


@pytest.mark.parametrize(("flags", "expected"), [([], False), (["--ignore-open-prs"], True)])
def test_implement_ignore_open_prs_is_passed_to_main(monkeypatch, flags, expected):
    monkeypatch.setattr("sys.argv", ["autoloop", "implement", "--issue", "42", *flags])
    monkeypatch.setattr("autoloop.implement_issue.cfg", None)  # main() sets it; restore after
    with (
        patch("autoloop.config.load_config", return_value=_fix_pr_cfg()),
        patch("autoloop.implement_issue.main") as mock_impl,
    ):
        main()
    assert mock_impl.call_args.kwargs["issue"] == 42
    assert mock_impl.call_args.kwargs["ignore_open_prs"] is expected


def test_implement_ignore_open_prs_needs_issue(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["autoloop", "implement", "--ignore-open-prs"])
    with patch("autoloop.implement_issue.main") as mock_impl:
        with pytest.raises(SystemExit) as exc_info:
            main()
    assert exc_info.value.code == 2
    assert "--ignore-open-prs requires --issue" in capsys.readouterr().err
    mock_impl.assert_not_called()


# --- fix-pr --findings-file ---


def _fix_pr_cfg():
    return SimpleNamespace(
        repo="test-owner/test-repo", project_dir="", implement_isolation="worktree"
    )


def test_fix_pr_findings_file_flag_parsed():
    parser = build_parser()
    args = parser.parse_args(["fix-pr", "42", "--findings-file", "findings.md"])
    assert args.pr_number == 42
    assert args.findings_file == "findings.md"


def test_fix_pr_findings_file_default_is_none():
    parser = build_parser()
    args = parser.parse_args(["fix-pr", "42"])
    assert args.findings_file is None


def test_fix_pr_findings_file_contents_passed_to_fix_pr(monkeypatch, tmp_path):
    findings_path = tmp_path / "findings.md"
    findings_path.write_text("The quick brown fox is not handled\n")
    monkeypatch.setattr(
        "sys.argv", ["autoloop", "fix-pr", "42", "--findings-file", str(findings_path)]
    )
    with (
        patch("autoloop.config.load_config", return_value=_fix_pr_cfg()),
        patch("autoloop.fix_pr.fix_pr", return_value=True) as mock_fix,
    ):
        main()
    mock_fix.assert_called_once()
    assert mock_fix.call_args[0][1] == 42
    assert mock_fix.call_args.kwargs["findings"] == "The quick brown fox is not handled\n"


def test_fix_pr_without_findings_file_passes_no_findings(monkeypatch):
    monkeypatch.setattr("sys.argv", ["autoloop", "fix-pr", "42"])
    with (
        patch("autoloop.config.load_config", return_value=_fix_pr_cfg()),
        patch("autoloop.fix_pr.fix_pr", return_value=True) as mock_fix,
    ):
        main()
    mock_fix.assert_called_once()
    assert mock_fix.call_args.kwargs.get("findings") is None


def test_fix_pr_missing_findings_file_exits_with_error(monkeypatch, tmp_path, capsys):
    missing = tmp_path / "does-not-exist.md"
    monkeypatch.setattr("sys.argv", ["autoloop", "fix-pr", "42", "--findings-file", str(missing)])
    with (
        patch("autoloop.config.load_config", return_value=_fix_pr_cfg()),
        patch("autoloop.fix_pr.fix_pr", return_value=True) as mock_fix,
    ):
        with pytest.raises(SystemExit) as exc_info:
            main()
    assert exc_info.value.code != 0
    err = capsys.readouterr().err
    assert "Could not read findings file" in err
    assert str(missing) in err
    mock_fix.assert_not_called()


def test_fix_pr_unreadable_findings_file_exits_with_error(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("sys.argv", ["autoloop", "fix-pr", "42", "--findings-file", str(tmp_path)])
    with (
        patch("autoloop.config.load_config", return_value=_fix_pr_cfg()),
        patch("autoloop.fix_pr.fix_pr", return_value=True) as mock_fix,
    ):
        with pytest.raises(SystemExit) as exc_info:
            main()
    assert exc_info.value.code != 0
    assert "Could not read findings file" in capsys.readouterr().err
    mock_fix.assert_not_called()

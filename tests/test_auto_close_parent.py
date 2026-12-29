from __future__ import annotations

import json
import re
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from autoloop.auto_close_parent import (
    GhClient,
    all_siblings_closed,
    check_and_close_parent,
    close_parent_chain,
    close_parent_with_comment,
    count_subissues,
    parse_parent_ref,
)
from autoloop.config import RepoContext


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


def test_ghclient_stores_repo():
    client = GhClient(repo="owner/repo")
    assert client.repo == "owner/repo"


def test_ghclient_requires_repo():
    import inspect

    sig = inspect.signature(GhClient.__init__)
    param = sig.parameters["repo"]
    assert param.default is inspect.Parameter.empty


def test_parse_parent_ref_valid():
    assert parse_parent_ref("Some text\nParent issue: #42\nmore text") == 42


def test_parse_parent_ref_missing_pattern():
    assert parse_parent_ref("This body has no parent reference at all.") is None


def test_parse_parent_ref_empty_body():
    assert parse_parent_ref("") is None


def test_parse_parent_ref_none_body():
    assert parse_parent_ref("") is None


def test_parse_parent_ref_malformed():
    assert parse_parent_ref("Parent issue: #") is None
    assert parse_parent_ref("Parent issue: 42") is None


def _closing_reply(*issues: tuple[int, str]) -> str:
    """GitHub's reply for a pull request in Owner/repo that closes *issues* (number, repo)."""
    nodes = [{"number": n, "repository": {"nameWithOwner": repo}} for n, repo in issues]
    pull_request = {"closingIssuesReferences": {"nodes": nodes}}
    repository = {"nameWithOwner": "Owner/repo", "pullRequest": pull_request}
    return json.dumps({"data": {"repository": repository}})


def _closing_issues(returncode: int, stdout: str, stderr: str = "") -> tuple[list[int], list[str]]:
    """Return GhClient's answer for pull request 5, and the command it ran."""
    result = subprocess.CompletedProcess([], returncode, stdout, stderr)
    with patch("autoloop.auto_close_parent.subprocess.run", return_value=result) as run:
        return GhClient("owner/repo").get_closing_issues(5), run.call_args[0][0]


def test_get_closing_issues_only_returns_this_repo():
    """GitHub finds the issues, so the wording of the pull request doesn't matter (#730)."""
    reply = _closing_reply((57, "Owner/repo"), (3, "owner/other"), (58, "Owner/repo"))
    issues, cmd = _closing_issues(0, reply)
    assert issues == [57, 58]
    assert cmd[:3] == ["gh", "api", "graphql"]
    assert "closingIssuesReferences" in cmd[4]
    assert cmd[5:] == ["-f", "owner=owner", "-f", "name=repo", "-F", "number=5"]


def test_get_closing_issues_none():
    assert _closing_issues(0, _closing_reply())[0] == []


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        ((1, "", "HTTP 403:\nforbidden"), "gh exit 1: HTTP 403: forbidden"),
        ((0, "not json"), "unexpected reply"),
        ((0, '{"data": {"repository": null}}'), "unexpected reply"),
        ((0, "[]"), "unexpected reply"),
    ],
)
def test_get_closing_issues_fails_visibly(reply, reason):
    """Regression (#730): a failed lookup looked like a pull request without issues."""
    with pytest.raises(RuntimeError, match=f"which issues #5 closes: {reason}"):
        _closing_issues(*reply)


def _gh_with_open_issues(issues: list[dict]) -> MagicMock:
    gh = MagicMock()
    gh.list_open_issues.return_value = issues
    return gh


def test_all_siblings_closed_zero_open_siblings():
    gh = _gh_with_open_issues([{"number": 7, "body": "Unrelated open issue"}])
    assert all_siblings_closed(gh, 55) is True


def test_all_siblings_closed_one_open_sibling():
    gh = _gh_with_open_issues([{"number": 56, "body": "Parent issue: #55"}])
    assert all_siblings_closed(gh, 55) is False


def test_all_siblings_closed_multiple_open_siblings():
    gh = _gh_with_open_issues(
        [
            {"number": 56, "body": "Parent issue: #55"},
            {"number": 57, "body": "Parent issue: #55"},
            {"number": 99, "body": "Parent issue: #12"},
        ]
    )
    assert all_siblings_closed(gh, 55) is False


def test_all_siblings_closed_ignores_other_parents():
    gh = _gh_with_open_issues([{"number": 99, "body": "Parent issue: #12"}])
    assert all_siblings_closed(gh, 55) is True


def test_all_siblings_closed_empty_repo():
    gh = _gh_with_open_issues([])
    assert all_siblings_closed(gh, 55) is True


def test_count_subissues_counts_matching_parents():
    gh = MagicMock()
    gh.list_all_issues.return_value = [
        {"number": 56, "body": "Parent issue: #55"},
        {"number": 57, "body": "Parent issue: #55"},
        {"number": 99, "body": "Parent issue: #12"},
        {"number": 7, "body": "Unrelated"},
    ]
    assert count_subissues(gh, 55) == 2


def test_count_subissues_none_match():
    gh = MagicMock()
    gh.list_all_issues.return_value = [{"number": 7, "body": "Unrelated"}]
    assert count_subissues(gh, 55) == 0


def test_close_parent_with_comment_invokes_both_calls():
    gh = MagicMock()
    close_parent_with_comment(gh, 55, 3)

    gh.close_issue.assert_called_once_with(55)
    gh.comment_issue.assert_called_once()

    (num, body), _ = gh.comment_issue.call_args
    assert num == 55
    assert re.search(r"Auto-closed: All \d+ sub-issues are now complete\.", body)
    assert "3" in body


def _orchestration_gh(
    closing_issues: list[int], issue_body: str, open_issues: list[dict], all_issues: list[dict]
) -> MagicMock:
    gh = MagicMock()
    gh.get_closing_issues.return_value = closing_issues
    gh.get_issue_body.return_value = issue_body
    gh.list_open_issues.return_value = open_issues
    gh.list_all_issues.return_value = all_issues
    return gh


def test_check_and_close_parent_closes_when_last_sibling(ctx):
    all_issues = [
        {"number": 56, "body": "Parent issue: #55"},
        {"number": 57, "body": "Parent issue: #55"},
    ]
    gh = _orchestration_gh(
        closing_issues=[57],
        issue_body="Parent issue: #55",
        open_issues=[],
        all_issues=all_issues,
    )

    assert check_and_close_parent(ctx, 42, gh) == 55
    gh.close_issue.assert_called_once_with(55)
    (num, body), _ = gh.comment_issue.call_args
    assert num == 55
    assert "All 2 sub-issues are now complete." in body


def test_check_and_close_parent_skips_when_sibling_open(ctx):
    gh = _orchestration_gh(
        closing_issues=[57],
        issue_body="Parent issue: #55",
        open_issues=[{"number": 56, "body": "Parent issue: #55"}],
        all_issues=[],
    )

    assert check_and_close_parent(ctx, 42, gh) is None
    gh.close_issue.assert_not_called()
    gh.comment_issue.assert_not_called()


def test_check_and_close_parent_skips_when_no_parent_ref(ctx):
    gh = _orchestration_gh(
        closing_issues=[57],
        issue_body="A sub-issue with no parent reference.",
        open_issues=[],
        all_issues=[],
    )

    assert check_and_close_parent(ctx, 42, gh) is None
    gh.close_issue.assert_not_called()
    gh.comment_issue.assert_not_called()


def test_check_and_close_parent_skips_when_no_closes_ref(ctx):
    gh = _orchestration_gh(
        closing_issues=[],
        issue_body="",
        open_issues=[],
        all_issues=[],
    )

    assert check_and_close_parent(ctx, 42, gh) is None
    gh.get_issue_body.assert_not_called()
    gh.close_issue.assert_not_called()
    gh.comment_issue.assert_not_called()


def test_check_and_close_parent_constructs_ghclient_from_cfg(ctx):
    fake_cfg = SimpleNamespace(repo="owner/other")

    with patch("autoloop.auto_close_parent.GhClient") as MockGhClient:
        mock_instance = MagicMock()
        mock_instance.get_closing_issues.return_value = []
        MockGhClient.return_value = mock_instance

        check_and_close_parent(ctx, 1, cfg=fake_cfg)

        MockGhClient.assert_called_once_with(repo="owner/other")


def test_check_and_close_parent_cfg_repo_flows_to_gh_calls(ctx):
    fake_cfg = SimpleNamespace(repo="owner/other")
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        result = MagicMock()
        result.returncode = 0
        if "graphql" in cmd:
            result.stdout = _closing_reply((10, "Owner/repo"))
        elif "issue" in cmd and "view" in cmd:
            result.stdout = '{"body": "Parent issue: #5"}'
        elif "issue" in cmd and "list" in cmd:
            result.stdout = "[]"
        else:
            result.stdout = ""
        return result

    with patch("autoloop.auto_close_parent.subprocess.run", side_effect=fake_run):
        check_and_close_parent(ctx, 1, cfg=fake_cfg)

    lookup, *others = calls
    assert "owner=owner" in lookup and "name=other" in lookup
    assert len(others) > 0
    for call in others:
        repo_indices = [i for i, arg in enumerate(call) if arg == "--repo"]
        assert len(repo_indices) == 1, f"Expected exactly one --repo in {call}"
        assert call[repo_indices[0] + 1] == "owner/other", (
            f"Expected 'owner/other' after --repo in {call}"
        )


def test_check_and_close_parent_raises_without_gh_or_cfg(ctx):
    with pytest.raises(ValueError, match="Either gh or cfg must be provided"):
        check_and_close_parent(ctx, 1)


def test_check_and_close_parent_gh_takes_precedence_over_cfg(ctx):
    fake_cfg = SimpleNamespace(repo="owner/other")
    gh = _orchestration_gh(
        closing_issues=[],
        issue_body="",
        open_issues=[],
        all_issues=[],
    )

    with patch("autoloop.auto_close_parent.GhClient") as MockGhClient:
        check_and_close_parent(ctx, 1, gh=gh, cfg=fake_cfg)
        MockGhClient.assert_not_called()


# --- close_parent_chain: recursive chain walking ---


def test_close_parent_chain_single_level():
    gh = MagicMock()
    gh.get_issue_body.return_value = "Parent issue: #10"
    gh.list_open_issues.return_value = []
    gh.list_all_issues.return_value = [
        {"number": 20, "body": "Parent issue: #10"},
        {"number": 21, "body": "Parent issue: #10"},
    ]

    closed = close_parent_chain(gh, 20)
    assert closed == [10]
    gh.close_issue.assert_called_once_with(10)


def test_close_parent_chain_two_levels():
    """#30 → parent #20 → parent #10. Both should close."""
    bodies = {30: "Parent issue: #20", 20: "Parent issue: #10", 10: ""}

    gh = MagicMock()
    gh.get_issue_body.side_effect = lambda n: bodies.get(n, "")
    gh.list_open_issues.return_value = []
    gh.list_all_issues.return_value = [
        {"number": 30, "body": "Parent issue: #20"},
        {"number": 20, "body": "Parent issue: #10"},
    ]

    closed = close_parent_chain(gh, 30)
    assert closed == [20, 10]
    assert gh.close_issue.call_count == 2


def test_close_parent_chain_stops_when_sibling_open():
    """#30 → parent #20 → parent #10. #20 has an open sibling, so #10 stays open."""
    bodies = {30: "Parent issue: #20", 20: "Parent issue: #10"}

    gh = MagicMock()
    gh.get_issue_body.side_effect = lambda n: bodies.get(n, "")
    gh.list_open_issues.return_value = [{"number": 31, "body": "Parent issue: #20"}]
    gh.list_all_issues.return_value = []

    closed = close_parent_chain(gh, 30)
    assert closed == []
    gh.close_issue.assert_not_called()


def test_close_parent_chain_stops_when_no_parent():
    gh = MagicMock()
    gh.get_issue_body.return_value = "No parent reference here"

    closed = close_parent_chain(gh, 50)
    assert closed == []


def test_close_parent_chain_respects_max_depth():
    """Chain of 10 levels, but max_depth=3 stops after 3."""
    gh = MagicMock()
    gh.get_issue_body.side_effect = lambda n: f"Parent issue: #{n - 1}"
    gh.list_open_issues.return_value = []
    gh.list_all_issues.return_value = [{"number": 99, "body": "Parent issue: #1"}]

    closed = close_parent_chain(gh, 10, max_depth=3)
    assert len(closed) == 3


def test_close_parent_chain_partial_close():
    """#30 → parent #20 (all closed) → parent #10 (sibling open). Only #20 closes."""
    bodies = {30: "Parent issue: #20", 20: "Parent issue: #10"}
    open_siblings_of = {20: [], 10: [{"number": 21, "body": "Parent issue: #10"}]}

    gh = MagicMock()
    gh.get_issue_body.side_effect = lambda n: bodies.get(n, "")
    gh.list_open_issues.side_effect = lambda: open_siblings_of.get(
        parse_parent_ref(gh.get_issue_body.call_args[0][0]), []
    )

    call_count = [0]
    original_get_body = gh.get_issue_body.side_effect

    def tracking_get_body(n):
        return original_get_body(n)

    gh.get_issue_body.side_effect = tracking_get_body

    def list_open_for_parent():
        call_count[0] += 1
        if call_count[0] <= 1:
            return []
        return [{"number": 21, "body": "Parent issue: #10"}]

    gh.list_open_issues.side_effect = list_open_for_parent
    gh.list_all_issues.return_value = [{"number": 30, "body": "Parent issue: #20"}]

    closed = close_parent_chain(gh, 30)
    assert closed == [20]


# --- check_and_close_parent with chain ---


def test_check_and_close_parent_walks_chain(ctx):
    """Merged PR closes #30, which has parent #20, which has parent #10. All close."""
    bodies = {30: "Parent issue: #20", 20: "Parent issue: #10", 10: ""}

    gh = MagicMock()
    gh.get_closing_issues.return_value = [30]
    gh.get_issue_body.side_effect = lambda n: bodies.get(n, "")
    gh.list_open_issues.return_value = []
    gh.list_all_issues.return_value = [
        {"number": 30, "body": "Parent issue: #20"},
        {"number": 20, "body": "Parent issue: #10"},
    ]

    result = check_and_close_parent(ctx, 42, gh)
    assert result == 20
    assert gh.close_issue.call_count == 2


def test_check_and_close_parent_handles_every_closed_issue_once(ctx):
    """#31 and #32 share a parent, which gets one comment. #33 has another parent."""
    bodies = {31: "Parent issue: #20", 32: "Parent issue: #20", 33: "Parent issue: #10"}
    gh = MagicMock()
    gh.get_closing_issues.return_value = [31, 32, 33]
    gh.get_issue_body.side_effect = lambda n: bodies.get(n, "")
    gh.list_open_issues.return_value = []
    gh.list_all_issues.return_value = []

    assert check_and_close_parent(ctx, 42, gh) == 20
    assert [call.args for call in gh.close_issue.call_args_list] == [(20,), (10,)]
    assert gh.comment_issue.call_count == 2

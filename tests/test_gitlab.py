"""The trial for GitLab: `gh` commands that are answered by GitLab.

`glab` is a stand-in with recorded answers, see data/gitlab. Everything else is real: the
processes, and git with a local bare remote.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from autoloop import gitlab, implement_issue
from autoloop.claude_runner import ClaudeResult
from autoloop.config import (
    AutoLoopConfig,
    RepoConfigError,
    RepoContext,
    SystemicError,
    load_config,
)
from autoloop.redact import publishable
from autoloop.review_queue import build_open_rows, run_gh
from autoloop.shell import own_sessions, run_command
from autoloop.status import build_report

DATA = Path(__file__).parent / "data" / "gitlab"
REPO = "acme/tools/python/widget"
PROJECT = "projects/acme%2Ftools%2Fpython%2Fwidget"
ISSUES = f"repos/{REPO}/issues"
BRANCH = "autoloop/2-feat-turn-a-title-into-a-slug"


def _read(name: str):
    return json.loads((DATA / f"{name}.json").read_text(encoding="utf-8"))


class Server:
    """What GitLab knows, and what it was asked."""

    def __init__(self, folder: Path):
        self.folder = folder
        folder.mkdir()
        script = folder / "glab"
        text = (DATA / "glab.py").read_text(encoding="utf-8")
        script.write_text(f"#!{sys.executable}\n{text}", encoding="utf-8")
        script.chmod(0o755)
        (folder / "log.jsonl").touch()
        mr = _read("mr") | {"commits": _read("commits"), "diffs": _read("diffs")}
        self.save(
            {
                "issues": {
                    "2": _read("issue") | {"closed_by": []},
                    "3": _read("closed_issue") | {"closed_by": []},
                },
                "merge_requests": {"2": mr | {"raw_diffs": "diff --git a/fox.py b/fox.py\n"}},
                "notes": {"issues/3": _read("issue_notes"), "merge_requests/2": _read("mr_notes")},
                "new_note": _read("mr_notes")[-1],
                "new_mr": _read("mr"),
                "pipelines": _read("pipelines"),
                "jobs": {},
                "others": {"user": {"id": 7, "username": "fox"}, "users": []},
                "answers": {
                    f"GET {PROJECT}/repository/branches/autoloop%2F3-feat-median-of-a-list-of-"
                    "numbers": [json.dumps(_read("branch")), "", 0]
                },
            }
        )

    def save(self, state: dict) -> None:
        (self.folder / "state.json").write_text(json.dumps(state), encoding="utf-8")

    @property
    def state(self) -> dict:
        return json.loads((self.folder / "state.json").read_text(encoding="utf-8"))

    def change(self, change) -> None:
        state = self.state
        change(state)
        self.save(state)

    def fail(self, call: str, stdout: str, stderr: str) -> None:
        self.change(lambda state: state["answers"].update({call: [stdout, stderr, 1]}))

    def asked(self, method: str = "") -> list[list]:
        lines = (self.folder / "log.jsonl").read_text(encoding="utf-8").splitlines()
        return [call for call in map(json.loads, lines) if method in ("", call[0])]


@pytest.fixture()
def server(tmp_path, monkeypatch) -> Server:
    server = Server(tmp_path / "server")
    monkeypatch.setenv("PATH", f"{server.folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(gitlab, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(subprocess, "Popen", subprocess.Popen)  # put back at the end
    return server


@pytest.fixture()
def gh(server, capsys):
    """Run a `gh` command in this process. Returns its output, or raises AssertionError."""

    def run(*args: str, repo: bool = True) -> str:
        options = ["--repo", REPO] if repo else []
        code = gitlab.main([*args, *options])
        out, err = capsys.readouterr()
        assert code == 0, err
        return out

    return run


# --- Reading ---


def test_issue_has_the_form_of_gh(gh):
    issue = json.loads(gh("issue", "view", "2", "--json", "number,title,body,labels,state,url"))
    assert issue["number"] == 2  # `iid`, not `id`
    assert issue["body"].startswith("## Context\n")
    assert issue["labels"] == [{"name": "in-review"}]
    assert issue["state"] == "OPEN"


def test_project_in_groups_within_groups_is_one_part_of_the_address(gh, server):
    gh("issue", "view", "2", "--json", "title")
    assert server.asked() == [["GET", f"{PROJECT}/issues/2", None]]


def test_comments_leave_out_what_gitlab_wrote(gh):
    comments = json.loads(gh("issue", "view", "3", "--json", "comments"))["comments"]
    assert [comment["body"][:14] for comment in comments] == ["**AutoLoop:** ", "**AutoLoop Att"]


def test_list_is_filtered_by_gitlab(gh, server):
    server.change(lambda state: state["issues"]["3"].update(labels=["in-review"]))
    found = gh("issue", "list", "--label", "in-review", "--state", "closed", "--json", "number")
    assert json.loads(found) == [{"number": 3}]
    assert server.asked()[0][1] == (
        f"{PROJECT}/issues?state=closed&labels=in-review&per_page=100&page=1"
    )


def test_list_reads_all_pages_up_to_the_limit(gh, server):
    issue = _read("issue")
    many = {str(n): issue | {"iid": n} for n in range(1, 251)}
    server.change(lambda state: state.update(issues=many))
    for limit, count, pages in (("1000", 250, 3), ("120", 120, 2), ("100", 100, 1)):
        before = len(server.asked())
        found = json.loads(gh("issue", "list", "--limit", limit, "--json", "number"))
        assert len({issue["number"] for issue in found}) == count
        assert len(server.asked()) - before == pages


def test_pull_request_has_the_form_of_gh(gh):
    fields = "headRefName,headRefOid,state,isCrossRepository,mergeable,commits,isDraft"
    commit = "0" * 39 + "3"
    assert json.loads(gh("pr", "view", "2", "--json", fields)) == {
        "headRefName": "autoloop/3-feat-median-of-a-list-of-numbers",
        "headRefOid": commit,
        "state": "OPEN",
        "isCrossRepository": False,
        "mergeable": "MERGEABLE",
        "commits": [{"oid": commit}, {"oid": "0" * 39 + "5"}],
        "isDraft": False,
    }


@pytest.mark.parametrize(
    ("status", "has_conflicts", "expected"),
    [
        ("checking", False, "UNKNOWN"),
        ("preparing", False, "UNKNOWN"),
        ("conflict", True, "CONFLICTING"),
        ("draft_status", True, "CONFLICTING"),
        ("ci_must_pass", False, "MERGEABLE"),
        ("not_approved", False, "MERGEABLE"),
    ],
)
def test_mergeable_is_only_about_conflicts(status, has_conflicts, expected):
    mr = _read("mr") | {"detailed_merge_status": status, "has_conflicts": has_conflicts}
    assert gitlab._mergeable(mr) == expected
    assert gitlab._mergeable(_read("mr_with_conflict")) == "CONFLICTING"


def test_merge_request_that_lacks_the_last_push_gives_no_old_answer(server, capsys):
    """After a push, GitLab shows the old commit and the old diff for a moment."""
    old = {"sha": "0" * 39 + "5"}
    server.change(lambda state: state["merge_requests"]["2"].update(old))
    for args in (["view", "2", "--json", "headRefOid"], ["diff", "2"]):
        assert gitlab.main(["pr", *args, "--repo", REPO]) == 1
        out, err = capsys.readouterr()
        assert out == ""
        assert "hasn't added the last push to !2" in err


def test_new_merge_request_without_a_diff_yet_is_waited_for(server, capsys):
    server.change(lambda state: state["merge_requests"]["2"].update(prepared_at=None))
    assert gitlab.main(["pr", "diff", "2", "--repo", REPO]) == 1
    assert capsys.readouterr().out == ""


def test_diff(gh):
    assert gh("pr", "diff", "2") == "diff --git a/fox.py b/fox.py\n"
    assert "src/fox_tools/extra0.py" in gh("pr", "diff", "2", "--name-only").splitlines()


@pytest.mark.parametrize(
    ("closed", "expected"),
    [
        ({}, "completed"),
        ({"moved_to_id": 5}, "not_planned"),
        ({"_links": {"closed_as_duplicate_of": "https://gitlab.com/x"}}, "not_planned"),
    ],
)
def test_reason_for_closing(gh, server, closed, expected):
    server.change(lambda state: state["issues"]["3"].update(closed))
    issue = json.loads(gh("api", f"{ISSUES}/3", repo=False))
    assert (issue["state"], issue["state_reason"]) == ("closed", expected)


def test_pull_requests_that_close_an_issue(server, monkeypatch):
    gitlab.replace_gh()
    monkeypatch.setattr(implement_issue, "cfg", AutoLoopConfig(repo=REPO, forge="gitlab"))
    own = _read("closed_by")[0]
    others = own | {"iid": 8, "source_branch": "by-hand"}
    merged = others | {"iid": 9, "state": "merged"}

    def set_closing(mrs):
        server.change(lambda state: state["issues"]["2"].update(closed_by=mrs))

    set_closing([own, merged])
    assert implement_issue.open_pr_block_reason(2) is None
    set_closing([own, others, merged])
    reason = implement_issue.open_pr_block_reason(2)
    assert "#8 (https://gitlab.com/acme/tools/python/widget/-/merge_requests/3)" in reason


def test_comments_of_a_pull_request_in_the_form_of_the_rest_api(gh):
    path = f"{ISSUES}/2/comments?per_page=100"
    lines = gh("api", "--paginate", path, "--jq", gitlab._COMMENTS_JQ, repo=False).splitlines()
    assert len(lines) == 3
    assert json.loads(lines[0])["login"] == "fox"
    assert gh("api", "user", "--jq", ".login", repo=False) == "fox\n"


# --- Pipelines ---


def test_project_without_pipelines_has_no_checks(gh, server, capsys):
    assert json.loads(gh("pr", "view", "2", "--json", "statusCheckRollup")) == {
        "statusCheckRollup": []
    }
    assert gitlab.main(["pr", "checks", "2", "--json", "bucket,name", "--repo", REPO]) == 1
    assert "no checks reported" in capsys.readouterr().err


def test_pipeline_that_failed_before_its_first_job_counts_as_failed(server):
    server.change(lambda state: state["jobs"].update({"1023": []}))
    mr = _read("mr_with_failed_pipeline")
    server.change(lambda state: state["jobs"].update({str(mr["head_pipeline"]["id"]): []}))
    [check] = gitlab._checks(mr, REPO)
    assert (check["name"], check["conclusion"]) == ("pipeline", "FAILURE")


def test_jobs_are_checks(server):
    """Not recorded: the test account can't run pipelines. The form is from GitLab's docs."""
    mr = _read("mr_with_failed_pipeline")
    job = {"allow_failure": False, "web_url": "https://gitlab.com/x"}
    jobs = [
        job | {"name": "good", "status": "success"},
        job | {"name": "bad", "status": "failed"},
        job | {"name": "may-fail", "status": "failed", "allow_failure": True},
        job | {"name": "slow", "status": "running"},
    ]
    server.change(lambda state: state["jobs"].update({str(mr["head_pipeline"]["id"]): jobs}))
    found = {check["name"]: check["conclusion"] for check in gitlab._checks(mr, REPO)}
    assert found == {"good": "SUCCESS", "bad": "FAILURE", "may-fail": "NEUTRAL", "slow": ""}
    old = mr | {"sha": "0" * 40}  # there is a newer push
    assert [check["conclusion"] for check in gitlab._checks(old, REPO)] == [""]


# --- Writing ---


def test_labels_change_in_one_step(gh, server):
    options = ("--remove-label", "ready", "--add-label", "in-progress", "--add-label", "p1")
    gh("issue", "edit", "2", *options)
    change = {"add_labels": "in-progress,p1", "remove_labels": "ready"}
    assert server.asked() == [["PUT", f"{PROJECT}/issues/2", change]]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/close", r"\/close"),
        ("text\n  /label ~x\n", "text\n  \\/label ~x\n"),
        ("/usr/bin/python: not found", "/usr/bin/python: not found"),
        ("see PR #5 and pull request #6, for #7", "see PR !5 and pull request !6, for #7"),
        ("Closes #3", "Closes #3"),
    ],
)
def test_text_means_the_same_on_gitlab(text, expected):
    """GitLab really closed an issue because a comment had the line `/close`."""
    assert gitlab.for_gitlab(text) == expected


def test_create_prints_the_address(gh, server):
    options = ("--title", "feat: fox", "--body", "Closes #2\n/merge", "--head", "a", "--base", "b")
    assert gh("pr", "create", *options).endswith("/-/merge_requests/3\n")
    [[_, path, data]] = server.asked()
    assert path == f"{PROJECT}/merge_requests"
    assert data == {
        "source_branch": "a",
        "target_branch": "b",
        "title": "feat: fox",
        "description": "Closes #2\n\\/merge",
    }


# --- Failures ---

NO_NETWORK = 'ERROR  \n\n  Get "https://gitlab.com/x": dial tcp: \n  no such host.\n'
NO_RIGHT = json.dumps(
    {
        "error": "insufficient_granular_scope",
        "error_description": "Access denied: This operation requires a fine-grained personal "
        "access token with the following project permissions: [Member: Read].",
    }
)


@pytest.mark.parametrize(
    ("stdout", "stderr", "expected"),
    [
        ("", NO_NETWORK, "GitLab can't be reached: ERROR Get"),
        (NO_RIGHT, "glab: HTTP 403\n", "permissions: [Member: Read]. (HTTP 403)"),
        ('{"message":"401 Unauthorized"}', "glab: 401 Unauthorized (HTTP 401)\n", "(HTTP 401)"),
        ("<html>", "", "GitLab: <html>"),
    ],
)
def test_failure_gives_the_reason(server, capsys, stdout, stderr, expected):
    server.fail(f"GET {PROJECT}/issues/2", stdout, stderr)
    assert gitlab.main(["issue", "view", "2", "--repo", REPO, "--json", "title"]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert expected in err
    assert err.count("\n") == 1


@pytest.mark.parametrize(
    "args",
    [
        ["pr", "merge", "2", "--repo", REPO],
        ["pr", "list", "--repo", REPO, "--search", "x", "--json", "number"],
        ["pr", "view", "2", "--repo", REPO, "--json", "number,autoMergeRequest"],
        ["pr", "view", "2", "--repo", REPO],
        ["pr", "view", "some-branch", "--repo", REPO, "--json", "number"],
        ["pr", "view", "2", "--json", "number"],
        ["api", f"repos/{REPO}/pulls"],
        ["api", "graphql", "-f", "query={ viewer { login } }"],
        ["api", f"{ISSUES}/2", "--jq", ".title"],
        ["auth", "status"],
        [],
    ],
    ids=lambda args: " ".join(args)[:40],
)
def test_what_the_trial_does_not_know_fails(server, capsys, args):
    assert gitlab.main(args) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "the trial for GitLab" in err
    assert server.asked() == []


# --- In the place of gh ---


def test_gh_is_replaced_in_a_process_of_its_own(server, tmp_path):
    """Also in a folder with a package `autoloop`, as in autoloop's own repo."""
    (tmp_path / "autoloop").mkdir()
    (tmp_path / "autoloop" / "__init__.py").write_text("raise SystemExit(9)")
    gitlab.replace_gh()
    command = ["gh", "issue", "view", "2", "--repo", REPO, "--json", "number"]
    for run in (subprocess.run, run_command):
        with own_sessions():
            result = run(command, capture_output=True, text=True, cwd=tmp_path)
        assert (result.returncode, result.stdout) == (0, '{"number": 2}\n')
        assert result.args == command
    result = run_gh("api", f"{ISSUES}/99")
    assert result.returncode == 1
    assert "(HTTP 404)" in result.stderr
    assert subprocess.run(["echo", "gh"], capture_output=True, text=True).stdout == "gh\n"


def test_time_limit_ends_the_question(server):
    gitlab.replace_gh()
    server.change(lambda state: state.update(seconds=60))
    server.fail("GET user", "", "")
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_command(["gh", "api", "user", "--jq", ".login"], timeout=1, capture_output=True)
    assert time.monotonic() - start < 30


def _write_toml(folder: Path, text: str) -> Path:
    path = folder / "autoloop.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_only_a_repo_on_gitlab_changes_anything(tmp_path, monkeypatch):
    original = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", original)
    for text in ("", f'repo = "{REPO}"', 'forge = "github"', "not toml ["):
        _write_toml(tmp_path, text)
        gitlab.prepare("triage", tmp_path)
        gitlab.prepare("implement", tmp_path)
    assert subprocess.Popen is original
    _write_toml(tmp_path, 'forge = "gitlab"')
    with pytest.raises(SystemicError, match="`autoloop triage` doesn't work with GitLab yet"):
        gitlab.prepare("triage", tmp_path)
    assert subprocess.Popen is original
    gitlab.prepare("implement", tmp_path)
    assert subprocess.Popen is not original


def test_groups_within_groups_are_only_for_gitlab(tmp_path):
    assert load_config(_write_toml(tmp_path, f'forge = "gitlab"\nrepo = "{REPO}"')).repo == REPO
    for text in (f'repo = "{REPO}"', 'forge = "gitlab"\nrepo = "widget"'):
        with pytest.raises(RepoConfigError):
            load_config(_write_toml(tmp_path, text))
    with pytest.raises(ValueError, match="forge must be"):
        load_config(_write_toml(tmp_path, f'forge = "other"\nrepo = "{REPO}"'))


def test_command_for_a_person_is_for_glab():
    command = ["gh", "issue", "edit", "2", "--repo", REPO, "--add-label", "ready"]
    assert gitlab.as_typed(command, "github") == " ".join(command)
    expected = f"glab issue update 2 --repo {REPO} --label ready"
    assert gitlab.as_typed(command, "gitlab") == expected


def test_fine_grained_token_is_masked_as_a_whole():
    token = "glpat" + "-" + "quick_brown-fox12345abcdef.01.0a1b2c3d4"
    assert publishable(f"Token {token}!") == "Token ***!"


# --- Numbers: #2 is the issue, and !2 something else ---


def test_issue_and_merge_request_with_the_same_number(server):
    gitlab.replace_gh()
    cfg = AutoLoopConfig(repo=REPO, forge="gitlab")
    pr = {
        "number": 2,
        "title": "feat: hen",
        "body": "Closes #3",
        "url": "https://gitlab.com/x",
        "mergeable": "MERGEABLE",
        "labels": [],
        "files": [],
    }
    issue = {"number": 3, "title": "feat: hen", "body": "Depends on #2", "labels": []}

    [row] = build_open_rows([pr], cfg, [issue])
    assert (row["state"], row["notes"]) == ("blocked", ["blocked by #2"])

    server.change(lambda state: state["issues"]["2"].update(state="closed"))
    [row] = build_open_rows([pr], cfg, [issue])
    assert (row["state"], row["ci"], row["unknown"]) == ("ready", "no checks", [])


def test_status_without_any_pipeline(server, tmp_path):
    gitlab.replace_gh()

    def waiting(state):
        state["pipelines"] = []
        state["issues"]["4"] = _read("issue") | {
            "iid": 4,
            "labels": ["ready"],
            # Closed. The open merge request !2 has nothing to do with it.
            "description": "Depends on #3",
        }
        state["merge_requests"]["3"] = state["merge_requests"].pop("2") | {"iid": 3}

    server.change(waiting)
    repo = tmp_path / "repo"
    repo.mkdir()
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=repo)

    cfg = AutoLoopConfig(repo=REPO, forge="gitlab", default_branch="main", project_dir=str(repo))
    report = build_report(cfg, ctx)

    assert report["unknown"] == []
    [entry] = report["needs_you"]
    assert (entry["number"], entry["reason"]) == (3, "can be reviewed; no checks")
    assert [issue["number"] for issue in report["next"]["ready"]] == [4]


# --- Whole builds ---


def _git(cwd: Path, *args: str) -> str:
    command = ["git", *args]
    return subprocess.run(command, cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture()
def build(server, tmp_path, monkeypatch):
    """A function that builds issue #2 with a stand-in for the agent and its reviewer."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test Bot")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "bot@example.com")
    origin, repo = server.folder / "origin.git", tmp_path / "repo"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(repo))
    _git(repo, "checkout", "-q", "-B", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "first")
    _git(repo, "push", "-q", "-u", "origin", "main")

    def prepare(state):
        state["origin"] = True
        state["merge_requests"]["2"]["state"] = "merged"
        state["issues"]["2"]["labels"] = ["ready"]

    server.change(prepare)
    cfg = AutoLoopConfig(
        repo=REPO,
        forge="gitlab",
        default_branch="main",
        implement_isolation="worktree",
        verify_cmd="true",
        test_pattern="",
        max_retries=1,
    )
    monkeypatch.setattr(implement_issue, "cfg", cfg)
    done = ClaudeResult("", 0.0, 0, 0, 0, 0, success=True)

    def agent(issue, previous_errors=None, *, repo_dir=None):
        (repo_dir / "fox.txt").write_text(f"{time.time()}\n")
        _git(repo_dir, "add", "fox.txt")
        _git(repo_dir, "commit", "-q", "-m", "feat: fox")
        return done

    def run(approved: bool = True):
        monkeypatch.setattr(implement_issue, "implement", agent)
        review = (approved, "/close\nnot good", done)
        monkeypatch.setattr(implement_issue, "review_implementation", lambda *a, **kw: review)
        gitlab.replace_gh()
        ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=repo)
        return implement_issue.implement_targeted_issue(2, ctx=ctx)

    return run


def test_build_opens_a_merge_request(server, build):
    assert build() is True
    state = server.state
    mr = state["merge_requests"]["3"]
    assert (mr["source_branch"], mr["target_branch"]) == (BRANCH, "main")
    assert mr["title"] == "feat: turn a title into a slug (#2)"
    assert mr["description"].startswith("Closes #2\n")
    assert state["issues"]["2"]["labels"] == ["in-review"]
    assert "has started working" in state["notes"]["issues/2"][0]["body"]
    assert BRANCH in _git(server.folder / "origin.git", "branch")


def test_build_finds_the_merge_request_if_only_the_answer_got_lost(server, build):
    """The stand-in, as GitLab, refuses a second merge request for a branch."""
    server.change(
        lambda state: state["merge_requests"].update(
            {"3": state["new_mr"] | {"iid": 3, "source_branch": BRANCH}}
        )
    )
    assert build() is True
    assert list(server.state["merge_requests"]) == ["2", "3"]
    assert server.state["issues"]["2"]["labels"] == ["in-review"]


def test_failed_build(server, build):
    assert build(approved=False) is False
    state = server.state
    assert list(state["merge_requests"]) == ["2"]
    assert state["issues"]["2"]["labels"] == ["needs-human", "ready"]
    assert any("is kept" in note["body"] for note in state["notes"]["issues/2"])
    assert "autoloop/" not in _git(server.folder / "origin.git", "branch")


def test_build_without_network_changes_nothing(server, build):
    server.fail(f"GET {PROJECT}/issues/2", "", NO_NETWORK)
    with pytest.raises(SystemicError, match="GitLab can't be reached"):
        build()
    assert server.asked("PUT") + server.asked("POST") == []


def test_labels_that_cannot_be_changed_are_named_for_glab(server, build, capsys):
    server.fail(f"PUT {PROJECT}/issues/2", "", NO_NETWORK)
    assert build() is True
    expected = f"glab issue update 2 --repo {REPO} --unlabel in-progress --label in-review"
    assert expected in capsys.readouterr().out


def test_checkout_of_a_merge_request(server, build, tmp_path, monkeypatch):
    build()
    folder = tmp_path / "elsewhere"
    _git(tmp_path, "clone", "-q", str(server.folder / "origin.git"), str(folder))
    monkeypatch.chdir(folder)
    for _ in range(2):  # the second time, the branch is there
        assert gitlab.main(["pr", "checkout", "3", "--repo", REPO]) == 0
        assert _git(folder, "branch", "--show-current").strip() == BRANCH
        _git(folder, "checkout", "-q", "main")

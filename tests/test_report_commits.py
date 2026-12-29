"""A published report's commit has only the report's files, and a person's index stays as it was."""

import json
import subprocess

import pytest

from autoloop import eval as eval_report
from autoloop import jev_report
from tests.test_eval import _REAL_RUN, _git, _make_split_ctx, _setup_publish_day
from tests.test_mcp_repo_dir import mcp_tools  # noqa: F401

SECRET = "The quick brown fox\n"
PR_URL = "https://github.com/acme-corp/widget/pull/7"
SNAPSHOTS = "autoloop/eval_snapshots"
SNAPSHOT = f"{SNAPSHOTS}/2026-10-02.json"
REPORT_FILES = {"eval": ["EVAL.md", SNAPSHOT], "jev": ["JEV.md"]}


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    """A repo with a bare origin, where a person has staged all kinds of changes."""
    ctx = _make_split_ctx(tmp_path)
    _setup_publish_day(ctx, monkeypatch)
    for name in ("edited.txt", "deleted.txt", "partly.txt", "JEV.md"):
        (ctx.repo_dir / name).write_text("old\n")
    _git(ctx, "add", ".")
    _git(ctx, "commit", "-q", "-m", "more files")
    _git(ctx, "push", "-q", "origin", "main")

    (ctx.repo_dir / "private.txt").write_text(SECRET)
    (ctx.repo_dir / "edited.txt").write_text(SECRET)
    (ctx.repo_dir / "partly.txt").write_text(SECRET)
    _git(ctx, "rm", "-q", "deleted.txt")
    _git(ctx, "add", ".")
    (ctx.repo_dir / "partly.txt").write_text(SECRET + "not staged\n")
    return ctx


def _index(ctx):
    """What a person sees of the index: its content, the status and the stashes."""
    commands = ["diff --cached", "diff", "status --porcelain", "stash list", "ls-files --stage"]
    return {command: _git(ctx, *command.split()) for command in commands}


def _publish(ctx, monkeypatch, report, *, pr=True, open_pr=None, fail_gh=False, gh_exists=True):
    """Run the real command with real git; only `gh` is a stand-in."""

    def run(cmd, **kwargs):
        if cmd[0] != "gh":
            return _REAL_RUN(cmd, **kwargs)
        if not gh_exists:
            raise FileNotFoundError(2, "No such file or directory", "gh")
        if cmd[:3] == ["gh", "pr", "create"]:
            return subprocess.CompletedProcess(cmd, int(fail_gh), PR_URL + "\n", "no PR today")
        is_open = open_pr and open_pr in cmd
        prs = [{"state": "OPEN", "url": PR_URL}] if is_open else []
        return subprocess.CompletedProcess(cmd, 0, json.dumps(prs), "")

    compute = eval_report.compute_snapshot
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        eval_report, "compute_snapshot", lambda *a, **kw: compute(*a, **kw | {"date": "2026-10-02"})
    )
    module = eval_report if report == "eval" else jev_report
    module.main(ctx=ctx, publish=True, pr=pr)
    monkeypatch.setattr(subprocess, "run", _REAL_RUN)


def _on_origin(ctx, base="main"):
    """{branch: files that differ from *base*} for the branches on origin, and their content."""
    origin = ctx.repo_dir.parent / "origin.git"

    def git(*args):
        return _REAL_RUN(
            ["git", *args], cwd=origin, capture_output=True, text=True, check=True
        ).stdout

    branches = git("branch", "--format=%(refname:short)").split()
    files = {b: git("diff", "--name-only", base, b).split() for b in branches if b != "main"}
    return files, git("log", "--all", "-p")


@pytest.mark.parametrize("report", ["eval", "jev"])
def test_pull_request_has_only_the_report(ctx, monkeypatch, capsys, report):
    before = _index(ctx)

    _publish(ctx, monkeypatch, report)

    assert f"PR created: {PR_URL}" in capsys.readouterr().out
    files, content = _on_origin(ctx)
    assert list(files.values()) == [REPORT_FILES[report]]
    assert SECRET not in content
    assert _index(ctx) == before
    assert _git(ctx, "branch", "--show-current").strip() == "main"


@pytest.mark.parametrize("report", ["eval", "jev"])
def test_failure_after_the_commit(ctx, monkeypatch, capsys, report):
    """The branch is on origin by then, so what it has is public."""
    before = _index(ctx)

    _publish(ctx, monkeypatch, report, fail_gh=True)

    assert "Error: PR creation failed\nno PR today" in capsys.readouterr().out
    files, content = _on_origin(ctx)
    assert list(files.values()) == [REPORT_FILES[report]]
    assert SECRET not in content
    assert _index(ctx) == before


@pytest.mark.parametrize("report", ["eval", "jev"])
def test_refused_push(ctx, monkeypatch, capsys, report):
    hook = ctx.repo_dir.parent / "origin.git" / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho refused by a rule\nexit 1\n")
    hook.chmod(0o755)
    before = _index(ctx)

    _publish(ctx, monkeypatch, report)

    out = capsys.readouterr().out
    assert "Error: git push failed" in out
    assert "refused by a rule" in out
    assert _on_origin(ctx)[0] == {}
    assert _index(ctx) == before


@pytest.mark.parametrize("report", ["eval", "jev"])
def test_publish_without_a_pull_request(ctx, monkeypatch, report):
    staged = _git(ctx, "diff", "--cached")
    status = _git(ctx, "status", "--porcelain")
    start = _git(ctx, "rev-parse", "main").strip()

    _publish(ctx, monkeypatch, report, pr=False)

    assert _git(ctx, "diff", "--name-only", start, "origin/main").split() == REPORT_FILES[report]
    assert SECRET not in _on_origin(ctx)[1]
    assert _git(ctx, "diff", "--cached") == staged
    assert _git(ctx, "status", "--porcelain") == status


def test_mcp_publish_without_a_pull_request(ctx, monkeypatch, mcp_tools):  # noqa: F811
    staged = _git(ctx, "diff", "--cached")
    status = _git(ctx, "status", "--porcelain")
    start = _git(ctx, "rev-parse", "main").strip()
    monkeypatch.setattr("autoloop.mcp_server.RepoContext", lambda path: ctx)

    result = mcp_tools["autoloop_eval"](publish=True, repo_dir=str(ctx.repo_dir))

    assert "EVAL.md generated and committed" in result
    files = _git(ctx, "diff", "--name-only", start, "origin/main").split()
    today = [str(path.relative_to(ctx.repo_dir)) for path in ctx.repo_dir.glob(f"{SNAPSHOTS}/*")]
    assert files == ["EVAL.md", max(today)]
    assert SECRET not in _on_origin(ctx)[1]
    assert _git(ctx, "diff", "--cached") == staged
    assert _git(ctx, "status", "--porcelain") == status


@pytest.mark.parametrize("report", ["eval", "jev"])
def test_staged_edit_of_the_report_itself_is_not_published(ctx, monkeypatch, report):
    (ctx.repo_dir / REPORT_FILES[report][0]).write_text(SECRET)
    _git(ctx, "add", REPORT_FILES[report][0])
    before = _index(ctx)

    _publish(ctx, monkeypatch, report)

    files, content = _on_origin(ctx)
    assert list(files.values()) == [REPORT_FILES[report]]
    assert SECRET not in content
    assert _index(ctx) == before


def _open_eval_pr(ctx, base):
    """An eval branch on origin from an earlier run, made from *base*."""
    branch = "chore/eval-2026-10-02"
    tree = _git(ctx, "rev-parse", f"{base}^{{tree}}").strip()
    commit = _git(ctx, "commit-tree", tree, "-p", base, "-m", "earlier report").strip()
    _git(ctx, "push", "-q", "origin", f"{commit}:refs/heads/{branch}")
    return branch, commit


def test_open_pull_request_gets_only_the_report(ctx, monkeypatch, capsys):
    branch, earlier = _open_eval_pr(ctx, "main")
    before = _index(ctx)

    _publish(ctx, monkeypatch, "eval", open_pr=branch)

    assert f"PR updated: {PR_URL}" in capsys.readouterr().out
    files, content = _on_origin(ctx, earlier)
    assert files == {branch: REPORT_FILES["eval"]}
    assert SECRET not in content
    assert _index(ctx) == before


def test_staged_files_that_the_open_pull_request_has(ctx, monkeypatch, capsys):
    """Its branch is older than main, and what is staged takes main back to that version."""
    old = _git(ctx, "rev-parse", "main").strip()
    _git(ctx, "stash", "-q")
    (ctx.repo_dir / "edited.txt").write_text("newer\n")
    (ctx.repo_dir / "added.txt").write_text("newer\n")
    _git(ctx, "add", ".")
    _git(ctx, "commit", "-q", "-m", "main moves on")
    branch, earlier = _open_eval_pr(ctx, old)
    (ctx.repo_dir / "edited.txt").write_text("old\n")
    _git(ctx, "add", "edited.txt")
    _git(ctx, "rm", "-q", "added.txt")
    before = _index(ctx)

    _publish(ctx, monkeypatch, "eval", open_pr=branch)

    assert f"PR updated: {PR_URL}" in capsys.readouterr().out
    assert _on_origin(ctx, earlier)[0] == {branch: REPORT_FILES["eval"]}
    assert _index(ctx) == before


def test_file_that_became_a_folder_after_the_open_pull_request(clean, monkeypatch, capsys):
    notes = clean.repo_dir / "notes"
    notes.write_text("plan\n")
    _git(clean, "add", "notes")
    _git(clean, "commit", "-q", "-m", "a file")
    branch, earlier = _open_eval_pr(clean, "main")
    _git(clean, "rm", "-q", "notes")
    notes.mkdir()
    (notes / "plan.md").write_text("plan\n")
    _git(clean, "add", "notes")
    _git(clean, "commit", "-q", "-m", "a folder")
    (notes / "draft.md").write_text(SECRET)
    _git(clean, "add", "notes")
    before = _index(clean)

    _publish(clean, monkeypatch, "eval", open_pr=branch)

    assert f"PR updated: {PR_URL}" in capsys.readouterr().out
    files, content = _on_origin(clean, earlier)
    assert files == {branch: REPORT_FILES["eval"]}
    assert SECRET not in content
    assert (notes / "draft.md").read_text() == SECRET
    assert _index(clean) == before


def _hook(ctx, text):
    hook = ctx.repo_dir / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n{text}\n")
    hook.chmod(0o755)


@pytest.mark.parametrize("report", ["eval", "jev"])
def test_hook_that_stages_every_edit(ctx, monkeypatch, capsys, report):
    _hook(ctx, "git add -u")
    before = _index(ctx)

    _publish(ctx, monkeypatch, report)

    assert "PR created:" in capsys.readouterr().out
    files, content = _on_origin(ctx)
    assert list(files.values()) == [REPORT_FILES[report]]
    assert SECRET not in content
    assert _index(ctx) == before


# --- Scheduled runs in a clean checkout ---


@pytest.fixture
def clean(ctx):
    """The same repo, without anything uncommitted. EVAL.md is tracked and JEV.md is new."""
    _git(ctx, "stash", "-q")
    _git(ctx, "stash", "drop", "-q")
    _git(ctx, "rm", "-q", "JEV.md")
    _git(ctx, "commit", "-q", "-m", "no JEV.md yet")
    _git(ctx, "push", "-q", "origin", "main")
    return ctx


def _assert_clean(ctx, branches=("main",)):
    assert _git(ctx, "status", "--porcelain") == ""
    assert _git(ctx, "branch", "--format=%(refname:short)").split() == list(branches)
    assert _git(ctx, "branch", "--show-current").strip() == "main"
    assert len(_git(ctx, "worktree", "list").splitlines()) == 1


@pytest.mark.parametrize("report", ["eval", "jev"])
def test_formatting_hook_two_runs(clean, monkeypatch, capsys, report):
    """The hook changes the report and adds it again, as lint-staged does."""
    name = REPORT_FILES[report][0]
    _hook(clean, f"echo formatted >> {name}\ngit add {name}")

    _publish(clean, monkeypatch, report)

    assert "PR created:" in capsys.readouterr().out
    _assert_clean(clean)
    files, content = _on_origin(clean)
    ((branch, published),) = files.items()
    assert published == REPORT_FILES[report]
    assert content.count("formatted\n") == 1

    _publish(clean, monkeypatch, report, open_pr=branch)

    assert f"PR updated: {PR_URL}" in capsys.readouterr().out
    _assert_clean(clean)
    assert _on_origin(clean)[0] == {branch: REPORT_FILES[report]}


@pytest.mark.parametrize("report", ["eval", "jev"])
def test_hook_with_a_tool_from_node_modules(clean, monkeypatch, capsys, report):
    (clean.repo_dir / ".gitignore").write_text("node_modules/\n")
    _git(clean, "add", ".gitignore")
    _git(clean, "commit", "-q", "-m", "ignore")
    _git(clean, "push", "-q", "origin", "main")
    tool = clean.repo_dir / "node_modules" / ".bin" / "fmt"
    tool.parent.mkdir(parents=True)
    tool.write_text('#!/bin/sh\necho formatted >> "$1"\n')
    tool.chmod(0o755)
    _hook(clean, f"node_modules/.bin/fmt {REPORT_FILES[report][0]} && git add --all")

    _publish(clean, monkeypatch, report)

    assert "PR created:" in capsys.readouterr().out
    files, content = _on_origin(clean)
    assert list(files.values()) == [REPORT_FILES[report]]
    assert "formatted\n" in content
    assert tool.exists()
    _assert_clean(clean)


@pytest.mark.parametrize("report", ["eval", "jev"])
def test_first_report_ever(clean, monkeypatch, capsys, report):
    _git(clean, "rm", "-q", "-r", "EVAL.md", "autoloop")
    _git(clean, "commit", "-q", "-m", "no reports")
    _git(clean, "push", "-q", "origin", "main")

    _publish(clean, monkeypatch, report)

    assert "PR created:" in capsys.readouterr().out
    assert list(_on_origin(clean)[0].values()) == [REPORT_FILES[report]]
    _assert_clean(clean)


@pytest.mark.parametrize("report", ["eval", "jev"])
def test_retry_after_a_refused_push(clean, monkeypatch, capsys, report):
    hook = clean.repo_dir.parent / "origin.git" / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    _publish(clean, monkeypatch, report)
    assert "Error: git push failed\n" in capsys.readouterr().out
    _assert_clean(clean)
    hook.unlink()

    _publish(clean, monkeypatch, report)

    assert "PR created:" in capsys.readouterr().out
    ((branch, files),) = _on_origin(clean)[0].items()
    assert files == REPORT_FILES[report]
    assert not branch.endswith("-2")
    _assert_clean(clean)


@pytest.mark.parametrize("report", ["eval", "jev"])
def test_retry_after_a_failed_pr_create(clean, monkeypatch, capsys, report):
    """The branch of the first run stays on origin. The next run takes another name."""
    _publish(clean, monkeypatch, report, fail_gh=True)
    assert "Error: PR creation failed\nno PR today\n" in capsys.readouterr().out
    _assert_clean(clean)

    _publish(clean, monkeypatch, report)

    assert "PR created:" in capsys.readouterr().out
    files = _on_origin(clean)[0]
    first, second = files
    assert second == f"{first}-2"
    assert list(files.values()) == [REPORT_FILES[report]] * 2
    _assert_clean(clean)


@pytest.mark.parametrize("report", ["eval", "jev"])
def test_leftover_local_branch(clean, monkeypatch, capsys, report):
    """Earlier versions left one behind after every pull request."""
    _publish(clean, monkeypatch, report, fail_gh=True)
    ((branch, _),) = _on_origin(clean)[0].items()
    _git(clean, "push", "-q", "origin", "--delete", branch)
    _git(clean, "branch", branch)
    capsys.readouterr()

    _publish(clean, monkeypatch, report)

    assert "PR created:" in capsys.readouterr().out
    assert list(_on_origin(clean)[0]) == [f"{branch}-2"]
    _assert_clean(clean, [branch, "main"])


@pytest.mark.parametrize("report", ["eval", "jev"])
def test_gh_is_missing(clean, monkeypatch, capsys, report):
    _publish(clean, monkeypatch, report, gh_exists=False)

    assert "Error: gh not found" in capsys.readouterr().out
    assert _on_origin(clean)[0] == {}
    _assert_clean(clean)


def test_nothing_changed(clean, monkeypatch, capsys):
    """The report on origin's default branch is the same, but this checkout is behind it."""
    from autoloop.config import AutoLoopConfig
    from autoloop.repo_pr import publish_report

    report = clean.repo_dir / "EVAL.md"
    report.write_text("# New\n")
    _git(clean, "commit", "-q", "-a", "-m", "new report")
    _git(clean, "push", "-q", "origin", "main")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: (
            subprocess.CompletedProcess(cmd, 0, "[]", "")
            if cmd[0] == "gh"
            else _REAL_RUN(cmd, **kw)
        ),
    )

    message = publish_report(AutoLoopConfig(), clean.repo_dir, "chore/x", "t", "b", [report])

    assert message == "No change from origin/main, skipping publish"
    assert _on_origin(clean)[0] == {}
    _assert_clean(clean)

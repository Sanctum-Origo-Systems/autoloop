"""Tests for repo_pr: real git against a local bare origin, with every gh call stubbed."""

from __future__ import annotations

import json
import logging
import subprocess
import tempfile
from pathlib import Path

import pytest

from autoloop.config import AutoLoopConfig
from autoloop.repo_pr import RepoPRError, open_repo_pr

BRANCH = "chore/autoloop-upgrade"
MESSAGE = "chore: upgrade autoloop"
TITLE = "chore: upgrade autoloop to v9.9.9"
BODY = "Upgrade notes.\n\n- one change"
PR_URL = "https://github.com/acme-corp/widget/pull/7"
SCOPE_STDERR = (
    " ! [remote rejected] {branch} -> {branch} (refusing to allow {actor} to create or update "
    "workflow `.github/workflows/ci.yml` without `workflow` scope)\n"
    "error: failed to push some refs to 'https://github.com/acme-corp/widget.git'\n"
)

_REAL_RUN = subprocess.run


def _git(cwd: Path, *args: str) -> str:
    return _REAL_RUN(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _done(cmd: list[str], returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)


class Commands:
    """Stand-in for subprocess.run: records calls, stubs gh, and passes git through.

    Set `replies["git push"]` and the like to stub a command by its leading words.
    """

    def __init__(self):
        self.calls: list[list[str]] = []
        self.replies: dict[str, dict] = {
            "gh pr list": {"stdout": "[]"},
            "gh pr create": {"stdout": f"{PR_URL}\n"},
        }

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        for prefix, reply in self.replies.items():
            if cmd[: len(prefix.split())] == prefix.split():
                return _done(cmd, **reply)
        assert cmd[0] == "git", f"unexpected command: {cmd}"
        return _REAL_RUN(cmd, **kwargs)

    def ran(self, prefix: str) -> list[list[str]]:
        words = prefix.split()
        return [c for c in self.calls if c[: len(words)] == words]


@pytest.fixture()
def commands(monkeypatch) -> Commands:
    stub = Commands()
    monkeypatch.setattr(subprocess, "run", stub)
    return stub


def _make_repo(tmp_path: Path, monkeypatch, default: str = "main") -> Path:
    """Create a bare origin whose default branch is *default* and return a clone of it."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test Bot")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "bot@example.com")
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_dir))
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    _git(tmp_path, "init", "--bare", "-b", default, str(origin))
    _git(tmp_path, "init", "-b", default, str(repo))
    (repo / "app.txt").write_text("original\n")
    (repo / "staged.txt").write_text("original\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-u", "origin", default)
    return repo


@pytest.fixture()
def repo(tmp_path, monkeypatch) -> Path:
    return _make_repo(tmp_path, monkeypatch)


def _origin(repo: Path) -> Path:
    return repo.parent / "origin.git"


def _origin_branches(repo: Path) -> list[str]:
    return _git(_origin(repo), "for-each-ref", "--format=%(refname:short)").splitlines()


def _commit_to_origin(repo: Path, branch: str, filename: str, start: str = "main") -> str:
    """Add a commit to *branch* on origin from another clone; return its SHA."""
    other = Path(tempfile.mkdtemp(dir=repo.parent))
    _git(other, "clone", str(_origin(repo)), ".")
    _git(other, "checkout", "-B", branch, f"origin/{start}")
    (other / filename).write_text("from elsewhere\n")
    _git(other, "add", ".")
    _git(other, "commit", "-m", f"add {filename}")
    _git(other, "push", "origin", branch)
    return _git(other, "rev-parse", "HEAD")


def _cfg(repo: Path, **kwargs) -> AutoLoopConfig:
    return AutoLoopConfig(repo="acme-corp/widget", project_dir=str(repo), **kwargs)


def _edit(worktree: Path) -> None:
    (worktree / "app.txt").write_text("upgraded\n")
    (worktree / "new").mkdir()
    (worktree / "new" / "file.txt").write_text("created\n")


def _open(repo: Path, apply_changes=_edit, **cfg_kwargs) -> str | None:
    return open_repo_pr(_cfg(repo, **cfg_kwargs), BRANCH, MESSAGE, TITLE, BODY, apply_changes)


def _assert_cleaned_up(repo: Path) -> None:
    worktrees = _git(repo, "worktree", "list", "--porcelain").splitlines()
    assert [w for w in worktrees if w.startswith("worktree ")] == [f"worktree {repo.resolve()}"]
    assert _git(repo, "branch", "--list", BRANCH) == ""
    assert list((repo.parent / "temp").iterdir()) == []


def _option(cmd: list[str], name: str) -> str:
    return cmd[cmd.index(name) + 1]


# --- Success ---


def test_pushes_one_commit_and_opens_pr(repo, commands):
    assert _open(repo) == PR_URL

    origin = _origin(repo)
    assert _git(origin, "log", "--format=%B", f"main..{BRANCH}") == MESSAGE
    assert _git(origin, "rev-list", "--count", f"main..{BRANCH}") == "1"
    changed = _git(origin, "diff", "--name-only", "main", BRANCH).splitlines()
    assert changed == ["app.txt", "new/file.txt"]
    assert _git(origin, "show", f"{BRANCH}:app.txt") == "upgraded"
    assert _git(origin, "show", f"{BRANCH}:new/file.txt") == "created"

    (create,) = commands.ran("gh pr create")
    assert _option(create, "--title") == TITLE
    assert _option(create, "--body") == BODY
    assert _option(create, "--base") == "main"
    assert _option(create, "--head") == BRANCH
    assert _option(create, "--repo") == "acme-corp/widget"
    _assert_cleaned_up(repo)


def test_uses_cwd_without_project_dir(repo, commands, monkeypatch):
    monkeypatch.chdir(repo)
    cfg = AutoLoopConfig(repo="acme-corp/widget")
    assert open_repo_pr(cfg, BRANCH, MESSAGE, TITLE, BODY, _edit) == PR_URL
    assert BRANCH in _origin_branches(repo)


def test_starts_from_origin_default_branch(repo, commands):
    _git(repo, "checkout", "-b", "local-work")
    (repo / "local.txt").write_text("local only\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "local-only commit")
    local_commit = _git(repo, "rev-parse", "HEAD")

    _open(repo)

    origin = _origin(repo)
    assert local_commit not in _git(origin, "rev-list", BRANCH).splitlines()
    assert "local.txt" not in _git(origin, "ls-tree", "-r", "--name-only", BRANCH).splitlines()


@pytest.mark.parametrize("single_branch", [False, True])
def test_fetches_default_branch_first(repo, commands, single_branch):
    if single_branch:
        # A clone that only tracks another branch doesn't update origin/main on a plain fetch.
        _git(repo, "config", "remote.origin.fetch", "+refs/heads/dev:refs/remotes/origin/dev")
    latest = _commit_to_origin(repo, "main", "later.txt")
    assert _git(repo, "rev-parse", "origin/main") != latest

    _open(repo)

    assert _git(_origin(repo), "rev-parse", f"{BRANCH}^") == latest


def test_uses_configured_default_branch(repo, commands):
    trunk = _commit_to_origin(repo, "trunk", "trunk.txt")

    assert _open(repo, default_branch="trunk") == PR_URL

    assert _git(_origin(repo), "rev-parse", f"{BRANCH}^") == trunk
    assert _option(commands.ran("gh pr create")[0], "--base") == "trunk"


# --- Main checkout ---


@pytest.mark.parametrize("fails", [False, True], ids=["success", "failure"])
def test_main_checkout_is_untouched(repo, commands, fails):
    _git(repo, "checkout", "-b", "local-work")
    (repo / "staged.txt").write_text("staged\n")
    _git(repo, "add", "staged.txt")
    (repo / "app.txt").write_text("modified\n")
    (repo / "untracked.txt").write_text("untracked\n")

    def snapshot():
        files = {p.name: p.read_text() for p in repo.iterdir() if p.is_file()}
        return (
            _git(repo, "branch", "--show-current"),
            _git(repo, "rev-parse", "HEAD"),
            _git(repo, "status", "--porcelain"),
            files,
            _git(_origin(repo), "rev-parse", "main"),
        )

    before = snapshot()
    if fails:
        commands.replies["gh pr create"] = {"returncode": 1, "stderr": "HTTP 502"}
        with pytest.raises(RepoPRError):
            _open(repo)
    else:
        assert _open(repo) == PR_URL
    assert snapshot() == before


# --- Failures ---


def test_callback_error_propagates_and_cleans_up(repo, commands):
    def fail(worktree):
        _edit(worktree)
        raise ValueError("bad template")

    with pytest.raises(ValueError, match="bad template"):
        _open(repo, fail)
    _assert_cleaned_up(repo)
    assert _origin_branches(repo) == ["main"]
    assert not commands.ran("gh pr create")


@pytest.mark.parametrize("stream", [">&2", ""], ids=["stderr", "stdout"])
def test_failed_commit(repo, commands, stream):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\necho 'hook said no' {stream}\nexit 1\n")
    hook.chmod(0o755)

    with pytest.raises(RepoPRError, match="git commit failed.*hook said no"):
        _open(repo)
    _assert_cleaned_up(repo)
    assert _origin_branches(repo) == ["main"]


def test_failed_push_includes_stderr(repo, commands):
    hook = _origin(repo) / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho 'quota exceeded' >&2\nexit 1\n")
    hook.chmod(0o755)

    with pytest.raises(RepoPRError, match="quota exceeded") as exc:
        _open(repo)
    assert "gh auth refresh" not in str(exc.value)
    _assert_cleaned_up(repo)
    assert not commands.ran("gh pr create")


@pytest.mark.parametrize("actor", ["an OAuth App", "a Personal Access Token"])
def test_push_without_workflow_scope(repo, commands, actor):
    stderr = SCOPE_STDERR.format(branch=BRANCH, actor=actor)
    commands.replies["git push"] = {"returncode": 1, "stderr": stderr}

    with pytest.raises(RepoPRError) as exc:
        _open(repo)
    assert "gh auth refresh -s workflow" in str(exc.value)
    assert "refusing to allow" in str(exc.value)
    _assert_cleaned_up(repo)


def test_failed_pr_create(repo, commands):
    commands.replies["gh pr create"] = {"returncode": 1, "stderr": "HTTP 502: Bad Gateway"}

    with pytest.raises(RepoPRError, match="HTTP 502: Bad Gateway") as exc:
        _open(repo)
    # The pushed branch stays on origin, so the error has to say so.
    assert f"Branch {BRANCH} was pushed to origin" in str(exc.value)
    _assert_cleaned_up(repo)


def test_pr_create_without_url_is_an_error(repo, commands):
    commands.replies["gh pr create"] = {"stdout": "\n"}
    with pytest.raises(RepoPRError, match="printed no URL"):
        _open(repo)
    _assert_cleaned_up(repo)


@pytest.mark.parametrize("command", ["git fetch", "git worktree add"])
def test_failed_setup_never_calls_callback(repo, commands, command):
    commands.replies[command] = {"returncode": 128, "stderr": "fatal: disk on fire"}
    called = []

    with pytest.raises(RepoPRError, match="fatal: disk on fire"):
        _open(repo, called.append)
    assert called == []
    _assert_cleaned_up(repo)


def test_missing_gh_is_reported(repo, monkeypatch):
    def run(cmd, **kwargs):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RepoPRError, match="could not run gh pr list"):
        _open(repo)


def _damage(worktree: Path) -> None:
    """Empty the worktree, .git file included, so git refuses to remove it, then fail."""
    for path in worktree.iterdir():
        path.unlink()
    raise ValueError("bad template")


def test_damaged_worktree_is_removed(repo, commands, caplog):
    with caplog.at_level(logging.WARNING), pytest.raises(ValueError, match="bad template"):
        _open(repo, _damage)
    assert len(commands.ran("git worktree remove")) == 2
    assert caplog.text == ""
    _assert_cleaned_up(repo)


def test_cleanup_failure_does_not_hide_the_error(repo, commands, caplog):
    commands.replies["git worktree remove"] = {"returncode": 1, "stderr": "cannot remove"}
    commands.replies["git branch -D"] = {"returncode": 1, "stderr": "cannot delete"}

    with caplog.at_level(logging.WARNING), pytest.raises(ValueError, match="bad template"):
        _open(repo, _damage)
    assert "cannot remove" in caplog.text
    assert "cannot delete" in caplog.text


# --- Open pull request lookup ---


def test_open_pr_is_returned_without_any_work(repo, commands):
    prs = [{"url": PR_URL, "isCrossRepository": False}]
    commands.replies["gh pr list"] = {"stdout": json.dumps(prs)}
    called = []

    assert _open(repo, called.append) == PR_URL

    assert called == []
    (lookup,) = commands.calls
    assert _option(lookup, "--head") == BRANCH
    assert _option(lookup, "--state") == "open"
    assert _option(lookup, "--repo") == "acme-corp/widget"


def test_open_pr_from_a_fork_is_ignored(repo, commands):
    prs = [{"url": "https://github.com/fork/widget/pull/1", "isCrossRepository": True}]
    commands.replies["gh pr list"] = {"stdout": json.dumps(prs)}
    assert _open(repo) == PR_URL
    assert len(commands.ran("gh pr create")) == 1


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ({"returncode": 1, "stderr": "HTTP 401: Bad credentials"}, "HTTP 401: Bad credentials"),
        ({"stdout": "not json"}, "could not read gh pr list output"),
        ({"stdout": '{"message": "oops"}'}, "could not read gh pr list output"),
    ],
    ids=["exit-code", "invalid-json", "unexpected-json"],
)
def test_failed_lookup_is_an_error(repo, commands, reply, error):
    commands.replies["gh pr list"] = reply
    called = []

    with pytest.raises(RepoPRError, match=error):
        _open(repo, called.append)
    assert called == []
    assert not commands.ran("git push")
    assert _origin_branches(repo) == ["main"]


# --- No changes ---


@pytest.mark.parametrize("remote_branch_exists", [False, True])
def test_no_change_returns_none(repo, commands, remote_branch_exists):
    if remote_branch_exists:
        _commit_to_origin(repo, BRANCH, "old.txt")

    def rewrite_same_content(worktree):
        (worktree / "app.txt").write_text("original\n")

    assert _open(repo, rewrite_same_content) is None

    for command in ("git commit", "git push", "gh pr create"):
        assert not commands.ran(command)
    _assert_cleaned_up(repo)


# --- Branches that already exist ---


@pytest.mark.parametrize("fast_forward", [False, True])
def test_existing_remote_branch_is_not_overwritten(repo, commands, fast_forward):
    if fast_forward:
        _git(repo, "push", "origin", f"main:refs/heads/{BRANCH}")
        _commit_to_origin(repo, "main", "later.txt")
    else:
        _commit_to_origin(repo, BRANCH, "old.txt")
    before = _git(_origin(repo), "rev-parse", BRANCH)

    with pytest.raises(RepoPRError, match=BRANCH):
        _open(repo)

    assert _git(_origin(repo), "rev-parse", BRANCH) == before
    assert not commands.ran("gh pr create")
    _assert_cleaned_up(repo)


def test_remote_branch_created_meanwhile_is_not_overwritten(repo, commands):
    # The branch appears after the check, so only the push itself can refuse.
    commands.replies["git ls-remote"] = {"stdout": ""}
    existing = _commit_to_origin(repo, BRANCH, "old.txt")

    with pytest.raises(RepoPRError, match=f"could not push branch {BRANCH}"):
        _open(repo)
    assert _git(_origin(repo), "rev-parse", BRANCH) == existing
    _assert_cleaned_up(repo)


def test_existing_local_branch_is_kept(repo, commands):
    _git(repo, "checkout", "-b", BRANCH)
    (repo / "mine.txt").write_text("mine\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "my work")
    mine = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "main")
    called = []

    with pytest.raises(RepoPRError, match=f"local branch {BRANCH} already exists"):
        _open(repo, called.append)

    assert _git(repo, "rev-parse", BRANCH) == mine
    assert called == []
    assert _origin_branches(repo) == ["main"]


def test_local_branch_created_meanwhile_is_kept(repo, commands):
    # The branch appears after the check, so creating ours fails and cleanup must not delete it.
    commands.replies["git for-each-ref"] = {"stdout": ""}
    _git(repo, "branch", BRANCH)

    with pytest.raises(RepoPRError, match=BRANCH):
        _open(repo)
    assert _git(repo, "branch", "--list", BRANCH) != ""

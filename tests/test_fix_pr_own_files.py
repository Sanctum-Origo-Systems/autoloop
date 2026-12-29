"""fix-pr commits only what it changed or created itself (#749).

Real git repos with a local bare origin. Only gh and Claude are fakes.
"""

import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from autoloop.fix_pr import fix_pr
from tests.test_fix_pr import _build_repo, _cfg, _ctx, _fake_pr_info, _git

PRIVATE = {
    "notes.txt": "private — über\n",
    "drafts/plan.txt": "private plan\n",
    ".env.local": "EXAMPLE=1\n",
}


class World:
    """A PR that is up to date and has a failing check, and a folder with private files."""

    def __init__(self, tmp_path, isolation):
        self.repo = _build_repo(
            tmp_path, {"fox.txt": "fox"}, [("feat: cat", {"cat.txt": "cat"})], {"dog.txt": "dog"}
        )
        self.ctx = _ctx(self.repo)
        self.ctx.worktree_dir = tmp_path / "worktrees"
        self.isolation = isolation
        self.folder = self.repo
        if isolation == "worktree":
            self.folder = self.ctx.worktree_dir / "pr"
            _git(self.repo, "worktree", "add", "--detach", str(self.folder))
        self.commits = False
        self.stage = None
        self.pushed_before = _git(tmp_path / "origin.git", "rev-parse", "pr")

    def write_private(self, **more):
        for name, text in {**PRIVATE, **more}.items():
            path = self.folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def claude(self, *args, repo_dir, **kwargs):
        """Fix the check with a new file and an edit, and maybe stage and commit them too."""
        (repo_dir / "fixed.txt").write_text("fixed\n")
        (repo_dir / "drafts").mkdir(exist_ok=True)
        (repo_dir / "drafts" / "fixed — neu.txt").write_text("next to a private file\n")
        (repo_dir / "cat.txt").write_text("a better cat\n")
        if self.stage:
            _git(repo_dir, "add", *self.stage)
        if self.commits:
            _git(repo_dir, "commit", "-m", "fix: what Claude calls it")
        return SimpleNamespace(success=True)

    def fix(self, findings=None):
        comments = []
        with (
            patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info(branch="pr")),
            patch("autoloop.claude_runner.run_claude", self.claude),
            patch("autoloop.fix_pr.post_pr_comment", side_effect=lambda *a: comments.append(a[2])),
        ):
            cfg = _cfg(implement_isolation=self.isolation, verify_cmd="test -f fixed.txt")
            result = fix_pr(self.ctx, 42, cfg, findings)
        return result, comments

    def pushed(self, *args) -> str:
        return _git(self.repo.parent / "origin.git", *args)

    def pushed_files(self) -> set[str]:
        """Every file in any commit on the PR's branch."""
        out = self.pushed("log", "--format=", "--name-only", "-z", "--no-renames", "pr")
        return set(out.replace("\n", "\0").split("\0")) - {""}


@pytest.fixture(params=["off", "worktree"])
def world(request, tmp_path, monkeypatch):
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "Test Bot")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "bot@example.com")
    return World(tmp_path, request.param)


OWN = {"fixed.txt", "drafts/fixed — neu.txt", "cat.txt"}


@pytest.mark.parametrize("commits", [False, True], ids=["claude-edits", "claude-commits"])
@pytest.mark.parametrize("stage", [None, ["-A"], ["fixed.txt"]], ids=str)
@pytest.mark.parametrize("findings", [None, "- fix the cat"])
def test_private_files_stay_out_of_the_pull_request(world, stage, commits, findings):
    """Regression: `git add -A` put them into the commit, and the push made them public."""
    if commits and not stage:
        pytest.skip("nothing to commit")
    world.write_private()
    world.stage, world.commits = stage, commits

    result, [comment] = world.fix(findings)

    assert result is True and "Successfully" in comment
    files = world.pushed_files()
    assert files & {*PRIVATE} == set()
    assert OWN <= files
    assert world.pushed("show", "pr:cat.txt") == "a better cat"
    for name, text in PRIVATE.items():
        assert (world.folder / name).read_text(encoding="utf-8") == text
        assert name not in comment
    # Also not in an object that a push took along.
    objects = world.pushed("rev-list", "--objects", "--all")
    assert "notes.txt" not in objects
    assert _git(world.folder, "status", "--porcelain", "-uall").count("??") == len(PRIVATE)


def test_message_of_claudes_commit_is_kept(world):
    world.write_private()
    world.stage, world.commits = ["-A"], True
    world.fix()
    assert world.pushed("log", "-1", "--format=%s", "pr") == "fix: what Claude calls it"


def test_commit_without_private_files_is_not_rewritten(world):
    world.stage, world.commits = ["-A"], True
    world.fix()
    assert world.pushed("log", "-1", "--format=%s", "pr") == "fix: what Claude calls it"
    assert OWN <= world.pushed_files()


def test_a_commit_with_only_private_files_leaves_no_commit(world):
    world.write_private(**{"fixed.txt": "already here, so the checks pass\n"})

    def claude(*args, repo_dir, **kwargs):
        _git(repo_dir, "add", "-A")
        _git(repo_dir, "commit", "-m", "fix: nothing")
        return SimpleNamespace(success=True)

    world.claude = claude
    result, _ = world.fix("- please look")
    assert result is True
    assert "fixed.txt" not in world.pushed_files()
    assert world.pushed("log", "-1", "--format=%s", "pr") == "feat: cat"


@pytest.mark.parametrize("how", ["ignore-file", "ignore-file, commits", "force", "force, commits"])
def test_ignored_file_stays_out_too(world, how):
    """Claude can change .gitignore, or add an ignored file by force."""
    (world.repo / ".git" / "info" / "exclude").write_text("*.log\n")
    _git(world.folder, "checkout", "--quiet", "--detach", "pr")
    world.write_private(**{"secret.env": "EXAMPLE=1\n", "run.log": "log\n"})
    exclude = world.repo / ".git" / "info" / "exclude"
    exclude.write_text("*.log\nsecret.env\n")

    def claude(*args, repo_dir, **kwargs):
        (repo_dir / "fixed.txt").write_text("fixed\n")
        exclude.write_text("")
        _git(repo_dir, "add", *(["-A"] if "ignore" in how else ["-f", "secret.env", "fixed.txt"]))
        if "commits" in how:
            _git(repo_dir, "commit", "-m", "fix: all of it")
        return SimpleNamespace(success=True)

    world.claude = claude
    assert world.fix()[0] is True
    assert world.pushed_files() & {"secret.env", "run.log", *PRIVATE} == set()
    assert "fixed.txt" in world.pushed_files()
    assert (world.folder / "secret.env").exists()


def test_repo_inside_is_not_committed(world):
    def claude(*args, repo_dir, **kwargs):
        (repo_dir / "fixed.txt").write_text("fixed\n")
        _git(repo_dir, "init", "inner")
        (repo_dir / "inner" / "a.txt").write_text("a\n")
        return SimpleNamespace(success=True)

    world.claude = claude
    assert world.fix()[0] is True
    assert "fixed.txt" in world.pushed_files() and "inner" not in world.pushed_files()


@pytest.mark.parametrize("staged", [False, True])
def test_uncommitted_edit_from_before_stops_the_run(world, capsys, staged):
    (world.folder / "fox.txt").write_text("half done\n")
    if staged:
        _git(world.folder, "add", "fox.txt")
    before = [_git(world.folder, *a.split()) for a in ("status", "rev-parse HEAD", "stash list")]

    result, comments = world.fix()

    assert result is False
    assert "fox.txt" in capsys.readouterr().out
    # A file name can be private too, so the public pull request gets no comment about it.
    assert comments == []
    after = [_git(world.folder, *a.split()) for a in ("status", "rev-parse HEAD", "stash list")]
    assert after == before
    assert (world.folder / "fox.txt").read_text() == "half done\n"
    assert world.pushed("rev-parse", "pr") == world.pushed_before


def test_nothing_starts_if_git_cannot_say_what_is_uncommitted(world, capsys):
    index = _git(world.folder, "rev-parse", "--path-format=absolute", "--git-path", "index")
    with open(index, "wb") as file:
        file.write(b"garbage")
    assert world.fix() == (False, [])
    assert "Could not tell what is uncommitted" in capsys.readouterr().out
    assert world.pushed("rev-parse", "pr") == world.pushed_before


def test_only_known_places_add_everything():
    """`git add -A` takes along whatever lies in the folder."""
    import autoloop

    source = autoloop.__path__[0]
    cmd = ["grep", "-rnE", '"add",.*"(-A|--all|\\.)"', "--include=*.py", source]
    found = subprocess.run(cmd, capture_output=True, text=True).stdout.splitlines()
    # A temporary worktree of the default branch, with nobody else's files in it.
    assert [line.removeprefix(source + "/").split(":")[0] for line in found] == ["repo_pr.py"]


@pytest.mark.parametrize("how", ["checks still fail", "claude fails", "error"])
def test_failed_run_does_not_leave_a_private_file_for_the_next_one(world, monkeypatch, how):
    """Claude commits everything, and the run fails. The next run pushes the branch."""
    world.write_private()

    def claude(*args, repo_dir, **kwargs):
        (repo_dir / "half.txt").write_text("half fixed\n")
        _git(repo_dir, "add", "-A")
        _git(repo_dir, "commit", "-m", "fix: half of it")
        if how == "error":
            raise subprocess.TimeoutExpired("claude", 1)
        return SimpleNamespace(success=how != "claude fails")

    good = world.claude
    monkeypatch.setattr(world, "claude", claude)
    assert world.fix()[0] is False
    assert world.pushed("rev-parse", "pr") == world.pushed_before

    monkeypatch.setattr(world, "claude", good)
    assert world.fix("- fix the cat")[0] is True

    assert world.pushed_files() & {*PRIVATE} == set()
    assert {"half.txt", *OWN} <= world.pushed_files()
    assert (world.folder / "notes.txt").exists()

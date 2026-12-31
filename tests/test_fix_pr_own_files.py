"""fix-pr commits only what it changed or created itself (#749).

Real git repos with a local bare origin. Only gh and Claude are fakes.
"""

import os
import signal
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from autoloop import fix_pr as fix_pr_module
from autoloop.fix_pr import fix_pr
from autoloop.private_files import PrivateFiles, PrivateFilesError, shown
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
        self.verify_cmd = "test -f fixed.txt"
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
        return SimpleNamespace(success=True, error="")

    def fix(self, findings=None):
        comments = []
        with (
            patch("autoloop.fix_pr.get_pr_info", return_value=_fake_pr_info(branch="pr")),
            patch("autoloop.claude_runner.run_claude", self.claude),
            patch("autoloop.fix_pr.post_pr_comment", side_effect=lambda *a: comments.append(a[2])),
        ):
            cfg = _cfg(implement_isolation=self.isolation, verify_cmd=self.verify_cmd)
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
    # rmtree deletes by bare name, which conftest's WriteGuard takes as relative to the cwd.
    monkeypatch.chdir(tmp_path)
    return World(tmp_path, request.param)


def _is_stop(world, outcome) -> bool:
    """True if the run stopped. Only from AutoLoop's own worktree, that is posted."""
    result, comments = outcome
    posted = [comment for comment in comments if "Stopped before it changed anything" in comment]
    return result is False and comments == posted and bool(posted) == (world.isolation != "off")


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
        return SimpleNamespace(success=True, error="")

    world.claude = claude
    result, _ = world.fix("- please look")
    assert result is False
    assert "fixed.txt" not in world.pushed_files()
    assert _git(world.repo, "log", "-1", "--format=%s", "pr") == "feat: cat"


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
        return SimpleNamespace(success=True, error="")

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
        return SimpleNamespace(success=True, error="")

    world.claude = claude
    assert world.fix()[0] is True
    assert "fixed.txt" in world.pushed_files() and "inner" not in world.pushed_files()


@pytest.mark.parametrize("staged", [False, True])
def test_uncommitted_edit_from_before_stops_the_run(world, capsys, staged):
    (world.folder / "fox.txt").write_text("half done\n")
    if staged:
        _git(world.folder, "add", "fox.txt")
    before = [_git(world.folder, *a.split()) for a in ("status", "rev-parse HEAD", "stash list")]

    outcome = world.fix()

    assert _is_stop(world, outcome)
    assert "fox.txt" in capsys.readouterr().out
    # A file name can be private too, so it isn't in a comment on the public pull request.
    assert "fox.txt" not in "".join(outcome[1])
    after = [_git(world.folder, *a.split()) for a in ("status", "rev-parse HEAD", "stash list")]
    assert after == before
    assert (world.folder / "fox.txt").read_text() == "half done\n"
    assert world.pushed("rev-parse", "pr") == world.pushed_before


@pytest.mark.parametrize("name", ["fox.txt", "new.txt"])
def test_edit_that_is_only_staged_stops_the_run(world, monkeypatch, capsys, name):
    """Regression: Claude's commit took along a file that was changed back or deleted later."""
    monkeypatch.setattr("autoloop.fix_pr.is_behind_main", lambda *args: False)
    world.commits, world.stage = True, ["fixed.txt"]
    path = world.folder / name
    old = path.read_text() if path.exists() else None
    path.write_text("half done\n")
    _git(world.folder, "add", name)
    path.unlink() if old is None else path.write_text(old)
    before = [_git(world.folder, *a.split()) for a in ("status", "diff --cached", "stash list")]

    outcome = world.fix("The cat could be better.")

    assert world.pushed("rev-parse", "pr") == world.pushed_before
    assert _is_stop(world, outcome)
    assert name in capsys.readouterr().out
    after = [_git(world.folder, *a.split()) for a in ("status", "diff --cached", "stash list")]
    assert after == before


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
        return SimpleNamespace(success=how != "claude fails", error="")

    good = world.claude
    monkeypatch.setattr(world, "claude", claude)
    assert world.fix()[0] is False
    assert world.pushed("rev-parse", "pr") == world.pushed_before

    monkeypatch.setattr(world, "claude", good)
    assert world.fix("- fix the cat")[0] is True

    assert world.pushed_files() & {*PRIVATE} == set()
    assert {"half.txt", *OWN} <= world.pushed_files()
    assert (world.folder / "notes.txt").exists()


# --- Found in testing ---


def _claude(world, *steps, success=True):
    """Make Claude fix the check, and run each step: git arguments, or a function."""

    def claude(*args, repo_dir, **kwargs):
        (repo_dir / "fixed.txt").write_text("fixed\n")
        for step in steps:
            if callable(step):
                step(repo_dir)
            else:
                _git(repo_dir, *step.split())
        return SimpleNamespace(success=success, error="")

    world.claude = claude


def _pushed_content(world) -> list[str]:
    """The content of every file in the remote, whether or not a branch still has it."""
    objects = world.pushed("cat-file", "--batch-all-objects", "--batch-check").splitlines()
    return [
        world.pushed("cat-file", "blob", line.split()[0]) for line in objects if " blob " in line
    ]


def _assert_private(world, **more):
    """Nothing private is in any object of the remote, and all of it is still in the folder."""
    texts = {**PRIVATE, **more}
    pushed = _pushed_content(world)
    for name, text in texts.items():
        assert text.strip() not in pushed, name
        assert (world.folder / name).read_text(encoding="utf-8") == text
    names = world.pushed("log", "--all", "--format=", "--name-only", "--no-renames", "-m")
    assert not {*texts} & {*names.splitlines()}


def _kill(*args):
    """Stand-in for SIGKILL: ends the process without any clean-up. See `_run_killed`."""
    os._exit(9)


def _run_killed(world, findings=None):
    """Run fix-pr in a process of its own that dies on the way.

    A fork copies only one thread. pytest's workers have several, so it could wait for a lock
    forever. The alarm then ends it, and the test fails instead of hanging.
    """
    pid = os.fork()
    if pid == 0:
        try:
            signal.signal(signal.SIGALRM, signal.SIG_DFL)
            signal.alarm(120)
            world.fix(findings)
        finally:
            os._exit(0)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9


def test_file_that_was_only_in_the_history_is_not_pushed(world):
    """Regression: the end state was clean, but both commits were pushed."""
    world.write_private()
    add = "add fixed.txt notes.txt"
    _claude(world, add, "commit -m first", "rm --cached notes.txt", "commit -m second")
    assert world.fix()[0] is True
    _assert_private(world)
    assert "fixed.txt" in world.pushed_files()


def _conflicting_world(world):
    """Make the PR conflict with the default branch in cat.txt."""
    _git(world.repo, "checkout", "--quiet", "main")
    (world.repo / "cat.txt").write_text("a cat from elsewhere\n")
    _git(world.repo, "add", "cat.txt")
    _git(world.repo, "commit", "-m", "another cat")
    _git(world.repo, "push", "origin", "main")
    if world.isolation == "worktree":
        _git(world.folder, "checkout", "--quiet", "--detach", "main")


@pytest.mark.parametrize(
    "steps",
    [
        ["add -A"],
        ["add -A", "commit -m by-itself"],
        ["add -A", "-c core.editor=true rebase --continue"],
        ["add -A", "mv notes.txt other.txt"],
    ],
    ids=str,
)
def test_refused_conflict_resolution_keeps_private_files(world, capsys, steps):
    """Regression: aborting the rebase deleted every file that Claude had staged."""
    _conflicting_world(world)
    world.write_private()
    _claude(world, "checkout --theirs cat.txt", *steps)

    result, [comment] = world.fix()

    assert result is False
    _assert_private(world)
    assert world.pushed("rev-parse", "pr") == world.pushed_before
    assert _git(world.repo, "rev-parse", "pr") == world.pushed_before
    # The comment is public.
    assert "notes.txt" not in comment
    if steps == ["add -A"]:
        assert "notes.txt" in capsys.readouterr().out


def _track_env_in_pr(world, text="FROM_PR=1\n"):
    """`.env` is ignored on the default branch, and tracked on the PR's branch."""
    _git(world.repo, "checkout", "--quiet", "main")
    (world.repo / ".gitignore").write_text(".env\n")
    _git(world.repo, "add", ".gitignore")
    _git(world.repo, "commit", "-m", "ignore .env")
    _git(world.repo, "push", "origin", "main")
    _git(world.repo, "checkout", "--quiet", "pr")
    (world.repo / ".env").write_text(text)
    _git(world.repo, "add", "-f", ".env")
    _git(world.repo, "commit", "-m", "feat: track .env")
    _git(world.repo, "push", "origin", "pr")
    _git(world.repo, "checkout", "--quiet", "main")
    if world.isolation == "worktree":
        _git(world.folder, "checkout", "--quiet", "--detach", "main")
    world.pushed_before = world.pushed("rev-parse", "pr")


def _edit_env(repo_dir):
    (repo_dir / ".env").write_text("FROM_PR=2\n")


@pytest.mark.parametrize("steps", [[], ["add -A", "commit -m fix"]], ids=["edits", "commits"])
def test_file_that_the_pr_tracks_is_not_private(world, steps):
    """Regression: the pushed commit deleted `.env`, because the default branch ignores it."""
    _track_env_in_pr(world)
    (world.folder / ".env").write_text("FROM_PR=1\n")
    world.write_private()
    _claude(world, _edit_env, *steps)
    assert world.fix()[0] is True
    _assert_private(world)
    assert world.pushed("show", "pr:.env") == "FROM_PR=2"
    assert (world.folder / ".env").exists()


def test_different_file_of_a_name_that_the_pr_tracks_stops_the_run(world, capsys):
    """git overwrites an ignored file at a checkout without asking."""
    _track_env_in_pr(world)
    world.write_private(**{".env": "OF_THE_PERSON=1\n"})
    assert _is_stop(world, world.fix())
    assert ".env" in capsys.readouterr().out
    assert (world.folder / ".env").read_text() == "OF_THE_PERSON=1\n"
    assert world.pushed("rev-parse", "pr") == world.pushed_before


@pytest.mark.parametrize("branch_first", [None, "checkout --detach", "checkout -b elsewhere"])
def test_commits_of_a_killed_run_are_not_pushed(world, capsys, branch_first):
    """Regression: the next run took them for a part of the branch."""
    world.write_private()
    steps = [branch_first] if branch_first else []
    _claude(world, *steps, "add -A", "commit -m half-of-it", _kill)
    _run_killed(world)
    capsys.readouterr()

    _claude(world)
    assert _is_stop(world, world.fix())

    assert "half-of-it" in capsys.readouterr().out
    _assert_private(world)
    assert world.pushed("rev-parse", "pr") == world.pushed_before

    # The advice that is printed works, and loses nothing.
    _git(world.folder, "checkout", "-B", "pr", "origin/pr")
    result, [comment] = world.fix()
    assert result is True, comment
    _assert_private(world)


@pytest.mark.parametrize("steps", [["add -A"], ["add -A", "commit -m all"]], ids=str)
@pytest.mark.parametrize("before", [True, False], ids=["was-there", "made-by-claude"])
def test_git_repo_inside_is_not_committed_as_a_link(world, steps, before):
    def make_repo(folder):
        _git(folder, "init", "--quiet", "inner")
        (folder / "inner" / "a.txt").write_text("a private repo\n")
        _git(folder / "inner", "add", "a.txt")
        _git(folder / "inner", "commit", "--quiet", "-m", "inner")

    if before:
        make_repo(world.folder)
    world.write_private()
    _claude(world, *([] if before else [make_repo]), *steps)
    assert world.fix()[0] is True
    _assert_private(world)
    assert "fixed.txt" in world.pushed_files() and "inner" not in world.pushed_files()
    assert (world.folder / "inner" / "a.txt").read_text() == "a private repo\n"


def _steps_id(steps):
    return ", ".join(step if isinstance(step, str) else step.__name__ for step in steps)


def _copy(source, target):
    def step(repo_dir):
        (repo_dir / target).write_bytes((repo_dir / source).read_bytes())

    step.__name__ = f"copy {source} {target}"
    return step


def _rename(source, target):
    def step(repo_dir):
        (repo_dir / source).rename(repo_dir / target)

    step.__name__ = f"rename {source} {target}"
    return step


def _fail(repo_dir):
    raise RuntimeError("Claude is gone")


SECRETS = {"secrets/key.txt": "private key\n", "windows.txt": "private\r\nlines\r\n"}


@pytest.mark.parametrize(
    "steps",
    [
        ["add -A", "commit -m a", "rm --cached notes.txt", "commit --amend -m b"],
        ["add -A", "commit --amend -m a"],
        ["add -f -A", "commit -m a", "reset --hard HEAD~1"],
        ["add notes.txt", "mv notes.txt renamed.txt", "commit -m a"],
        [_rename("notes.txt", "renamed.txt")],
        [_rename("secrets/key.txt", "renamed.txt")],
        [_copy("notes.txt", "copy.txt"), "add copy.txt", "commit -m a"],
        [
            _copy("notes.txt", "copy.txt"),
            "add copy.txt",
            "commit -m a",
            "rm copy.txt",
            "commit -m b",
        ],
        [_copy("windows.txt", "copy.txt"), "-c core.autocrlf=input add copy.txt", "commit -m a"],
        ["stash -a"],
        ["add -f -A", "stash"],
        ["add -f -A", "reset --hard"],
        ["clean -fdx"],
        ["checkout --detach", "add -A", "commit -m a"],
        ["checkout -b other", "add -A", "commit -m a", "checkout pr", "merge --no-ff other"],
        ["checkout -b other", "add -A", "commit -m a", "checkout pr", "merge --no-commit other"],
        ["add -f -A", "commit -m a", _fail],
        ["add -f -A", _fail],
    ],
    ids=_steps_id,
)
def test_whatever_claude_does_private_files_stay_private_and_in_place(world, steps):
    """The run may fail, but neither it nor the next one publishes or loses anything."""
    (world.repo / ".git" / "info" / "exclude").write_text("secrets/\n")
    world.write_private(**SECRETS)
    # `merge --no-commit` with something to merge needs a real merge.
    _claude(world, *(f"{s} --no-ff" if str(s).startswith("merge --no-c") else s for s in steps))
    world.fix()
    _assert_private(world, **{**SECRETS, "windows.txt": "private\nlines\n"})
    assert (world.folder / "windows.txt").read_bytes() == b"private\r\nlines\r\n"
    assert "private\nlines" not in _pushed_content(world)

    _claude(world)
    world.fix()
    _assert_private(world, **{**SECRETS, "windows.txt": "private\nlines\n"})


class _GitBreaks:
    """Stand-in for subprocess.run in which one git command of fix-pr fails, or ends the run."""

    def __init__(self, words, act):
        self.words, self.act, self.run, self.hits = words, act, subprocess.run, 0

    def __call__(self, cmd, **kwargs):
        # The commands of the tests themselves use check=True.
        command = " ".join(cmd[1:])
        is_hit = cmd[0] == "git" and command.startswith(self.words) and command != "rebase --abort"
        if is_hit and not kwargs.get("check"):
            self.hits += 1
            if self.act is _kill:
                _kill()
            return subprocess.CompletedProcess(cmd, 1, "", "no")
        return self.run(cmd, **kwargs)


GIT_STEPS = [
    "ls-files --others --full-name",
    "checkout pr",
    "rebase ",
    "rev-parse HEAD",
    "rev-list HEAD ^",
    "diff-tree",
    "cat-file --batch-check=",
    "reset --soft",
    "diff-index",
    "update-index",
    "commit",
    "add",
    "push",
    "checkout main",
]


@pytest.mark.parametrize("world", ["off"], indirect=True)
@pytest.mark.parametrize("words", GIT_STEPS)
def test_failing_git_command_publishes_and_loses_nothing(world, monkeypatch, words):
    world.write_private()
    _claude(world, "add -A", "commit -m a", "rm --cached notes.txt", "commit -m b")
    broken = _GitBreaks(words, None)
    with monkeypatch.context() as patched:
        patched.setattr(subprocess, "run", broken)
        world.fix()
    assert broken.hits
    _assert_private(world)
    world.fix()
    _assert_private(world)


@pytest.mark.parametrize("world", ["off"], indirect=True)
@pytest.mark.parametrize("words", GIT_STEPS)
def test_run_killed_at_a_git_command_publishes_and_loses_nothing(world, monkeypatch, words):
    world.write_private()
    _claude(world, "add -A", "commit -m a", "rm --cached notes.txt", "commit -m b")
    with monkeypatch.context() as patched:
        patched.setattr(subprocess, "run", _GitBreaks(words, _kill))
        _run_killed(world)
    _assert_private(world)
    _claude(world)
    world.fix()
    _assert_private(world)


def test_file_that_a_killed_run_left_in_the_stash_comes_back(world, capsys):
    world.write_private()
    _claude(world, "stash -u", _kill)
    _run_killed(world)
    assert not (world.folder / "notes.txt").exists()
    _claude(world)
    world.fix()
    assert "Put back untracked files that were gone" in capsys.readouterr().out
    _assert_private(world)


@pytest.mark.parametrize("step", ["rename", "delete"])
@pytest.mark.parametrize("killed", [False, True])
def test_file_that_is_gone_from_an_ignored_folder_comes_back(world, step, killed):
    """The folder is still there, so nothing but the missing file says that something is wrong."""
    (world.repo / ".git" / "info" / "exclude").write_text("secrets/\n")
    texts = {"secrets/key.txt": "private key\n", "secrets/other.txt": "another private key\n"}
    world.write_private(**texts)

    def take(folder):
        key = folder / "secrets" / "key.txt"
        key.rename(folder / "x.txt") if step == "rename" else key.unlink()

    _claude(world, take, *([_kill] if killed else []))
    if killed:
        _run_killed(world)
        _claude(world)
    world.fix()
    _assert_private(world, **texts)


def test_edits_of_a_failed_run_continue_in_the_next_one(world):
    """Local commits stop a run, but not the checked ones of a run that failed."""
    world.write_private()
    _claude(world, "add -A", "commit -m half", success=False)
    assert world.fix()[0] is False
    _claude(world)
    assert world.fix("- go on")[0] is True
    assert world.pushed("log", "-1", "--format=%s", "pr") == "half"


def test_own_local_commit_stops_the_run(world, capsys):
    _git(world.repo, "checkout", "--quiet", "pr")
    _git(world.repo, "commit", "--allow-empty", "-m", "not finished")
    _git(world.repo, "checkout", "--quiet", "main")
    tip = _git(world.repo, "rev-parse", "pr")
    assert _is_stop(world, world.fix())
    out = capsys.readouterr().out
    assert "not finished" in out and "git reset origin/pr" in out
    assert _git(world.repo, "rev-parse", "pr") == tip
    assert world.pushed("rev-parse", "pr") == world.pushed_before


def test_failing_look_at_the_local_branch_stops_the_run(world, monkeypatch):
    """An empty answer would mean that there is no local branch with commits of its own."""
    _git(world.repo, "checkout", "--quiet", "pr")
    _git(world.repo, "commit", "--allow-empty", "-m", "not finished")
    _git(world.repo, "checkout", "--quiet", "main")
    monkeypatch.setattr(subprocess, "run", _GitBreaks("for-each-ref", None))
    assert world.fix() == (False, [])
    assert world.pushed("rev-parse", "pr") == world.pushed_before


def test_operation_in_progress_stops_the_run(world, capsys):
    _git(world.folder, "checkout", "--quiet", "--detach", "main")
    _git(world.folder, "merge", "--quiet", "--no-commit", "--no-ff", "pr")
    assert _is_stop(world, world.fix())
    assert "A merge is in progress" in capsys.readouterr().out


def test_main_moves_before_the_rebase(world, monkeypatch):
    """A fetch of another build brings a file after the check that nothing is in the way."""
    (world.repo / ".git" / "info" / "exclude").write_text("secret.env\n")
    _git(world.repo, "checkout", "--quiet", "-b", "newer", "origin/main")
    (world.repo / "secret.env").write_text("public\n")
    _git(world.repo, "add", "-f", "secret.env")
    _git(world.repo, "commit", "-m", "feat: an example")
    _git(world.repo, "checkout", "--quiet", "main")
    world.write_private(**{"secret.env": "EXAMPLE=1\n"})

    look = fix_pr_module._files_of_rebase

    def look_and_fetch(*args):
        files = look(*args)
        _git(world.repo, "update-ref", "refs/remotes/origin/main", "newer")
        return files

    monkeypatch.setattr(fix_pr_module, "_files_of_rebase", look_and_fetch)
    result, [comment] = world.fix()
    assert result is True, comment
    assert (world.folder / "secret.env").read_text() == "EXAMPLE=1\n"


def test_rebase_does_not_overwrite_an_ignored_file(world, capsys):
    """The default branch has a file that is untracked and ignored here."""
    (world.repo / ".git" / "info" / "exclude").write_text("dog.txt\n")
    _git(world.folder, "checkout", "--quiet", "--detach", "pr")
    (world.folder / "dog.txt").write_text("a private dog\n")
    result, [comment] = world.fix()
    assert result is False and "dog.txt" not in comment
    assert "dog.txt" in capsys.readouterr().out
    assert (world.folder / "dog.txt").read_text() == "a private dog\n"


def test_submodule_of_the_branch_is_not_private(world):
    """A gitlink that the branch has can move on."""
    _git(world.repo, "checkout", "--quiet", "pr")
    _git(world.repo, "init", "--quiet", "sub")
    _git(world.repo / "sub", "commit", "--allow-empty", "-m", "one")
    _git(world.repo, "add", "sub")
    _git(world.repo, "commit", "-m", "feat: sub")
    _git(world.repo, "push", "origin", "pr")
    _git(world.repo, "checkout", "--quiet", "main")
    new = _git(world.repo / "sub", "commit-tree", "-m", "two", "HEAD^{tree}")

    def move_on(folder):
        if (folder / "sub" / ".git").exists():
            _git(folder / "sub", "checkout", "--quiet", new)

    _claude(world, move_on, f"update-index --cacheinfo 160000,{new},sub", "commit -m sub")
    assert world.fix()[0] is True
    assert new in world.pushed("ls-tree", "pr", "sub")


def test_change_to_a_private_file_stays_and_the_old_version_is_kept(world, capsys):
    world.write_private()
    _claude(world, lambda folder: (folder / "notes.txt").write_text("changed\n"))
    assert world.fix()[0] is True
    assert (world.folder / "notes.txt").read_text() == "changed\n"
    [kept] = _kept_files(world)
    assert kept.read_text(encoding="utf-8") == PRIVATE["notes.txt"]
    assert str(kept.parent.parent) in capsys.readouterr().out


def test_file_that_a_tool_removed_from_its_own_folder_stays_gone(world):
    """Old files would break a virtual environment that was updated."""
    (world.repo / ".git" / "info" / "exclude").write_text(".venv/\n")
    world.write_private(**{".venv/old.py": "old = 1\n", ".venv/same.py": "same = 1\n"})
    _claude(world, lambda folder: (folder / ".venv" / "old.py").unlink())
    assert world.fix()[0] is True
    assert not (world.folder / ".venv" / "old.py").exists()
    assert (world.folder / ".venv" / "same.py").exists()
    # The second copy is gone at the end.
    left = (world.repo / ".git" / "autoloop-fix-pr").rglob("*")
    assert {path.suffix for path in left} == {".lock"}


def test_two_runs_in_one_folder(world, capsys):
    world.write_private()
    private = PrivateFiles(world.folder)
    assert world.fix() == (False, [])
    assert "another run is working in this folder" in capsys.readouterr().out
    private.close()
    assert world.fix()[0] is True


def test_error_with_the_name_of_a_private_file_is_not_posted(world, monkeypatch, capsys):
    world.write_private()

    def commit_fixes(*args, **kwargs):
        raise PrivateFilesError("git add failed: notes.txt")

    monkeypatch.setattr("autoloop.fix_pr.commit_fixes", commit_fixes)
    result, [comment] = world.fix()
    assert result is False
    assert "unexpected error" in comment and "notes.txt" not in comment
    assert "notes.txt" in capsys.readouterr().out


def test_name_that_is_not_utf8_can_be_shown():
    assert shown(["b\udcff.txt", "a.txt"]) == "a.txt, b�.txt"
    assert shown("abc", 2) == "a, b and 1 more"


# --- What a normal check run does to files that git doesn't track ---


def _better_cat(world, *steps, new_file=True):
    """Make Claude fix the tracked file cat.txt, and maybe add a new file, and run each step."""

    def fix(repo_dir):
        (repo_dir / "cat.txt").write_text("a better cat\n")
        if not new_file:
            (repo_dir / "fixed.txt").unlink()

    _claude(world, fix, *steps)


@pytest.mark.parametrize("steps", [[], ["add -A", "commit -m fix"]], ids=["edits", "commits"])
@pytest.mark.parametrize(
    "check",
    [
        "cp cat.txt dist/cat.txt",
        "cp cat.txt public/cat.txt",
        "cp cat.txt bundle.txt",
        "cp cat.txt cat.txt.orig",
        "cp cat.txt tmp && mv tmp bundle.txt",
        "cp fixed.txt dist/fixed.txt; cp fixed.txt public/fixed.txt; cp fixed.txt bundle.txt",
        "rm -rf dist public && mkdir dist public && cp cat.txt fixed.txt dist && cp cat.txt public",
        "rm -f bundle.txt; date > .coverage; date > public/report.html",
        "cat cat.txt fixed.txt > dist/all.txt; echo cache > __pycache__/cat.pyc",
        "printf 'generated\\n' > made.txt; cp made.txt public/made.txt",
    ],
)
def test_fix_arrives_whatever_the_checks_do_to_ignored_files(world, check, steps):
    """Regression: the fixed file counted as private, because a build had copied it."""
    ignored = "dist/\npublic/\nbundle.txt\n.coverage\n__pycache__/\n"
    (world.repo / ".git" / "info" / "exclude").write_text(ignored)
    old = ("dist/cat.txt", "public/cat.txt", "bundle.txt", "cat.txt.orig", ".coverage")
    world.write_private(**dict.fromkeys(old, "an older build\n"), **{"__pycache__/cat.pyc": "1\n"})
    world.verify_cmd = f"test -f fixed.txt && {{ {check}; }}"
    _better_cat(world, *steps)

    result, [comment] = world.fix()

    assert result is True, comment
    assert world.pushed("show", "pr:cat.txt") == "a better cat"
    assert world.pushed("show", "pr:fixed.txt") == "fixed"
    assert (world.folder / "notes.txt").exists()
    assert not world.pushed_files() & {*PRIVATE, *old}


def test_fix_arrives_when_an_untracked_file_has_the_same_content_already(world):
    """The build of an earlier run has the fix already, and the branch doesn't."""
    (world.repo / ".git" / "info" / "exclude").write_text("dist/\npublic/\n")
    better = dict.fromkeys(["dist/cat.txt", "public/cat.txt", "cat.txt.orig"], "a better cat\n")
    world.write_private(**better, **{"dist/fixed.txt": "fixed\n"})
    _better_cat(world, "add cat.txt fixed.txt", "commit -m fix")
    assert world.fix()[0] is True
    assert world.pushed("show", "pr:cat.txt") == "a better cat"
    assert "fixed.txt" in world.pushed_files()


@pytest.mark.parametrize("steps", [[], ["add -A", "commit -m fix"]], ids=["edits", "commits"])
def test_formatter_that_changes_everything(world, steps):
    """It rewrites tracked and untracked files. The fix arrives, and the rest is kept."""
    world.write_private()
    world.verify_cmd = "test -f fixed.txt && for f in *.txt; do echo formatted >> $f; done"
    _better_cat(world, *steps)
    assert world.fix()[0] is True
    assert world.pushed("show", "pr:cat.txt").startswith("a better cat")
    assert not world.pushed_files() & {*PRIVATE}
    assert _kept(world)["notes.txt"] == [PRIVATE["notes.txt"]]


@pytest.mark.parametrize("copy", [False, True])
def test_no_success_without_a_fix(world, copy):
    """Everything that Claude committed was private, so the pull request isn't fixed."""
    world.write_private(**{"fixed.txt": "already here, so the checks pass\n"})
    steps = [_copy("notes.txt", "copy.txt"), "add copy.txt"] if copy else ["add -A"]
    _claude(world, lambda folder: (folder / "fixed.txt").write_text("fixed\n"), *steps)
    result, [comment] = world.fix("- please look")
    assert result is False
    assert "Successfully" not in comment and "notes.txt" not in comment
    assert world.pushed("rev-parse", "pr") == world.pushed_before


def test_comment_says_that_a_new_file_was_left_out(world):
    world.write_private()
    _better_cat(world, _copy("notes.txt", "copy.txt"), "add copy.txt", "commit -m fix")
    result, [comment] = world.fix()
    assert result is True
    assert "1 new file(s) were left out" in comment and "copy.txt" not in comment


def test_refused_commit_is_not_a_success(world):
    hook = world.repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    _better_cat(world)
    result, [comment] = world.fix()
    assert result is False and "refused" in comment
    assert world.pushed("rev-parse", "pr") == world.pushed_before


# --- A retry after a failed fix ---


@pytest.mark.parametrize("stage", [None, "add -A"])
@pytest.mark.parametrize("success", [True, False], ids=["checks-fail", "claude-fails"])
def test_retry_after_a_failed_fix_works(world, stage, success):
    """Regression: the edits of the failed run stopped every later one."""
    world.write_private()

    def half(folder):
        (folder / "cat.txt").write_text("half a cat\n")
        (folder / "half.txt").write_text("half\n")
        (folder / "fixed.txt").unlink()

    _claude(world, half, *([stage] if stage else []), success=success)
    assert world.fix()[0] is False
    assert world.pushed("rev-parse", "pr") == world.pushed_before
    assert _git(world.folder, "status", "--porcelain", "--untracked-files=no") == ""

    _claude(world)
    result, [comment] = world.fix()
    assert result is True, comment
    assert world.pushed("show", "pr:cat.txt") == "half a cat"
    assert {"half.txt", "fixed.txt"} <= world.pushed_files()
    _assert_private(world)


def test_stop_is_posted_if_nobody_sees_the_output(world):
    """In AutoLoop's own worktree, the pull request says what to do, without names."""
    (world.folder / "fox.txt").write_text("half done\n")
    result, comments = world.fix()
    assert result is False
    if world.isolation == "off":
        assert comments == []
    else:
        assert "autoloop fix-pr 42" in comments[0] and "fox.txt" not in comments[0]


# --- Earlier versions of changed files ---


def _kept_files(world) -> list[Path]:
    files = (world.repo / ".git" / "autoloop-kept").rglob("*")
    return sorted(path for path in files if path.is_file())


def _kept(world) -> dict[str, list[str]]:
    """The contents of the kept versions, oldest first, for each file name."""
    kept: dict[str, list[str]] = {}
    for path in _kept_files(world):
        kept.setdefault(path.name, []).append(path.read_text(encoding="utf-8"))
    return kept


def _run_that_writes(world, texts, number=[0]):  # noqa: B006 - counts the calls
    """Run fix-pr, with checks that write *texts* into files."""

    def write(folder):
        for name, text in texts.items():
            (folder / name).write_text(text, encoding="utf-8")

    number[0] += 1
    _claude(world, write, lambda folder: (folder / "fixed.txt").write_text(f"{number[0]}\n"))
    assert world.fix("- go on")[0] is True


def test_kept_versions_of_an_ignored_file_are_limited(world):
    """Regression: every run that rewrote `.coverage` left another copy."""
    (world.repo / ".git" / "info" / "exclude").write_text(".coverage\n")
    world.write_private(**{".coverage": "run 0\n"})
    for number in range(1, 9):
        _run_that_writes(world, {".coverage": f"run {number}\n"})
    # The first one can be a person's own, and the last one is the newest that is not there.
    assert _kept(world) == {".coverage": [f"run {n}\n" for n in (0, 4, 5, 6, 7)]}


def test_old_kept_versions_are_removed_but_never_the_last_one(world):
    (world.repo / ".git" / "info" / "exclude").write_text(".coverage\n.env\n")
    world.write_private(**{".coverage": "run 0\n", ".env": "OF_THE_PERSON=1\n"})
    _run_that_writes(world, {".coverage": "run 1\n", ".env": "OF_CLAUDE=1\n"})
    _run_that_writes(world, {".coverage": "run 2\n"})
    _run_that_writes(world, {".coverage": "run 3\n"})
    folders = {
        path.relative_to(world.repo / ".git" / "autoloop-kept") for path in _kept_files(world)
    }
    for folder in {world.repo / ".git" / "autoloop-kept" / Path(*f.parts[:2]) for f in folders}:
        old = folder.name.replace(folder.name[:4], str(int(folder.name[:4]) - 1), 1)
        folder.rename(folder.with_name(old))
    world.fix("- go on")
    assert _kept(world) == {".coverage": ["run 0\n", "run 2\n"], ".env": ["OF_THE_PERSON=1\n"]}


def test_kept_version_goes_when_the_original_is_back(world):
    world.write_private()
    _run_that_writes(world, {"notes.txt": "of claude\n"})
    assert _kept(world) == {"notes.txt": [PRIVATE["notes.txt"]]}
    (world.folder / "notes.txt").write_text(PRIVATE["notes.txt"], encoding="utf-8")
    _claude(world)
    world.fix()
    assert _kept(world) == {}
    assert (world.folder / "notes.txt").read_text(encoding="utf-8") == PRIVATE["notes.txt"]


def test_kept_versions_of_a_file_that_is_not_ignored_all_stay(world):
    """It is most likely somebody's work."""
    world.write_private()
    for number in range(8):
        (world.folder / "notes.txt").write_text(f"draft {number}\n")
        _run_that_writes(world, {"notes.txt": "of claude\n"})
    assert _kept(world)["notes.txt"] == [f"draft {number}\n" for number in range(8)]


def test_copies_survive_the_removal_of_the_worktree(world, capsys):
    """`autoloop prune` removes a worktree with its git folder."""
    if world.isolation == "off":
        pytest.skip("no worktree")
    world.write_private()
    _run_that_writes(world, {"notes.txt": "of claude\n"})
    assert str(_kept_files(world)[0].parent.parent) in capsys.readouterr().out
    _claude(world, "stash -u", _kill)
    _run_killed(world, "- go on")
    _git(world.repo, "worktree", "remove", "--force", str(world.folder))
    assert _kept(world)["notes.txt"] == [PRIVATE["notes.txt"]]
    copies = {path.name: path for path in (world.repo / ".git" / "autoloop-fix-pr").rglob("*")}
    assert copies["notes.txt"].read_text() == "of claude\n"
    assert copies["plan.txt"].read_text() == PRIVATE["drafts/plan.txt"]

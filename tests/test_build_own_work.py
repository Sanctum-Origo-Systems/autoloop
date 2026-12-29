"""A build publishes nothing that only the person's checkout has (#757).

Real git repos with a local bare remote. Only gh, the agent and its reviewer are stand-ins.
"""

import json
import os
import subprocess

import pytest

from autoloop import implement_issue
from autoloop.config import RepoContext, load_config
from autoloop.init import render_toml
from autoloop.private_files import PrivateFilesError
from tests.test_failed_builds import BRANCH, ISSUE, _git
from tests.test_lost_work import make_world

__all__ = ["make_world"]

PRIVATE = {
    "notes.txt": "private — über\n",
    "drafts/plan.txt": "private plan\n",
    ".env": "PRIVATE_TOKEN=1\n",
}
NEW = {"feature.txt": "a new feature\n", "drafts/neu — über.txt": "next to another file\n"}


def _write(folder, texts):
    for name, text in texts.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")


def _start(make_world, isolation):
    """A checkout with private files, one of them ignored, and an agent that commits its files."""
    world = make_world(isolation)
    (world.repo / ".git" / "info" / "exclude").write_text(".env\n")
    _write(world.repo, PRIVATE)
    _agent(world, "add drafts/neu* feature.txt", "commit -m feature")
    return world


@pytest.fixture()
def off(make_world):
    return _start(make_world, "off")


def _agent(world, *steps):
    """Make the agent write NEW and run each step: git arguments, or a function."""

    def act(folder):
        _write(folder, NEW)
        for step in steps:
            step(folder) if callable(step) else _git(folder, *step.split())

    world.agent_commits = 0
    world.leave_edits = act


def _pushed(world) -> str:
    """The names and texts in every object of the remote, whether or not a branch still has it."""
    listed = _git(world.origin, "cat-file", "--batch-all-objects", "--batch-check").splitlines()
    return "\n".join(_git(world.origin, "cat-file", "-p", line.split()[0]) for line in listed)


def _in_pr(world) -> set[str]:
    names = _git(world.origin, "ls-tree", "-r", "-z", "--name-only", BRANCH).split("\0")
    return {name for name in names if name}


def _assert_build_is_stopped(world, capsys, *names) -> str:
    """Nothing is pushed, and only the output has the names. The branch stays here."""
    is_done = world.build()
    pushed, out = _pushed(world).lower(), capsys.readouterr().out
    for text in ("private", *(os.path.basename(name) for name in names)):
        assert text not in pushed, f"{text!r} is on the remote"
    assert is_done is False
    assert world.remote_branches() == "main"
    assert BRANCH in world.branches()
    for name in names:
        assert name in out
        assert not any(name in part for call in world.gh_calls for part in call)
    assert any(c[:3] == ["gh", "issue", "edit"] and "needs-human" in c for c in world.gh_calls)
    assert not any(call[:3] == ["gh", "pr", "create"] for call in world.gh_calls)
    [comment] = [c[-1] for c in world.gh_calls if "Nothing was pushed. The commits" in c[-1]]
    assert "The output of the run names them" in comment
    return out


# --- 1. No setting: a separate folder ---


@pytest.mark.parametrize("command", ["add -A", "add -f -A"])
def test_without_the_setting_nothing_of_the_checkout_is_pushed(make_world, tmp_path, command):
    """Regression: the build ran in the person's checkout, and `git add -A` took their files."""
    toml = tmp_path / "autoloop.toml"
    toml.write_text(render_toml("example-org/fox", "", "true", ""))
    world = _start(make_world, load_config(toml).implement_isolation)
    own = world.commit(world.repo, "private-commit.txt")
    _write(world.repo, {"README.md": "a private edit\n"})
    _agent(world, command, "commit -m feature")
    status = _git(world.repo, "status", "--porcelain", "--ignored")

    is_done = world.build()

    pushed = _pushed(world)
    for text in ("private", "PRIVATE", "notes.txt", "plan.txt", ".env", own):
        assert text not in pushed, f"{text!r} is on the remote"
    assert is_done is True
    assert _in_pr(world) == {"README.md", *NEW}
    assert _git(world.repo, "status", "--porcelain", "--ignored") == status
    assert _git(world.repo, "rev-parse", "HEAD", "main").split() == [own, own]
    for name, text in {**PRIVATE, "README.md": "a private edit\n"}.items():
        assert (world.repo / name).read_text(encoding="utf-8") == text


# --- 2. "off", and an agent that commits a private file ---


@pytest.mark.parametrize(
    ("name", "steps"),
    [
        ("notes.txt", ["add -A", "commit -m feature"]),
        (".env", ["add -f .env", "commit -m feature"]),
        ("notes.txt", ["add -A", "commit -m a", "rm --cached notes.txt", "commit -m b"]),
        (".env", ["add -f .env", "commit -m a", "rm -f .env", "commit -m b"]),
        ("drafts/plan.txt", ["add drafts", "commit -m feature"]),
        (
            "notes.txt",
            ["checkout -b other", "add -A", "commit -m a", "checkout -", "merge --no-ff other"],
        ),
    ],
    ids=str,
)
def test_private_file_in_a_commit_stops_the_push(off, capsys, name, steps):
    _agent(off, *steps)
    _assert_build_is_stopped(off, capsys, name)


def test_command_in_the_output_brings_the_file_back(off, capsys):
    """Git takes a committed file out of the folder when it leaves the branch."""
    _agent(off, "add -A", "commit -m feature")
    assert off.build() is False
    assert not (off.repo / "notes.txt").exists()
    command = capsys.readouterr().out.split("run: git ")[1].splitlines()[0]
    _git(off.repo, *command.replace("<file>", "notes.txt").split())
    assert (off.repo / "notes.txt").read_text(encoding="utf-8") == PRIVATE["notes.txt"]


def test_file_of_a_repo_inside(off, capsys):
    """Git lists a repo inside as one folder."""
    inner = off.repo / "inner"
    inner.mkdir()
    _git(inner, "init", "-q")
    off.commit(inner, "a.txt")
    _agent(
        off, lambda folder: (inner / ".git").rename(off.origin / "x"), "add inner", "commit -m a"
    )
    _assert_build_is_stopped(off, capsys, "inner/a.txt")


def test_retry_that_commits_a_private_file(off, capsys):
    """The first attempt is fine but fails, and the second one goes on from there."""
    off.cfg.max_retries = 3
    off.cfg.verify_cmd = "test -e second.txt"

    def act(folder):
        _write(folder, NEW if off.builds == 1 else {"second.txt": "second\n"})
        _git(folder, "add", *(NEW if off.builds == 1 else ["-A"]))
        _git(folder, "commit", "-m", "attempt")

    off.leave_edits, off.agent_commits = act, 0
    _assert_build_is_stopped(off, capsys, "notes.txt")
    assert off.builds == 2


@pytest.mark.parametrize("is_leaky", [True, False])
def test_push_before_the_auto_fix_loop(off, monkeypatch, capsys, is_leaky):
    """With --auto-fix, a build that failed its review is pushed too."""
    loops = []
    monkeypatch.setattr(
        implement_issue, "run_auto_fix_loop", lambda *a: loops.append(a) or (True, None)
    )
    build = implement_issue.implement_single_issue
    monkeypatch.setattr(off, "build", lambda: build(ISSUE, auto_fix=True, ctx=off.ctx))
    off.approved = False
    if is_leaky:
        _agent(off, "add -A", "commit -m feature")
        _assert_build_is_stopped(off, capsys, "notes.txt")
    else:
        assert off.build() is True
    assert len(loops) == (not is_leaky)


def test_commit_made_after_the_agent_finished(off, monkeypatch, capsys):
    """The last look is right before the push. The reviewer could commit too, for example."""

    def review(*args, **kwargs):
        _git(off.repo, "add", "notes.txt")
        _git(off.repo, "commit", "-m", "late")
        return True, "", off.claude()

    monkeypatch.setattr(implement_issue, "review_implementation", review)
    _assert_build_is_stopped(off, capsys, "notes.txt")


def test_no_tests_or_review_of_a_private_file(off):
    """Their output goes into a comment on the issue, and could have the text of the file."""
    off.cfg.max_retries, off.approved = 3, False
    off.cfg.verify_cmd = "cat notes.txt; exit 1"
    _agent(off, "add -A", "commit -m feature")
    assert off.build() is False
    assert off.builds == 1
    assert "private" not in json.dumps(off.gh_calls)


@pytest.mark.parametrize("words", ["rev-list origin/main..refs", "diff-tree", "ls-files --others"])
def test_git_that_fails_pushes_nothing(off, monkeypatch, words):
    _agent(off, "add -A", "commit -m feature")
    run = subprocess.run

    def broken(cmd, *args, **kwargs):
        if isinstance(cmd, list) and " ".join(cmd[1:]).startswith(words):
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: broken")
        return run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", broken)
    with pytest.raises(implement_issue.SystemicError) as error:
        off.build()
    assert isinstance(error.value.__cause__, PrivateFilesError)
    assert off.remote_branches() == "main"


@pytest.mark.parametrize("is_approved", [True, False], ids=["leftover branch", "failed build"])
@pytest.mark.parametrize("add", ["add -A", "add -f .env notes.txt", "add -N notes.txt"])
def test_file_that_was_only_staged_stays_in_the_folder(off, add, is_approved):
    """Regression: it went to a local branch that prune deletes, and was gone from the folder."""
    off.approved = is_approved
    inner = off.repo / "inner"
    inner.mkdir()
    _git(inner, "init", "-q")
    off.commit(inner, "a.txt")
    _agent(
        off,
        lambda folder: _write(folder, {"README.md": "an edit\n", "more.txt": "more\n"}),
        *("add feature.txt", "commit -m feature", add),
    )

    assert off.build() is is_approved

    for name, text in PRIVATE.items():
        assert (off.repo / name).read_text(encoding="utf-8") == text
    assert (inner / "a.txt").exists()
    assert _git(off.repo, "branch", "--show-current") == "main"
    assert _git(off.repo, "diff", "--cached", "--name-only") == ""
    kept = {name: _git(off.repo, "ls-tree", "-r", "--name-only", name) for name in off.branches()}
    assert any("more.txt" in files for files in kept.values()), "the agent's own files are kept"
    for files in kept.values():
        assert not {"notes.txt", ".env", "inner"} & set(files.splitlines())


def test_nothing_but_a_staged_private_file_is_no_leftover(off):
    _agent(off, "add feature.txt drafts/neu*", "commit -m feature", "add notes.txt")
    assert off.build() is True
    assert list(off.branches()) == [BRANCH]


# --- 3. "off", and unpushed commits on the default branch ---


@pytest.mark.parametrize("is_behind", [False, True])
def test_unpushed_commit_stays_on_the_default_branch(off, capsys, is_behind):
    """Regression: the build started from the local branch, and pushed the commit."""
    if is_behind:
        off.commit(off.repo, "upstream.txt")
        _git(off.repo, "push", "-q", "origin", "main")
        _git(off.repo, "checkout", "-q", "-B", "main", "HEAD~1")
    own = off.commit(off.repo, "unpushed.txt")

    assert off.build() is True

    assert _in_pr(off) == {"README.md", *NEW, *(["upstream.txt"] if is_behind else [])}
    assert "unpushed.txt" not in _pushed(off)
    assert _git(off.repo, "rev-parse", "main") == own
    assert (off.repo / "unpushed.txt").exists()
    out = capsys.readouterr().out
    assert f"{own[:7]} add unpushed.txt" in out and "They stay on main" in out


@pytest.mark.parametrize(
    ("steps", "has_id"),
    [
        (["merge main"], True),
        (["merge --no-ff main"], True),
        (["rebase main"], True),
        (["cherry-pick main~1 main"], False),
        (["merge --squash main", "commit -m squashed"], False),
        (["merge main", "rm private-1.txt private-2.txt", "commit -m b"], True),
    ],
    ids=str,
)
def test_agent_that_takes_the_unpushed_commits_in(off, capsys, steps, has_id):
    off.commit(off.repo, "private-1.txt")
    own = off.commit(off.repo, "private-2.txt")
    _agent(off, "add feature.txt", "commit -m feature", *steps)
    out = _assert_build_is_stopped(off, capsys, "private-1.txt", "private-2.txt")
    assert (f"commit {own[:7]}" in out) == has_id


# --- The same with a separate folder, which shares the branches ---


@pytest.fixture()
def isolated(make_world):
    return _start(make_world, "worktree")


@pytest.mark.parametrize(
    "steps",
    [
        ["merge main"],
        ["merge --no-ff main"],
        ["rebase main"],
        ["cherry-pick main~1 main"],
        ["merge --squash main", "commit -m squashed"],
    ],
    ids=str,
)
def test_unpushed_commits_taken_into_a_worktree(isolated, capsys, steps):
    """Regression: the push published the person's commits."""
    isolated.commit(isolated.repo, "private-1.txt")
    own = isolated.commit(isolated.repo, "private-2.txt")
    _agent(isolated, "add feature.txt", "commit -m feature", *steps)
    out = _assert_build_is_stopped(isolated, capsys, "private-1.txt", "private-2.txt")
    assert "commits on your local default branch that aren't on GitHub" in out
    assert "git restore" not in out
    assert _git(isolated.repo, "rev-parse", "main") == own


def test_commit_that_the_person_makes_during_the_build(isolated, capsys):
    """They can go on working in their own folder."""
    _agent(
        isolated,
        *("add feature.txt", "commit -m feature"),
        lambda folder: isolated.commit(isolated.repo, "private-1.txt"),
        "merge main",
    )
    _assert_build_is_stopped(isolated, capsys, "private-1.txt")


@pytest.mark.parametrize("step", [None, "merge main"])
def test_second_clone_uses_the_folder_of_the_first(isolated, capsys, tmp_path, step):
    """Regression: git didn't know the branch in the second clone, after the agent had run."""
    assert isolated.build() is True
    isolated.commit(isolated.repo, "private-1.txt")
    first, second = isolated.repo, tmp_path / "second"
    _git(tmp_path, "clone", "-q", str(isolated.origin), str(second))
    isolated.commit(second, "private-2.txt")
    isolated.ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=second)
    isolated.repo = second
    _agent(isolated, "add feature.txt", "commit -m again", *([step] if step else []))
    if step:  # it is the first clone's branch that the agent merges
        assert isolated.build() is False
        assert "private-1.txt" in capsys.readouterr().out
    else:
        assert isolated.build() is True
    assert "private" not in _pushed(isolated).lower()
    assert (first / "private-1.txt").exists() and (second / "private-2.txt").exists()


def test_branch_of_a_killed_build_is_still_checked_out(isolated, capsys):
    """Regression: a build of an older version left it, and the whole run stopped."""
    _git(isolated.repo, "checkout", "-q", "-b", BRANCH)
    assert isolated.build() is False
    assert isolated.builds == 0
    out = capsys.readouterr().out
    assert f"{BRANCH} is checked out in {isolated.repo}. Run `git switch main` there" in out
    assert any("Run `git switch main` there" in call[-1] for call in isolated.gh_calls)
    [edit] = [c for c in isolated.gh_calls if "needs-human" in c]
    assert edit[edit.index("--remove-label") + 1] == "in-progress"
    assert _git(isolated.repo, "branch", "--show-current") == BRANCH

    _git(isolated.repo, "switch", "-q", "main")
    assert isolated.build() is True


def _behind(world):
    world.commit(world.repo, "upstream.txt")
    _git(world.repo, "push", "-q", "origin", "main")
    _git(world.repo, "checkout", "-q", "-B", "main", "HEAD~1")


def _pushed_but_not_fetched(world):
    """Local main is ahead of what this clone knows, but the remote has the same commit."""
    world.commit(world.repo, "upstream.txt")
    _git(world.repo, "push", "-q", "origin", "main")
    _git(world.repo, "update-ref", "refs/remotes/origin/main", "main~1")


def _squash_merged(world):
    """The remote has the two local commits as one, and local main still has the two."""
    world.commit(world.repo, "a.txt")
    world.commit(world.repo, "b.txt")
    squashed = _git(world.repo, "commit-tree", "main^{tree}", "-p", "main~2", "-m", "a and b")
    _git(world.repo, "push", "-q", "origin", f"{squashed}:refs/heads/main")


def _pulled(world):
    _behind(world)
    _git(world.repo, "pull", "-q", "--ff-only", "origin", "main")


def _unpushed_and_unused(world):
    world.commit(world.repo, "private-1.txt")


def _no_local_branch(world):
    _git(world.repo, "checkout", "-q", "--detach")
    _git(world.repo, "branch", "-D", "main")


@pytest.mark.parametrize("isolation", ["worktree", "off"])
@pytest.mark.parametrize("update", [False, True], ids=["", "agent merges origin/main"])
@pytest.mark.parametrize(
    "prepare",
    [
        *(_behind, _pushed_but_not_fetched, _squash_merged, _pulled, _unpushed_and_unused),
        _no_local_branch,
    ],
)
def test_no_false_alarm(make_world, prepare, update, isolation):
    world = _start(make_world, isolation)
    prepare(world)
    _agent(
        world,
        *("add feature.txt", "commit -m feature"),
        *(["fetch origin", "merge origin/main"] if update else []),
    )
    assert world.build() is True
    assert "feature.txt" in _in_pr(world)
    assert "private" not in _pushed(world).lower()


def test_squash_merge_during_the_build(isolated):
    """The agent merges the new default branch, which has the person's files by now."""
    isolated.commit(isolated.repo, "a.txt")
    isolated.commit(isolated.repo, "b.txt")

    def squash_merge(folder):
        squashed = _git(folder, "commit-tree", "main^{tree}", "-p", "main~2", "-m", "a and b")
        _git(folder, "push", "-q", "origin", f"{squashed}:refs/heads/main")

    _agent(
        isolated,
        *("add feature.txt", "commit -m feature", squash_merge),
        *("fetch origin", "merge origin/main"),
    )
    assert isolated.build() is True


def test_without_unpushed_commits_a_worktree_build_reads_no_commits(isolated, monkeypatch):
    """Nobody waits for a check that can find nothing."""
    monkeypatch.setattr(implement_issue, "changed_entries", None)
    assert isolated.build() is True


def test_no_word_about_commits_if_there_are_none(off, capsys):
    assert off.build() is True
    assert "Commits on main" not in capsys.readouterr().out


def test_ignored_file_that_the_remote_has_is_not_overwritten(off):
    """An unpushed commit stopped tracking it. The build starts where it is still tracked."""
    _write(off.repo, {".env": "default\n"})
    _git(off.repo, "add", "-f", ".env")
    _git(off.repo, "commit", "-q", "-m", "track it")
    _git(off.repo, "push", "-q", "origin", "main")
    _git(off.repo, "rm", "-q", "--cached", ".env")
    _git(off.repo, "commit", "-q", "-m", "stop tracking it")
    _write(off.repo, PRIVATE)
    with pytest.raises(implement_issue.SystemicError):
        off.build()
    assert off.builds == 0
    assert (off.repo / ".env").read_text() == PRIVATE[".env"]


# --- 4. and 5. What still works ---


def test_new_files_are_in_the_pull_request(off):
    """Also next to private ones, and with the private files still in the folder."""
    assert off.build() is True
    assert _in_pr(off) == {"README.md", *NEW}
    assert _git(off.repo, "branch", "--show-current") == "main"
    for name, text in PRIVATE.items():
        assert (off.repo / name).read_text(encoding="utf-8") == text


def test_with_worktree_isolation_no_file_is_private(make_world):
    """There, every file is the build's, whatever the person's checkout has."""
    world = _start(make_world, "worktree")
    _agent(
        world, lambda folder: _write(folder, {".env": "of the agent\n"}), "add -f -A", "commit -m a"
    )
    assert world.build() is True
    assert _in_pr(world) == {"README.md", ".env", *NEW}


# --- A build's folder without packages ---


def _tool(folder, name, script):
    """Put a stand-in for the command *name* first in PATH."""
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(f"#!/bin/sh\n{script}\n")
    (folder / name).chmod(0o755)


NPM = """\
[ "$1" = ci ] && mkdir node_modules && exit
echo '> fox@1.0.0 test'; echo '> jest'
[ -d node_modules ] || { echo 'sh: 1: jest: not found' >&2; exit 127; }"""
UV = "echo \"ModuleNotFoundError: No module named 'fox'\"; exit 1"


@pytest.mark.parametrize(
    ("isolation", "command", "error"),
    [
        ("worktree", "npm test", "jest: not found"),
        ("worktree", "uv run pytest", "No module named 'fox'"),
        ("off", "npm test", "jest: not found"),
    ],
)
def test_missing_package_is_explained(make_world, monkeypatch, tmp_path, isolation, command, error):
    """The comment says what is missing, and why the build doesn't have it."""
    world = _start(make_world, isolation)
    world.cfg.verify_cmd = command
    _tool(tmp_path / "bin", "npm", NPM)
    _tool(tmp_path / "bin", "uv", UV)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    assert world.build() is False
    [comment] = [c[-1] for c in world.gh_calls if "Attempt 1 failed" in c[-1]]
    assert error in comment
    assert ("Packages: they have to be installed in" in comment) == (isolation == "worktree")
    assert ('set isolation = "off"' in comment) == (isolation == "worktree")


def test_agent_that_installs_the_packages(make_world, monkeypatch, tmp_path):
    world = _start(make_world, "worktree")
    world.cfg.verify_cmd = "npm test"
    _tool(tmp_path / "bin", "npm", NPM)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    install = lambda folder: subprocess.run(["npm", "ci"], cwd=folder, check=True)  # noqa: E731
    _agent(world, "add -A", "commit -m feature", install)
    assert world.build() is True
    assert not (world.repo / "node_modules").exists()


@pytest.mark.parametrize(
    ("isolation", "command", "text"),
    [
        ("worktree", "npm test", "install them first (`npm ci` or `npm install`)"),
        ("worktree", "uv run pytest", "install them first\n"),
        ("off", "npm test", None),
    ],
)
def test_agent_is_told_about_missing_packages(make_world, isolation, command, text):
    world = make_world(isolation)
    world.cfg.verify_cmd = command
    prompt = implement_issue.build_implementation_prompt(ISSUE, world.repo)
    assert text in prompt if text else "install them" not in prompt

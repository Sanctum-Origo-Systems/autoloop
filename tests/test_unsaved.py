"""The check for work that exists nowhere else, on its own. Real git repos."""

import errno
import os
import subprocess

import pytest

from autoloop.unsaved import describe_unsaved, lock_reason, unsaved_work


def _git(cwd, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "Test Bot")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "bot@example.com")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "sub").mkdir()
    for name in ("a.txt", "sub/b.txt"):
        (repo / name).write_text("x\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "first")
    return repo


@pytest.fixture()
def worktree(repo):
    folder = repo.parent / "worktree"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(folder))
    return folder


def test_clean(repo, worktree):
    assert unsaved_work(repo) == unsaved_work(worktree) == []


def test_symlink_to_the_worktree(worktree):
    link = worktree.with_name("link")
    link.symlink_to(worktree)
    assert unsaved_work(link) == []


def test_folder_that_does_not_exist(tmp_path):
    assert unsaved_work(tmp_path / "gone") == []


@pytest.mark.parametrize("damage", ["file", "pointer", "index"])
def test_worktree_that_git_cannot_read(worktree, damage):
    if damage == "file":
        (worktree / ".git").unlink()
    elif damage == "pointer":
        (worktree / ".git").write_text("gitdir: /nowhere\n")
    else:
        index = _git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index")
        with open(index, "wb") as file:
            file.write(b"garbage")
    [reason] = unsaved_work(worktree)
    assert "git can't read it" in reason


def test_folder_inside_another_repo_is_not_mistaken_for_it(repo):
    """Without its own .git, git would answer for the repo around it."""
    assert "not a git worktree" in unsaved_work(repo / "sub")[0]


def test_git_that_is_not_installed(worktree, monkeypatch):
    monkeypatch.setenv("PATH", str(worktree))
    assert "git can't read it" in unsaved_work(worktree)[0]


def test_file_left_out_by_a_sparse_checkout_is_no_edit(worktree):
    _git(worktree, "sparse-checkout", "set", "--no-cone", "/a.txt")
    assert not (worktree / "sub").exists()
    assert unsaved_work(worktree) == []


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_marked_file(worktree, flag):
    _git(worktree, "update-index", flag, "a.txt")
    assert unsaved_work(worktree) == []
    before = _git(worktree, "ls-files", "-v")

    (worktree / "a.txt").write_text("mine\n")

    assert unsaved_work(worktree) == ["a.txt (hidden from git status)"]
    assert _git(worktree, "ls-files", "-v") == before


def test_no_lock_is_taken(worktree):
    """A person's git command must not fail because AutoLoop looks at the folder."""
    lock = _git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index.lock")
    with open(lock, "x"):
        (worktree / "a.txt").write_text("mine\n")
        assert unsaved_work(worktree) == ["a.txt"]


def test_commit_behind_a_ref_of_the_worktree(worktree):
    _git(worktree, "commit", "-q", "--allow-empty", "-m", "mine")
    _git(worktree, "update-ref", "refs/worktree/mine", "HEAD")
    _git(worktree, "reset", "-q", "--hard", "HEAD~1")
    assert unsaved_work(worktree) == ["1 commit on no branch"]


@pytest.mark.parametrize("command", ["cherry-pick", "revert", "merge"])
def test_operation_in_progress(worktree, command):
    _git(worktree, "commit", "-q", "--allow-empty", "-m", "empty")
    (worktree / "a.txt").write_text("mine\n")
    _git(worktree, "commit", "-q", "-a", "-m", "mine")
    _git(worktree, "checkout", "-q", "-b", "other", "HEAD~1")
    (worktree / "a.txt").write_text("other\n")
    _git(worktree, "commit", "-q", "-a", "-m", "other")
    subprocess.run(["git", command, "side"], cwd=worktree, capture_output=True)
    assert f"a {command} in progress" in unsaved_work(worktree)


def test_only_bytecode_is_derived(worktree):
    for name in ("pkg/__pycache__/a.pyc", "pkg/__pycache__/note.txt", "b.pyc"):
        (worktree / name).parent.mkdir(parents=True, exist_ok=True)
        (worktree / name).write_text("x\n")
    assert unsaved_work(worktree) == ["b.pyc", "pkg/__pycache__/note.txt"]


def test_file_name_that_is_not_utf8(worktree):
    try:
        with open(os.fsencode(worktree) + b"/latin-\xfc", "w"):
            pass
    except OSError as exc:
        if exc.errno != errno.EILSEQ:
            raise
        pytest.skip("this file system allows only UTF-8 names, as on macOS")
    describe_unsaved(unsaved_work(worktree)).encode("utf-8")


def test_description_is_one_printable_line():
    text = describe_unsaved(["a\nb", "über.txt", "c", "d", "e"])
    assert text == "unsaved work: 'a\\nb', über.txt, c and 2 more"


@pytest.fixture()
def submodule(repo, worktree, monkeypatch):
    """A submodule in a folder with a name of two parts, which has a submodule of its own."""
    # Submodules from a local folder are off by default.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.file.allow")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "always")
    inner, outer = repo.parent / "inner", repo.parent / "outer"
    for folder in (inner, outer):
        folder.mkdir()
        _git(folder, "init", "-q", "-b", "main")
        (folder / "s.txt").write_text("x\n")
        _git(folder, "add", ".")
        _git(folder, "commit", "-q", "-m", "first")
    _git(outer, "submodule", "--quiet", "add", str(inner), "deep")
    _git(outer, "commit", "-q", "-m", "submodule")
    _git(worktree, "submodule", "--quiet", "add", str(outer), "libs/objects")
    _git(worktree, "commit", "-q", "-m", "submodule")
    _git(worktree, "submodule", "--quiet", "update", "--init", "--recursive")
    assert unsaved_work(worktree) == []
    return worktree / "libs" / "objects"


class TestSubmoduleThatIsNotCheckedOut:
    def _deinit(self, worktree):
        _git(worktree, "submodule", "--quiet", "deinit", "--force", "libs/objects")
        assert not (worktree / "libs" / "objects" / "s.txt").exists()

    def test_without_work(self, worktree, submodule):
        self._deinit(worktree)
        assert unsaved_work(worktree) == []

    @pytest.mark.parametrize("name", ["libs/objects", "libs/objects/deep"])
    @pytest.mark.parametrize("where", ["branch", "detached", "stash"])
    def test_with_work(self, worktree, submodule, name, where):
        folder = worktree / name
        if where == "branch":
            _git(folder, "checkout", "-q", "-b", "mine")
        (folder / "s.txt").write_text("mine\n")
        _git(folder, *(["stash"] if where == "stash" else ["commit", "-q", "-a", "-m", "mine"]))
        if where == "branch":
            _git(folder, "checkout", "-q", "--detach", "origin/main")
        self._deinit(worktree)
        assert f"{name}: commits that are not on its remote" in unsaved_work(worktree)

    def test_commit_in_another_worktree_of_the_submodule(self, worktree, submodule):
        """Its commits are in the submodule's repo, which goes with the worktree."""
        other = worktree.with_name("other")
        _git(submodule, "worktree", "add", "-q", "--detach", str(other))
        _git(other, "commit", "-q", "--allow-empty", "-m", "mine")
        assert unsaved_work(worktree) == ["libs/objects: commits that are not on its remote"]

    def test_folder_deleted_by_hand(self, worktree, submodule):
        (submodule / "s.txt").write_text("staged\n")
        _git(submodule, "add", "s.txt")
        submodule.rename(worktree.with_name("elsewhere"))
        assert "libs/objects: staged changes" in unsaved_work(worktree)

    def test_damaged_repo(self, worktree, submodule):
        self._deinit(worktree)
        top = _git(worktree, "rev-parse", "--path-format=absolute", "--git-dir")
        head = os.path.join(top, "modules", "libs", "objects", "HEAD")
        with open(head, "w") as file:
            file.write("garbage")
        assert "git can't read it" in unsaved_work(worktree)[0]

    def test_files_in_its_folder(self, worktree, submodule):
        """Git status doesn't show them."""
        self._deinit(worktree)
        (submodule / "new").mkdir(parents=True)
        (submodule / "new" / "a.txt").write_text("mine\n")
        assert unsaved_work(worktree) == ["libs/objects/new/a.txt"]


def test_repo_in_a_folder_with_tracked_files(worktree):
    """Git status shows neither the repo nor its commits."""
    _git(worktree / "sub", "init", "-q")
    assert _git(worktree, "status", "--porcelain") == ""
    assert unsaved_work(worktree) == ["sub/.git"]


def test_lock_reason(repo, worktree):
    assert lock_reason(worktree) is None
    _git(repo, "worktree", "lock", str(worktree))
    assert lock_reason(worktree) == "it is locked"
    _git(repo, "worktree", "unlock", str(worktree))
    _git(repo, "worktree", "lock", "--reason", "on a USB disk", str(worktree))
    assert lock_reason(worktree) == "it is locked (on a USB disk)"
    assert lock_reason(repo) is None
    assert lock_reason(worktree.with_name("gone")) is None

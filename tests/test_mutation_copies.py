"""Tests for mutation_copies, run against real git repos."""

from __future__ import annotations

import logging
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from autoloop import mutation_copies as mc
from autoloop.mutation_copies import MutationCopyError, mutation_copies, remove_leftover_copies

# Makes a copy, prints its path, then exits without cleaning up, or waits to be killed.
_OWNER_SCRIPT = """\
import os, sys, time
from pathlib import Path
from autoloop.mutation_copies import mutation_copies
with mutation_copies(Path(sys.argv[1]), 1) as copies:
    print(copies[0], flush=True)
    if sys.argv[2] == "exit":
        os._exit(1)
    time.sleep(60)
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _write(root: Path, name: str, content: bytes) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _snapshot(root: Path) -> dict[str, tuple]:
    """Map each file under `root`, except git's own, to its symlink target or mode and bytes."""
    files: dict[str, tuple] = {}
    for directory, dirs, names in os.walk(root):
        for name in [*dirs, *names]:
            path = Path(directory, name)
            key = str(path.relative_to(root))
            if path.is_symlink():
                files[key] = ("symlink", os.readlink(path))
            elif path.is_file() and key != ".git":
                files[key] = (stat.S_IMODE(path.stat().st_mode), path.read_bytes())
        dirs[:] = [name for name in dirs if name != ".git"]
    return files


def _git_state(repo: Path) -> list[str]:
    return [
        _git(repo, "status", "--porcelain"),
        _git(repo, "diff", "--cached", "--binary"),
        _git(repo, "ls-files", "--stage"),
        _git(repo, "rev-parse", "HEAD"),
        _git(repo, "symbolic-ref", "HEAD"),
        _git(repo, "branch", "--list"),
    ]


def _entries(repo: Path) -> dict[Path, list[str]]:
    """Map the path of each worktree git lists to its other porcelain lines."""
    blocks = _git(repo, "worktree", "list", "--porcelain").split("\n\n")
    return {
        Path(lines[0].removeprefix("worktree ")): lines[1:]
        for lines in (block.splitlines() for block in blocks)
    }


def _assert_no_copies(repo: Path) -> None:
    assert list(_entries(repo)) == [repo]
    assert list(Path(tempfile.gettempdir()).iterdir()) == []


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch) -> Path:
    """A repo with one commit and a temporary directory that holds nothing but the copies."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test Bot")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "bot@example.com")
    root = tmp_path.resolve()
    (root / "temp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root / "temp"))
    monkeypatch.setenv("TMPDIR", str(root / "temp"))
    # rmtree deletes by bare name, which conftest's WriteGuard takes as relative to the cwd.
    monkeypatch.chdir(root)
    path = root / "repo"
    _git(root, "init", "-b", "main", str(path))
    _write(path, "app.py", b"original\n")
    _write(path, ".gitignore", b".venv/\n*.log\n")
    _commit(path)
    return path


def _commit(repo: Path) -> None:
    _git(repo, "add", "--all")
    _git(repo, "commit", "-m", "update")


def _make_dirty(repo: Path) -> set[str]:
    """Give the repo every kind of uncommitted change; return the names of its ignored files."""
    for name in ("staged", "unstaged", "both", "gone_staged", "gone_unstaged", "old name", "keep"):
        _write(repo, f"src/{name}.py", f"{name}\n".encode() * 5)
    _commit(repo)
    _write(repo, "src/staged.py", b"staged change\n")
    _write(repo, "src/both.py", b"staged change\n")
    _git(repo, "rm", "--quiet", "src/gone_staged.py")
    _git(repo, "mv", "src/old name.py", "src/new name.py")
    _write(repo, "src/added.py", b"staged new file\n")
    _git(repo, "add", "src")
    _write(repo, "src/both.py", b"staged, then changed again\r\n")
    _write(repo, "src/unstaged.py", b"unstaged change\n")
    (repo / "src/gone_unstaged.py").unlink()
    _write(repo, "untracked.bin", bytes(range(256)))
    _write(repo, "new/nested/dir/untracked.py", b"untracked\n")
    ignored = {".venv/lib/module.py", "debug.log", "new/nested/trace.log"}
    for name in ignored:
        _write(repo, name, b"ignored\n")
    return ignored


def _start_owner(repo: Path, action: str) -> tuple[subprocess.Popen, Path]:
    """Start a process that makes a copy of the repo; return it and the copy's path."""
    process = subprocess.Popen(
        [sys.executable, "-c", _OWNER_SCRIPT, str(repo), action], stdout=subprocess.PIPE, text=True
    )
    return process, Path(process.stdout.readline().strip())


def _abandoned_copy(repo: Path) -> Path:
    """Return a copy whose process exited without removing it."""
    process, copy = _start_owner(repo, "exit")
    process.communicate(timeout=30)
    assert copy.is_dir() and copy in _entries(repo)
    return copy


# --- Creating copies ---


def test_copies_have_the_uncommitted_state(repo):
    ignored = _make_dirty(repo)
    expected = {name: file for name, file in _snapshot(repo).items() if name not in ignored}
    assert {"src/added.py", "new/nested/dir/untracked.py", "src/new name.py"} <= set(expected)

    with mutation_copies(repo, 2) as copies:
        for copy in copies:
            assert _snapshot(copy) == expected
            for name in ("gone_staged", "gone_unstaged", "old name"):
                assert not (copy / f"src/{name}.py").exists()
            for name in (*ignored, ".venv"):
                assert not (copy / name).exists()


@pytest.mark.parametrize("name", ["über.py", "with space.py", "new\nline.py"])
@pytest.mark.parametrize("tracked", [True, False])
def test_unusual_file_names(repo, name, tracked):
    if tracked:
        _write(repo, name, b"before\n")
        _commit(repo)
    content = "größe = 1\r\n".encode() + b"\xff\x00"
    _write(repo, name, content)

    with mutation_copies(repo, 2) as copies:
        for copy in copies:
            assert (copy / name).read_bytes() == content


def test_executable_bits_and_symlinks(repo):
    _write(repo, "tracked.sh", b"#!/bin/sh\n").chmod(0o755)
    links = {"tracked_link": "app.py", "tracked_dangling": "missing/target", "dir_link": "src"}
    _write(repo, "src/a.py", b"a\n")
    for name, target in links.items():
        (repo / name).symlink_to(target)
    _commit(repo)
    _write(repo, "untracked.sh", b"#!/bin/sh\n").chmod(0o755)
    for name, target in {"link": "app.py", "dangling": "/missing/target"}.items():
        (repo / name).symlink_to(target)
        links[name] = target

    with mutation_copies(repo, 2) as copies:
        for copy in copies:
            assert os.access(copy / "tracked.sh", os.X_OK)
            assert os.access(copy / "untracked.sh", os.X_OK)
            assert not os.access(copy / "app.py", os.X_OK)
            for name, target in links.items():
                assert (copy / name).is_symlink()
                assert os.readlink(copy / name) == target


def test_files_and_directories_that_replaced_each_other(repo):
    _write(repo, "package/module.py", b"module\n")
    _write(repo, "other/module.py", b"other\n")
    _write(repo, "single", b"file\n")
    _commit(repo)
    (repo / "package/module.py").unlink()
    (repo / "package").rmdir()
    (repo / "package").symlink_to("other")
    (repo / "single").unlink()
    _write(repo, "single/part.py", b"part\n")

    with mutation_copies(repo, 1) as copies:
        assert _snapshot(copies[0]) == _snapshot(repo)


def test_bytes_are_kept_when_a_checkout_would_convert_them(repo):
    _write(repo, ".gitattributes", b"*.txt text eol=crlf\n")
    _write(repo, "notes.txt", b"one\ntwo\n")
    _commit(repo)

    with mutation_copies(repo, 1) as copies:
        assert (copies[0] / "notes.txt").read_bytes() == b"one\ntwo\n"


def test_repo_hooks_do_not_run(repo):
    hook = _write(repo, ".git/hooks/post-checkout", b"#!/bin/sh\ntouch hook-ran\n")
    hook.chmod(0o755)

    with mutation_copies(repo, 1) as copies:
        assert not (copies[0] / "hook-ran").exists()


def test_copies_are_separate_detached_worktrees(repo):
    head = _git(repo, "rev-parse", "HEAD")
    with mutation_copies(repo, 3) as copies:
        assert len(set(copies)) == 3
        entries = _entries(repo)
        for copy in copies:
            assert copy.is_dir()
            assert not copy.is_relative_to(repo)
            assert entries[copy] == [f"HEAD {head}", "detached"]
            assert _git(copy, "status", "--porcelain") == ""

        (copies[0] / "app.py").write_text("mutated\n")
        for other in (repo, *copies[1:]):
            assert (other / "app.py").read_text() == "original\n"


def test_copies_of_a_linked_worktree(repo, tmp_path):
    linked = tmp_path.resolve() / "linked"
    _git(repo, "worktree", "add", "-b", "feature", str(linked))
    _write(linked, "app.py", b"feature\n")
    _commit(linked)
    _write(linked, "untracked.py", b"untracked\n")

    with mutation_copies(linked, 1) as copies:
        assert _snapshot(copies[0]) == _snapshot(linked)
        assert _git(copies[0], "rev-parse", "HEAD") == _git(linked, "rev-parse", "HEAD")
    assert set(_entries(repo)) == {repo, linked}


def test_repo_is_unchanged(repo):
    _make_dirty(repo)
    (repo / "dangling").symlink_to("missing")
    before = _snapshot(repo), _git_state(repo)

    with mutation_copies(repo, 2) as copies:
        for copy in copies:
            (copy / "app.py").write_text("mutated\n")
            (copy / "src/keep.py").unlink()
            _git(copy, "add", "--all")
        assert (_snapshot(repo), _git_state(repo)) == before
    assert (_snapshot(repo), _git_state(repo)) == before


def test_temp_dir_inside_the_repo_is_refused(repo, monkeypatch):
    _write(repo, "tmp/file", b"")
    monkeypatch.setattr(tempfile, "tempdir", str(repo / "tmp"))
    with pytest.raises(MutationCopyError, match="is inside"):
        with mutation_copies(repo, 1):
            pass


def test_git_failure_is_explained(tmp_path):
    with pytest.raises(MutationCopyError, match="not a git repository"):
        with mutation_copies(tmp_path, 1):
            pass


# --- Removing copies ---


def test_copies_are_removed_after_a_normal_exit(repo):
    with mutation_copies(repo, 2) as copies:
        assert len(_entries(repo)) == 3
    assert not any(copy.exists() for copy in copies)
    _assert_no_copies(repo)


@pytest.mark.parametrize("error", [ValueError("boom"), KeyboardInterrupt()])
def test_copies_are_removed_after_an_exception(repo, error):
    with pytest.raises(type(error)) as caught:
        with mutation_copies(repo, 2) as copies:
            _write(copies[0], "app.py", b"mutated\n")
            _write(copies[0], "build/output.log", b"new\n")
            raise error
    assert caught.value is error
    _assert_no_copies(repo)


def test_damaged_copies_are_removed(repo):
    with mutation_copies(repo, 4) as copies:
        (copies[0] / ".git").unlink()
        shutil.rmtree(copies[1])
        _write(copies[2], "read/only/file", b"")
        (copies[2] / "read/only").chmod(0o500)
        (copies[2] / "read").chmod(0o500)
        _git(repo, "worktree", "lock", str(copies[3]))
    _assert_no_copies(repo)


@pytest.mark.parametrize("error", [OSError("disk full"), KeyboardInterrupt()])
@pytest.mark.parametrize("step", ["_copy_files", "_git"])
def test_copies_are_removed_when_creation_stops_partway(repo, monkeypatch, step, error):
    real = getattr(mc, step)
    seen = []

    def fail_on_second_copy(*args):
        if step == "_copy_files" or args[1:3] == ("worktree", "add"):
            seen.append(len(_entries(repo)) - 1)
            if len(seen) == 2:
                raise error
        return real(*args)

    monkeypatch.setattr(mc, step, fail_on_second_copy)
    with pytest.raises(type(error)) as caught:
        with mutation_copies(repo, 3):
            pytest.fail("the context was entered")
    assert caught.value is error
    assert seen[1] >= 1
    _assert_no_copies(repo)


def test_failed_removal_is_logged_and_keeps_the_original_error(repo, monkeypatch, caplog):
    real = mc._git

    def fail_to_remove(cwd, *args):
        if args[:2] == ("worktree", "remove"):
            raise MutationCopyError("no luck")
        return real(cwd, *args)

    monkeypatch.setattr(mc, "_git", fail_to_remove)
    with caplog.at_level(logging.WARNING), pytest.raises(ValueError, match="boom"):
        with mutation_copies(repo, 1):
            raise ValueError("boom")
    assert "no luck" in caplog.text


# --- Removing leftovers ---


@pytest.mark.parametrize("directory_exists", [True, False])
def test_leftovers_of_an_exited_process_are_removed(repo, directory_exists):
    copy = _abandoned_copy(repo)
    if not directory_exists:
        shutil.rmtree(copy)
        assert copy in _entries(repo)

    remove_leftover_copies(repo)
    _assert_no_copies(repo)


def test_leftover_directory_without_an_entry_is_removed(repo):
    copy = _abandoned_copy(repo)
    _git(repo, "worktree", "remove", "--force", str(copy))
    copy.mkdir()

    remove_leftover_copies(repo)
    _assert_no_copies(repo)


def test_copies_of_running_processes_are_kept(repo):
    process, copy = _start_owner(repo, "wait")
    try:
        with mutation_copies(repo, 1) as own:
            remove_leftover_copies(repo)
            for path in (copy, *own):
                assert (path / "app.py").read_text() == "original\n"
                assert path in _entries(repo)
    finally:
        process.send_signal(signal.SIGKILL)
        process.communicate(timeout=30)

    remove_leftover_copies(repo)
    _assert_no_copies(repo)


def test_user_worktrees_are_kept(repo, tmp_path):
    user = tmp_path.resolve() / "user"
    missing = tmp_path.resolve() / "missing"
    similar = Path(tempfile.gettempdir()) / "autoloop-mutation-mine"
    for path in (user, missing, similar):
        _git(repo, "worktree", "add", "--detach", str(path))
    shutil.rmtree(missing)
    _abandoned_copy(repo)

    remove_leftover_copies(repo)
    assert set(_entries(repo)) == {repo, user, missing, similar}
    assert (user / "app.py").exists() and (similar / "app.py").exists()


def test_leftovers_of_another_repo_are_kept(repo, tmp_path):
    other = tmp_path.resolve() / "other"
    _git(tmp_path, "clone", "--quiet", str(repo), str(other))
    copy = _abandoned_copy(other)

    remove_leftover_copies(repo)
    assert copy.is_dir() and copy in _entries(other)


# --- Process identity ---


def test_is_running_compares_the_start_time():
    pid = os.getpid()
    start = mc._process_start(pid)
    assert start.isalnum()
    assert mc._is_running(pid, start)
    assert not mc._is_running(pid, start + "0")  # The PID was given to a later process.
    assert mc._is_running(pid, "")  # Unknown when made, so assume it is the same process.


def test_is_running_is_false_for_an_exited_process():
    process = subprocess.Popen([sys.executable, "-c", ""])
    process.wait(timeout=30)
    assert not mc._is_running(process.pid, "1")


def test_is_running_assumes_the_same_process_when_it_cannot_tell(monkeypatch):
    def not_permitted(pid, sig):
        raise PermissionError

    monkeypatch.setattr(os, "kill", not_permitted)
    monkeypatch.setattr(mc, "_process_start", lambda pid: "")
    assert mc._is_running(1, "123")


def test_process_start_without_proc(monkeypatch):
    """macOS has no /proc, so the start time comes from ps."""

    def no_proc(path):
        raise FileNotFoundError(path)

    calls = []

    def fake_ps(cmd, **kwargs):
        calls.append((cmd, kwargs["env"]["LC_ALL"], kwargs["env"]["TZ"]))
        return subprocess.CompletedProcess(cmd, 0, "Mon Dec 28 10:11:12 2026\n", "")

    monkeypatch.setattr(Path, "read_bytes", no_proc)
    monkeypatch.setattr(subprocess, "run", fake_ps)
    assert mc._process_start(42) == "MonDec281011122026"
    assert calls == [(["ps", "-o", "lstart=", "-p", "42"], "C", "UTC0")]


@pytest.mark.parametrize("error", [FileNotFoundError("ps"), subprocess.TimeoutExpired("ps", 5)])
def test_process_start_is_empty_when_ps_fails(monkeypatch, error):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(Path, "read_bytes", lambda path: b"")
    monkeypatch.setattr(subprocess, "run", fail)
    assert mc._process_start(42) == ""

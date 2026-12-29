"""Temporary copies of a repo, uncommitted changes included, for running mutants in parallel.

`mutation_copies` makes the copies and removes them again. `remove_leftover_copies` removes
those of processes that were killed before they could do so.

A copy's directory is named autoloop-mutation-<repo id>-<pid>-<process start time>-<random>.
That name alone tells who made it, so a copy is recognizable from the moment its directory
exists until its `git worktree` entry is gone. The start time tells a process from a later one
that was given the same PID.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class MutationCopyError(Exception):
    """A copy of the repo could not be made."""


def _git(cwd: Path, *args: str) -> bytes:
    """Run git without the repo's hooks and return its stdout. Raise MutationCopyError on failure.

    The output stays bytes because file names need not be valid UTF-8.
    """
    cmd = ["git", "-c", f"core.hooksPath={os.devnull}", *args]
    result = subprocess.run(cmd, cwd=cwd, capture_output=True)
    if result.returncode != 0:
        detail = os.fsdecode(result.stderr).strip()
        raise MutationCopyError(f"git {args[0]} failed (exit {result.returncode}): {detail}")
    return result.stdout


def _process_start(pid: int) -> str:
    """Return a token for when process `pid` started, or "" if that can't be read."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
        # The process name, in parentheses, may itself contain spaces and parentheses.
        return stat.rsplit(b")", 1)[1].split()[19].decode()
    except (OSError, IndexError):
        pass
    try:
        # No /proc on macOS. Fix the locale and time zone, or the same time could read differently.
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"},
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    return re.sub(r"\W", "", result.stdout)


def _is_running(pid: int, start: str) -> bool:
    """True unless the process that had this PID and start time is certainly gone."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # The PID is in use by another user's process.
    current = _process_start(pid)
    return not start or not current or start == current


def _name_prefix(repo_dir: Path) -> str:
    """Return the start of the directory name of every copy of this repo."""
    git_dir = os.fsdecode(_git(repo_dir, "rev-parse", "--git-common-dir")).removesuffix("\n")
    repo_id = hashlib.sha256(os.fsencode((repo_dir / git_dir).resolve())).hexdigest()[:12]
    return f"autoloop-mutation-{repo_id}-"


def _temp_root() -> Path:
    """Return the system's temporary directory with symlinks resolved, as git lists it."""
    return Path(tempfile.gettempdir()).resolve()


def _worktree_paths(repo_dir: Path) -> list[Path]:
    """Return the path of every worktree of the repo, including those whose directory is gone."""
    output = os.fsdecode(_git(repo_dir, "worktree", "list", "--porcelain"))
    return [
        Path(line.removeprefix("worktree "))
        for line in output.split("\n")
        if line.startswith("worktree ")
    ]


def _copy_files(source: Path, target: Path, names: list[str]) -> None:
    """Copy those of the files `names` that exist in `source`, keeping modes and symlinks."""
    for name in names:
        path = source / name
        # Git lists a deleted file until the deletion is staged. A file is also deleted if a
        # directory took its place, or if a symlink took the place of a directory above it.
        if not os.path.lexists(path) or (path.is_dir() and not path.is_symlink()):
            continue
        if any((source / parent).is_symlink() for parent in Path(name).parents[:-1]):
            continue
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, target / name, follow_symlinks=False)


def _delete_tree(path: Path) -> None:
    """Delete a directory, even if it contains read-only directories. Failures are logged."""
    shutil.rmtree(path, ignore_errors=True)
    if not os.path.lexists(path):
        return
    try:
        path.chmod(0o700)
        for root, dirs, _ in os.walk(path):
            for directory in (Path(root, name) for name in dirs):
                if not directory.is_symlink():
                    directory.chmod(0o700)
        shutil.rmtree(path)
    except OSError as exc:
        logging.warning("Could not delete the temporary worktree %s: %s", path, exc)


def remove_temporary_worktree(repo_dir: Path, path: Path) -> None:
    """Remove a worktree's directory and its entry in git, whichever of them exist.

    `path` must have its symlinks resolved, as git lists it. Nothing in it is saved.
    Problems are logged, not raised, so they can't hide the error that led here.
    """
    # Git accepts a worktree whose directory is gone, but not one that was damaged in use.
    _delete_tree(path)
    try:
        if path in _worktree_paths(repo_dir):
            # The second --force is for an entry that git still had locked when it was stopped.
            _git(repo_dir, "worktree", "remove", "--force", "--force", str(path))
    except MutationCopyError as exc:
        logging.warning("Could not remove the worktree entry of %s: %s", path, exc)


@contextmanager
def mutation_copies(repo_dir: Path, count: int) -> Iterator[list[Path]]:
    """Make `count` copies of `repo_dir`, yield their paths, and remove them on exit.

    `repo_dir` is the root of a git working tree. Each copy is a detached worktree of its HEAD
    in a temporary directory of its own, holding the tracked and untracked files as they are on
    disk now. Ignored files are left out, and so are submodules and other nested repos.

    The files, index, HEAD and branches of `repo_dir` are not changed. Raises
    MutationCopyError if git fails or if the temporary directory is inside `repo_dir`.
    """
    temp_root = _temp_root()
    if temp_root.is_relative_to(repo_dir.resolve()):
        raise MutationCopyError(f"the temporary directory {temp_root} is inside {repo_dir}")
    pid = os.getpid()
    prefix = f"{_name_prefix(repo_dir)}{pid}-{_process_start(pid)}-"
    commit = _git(repo_dir, "rev-parse", "--verify", "HEAD").decode().strip()
    listed = _git(repo_dir, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    # A file with merge conflicts is listed once per version.
    names = list(dict.fromkeys(os.fsdecode(name) for name in listed.split(b"\0") if name))

    paths: list[Path] = []
    try:
        for _ in range(count):
            path = temp_root / f"{prefix}{secrets.token_hex(8)}"
            # Record the path first, so that an interrupt at any later point still removes it.
            paths.append(path)
            path.mkdir(mode=0o700)
            # Copy all files instead of checking them out: a checkout may convert line endings.
            _git(repo_dir, "worktree", "add", "--no-checkout", "--detach", str(path), commit)
            _git(path, "read-tree", "HEAD")
            _copy_files(repo_dir, path, names)
        yield list(paths)
    finally:
        for path in paths:
            remove_temporary_worktree(repo_dir, path)


def remove_leftover_copies(repo_dir: Path) -> None:
    """Remove the copies of this repo whose process no longer exists.

    Copies of running processes and worktrees made by anything else are left alone.
    """
    prefix = _name_prefix(repo_dir)
    pattern = re.compile(re.escape(prefix) + r"(\d+)-(\w*)-[0-9a-f]{16}")
    # A process stopped just before `git worktree add` leaves a directory that git doesn't list.
    found = {*_worktree_paths(repo_dir), *_temp_root().glob(f"{prefix}*")}
    for path in sorted(found):
        match = pattern.fullmatch(path.name)
        if match and not _is_running(int(match[1]), match[2]):
            remove_temporary_worktree(repo_dir, path)

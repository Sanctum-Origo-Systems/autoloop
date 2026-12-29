"""Keep a person's files out of the commits of a run, and in their folder.

Private is every file that git didn't track before the run, also an ignored one. A run can work in
a person's own checkout, and Claude can add, commit, move or stash whatever is there. Aborting a
rebase and switching branches delete what was added.

During a run, the git directory holds a second copy of the private files. Small files are copied,
the others are hard links, which take no space. A copy that is there at the start of a run was left
by a run that was killed.
"""

from __future__ import annotations

import fcntl
import filecmp
import hashlib
import os
import re
import shutil
import stat
import subprocess
import unicodedata
from collections.abc import Collection, Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path

STORE = "autoloop-fix-pr"
KEPT = "autoloop-kept"

# Copy what is no larger, and link what is or once this much was copied.
_MAX_COPY_BYTES = 10 * 1024 * 1024
_MAX_COPIED_BYTES = 200 * 1024 * 1024
# git may change the line ends of a file that it adds. Look for that in files up to this size.
_MAX_TEXT_BYTES = 1024 * 1024

_LINK_MODE = "160000"  # a git repo inside another one

# Folders that tools fill and clean up by themselves, if they are ignored.
_TOOL_FOLDER = re.compile(
    r"(?:^|/)(?:\.?venv|node_modules|__pycache__|\.tox|\.nox|\.cache|\.\w+_cache|[^/]+\.egg-info"
    r"|build|dist|target|htmlcov|coverage|\.next|\.gradle)/"
)

# One file in a commit or in the index: path, mode and the ID of its content.
Entry = tuple[str, str, str]


class PrivateFilesError(RuntimeError):
    """A step that protects private files failed.

    The text can contain the name of a private file, so print it, but don't post it.
    """


def git_checked(repo_dir: Path, *args: str, **kwargs) -> str:
    """Run a git command that must work, and return its stdout."""
    result = subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        **kwargs,
    )
    if result.returncode != 0:
        raise PrivateFilesError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def shown(names: Iterable[str], limit: int = 5) -> str:
    """Return the first names for a message. A name that isn't valid UTF-8 can't be printed."""
    ordered = sorted(names)
    text = ", ".join(ordered[:limit]).encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    more = len(ordered) - limit
    return f"{text} and {more} more" if more > 0 else text


def files_outside_git(repo_dir: Path) -> set[str]:
    """Return every file that git doesn't track, also ignored ones. A repo inside ends in a slash.

    A run can change `.gitignore`, or add an ignored file by force.
    """
    output = git_checked(repo_dir, "ls-files", "--others", "--full-name", "-z", ":/")
    return {name for name in output.split("\0") if name}


def changed_entries(repo_dir: Path, commits: Collection[str]) -> list[Entry]:
    """Return every file that one of the commits added or changed, compared to each parent."""
    if not commits:
        return []
    output = git_checked(
        repo_dir,
        *("diff-tree", "--stdin", "-r", "-m", "--root", "--no-commit-id"),
        *("--raw", "-z", "--no-renames", "--no-abbrev", "--ignore-submodules=none"),
        input="\n".join(commits) + "\n",
    )
    return _parse_raw(output)


def staged_entries(repo_dir: Path, base: str = "HEAD") -> list[Entry]:
    """Return every file that is added or changed in the index, compared to *base*."""
    output = git_checked(
        repo_dir,
        *("diff-index", "--cached", "--raw", "-z", "--no-renames", "--no-abbrev"),
        *("--ignore-submodules=none", base),
    )
    return _parse_raw(output)


def _parse_raw(output: str) -> list[Entry]:
    """Parse git's raw diff format: ":<mode> <mode> <ID> <ID> <status>", then the path."""
    entries = []
    fields = iter(output.split("\0"))
    for field in fields:
        if field.startswith(":"):
            _, mode, _, blob, _ = field.split(" ")
            path = next(fields)
            if mode != "000000":
                entries.append((path, mode, blob))
    return entries


def tree_entries(repo_dir: Path, commit: str) -> list[Entry]:
    """Return every file in a commit."""
    entries = []
    for line in git_checked(repo_dir, "ls-tree", "-r", "-z", "--full-tree", commit).split("\0"):
        state, tab, path = line.partition("\t")
        if tab:
            mode, _, blob = state.split(" ")
            entries.append((path, mode, blob))
    return entries


def _parents(name: str) -> Iterator[str]:
    """Return every folder above a file: "a/b" and "a" for "a/b/c"."""
    while "/" in name:
        name = name.rpartition("/")[0]
        yield name


class PrivateFiles:
    """The private files in a folder: what they are, a second copy, and how to put them back."""

    def __init__(self, repo_dir: Path) -> None:
        self.repo_dir = repo_dir
        self.links: set[str] = set()  # repos inside that the branch has as a submodule
        output = git_checked(
            repo_dir, "config", "--type=bool", "--default=false", "--get", "core.ignorecase"
        )
        self._ignore_case = output.strip() == "true"
        self._set_names(files_outside_git(repo_dir))
        self.top, git_dir = (
            Path(git_checked(repo_dir, "rev-parse", option).rstrip("\n"))
            for option in ("--show-toplevel", "--absolute-git-dir")
        )
        self._hash_name = git_checked(repo_dir, "rev-parse", "--show-object-format").strip()
        self.store, self._kept = git_dir / STORE, git_dir / KEPT
        self._copies, self._linked = self.store / "copies", self.store / "links"
        self._ignored: set[str] = set()  # folders that are ignored as a whole
        self._copied: set[str] = set()  # private files whose content was found in a commit
        self._tracked: set[str] = set()  # files that the branch tracks, so they aren't private
        self.is_leftover = self.store.exists()
        self._lock = None
        if self.names or self.is_leftover:
            self._take_lock(git_dir / f"{STORE}.lock")

    def _take_lock(self, path: Path) -> None:
        """Refuse to work next to another run, which would take the copy for a leftover."""
        self._lock = open(path, "w")  # noqa: SIM115 - held until the end of the run
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._lock.close()
            raise PrivateFilesError("another run is working in this folder") from exc

    def close(self) -> None:
        """Let another run work in this folder."""
        if self._lock:
            self._lock.close()

    def _set_names(self, names: set[str]) -> None:
        self.names = names
        self._keys = {self._key(name.rstrip("/")) for name in names}
        self._repos = {self._key(name.rstrip("/")) for name in names if name.endswith("/")}

    def _key(self, name: str) -> str:
        """Return the form of a name in which two names of the same file are equal."""
        return unicodedata.normalize("NFC", name).casefold() if self._ignore_case else name

    def refresh(self) -> None:
        """List the private files again, after switching to the branch.

        What the branch tracks isn't private, also if the branch before it ignores that file.
        """
        before = self.names
        self._set_names(files_outside_git(self.repo_dir))
        self._tracked = before - self.names

    def has(self, path: str) -> bool:
        """True for a private file, also in a git repo inside."""
        key = self._key(path.rstrip("/"))
        return key in self._keys or not self._repos.isdisjoint(_parents(key))

    # --- What must not be pushed ---

    def find(self, entries: Iterable[Entry]) -> set[tuple[str, str]]:
        """Return the (path, ID) pairs that are private: by name, as a repo inside, or by content.

        Claude can copy or rename a private file, so its content is private under every name.
        """
        found, others = set(), {}
        for path, mode, blob in entries:
            if self.has(path) or (mode == _LINK_MODE and path not in self.links):
                found.add((path, blob))
            elif mode != _LINK_MODE:
                others.setdefault(blob, set()).add(path)
        for blob in self._with_private_content(others):
            found.update((path, blob) for path in others[blob])
        return found

    def _with_private_content(self, blobs: Collection[str]) -> set[str]:
        """Return the IDs whose content is that of a private file, and isn't public already."""
        if not blobs or not self.names:
            return set()
        output = git_checked(
            self.repo_dir,
            *("cat-file", "--batch-check=%(objectname) %(objectsize)"),
            input="\n".join(blobs) + "\n",
        )
        sizes = {int(line.split(" ")[1]) for line in output.splitlines()}
        found: set[str] = set()
        for name in self._files():
            if name not in self.names or self._is_in_ignored_folder(name):
                paths, max_text = (self._linked / name, self.top / name), 0
            else:
                paths, max_text = (self._copies / name, self.top / name), _MAX_TEXT_BYTES
            hits = {blob for path in paths for blob in self._blob_ids(path, sizes, max_text)}
            if hits := hits.intersection(blobs):
                found |= hits
                self._copied.add(name)
        return found - self._public(found)

    def _files(self) -> Iterator[str]:
        """Return the private files, with those of the git repos inside."""
        for name in self.names:
            if not name.endswith("/"):
                yield name
                continue
            for parent, folders, files in os.walk(self.top / name):
                if ".git" in folders:
                    folders.remove(".git")
                yield from (
                    (Path(parent) / file).relative_to(self.top).as_posix() for file in files
                )

    def _is_in_ignored_folder(self, name: str) -> bool:
        return not self._ignored.isdisjoint(_parents(name))

    def _public(self, blobs: Collection[str]) -> set[str]:
        """Return the IDs whose content is on the remote already."""
        if not blobs:
            return set()
        output = git_checked(
            self.repo_dir, "rev-list", "--objects", "--no-object-names", "--remotes=origin"
        )
        return set(blobs).intersection(output.split())

    def _blob_ids(self, path: Path, sizes: Collection[int], max_text: int = 0) -> set[str]:
        """Return the IDs that git may give a file, if one of *sizes* fits.

        A file of up to *max_text* bytes is also looked at with Unix line ends. A file without a
        letter or digit, such as an empty one, says nothing and has no ID here.
        """
        try:
            status = path.lstat()
            if not stat.S_ISREG(status.st_mode) or (
                status.st_size not in sizes and status.st_size > max_text
            ):
                return set()
            data = path.read_bytes()
        except OSError:
            return set()
        if not re.search(rb"\w", data):
            return set()
        versions = {data, data.replace(b"\r\n", b"\n")}
        return {self._blob_id(version) for version in versions if len(version) in sizes}

    def _blob_id(self, data: bytes) -> str:
        return hashlib.new(self._hash_name, b"blob %d\0" % len(data) + data).hexdigest()

    def unstage(self) -> None:
        """Take private files out of the index, because git deletes what is in there."""
        if not self.names:
            return
        output = git_checked(self.repo_dir, "ls-files", "--full-name", "-z", ":/")
        staged = {name for name in output.split("\0") if name and self.has(name)}
        self.set_in_index(staged, {})

    def set_in_index(self, paths: Iterable[str], tree: dict[str, tuple[str, str]]) -> None:
        """Give files in the index the (mode, ID) they have in *tree*, or take them out."""
        nothing = "0", "0" * hashlib.new(self._hash_name).digest_size * 2
        lines = ["{} {}\t{}\0".format(*tree.get(path, nothing), path) for path in paths]
        if lines:
            git_checked(self.repo_dir, "update-index", "-z", "--index-info", input="".join(lines))

    # --- What must not be lost ---

    def in_the_way(self, entries: Iterable[Entry], *, same_is_fine: bool = False) -> set[str]:
        """Return the private files that git would overwrite if it wrote *entries*.

        git does that to an ignored file without asking. With *same_is_fine*, an ignored file with
        the same content doesn't count.
        """
        if not self.names:
            return set()
        tracked = {self._key(path): (mode, blob) for path, mode, blob in entries}
        folders = {folder for path in tracked for folder in _parents(path)}
        listed = None
        found = set()
        for name in self.names:
            key = self._key(name.rstrip("/"))
            if key in tracked:
                mode, blob = tracked[key]
                if name.endswith("/"):
                    if mode != _LINK_MODE:
                        found.add(name)
                    continue
                if same_is_fine:
                    if listed is None:
                        listed = self._listed_by_status()
                    if name not in listed and self._id_when_added(name) == blob:
                        continue
                found.add(name)
            elif key in folders or any(
                tracked.get(folder, (_LINK_MODE,))[0] != _LINK_MODE for folder in _parents(key)
            ):
                found.add(name)
        return found

    def _listed_by_status(self) -> set[str]:
        """Return the files that are neither tracked nor ignored. git refuses to overwrite them."""
        output = git_checked(
            self.repo_dir,
            *("ls-files", "--others", "--exclude-standard", "--full-name", "-z", ":/"),
        )
        return set(output.split("\0"))

    def _id_when_added(self, name: str) -> str:
        """Return the ID that a file would get if it was added."""
        path = self.top / name
        if path.is_symlink():
            return self._blob_id(os.fsencode(os.readlink(path)))
        return git_checked(self.top, "hash-object", "--", name).strip()

    def save(self) -> None:
        """Make the second copy. A folder that is ignored as a whole gets only links."""
        if not self.names:
            return
        output = git_checked(
            self.repo_dir,
            *("ls-files", "--others", "--ignored", "--exclude-standard", "--directory"),
            *("--full-name", "-z", ":/"),
        )
        self._ignored = {name.rstrip("/") for name in output.split("\0") if name.endswith("/")}
        try:
            self.store.mkdir(mode=0o700, exist_ok=True)
            text = "\0".join(sorted(self._ignored))
            (self.store / "folders").write_text(text, "utf-8", "surrogateescape")
            left = _MAX_COPIED_BYTES
            for name in self.names:
                if name.endswith("/"):
                    continue  # nothing here deletes a repo inside
                if self._is_in_ignored_folder(name):
                    self._save_link(name)
                else:
                    left -= self._save_copy(name, left)
        except OSError as exc:
            raise PrivateFilesError(f"could not copy the untracked files: {exc}") from exc

    def _save_link(self, name: str) -> None:
        """Link a file of a tool, such as a virtual environment. One that can't be is left out."""
        target = self._linked / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        try:
            os.link(self.top / name, target, follow_symlinks=False)
        except (OSError, NotImplementedError):
            pass

    def _save_copy(self, name: str, left: int) -> int:
        """Copy a file, or link it if it is large. Return how many bytes were copied."""
        source, target = self.top / name, self._copies / name
        try:
            size = source.lstat().st_size
        except FileNotFoundError:
            return 0  # gone already, such as the temporary file of another program
        target.parent.mkdir(parents=True, exist_ok=True)
        new = self.store / "new"
        new.unlink(missing_ok=True)
        if size > min(_MAX_COPY_BYTES, left):
            try:
                os.link(source, new, follow_symlinks=False)
                os.replace(new, target)
                return 0
            except (OSError, NotImplementedError):
                pass
        try:
            shutil.copy2(source, new, follow_symlinks=False)
        except (PermissionError, FileNotFoundError):
            return 0  # git can't read it either, so it can't be added
        os.replace(new, target)
        return size

    def saved_names(self) -> set[str]:
        """Return the files that the second copy holds."""
        return {*self._saved(self._copies), *self._saved(self._linked)}

    def restore(self) -> None:
        """Put back every private file that is gone from the folder."""
        if not self.store.exists():
            return
        self._copied.update(self._taken_by_git())
        back, failed = [], []
        for part, name in [*self._to_restore()]:
            target = self.top / name
            if os.path.lexists(target):
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                if (part / name).lstat().st_nlink > 1:
                    os.link(part / name, target, follow_symlinks=False)
                else:
                    shutil.copy2(part / name, target, follow_symlinks=False)
                back.append(name)
            except OSError:
                failed.append(name)
        if back:
            print(f"  Put back untracked files that were gone: {shown(back)}")
        if failed:
            raise PrivateFilesError(
                f"could not put back untracked files: {shown(failed)}. Copies are in {self.store}"
            )

    def put_back(self) -> None:
        """Put back every private file that is gone, and remove the second copy.

        If a file was changed, the change stays, and the version from before is kept elsewhere.
        """
        self.restore()
        if not self.store.exists():
            return
        try:
            if changed := [
                name
                for name in self._saved(self._copies)
                if name not in self._tracked
                and self._is_changed(self._copies / name, self.top / name)
            ]:
                self._keep(changed)
            shutil.rmtree(self.store)
        except OSError as exc:
            raise PrivateFilesError(
                f"{exc}. Copies of untracked files are in {self.store}"
            ) from exc

    def _to_restore(self) -> Iterator[tuple[Path, str]]:
        """Return the part of the second copy and the name of every file to put back if it's gone.

        Tools replace the files in their own folders, and old ones would break them. There, only
        what git or a rename took is put back, and a folder that is gone as a whole.
        """
        for name in self._saved(self._copies):
            yield self._copies, name
        try:
            text = (self.store / "folders").read_text("utf-8", "surrogateescape")
        except FileNotFoundError:
            return
        folders = {name for name in text.split("\0") if name}
        gone = {name for name in folders if not (self.top / name).exists()}
        venvs = {name for name in folders if (self._linked / name / "pyvenv.cfg").exists()}
        for name in self._saved(self._linked):
            is_of_tool = _TOOL_FOLDER.search(name) or not venvs.isdisjoint(_parents(name))
            taken = name in self._copied or name in self._tracked
            if not is_of_tool or taken or not gone.isdisjoint(_parents(name)):
                yield self._linked, name

    @staticmethod
    def _saved(folder: Path) -> Iterator[str]:
        """Return the names of the files in a part of the second copy."""
        for parent, folders, files in os.walk(folder):
            links = [name for name in folders if (Path(parent) / name).is_symlink()]
            for file in files + links:
                yield (Path(parent) / file).relative_to(folder).as_posix()

    def _taken_by_git(self) -> set[str]:
        """Return the files from ignored folders that are gone, and whose content git has."""
        blobs: dict[str, set[str]] = {}
        for name in self._saved(self._linked):
            saved = self._linked / name
            if not os.path.lexists(self.top / name):
                for blob in self._blob_ids(saved, {saved.lstat().st_size}):
                    blobs.setdefault(blob, set()).add(name)
        if not blobs:
            return set()
        output = git_checked(
            self.repo_dir, "cat-file", "--batch-check", input="\n".join(blobs) + "\n"
        )
        known = {line.split(" ")[0] for line in output.splitlines() if " blob " in line}
        return set().union(*(blobs[blob] for blob in known - self._public(known)))

    @staticmethod
    def _is_changed(saved: Path, current: Path) -> bool:
        if saved.is_symlink() or current.is_symlink():
            both = saved.is_symlink() and current.is_symlink()
            return not both or os.readlink(saved) != os.readlink(current)
        return not current.is_file() or not filecmp.cmp(saved, current, shallow=False)

    def _keep(self, names: list[str]) -> None:
        """Move the earlier version of changed files to a place where no run removes it."""
        self._kept.mkdir(mode=0o700, exist_ok=True)
        folder = self._kept / datetime.now(UTC).strftime("%Y-%m-%d-%H%M%S-%f")
        for name in names:
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(self._copies / name, target)
        print(f"  Untracked files changed during the run: {shown(names)}")
        print(f"  They stay as they are. The versions from before are in {folder}")

"""Find work in a folder that exists nowhere else, before the folder is removed or reset.

`unsaved_work` is the one check for this. Whatever deletes or resets a folder in which a person or
an agent may have worked calls it itself, so that no caller can forget it. If git can't say, that
counts as unsaved.

Not covered: files that git ignores, such as `.venv` or `.env`, and commits that are only in a
reflog, because every amend and rebase leaves some of those.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path

# An operation that isn't finished, by the file or folder that it keeps in the git folder.
_IN_PROGRESS = {
    "MERGE_HEAD": "a merge in progress",
    "MERGE_AUTOSTASH": "a merge in progress",
    "CHERRY_PICK_HEAD": "a cherry-pick in progress",
    "REVERT_HEAD": "a revert in progress",
    "rebase-merge": "a rebase in progress",
    "rebase-apply": "a rebase in progress",
}
_NOT_ON_REMOTE = "commits that are not on its remote"
_NAMES_SHOWN = 3
_REMOTE_TIMEOUT = 30
# A remote is asked for more commits than this only through its list of branches and tags.
_MAX_LOOKUPS = 10


class GitUnclearError(RuntimeError):
    """Git failed, or answered for another folder."""


def git_output(folder: Path, *args: str, env: dict | None = None, **kwargs) -> str:
    """Run git in *folder* without taking locks, because a person may be working there."""
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
        cwd=folder,
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        env={**os.environ, **env} if env else None,
        **kwargs,
    )
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        raise GitUnclearError(lines[-1] if lines else f"git {args[0]} failed")
    return result.stdout


def _split(output: str) -> list[str]:
    return [entry for entry in output.split("\0") if entry]


def _git_dir(folder: Path) -> Path:
    """Return the git folder of the worktree at *folder*, and make sure that git means this one."""
    root = git_output(folder, "rev-parse", "--show-toplevel").removesuffix("\n")
    if Path(root).resolve() != folder.resolve():
        raise GitUnclearError("it is not a git worktree any more")
    return Path(git_output(folder, "rev-parse", "--absolute-git-dir").removesuffix("\n"))


def operations_in_progress(folder: Path) -> list[str]:
    """Return the merge, rebase, cherry-pick or revert that isn't finished in *folder*."""
    git_dir = _git_dir(folder)
    found = [what for name, what in _IN_PROGRESS.items() if os.path.lexists(git_dir / name)]
    return list(dict.fromkeys(found))


def commits_on_no_branch(folder: Path) -> list[str]:
    """Describe the commits that only the HEAD of this worktree, or a ref of its own, has."""
    refs = ["HEAD", "--glob=refs/worktree/*"]
    elsewhere = ["--not", "--branches", "--tags", "--remotes"]
    count = int(git_output(folder, "rev-list", "--count", *refs, *elsewhere))
    return [f"{count} commit{'s' if count > 1 else ''} on no branch"] if count else []


def hidden_edits(folder: Path) -> dict[str, str]:
    """Return the edited files that `git status` doesn't show, with the flag that hides them.

    That is a file marked `assume-unchanged` (flag "h" or "s") or `skip-worktree` ("S"). A file
    that is missing is no edit: a sparse checkout leaves files out on purpose.
    """
    flags = {}
    for entry in _split(git_output(folder, "ls-files", "-v", "-z")):
        if entry[0] == "S" or entry[0].islower():
            flags[entry[2:]] = entry[0]
    if not flags:
        return {}
    index = git_output(folder, "rev-parse", "--git-path", "index").removesuffix("\n")
    handle, copy = tempfile.mkstemp(prefix="autoloop-index-")
    os.close(handle)
    try:
        # Take the marks off in a copy of the index, and let git compare.
        shutil.copyfile(folder / index, copy)
        env, plain = {"GIT_INDEX_FILE": copy}, ("-c", "core.sparseCheckout=false")
        names = "\0".join(flags)
        for option in ("--no-assume-unchanged", "--no-skip-worktree"):
            git_output(
                folder, *plain, "update-index", "-z", option, "--stdin", env=env, input=names
            )
        changed = git_output(
            folder, *plain, "diff-files", "--name-only", "-z", "--diff-filter=d", env=env
        )
    finally:
        os.unlink(copy)
    return {name: flags[name] for name in _split(changed) if name in flags}


def is_bytecode(name: str) -> bool:
    """True for a file that Python makes again. These would keep every worktree of some repos."""
    return name.endswith(".pyc") and "__pycache__/" in name


def _is_derived(entry: str) -> bool:
    return entry.startswith("?? ") and is_bytecode(entry)


def _raise(error: OSError) -> None:
    raise error


def _tracked(folder: Path) -> tuple[list[str], list[str]]:
    """Return the folders with tracked files in *folder*, and the submodules."""
    folders, submodules = {}, {}
    for entry in _split(git_output(folder, "ls-files", "--stage", "-z")):
        name = entry.split("\t", 1)[1]
        if entry.startswith("160000 "):
            submodules[name] = None
        while (name := os.path.dirname(name)) and name not in folders:
            folders[name] = None
    return list(folders), list(submodules)


def _files_in(folder: Path, name: str) -> list[str]:
    """Return the files in the folder of a submodule that isn't checked out. Git ignores them."""
    if not (folder / name).is_dir() or (folder / name).is_symlink():
        return []  # git status shows a change, and what is there now
    return [
        os.path.relpath(os.path.join(root, file), folder)
        for root, _, files in os.walk(folder / name, onerror=_raise)
        for file in files
    ]


def _submodule_repos(git_dir: Path) -> Iterator[tuple[str, Path]]:
    """Yield the name and folder of each submodule's repo in *git_dir*, the git folder of a worktree.

    They stay there after `git submodule deinit` or `git rm`, and go with the worktree.
    """
    top = git_dir / "modules"
    if not top.is_dir():
        return
    for root, dirs, files in os.walk(top, onerror=_raise):
        if "HEAD" in files or {"objects", "refs"} <= {*dirs}:
            yield os.path.relpath(root, top).replace("/modules/", "/"), Path(root)
            dirs[:] = [name for name in dirs if name == "modules"]  # of its own submodules


def _ask_remote(folder: Path, *args: str, env: dict | None = None) -> str:
    """Run a git command that needs the network. It must not wait for a password."""
    quiet = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true", "SSH_ASKPASS_REQUIRE": "never"}
    env = {**quiet, **(env or {})}
    try:
        return git_output(folder, *args, env=env, timeout=_REMOTE_TIMEOUT, stdin=subprocess.DEVNULL)
    except (GitUnclearError, OSError, subprocess.SubprocessError):
        return ""


def _is_on_remote(url: str, commit: str) -> bool:
    """True if the remote at *url* gives out *commit*, also one that no branch or tag there has."""
    # In a repo that has the commit, `git fetch` doesn't ask the remote.
    with tempfile.TemporaryDirectory(prefix="autoloop-fetch-") as tmp:
        empty = Path(tmp)
        git_output(empty, "init", "--quiet", "--bare")
        _ask_remote(empty, "fetch", "--quiet", "--no-tags", "--depth=1", "--", url, commit)
        try:
            git_output(empty, "cat-file", "-e", f"{commit}^{{commit}}")
        except GitUnclearError:
            return False
        return True


def _remote_urls(repo: Path, env: dict | None = None) -> list[str]:
    names = git_output(repo, "remote", env=env).split()
    urls = [git_output(repo, "remote", "get-url", name, env=env).strip() for name in names]
    # A relative URL would be relative to the wrong folder.
    return [str(repo / url) if url.startswith(("./", "../")) else url for url in urls]


def _has_own_commits(repo: Path, pinned: str | None, env: dict | None = None) -> bool:
    """True if the submodule *repo* has commits that its remote doesn't have.

    A tag, or the commit that a submodule is pinned to, need not be on a branch of the remote. Git
    doesn't record where these came from, so the remote is asked. Without an answer, they count.

    *pinned* is None before the repo is removed. If the worktree is only reset, *pinned* is the
    commit that the submodule has afterwards. Then tags count as safe: the repo stays.
    """

    def count(start: str, *known: str) -> int:
        args = (start, "--not", "--remotes", *safe, *known)
        return int(git_output(repo, "rev-list", "--count", *args, env=env))

    safe = []
    if not count("--all"):
        return False
    head = git_output(repo, "rev-parse", "HEAD", env=env).strip()
    if pinned is not None:
        safe = ["--tags", *([head] if head == pinned else [])]
        if not count("--all"):
            return False
    refs = git_output(
        repo, "for-each-ref", "--format=%(objectname) %(*objectname) %(refname)", env=env
    )
    tips = {head}
    for line in refs.splitlines():
        commit, _, rest = line.partition(" ")
        peeled, _, name = rest.partition(" ")
        if not name.startswith("refs/remotes/"):
            tips.add(peeled or commit)
    known: set[str] = set()
    for remote in git_output(repo, "remote", env=env).split():
        listed = _ask_remote(repo, "ls-remote", remote, env=env)
        known |= tips & {line.split("\t")[0] for line in listed.splitlines()}
    left = [tip for tip in sorted(tips - known) if count(tip, *known)]
    # The HEAD of another worktree of this submodule isn't among the tips, for example.
    if len(left) > _MAX_LOOKUPS or count("--all", *known, *left):
        return True
    urls = _remote_urls(repo, env)
    return not all(any(_is_on_remote(url, tip) for url in urls) for tip in left)


def _work_in_repo(repo: Path, pinned: str | None) -> list[str]:
    """Return what only *repo* has, the git folder of a submodule. It may not be checked out."""
    # Its settings can name a folder that is gone, and git would then refuse to run.
    env = {"GIT_DIR": str(repo), "GIT_WORK_TREE": str(repo)}
    found = [_NOT_ON_REMOTE] if _has_own_commits(repo, pinned, env) else []
    if git_output(repo, "diff", "--cached", "--name-only", "HEAD", env=env):
        found.append("staged changes")
    return found


def same_as_index(folder: Path, names: list[str]) -> set[str]:
    """Return the files among *names* that hold exactly what git writes for the staged version.

    Git can list such a file as changed, and `git checkout` doesn't change that: for example one
    that was committed with CRLF although `.gitattributes` says `text`, or without its LFS filter.
    """
    wanted, stages = {*names}, {}
    for entry in _split(git_output(folder, "ls-files", "--stage", "-z")) if names else ():
        info, name = entry.split("\t", 1)
        mode, blob, stage = info.split()
        if name in wanted and stage == "0" and mode in ("100644", "100755") and "\n" not in name:
            stages[name] = (mode, blob)
    files = {}
    for name, (mode, blob) in stages.items():
        path = folder / name
        if path.is_symlink() or not path.is_file():
            continue
        if bool(path.stat().st_mode & 0o100) == (mode == "100755"):
            files[name] = blob
    if not files:
        return set()
    # The sizes that git prints are those before the filters, so separate the files with a mark.
    mark = f"autoloop-{uuid.uuid4()}".encode()
    lines = [f"{blob} {name}" for name, blob in files.items()]
    result = subprocess.run(
        ["git", "--no-optional-locks", "cat-file", "--filters", f"--batch={mark.decode()}"],
        cwd=folder,
        input=os.fsencode("\n".join([*lines, ""])),
        capture_output=True,
    )
    parts = (b"\n" + result.stdout).split(b"\n" + mark + b"\n")[1:]
    if result.returncode != 0 or len(parts) != len(files):
        return set()
    parts[-1] = parts[-1].removesuffix(b"\n")
    return {
        name
        for name, part in zip(files, parts, strict=True)
        if (folder / name).read_bytes() == part
    }


def nested_worktrees(folder: Path) -> list[str]:
    """Return the worktrees of the same repo that are inside *folder*, as names in it."""
    top, found = folder.resolve(), []
    for line in git_output(folder, "worktree", "list", "--porcelain").splitlines():
        if not line.startswith("worktree "):
            continue
        path = Path(line.removeprefix("worktree ")).resolve()
        if path != top and path.is_relative_to(top) and (path / ".git").is_file():
            found.append(path.relative_to(top).as_posix())
    return found


def _pinned(folder: Path, name: str, ref: str | None) -> str | None:
    """Return the commit that the submodule *name* has on *ref*, "" for none, or None without ref."""
    if ref is None:
        return None
    try:
        entry = git_output(folder, "ls-tree", ref, "--", f":(top,literal){name}").split()
    except GitUnclearError:
        return ""  # a submodule can lack a new commit until it is updated
    return entry[2] if entry and entry[1] == "commit" else ""


def submodule_commits_at_risk(folder: Path, target: str) -> list[str]:
    """Describe what is lost if git checks out *target* and moves the submodules along.

    That is a commit that only the HEAD of a submodule has, and that its remote doesn't have.
    """
    found = []
    for name in _tracked(folder)[1]:
        repo = folder / name
        if not os.path.lexists(repo / ".git"):
            continue
        head = git_output(repo, "rev-parse", "HEAD").strip()
        pinned = _pinned(folder, name, target)
        if head != pinned and (what := commits_on_no_branch(repo)):
            if not any(_is_on_remote(url, head) for url in _remote_urls(repo)):
                found += [f"{name}: {w}" for w in what]
        found += [f"{name}: {w}" for w in submodule_commits_at_risk(repo, pinned or "HEAD")]
    return found


def _find(folder: Path, reset_to: str | None, pinned: str | None = None, seen=None) -> list[str]:
    """See `unsaved_work`. For a submodule, *seen* has the repos that were already looked at."""
    is_submodule, seen = seen is not None, set() if seen is None else seen
    git_dir = _git_dir(folder)
    seen.add(git_dir.resolve())
    found = operations_in_progress(folder)
    if not is_submodule:
        found += commits_on_no_branch(folder)
    elif _has_own_commits(folder, pinned):
        # The commits of a submodule go with the worktree, unless its remote has them.
        found.append(_NOT_ON_REMOTE)
    status = _split(
        git_output(
            folder,
            *("status", "--porcelain", "-z", "--no-renames"),
            *("--untracked-files=all", "--ignore-submodules=none"),
        )
    )
    # Git leaves these alone when it resets the folder around them.
    nested = nested_worktrees(folder)
    same = same_as_index(folder, [entry[3:] for entry in status if entry.startswith(" M ")])
    harmless = {f" M {name}" for name in same} | {f"?? {name}/" for name in nested}
    found += [entry[3:] for entry in status if entry not in harmless and not _is_derived(entry)]
    found += [f"{name} (hidden from git status)" for name in hidden_edits(folder)]
    folders, submodules = _tracked(folder)
    # Git status doesn't show a repo in a folder whose files are tracked here.
    found += [
        f"{name}/.git"
        for name in folders
        if name not in nested and os.path.lexists(folder / name / ".git")
    ]
    if reset_to is None:
        found += [f"{name}: {what}" for name in nested for what in _find(folder / name, None)]
    for name in submodules:
        if os.path.lexists(folder / name / ".git"):
            commit = _pinned(folder, name, reset_to)
            # A submodule of a submodule isn't reset to anything known here.
            inside = _find(folder / name, commit or None, commit, seen)
            found += [f"{name}: {what}" for what in inside]
        else:
            found += _files_in(folder, name)
    if not is_submodule:
        for name, repo in _submodule_repos(git_dir):
            if repo.resolve() not in seen:
                pin = None if reset_to is None else ""
                found += [f"{name}: {what}" for what in _work_in_repo(repo, pin)]
    return list(dict.fromkeys(found))


def unsaved_work(folder: Path, reset_to: str | None = None) -> list[str]:
    """List what removing *folder*, the root of a git worktree, would lose.

    With *reset_to*, a branch or commit, list what resetting the folder to it would lose. The
    folders of worktrees inside and the repos of submodules then stay.

    The list has file names and short descriptions, and is empty only if nothing would be lost.
    A folder that doesn't exist has nothing to lose.
    """
    if not os.path.lexists(folder):
        return []
    try:
        return _find(Path(folder), reset_to)
    except (GitUnclearError, OSError, ValueError, IndexError) as exc:
        return [f"git can't read it: {exc}"]


def describe_names(work: list[str]) -> str:
    """Return the first few entries of *work* as text for one line."""
    # A file name can hold line breaks and other characters that would garble a log.
    shown = [name if name.isprintable() else ascii(name) for name in work[:_NAMES_SHOWN]]
    more = len(work) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def describe_unsaved(work: list[str]) -> str:
    """Return the first few entries of `unsaved_work` as text for one line."""
    return f"unsaved work: {describe_names(work)}"


def lock_reason(folder: Path) -> str | None:
    """Return why the worktree at *folder* is locked, or None if it isn't."""
    if not os.path.lexists(folder):
        return None
    try:
        lock = _git_dir(folder) / "locked"
        if not lock.exists():
            return None
        reason = lock.read_text(errors="replace").strip()
    except (GitUnclearError, OSError):
        return None  # `unsaved_work` says that git can't read it
    return f"it is locked{f' ({reason})' if reason else ''}"

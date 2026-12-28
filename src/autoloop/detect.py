"""Work out a repo's test command, lint command and test files, by reading its files only."""

from __future__ import annotations

import fnmatch
import json
import re
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from urllib.parse import urlparse

from autoloop.init import infer_test_pattern

# Returns the content of a file in the repo root, or None if it doesn't exist.
Read = Callable[[str], bytes | None]

MAKEFILES = ("GNUmakefile", "makefile", "Makefile")
_NPM_PLACEHOLDER = "no test specified"
# The lock file that shows which tool runs the scripts in package.json.
_JS_RUNNERS = (
    ("pnpm-lock.yaml", "pnpm"),
    ("yarn.lock", "yarn"),
    ("bun.lock", "bun run"),
    ("bun.lockb", "bun run"),
)


@dataclass(frozen=True)
class Command:
    """A command that the repo uses, and the file that shows it."""

    command: str
    source: str


def repo_from_url(url: str) -> str | None:
    """Return owner/repo from the URL of a git remote, or None if it has another shape."""
    url = url.strip().rstrip("/").removesuffix(".git")
    if "://" in url:
        path = urlparse(url).path
    else:
        # git@github.com:owner/repo, but not a local path
        host, colon, path = url.partition(":")
        if not colon or "/" in host:
            return None
    path = path.strip("/")
    return path if re.fullmatch(r"[\w.-]+/[\w.-]+", path) else None


def _text(read: Read, path: str) -> str:
    """Return the text of *path*, or an empty string if it is missing."""
    return (read(path) or b"").decode(errors="replace")


# --- package.json ---


def _js_script(read: Read, name: str) -> list[Command]:
    """Return the command that runs the script *name* of package.json, if it has one."""
    try:
        scripts = json.loads(_text(read, "package.json").removeprefix("\ufeff"))["scripts"]
        script = scripts.get(name)
    except (ValueError, KeyError, TypeError, AttributeError):
        return []
    if not isinstance(script, str) or not script.strip() or _NPM_PLACEHOLDER in script:
        return []
    for lock_file, runner in _JS_RUNNERS:
        if read(lock_file) is not None:
            return [Command(f"{runner} {name}", "package.json")]
    return [Command("npm test" if name == "test" else f"npm run {name}", "package.json")]


# --- pyproject.toml ---


def _table(data: object, *keys: str) -> dict:
    """Return the table at *keys* in *data*, or an empty one if there is none."""
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    return data if isinstance(data, dict) else {}


def _requires(entries: object, package: str) -> bool:
    """Return True if a dependency list or table names *package* or one of its plugins."""
    if not isinstance(entries, (list, dict)):
        return False
    return any(isinstance(entry, str) and re.match(rf"{package}\b", entry) for entry in entries)


def _python_command(read: Read, tool: str, args: str = "") -> list[Command]:
    """Return the command that runs the Python *tool*, if pyproject.toml uses that tool."""
    try:
        data = tomllib.loads(_text(read, "pyproject.toml"))
    except tomllib.TOMLDecodeError:
        return []
    project, groups = _table(data, "project"), _table(data, "dependency-groups")
    extras = _table(project, "optional-dependencies")
    in_uv = _table(data, "tool", "uv").get("dev-dependencies")
    extra = next((name for name, entries in extras.items() if _requires(entries, tool)), None)
    group = next((name for name, entries in groups.items() if _requires(entries, tool)), None)
    poetry = _table(data, "tool", "poetry")
    poetry_tables = [poetry.get("dependencies"), poetry.get("dev-dependencies")]
    poetry_tables += [
        _table(entry).get("dependencies") for entry in _table(poetry, "group").values()
    ]
    direct = any(_requires(e, tool) for e in (project.get("dependencies"), in_uv, *poetry_tables))
    configured = tool in _table(data, "tool")
    if not (direct or extra or group or configured):
        return []

    prefix = ""
    if read("uv.lock") is not None:
        # uv only installs the project's own dependencies and the dev group unless asked for more.
        if direct or _requires(groups.get("dev"), tool) or not (extra or group):
            prefix = "uv run "
        else:
            prefix = f"uv run --group {group} " if group else f"uv run --extra {extra} "
    elif read("poetry.lock") is not None:
        prefix = "poetry run "
    return [Command(f"{prefix}{tool}{args}", "pyproject.toml")]


# --- Makefile ---


def _make_target(read: Read, name: str) -> list[Command]:
    """Return the command that runs the target *name* of the Makefile, if it has one."""
    for path in MAKEFILES:  # make reads the first of these that exists
        if read(path) is not None:
            # A rule may name several targets. `name := value` sets a variable.
            other = r"[\w./-]+[ \t]+"
            rule = rf"^(?:{other})*{name}(?:[ \t]+[\w./-]+)*[ \t]*::?(?![:=])"
            found = re.search(rule, _text(read, path), re.MULTILINE)
            return [Command(f"make {name}", path)] if found else []
    return []


# --- What setup needs ---


def find_test_commands(read: Read) -> list[Command]:
    """Return every command that looks like it runs the repo's tests."""
    commands = _js_script(read, "test") + _python_command(read, "pytest")
    commands += _make_target(read, "test")
    if read("Cargo.toml") is not None:
        commands.append(Command("cargo test", "Cargo.toml"))
    if read("go.mod") is not None:
        commands.append(Command("go test ./...", "go.mod"))
    return commands


def find_lint_commands(read: Read) -> list[Command]:
    """Return every command that looks like it lints the repo."""
    commands = _js_script(read, "lint") + _python_command(read, "ruff", " check")
    return commands + _make_target(read, "lint")


_PYTHON_TESTS = ("tests/*.py", "*/tests/*.py", "test/*.py", "*test_*.py", "*_test.py")
_JS_TESTS = ("src/**/*.test.*", "*.test.*", "*.spec.*", "*__tests__/*", "test/*", "tests/*")
# These also match helpers and fixtures, so they only count if no other pattern matches.
_WHOLE_FOLDERS = ("*__tests__/*", "test/*", "tests/*")
_GO_TESTS = ("*_test.go",)
_RUST_TESTS = ("tests/*.rs", "*/tests/*.rs")
# What a test command contains, with the patterns for its test files.
_PATTERNS = (
    (r"\bpytest\b|\bpy\.test\b", _PYTHON_TESTS),
    (r"\b(npm|pnpm|yarn|bun|jest|vitest|mocha)\b", _JS_TESTS),
    (r"\bgo test\b", _GO_TESTS),
    (r"\bcargo\b", _RUST_TESTS),
)
_ANY_TESTS = _PYTHON_TESTS + _JS_TESTS + _GO_TESTS + _RUST_TESTS


def find_test_pattern(test_command: str, files: Iterable[str]) -> tuple[str, int]:
    """Return the glob that matches the most test files among *files*, and how many it matches.

    `autoloop init`'s pattern for *test_command* wins a tie, and is the answer if none matches.
    """
    inferred = infer_test_pattern(test_command)
    if inferred == "":  # a build command, which runs no tests
        return "", 0
    known = [patterns for regex, patterns in _PATTERNS if re.search(regex, test_command)]
    candidates = [pattern for patterns in known for pattern in patterns] or list(_ANY_TESTS)
    if inferred:
        candidates.insert(0, inferred)
    files = list(files)
    by_name = [pattern for pattern in candidates if pattern not in _WHOLE_FOLDERS]
    for patterns in (by_name, _WHOLE_FOLDERS):
        usable = [pattern for pattern in patterns if pattern in candidates]
        counts = [sum(fnmatch.fnmatch(file, pattern) for file in files) for pattern in usable]
        if best := max(counts, default=0):
            return usable[counts.index(best)], best
    return (inferred or (known[0][0] if known else "")), 0

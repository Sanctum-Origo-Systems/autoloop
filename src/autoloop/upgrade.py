"""Preview the changes an already set-up repo needs to match the installed autoloop version.

Read-only: it fetches the default branch and reads autoloop's files from there, never from the
main checkout.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from autoloop import __version__
from autoloop.config import AutoLoopConfig, default_branch_name, default_branch_ref
from autoloop.init import DENY_LIST

CONFIG_PATH = "autoloop.toml"
SETTINGS_PATH = ".claude/settings.json"
ALLOW_KEY = "permissions.allow"
DENY_KEY = "permissions.deny"
ASK_KEY = "permissions.ask"
GIT_RM_RULE = "Bash(git rm *)"
MORE_ACCESS = "GIVES AGENTS MORE ACCESS"


class UpgradeError(Exception):
    """The preview could not be made."""


@dataclass(frozen=True)
class Change:
    """Entries to add to the list at *key* (dotted, created if absent) in the file *path*."""

    path: str
    key: str
    rules: tuple[str, ...]


@dataclass(frozen=True)
class Message:
    """Something a person has to do in the file *path*: *text* says what, *paste* is exact."""

    path: str
    text: str
    paste: str


@dataclass(frozen=True)
class RepoState:
    """The repo as it is on the fetched default branch, which cfg.default_branch names."""

    cfg: AutoLoopConfig

    def read(self, path: str) -> bytes | None:
        """Return the content of *path* (relative to the repo root), or None if it is missing."""
        repo_dir = Path(self.cfg.project_dir)
        ref = f"refs/remotes/{default_branch_ref(self.cfg)}"
        if not _git(repo_dir, "ls-tree", "--full-tree", ref, "--", path):
            return None
        return _git(repo_dir, "show", f"{ref}:{path}")


def _git(repo_dir: Path, *args: str) -> bytes:
    """Run git without letting it prompt; return its stdout or raise UpgradeError with its error."""
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo_dir,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except FileNotFoundError as exc:
        raise UpgradeError(f"could not run git: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise UpgradeError(f"git {args[0]} failed (exit {result.returncode}): {detail}")
    return result.stdout


# --- Reading the default branch ---


def _origin_default_branch(repo_dir: Path) -> str:
    """Ask origin for its default branch, because the local origin/HEAD may be unset or stale."""
    output = _git(repo_dir, "ls-remote", "--symref", "origin", "HEAD").decode(errors="replace")
    if match := re.search(r"^ref: refs/heads/(.+)\tHEAD$", output, re.MULTILINE):
        return match[1]
    return default_branch_name(AutoLoopConfig(project_dir=str(repo_dir)))


def _fetch_state(repo_dir: Path, branch: str) -> RepoState:
    """Fetch *branch*, updating only origin/<branch>, and read autoloop.toml from it.

    The returned state's cfg only has the fields that name the repo: repo, project_dir and
    default_branch. The last is what autoloop.toml sets, or *branch* if it sets none.
    """
    # The explicit refspec updates origin/<branch> even in a single-branch clone.
    _git(
        repo_dir,
        *("fetch", "--no-tags", "--no-recurse-submodules", "origin"),
        f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
    )
    cfg = AutoLoopConfig(project_dir=str(repo_dir), default_branch=branch)
    content = RepoState(cfg).read(CONFIG_PATH)
    if content is None:
        raise UpgradeError(
            f"{CONFIG_PATH} not found on {default_branch_ref(cfg)}. "
            "Run `autoloop init` to set up this repo, and merge the files it creates."
        )
    try:
        data = tomllib.loads(content.decode())
    except ValueError as exc:
        raise UpgradeError(
            f"{CONFIG_PATH} on {default_branch_ref(cfg)} is not valid TOML: {exc}"
        ) from exc
    for key in ("repo", "default_branch"):
        if not isinstance(data.get(key, ""), str):
            raise UpgradeError(f"{key} in {CONFIG_PATH} must be a string")
    # The same precedence as load_config().
    cfg.repo = os.environ.get("AUTOLOOP_REPO") or data.get("repo", cfg.repo)
    cfg.default_branch = data.get("default_branch") or branch
    return RepoState(cfg)


def load_state(repo_dir: Path) -> RepoState:
    """Fetch the default branch and return the repo's state there.

    As elsewhere in autoloop, default_branch in autoloop.toml wins over origin's own default. If
    they differ, the files are read from the branch that autoloop.toml names.
    """
    branch = _origin_default_branch(repo_dir)
    state = _fetch_state(repo_dir, branch)
    configured = state.cfg.default_branch
    if configured != branch:
        state = _fetch_state(repo_dir, configured)
        state.cfg.default_branch = configured
    return state


# --- Steps ---


class _UnrecognisedSettings(Exception):
    """.claude/settings.json is missing or has a shape the steps don't know."""


def _permission_rules(state: RepoState) -> tuple[list[str], list[str], list[str]]:
    """Return the allow, deny and ask rules of .claude/settings.json; an absent list is empty."""
    content = state.read(SETTINGS_PATH)
    if content is None:
        raise _UnrecognisedSettings("is missing on the default branch")
    try:
        settings = json.loads(content)
    except ValueError as exc:
        raise _UnrecognisedSettings(f"is not valid JSON ({exc})") from exc
    if not isinstance(settings, dict):
        raise _UnrecognisedSettings("is not a JSON object")
    permissions = settings.get("permissions", {})
    if not isinstance(permissions, dict):
        raise _UnrecognisedSettings("has a `permissions` that is not an object")
    lists = []
    for name in ("allow", "deny", "ask"):
        rules = permissions.get(name, [])
        if not isinstance(rules, list) or not all(isinstance(rule, str) for rule in rules):
            raise _UnrecognisedSettings(f"has a `permissions.{name}` that is not a list of rules")
        lists.append(rules)
    return lists[0], lists[1], lists[2]


def _bash_pattern(rule: str) -> str | None:
    """Return the command pattern of a Bash permission rule, or None for another tool's rule."""
    if rule == "Bash":
        return "*"
    match = re.fullmatch(r"Bash\((.*)\)", rule, re.DOTALL)
    # `git rm:*` is another way to write `git rm *`.
    return re.sub(r":\*$", " *", match[1]) if match else None


def _pattern_matches(pattern: str, command: str) -> bool:
    """Return True if *pattern*, where `*` stands for any text, matches all of *command*."""
    regex = ".*".join(re.escape(part) for part in pattern.split("*"))
    return re.fullmatch(regex, command, re.DOTALL) is not None


def _rule_matches(rule: str, command: str) -> bool:
    """Return True if the permission rule *rule* matches the Bash command *command*."""
    pattern = _bash_pattern(rule)
    return pattern is not None and _pattern_matches(pattern, command)


# No rule spells out this argument, so only a rule that covers `git rm` on any file matches.
_GIT_RM_ANY_FILE = "git rm \0"


def git_rm_rule(state: RepoState) -> Change | Message | None:
    """Let agents delete files with `git rm`, unless the repo already has a rule for it."""
    try:
        allow, deny, ask = _permission_rules(state)
    except _UnrecognisedSettings as exc:
        text = f"{exc}. Fix that, then add this to {ALLOW_KEY}:"
        return Message(SETTINGS_PATH, text, json.dumps(GIT_RM_RULE))
    if any(_rule_matches(rule, _GIT_RM_ANY_FILE) for rule in allow):
        return None
    # `Bash(git rm)` only covers the bare command, but it still shows what the user wants.
    chosen = deny + ask
    if any(_rule_matches(rule, cmd) for rule in chosen for cmd in (_GIT_RM_ANY_FILE, "git rm")):
        return None
    return Change(SETTINGS_PATH, ALLOW_KEY, (GIT_RM_RULE,))


def _resolve_tool_globs(rules: list[str]) -> list[str]:
    """Replace tool-name globs that match Bash, such as `*`, with `Bash`.

    Claude Code accepts these globs in deny and ask rules, but ignores them in allow rules.
    """
    return ["Bash" if fnmatch.fnmatchcase("Bash", rule) else rule for rule in rules]


# The next two take an *entry* from DENY_LIST, whose only `*` is at the end.


def _deny_covers(rule: str, entry: str) -> bool:
    """Return True if the deny rule *rule* blocks the command of *entry* with any arguments."""
    command = _bash_pattern(entry).removesuffix("*").rstrip()
    # As for `git rm`, no rule spells out this argument.
    return _rule_matches(rule, f"{command} \0")


def _overlaps(rule: str, entry: str) -> bool:
    """Return True if some Bash command matches both *rule* and *entry*."""
    pattern = _bash_pattern(rule)
    if pattern is None:
        return False
    prefix = _bash_pattern(entry).removesuffix("*")
    # `gh *` also matches a bare `gh`.
    if _pattern_matches(pattern, prefix.rstrip()):
        return True
    # Otherwise the start of a command that *rule* matches has to be the entry's fixed text.
    return any(_pattern_matches(pattern[:end], prefix) for end in range(len(pattern) + 1))


def deny_rules(state: RepoState) -> list[Change | Message]:
    """Add the missing DENY_LIST entries, except those that would block what the user allowed."""
    try:
        allow, deny, ask = _permission_rules(state)
    except _UnrecognisedSettings as exc:
        text = f"{exc}. Fix that, then add any of these that are missing to {DENY_KEY}:"
        return [Message(SETTINGS_PATH, text, ",\n".join(json.dumps(e) for e in DENY_LIST))]
    deny, ask = _resolve_tool_globs(deny), _resolve_tool_globs(ask)
    to_add: list[str] = []
    messages: list[Change | Message] = []
    for entry in DENY_LIST:
        if any(_deny_covers(rule, entry) for rule in deny):
            continue
        # A deny rule beats an allow or ask rule, however specific that one is.
        chosen = [
            f"`{rule}` in {key}"
            for key, rules in ((ALLOW_KEY, allow), (ASK_KEY, ask))
            for rule in rules
            if _overlaps(rule, entry)
        ]
        if chosen:
            text = (
                f"has {', '.join(chosen)}, so `{entry}` is left out: it would block commands "
                f"you chose to allow or be asked about. To block them anyway, add this to {DENY_KEY}:"
            )
            messages.append(Message(SETTINGS_PATH, text, json.dumps(entry)))
        else:
            to_add.append(entry)
    changes = [Change(SETTINGS_PATH, DENY_KEY, tuple(to_add))] if to_add else []
    return changes + messages


# Each step reads the state and returns a change, a message for a person, a list of these, or None
# if there is nothing to do. Register each on its own line.
STEPS: dict[str, Callable[[RepoState], Change | Message | list[Change | Message] | None]] = {
    "git-rm-rule": git_rm_rule,
    "deny-rules": deny_rules,
}


# --- Preview ---


def format_preview(cfg: AutoLoopConfig, results: list[Change | Message | None]) -> str:
    """Return the preview text for the step *results*."""
    changes = [r for r in results if isinstance(r, Change)]
    messages = [r for r in results if isinstance(r, Message)]
    lines = [
        f"autoloop {__version__}",
        f"Repo: {cfg.repo}",
        f"Default branch: {default_branch_name(cfg)}",
        "",
    ]
    if changes:
        lines.append("Will change:")
        for change in changes:
            mark = f"  {MORE_ACCESS}" if change.key == ALLOW_KEY else ""
            lines.append(f"  {change.path}")
            lines += [f"    add to {change.key}: {rule}{mark}" for rule in change.rules]
        lines.append("")
    if messages:
        lines.append("Needs a person:")
        for message in messages:
            lines.append(f"  {message.path} {message.text}")
            lines += [f"    {line}" for line in message.paste.splitlines()]
        lines.append("")
    if changes or messages:
        lines.append("This is a preview. Nothing was changed.")
    else:
        lines.append("Nothing to do.")
    return "\n".join(lines)


def run_upgrade(repo_dir: Path) -> int:
    """Print the upgrade preview for the repo at *repo_dir*; return the exit code."""
    try:
        state = load_state(repo_dir)
        results: list[Change | Message | None] = []
        for step in STEPS.values():
            result = step(state)
            results += result if isinstance(result, list) else [result]
    except UpgradeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(format_preview(state.cfg, results))
    return 0

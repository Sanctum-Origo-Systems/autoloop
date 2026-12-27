"""Preview the changes an already set-up repo needs to match the installed autoloop version.

Read-only: it fetches the default branch and reads autoloop's files from there, never from the
main checkout.
"""

from __future__ import annotations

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
from autoloop.config import (
    AutoLoopConfig,
    default_branch_name,
    default_branch_ref,
    parse_upgrade_skip,
)

CONFIG_PATH = "autoloop.toml"
SETTINGS_PATH = ".claude/settings.json"
ALLOW_KEY = "permissions.allow"
GIT_RM_RULE = "Bash(git rm *)"
MORE_ACCESS = "GIVES AGENTS MORE ACCESS"
MODEL_KEYS = ("impl_model", "review_model", "triage_model")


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

    The returned state's cfg only has the fields that name the repo (repo, project_dir and
    default_branch), the models and upgrade_skip. default_branch is what autoloop.toml sets, or
    *branch* if it sets none. The models ignore environment variables.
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
    for key in ("repo", "default_branch", *MODEL_KEYS):
        if not isinstance(data.get(key, ""), str):
            raise UpgradeError(f"{key} in {CONFIG_PATH} must be a string")
    try:
        cfg.upgrade_skip = parse_upgrade_skip(data)
    except ValueError as exc:
        raise UpgradeError(f"{CONFIG_PATH} on {default_branch_ref(cfg)}: {exc}") from exc
    for key in MODEL_KEYS:
        setattr(cfg, key, data.get(key, getattr(cfg, key)))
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


def _rule_matches(rule: str, command: str) -> bool:
    """Return True if the permission rule *rule* matches the Bash command *command*."""
    if rule == "Bash":
        return True
    match = re.fullmatch(r"Bash\((.*)\)", rule, re.DOTALL)
    if not match:
        return False
    # `git rm:*` is another way to write `git rm *`.
    pattern = re.sub(r":\*$", " *", match[1])
    regex = ".*".join(re.escape(part) for part in pattern.split("*"))
    return re.fullmatch(regex, command, re.DOTALL) is not None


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


# Each step reads the state and returns a change, a message for a person, or None if there is
# nothing to do. Register each on its own line.
STEPS: dict[str, Callable[[RepoState], Change | Message | None]] = {
    "git-rm-rule": git_rm_rule,
}


def _run_steps(state: RepoState) -> list[Change | Message | None]:
    """Run every step that `[upgrade] skip` doesn't name; an unknown name is an UpgradeError."""
    skip = state.cfg.upgrade_skip
    if unknown := [name for name in skip if name not in STEPS]:
        raise UpgradeError(
            f"unknown step in upgrade.skip in {CONFIG_PATH} on {default_branch_ref(state.cfg)}: "
            f"{', '.join(unknown)}. Valid steps: {', '.join(STEPS)}"
        )
    return [step(state) for name, step in STEPS.items() if name not in skip]


# --- Preview ---


def _custom_models(cfg: AutoLoopConfig) -> list[str]:
    """Return a line for each model that autoloop.toml sets to something other than the default."""
    defaults = AutoLoopConfig()
    lines = []
    for key in MODEL_KEYS:
        value = getattr(cfg, key)
        # review_model is empty by default, which means that it follows impl_model.
        default = getattr(defaults, key) or defaults.impl_model
        if value not in (getattr(defaults, key), default):
            quoted = json.dumps(value, ensure_ascii=False)
            lines.append(f"{key} = {quoted} (the default is now {default})")
    return lines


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
    if models := _custom_models(cfg):
        lines += ["Left alone:", f"  {CONFIG_PATH}", *(f"    {model}" for model in models), ""]
    if changes or messages:
        lines.append("This is a preview. Nothing was changed.")
    else:
        lines.append("Nothing to do.")
    return "\n".join(lines)


def run_upgrade(repo_dir: Path) -> int:
    """Print the upgrade preview for the repo at *repo_dir*; return the exit code."""
    try:
        state = load_state(repo_dir)
        results = _run_steps(state)
    except UpgradeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(format_preview(state.cfg, results))
    return 0

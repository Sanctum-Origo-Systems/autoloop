"""Bring an already set-up repo's files in line with the installed autoloop version.

It fetches the default branch and reads autoloop's files from there, never from the main checkout.
After a preview and a confirmation, it publishes the changes as one pull request.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from autoloop import __version__
from autoloop.config import (
    QUESTION_LABEL,
    AutoLoopConfig,
    default_branch_name,
    default_branch_ref,
    parse_upgrade_skip,
    repo_problem,
)
from autoloop.init import DENY_LIST, LABELS
from autoloop.repo_pr import RepoPRError, _find_open_pr, _run, open_repo_pr
from autoloop.upgrade_toml import add_to_toml_list
from autoloop.upgrade_workflow import (
    AUTOLOOP_REPO,
    FORK_CONDITION,
    REVIEW_QUEUE_JOB,
    TARGET_EVENT,
    WORKFLOW_PATH,
    ForkCondition,
    MergedPRJobs,
    NewPins,
    find_job,
    handles_forks,
    has_other_old_version,
    merged_pr_jobs_paste,
    move_merged_pr_jobs,
    old_pins,
    parse_version,
    review_queue_paste,
    runs_merged_pr_jobs,
    runs_review_queue,
)

CONFIG_PATH = "autoloop.toml"
SETTINGS_PATH = ".claude/settings.json"
ALLOW_KEY = "permissions.allow"
DENY_KEY = "permissions.deny"
ASK_KEY = "permissions.ask"
GIT_RM_RULE = "Bash(git rm *)"
MORE_ACCESS = "GIVES AGENTS MORE ACCESS"
UPGRADE_BRANCH = "chore/autoloop-upgrade"
PR_TITLE = f"chore: upgrade autoloop files to v{__version__}"
# What an allow rule that a step adds lets agents do, for the pull request body.
RULE_MEANINGS = {GIT_RM_RULE: "delete tracked files with `git rm`"}
EXTERNAL_LABEL = "external"
LABELS_KEY = "triage_labels"
MODEL_KEYS = ("impl_model", "review_model", "triage_model")


class UpgradeError(Exception):
    """The preview could not be made, or its changes could not be applied."""


class FileChange(Protocol):
    """A change to one file of the repo.

    Every kind is a frozen dataclass of plain values, because changes are compared with `==`.
    """

    @property
    def path(self) -> str:
        """The file, relative to the repo root."""

    @property
    def summary(self) -> tuple[str, ...]:
        """The lines that describe the change in the preview and the pull request."""

    def apply(self, root: Path) -> None:
        """Make the change under *root*. Another step may have edited the file just before."""


@dataclass(frozen=True)
class Change:
    """Entries to add to the list at *key* (dotted, created if absent) in the JSON file *path*."""

    path: str
    key: str
    rules: tuple[str, ...]

    @property
    def summary(self) -> tuple[str, ...]:
        mark = f"  {MORE_ACCESS}" if self.key == ALLOW_KEY else ""
        return tuple(f"add to {self.key}: {rule}{mark}" for rule in self.rules)

    def apply(self, root: Path) -> None:
        """Add the entries that are missing to the file under *root*, keeping the rest as it is."""
        file = root / self.path
        try:
            # Bytes, because text mode would rewrite CRLF line endings.
            text = file.read_bytes().decode()
            file.write_bytes(_add_to_json_list(text, self.key, self.rules).encode())
        except (OSError, ValueError) as exc:
            raise UpgradeError(f"could not add to {self.key} in {self.path}: {exc}") from exc


@dataclass(frozen=True)
class TomlListEntry:
    """A string to add to the top-level list at *key* in autoloop.toml."""

    key: str
    entry: str
    path: str = CONFIG_PATH

    @property
    def summary(self) -> tuple[str, ...]:
        return (f'add "{self.entry}" to {self.key}',)

    def apply(self, root: Path) -> None:
        """Add the entry, keeping the comments and the layout of the file under *root*."""
        file = root / self.path
        text = file.read_bytes().decode()
        file.write_bytes(add_to_toml_list(text, self.key, self.entry).encode())


@dataclass(frozen=True)
class NewLabel:
    """A label to create on GitHub. This isn't part of the pull request."""

    name: str
    color: str
    description: str
    path: str = "GitHub"

    @property
    def summary(self) -> tuple[str, ...]:
        return (f'create the label "{self.name}"',)

    def create(self, cfg: AutoLoopConfig) -> None:
        """Create the label. Without --force, gh refuses to change one that exists."""
        cmd = ["gh", "label", "create", self.name, "--repo", cfg.repo]
        cmd += ["--color", self.color, "--description", self.description]
        _run(cmd, Path(cfg.project_dir))


@dataclass(frozen=True)
class Message:
    """Something a person has to do in the file *path*: *text* says what, *paste* is exact."""

    path: str
    text: str
    paste: str


Result = FileChange | NewLabel | Message | None


@dataclass(frozen=True)
class RepoState:
    """The repo as it is at the commit *ref*.

    By default that is the fetched default branch, which cfg.default_branch names.
    """

    cfg: AutoLoopConfig
    ref: str = ""

    def read(self, path: str) -> bytes | None:
        """Return the content of *path* (relative to the repo root), or None if it is missing."""
        repo_dir = Path(self.cfg.project_dir)
        ref = self.ref or f"refs/remotes/{default_branch_ref(self.cfg)}"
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


def fetch_branch(repo_dir: Path, branch: str) -> None:
    """Fetch *branch* from origin, updating only origin/<branch>."""
    # The explicit refspec updates origin/<branch> even in a single-branch clone.
    _git(
        repo_dir,
        *("fetch", "--no-tags", "--no-recurse-submodules", "origin"),
        f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
    )


def _fetch_state(repo_dir: Path, branch: str) -> RepoState:
    """Fetch *branch*, updating only origin/<branch>, and read autoloop.toml from it.

    The returned state's cfg only has the fields that name the repo (repo, project_dir and
    default_branch), the models, max_story_points, impl_timeout and upgrade_skip.
    default_branch is what autoloop.toml sets, or *branch* if it sets none. The models,
    max_story_points and impl_timeout ignore environment variables.
    """
    fetch_branch(repo_dir, branch)
    cfg = AutoLoopConfig(project_dir=str(repo_dir), default_branch=branch)
    content = RepoState(cfg).read(CONFIG_PATH)
    if content is None:
        raise UpgradeError(
            f"{CONFIG_PATH} not found on {default_branch_ref(cfg)}. "
            "Run `autoloop setup` to set up this repo, and merge the pull request it opens."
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
    points = data.get("max_story_points", cfg.max_story_points)
    if type(points) is not int:
        raise UpgradeError(f"max_story_points in {CONFIG_PATH} must be a whole number")
    cfg.max_story_points = points
    # Only listed in the preview, so a value that isn't a whole number is no reason to stop.
    if type(seconds := data.get("impl_timeout")) is int:
        cfg.impl_timeout = seconds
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


def deny_rules(state: RepoState) -> list[Result]:
    """Add the missing DENY_LIST entries, except those that would block what the user allowed."""
    try:
        allow, deny, ask = _permission_rules(state)
    except _UnrecognisedSettings as exc:
        text = f"{exc}. Fix that, then add any of these that are missing to {DENY_KEY}:"
        return [Message(SETTINGS_PATH, text, ",\n".join(json.dumps(e) for e in DENY_LIST))]
    deny, ask = _resolve_tool_globs(deny), _resolve_tool_globs(ask)
    to_add: list[str] = []
    messages: list[Result] = []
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
    changes: list[Result] = [Change(SETTINGS_PATH, DENY_KEY, tuple(to_add))] if to_add else []
    return changes + messages


def missing_labels(cfg: AutoLoopConfig) -> list[NewLabel]:
    """Return autoloop's labels that the repo doesn't have. GitHub ignores case in label names."""
    # gh lists only 30 labels by default.
    cmd = ["gh", "label", "list", "--repo", cfg.repo, "--limit", "1000", "--json", "name"]
    output = _run(cmd, Path(cfg.project_dir)).stdout
    try:
        existing = {label["name"].casefold() for label in json.loads(output)}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise UpgradeError(f"could not read gh label list output: {exc}") from exc
    return [NewLabel(*label) for label in LABELS if label[0].casefold() not in existing]


def external_label(state: RepoState) -> list[Result]:
    """Make triage skip issues that someone outside the project is working on."""
    results: list[Result] = []
    text = state.read(CONFIG_PATH).decode()
    # Without the list, the default applies, and that includes the label.
    labels = tomllib.loads(text).get(LABELS_KEY)
    if labels is not None and not (isinstance(labels, list) and EXTERNAL_LABEL in labels):
        try:
            add_to_toml_list(text, LABELS_KEY, EXTERNAL_LABEL)
            results.append(TomlListEntry(LABELS_KEY, EXTERNAL_LABEL))
        except ValueError as exc:
            message = f"can't be edited automatically: {exc}. Add this to {LABELS_KEY}:"
            results.append(Message(CONFIG_PATH, message, json.dumps(EXTERNAL_LABEL)))
    # Without a valid repo there is nowhere to look. run_upgrade() reports that.
    if not repo_problem(state.cfg.repo):
        results += [label for label in missing_labels(state.cfg) if label.name == EXTERNAL_LABEL]
    return results


def question_label(state: RepoState) -> list[Result]:
    """Create the label that triage puts on an issue with open questions."""
    if repo_problem(state.cfg.repo):
        return []
    return [label for label in missing_labels(state.cfg) if label.name == QUESTION_LABEL]


def _workflow(state: RepoState) -> str | None:
    """Return the cleanup workflow, or None if it is missing."""
    content = state.read(WORKFLOW_PATH)
    try:
        return None if content is None else content.decode()
    except UnicodeDecodeError as exc:
        raise UpgradeError(f"{WORKFLOW_PATH} is not valid UTF-8: {exc}") from exc


def fork_condition(state: RepoState) -> Result:
    """Skip the review-queue job on pull requests from forks, where its token is read-only."""
    text = _workflow(state)
    if text is None or not runs_review_queue(text):
        return None  # review_queue_job() reports the missing job.
    try:
        job = find_job(text, REVIEW_QUEUE_JOB)
        problem = f"runs `autoloop {REVIEW_QUEUE_JOB}` in a job with another name"
    except ValueError as exc:
        job, problem = None, str(exc)
    if job is None:
        advice = f"{problem}. If that job has no condition for pull requests from forks, add this:"
        return Message(WORKFLOW_PATH, advice, FORK_CONDITION)
    if handles_forks(job):
        return None
    if job.condition is None:
        return ForkCondition()
    advice = (
        f"has its own `if:` on the {REVIEW_QUEUE_JOB} job. Combine it with this one, "
        "or the job fails on pull requests from forks:"
    )
    return Message(WORKFLOW_PATH, advice, FORK_CONDITION)


def merged_pr_jobs(state: RepoState) -> Result:
    """Take the jobs for merged pull requests off an event that GitHub blocks in public repos."""
    text = _workflow(state)
    if text is None or not runs_merged_pr_jobs(text):
        return None
    try:
        return None if move_merged_pr_jobs(text) == text else MergedPRJobs()
    except ValueError as exc:
        advice = (
            f"{exc}, so it was not taken off `{TARGET_EVENT}`. GitHub blocks that event in public "
            "repos by default, and then the jobs for merged pull requests never start. "
            "A job of your own that needs the event belongs in another workflow file. "
            f"Remove the `{TARGET_EVENT}` trigger here, and merge this into the file, in place of "
            "the old jobs. Keep the other types that `pull_request` already has:"
        )
        return Message(WORKFLOW_PATH, advice, merged_pr_jobs_paste(text, __version__))


def _release_exists(repo_dir: Path, version: str) -> bool:
    """Return True if autoloop's repo has the tag of *version*."""
    url = f"https://github.com/{AUTOLOOP_REPO}.git"
    return bool(_git(repo_dir, "ls-remote", "--tags", url, f"refs/tags/v{version}"))


def workflow_pins(state: RepoState) -> list[Result]:
    """Raise old version pins to the installed version, if that has been released."""
    text, target = _workflow(state), parse_version(__version__)
    if text is None or target is None:
        return []
    old, other = old_pins(text, target), has_other_old_version(text, target)
    if not (old or other) or not _release_exists(Path(state.cfg.project_dir), __version__):
        return []
    results: list[Result] = [NewPins(tuple(old), target)] if old else []
    if other:
        advice = "uses an older autoloop in a way that can't be edited automatically. Install this:"
        paste = f"git+https://github.com/{AUTOLOOP_REPO}@v{__version__}"
        results.append(Message(WORKFLOW_PATH, advice, paste))
    return results


def review_queue_job(state: RepoState) -> Result:
    """Tell the user how to add the review-queue job. A whole job is too much to add unasked."""
    text = _workflow(state)
    if text is None:
        advice = "is missing on the default branch. This creates it and keeps your existing files:"
        repo = "owner/name" if repo_problem(state.cfg.repo) else state.cfg.repo
        return Message(WORKFLOW_PATH, advice, f"autoloop init --repo {repo}")
    if runs_review_queue(text):
        return None
    advice = (
        f"has no `{REVIEW_QUEUE_JOB}` job, so the Review Queue issue is only refreshed at the end "
        "of an implement run. To add it, merge these triggers and this job into the file:"
    )
    return Message(WORKFLOW_PATH, advice, review_queue_paste(text, __version__))


# Each step reads the state and returns a change, a message for a person, a list of these, or None
# if there is nothing to do. Register each on its own line.
STEPS: dict[str, Callable[[RepoState], Result | list[Result]]] = {
    "git-rm-rule": git_rm_rule,
    "deny-rules": deny_rules,
    "external-label": external_label,
    "fork-condition": fork_condition,
    "merged-pr-jobs": merged_pr_jobs,
    "workflow-pins": workflow_pins,
    "review-queue-job": review_queue_job,
    "question-label": question_label,
}


def _run_steps(state: RepoState) -> list[Result]:
    """Return the results of every step that `[upgrade] skip` doesn't name, in one flat list.

    Raises UpgradeError if it names a step that doesn't exist.
    """
    skip = state.cfg.upgrade_skip
    if unknown := [name for name in skip if name not in STEPS]:
        raise UpgradeError(
            f"unknown step in upgrade.skip in {CONFIG_PATH} on {default_branch_ref(state.cfg)}: "
            f"{', '.join(unknown)}. Valid steps: {', '.join(STEPS)}"
        )
    results: list[Result] = []
    for name, step in STEPS.items():
        if name in skip:
            continue
        result = step(state)
        results += result if isinstance(result, list) else [result]
    return results


def _new_allow_rules(change: FileChange | NewLabel) -> tuple[str, ...]:
    """Return the rules in *change* that give agents more access."""
    return change.rules if isinstance(change, Change) and change.key == ALLOW_KEY else ()


def _changes(results: list[Result]) -> list[FileChange | NewLabel]:
    """Return the changes in *results*, with the most important ones first.

    New allow rules come first, then other permission changes, other files and GitHub.
    """

    def order(change: FileChange | NewLabel) -> tuple[bool, ...]:
        is_label = isinstance(change, NewLabel)
        return not _new_allow_rules(change), change.path != SETTINGS_PATH, is_label

    changes = [r for r in results if r is not None and not isinstance(r, Message)]
    return sorted(changes, key=order)


def _file_changes(results: list[Result]) -> list[FileChange]:
    """Return the changes in *results* that go into the pull request."""
    return [change for change in _changes(results) if not isinstance(change, NewLabel)]


# --- Editing JSON text ---


_JSON_SPACE = re.compile(r"[ \t\r\n]*")
_DECODER = json.JSONDecoder()


@dataclass(frozen=True)
class _Item:
    """An entry of a JSON object or list: text[start:end], where its value begins at *value_at*."""

    key: str | None
    value: object
    start: int
    value_at: int
    end: int


def _skip_space(text: str, pos: int) -> int:
    """Return the position of the first character from *pos* on that is not JSON whitespace."""
    return _JSON_SPACE.match(text, pos).end()


def _json_items(text: str, start: int) -> Iterator[_Item]:
    """Yield the entries of the object or list that begins at text[start], in valid JSON."""
    is_object = text[start] == "{"
    pos = _skip_space(text, start + 1)
    while text[pos] not in "]}":
        item_at, key = pos, None
        if is_object:
            key, pos = _DECODER.raw_decode(text, pos)
            pos = _skip_space(text, _skip_space(text, pos) + 1)  # past the colon
        value, end = _DECODER.raw_decode(text, pos)
        yield _Item(key, value, item_at, pos, end)
        pos = _skip_space(text, end)
        if text[pos] == ",":
            pos = _skip_space(text, pos + 1)


def _append_json(text: str, start: int, entries: list[tuple[str | None, object]]) -> str:
    """Append (key, value) *entries* to the object or list at text[start], in the file's style.

    The key is None for a list. Only the entries and the separators they need are inserted.
    """
    if not entries:
        return text
    newline = "\r\n" if "\r\n" in text else "\n"
    first_indent = re.search(r"\n([ \t]+)\S", text)
    unit = first_indent[1] if first_indent else "  "

    # *indent* is that of the entries' own lines, or None if they share a line.
    after = ""
    if items := list(_json_items(text, start)):
        insert_at = items[-1].end
        # Repeat what separates the last two entries, or go by what precedes the only one.
        gap = text[items[-2].end if len(items) > 1 else start + 1 : items[-1].start]
        own_line = re.search(r"\n([ \t]*)[^\n]*$", gap)
        indent = own_line[1] if own_line else None
        if len(items) > 1:
            separator = gap
        else:
            separator = f",{gap}" if own_line else ", "
        before = separator
    else:
        insert_at = start + 1
        space = text[insert_at : _skip_space(text, insert_at)]
        line = text[text.rfind("\n", 0, start) + 1 : start]
        # Use separate lines unless the empty container is inside something written on one line.
        if "\n" in space or re.fullmatch(r'[ \t]*("(?:[^"\\]|\\.)*"\s*:\s*)?', line):
            outer = re.match(r"[ \t]*", line)[0]
            indent = outer + unit
            before, separator = newline + indent, f",{newline}{indent}"
            after = "" if "\n" in space else newline + outer
        else:
            indent, before, separator = None, "", ", "

    def render(key: str | None, value: object) -> str:
        if indent is None:
            rendered = json.dumps(value, ensure_ascii=False)
        else:
            rendered = json.dumps(value, ensure_ascii=False, indent=unit)
            rendered = rendered.replace("\n", newline + indent)
        return rendered if key is None else f"{json.dumps(key, ensure_ascii=False)}: {rendered}"

    added = separator.join(render(key, value) for key, value in entries)
    return text[:insert_at] + before + added + after + text[insert_at:]


def _add_to_json_list(text: str, key: str, rules: tuple[str, ...]) -> str:
    """Return the JSON *text* with the missing *rules* appended to the list at the dotted *key*.

    Objects and lists on the way that don't exist are created. Everything already in the text
    stays as it is. Raises ValueError if the text is not JSON or has another shape.
    """
    bom = "\ufeff"
    json.loads(text.removeprefix(bom))
    start = _skip_space(text, len(bom) if text.startswith(bom) else 0)
    names = key.split(".")
    for depth, name in enumerate(names):
        if text[start] != "{":
            raise ValueError(f"the parent of `{name}` is not an object")
        found = [item for item in _json_items(text, start) if item.key == name]
        if not found:
            value: object = list(rules)
            for inner in reversed(names[depth + 1 :]):
                value = {inner: value}
            return _append_json(text, start, [(name, value)])
        # JSON parsers use the last of any duplicate keys.
        start = found[-1].value_at
    if text[start] != "[":
        raise ValueError(f"`{key}` is not a list")
    existing = [item.value for item in _json_items(text, start)]
    return _append_json(text, start, [(None, rule) for rule in rules if rule not in existing])


# --- Preview ---


def _custom_settings(cfg: AutoLoopConfig) -> list[str]:
    """Return a line for each setting in autoloop.toml that may hold back a newer default.

    These are the models and max_story_points if they differ from the default, and an
    impl_timeout below it.
    """
    defaults = AutoLoopConfig()
    lines = []
    for key in MODEL_KEYS:
        value = getattr(cfg, key)
        # review_model is empty by default, which means that it follows impl_model.
        default = getattr(defaults, key) or defaults.impl_model
        if value not in (getattr(defaults, key), default):
            quoted = json.dumps(value, ensure_ascii=False)
            lines.append(f"{key} = {quoted} (the default is now {default})")
    # `autoloop init` used to write 3, which can't be told apart from a value someone chose.
    if cfg.max_story_points != defaults.max_story_points:
        lines.append(
            f"max_story_points = {cfg.max_story_points}"
            f" (the default is now {defaults.max_story_points}; triage splits larger issues)"
        )
    # It also used to write 900.
    if cfg.impl_timeout < defaults.impl_timeout:
        lines.append(
            f"impl_timeout = {cfg.impl_timeout}"
            f" (the default is now {defaults.impl_timeout}; a build that takes longer is stopped)"
        )
    return lines


def _by_path(changes: list[FileChange | NewLabel]) -> list[tuple[str, list[str]]]:
    """Return each path with the summary lines of all its changes, in order of appearance."""
    lines: dict[str, list[str]] = {}
    for change in changes:
        lines.setdefault(change.path, []).extend(change.summary)
    return list(lines.items())


def format_preview(cfg: AutoLoopConfig, results: list[Result]) -> str:
    """Return the preview text for the step *results*."""
    changes = _changes(results)
    messages = [r for r in results if isinstance(r, Message)]
    lines = [
        f"autoloop {__version__}",
        f"Repo: {cfg.repo or '(not set)'}",
        f"Default branch: {default_branch_name(cfg)}",
        "",
    ]
    if changes:
        lines.append("Will change:")
        for path, summary in _by_path(changes):
            lines += [f"  {path}", *(f"    {line}" for line in summary)]
        lines.append("")
    if messages:
        lines.append("Needs a person:")
        for message in messages:
            lines.append(f"  {message.path} {message.text}")
            lines += [f"    {line}" for line in message.paste.splitlines()]
        lines.append("")
    if settings := _custom_settings(cfg):
        lines += ["Left alone:", f"  {CONFIG_PATH}", *(f"    {line}" for line in settings), ""]
    if not changes and not messages:
        lines.append("Nothing to do.")
    return "\n".join(lines)


# --- Pull request ---


def _rule_meaning(rule: str) -> str:
    """Say what the allow rule *rule* lets agents do."""
    if meaning := RULE_MEANINGS.get(rule):
        return meaning
    if match := re.fullmatch(r"Bash\((.*)\)", rule, re.DOTALL):
        return f"run commands that match `{match[1]}`"
    return f"use `{rule}`"


def format_pr_body(changes: list[FileChange]) -> str:
    """Return the pull request body for *changes*, starting with any new allow rules."""
    lines = []
    allowed = [rule for change in changes for rule in _new_allow_rules(change)]
    if allowed:
        lines += ["## Permission changes", "", "Merging this gives agents more access:", ""]
        lines += [f"- `{rule}` lets agents {_rule_meaning(rule)}." for rule in allowed]
        lines.append("")
    lines += ["## All changes", ""]
    for path, summary in _by_path(changes):
        lines += [f"- `{path}`", *(f"  - `{line}`" for line in summary)]
    lines += ["", f"Opened by `autoloop upgrade` (autoloop {__version__})."]
    return "\n".join(lines)


def _publish(cfg: AutoLoopConfig, changes: list[FileChange]) -> str | None:
    """Open a pull request with *changes* and return its URL, or None if nothing changed."""

    def apply_changes(worktree: Path) -> None:
        # The default branch may have moved on since the preview. Only publish what it showed.
        state = RepoState(replace(cfg, project_dir=str(worktree)), ref="HEAD")
        if _file_changes(_run_steps(state)) != changes:
            raise UpgradeError(
                f"{default_branch_ref(cfg)} changed since the preview. Run `autoloop upgrade` again."
            )
        for change in changes:
            try:
                change.apply(worktree)
            except (OSError, ValueError) as exc:
                raise UpgradeError(f"could not change {change.path}: {exc}") from exc

    body = format_pr_body(changes)
    return open_repo_pr(cfg, UPGRADE_BRANCH, PR_TITLE, PR_TITLE, body, apply_changes)


def _question(files: list[FileChange], labels: list[NewLabel]) -> str:
    """Return the question to ask before making the changes, naming what happens right away."""
    names = " and ".join(f'the label "{label.name}"' for label in labels)
    if not labels:
        return "Open a pull request with these changes? [y/N] "
    if not files:
        return f"Create {names} on GitHub? [y/N] "
    return f"Create {names} on GitHub now, and open a pull request with the rest? [y/N] "


def _confirm(question: str) -> bool:
    """Ask *question*; anything but yes, no input or Ctrl-C means no."""
    try:
        answer = input(question)
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer.strip().lower() in ("y", "yes")


def run_upgrade(repo_dir: Path, *, dry_run: bool = False, yes: bool = False) -> int:
    """Preview the upgrade of the repo at *repo_dir* and, once confirmed, open a pull request.

    A missing label is created first. If that fails, no pull request is opened; if the pull
    request fails, the label stays. *yes* skips the question. *dry_run* stops after the preview,
    even with *yes*. Returns the exit code.

    Without a valid `repo` in autoloop.toml, the preview says so and leaves out GitHub's labels,
    and a pull request that is needed can't be opened.
    """
    try:
        state = load_state(repo_dir)
        results = _run_steps(state)
        if problem := repo_problem(state.cfg.repo):
            advice = f"needs a valid repo. Its labels were not checked. {problem}"
            results.append(Message(CONFIG_PATH, advice, 'repo = "owner/name"'))
        print(format_preview(state.cfg, results))
        if dry_run:
            if any(results):
                print("This is a preview. Nothing was changed.")
            return 0
        files = _file_changes(results)
        labels = [r for r in results if isinstance(r, NewLabel)]
        if not files and not labels:
            return 0
        if problem:
            raise UpgradeError(f"can't open a pull request: {problem}")
        if files and (url := _find_open_pr(state.cfg, UPGRADE_BRANCH, repo_dir)):
            print(f"An upgrade pull request is already open: {url}")
            return 0
        if not yes and not _confirm(_question(files, labels)):
            print("Nothing was changed.")
            return 0
        for label in labels:
            label.create(state.cfg)
            print(f'Created the label "{label.name}".')
        if not files:
            return 0
        url = _publish(state.cfg, files)
    except (UpgradeError, RepoPRError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Pull request: {url}" if url else "Nothing was changed.")
    return 0

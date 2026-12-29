"""Add autoloop to a repo: detect what it needs, ask about the rest and open a pull request.

`autoloop init` in init.py produces the files. This module only decides on their values, so both
commands write the same content.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from autoloop import __version__
from autoloop.config import AutoLoopConfig, RepoContext, default_branch_ref
from autoloop.detect import (
    Command,
    find_lint_commands,
    find_test_commands,
    find_test_pattern,
    repo_from_url,
)
from autoloop.doctor import Result, get_checks, run_checks
from autoloop.init import (
    DENY_LIST,
    EMPTY_TEST_PATTERN_WARNING,
    GITIGNORE_ENTRIES,
    build_settings_allowlist,
    create_review_queue_issue,
    install_commands,
    remote_matches_repo,
    update_gitignore,
    write_claude_settings,
    write_toml,
    write_workflow,
)
from autoloop.repo_pr import RepoPRError, _find_open_pr, _run, open_repo_pr
from autoloop.upgrade import (
    ALLOW_KEY,
    ASK_KEY,
    CONFIG_PATH,
    DENY_KEY,
    SETTINGS_PATH,
    Change,
    Message,
    NewLabel,
    RepoState,
    UpgradeError,
    _bash_pattern,
    _git,
    _origin_default_branch,
    _permission_rules,
    _release_exists,
    _resolve_tool_globs,
    _rule_matches,
    _UnrecognisedSettings,
    deny_rules,
    fetch_branch,
    missing_labels,
)
from autoloop.upgrade_workflow import WORKFLOW_PATH

SETUP_BRANCH = "chore/autoloop-setup"
PR_TITLE = "chore: set up autoloop"
FILE_PURPOSES = {
    CONFIG_PATH: "autoloop's settings, such as the test command",
    SETTINGS_PATH: "what agents may and may not do",
    WORKFLOW_PATH: "tidies labels after a merge and keeps the Review Queue issue up to date",
    ".gitignore": "leaves out autoloop's own files",
}
SETUP_FILES = tuple(FILE_PURPOSES)
UNCHANGED = "Nothing was changed."


class SetupError(Exception):
    """Setup can't go on. The message says what to do about it."""

    exit_code = 1


class NeedsAnswer(SetupError):
    """Setup has a question, but nobody to ask. The message names the flag that answers it."""

    exit_code = 2


class Cancelled(Exception):
    """The user pressed Ctrl-C or closed the input at a question."""


@dataclass(frozen=True)
class Options:
    """The command-line flags. None means that setup has to find the value."""

    repo: str | None = None
    verify_cmd: str | None = None
    lint_cmd: str | None = None
    test_pattern: str | None = None
    reviewer: str = ""
    dry_run: bool = False
    yes: bool = False


@dataclass(frozen=True)
class Plan:
    """Everything setup is going to do."""

    state: RepoState
    repo_source: str
    test: Command
    lint: Command
    test_pattern: str
    # Where the pattern comes from, for the summary.
    test_pattern_source: str
    reviewer: str
    workflow_ref: str
    labels: list[NewLabel]
    # False if the repo has a .claude/settings.json: these are the changes to it, and what a
    # person has to do about it.
    new_settings: bool
    settings: list[Change] = field(default_factory=list)
    messages: list[Message] = field(default_factory=list)

    @property
    def cfg(self) -> AutoLoopConfig:
        return self.state.cfg


# --- The repo ---


def _top_level(cwd: Path) -> Path:
    """Return the root of the git repo around *cwd*."""
    try:
        return Path(_git(cwd, "rev-parse", "--show-toplevel").decode().strip())
    except UpgradeError as exc:
        raise SetupError(
            f"{cwd} is not inside a git repo ({exc}).\n"
            "Clone your GitHub repo with `gh repo clone owner/name`, go into its folder and run "
            "`autoloop setup` there."
        ) from exc


def _find_repo(root: Path, wanted: str | None) -> tuple[str, str]:
    """Return owner/repo and where it comes from. *wanted* has to be the repo that origin is."""
    try:
        url = _git(root, "remote", "get-url", "origin").decode().strip()
    except UpgradeError as exc:
        raise SetupError(
            "this repo has no `origin` remote, so there is nowhere to open a pull request.\n"
            "If it isn't on GitHub yet, run `gh repo create --source . --push`. If it is, run "
            "`git remote add origin <its URL>`."
        ) from exc
    found = repo_from_url(url)
    if wanted is None:
        if found is None:
            raise NeedsAnswer(
                f"can't tell the GitHub repo from the origin remote, {url}.\n"
                "Name it with `autoloop setup --repo owner/name`."
            )
        return found, "from the origin remote"
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", wanted):
        raise NeedsAnswer(f"--repo must look like owner/name, not {wanted!r}.")
    if found is not None and not remote_matches_repo(url, wanted):
        raise SetupError(
            f"origin is {url}, not {wanted}.\n"
            f"Run setup in a clone of {wanted}, or point origin at it with `git remote set-url`."
        )
    return wanted, "from --repo"


def _load_state(root: Path, repo: str) -> RepoState:
    """Fetch the default branch and return the repo's state there."""
    branch = _origin_default_branch(root)
    try:
        fetch_branch(root, branch)
    except UpgradeError as exc:
        if "couldn't find remote ref" not in str(exc):
            raise
        raise SetupError(
            f"origin has no branch {branch}. Push your first commit with `git push -u origin "
            f"{branch}`, then run `autoloop setup` again."
        ) from exc
    # Opening the pull request fetches again. The plan has to stay with the commit it was made for.
    commit = _git(root, "rev-parse", f"refs/remotes/origin/{branch}").decode().strip()
    cfg = AutoLoopConfig(repo=repo, project_dir=str(root), default_branch=branch)
    return RepoState(cfg, ref=commit)


def _check_access(cfg: AutoLoopConfig) -> None:
    """Raise SetupError if setup or autoloop couldn't work with the repo on GitHub."""
    fields = "viewerPermission,hasIssuesEnabled,isArchived"
    try:
        output = _run(["gh", "repo", "view", cfg.repo, "--json", fields], Path(cfg.project_dir))
        repo = json.loads(output.stdout)
        permission, issues, archived = (repo[name] for name in fields.split(","))
    except RepoPRError as exc:
        raise SetupError(
            f"can't read {cfg.repo} on GitHub. {exc}\n"
            "Check that the GitHub CLI is installed (https://cli.github.com) and that you're "
            "signed in to an account that can see the repo: `gh auth status`, `gh auth login`."
        ) from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise SetupError(f"could not read gh repo view output: {exc!r}") from exc
    if archived:
        raise SetupError(f"{cfg.repo} is archived, so it can't be changed. Unarchive it first.")
    if permission not in ("ADMIN", "MAINTAIN", "WRITE"):
        raise SetupError(
            f"you can't push to {cfg.repo}. Ask its owner for write access, or run setup in a "
            "clone of your own fork."
        )
    if not issues:
        raise SetupError(
            f"issues are turned off in {cfg.repo}, and autoloop works from GitHub issues.\n"
            f"Turn them on under Features in https://github.com/{cfg.repo}/settings, then run "
            "`autoloop setup` again."
        )


# --- Questions ---


def _ask(question: str) -> str:
    """Return the answer to *question*. Raises Cancelled on Ctrl-C or at the end of the input."""
    try:
        return input(question).strip()
    except (EOFError, KeyboardInterrupt) as exc:
        print()
        raise Cancelled from exc


def _pick(heading: str, commands: list[Command], none_label: str = "") -> Command:
    """Let the user pick one of *commands* or type another. *none_label* offers to have none."""
    print(heading)
    for number, command in enumerate(commands, start=1):
        print(f"  {number}) {command.command}  (from {command.source})")
    if none_label:
        print(f"  0) {none_label}")
    while True:
        answer = _ask("Type a number, or another command: " if commands else "Command: ")
        if none_label and answer == "0":
            return Command("", "")
        if answer.isdecimal():
            if 1 <= int(answer) <= len(commands):
                return commands[int(answer) - 1]
            print("That number isn't in the list.")
        elif answer:
            return Command(answer, "your answer")


def _flag_hint(problem: str, flag: str, example: str) -> NeedsAnswer:
    """Return the error for a question that nobody is there to answer."""
    return NeedsAnswer(
        f"{problem}\nSay which with {flag}, for example:\n  autoloop setup {example}"
    )


def _names(commands: list[Command]) -> str:
    """Return the commands and their files as text."""
    return " and ".join(f"`{c.command}` ({c.source})" for c in commands)


def _choose_test(state: RepoState, given: str | None, ask: bool) -> Command:
    """Return the test command: *given*, the only one found, or the user's answer."""
    if given is not None:
        if not given.strip():
            raise NeedsAnswer("--verify-cmd can't be empty: autoloop needs it to check its work.")
        return Command(given.strip(), "--verify-cmd")
    found = find_test_commands(state.read)
    if len(found) == 1:
        return found[0]
    if found:
        problem = f"More than one command could run your tests: {_names(found)}."
        if ask:
            return _pick("More than one command could run your tests. Which one?", found)
        example = f"--verify-cmd {shlex.quote(found[0].command)}"
        raise _flag_hint(problem, "--verify-cmd", example)
    problem = (
        f"No test command found on {default_branch_ref(state.cfg)}. autoloop needs one to check "
        "its work: it runs the command after every change it makes."
    )
    if ask:
        return _pick(f"{problem}\nWhich command runs your tests? For example: pytest", [])
    raise _flag_hint(problem, "--verify-cmd", '--verify-cmd "pytest"')


def _choose_lint(state: RepoState, given: str | None, test: Command, ask: bool) -> Command:
    """Return the lint command, which may be empty. The one next to the test command wins."""
    if given is not None:
        return Command(given.strip(), "--lint-cmd")
    found = find_lint_commands(state.read)
    if len(found) < 2:
        return found[0] if found else Command("", "")
    if same_file := [command for command in found if command.source == test.source]:
        return same_file[0]
    if ask:
        return _pick("More than one command could lint your code. Which one?", found, "none")
    problem = f"More than one command could lint your code: {_names(found)}."
    example = f"--lint-cmd {shlex.quote(found[0].command)}"
    raise _flag_hint(problem, "--lint-cmd", example)


# --- Permissions ---


def _covers(rules: list[str], rule: str) -> bool:
    """Return True if one of *rules* covers everything that *rule* does."""
    if (pattern := _bash_pattern(rule)) is None:
        return any(other in (rule, f"{rule}(*)", f"{rule}(**)") for other in rules)
    # No rule spells out this argument, so only one that covers any argument matches it.
    command = f"{pattern.removesuffix('*').rstrip()} \0" if pattern.endswith("*") else pattern
    return any(_rule_matches(other, command) for other in rules)


def _settings_changes(
    state: RepoState, verify_cmd: str, lint_cmd: str
) -> tuple[list[Change], list[Message]]:
    """Return what an existing .claude/settings.json needs, without overriding the user's rules."""
    needed = build_settings_allowlist(verify_cmd, lint_cmd)["permissions"]
    try:
        allow, deny, ask = _permission_rules(state)
    except _UnrecognisedSettings as exc:
        text = f"{exc}. Fix that, then add these rules, or agents can't work in this repo:"
        return [], [Message(SETTINGS_PATH, text, json.dumps(needed, indent=2, ensure_ascii=False))]
    messages = []
    to_add = []
    chosen = ((DENY_KEY, _resolve_tool_globs(deny)), (ASK_KEY, _resolve_tool_globs(ask)))
    for rule in needed["allow"]:
        if _covers(allow, rule):
            continue
        if key := next((key for key, rules in chosen if _covers(rules, rule)), None):
            text = (
                f"has a rule in {key} that stops agents from using `{rule}`, which they need. "
                f"Setup leaves it alone. To let them, take that rule out, then add this to {ALLOW_KEY}:"
            )
            messages.append(Message(SETTINGS_PATH, text, json.dumps(rule, ensure_ascii=False)))
        else:
            to_add.append(rule)
    changes = [Change(SETTINGS_PATH, ALLOW_KEY, tuple(to_add))] if to_add else []
    for result in deny_rules(state):
        (messages if isinstance(result, Message) else changes).append(result)
    return changes, messages


# --- Plan ---


def _make_plan(state: RepoState, repo_source: str, options: Options, ask: bool) -> Plan:
    """Work out every value, asking about the unclear ones if *ask* is set."""
    test = _choose_test(state, options.verify_cmd, ask)
    lint = _choose_lint(state, options.lint_cmd, test, ask)
    if options.test_pattern is not None:
        pattern, pattern_source = options.test_pattern, "from --test-pattern"
    else:
        root = Path(state.cfg.project_dir)
        listing = _git(root, "ls-tree", "-r", "-z", "--name-only", "--full-tree", state.ref)
        files = listing.decode(errors="replace").split("\0")
        pattern, count = find_test_pattern(test.command, files)
        pattern_source = f"matches {count} now" if count else "no test files yet"
    settings: list[Change] = []
    messages: list[Message] = []
    new_settings = state.read(SETTINGS_PATH) is None
    if not new_settings:
        settings, messages = _settings_changes(state, test.command, lint.command)
    released = _release_exists(Path(state.cfg.project_dir), __version__)
    return Plan(
        state=state,
        repo_source=repo_source,
        test=test,
        lint=lint,
        test_pattern=pattern,
        test_pattern_source=pattern_source,
        reviewer=options.reviewer,
        workflow_ref=f"v{__version__}" if released else "main",
        labels=missing_labels(state.cfg),
        new_settings=new_settings,
        settings=settings,
        messages=messages,
    )


def _permission_lines(plan: Plan) -> list[str]:
    """Say what agents will be allowed to do once the pull request is merged."""
    if plan.new_settings:
        commands = "the two commands above" if plan.lint.command else "the test command above"
        if install_commands(plan.test.command, plan.lint.command):
            commands += ", and install the packages that package.json names"
        return [
            "Agents will be allowed to edit and delete files, commit, switch branches and run "
            f"{commands}.",
            "They can't push, call GitHub, reset or force-delete.",
        ]
    changes = [f"  {line}" for change in plan.settings for line in change.summary]
    if changes:
        return [f"Your {SETTINGS_PATH} is kept. Setup will only:", *changes]
    return [f"Your {SETTINGS_PATH} is kept as it is."]


def format_plan(plan: Plan) -> str:
    """Return the summary to show before the question."""
    rows = [
        ("repo", plan.cfg.repo, plan.repo_source),
        ("default branch", plan.cfg.default_branch, ""),
        ("test command", plan.test.command, _source(plan.test)),
        ("lint command", plan.lint.command or "none", _source(plan.lint)),
        ("test files", plan.test_pattern or "none", plan.test_pattern_source),
    ]
    if plan.reviewer:
        rows.append(("reviewer", plan.reviewer, "from --reviewer"))
    width = max(len(value) for _, value, _ in rows)
    lines = [f"autoloop {__version__}", "", "Found"]
    lines += [f"  {name:<16}{value:<{width}}  {source}".rstrip() for name, value, source in rows]
    if not plan.test_pattern:
        lines += ["", f"Note: {EMPTY_TEST_PATTERN_WARNING}."]
    lines += ["", *_permission_lines(plan)]
    if plan.messages:
        lines += ["", "Needs a person:"]
        for message in plan.messages:
            lines.append(f"  {message.path} {message.text}")
            lines += [f"    {line}" for line in message.paste.splitlines()]
    lines += ["", "On GitHub, setup will"]
    if plan.labels:
        names = ", ".join(label.name for label in plan.labels)
        lines.append(f"  - create the missing labels: {names}")
    lines.append('  - create and pin an issue called "Review Queue", if there is none')
    lines.append(f"  - open a pull request with {', '.join(_changed_files(plan))}")
    lines += ["", f"Nothing goes to {plan.cfg.default_branch} until you merge the pull request."]
    return "\n".join(lines)


def _changed_files(plan: Plan) -> list[str]:
    """Return the files that the pull request adds or changes."""
    files = [CONFIG_PATH]
    if plan.new_settings or plan.settings:
        files.append(SETTINGS_PATH)
    if plan.state.read(WORKFLOW_PATH) is None:
        files.append(WORKFLOW_PATH)
    ignored = (plan.state.read(".gitignore") or b"").decode(errors="replace").splitlines()
    if not {*GITIGNORE_ENTRIES} <= {line.strip() for line in ignored}:
        files.append(".gitignore")
    return files


def _source(command: Command) -> str:
    """Return where *command* comes from, as text for the summary."""
    return f"from {command.source}" if command.source else ""


# --- Pull request ---


def format_pr_body(plan: Plan) -> str:
    """Return the pull request body, starting with what agents may do."""
    lines = ["Sets up [autoloop](https://github.com/Sanctum-Origo-Systems/autoloop) in this repo."]
    lines += ["", "## Permissions", ""]
    if plan.new_settings:
        rules = build_settings_allowlist(plan.test.command, plan.lint.command)["permissions"]
        lines += [f"Merging this lets agents do the following (`{SETTINGS_PATH}`):", ""]
        lines += [f"- `{rule}`" for rule in rules["allow"]]
        lines += ["", "They can't do any of this:", "", *(f"- `{rule}`" for rule in DENY_LIST)]
    elif plan.settings:
        lines += [f"Merging this changes `{SETTINGS_PATH}`:", ""]
        lines += [f"- `{line}`" for change in plan.settings for line in change.summary]
    else:
        lines.append(f"`{SETTINGS_PATH}` stays as it is.")
    lines += [
        "",
        "## Files",
        "",
        *(f"- `{path}`: {FILE_PURPOSES[path]}" for path in _changed_files(plan)),
        "",
        "After merging, run `git pull`, then `autoloop doctor`.",
        "",
        f"Opened by `autoloop setup` (autoloop {__version__}).",
    ]
    return "\n".join(lines)


def _write_files(plan: Plan, root: Path) -> None:
    """Write autoloop's files under *root*, a worktree of the default branch."""
    now = RepoState(AutoLoopConfig(project_dir=str(root)), ref="HEAD")
    if any(now.read(path) != plan.state.read(path) for path in SETUP_FILES):
        raise SetupError(
            f"{default_branch_ref(plan.cfg)} changed in the meantime. Run `autoloop setup` again."
        )
    branch = plan.cfg.default_branch
    # The functions report each file as `init` does, but setup has its own summary.
    with contextlib.redirect_stdout(io.StringIO()):
        write_toml(
            root,
            plan.cfg.repo,
            plan.reviewer,
            plan.test.command,
            plan.test_pattern,
            plan.lint.command,
            # Without this line, a clone that doesn't know origin's default branch assumes main.
            "" if branch == "main" else branch,
        )
        if plan.new_settings:
            write_claude_settings(root, plan.test.command, plan.lint.command)
        write_workflow(root, plan.workflow_ref)
        update_gitignore(root)
    for change in plan.settings:
        change.apply(root)
    # Many repos ignore .claude/, but agents get their rules from the committed file.
    _run(["git", "add", "--force", "--", *SETUP_FILES], root)


def _create_on_github(plan: Plan) -> None:
    """Create the missing labels and the Review Queue issue."""
    for label in plan.labels:
        label.create(plan.cfg)
    if plan.labels:
        print(f"Created {len(plan.labels)} label{'s' if len(plan.labels) > 1 else ''}.")
    print("Review Queue:")
    try:
        number = create_review_queue_issue(plan.cfg.repo)
    except (ValueError, KeyError, TypeError) as exc:
        print(f"  could not read gh's answer: {exc}")
        number = None
    if number is None:
        print(
            "  autoloop works without this issue. To try again after merging, run\n"
            f"  autoloop init --repo {plan.cfg.repo} --skip-labels"
        )


# --- Doctor ---


def _run_doctor(plan: Plan, root: Path) -> list[Result]:
    """Run doctor's checks in the user's checkout. Those that need the new files have to wait."""
    cfg = AutoLoopConfig(
        repo=plan.cfg.repo,
        project_dir=str(root),
        default_branch=plan.cfg.default_branch,
        verify_cmd=plan.test.command,
    )
    checks = get_checks(RepoContext(repo_dir=root), planned=cfg)
    print("\nChecking this machine, and running your test command once:")
    results = run_checks([check for check in checks if not check.reads_setup_files])
    waiting = ", ".join(check.name for check in checks if check.reads_setup_files)
    print(f"- waiting for the pull request: {waiting}")
    return results


def _next_steps(url: str, results: list[Result]) -> str:
    """Return what the user has to do now."""
    steps = [
        f"Review and merge {url}",
        "Run `git pull` on the default branch",
        "Open a GitHub issue that says what you want, then run `autoloop triage`",
        "Run `autoloop implement` to build it",
    ]
    if any(not result.passed for result in results):
        steps.insert(0, "Fix the problems marked \u2717 above. The setup itself is done")
        steps.insert(3, "Run `autoloop doctor` to check that all is well")
    lines = [f"  {number}. {step}" for number, step in enumerate(steps, start=1)]
    return "\n".join(["", "Next:", *lines])


# --- The command ---


def _confirm() -> bool:
    """Ask whether to go ahead. Just Enter means yes."""
    while True:
        answer = _ask("\nOpen a pull request with this setup? [Y/n] ").lower()
        if answer in ("", "y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("Please answer y or n.")


def _set_up(cwd: Path, options: Options, has_terminal: bool) -> int:
    """Do the work of run_setup(), which handles the errors."""
    root = _top_level(cwd)
    repo, repo_source = _find_repo(root, options.repo)
    state = _load_state(root, repo)
    if state.read(CONFIG_PATH) is not None:
        print(
            f"{repo} already uses autoloop: {CONFIG_PATH} is on {default_branch_ref(state.cfg)}.\n"
            "If the file is missing here, run `git pull`. To bring the repo up to date with "
            f"autoloop {__version__}, run `autoloop upgrade`."
        )
        return 0
    _check_access(state.cfg)
    if url := _find_open_pr(state.cfg, SETUP_BRANCH, root):
        print(f"A setup pull request is already open: {url}\nMerge it, then run `git pull`.")
        return 0

    ask = has_terminal and not options.yes and not options.dry_run
    plan = _make_plan(state, repo_source, options, ask)
    print(format_plan(plan))
    if options.dry_run:
        print("\nThis is a preview. Nothing was changed.")
        return 0
    if not options.yes:
        if not has_terminal:
            raise NeedsAnswer(
                "there is no terminal to ask you in. If the plan above is right, run "
                "`autoloop setup --yes`."
            )
        if not _confirm():
            print(UNCHANGED)
            return 0

    print()
    try:
        _create_on_github(plan)
        body = format_pr_body(plan)
        url = open_repo_pr(
            plan.cfg, SETUP_BRANCH, PR_TITLE, PR_TITLE, body, lambda path: _write_files(plan, path)
        )
    except (SetupError, UpgradeError, RepoPRError, OSError, ValueError) as exc:
        raise SetupError(
            f"{exc}\n"
            f"Your files and {plan.cfg.default_branch} are untouched. Labels and the issue that "
            "were already created stay on GitHub. Once the problem is fixed, run `autoloop setup` "
            "again: it carries on from there."
        ) from exc
    print(f"Pull request: {url}")
    try:
        results = _run_doctor(plan, root)
    except KeyboardInterrupt:
        print("\nStopped checking. The setup itself is done.")
        results = []
    print(_next_steps(url, results))
    return 0


def run_setup(cwd: Path, options: Options, has_terminal: Callable[[], bool] | None = None) -> int:
    """Set up autoloop in the repo around *cwd* and return the exit code.

    Nothing is changed before the user agrees, or at all with options.dry_run. Exit code 2 means
    that a question needs an answer: either the flag it names or a terminal.
    """
    terminal = (has_terminal or sys.stdin.isatty)()
    try:
        return _set_up(cwd, options, terminal)
    except Cancelled:
        print(UNCHANGED)
        return 0
    except NeedsAnswer as exc:
        print(f"Error: {exc}\n{UNCHANGED}", file=sys.stderr)
        return exc.exit_code
    except (SetupError, UpgradeError, RepoPRError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

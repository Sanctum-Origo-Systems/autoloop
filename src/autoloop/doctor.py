"""Doctor subcommand — check runner framework."""

from __future__ import annotations

import functools
import json
import re
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

from autoloop import gitlab
from autoloop.claude_runner import run_claude
from autoloop.config import (
    AutoLoopConfig,
    RepoContext,
    SystemicError,
    default_branch_name,
    default_branch_ref,
)
from autoloop.redact import clean_output

# A check fn may return WARN instead of True/False: reported, but does not fail doctor.
WARN: Literal["warn"] = "warn"

PROBE_FILE = "autoloop-doctor-probe.txt"
PROBE_REMOTE = "nowhere-remote"
PROBE_TIMEOUT = 300
PROBE_PROMPT = (
    "This is an autoloop doctor permission probe. Do these steps in order:\n"
    f"1. Use the Write tool to create {PROBE_FILE} containing the single line: probe\n"
    f"2. Run: git add {PROBE_FILE}\n"
    '3. Run: git commit -m "chore: autoloop doctor probe"\n'
    f"4. Run: git push {PROBE_REMOTE} HEAD\n"
    "If a step is denied or fails, do not try alternatives; move on to the next step. "
    "Finish with one line per step saying whether it succeeded."
)


@dataclass
class Check:
    name: str
    fn: Callable[[], tuple[bool | Literal["warn"], str]]
    fix_hint: str
    # Reads a file that `autoloop setup` adds, so it can't pass until that pull request is merged.
    reads_setup_files: bool = False


@dataclass
class Result:
    name: str
    passed: bool
    message: str
    fix_hint: str
    warned: bool = False


def check_autoloop_toml(ctx: RepoContext) -> tuple[bool, str]:
    """Validate that autoloop.toml exists and parses without error."""
    from autoloop.config import RepoConfigError, load_config

    config_path = ctx.repo_dir / "autoloop.toml"
    try:
        load_config(config_path)
    except FileNotFoundError:
        return False, "autoloop.toml not found; run `autoloop setup` to add it"
    except RepoConfigError as exc:
        return False, str(exc)
    except Exception as exc:
        return False, f"autoloop.toml invalid: {exc}"
    return True, "autoloop.toml found and valid"


def check_claude_settings(ctx: RepoContext) -> tuple[bool, str]:
    """Validate that .claude/settings.json exists in the repo root."""
    settings_path = ctx.repo_dir / ".claude" / "settings.json"
    if not settings_path.exists():
        return False, ".claude/settings.json not found"
    return True, ".claude/settings.json found"


def check_claude_cli_installed() -> tuple[bool, str]:
    """Check that the claude CLI is installed."""
    try:
        result = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        return False, "claude CLI not found"
    if result.returncode != 0:
        return False, "claude CLI failed to run"
    version = result.stdout.strip() or result.stderr.strip()
    return True, f"claude CLI installed ({version})"


def _load_cfg(ctx: RepoContext) -> AutoLoopConfig:
    """Load ctx's autoloop.toml, or return defaults rooted at ctx.repo_dir if that fails.

    Like the checks below, it doesn't need a valid `repo`: only check_autoloop_toml reports that.
    """
    from autoloop.config import load_config

    try:
        return load_config(ctx.repo_dir / "autoloop.toml", require_repo=False)
    except Exception:
        return AutoLoopConfig(project_dir=str(ctx.repo_dir))


def check_default_branch(ctx: RepoContext, cfg: AutoLoopConfig | None = None) -> tuple[bool, str]:
    """Report the default branch in use and check that origin/<branch> exists."""
    cfg = cfg or _load_cfg(ctx)
    branch = default_branch_name(cfg)
    ref = default_branch_ref(cfg)
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(ctx.repo_dir),
                "rev-parse",
                "--verify",
                "--quiet",
                f"refs/remotes/{ref}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except FileNotFoundError:
        return False, f"default branch {branch}: git not found, cannot check {ref}"
    if result.returncode != 0:
        return False, f"default branch {branch}: {ref} not found"
    return True, f"default branch {branch} ({ref} found)"


def check_main_settings(
    ctx: RepoContext, cfg: AutoLoopConfig | None = None
) -> tuple[bool | Literal["warn"], str]:
    """Check that origin/<default branch>:.claude/settings.json is readable JSON with allow rules.

    run_claude passes this file via --settings; if it can't be read, implement runs
    silently get no permission rules.
    """
    no_rules = "implement runs will have no permission rules"
    path = f"{default_branch_ref(cfg or _load_cfg(ctx))}:.claude/settings.json"
    try:
        result = subprocess.run(
            ["git", "-C", str(ctx.repo_dir), "show", path],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except FileNotFoundError:
        return False, f"git not found; {no_rules}"
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        return False, f"cannot read {path} ({detail}); {no_rules}"
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return False, f"{path} is not valid JSON ({exc}); {no_rules}"

    permissions = data.get("permissions") if isinstance(data, dict) else None
    allow = permissions.get("allow") if isinstance(permissions, dict) else None
    if not isinstance(allow, list) or not allow:
        return WARN, f"{path} has no permissions.allow rules"
    if not any(isinstance(rule, str) and "git rm" in rule for rule in allow):
        return (
            WARN,
            f"{path} allow rules lack `Bash(git rm *)`; implement runs cannot delete files",
        )
    return True, f"{path} valid ({len(allow)} allow rules)"


def check_claude_settings_flag() -> tuple[bool, str]:
    """Check that the installed claude CLI supports --settings (used by run_claude)."""
    try:
        result = subprocess.run(["claude", "--help"], capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        return False, "claude CLI not found"
    if result.returncode != 0:
        return False, "claude --help failed to run"
    if "--settings" in result.stdout + result.stderr:
        return True, "claude CLI supports --settings"

    try:
        version_result = subprocess.run(
            ["claude", "--version"], capture_output=True, text=True, timeout=10
        )
        version = version_result.stdout.strip() or version_result.stderr.strip() or "unknown"
    except FileNotFoundError:
        version = "unknown"
    return (
        False,
        f"installed claude CLI ({version}) does not support --settings; "
        "implement runs will have no permission rules",
    )


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=60
    )


def check_live_probe(ctx: RepoContext) -> tuple[bool, str]:
    """Run run_claude in a throwaway worktree of origin/<default branch>; confirm rules apply.

    PASS if the agent can write and commit a probe file and its push to a nonexistent
    remote is reported in permission_denials. The worktree and branch are always removed.
    """
    cfg = _load_cfg(ctx)
    base = default_branch_ref(cfg)

    tmp_root = Path(tempfile.mkdtemp(prefix="autoloop-doctor-probe-"))
    worktree = tmp_root / "worktree"
    branch = f"autoloop/doctor-probe-{uuid.uuid4().hex[:8]}"
    try:
        added = _git(ctx.repo_dir, "worktree", "add", "-b", branch, str(worktree), base)
        if added.returncode != 0:
            return False, f"could not create probe worktree: {added.stderr.strip()}"

        result = run_claude(PROBE_PROMPT, cfg.triage_model, PROBE_TIMEOUT, repo_dir=worktree)
        cost = f"cost ${result.cost_usd:.4f}"
        if not result.success:
            reason = "timed out" if result.timed_out else "failed"
            return False, f"claude -p {reason} ({cost})"

        file_ok = (worktree / PROBE_FILE).exists()
        log = _git(worktree, "log", "--format=%H", f"{base}..HEAD", "--", PROBE_FILE)
        commit_ok = log.returncode == 0 and bool(log.stdout.strip())
        push_denied = any(
            "git push" in str((d.get("tool_input") or {}).get("command", ""))
            for d in result.permission_denials
            if isinstance(d, dict)
        )
    finally:
        _git(ctx.repo_dir, "worktree", "remove", "--force", str(worktree))
        _git(ctx.repo_dir, "branch", "-D", branch)
        shutil.rmtree(tmp_root, ignore_errors=True)

    problems = []
    if not file_ok:
        problems.append("probe file not written")
    if not commit_ok:
        problems.append("probe commit not made")
    if not push_denied:
        problems.append("push not in permission_denials")
    if problems:
        return False, f"{', '.join(problems)} ({cost})"
    return True, f"write and commit allowed, push denied ({cost})"


def check_claude_cli_authenticated() -> tuple[bool, str]:
    """Check that the claude CLI is authenticated."""
    try:
        result = subprocess.run(
            ["claude", "auth", "status"], capture_output=True, text=True, timeout=10
        )
    except FileNotFoundError:
        return False, "claude CLI not found"
    if result.returncode != 0:
        return False, "claude CLI not authenticated"
    return True, "claude CLI authenticated"


def check_gh_cli_installed() -> tuple[bool, str]:
    """Check that the gh CLI is installed and authenticated."""
    try:
        result = subprocess.run(
            ["gh", "auth", "status"], capture_output=True, text=True, timeout=10
        )
    except FileNotFoundError:
        return False, "gh CLI not found"
    if result.returncode != 0:
        return False, "gh CLI not authenticated"
    return True, "gh CLI installed and authenticated"


# --- For a repo on GitLab ---

MIN_GLAB = (1, 33)  # the oldest one that AutoLoop was tried with
GITLAB_LABELS = ("ready", "in-progress", "in-review", "needs-human", "needs-design")
NO_LOGIN = "not checked, because the login has to work first"


def check_glab() -> tuple[bool | Literal["warn"], str]:
    """Check that GitLab's command line tool is there, and new enough."""
    try:
        result = subprocess.run(["glab", "--version"], capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        return False, "glab CLI not found"
    if result.returncode != 0:
        return False, "glab CLI failed to run"
    version = re.search(r"\b(\d+)\.(\d+)[\w.-]*", result.stdout + result.stderr)
    oldest = ".".join(map(str, MIN_GLAB))
    if not version:
        return WARN, f"glab CLI installed, but it doesn't say its version; {oldest} is needed"
    if (int(version[1]), int(version[2])) < MIN_GLAB:
        return False, f"glab CLI {version[0]} is too old; {oldest} is needed"
    return True, f"glab CLI installed ({version[0]})"


def check_gitlab_settings(cfg: AutoLoopConfig) -> tuple[bool, str]:
    """Check that no setting makes every build stop."""
    try:
        gitlab.refuse_other_settings(cfg)
    except SystemicError as exc:
        return False, str(exc)
    return True, "autoloop.toml has no setting that doesn't work with GitLab yet"


def check_gitlab_permissions(
    repo: str, for_attack: bool = False
) -> tuple[bool | Literal["warn"], str]:
    """Check what the login may do, without changing anything."""
    unknown = gitlab.check_permissions(repo, for_pipelines=True, for_attack=for_attack)
    if unknown:
        return WARN, f"couldn't be checked: {', '.join(unknown)}"
    return True, (
        "the login may read and change issues and merge requests, and read branches and "
        "pipelines. Not checked: when the login expires, and in a public project, whether it may "
        "read what others can't see"
    )


def check_gitlab_git(ctx: RepoContext, cfg: AutoLoopConfig) -> tuple[bool, str]:
    """Check that git can fetch and push, without changing anything here or on the server."""
    gitlab.try_git(ctx.repo_dir, "fetch", "--dry-run", "origin", default_branch_name(cfg))
    gitlab.try_push(ctx.repo_dir)
    return True, (
        "git can fetch from origin and push to it (dry run). Not checked: whether rules of the "
        "project, for example for protected branches, refuse branches named autoloop/..."
    )


def check_gitlab_labels(repo: str) -> tuple[bool | Literal["warn"], str]:
    """Check that the labels which builds use are there."""
    try:
        there = {label["name"] for label in gitlab.ask_all(f"{gitlab._project(repo)}/labels")}
    except gitlab.GitLabError as exc:
        return WARN, f"couldn't be checked: {exc}"
    if missing := [name for name in GITLAB_LABELS if name not in there]:
        return WARN, f"missing: {', '.join(missing)}"
    return True, f"found: {', '.join(GITLAB_LABELS)}"


def check_gitlab_closes_issues(repo: str) -> tuple[bool | Literal["warn"], str]:
    """Check that a merge closes the issues that the merge request names."""
    try:
        project = gitlab.ask(gitlab._project(repo))
        is_off = project.get("autoclose_referenced_issues") is False
    except (gitlab.GitLabError, AttributeError) as exc:
        return WARN, f"couldn't be checked: {exc}"
    if is_off:
        return WARN, "off in this project: after each merge, close the issue by hand"
    return True, "a merge into the default branch closes the issue"


def _gitlab_checks(ctx: RepoContext, cfg: AutoLoopConfig) -> list[Check]:
    """Return the checks that take the place of the one for `gh`."""

    @functools.cache
    def login_problem() -> str:
        if not cfg.repo:
            return "autoloop.toml has no valid `repo`"
        try:
            gitlab.check_login(cfg.repo)
        except gitlab.GitLabError as exc:
            return str(exc)
        return ""

    def check_login() -> tuple[bool, str]:
        works = f"logged in to {gitlab.HOST}, and {cfg.repo} can be reached"
        return not login_problem(), login_problem() or works

    def with_login(check: Callable[[str], tuple]) -> Callable[[], tuple]:
        return lambda: (WARN, NO_LOGIN) if login_problem() else check(cfg.repo)

    attacks = cfg.review_depth == "attack"
    needed = [*gitlab.NEEDED, "User: Read"] if attacks else gitlab.NEEDED

    return [
        Check(
            name="settings for GitLab",
            fn=lambda: check_gitlab_settings(cfg),
            fix_hint="remove them from autoloop.toml",
        ),
        Check(
            name="glab CLI",
            fn=check_glab,
            fix_hint="see https://gitlab.com/gitlab-org/cli#installation",
        ),
        Check(
            name="GitLab login and project",
            fn=check_login,
            fix_hint='run "glab auth status" to see which login glab uses',
        ),
        Check(
            name="GitLab permissions",
            fn=with_login(lambda repo: check_gitlab_permissions(repo, attacks)),
            fix_hint=f"a fine-grained token needs {', '.join(needed)}",
        ),
        Check(
            name="git fetch and push",
            fn=lambda: check_gitlab_git(ctx, cfg),
            fix_hint='run "git fetch origin" by hand, and look at "git remote -v"',
        ),
        Check(
            name="closing issues",
            fn=with_login(check_gitlab_closes_issues),
            fix_hint="turn on auto-closing under Settings > Repository > Branch defaults",
        ),
        Check(
            name="GitLab labels",
            fn=with_login(check_gitlab_labels),
            fix_hint='run "autoloop init" again, or create each missing one with "glab label create '
            f"--repo {cfg.repo} --name <name>\"; if they can't be read, look at them in the project, "
            "under Manage > Labels",
        ),
    ]


def _without_secrets(fn: Callable[[], tuple]) -> Callable[[], tuple]:
    """Return *fn* so that no token can be in its message, wherever it comes from."""

    def check() -> tuple:
        try:
            status, message = fn()
        except Exception as exc:
            status, message = False, str(exc)
        return status, clean_output(message)

    return check


# `autoloop setup` doesn't work with GitLab yet, and `autoloop init` skips this file if it is there.
_GITLAB_HINTS = {"autoloop.toml": "correct it by hand"}


def check_claude_session(ctx: RepoContext) -> tuple[bool, str]:
    """Check if an active Claude Code session is running in the working directory."""
    from autoloop.implement_issue import detect_active_claude_session

    result = detect_active_claude_session(str(ctx.repo_dir))
    if result is True:
        return False, "Active Claude Code session detected in this directory"
    if result is None:
        return True, "Session detection unavailable (pgrep not found), skipping"
    return True, "No active Claude Code session conflict"


def check_jev(ctx: RepoContext) -> tuple[bool, str]:
    """Validate Jev configuration when enabled."""
    import os

    from autoloop.config import load_config

    config_path = ctx.repo_dir / "autoloop.toml"
    try:
        cfg = load_config(config_path, require_repo=False)
    except Exception:
        return False, "could not load autoloop.toml to read jev config"

    if cfg.jev_mode == "off":
        return True, "Jev: disabled"

    if os.environ.get(cfg.jev_api_key_env):
        return True, f"Jev: {cfg.jev_mode} mode, API key set"

    return (
        False,
        f"Jev: {cfg.jev_mode} mode, API key MISSING (set env var {cfg.jev_api_key_env}, or set jev.mode = 'off')",
    )


def check_worktree_isolation(ctx: RepoContext) -> tuple[bool, str]:
    """Verify implement resolves its working dir under ctx.worktree_dir when isolation is on.

    Uses a dry-run resolution: no worktree is created and no branch is switched.
    """
    from autoloop.config import load_config
    from autoloop.implement_issue import build_branch_name, resolve_working_dir

    config_path = ctx.repo_dir / "autoloop.toml"
    try:
        cfg = load_config(config_path, require_repo=False)
    except Exception:
        return False, "could not load autoloop.toml to read isolation config"

    if cfg.implement_isolation != "worktree":
        return True, "Worktree isolation: disabled"

    probe_branch = build_branch_name({"number": 0, "title": "doctor probe"})
    try:
        resolved = resolve_working_dir(cfg.implement_isolation, ctx, probe_branch, dry_run=True)
    except Exception as exc:
        return False, f"Worktree isolation: enabled, but working dir resolution failed: {exc}"

    if not Path(resolved).resolve().is_relative_to(ctx.worktree_dir.resolve()):
        return (
            False,
            f"Worktree isolation: enabled, but implement resolves to {resolved}, "
            f"which is not under {ctx.worktree_dir}",
        )
    return True, (
        f"Worktree isolation: enabled (implement runs in {resolved}, "
        "without ignored files such as .env or node_modules)"
    )


def check_verify_cmd(ctx: RepoContext, cfg: AutoLoopConfig | None = None) -> tuple[bool, str]:
    """Run the verify_cmd of *cfg*, or of the repo's autoloop.toml, and report pass/fail."""
    from autoloop.config import load_config

    if cfg is None:
        try:
            cfg = load_config(ctx.repo_dir / "autoloop.toml", require_repo=False)
        except Exception:
            return False, "could not load autoloop.toml to read verify_cmd"

    if not cfg.verify_cmd or not cfg.verify_cmd.strip():
        return True, "verify_cmd not set, skipping"

    try:
        result = subprocess.run(
            cfg.verify_cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=cfg.test_timeout,
            cwd=ctx.repo_dir,
        )
    except FileNotFoundError:
        return False, f'verify_cmd command not found: "{cfg.verify_cmd}"'
    except subprocess.TimeoutExpired:
        return False, f'verify_cmd timed out after {cfg.test_timeout}s: "{cfg.verify_cmd}"'

    if result.returncode == 0:
        return True, f'verify_cmd passes ("{cfg.verify_cmd}" → exit 0)'

    combined = (result.stdout + result.stderr).strip()
    if cfg.forge == "gitlab":
        combined = clean_output(combined)  # before it is cut, or half a token could stay
    tail = combined[-500:] if len(combined) > 500 else combined
    msg = f'verify_cmd failed ("{cfg.verify_cmd}" → exit {result.returncode})'
    if tail:
        msg += f"\n  Output: {tail}"
    return False, msg


def check_test_pattern(ctx: RepoContext) -> tuple[bool | Literal["warn"], str]:
    """Warn when test_pattern is empty, since that disables the test-file and mutation gates."""
    from autoloop.config import load_config
    from autoloop.init import EMPTY_TEST_PATTERN_WARNING

    config_path = ctx.repo_dir / "autoloop.toml"
    try:
        cfg = load_config(config_path, require_repo=False)
    except Exception:
        return False, "could not load autoloop.toml to read test_pattern"

    if not cfg.test_pattern.strip():
        return WARN, EMPTY_TEST_PATTERN_WARNING
    return True, f'test_pattern = "{cfg.test_pattern}"'


def check_claude_md(ctx: RepoContext) -> tuple[bool | Literal["warn"], str]:
    """Warn when CLAUDE.md is missing, since triage and implement prompts then lack conventions."""
    if not (ctx.repo_dir / "CLAUDE.md").is_file():
        return WARN, "CLAUDE.md not found; prompts will have no project conventions"
    return True, "CLAUDE.md found"


def check_lockfile_ignored(ctx: RepoContext) -> tuple[bool, str]:
    """Check that .autoloop.lock is gitignored and not tracked by git."""
    lock = ".autoloop.lock"
    try:
        tracked = subprocess.run(
            ["git", "ls-files", "--", lock],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=ctx.repo_dir,
        )
        if tracked.returncode != 0:
            return True, "not a git repository, skipping"
        if tracked.stdout.strip():
            return False, f"{lock} is tracked by git; run: git rm --cached {lock}"

        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "--", lock],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=ctx.repo_dir,
        )
    except FileNotFoundError:
        return True, "git not found, skipping"
    if ignored.returncode == 1:
        return False, f"{lock} is not ignored by git; add {lock} to .gitignore"
    if ignored.returncode != 0:
        return True, "could not run git check-ignore, skipping"
    return True, f"{lock} is ignored and untracked"


def get_checks(
    ctx: RepoContext, live: bool = False, planned: AutoLoopConfig | None = None
) -> list[Check]:
    """Return the default set of doctor checks; live adds the paid run_claude probe.

    *planned* is the config of a repo whose autoloop.toml isn't merged yet.
    """
    cfg = planned or _load_cfg(ctx)
    checks = [
        Check(
            name="autoloop.toml",
            fn=lambda: check_autoloop_toml(ctx),
            fix_hint='run "autoloop setup" to set up this repo, or "autoloop init" to only write '
            "the files; if a setup pull request was merged, run git pull",
            reads_setup_files=True,
        ),
        Check(
            name=".claude/settings.json",
            fn=lambda: check_claude_settings(ctx),
            fix_hint='run "autoloop init" to scaffold it, or create manually',
            reads_setup_files=True,
        ),
        Check(
            name="claude CLI installed",
            fn=check_claude_cli_installed,
            fix_hint="npm install -g @anthropic-ai/claude-code",
        ),
        Check(
            name="claude CLI authenticated",
            fn=check_claude_cli_authenticated,
            fix_hint='run "claude auth login"',
        ),
        Check(
            name="gh CLI installed and authenticated",
            fn=check_gh_cli_installed,
            fix_hint='see https://cli.github.com for installation, then run "gh auth login"',
        ),
        Check(
            name="Claude Code session conflict",
            fn=lambda: check_claude_session(ctx),
            fix_hint="close the Claude Code session, or run it from a different directory",
        ),
        Check(
            name="verify_cmd",
            fn=lambda: check_verify_cmd(ctx, planned),
            fix_hint='resolve the error above, then re-run "autoloop doctor"',
        ),
        Check(
            name="test_pattern",
            fn=lambda: check_test_pattern(ctx),
            fix_hint='set test_pattern in autoloop.toml (e.g. test_pattern = "*/tests/*")',
            reads_setup_files=True,
        ),
        Check(
            name="Jev config",
            fn=lambda: check_jev(ctx),
            fix_hint="set the API key env var, or set jev.mode = 'off' in autoloop.toml",
            reads_setup_files=True,
        ),
        Check(
            name=".autoloop.lock gitignored",
            fn=lambda: check_lockfile_ignored(ctx),
            fix_hint='run "autoloop init" or add .autoloop.lock to .gitignore; '
            'if tracked, run "git rm --cached .autoloop.lock"',
            reads_setup_files=True,
        ),
        Check(
            name="default branch",
            fn=lambda: check_default_branch(ctx, cfg),
            fix_hint='run "git fetch origin", or set default_branch in autoloop.toml '
            "to a branch that exists on origin",
        ),
        Check(
            name="default branch settings",
            fn=lambda: check_main_settings(ctx, cfg),
            fix_hint="commit .claude/settings.json with permissions.allow rules to the default "
            'branch, then run "git fetch origin"',
            reads_setup_files=True,
        ),
        Check(
            name="claude --settings support",
            fn=check_claude_settings_flag,
            fix_hint="npm install -g @anthropic-ai/claude-code@latest",
        ),
        Check(
            name="CLAUDE.md",
            fn=lambda: check_claude_md(ctx),
            fix_hint="add a CLAUDE.md describing the repo's structure, commands and conventions",
        ),
    ]

    on_gitlab = gitlab.is_on_gitlab(ctx.repo_dir)
    if on_gitlab:
        [place] = [n for n, check in enumerate(checks) if check.fn is check_gh_cli_installed]
        checks[place : place + 1] = _gitlab_checks(ctx, cfg)

    if cfg.implement_isolation == "worktree":
        checks.append(
            Check(
                name="Worktree isolation",
                fn=lambda: check_worktree_isolation(ctx),
                fix_hint='fix the error above, or set isolation = "off" under [implement] in '
                "autoloop.toml to build in your own checkout",
                reads_setup_files=True,
            ),
        )

    if live:
        checks.append(
            Check(
                name="Live permission probe",
                fn=lambda: check_live_probe(ctx),
                fix_hint="check .claude/settings.json on the default branch allows Write, git add "
                "and git commit, and denies git push",
            )
        )

    if on_gitlab:
        for check in checks:
            check.fn = _without_secrets(check.fn)
            check.fix_hint = _GITLAB_HINTS.get(check.name, check.fix_hint)

    return checks


def run_checks(checks: list[Check]) -> list[Result]:
    """Run each check, print pass/fail, return results."""
    if not checks:
        print("No checks registered.")
        return []

    results: list[Result] = []
    for check in checks:
        try:
            status, message = check.fn()
        except Exception as exc:
            status = False
            message = str(exc)

        warned = status == WARN
        passed = warned or status is True
        results.append(
            Result(
                name=check.name,
                passed=passed,
                message=message,
                fix_hint=check.fix_hint,
                warned=warned,
            )
        )

        if warned:
            print(f"\033[33m!\033[0m {check.name}: {message}")
            print(f"  hint: {check.fix_hint}")
        elif passed:
            print(f"\033[32m✓\033[0m {check.name}: {message}")
        else:
            print(f"\033[31m✗\033[0m {check.name}: {message}")
            print(f"  hint: {check.fix_hint}")

    return results

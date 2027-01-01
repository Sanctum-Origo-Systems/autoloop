"""Implement the top ready GitHub issue via Claude.

Config-driven pipeline: all repo-specific constants are read from autoloop.toml
via load_config().
"""

from __future__ import annotations

import contextlib
import fcntl
import fnmatch
import functools
import json
import logging
import os
import platform
import re
import stat
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator, Set
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from autoloop.claude_runner import ClaudeResult, run_claude
from autoloop.config import (
    RUN_STOPPED,
    AutoLoopConfig,
    RepoContext,
    SystemicError,
    default_branch_name,
    default_branch_ref,
    load_config,
    pin_default_branch,
)
from autoloop.context import resolve_section
from autoloop.edits import (
    CHECK_MESSAGE,
    LEFTOVER_MESSAGE,
    WIP_MESSAGE,
    BlockedWorktreeError,
    UnsavedEditsError,
    check_can_switch,
    check_not_locked,
    has_edits,
    keep_detached_commits,
    move_worktree_aside,
    save_edits,
    save_leftovers,
    stash_edits,
)
from autoloop.fix_pr import COMMENT_PREFIX as FIX_PR_COMMENT_PREFIX
from autoloop.fix_pr import _describe_commits
from autoloop.gitlab import as_typed, say, show_notes
from autoloop.init import install_commands
from autoloop.integrity import (
    PYTEST_FILES,
    Finding,
    IntegrityReport,
    build_integrity_comment,
    compare_pytest_options,
    compare_test_files,
    is_collected_file,
    tests_in,
)
from autoloop.interrupt import Interrupted, exit_on_signals, seconds_left
from autoloop.jev_log import append_line
from autoloop.mutation import (
    Mutant,
    MutationResult,
    Survivor,
    check_unmutated_tests,
    collect_diff,
    generate_mutants,
    mutation_test_command,
    new_folder_timeout,
    run_mutants,
)
from autoloop.mutation_copies import remove_temporary_worktree
from autoloop.phases import PhaseTimes, describe_phases
from autoloop.private_files import (
    changed_entries,
    files_outside_git,
    git_checked,
    shown,
    tree_entries,
)
from autoloop.prune import (
    delete_branch,
    format_report,
    list_worktrees,
    prune,
    remove_worktree,
    set_aside_build,
)
from autoloop.redact import clean_output, code_block, publishable
from autoloop.repo_pr import RepoPRError, _find_open_pr
from autoloop.review_queue import (
    REVIEW_QUEUE_CHECK_NAME,
    parse_dependency_numbers,
    refresh_review_queue,
    strip_markdown_code,
)
from autoloop.running import RunningBuild, checkout_id
from autoloop.shell import run_command, run_shell, wait_for_git_lock
from autoloop.unfinished import (
    KEEP_FAILED_DAYS,
    clear_unfinished,
    get_branch_commit,
    get_unfinished_issue,
    has_no_own_commits,
    mark_unfinished,
)
from autoloop.unsaved import GitUnclearError, describe_names, describe_unsaved, unsaved_work

cfg = None


# After this many builds in a row that a failed call stopped, the issue itself may be the reason.
MAX_STOPPED_BUILDS = 3
STOPPED_RUN_TYPE = "stopped"  # in the run history; eval counts only "implement"


class UnclearPRError(SystemicError):
    """GitHub may have opened the pull request, and can't be asked."""


class ReviewUnfinishedError(SystemicError):
    """A call failed after the pull request was opened, or after it may have been."""


class OpenPRLookupError(Exception):
    """GitHub could not say which open pull requests close an issue."""


LOOKUP_FAILED = "could not check for open pull requests"


EMPTY_BRANCH_DIAGNOSTIC = """\
No changes were produced by the implementation agent.
This usually means the agent could not act, not that the code is wrong.
Likely causes:
 1. Missing .claude/settings.json permissions (run: autoloop init to scaffold)
 2. An active Claude Code session in this directory (close it or run elsewhere)"""

NOTHING_COMMITTED_DIAGNOSTIC = """\
The implementation agent changed files, but committed nothing.
Likely causes:
 1. Missing .claude/settings.json permissions for `git add` and `git commit`
    (run: autoloop init to scaffold)
 2. The agent stopped before it was done"""

# Without names, because a file name can be private too.
OWN_WORK_DIAGNOSTIC = """\
Nothing was pushed. The commits of this build contain files or commits that were only in a
person's checkout. The output of the run names them, on the machine that ran it."""

MISSING_FILES_HINT = """\
A package or a file that the tests need may be missing. They run in a separate folder, without the
files that git ignores or doesn't track, such as node_modules or .env.
- Packages: they have to be installed in {folder}.
  An agent can do that if .claude/settings.json allows it, for example with "Bash(npm install)".
- Your own files, such as .env: set isolation = "off" under [implement] in autoloop.toml."""
_MISSING_FILES = re.compile(
    r"not found$|No module named|Cannot find (?:module|package)|No such file|ENOENT", re.MULTILINE
)

# Every review-pr failure comment carries this marker so _get_last_review_comment can find it.
REVIEW_FAILURE_MARKER = "<!-- autoloop:review-pr-failed -->"


# --- Worktree lifecycle helpers ---


def ensure_worktree(ctx: RepoContext, branch: str, start: str = "") -> Path:
    """Create a persistent worktree for *branch* under ctx.worktree_dir if it doesn't exist.

    The branch then points to *start*, by default the default branch.
    """
    wt_path = ctx.worktree_dir / branch
    if wt_path.exists():
        return wt_path
    ctx.worktree_dir.mkdir(parents=True, exist_ok=True)
    # On a signal, git gets the time to remove a half-made worktree, or its lock file in the other
    # calls like this one. Killed at once, it would leave them, and they block the next build.
    wait_for_git_lock(
        run_command,
        ["git", "worktree", "add", str(wt_path), "-B", branch, start or default_branch_ref(cfg)],
        own_session=False,
        cwd=ctx.repo_dir,
        check=True,
    )
    return wt_path


def reset_worktree_branch(worktree_path: Path, branch: str, start: str = "") -> None:
    """Reset a worktree without unsaved work, and its branch, to *start* or the default branch.

    Builds pass a commit ID: `checkout -B` reads a ref twice, for the files and for the branch. If
    a fetch moved it in between, the next commit would undo what was merged.
    """
    start = start or default_branch_ref(cfg)
    if work := unsaved_work(worktree_path, start):
        raise UnsavedEditsError(f"{worktree_path} has {describe_unsaved(work)}")
    subprocess.run(["git", "reset", "--hard"], cwd=worktree_path, check=True)
    subprocess.run(["git", "clean", "-fd"], cwd=worktree_path, check=True)
    wait_for_git_lock(
        subprocess.run,
        ["git", "checkout", "-B", branch, start],
        cwd=worktree_path,
        check=True,
    )


def resolve_working_dir(
    isolation: str, ctx: RepoContext, branch: str, dry_run: bool = False, start: str = ""
) -> Path:
    """Return the working directory based on isolation mode.

    When isolation is 'worktree', creates/reuses a worktree and resets the branch to *start*.
    With dry_run, returns the worktree path without creating it or touching git.
    When isolation is 'off', returns Path.cwd().
    """
    if isolation == "worktree":
        if dry_run:
            return ctx.worktree_dir / branch
        wt_path = ensure_worktree(ctx, branch, start)
        reset_worktree_branch(wt_path, branch, start)
        return wt_path
    return Path.cwd()


# --- Pure functions (testable without mocking) ---


def build_branch_name(issue: dict) -> str:
    """Slugify issue into a branch name."""
    slug = re.sub(r"[^a-z0-9]+", "-", issue["title"].lower()).strip("-")[:50]
    return f"autoloop/{issue['number']}-{slug}"


def truncate_spec(body: str, max_chars: int, issue_url: str = "") -> str:
    """Truncate an issue spec to *max_chars*, preserving the beginning."""
    if max_chars <= 0 or len(body) <= max_chars:
        return body
    truncated = body[:max_chars]
    note = "\n\n[Issue body truncated."
    if issue_url:
        note += f" Full issue: {issue_url}"
    note += "]"
    return truncated + note


def parse_and_strip_metric_targets(body: str) -> tuple[str, list[str]]:
    """Strip **Metric Target:** lines from an issue body."""
    targets = []
    cleaned_lines = []
    for line in body.splitlines(keepends=True):
        if re.match(r"\s*\*\*Metric Target:\*\*", line):
            targets.append(line.rstrip("\n").rstrip("\r"))
        else:
            cleaned_lines.append(line)
    return "".join(cleaned_lines), targets


_SPEC_REF_RE = re.compile(r"^\s*(?:[-*]\s+)?\**Spec:\**\s*`?([^`\s]+#[^`\n]+?)`?\s*$", re.M | re.I)


def parse_spec_references(body: str) -> list[str]:
    """Return unique `path#section` references from `Spec:` lines in an issue body, in order."""
    return list(
        dict.fromkeys(m.group(1).strip() for m in _SPEC_REF_RE.finditer(strip_markdown_code(body)))
    )


def build_context_block(body: str, repo_dir: Path) -> str:
    """Build a prompt block with the spec sections referenced in *body*.

    Returns "" when cfg.context_paths is empty or nothing resolves. The block's section text
    is capped at cfg.context_truncation characters, independently of cfg.spec_truncation.
    """
    if not cfg.context_paths:
        return ""
    remaining = cfg.context_truncation
    sections = []
    for ref in parse_spec_references(body):
        if remaining <= 0:
            break
        resolved = resolve_section(ref, cfg.context_paths, remaining, repo_dir)
        if resolved.warning:
            logging.warning(resolved.warning)
        if resolved.text:
            sections.append(f"### {ref}\n\n{resolved.text}")
            remaining -= len(resolved.text)
    if not sections:
        return ""
    return "## Referenced Spec Sections\n\n" + "\n\n".join(sections) + "\n\n"


def extract_linked_issue_number(title: str, body: str) -> int | None:
    """Extract linked issue number from PR title or body.

    Looks for 'Closes #N', 'Fixes #N', 'Resolves #N' in body,
    or '(#N)' in title. GitLab knows more words.
    """
    words = r"(?:closes|fixes|resolves)\s+"
    if cfg and cfg.forge == "gitlab":
        words = r"\b(?:clos(?:e[sd]?|ing)|fix(?:e[sd]|ing)?|resolv(?:e[sd]?|ing)"
        words += r"|implement(?:s|ed|ing)?):?\s+"
    for pattern in (
        rf"{words}#(\d+)",
        r"\(#(\d+)\)",
    ):
        match = re.search(pattern, f"{body}\n{title}", re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def detect_issue_type(body: str, title: str = "") -> str:
    """Determine conventional commit type from issue body, falling back to title prefix."""
    body_lower = (body or "").lower()
    if "## type\nbug" in body_lower:
        return "fix"
    if "## type\nrefactor" in body_lower:
        return "refactor"
    if "## type\nmigration" in body_lower:
        return "refactor"
    if "## type\ndocs" in body_lower:
        return "docs"
    if "## type\nchore" in body_lower:
        return "chore"
    if "## type\n" not in body_lower and title:
        match = _TYPE_PREFIX_RE.match(title)
        if match:
            return match.group(1).lower()
    return "feat"


_TYPE_PREFIX_RE = re.compile(r"^(fix|feat|refactor|docs|chore):\s*", re.IGNORECASE)


def strip_type_prefix(title: str) -> str:
    """Remove a leading conventional-commit type prefix from a title."""
    return _TYPE_PREFIX_RE.sub("", title)


def build_pr_body(
    issue: dict,
    attempts: int = 0,
    duration: float = 0,
    cost_usd: float = 0.0,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
    permission_denials: list[str] | None = None,
    phases: dict[str, float] | None = None,
    flaky_tests: list[str] | None = None,
) -> str:
    """Build the PR description markdown."""
    body = (
        f"Closes #{issue['number']}\n\n"
        f"## Summary\n"
        f"{issue['title']}\n\n"
        f"## Test Plan\n"
        f"- `{cfg.verify_cmd}` — all tests pass\n"
    )
    if cfg.lint_command:
        body += f"- `{cfg.lint_command}` — clean\n"
    body += "\n"
    if attempts > 0:
        total_tokens = input_tokens + cache_creation_tokens + cache_read_tokens + output_tokens
        body += (
            f"## AutoLoop Run Stats\n"
            f"- Attempts: {attempts}/{cfg.max_retries}\n"
            f"- Duration: {duration:.0f}s\n"
            + (f"- Phases: {describe_phases(phases)}\n" if phases else "")
            + f"- Input tokens: {input_tokens:,}\n"
            f"- Cache creation tokens: {cache_creation_tokens:,}\n"
            f"- Cache read tokens: {cache_read_tokens:,}\n"
            f"- Output tokens: {output_tokens:,}\n"
            f"- Total tokens: {total_tokens:,}\n"
            f"- Cost: ${cost_usd:.2f}\n\n"
        )
    if permission_denials:
        body += "## Permission Denials\nThe implement agent was denied these tool calls:\n"
        body += "".join(f"- `{d}`\n" for d in permission_denials)
        body += "\n"
    if flaky_tests:
        body += (
            "## Probably Flaky Tests\n"
            "Before the mutation check, the tests failed once and then passed on the same code:\n"
            f"{code_block(describe_flaky_tests(flaky_tests))}\n\n"
        )
    body += "Automated implementation by AutoLoop."
    return body


MAX_FLAKY_TESTS = 10


def describe_flaky_tests(names: list[str]) -> str:
    """Return the first few names, one on each line. Not safe as Markdown without a code block."""
    lines = names[:MAX_FLAKY_TESTS]
    if len(names) > MAX_FLAKY_TESTS:
        lines.append(f"and {len(names) - MAX_FLAKY_TESTS} more")
    return "\n".join(lines)


# <<EOF, <<'EOF', <<"EOF" and <<-EOF, but not a here-string (<<<) or a shift such as 1<<2.
_HEREDOC_RE = re.compile(
    r"""(?<!<)<<(-?)[ \t]*(?:'([^']*)'|"([^"]*)"|\\?([^\s\d=;&|<>()'"`\\][^\s;&|<>()'"`\\]*))"""
)

_MAX_DENIAL_DETAIL_CHARS = 200


def _omit_heredoc_bodies(command: str) -> list[str]:
    """Return the lines of *command* with each heredoc body replaced by a count.

    A heredoc with no closing line runs to the end of the command.
    """
    kept = []
    lines = iter(command.splitlines())
    for line in lines:
        heredocs = _HEREDOC_RE.findall(line)
        omitted = 0
        for dash, single_quoted, double_quoted, bare in heredocs:
            delimiter = single_quoted or double_quoted or bare
            for body_line in lines:
                if (body_line.lstrip("\t") if dash else body_line) == delimiter:
                    break
                omitted += 1
        kept.append(f"{line} [{omitted} lines omitted]" if heredocs else line)
    return kept


def _shorten_denied_input(text: str) -> str:
    """Shorten a denied command or path to one line, without heredoc bodies."""
    # Clean before cutting: a secret that is cut in two is not recognized any more.
    lines = _omit_heredoc_bodies(publishable(text))
    detail = "; ".join(line for line in lines if line.strip())
    if len(detail) > _MAX_DENIAL_DETAIL_CHARS:
        detail = detail[:_MAX_DENIAL_DETAIL_CHARS] + " …"
    return detail


def format_permission_denials(denials: list[dict]) -> list[str]:
    """Render ClaudeResult.permission_denials as unique one-line `Tool: input` strings.

    The entries are published in the PR description, so file contents passed in heredocs are
    left out, and backticks are replaced to keep each entry inside its code span.
    """
    lines = []
    for d in denials:
        if not isinstance(d, dict):
            continue
        tool = d.get("tool_name") or "unknown tool"
        tool_input = d.get("tool_input") or {}
        detail = ""
        if isinstance(tool_input, dict):
            detail = tool_input.get("command") or tool_input.get("file_path") or ""
            detail = _shorten_denied_input(str(detail))
        entry = f"{tool}: {detail}" if detail else tool
        lines.append(entry.replace("`", "'"))
    return list(dict.fromkeys(lines))


def collect_verification_errors(
    ahead_count: str,
    test_rc: int,
    test_out: str,
    lint_rc: int,
    changed_files: list[str],
    test_pattern: str = "tests/*.py",
    issue_type: str = "feat",
    test_gate_skip_types: list[str] | None = None,
) -> list[str]:
    """Build error list from verification subprocess results."""
    errors = []
    if ahead_count.strip() == "0" or not ahead_count.strip():
        errors.append("No commits on branch")
    if test_rc != 0:
        errors.append(f"Tests failed:\n{test_out[-500:]}")
    if lint_rc != 0:
        errors.append("Lint or format check failed")
    skip_types = test_gate_skip_types if test_gate_skip_types is not None else []
    if test_pattern and issue_type not in skip_types:
        test_files = [f for f in changed_files if fnmatch.fnmatch(f, test_pattern)]
        if not test_files:
            errors.append("No test files were added or modified")
    return errors


# --- Lockfile ---


@contextmanager
def _one_at_a_time(folder: Path) -> Iterator[None]:
    """Let only one process at a time do this step in *folder*."""
    handle = os.open(folder, os.O_RDONLY)
    try:
        with contextlib.suppress(OSError):  # not every network file system can do it
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def acquire_lock(repo_dir: Path) -> bool:
    """Acquire lockfile. Returns False if another run is active."""
    with _one_at_a_time(repo_dir):  # of two that start together, one gets it
        return _acquire_lock(repo_dir / ".autoloop.lock")


def _acquire_lock(lockfile: Path) -> bool:
    if lockfile.exists():
        try:
            pid = int(lockfile.read_text().strip())
            try:
                os.kill(pid, 0)
            except PermissionError:
                pass  # PID is alive but owned by another user
            print(f"Skipping run: lock held by PID {pid}")
            return False
        except (ProcessLookupError, ValueError):
            pass
    lockfile.write_text(str(os.getpid()))
    return True


def release_lock(repo_dir: Path):
    """Remove the lockfile, unless it belongs to another run."""
    lockfile = repo_dir / ".autoloop.lock"
    if lockfile.exists() and lockfile.read_text().strip() == str(os.getpid()):
        lockfile.unlink(missing_ok=True)


def log_run(
    issue_number: int,
    success: bool,
    attempts: int,
    duration: float,
    cost_usd: float,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    *,
    ctx: RepoContext,
    model: str,
    run_type: str = "implement",
    pr_number: int | None = None,
    auto_merge: dict | None = None,
    impl_cost_usd: float | None = None,
    review_cost_usd: float | None = None,
    phases: dict[str, float] | None = None,
    attack: dict | None = None,
    is_retry: bool = False,
):
    """Append a JSON entry to ctx.data_dir/run_history.jsonl, the file eval reads.

    cost_usd is the run total; impl_cost_usd and review_cost_usd record its split when given.
    model is the resolved model id that did the work, after autoloop.toml and env overrides.
    phases has the seconds of each phase, which add up to duration. Older lines don't have it.
    attack has the results, cost and seconds of attack reviews, which are part of the totals.
    is_retry marks a build that `autoloop run` tried again soon after a failed call.
    """
    entry = {
        "timestamp": datetime.now(UTC).isoformat(),
        "type": run_type,
        "issue": issue_number,
        "model": model,
        "success": success,
        "attempts": attempts,
        "duration_seconds": round(duration),
        "cost_usd": round(cost_usd, 2),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
    }
    if impl_cost_usd is not None:
        entry["impl_cost_usd"] = round(impl_cost_usd, 2)
    if review_cost_usd is not None:
        entry["review_cost_usd"] = round(review_cost_usd, 2)
    if phases is not None:
        entry["phases"] = {name: round(seconds) for name, seconds in phases.items()}
    if is_retry:
        entry["retry"] = True
    if pr_number is not None:
        entry["pr_number"] = pr_number
    if auto_merge is not None:
        entry["auto_merge"] = auto_merge
    if attack is not None:
        entry["attack"] = attack
    append_line(ctx.data_dir / "run_history.jsonl", entry)


# --- Active session detection ---


def _get_ppid_via_proc(pid: int) -> int | None:
    """Read parent PID from /proc (Linux)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return int(stat.split(")")[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def _get_ppid_via_ps(pid: int) -> int | None:
    """Read parent PID via ps (portable fallback for macOS, etc.)."""
    try:
        result = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            return int(result.stdout.strip())
    except (FileNotFoundError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def _get_own_pid_chain() -> set[int]:
    """Collect PIDs from the current process up through all ancestors."""
    chain = set()
    pid = os.getpid()
    use_proc = Path("/proc").is_dir()
    while pid > 0:
        chain.add(pid)
        ppid = _get_ppid_via_proc(pid) if use_proc else _get_ppid_via_ps(pid)
        if ppid is None:
            if use_proc:
                ppid = _get_ppid_via_ps(pid)
            if ppid is None:
                break
        if ppid in chain or ppid <= 0:
            break
        pid = ppid
    return chain


def detect_active_claude_session(project_dir: str) -> bool | None:
    """Check if an interactive Claude Code session is active in the project directory.

    Returns True if a session is detected, False if none found, or None if
    detection is inconclusive (tools unavailable).
    """
    project_dir = os.path.realpath(project_dir)
    logging.debug("detect_active_claude_session: resolved project_dir=%s", project_dir)

    try:
        result = subprocess.run(
            ["pgrep", "-af", "claude"],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return None

    if result.returncode != 0 or not result.stdout.strip():
        return False

    pids = []
    for line in result.stdout.strip().splitlines():
        parts = line.split(None, 1)
        if not parts:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if len(parts) <= 1:
            continue
        cmdline = parts[1]
        if "--dangerously-skip-permissions" in cmdline:
            continue
        if ".claude/shell-snapshots/" in cmdline:
            continue
        pids.append(pid)

    if not pids:
        return False

    own_chain = _get_own_pid_chain()
    pids = [p for p in pids if p not in own_chain]
    if not pids:
        return False

    if platform.system() == "Darwin":
        return _check_cwd_lsof(pids, project_dir)
    return _check_cwd_proc(pids, project_dir)


def _check_cwd_lsof(pids: list[int], project_dir: str) -> bool | None:
    """Use lsof to check if any pid has cwd matching project_dir (macOS)."""
    try:
        result = subprocess.run(
            ["lsof", "-a", "-d", "cwd", "-Fn"]
            + [item for pid in pids for item in ("-p", str(pid))],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return None

    if result.returncode != 0:
        return None

    for line in result.stdout.splitlines():
        if line.startswith("n"):
            cwd = os.path.realpath(line[1:])
            logging.debug("detect_active_claude_session: session cwd=%s", cwd)
            if cwd == project_dir:
                return True

    return False


def _check_cwd_proc(pids: list[int], project_dir: str) -> bool | None:
    """Use /proc to check if any pid has cwd matching project_dir (Linux)."""
    checked_any = False
    for pid in pids:
        try:
            cwd = os.path.realpath(f"/proc/{pid}/cwd")
            checked_any = True
            logging.debug("detect_active_claude_session: session cwd=%s", cwd)
            if cwd == project_dir:
                return True
        except (OSError, PermissionError):
            continue

    return False if checked_any else None


# --- Subprocess functions ---


def parent_issue_number(issue: dict) -> int | None:
    """Extract the parent issue number from a sub-issue body, if any."""
    body = issue.get("body", "") or ""
    match = re.search(r"Parent issue: #(\d+)", body)
    return int(match.group(1)) if match else None


def priority_rank(issue: dict) -> int:
    """Rank an issue by its priority label (p0 < p1 < p2 < unlabeled)."""
    priority_order = {"p0": 0, "p1": 1, "p2": 2}
    labels = {lbl["name"] for lbl in issue.get("labels", [])}
    for p, rank in priority_order.items():
        if p in labels:
            return rank
    return 99


def select_top_issue(issues: list[dict]) -> dict | None:
    """Pick the top issue, keeping sub-issues of one parent together."""
    if not issues:
        return None

    eligible = [i for i in issues if dependencies_met(i)]
    if not eligible:
        return None

    groups: dict[int, list[dict]] = {}
    standalone: list[dict] = []
    for issue in eligible:
        parent = parent_issue_number(issue)
        if parent is not None:
            groups.setdefault(parent, []).append(issue)
        else:
            standalone.append(issue)

    best_sub = None
    if groups:
        best_parent = max(groups, key=lambda p: (len(groups[p]), -p))
        best_sub = min(groups[best_parent], key=lambda i: i["number"])

    best_standalone = None
    if standalone:
        best_standalone = sorted(standalone, key=priority_rank)[0]

    if best_sub and best_standalone:
        if priority_rank(best_standalone) < priority_rank(best_sub):
            return best_standalone
        return best_sub

    return best_sub or best_standalone


def stop_if_failed(result: subprocess.CompletedProcess, what: str) -> None:
    """Stop the run with *what* and the error text if this `gh` or `git` command failed."""
    if result.returncode != 0:
        reason = clean_output(result.stderr or "").strip()[-1000:]
        raise SystemicError(f"{say(what)}: {reason or f'exit code {result.returncode}'}")


# Labels that keep a ready issue out of batch runs: it waits for a human, or an outside
# contributor is working on it.
PARKED_LABELS = frozenset({"needs-human", "needs-design", "external"})

# GitHub lists the newest issues first, so with a low limit the oldest ones are never seen.
QUEUE_LIMIT = 1000


def read_answer(result: subprocess.CompletedProcess, what: str, kind: type) -> list | dict:
    """Return the JSON that `gh` printed. Raises SystemicError if there is no *kind* in it."""
    try:
        answer = json.loads(result.stdout)
    except ValueError:
        answer = None
    if not isinstance(answer, kind):
        text = clean_output(result.stdout or "").strip()[:200]
        problem = say(f"{what}: GitHub's answer can't be read")
        raise SystemicError(f"{problem}: {text or 'it is empty'}")
    return answer


def get_top_ready_issue(exclude: frozenset[int] | set[int] = frozenset()) -> dict | None:
    """Pick the top ready issue, grouping sub-issues by parent.

    Skips issues with a label in PARKED_LABELS, and issue numbers in *exclude*.
    """
    result = subprocess.run(
        [
            "gh",
            "issue",
            "list",
            "--repo",
            cfg.repo,
            "--label",
            "ready",
            "--state",
            "open",
            "--json",
            "number,title,body,labels",
            "--limit",
            str(QUEUE_LIMIT),
        ],
        capture_output=True,
        text=True,
    )
    what = "The ready issues couldn't be read from GitHub"
    stop_if_failed(result, what)
    if cfg.forge == "gitlab":
        show_notes(result)
    candidates = [
        issue
        for issue in read_answer(result, what, list)
        if issue["number"] not in exclude
        and not PARKED_LABELS & {lbl["name"] for lbl in issue.get("labels", [])}
    ]
    return select_top_issue(candidates)


def get_issue_by_number(number: int) -> dict:
    """Fetch a specific issue by number, ignoring labels and story points."""
    result = subprocess.run(
        [
            "gh",
            "issue",
            "view",
            str(number),
            "--repo",
            cfg.repo,
            "--json",
            "number,title,body,labels",
        ],
        capture_output=True,
        text=True,
    )
    stop_if_failed(result, f"#{number}: could not fetch issue")
    return read_answer(result, f"#{number}: could not fetch issue", dict)


def dependencies_met(issue: dict, timeout: float | None = None) -> bool:
    """Check if all issues in Dependencies field are closed as completed.

    An issue closed as not planned (e.g. a parent triage decomposed) does not count.
    Uses the REST API because older gh releases reject ``--json stateReason`` (#564).
    """
    body = issue.get("body", "") or ""
    deps = parse_dependency_numbers(body)
    for dep_num in deps:
        result = subprocess.run(
            ["gh", "api", f"repos/{cfg.repo}/issues/{dep_num}"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            # A wrong number or a deleted issue is no reason to stop the run.
            if not re.search(r"HTTP 4(04|10)", result.stderr or ""):
                stop_if_failed(result, f"Dependency #{dep_num} couldn't be read from GitHub")
            logging.warning(
                say("Could not check dependency #%s (gh exit %s): %s; treating as unmet"),
                dep_num,
                result.returncode,
                (result.stderr or "").strip(),
            )
            return False
        data = read_answer(result, f"Dependency #{dep_num} couldn't be read from GitHub", dict)
        state = (data.get("state") or "").lower()
        reason = (data.get("state_reason") or "").lower()
        if state != "closed" or reason != "completed":
            if state == "closed" and cfg.forge == "gitlab":
                _warn_closed_by_hand(dep_num)
            return False
    return True


@functools.cache  # once in a run
def _warn_closed_by_hand(number: int) -> None:
    """GitLab's website doesn't say whether an issue was done, so say what is missing."""
    logging.warning(
        "Dependency #%s is closed, but not by a merge, so it doesn't count as done. If it is, take "
        "it out of the `Depends on:` line",
        number,
    )


# GitHub decides which PRs close the issue. Raw GraphQL because older gh releases have no
# --json field for this.
CLOSING_PRS_QUERY = """\
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    nameWithOwner
    issue(number: $number) {
      closedByPullRequestsReferences(first: 20, includeClosedPrs: false) {
        nodes {
          number
          url
          state
          isCrossRepository
          headRefName
          repository { nameWithOwner }
        }
      }
    }
  }
}"""


def is_own_pr(pr: dict, number: int, repo_name: str | None) -> bool:
    """True if *pr* is autoloop's own PR for issue *number* in the repo *repo_name*.

    Authors are not compared, since people run autoloop from their own account. A PR in
    another repo can close this issue too, so the PR's own repo is checked.
    """
    return (
        not pr["isCrossRepository"]
        and pr["headRefName"].startswith(f"autoloop/{number}-")
        and pr.get("repository", {}).get("nameWithOwner") == repo_name
    )


def fetch_blocking_prs(number: int, timeout: float | None = None) -> list[dict]:
    """Return the open PRs that close issue *number*, except autoloop's own.

    Raises OpenPRLookupError if the answer can't be read, or takes longer than *timeout* seconds.
    """
    owner, _, name = cfg.repo.partition("/")
    cmd = ["gh", "api", "graphql", "-f", f"query={CLOSING_PRS_QUERY}"]
    cmd += ["-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise OpenPRLookupError(f"no answer within {timeout} seconds") from exc
    except OSError as exc:
        raise OpenPRLookupError(say(f"could not run gh: {exc}")) from exc
    if result.returncode != 0:
        detail = " ".join(clean_output(result.stderr or "").split())
        raise OpenPRLookupError(say(f"gh exit {result.returncode}: ") + detail)
    try:
        reply = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise OpenPRLookupError(say(f"invalid JSON from gh: {exc}")) from exc
    if isinstance(reply, dict) and reply.get("errors"):
        raise OpenPRLookupError(f"GraphQL errors: {json.dumps(reply['errors'])}")

    try:
        repository = reply["data"]["repository"]
        # Taken from the reply because cfg.repo may differ in case or predate a rename.
        repo_name = repository.get("nameWithOwner")
        prs = repository["issue"]["closedByPullRequestsReferences"]["nodes"]
        return [
            pr
            for pr in prs
            if not is_own_pr(pr, number, repo_name) and pr.get("state", "OPEN") == "OPEN"
        ]
    except (AttributeError, KeyError, TypeError) as exc:
        raise OpenPRLookupError(say("no readable issue in GitHub's reply")) from exc


def open_pr_block_reason(number: int, timeout: float | None = None) -> str | None:
    """Say why open PRs keep issue *number* from being built, or None if nothing does.

    A failed lookup is a reason too: without an answer, someone may be fixing the issue.
    """
    try:
        prs = fetch_blocking_prs(number, timeout)
    except OpenPRLookupError as exc:
        return f"{say(LOOKUP_FAILED)} ({exc})"
    if not prs:
        return None
    mark = "!" if cfg.forge == "gitlab" else "#"
    named = ", ".join(f"{mark}{pr.get('number')} ({pr.get('url')})" for pr in prs)
    return say(f"already being fixed by open pull request {named}")


def targeted_issue_blocked(number: int) -> bool:
    """Check open PRs for `implement --issue N`, printing the reason if the run must stop.

    Raises SystemicError if GitHub can't say.
    """
    reason = open_pr_block_reason(number)
    if reason is None:
        return False
    message = f"#{number}: {reason}, aborting. Use --ignore-open-prs to build it anyway."
    if reason.startswith(say(LOOKUP_FAILED)):
        raise SystemicError(message)
    print(message)
    return True


def set_aside_earlier_build(branch: str, issue_number: int, repo_dir: Path | None = None) -> None:
    """Rename a leftover *branch* that has commits of its own, so a new build can't drop them.

    See `set_aside_build` for the name. Raises CalledProcessError or GitUnclearError if git fails.
    """
    if not get_branch_commit(branch, repo_dir):
        return
    if has_no_own_commits(branch, default_branch_ref(cfg), repo_dir):
        return
    name = set_aside_build(branch, repo_dir, cfg)
    print(f"  Kept the earlier build of #{issue_number} as {name}")


def make_room_for_build(
    wt_path: Path, branch: str, issue_number: int, repo_dir: Path, start: str
) -> None:
    """Save what is left in the worktree and on the branch that the next build will reset to *start*.

    Uncommitted edits are committed to *branch*, which is then renamed. If they can't be
    committed, the worktree is moved aside. Raises BlockedWorktreeError if neither works. The
    worktree is then as it was, apart from edits that may be in a commit now.
    """
    aside = None
    if wt_path.exists():
        check_not_locked(wt_path)
        try:
            is_failed_build = get_unfinished_issue(branch, repo_dir) is not None
        except GitUnclearError as exc:
            raise BlockedWorktreeError(str(exc)) from exc
        try:
            message = WIP_MESSAGE if is_failed_build else LEFTOVER_MESSAGE
            save_edits(wt_path, branch, message=message, reset_to=start)
        except UnsavedEditsError as exc:
            aside, number = move_worktree_aside(wt_path, repo_dir)
            print(f"  Moved the edits of an earlier build to {aside}: {exc}")
    try:
        set_aside_earlier_build(branch, issue_number, repo_dir)
        if aside and get_branch_commit(branch, repo_dir):
            # The new build needs the name, and this branch has no commits of its own.
            wait_for_git_lock(
                subprocess.run,
                ["git", "branch", "-m", branch, f"{branch}-unsaved-{number}"],
                cwd=repo_dir,
                check=True,
            )
    except (GitUnclearError, subprocess.CalledProcessError) as exc:
        reason = f"git can't rename its branch {branch}"
        if isinstance(exc, GitUnclearError):
            reason += f": {exc}"
        else:
            reason += ". A rebase may be in progress there"
        if aside:
            subprocess.run(["git", "worktree", "move", str(aside), str(wt_path)], cwd=repo_dir)
            if aside.exists():
                reason += f". The worktree is now in {aside}"
        raise BlockedWorktreeError(reason) from exc


def create_branch(issue: dict, repo_dir: Path | None = None) -> str:
    """Create feature branch from the latest default branch, cleaning up any stale branch first.

    It starts from the branch on the remote, so commits that only the local one has aren't in it.
    """
    branch = build_branch_name(issue)
    base = default_branch_name(cfg)
    subprocess.run(["git", "checkout", base], cwd=repo_dir, check=True)
    subprocess.run(["git", "fetch", "origin", base], cwd=repo_dir, check=True)
    set_aside_earlier_build(branch, issue["number"], repo_dir)
    subprocess.run(
        ["git", "push", "origin", "--delete", branch],
        cwd=repo_dir,
        capture_output=True,
    )
    # Without the second option, git overwrites ignored files that the remote's branch has.
    start = default_branch_ref(pin_default_branch(cfg, repo_dir))  # see `reset_worktree_branch`
    options = ["--no-track", "--no-overwrite-ignore", "-B", branch, start]
    subprocess.run(["git", "checkout", *options], cwd=repo_dir, check=True)
    mark_unfinished(branch, issue["number"], repo_dir)
    return branch


def create_worktree_branch(issue: dict, ctx: RepoContext) -> tuple[str, Path]:
    """Create the feature branch in a worktree, leaving the main checkout's branch untouched.

    Returns (branch, worktree_path). Raises BlockedWorktreeError if an old worktree is in the way.
    """
    branch = build_branch_name(issue)
    start = default_branch_ref(pin_default_branch(cfg, ctx.repo_dir))  # one commit for all steps
    make_room_for_build(ctx.worktree_dir / branch, branch, issue["number"], ctx.repo_dir, start)
    if not (ctx.worktree_dir / branch).exists():
        for folder, checked_out in list_worktrees(ctx):
            if checked_out == branch:  # git allows that in one folder only
                raise BlockedWorktreeError(
                    f"{branch} is checked out in {folder}. Run `git switch "
                    f"{default_branch_name(cfg)}` there"
                )
    subprocess.run(
        ["git", "push", "origin", "--delete", branch],
        cwd=ctx.repo_dir,
        capture_output=True,
    )
    wt_path = resolve_working_dir(cfg.implement_isolation, ctx, branch, start=start)
    mark_unfinished(branch, issue["number"], ctx.repo_dir)
    return branch, wt_path


NO_CONVENTIONS_NOTE = "(This repo has no CLAUDE.md.)"


def read_conventions(repo_dir: Path | None = None) -> str:
    """Return the repo's CLAUDE.md text, or a short note when the file is missing."""
    try:
        return ((repo_dir or Path()) / "CLAUDE.md").read_text()
    except FileNotFoundError:
        return NO_CONVENTIONS_NOTE


def build_implementation_prompt(issue: dict, repo_dir: Path | None = None) -> str:
    """Build the full prompt for the implementation agent."""
    base = repo_dir or Path()
    claude_md = read_conventions(base)

    from autoloop.triage_issues import fetch_issue_comments, format_comments_for_prompt

    comments = fetch_issue_comments(issue["number"], cfg)
    comments_text = format_comments_for_prompt(comments, max_chars=cfg.comment_truncation)
    full_context = (issue["body"] or "") + comments_text

    full_context, metric_targets = parse_and_strip_metric_targets(full_context)
    if metric_targets:
        logging.info(
            "Stripped %d metric target(s) from issue #%s: %s",
            len(metric_targets),
            issue["number"],
            metric_targets,
        )

    host, issues = ("gitlab.com", "-/issues") if cfg.forge == "gitlab" else ("github.com", "issues")
    issue_url = f"https://{host}/{cfg.repo}/{issues}/{issue['number']}"
    full_context = truncate_spec(full_context, cfg.spec_truncation, issue_url)
    context_block = build_context_block(issue["body"] or "", base)

    issue_type = detect_issue_type(issue.get("body", "") or "", issue.get("title", ""))
    skip_types = cfg.test_gate_skip_types if cfg.test_gate_skip_types else []

    prompt = (
        f"## Task\n\n"
        f"{say('Implement GitHub issue')} #{issue['number']}: {issue['title']}\n\n"
        f"## Issue Details\n\n{full_context}\n\n"
        f"{context_block}"
        f"## Project Conventions\n\n{claude_md}\n\n"
        f"## Implementation Checklist\n\n"
        f"1. Read the files listed in 'Files to Modify'\n"
        f"2. Implement the changes described in the issue\n"
    )

    step = 3
    if cfg.test_pattern and issue_type not in skip_types:
        prompt += f"{step}. Add or update tests matching the nearest existing test file\n"
        step += 1
    prompt += f"{step}. Run `{cfg.verify_cmd}` — all tests must pass\n"
    step += 1
    if cfg.lint_command:
        prompt += f"{step}. Run `{cfg.lint_command}` — must be clean\n"
        step += 1
    prompt += f"{step}. If README.md needs updating (new tools, commands), update it\n"
    step += 1
    commit_types = sorted({"fix", "feat", "refactor"} | set(skip_types))
    types_str = ", ".join(commit_types)
    prompt += (
        f"{step}. Stage and commit:\n"
        f"   `git add <specific files>`\n"
        f"   `git commit -m '<type>: <description> (#{issue['number']})'\n"
        f"   Types: {types_str}\n"
        f"   Keep first line under 70 chars\n\n"
        f"## Rules\n\n"
        f"- Follow existing code patterns in this repo\n"
        f"- Do not add features beyond what the issue asks for\n"
        f"- When verification fails, fix the implementation — do not delete, skip,"
        f" or loosen tests, and do not add broad exception handlers to force green\n"
        f"- When acceptance criteria are ambiguous, take the most conservative reading,"
        f" state the assumption in the {say('PR')} body,"
        f" and label needs-human if criteria conflict\n"
        f"- When code moves or a file is no longer needed, delete it with `git rm <path>`."
        f" Do not leave an empty file.\n"
    )
    if cfg.test_pattern or cfg.lint_command:
        skippable = " or ".join(
            part
            for part in (
                "tests" if cfg.test_pattern else "",
                "lint" if cfg.lint_command else "",
            )
            if part
        )
        prompt += f"- Do not skip {skippable}\n"
    if cfg.implement_isolation == "worktree":
        install = "` or `".join(install_commands(cfg.verify_cmd, cfg.lint_command))
        prompt += "- This folder has none of the files that git ignores. If packages are missing,"
        prompt += f" install them first{install and f' (`{install}`)'}\n"
    prompt += "- Do not run git push\n"

    return prompt


DESIGN_PROMPT = (
    "## Task\n\n"
    "Propose an implementation design for GitHub issue #{number}: {title}\n\n"
    "## Issue Details\n\n{body}\n\n"
    "## Project Conventions\n\n{conventions}\n\n"
    "## Instructions\n\n"
    "Write a concise implementation design proposal. Describe the approach, the\n"
    "functions or files to add or change, and the key edge cases to handle.\n"
    "Do not write the code — only the design. Do not modify any files.\n"
)


DESIGN_COMMENT_MARKER = "Implementation Design:"


def design_issue(issue: dict, repo_dir: Path | None = None) -> str:
    """Generate an implementation design proposal for the issue via Claude."""
    claude_md = read_conventions(repo_dir)
    prompt = say(DESIGN_PROMPT).format(
        number=issue["number"],
        title=issue["title"],
        body=issue.get("body", "") or "",
        conventions=claude_md,
    )
    result = run_claude(prompt, cfg.impl_model, cfg.impl_timeout, repo_dir=repo_dir)
    if result.error:
        raise SystemicError(result.error)
    return result.text


def design_required(issue: dict, require_design: bool = False) -> bool:
    """Whether the issue must pass a design review before implementation."""
    if require_design:
        return True
    labels = {lbl["name"] for lbl in issue.get("labels", [])}
    return "design-required" in labels


def has_needs_design_label(issue: dict) -> bool:
    """Whether the issue still carries the 'needs-design' label."""
    labels = {lbl["name"] for lbl in issue.get("labels", [])}
    return "needs-design" in labels


def has_design_comment(number: int) -> bool:
    """Check the issue's comments for an existing Implementation Design."""
    result = subprocess.run(
        ["gh", "issue", "view", str(number), "--repo", cfg.repo, "--json", "comments"],
        capture_output=True,
        text=True,
    )
    stop_if_failed(result, f"The comments of #{number} couldn't be read from GitHub")
    data = json.loads(result.stdout)
    return any(DESIGN_COMMENT_MARKER in c.get("body", "") for c in data.get("comments", []))


def post_design(number: int, design: str):
    """Post the implementation design as a comment on the issue."""
    comment = f"**{DESIGN_COMMENT_MARKER}**\n\n{design}"
    subprocess.run(
        ["gh", "issue", "comment", str(number), "--repo", cfg.repo, "--body", publishable(comment)],
    )


def add_needs_design_label(number: int):
    """Add the 'needs-design' label to flag the issue for human review."""
    subprocess.run(
        ["gh", "issue", "edit", str(number), "--repo", cfg.repo, "--add-label", "needs-design"],
    )


def design_gate(issue: dict, require_design: bool = False, *, repo_dir: Path | None = None) -> bool:
    """Enforce the optional design review before implementation.

    Returns True if implementation should proceed, False if it should be
    skipped this run.
    """
    if not design_required(issue, require_design):
        return True

    number = issue["number"]
    if has_design_comment(number):
        if has_needs_design_label(issue):
            print(f"#{number}: design awaiting human approval, skipping.")
            return False
        return True

    print(f"#{number}: no design found, generating implementation design.")
    design = design_issue(issue, repo_dir=repo_dir)
    if design:
        post_design(number, design)
    add_needs_design_label(number)
    print(f"#{number}: design generated and needs-design added, skipping implementation.")
    return False


def build_timeout_comment(attempt: int, timeout_seconds: int) -> str:
    """Build an actionable guidance comment for implementation timeout."""
    return (
        f"**AutoLoop Attempt {attempt} failed: implementation timeout ({timeout_seconds}s)**\n\n"
        f"Possible fixes:\n"
        f"- Increase timeout: set `impl_timeout = {timeout_seconds * 2}` in autoloop.toml\n"
        f"- Or set env var: `AUTOLOOP_TIMEOUT={timeout_seconds * 2}`\n"
        f"- Decompose the issue into smaller sub-issues (target ≤ 2 story points)\n"
        f"- Add implementation hints to the issue body to reduce exploration time"
    )


def post_timeout_failure(number: int, attempt: int, timeout_seconds: int):
    """Post timeout failure with actionable guidance as a comment on the issue."""
    comment = build_timeout_comment(attempt, timeout_seconds)
    subprocess.run(
        ["gh", "issue", "comment", str(number), "--repo", cfg.repo, "--body", publishable(comment)],
    )


def post_attempt_failure(number: int, attempt: int, errors: str):
    """Post verification failure as a comment on the issue."""
    end = publishable(errors)[-MAX_FAILURE_CHARS:]
    comment = f"**AutoLoop Attempt {attempt} failed:**\n\n{code_block(end)}"
    subprocess.run(
        ["gh", "issue", "comment", str(number), "--repo", cfg.repo, "--body", publishable(comment)],
    )


def implement(
    issue: dict, previous_errors: str | None = None, *, repo_dir: Path | None = None
) -> ClaudeResult:
    """Run Claude to implement the issue. Optionally includes prior failure context."""
    prompt = build_implementation_prompt(issue, repo_dir=repo_dir)
    if previous_errors:
        prompt += (
            f"\n\n## Previous Attempt Failed\n\n"
            f"The last implementation attempt failed verification with these errors:\n"
            f"{code_block(previous_errors[-2000:])}\n\n"
            f"Fix these specific issues. Do not start from scratch"
            f" — build on what's already there.\n"
        )
    return run_claude(prompt, cfg.impl_model, cfg.impl_timeout, repo_dir=repo_dir)


def is_branch_empty(branch: str, repo_dir: Path | None = None) -> bool:
    """Return True if the branch has zero commits ahead of the default branch on origin."""
    result = subprocess.run(
        ["git", "rev-list", "--count", f"{default_branch_ref(cfg)}..{branch}"],
        capture_output=True,
        text=True,
        cwd=repo_dir,
    )
    count = result.stdout.strip() if result.returncode == 0 else ""
    return count == "0" or count == ""


@dataclass(frozen=True)
class MutationReport:
    """Outcome of the changed-lines mutation stage.

    `skipped_files` lists changed files the mutator could not handle, such as non-Python
    files. They never count toward the kill rate. `test_output` and `hint` are those of
    `result`, cleaned and shortened so that they can be published.
    """

    result: MutationResult
    skipped_files: list[str] = field(default_factory=list)
    test_output: str = ""
    hint: str = ""


# The log gets the end of the unmutated tests' output as it is, a comment a shorter, cleaned one.
LOG_OUTPUT_LINES = 40
COMMENT_OUTPUT_CHARS = 1500
# post_attempt_failure cuts the start of a longer text.
MAX_FAILURE_CHARS = 2000


class MutationGateError(RuntimeError):
    """`mutation.threshold` is not zero, and the kill rate is below it or was not scored."""

    def __init__(self, report: MutationReport, threshold: int):
        result = report.result
        unscored = f"mutation.threshold is {threshold}%, but the mutants were not scored."
        if result.not_scored and result.timed_out:
            # The reason goes last: the issue comment keeps only the end of a long message.
            lines = [unscored]
            lines += [f"- timed out: {describe_mutant(m)}" for m in result.timed_out]
            lines.append(f"Reason: {result.not_scored}")
        elif result.not_scored:
            # The unmutated tests didn't pass. The reason goes first, so the rest is cut to fit.
            lines = [unscored, f"Reason: {result.not_scored}"]
            if result.advice:
                lines.append(result.advice)
            if report.test_output:
                lines += ["", "End of the test output:", ""]
            details = "\n\n".join(filter(None, [report.test_output, report.hint]))
            # 200 is for what the caller puts around this message.
            room = MAX_FAILURE_CHARS - 200 - len("\n".join(lines))
            lines.append(details[-room:])
        else:
            lines = [
                f"mutation kill rate {result.kill_rate:.0%} is below mutation.threshold "
                f"{threshold}% ({result.survived} surviving mutant(s)):"
            ]
            lines += [f"- {describe_survivor(s)}" for s in result.survivors]
        super().__init__("\n".join(lines))
        self.report = report


def describe_survivor(survivor: Survivor) -> str:
    """Name a surviving mutant by file, function and mutation."""
    return f"`{survivor.file}` in `{survivor.function}`: {survivor.mutation}"


def describe_mutant(mutant: Mutant) -> str:
    """Name a mutant by file, line, function and mutation."""
    return f"`{mutant.file}:{mutant.line}` in `{mutant.function}`: {mutant.description}"


def summarize_mutation_result(result: MutationResult) -> str:
    """Give the mutant counts, and the kill rate if any mutant was scored."""
    tested = result.killed + result.survived
    others = f"{result.survived} survived, {len(result.timed_out)} timed out"
    if result.not_scored:
        return f"not scored ({result.killed} killed, {others}): {result.not_scored}"
    if not tested:
        return f"no mutant was scored ({result.killed} killed, {others})"
    return f"{result.killed}/{tested} mutants killed ({result.kill_rate:.0%}), {others}"


def print_unmutated_output(output: str, hint: str) -> None:
    """Print the end of what the unmutated tests printed, and how to repeat the run."""
    if output:
        log_lines = output.splitlines()[-LOG_OUTPUT_LINES:]
        print("  End of the output of the unmutated tests:\n" + "\n".join(log_lines))
    if hint:
        print(f"  {hint}")


def _changed_test_modules(branch: str, repo_dir: Path | None) -> list[str]:
    """Return the test files that *branch* adds, changes or renames, by their names on it.

    Leaves out other files that match `test_pattern`, such as test data and `conftest.py`.
    """
    files = _changed_test_files(f"{default_branch_ref(cfg)}...{branch}", repo_dir)
    return [
        new
        for _, new in files or []
        if fnmatch.fnmatch(new, cfg.test_pattern) and is_collected_file(new)
    ]


def run_changed_lines_stage(branch: str, repo_dir: Path | None = None) -> MutationReport:
    """Mutate the lines changed on `branch`, run the tests on each mutant, print the outcome."""
    base = repo_dir or Path()
    diff = collect_diff(branch, repo_dir, cfg)
    mutants, skipped_files = generate_mutants(diff, base, cfg.test_pattern)
    changed_tests = _changed_test_modules(branch, repo_dir) if cfg.mutation_targeted_cmd else []
    result = run_mutants(mutants, base, cfg, changed_tests)
    print(f"  Changed-lines mutation: {summarize_mutation_result(result)}")
    for mutant in result.timed_out:
        print(f"  Mutant timed out: {describe_mutant(mutant)}")
    print_unmutated_output(result.test_output or result.flaky_output, result.hint)
    if result.flaky_tests:
        print("  These tests failed once and then passed. They are probably flaky:")
        print(describe_flaky_tests(result.flaky_tests))
    return MutationReport(
        result,
        skipped_files,
        test_output=clean_output(result.test_output, base)[-COMMENT_OUTPUT_CHARS:],
        hint=clean_output(result.hint, base),
    )


def note_flaky_tests(report: MutationReport | None, known: list[str]) -> None:
    """Add the flaky tests in *report* to *known*, which holds those of all attempts."""
    if report is not None:
        known.extend(name for name in report.result.flaky_tests if name not in known)


def build_mutation_review_section(report: MutationReport | None) -> str:
    """Format the outcome of the changed-lines stage for the PR review comment.

    Returns "" when the stage did not run or has nothing to report: no survivors, timed-out
    mutants, skipped files or warning, and no reason for not being scored.
    """
    if report is None:
        return ""
    result = report.result
    if not (
        result.survivors
        or result.timed_out
        or result.not_scored
        or result.warning
        or report.skipped_files
    ):
        return ""
    lines = [f"**Changed-lines mutation:** {summarize_mutation_result(result)}"]
    if result.advice:
        lines += ["", result.advice]
    if report.test_output:
        lines += ["", "End of the test output:", "", code_block(report.test_output)]
    if report.hint:
        explanation, _, command = report.hint.partition("\n")
        lines += ["", explanation, "", code_block(command)]
    if result.warning:
        lines += ["", f"Warning: {result.warning}"]
    if result.survivors:
        lines += ["", "Surviving mutants:"]
        lines += [f"- {describe_survivor(s)}" for s in result.survivors]
    if result.timed_out:
        lines += ["", "Timed-out mutants (neither killed nor survived):"]
        lines += [f"- {describe_mutant(m)}" for m in result.timed_out]
    if report.skipped_files:
        lines += ["", "Skipped files (not mutated):"]
        lines += [f"- `{f}`" for f in report.skipped_files]
    return "\n".join(lines)


def build_mutation_fix_section(report: MutationReport | None, auto_fix: bool) -> str:
    """Build the auto-fix prompt section asking for a test that kills each survivor.

    Returns "" when auto-fix is off or there are no survivors.
    """
    if not auto_fix or report is None or not report.result.survivors:
        return ""
    items = "\n".join(
        f"- Add a test that kills this mutant: {describe_survivor(s)}"
        for s in report.result.survivors
    )
    return (
        "\n\n## Surviving Mutants\n\n"
        "The tests still pass with these mutations applied to your changed lines. "
        "For each one, add a test that fails when the mutation is applied:\n"
        f"{items}\n"
    )


def _index_file(repo_dir: Path) -> Path:
    """Return git's index of the worktree at *repo_dir*."""
    result = subprocess.run(
        ["git", "rev-parse", "--git-path", "index"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    return repo_dir / (result.stdout.strip() or ".git/index")


def _read_state(path: Path) -> tuple[int, bytes] | None:
    """Return the mode and content of a file or symlink, or None if there is none."""
    try:
        mode = path.lstat().st_mode
        content = os.fsencode(os.readlink(path)) if stat.S_ISLNK(mode) else path.read_bytes()
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return None
    return mode, content


def _is_folder(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _restore_states(states: dict[Path, tuple[int, bytes] | None]) -> None:
    """Undo what was done to these paths since `_read_state` returned their states."""
    # First remove what wasn't there: a file can be in the way of a folder, or the other way round.
    for path, state in states.items():
        if state is None and _read_state(path) is not None:
            path.unlink()
    for path, state in states.items():
        if state is not None and _read_state(path) != state:
            _write_state(path, *state)


def _write_state(path: Path, mode: int, content: bytes) -> None:
    if _is_folder(path):
        # The gate made it, and what it held is removed again. Never delete anything else.
        for folder, _, _ in os.walk(path, topdown=False):
            with contextlib.suppress(OSError):
                os.rmdir(folder)
        if path.exists():
            logging.warning("Can't put %s back: there is a folder with files", path)
            return
    path.unlink(missing_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    if stat.S_ISLNK(mode):
        path.symlink_to(os.fsdecode(content))
    else:
        path.write_bytes(content)
        path.chmod(stat.S_IMODE(mode))


def _not_committed_in_the_way(base: Path, paths: list[str], branch: str) -> list[str]:
    """Return what taking *paths* away would delete, although it isn't in one of them.

    That is a folder in the place of a file, or a file or symlink in the place of a folder, that
    isn't committed. Git deletes them without a word.
    """

    def is_submodule(name: str) -> bool:
        cmd = ["git", "ls-tree", branch, "--", name]
        result = subprocess.run(cmd, cwd=base, capture_output=True, text=True, check=True)
        return result.stdout.startswith("160000 ")

    known, found = set(paths), []
    for name in paths:
        if _is_folder(base / name) and not is_submodule(name):
            inside = [
                os.path.relpath(os.path.join(root, file), base)
                for root, _, files in os.walk(base / name)
                for file in files
            ]
            found += [file for file in inside if file not in known]
        for parent in Path(name).parents:
            path = base / parent
            if os.path.lexists(path) and not _is_folder(path) and str(parent) not in known:
                found.append(str(parent))
    return list(dict.fromkeys(found))


@contextmanager
def mutation_turn(issue_type: str) -> Iterator[None]:
    """Wait until no other build on this machine runs its mutation check.

    The check can use all processor cores, and mutants that only time out for that reason count as
    not tested. The turn ends with this process, also after `kill -9`.
    """
    if not cfg.test_pattern or issue_type in (cfg.test_gate_skip_types or []):
        yield  # there is no check
        return
    with contextlib.ExitStack() as stack:
        try:
            folder = Path.home() / ".autoloop"
            folder.mkdir(exist_ok=True)
            lock = stack.enter_context(open(folder / "mutation-check.lock", "w"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("  Waiting for the mutation check of another build to end...")
                fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError as exc:  # such as a read-only folder, or a network file system
            print(f"  Can't make sure that no other mutation check is running, going on: {exc}")
        yield


def mutation_gate(
    branch: str, issue_type: str, repo_dir: Path | None = None
) -> MutationReport | None:
    """Verify tests actually exercise the implementation by reverting source files.

    Raises RuntimeError if tests still pass after reverting source-only changes.
    When `mutation.mode = "changed-lines"`, then mutates the changed lines and returns
    the report, raising MutationGateError if `mutation.threshold` is not zero and the kill
    rate is below it or was not scored. Returns None when the changed-lines stage does not run.
    """
    skip_types = cfg.test_gate_skip_types if cfg.test_gate_skip_types else []
    if issue_type in skip_types:
        return

    if not cfg.test_pattern:
        return

    diff_result = subprocess.run(
        ["git", "diff", "--name-status", f"{default_branch_ref(cfg)}...{branch}"],
        capture_output=True,
        text=True,
        cwd=repo_dir,
    )
    changed_files: list[tuple[str, str]] = []
    for line in diff_result.stdout.strip().split("\n"):
        if not line:
            continue
        parts = line.split("\t", 1)
        if len(parts) == 2:
            changed_files.append((parts[0], parts[1]))

    source_files = [
        (status, f) for status, f in changed_files if not fnmatch.fnmatch(f, cfg.test_pattern)
    ]
    if not source_files:
        return

    modified = [f for status, f in source_files if status != "A"]
    added = [f for status, f in source_files if status == "A"]
    all_paths = [f for _, f in source_files]
    base = repo_dir or Path()
    if found := _not_committed_in_the_way(base, all_paths, branch):
        raise RuntimeError(
            f"{describe_names(found)} is in the place of a committed file or folder, but isn't "
            "committed itself. Commit it or remove it"
        )
    # The agent can have edits in these files, or in the index, that it didn't commit.
    before = {
        path: _read_state(path) for path in [_index_file(base), *(base / f for f in all_paths)]
    }

    try:
        # Before the old versions come back: a new file can be in the way of an old folder.
        for f in added:
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                os.remove(base / f)
        if modified:
            merge_base = subprocess.run(
                ["git", "merge-base", default_branch_ref(cfg), branch],
                capture_output=True,
                text=True,
                cwd=repo_dir,
                check=True,
            ).stdout.strip()
            run_command(
                ["git", "checkout", merge_base, "--"] + modified,
                own_session=False,
                cwd=repo_dir,
                check=True,
            )
        result = run_shell(
            cfg.verify_cmd,
            capture_output=True,
            text=True,
            cwd=repo_dir,
            timeout=cfg.test_timeout,
        )
        if result.returncode == 0:
            raise RuntimeError("tests pass without the implementation")
    finally:
        run_command(
            ["git", "checkout", branch, "--"] + all_paths,
            own_session=False,
            cwd=repo_dir,
        )
        _restore_states(before)

    if cfg.mutation_mode != "changed-lines":
        return None
    report = run_changed_lines_stage(branch, repo_dir)
    if not report.result.passed:
        raise MutationGateError(report, cfg.mutation_threshold)
    return report


# --- Default branch check: do its tests pass under the mutation settings? ---


def needs_default_branch_check() -> bool:
    """True if tests that fail on the default branch would fail builds at the mutation check."""
    return bool(
        cfg.mutation_mode == "changed-lines"
        and cfg.mutation_threshold > 0
        # Without these, no build gets as far as running the unmutated tests.
        and cfg.test_pattern
        and cfg.mutation_max_mutants > 0
    )


def _is_protected(issue: dict) -> bool:
    """True if the issue names a file in `protected_paths`, so that it is never built."""
    from autoloop.config import touches_protected_path
    from autoloop.create_issue import extract_files_from_spec

    return touches_protected_path(
        extract_files_from_spec(issue.get("body") or ""), cfg.protected_paths
    )


def has_issue_to_build(number: int | None = None) -> bool:
    """True if this run would build issue *number*, or any issue if None. Changes nothing.

    A batch run also builds blocked issues whose dependencies are met, after unblocking them.
    """
    if number is not None:
        issue = get_issue_by_number(number)
        return not _is_protected(issue) and dependencies_met(issue)

    def is_buildable(issue: dict) -> bool:
        return not _is_protected(issue) and open_pr_block_reason(issue["number"]) is None

    skipped: set[int] = set()
    while issue := get_top_ready_issue(exclude=skipped):
        if is_buildable(issue):
            return True
        skipped.add(issue["number"])
    return any(
        is_buildable(issue)
        for issue in find_unblocked_issues()
        if not PARKED_LABELS & {lbl["name"] for lbl in issue.get("labels", [])}
    )


def _default_branch_pass(commit: str) -> dict:
    """Return what is remembered when the tests pass on *commit*."""
    return {
        "commit": commit,
        "command": mutation_test_command(cfg),
        "timeout": new_folder_timeout(cfg)[0],
        "memory_limit": cfg.mutation_memory_limit,
        "isolation": cfg.implement_isolation,
    }


def _default_branch_pass_file(ctx: RepoContext) -> Path:
    return ctx.data_dir / "default_branch_check.json"


def has_default_branch_passed(commit: str, ctx: RepoContext) -> bool:
    """True if the check passed for *commit* with the command and settings of now."""
    try:
        text = _default_branch_pass_file(ctx).read_text(encoding="utf-8")
        return json.loads(text) == _default_branch_pass(commit)
    except (OSError, ValueError):
        return False


def _remember_default_branch_pass(commit: str, ctx: RepoContext) -> None:
    try:
        ctx.data_dir.mkdir(parents=True, exist_ok=True)
        text = json.dumps(_default_branch_pass(commit))
        _default_branch_pass_file(ctx).write_text(text, encoding="utf-8")
    except OSError as exc:
        logging.warning("Could not save that the default branch passes its tests: %s", exc)


def _update_default_branch(ctx: RepoContext) -> str | None:
    """Get the latest default branch, as a build does. Returns its commit, or None if unknown.

    With worktree isolation, the main checkout stays as it is.
    """
    if cfg.implement_isolation == "worktree":
        subprocess.run(
            ["git", "fetch", "origin", default_branch_name(cfg)],
            cwd=ctx.repo_dir,
            capture_output=True,
        )
        return _get_commit_sha(default_branch_ref(cfg), ctx.repo_dir)
    ensure_clean_main(ctx.repo_dir)
    commit = _get_commit_sha("HEAD", ctx.repo_dir)
    # They differ if git could not switch to the default branch.
    is_default = commit == _get_commit_sha(default_branch_name(cfg), ctx.repo_dir)
    return commit if is_default else None


@contextmanager
def _default_branch_folder(commit: str, ctx: RepoContext) -> Iterator[Path]:
    """Yield a folder like the one of a build, with *commit* checked out.

    With worktree isolation this is a temporary worktree, otherwise the main checkout.
    """
    if cfg.implement_isolation != "worktree":
        try:
            yield ctx.repo_dir
        finally:
            # Otherwise the build would take them for a person's edits.
            try:
                base = default_branch_name(cfg)
                if stash := stash_edits(ctx.repo_dir, base, CHECK_MESSAGE):
                    print(f"  The tests changed files on {base}. The changes are in {stash}")
            except UnsavedEditsError as exc:
                logging.warning("What the tests changed stays in %s: %s", ctx.repo_dir, exc)
        return
    # Clones of one repo share worktree_dir. The lock allows one run per clone, so a folder
    # with this name is left over from a run that was killed.
    path = ctx.worktree_dir.resolve() / f"default-branch-check-{checkout_id(ctx.repo_dir)}"
    remove_temporary_worktree(ctx.repo_dir, path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "worktree", "add", "--quiet", "--detach", str(path), commit],
            cwd=ctx.repo_dir,
            check=True,
        )
        yield path
    finally:
        remove_temporary_worktree(ctx.repo_dir, path)


def check_default_branch(ctx: RepoContext) -> None:
    """Run the tests on the latest default branch as the mutation check does before the mutants.

    A problem only gives a warning, because it doesn't prove that builds will fail: a new
    worktree may lack something that the agent sets up, or the project may have no tests yet.
    A pass is remembered.
    """
    try:
        commit = _update_default_branch(ctx)
    except UnsavedEditsError as exc:
        print(f"Stopped before the first build: {exc}")
        raise SystemExit(1) from exc
    if commit is None:
        print("Warning: could not check the default branch: git can't find or check it out.")
        return
    name = f"{default_branch_name(cfg)} ({commit[:7]})"
    if has_default_branch_passed(commit, ctx):
        return
    print(f"Running the tests on {name} under the mutation settings...")
    try:
        with _default_branch_folder(commit, ctx) as folder:
            run = check_unmutated_tests(folder, cfg)
            if run.failed:
                print("  They fail. Running them once more, in case a test is flaky...")
                run = check_unmutated_tests(folder, cfg)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Warning: could not check the default branch: {exc}")
        return
    print_unmutated_output(run.output, run.hint)
    if run.failed:
        print(
            f"Warning: the tests fail on {name}, before any change. Builds may fail for the same "
            "reason. Going on, because the agent may set up what is missing, or fix the tests."
        )
        return
    if run.reason:
        print(f"Warning: could not check the default branch: {run.reason}.")
        return
    print("  They pass.")
    _remember_default_branch_pass(commit, ctx)


def describe_default_branch_pass(
    branch: str, repo_dir: Path | None, ctx: RepoContext | None
) -> str:
    """Say that the tests pass on the commit that *branch* starts from, or "" if not known."""
    if ctx is None or not needs_default_branch_check():
        return ""
    result = subprocess.run(
        ["git", "merge-base", default_branch_ref(cfg), branch],
        capture_output=True,
        text=True,
        cwd=repo_dir,
    )
    commit = (result.stdout or "").strip()
    if result.returncode != 0 or not has_default_branch_passed(commit, ctx):
        return ""
    return (
        f"The default branch passed the same tests (commit {commit[:7]}), "
        "so the cause is probably in the change."
    )


def scan_test_integrity_violations(diff_text: str, patterns: list[str]) -> list[str]:
    """Scan a unified diff of test files for patterns that weaken tests.

    Returns a list of human-readable violation descriptions.
    """
    violations = []
    for line in diff_text.splitlines():
        if line.startswith("-") and not line.startswith("---"):
            stripped = line[1:].strip()
            if stripped.startswith("def test_"):
                violations.append(f"Deleted test function: {stripped}")
            elif stripped.startswith("class Test"):
                violations.append(f"Deleted test class: {stripped}")
            elif stripped.startswith("assert ") or stripped.startswith("assert("):
                violations.append(f"Removed assertion: {stripped}")
        elif line.startswith("+") and not line.startswith("+++"):
            stripped = line[1:].strip()
            for pattern in patterns:
                if pattern in stripped:
                    violations.append(f"Added weakening marker: {stripped}")
                    break
            if re.match(r"except\s*:", stripped) or re.match(r"except\s+Exception\s*:", stripped):
                violations.append(f"Added bare exception handler: {stripped}")
    return violations


def _line_scan(path: str, diff_text: str, patterns: list[str], added_only: bool) -> list[Finding]:
    """Run the line-based scan on the diff of one file. *added_only* leaves out removed lines."""
    findings = []
    for violation in scan_test_integrity_violations(diff_text, patterns):
        reason, _, code = violation.partition(": ")
        if reason.startswith("Added") or not added_only:
            findings.append(Finding(path, "", reason, code))
    return findings


def _changed_test_files(diff_range: str, repo_dir: Path | None) -> list[tuple[str, str]] | None:
    """Return ``(old path, new path)`` of each changed test file, "" where there is none.

    ``conftest.py`` always counts, because it can change how every test runs. Returns None if
    git can't list the files.
    """
    listing = subprocess.run(
        ["git", "diff", "--name-status", "-M", "-z", diff_range],
        capture_output=True,
        text=True,
        cwd=repo_dir,
    )
    if listing.returncode != 0:
        return None

    def matches(path: str) -> bool:
        return fnmatch.fnmatch(path, cfg.test_pattern) or Path(path).name == "conftest.py"

    parts = iter(listing.stdout.rstrip("\0").split("\0"))
    files = []
    for status in parts:
        if not status:
            continue
        old = next(parts, "")
        new = next(parts, "") if status[0] in "RC" else old
        if status[0] in "AC" or (status[0] == "R" and not matches(old)):
            old = ""
        elif status[0] == "D":
            new = ""
        if (old and matches(old)) or (new and matches(new)):
            files.append((old, new))
    return files


def _compare_test_file(old: str, new: str, base: str, branch: str, cwd: Path | None):
    """Compare one changed test file between the merge base and the branch."""
    path = new or old
    report = IntegrityReport()
    diff = subprocess.run(
        ["git", "diff", "-M", base, branch, "--", *dict.fromkeys(p for p in (old, new) if p)],
        capture_output=True,
        text=True,
        errors="replace",
        cwd=cwd,
    )

    def scan(added_only: bool) -> list[Finding]:
        return _line_scan(path, diff.stdout, cfg.test_integrity_patterns, added_only)

    if diff.returncode != 0:
        report.violations.append(Finding(path, "", "git can't show the changes to this file"))
        return report
    python = [name.endswith(".py") for name in (old, new) if name]
    if not any(python):
        report.violations += scan(added_only=False)
        return report
    if not all(python):
        reason = "file renamed, so its tests may not run"
        report.violations.append(Finding(path, "", reason, old))
        return report

    sources = []
    for ref, name in ((base, old), (branch, new)):
        shown = subprocess.run(["git", "show", f"{ref}:{name}"], capture_output=True, cwd=cwd)
        if name and shown.returncode != 0:
            report.violations.append(Finding(path, "", "git can't show one version of this file"))
            report.violations += scan(added_only=False)
            return report
        sources.append(shown.stdout if name else b"")

    try:
        if old and not new:
            lost = tests_in(sources[0])
            report.violations += [Finding(path, n, "test deleted with its file") for n in lost]
            if not lost:
                report.changes.append(Finding(path, "", "file without tests deleted"))
        elif old or Path(path).name == "conftest.py":
            found = compare_test_files(sources[0], sources[1], path)
            report.violations += found.violations
            report.changes += found.changes
            if old and old != new:
                had_tests = bool(tests_in(sources[0]))
                still_run = fnmatch.fnmatch(new, cfg.test_pattern) and is_collected_file(new)
                if had_tests and not still_run:
                    reason = "file renamed, so its tests may not run"
                    report.violations.append(Finding(path, "", reason, old))
                else:
                    report.changes.append(Finding(path, "", "file renamed from", old))
        report.violations += scan(added_only=True)
    except (SyntaxError, ValueError, RecursionError):
        # Keep today's scan, and say so: the comparison can't vouch for this file.
        report = IntegrityReport(violations=scan(added_only=False))
        report.violations.append(
            Finding(path, "", "can't be parsed, so its tests can't be compared")
        )
    return report


def _changed_pytest_files(diff_range: str, repo_dir: Path | None) -> list[tuple[str, str]] | None:
    """Return ``(status, path)`` of each changed file that can hold pytest options.

    Returns None if git can't list the files.
    """
    listing = subprocess.run(
        ["git", "diff", "--name-status", "--no-renames", "-z", diff_range],
        capture_output=True,
        text=True,
        cwd=repo_dir,
    )
    if listing.returncode != 0:
        return None
    parts = listing.stdout.split("\0")
    changed = zip(parts[::2], parts[1::2], strict=False)
    return [(status, path) for status, path in changed if Path(path).name in PYTEST_FILES]


def _compare_pytest_files(
    files: list[tuple[str, str]], base: str, branch: str, cwd: Path | None
) -> list[Finding]:
    """Compare the pytest options in *files* between the merge base and the branch."""
    findings, versions = [], []
    for status, path in files:
        sources = []
        for ref, is_missing in ((base, status == "A"), (branch, status == "D")):
            shown = subprocess.run(["git", "show", f"{ref}:{path}"], capture_output=True, cwd=cwd)
            if shown.returncode != 0 and not is_missing:
                findings.append(Finding(path, "", "git can't show one version of this file"))
                break
            sources.append(None if is_missing else shown.stdout)
        else:
            versions.append((path, *sources))
    return findings + compare_pytest_options(versions)


def check_test_integrity(branch: str, repo_dir: Path | None = None) -> IntegrityReport:
    """Run the test-integrity guard on the test files and pytest options that *branch* changes.

    Python files are compared between the merge base and the branch. Other files, and ones
    that can't be parsed, get a line-based scan of their diff. *branch* can also be a commit.
    The report is empty if the guard is disabled or nothing was found.
    """
    report = IntegrityReport()
    if not cfg.test_integrity_guard or not cfg.test_pattern:
        return report

    base_ref = default_branch_ref(cfg)
    files = _changed_test_files(f"{base_ref}...{branch}", repo_dir)
    pytest_files = _changed_pytest_files(f"{base_ref}...{branch}", repo_dir)
    if files == [] and pytest_files == []:
        return report
    merge_base = subprocess.run(
        ["git", "merge-base", base_ref, branch], capture_output=True, text=True, cwd=repo_dir
    )
    base = merge_base.stdout.strip()
    if files is None or pytest_files is None or merge_base.returncode != 0 or not base:
        report.violations.append(Finding("tests", "", "git can't compare the branch with its base"))
        return report
    for old, new in files:
        found = _compare_test_file(old, new, base, branch, repo_dir)
        report.violations += found.violations
        report.changes += found.changes
    report.violations += _compare_pytest_files(pytest_files, base, branch, repo_dir)
    return report


def find_protected_changes(branch: str, repo_dir: Path | None = None) -> list[str]:
    """Return the files changed on *branch* (vs the default branch) that fall under ``cfg.protected_paths``."""
    from autoloop.config import touches_protected_path

    diff = subprocess.run(
        ["git", "diff", "--name-only", f"{default_branch_ref(cfg)}...{branch}"],
        capture_output=True,
        text=True,
        cwd=repo_dir,
    )
    changed_files = [f for f in diff.stdout.strip().split("\n") if f]
    return [f for f in changed_files if touches_protected_path([f], cfg.protected_paths)]


def build_protected_changes_comment(files: list[str]) -> str:
    """Build the PR comment listing protected files the implementation changed."""
    listing = "\n".join(f"- `{f}`" for f in files)
    return (
        f"**Protected paths changed:** this {say('PR')} modifies files under `protected_paths` "
        "that the issue did not name. A human must review these changes before merge; "
        f"auto-merge is skipped.\n\n{listing}"
    )


def _comment_on_pr(pr_number: int, body: str) -> None:
    subprocess.run(
        ["gh", "pr", "comment", str(pr_number), "--repo", cfg.repo, "--body", publishable(body)]
    )


def _add_needs_human(kind: str, number: int) -> None:
    """Label an issue or a PR (*kind* is "issue" or "pr")."""
    subprocess.run(
        ["gh", kind, "edit", str(number), "--repo", cfg.repo, "--add-label", "needs-human"]
    )


def report_integrity(
    report: IntegrityReport, issue_number: int, pr_number: int | None, intro: str = ""
) -> None:
    """Comment what the test guard found on the PR, and add `needs-human` for violations."""
    if pr_number is not None and (report.violations or report.changes):
        _comment_on_pr(pr_number, intro + build_integrity_comment(report))
    for change in report.changes:
        print(f"  Test guard, changed: {change}")
    if report.violations:
        logging.warning(
            "Test-integrity guard found %d violation(s) in #%s:\n%s",
            len(report.violations),
            issue_number,
            "\n".join(f"  - {v}" for v in report.violations),
        )
        _add_needs_human("issue", issue_number)
        if pr_number is not None:
            _add_needs_human("pr", pr_number)


def report_protected_changes(files: list[str], issue_number: int, pr_number: int | None) -> None:
    """Comment the changed protected files on the PR, and add `needs-human` to the issue."""
    if not files:
        return
    print(f"  Protected paths changed: {', '.join(files)}")
    _add_needs_human("issue", issue_number)
    if pr_number is not None:
        _comment_on_pr(pr_number, build_protected_changes_comment(files))


def _only_new(found: list[Finding], known: list[Finding]) -> list[Finding]:
    """Return what is in *found* more often than in *known*."""
    left = Counter(known)
    new = []
    for finding in found:
        if left[finding]:
            left[finding] -= 1
        else:
            new.append(finding)
    return new


def check_automatic_fix(
    commit: str | None,
    known: IntegrityReport,
    known_protected: list[str],
    *,
    branch: str,
    issue_number: int,
    pr_number: int,
    repo_dir: Path | None = None,
) -> None:
    """Run the test guard on *commit*, the head of a PR after an automatic fix.

    What isn't in *known* and *known_protected* yet is reported, and added to them. The commit may
    be missing in the local repo, and the default branch may be behind the one that was merged into
    the PR, so both are fetched. If that fails or the commit is None, that is a violation.
    """
    if commit:
        base = default_branch_name(cfg)
        fetch = [
            "git",
            "fetch",
            "--quiet",
            "origin",
            f"+refs/heads/{base}:refs/remotes/origin/{base}",
        ]
        if _get_commit_sha(commit, repo_dir) is None:
            fetch.append(f"refs/heads/{branch}")
        # If another build fetches right now, that is no reason to doubt the comparison.
        fetched = wait_for_git_lock(
            run_command, fetch, own_session=False, cwd=repo_dir, capture_output=True
        )
        found = check_test_integrity(commit, repo_dir)
        if fetched.returncode != 0:
            reason = "git can't fetch the newest commits, so the comparison may be wrong"
            found.violations.append(Finding("tests", "", reason))
        protected = find_protected_changes(commit, repo_dir)
    else:
        reason = "the commit after the automatic fix is unknown, so it can't be compared"
        found, protected = IntegrityReport([Finding("tests", "", reason)]), []

    new = IntegrityReport(
        _only_new(found.violations, known.violations), _only_new(found.changes, known.changes)
    )
    intro = "This is new after an automatic fix. Earlier findings are not repeated.\n\n"
    report_integrity(new, issue_number, pr_number, intro)
    known.violations += new.violations
    known.changes += new.changes

    new_protected = [f for f in protected if f not in known_protected]
    report_protected_changes(new_protected, issue_number, pr_number)
    known_protected += new_protected


def verify_implementation(
    branch: str, issue_body: str = "", title: str = "", repo_dir: Path | None = None
) -> tuple[bool, str]:
    """Verify the agent actually produced valid work."""
    cwd = repo_dir or Path()
    ahead = subprocess.run(
        ["git", "rev-list", "--count", f"{default_branch_ref(cfg)}..{branch}"],
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    try:
        tests = run_shell(
            cfg.verify_cmd,
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=cfg.test_timeout,
        )
    except subprocess.TimeoutExpired:
        return False, (
            f"Tests took too long: `{cfg.verify_cmd}` was stopped after {cfg.test_timeout} seconds."
            " If they need more time, raise test_timeout in autoloop.toml."
        )
    # npm and jest write errors to stderr. It goes first, because the end of stdout says the most.
    output = (tests.stderr or "") + (tests.stdout or "")
    if cfg.lint_command:
        lint = subprocess.run(
            cfg.lint_command,
            shell=True,
            capture_output=True,
            text=True,
            cwd=cwd,
        )
        lint_rc = lint.returncode
    else:
        lint_rc = 0
    diff = subprocess.run(
        ["git", "diff", "--name-only", f"{default_branch_ref(cfg)}...{branch}"],
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    changed = [f for f in diff.stdout.strip().split("\n") if f]

    errors = collect_verification_errors(
        ahead_count=ahead.stdout if ahead.returncode == 0 else "",
        test_rc=tests.returncode,
        test_out=clean_output(output, cwd),
        lint_rc=lint_rc,
        changed_files=changed,
        test_pattern=cfg.test_pattern,
        issue_type=detect_issue_type(issue_body, title),
        test_gate_skip_types=cfg.test_gate_skip_types,
    )
    if tests.returncode != 0 and cfg.implement_isolation == "worktree":
        if _MISSING_FILES.search(output):
            errors.append(MISSING_FILES_HINT.format(folder=cwd))
    if errors:
        return False, "\n".join(errors)
    return True, ""


REVIEW_PROMPT = """\
Review this implementation against the original issue.

{issue_section}
{pr_description_section}
Files changed in this PR ({file_count} files):
{changed_files}

IMPORTANT: Only report issues found in the files listed above.
Do not reference files not in this list.

Diff:
{diff}

Evaluate:
1. Does the implementation satisfy each acceptance criterion?
2. Are the tests meaningful (not just pass-through stubs)?
3. Does the code follow existing patterns in the codebase?
4. ONLY report issues you can directly point to in the diff above. \
Do not infer, assume, or speculate about files or changes not shown. \
If you are uncertain whether something is in the diff, do not report it.

Respond with JSON only:
{{
  "approved": true | false,
  "issues": ["issue 1", "issue 2"],
  "summary": "one line"
}}
"""


ISSUE_UNAVAILABLE_NOTE = "The acceptance criteria were not available for this review"


def format_issue_section(number: int, title: str, body: str) -> str:
    """Format the linked issue for the review prompt."""
    return f"Issue #{number}: {title}\n{body or ''}"


def format_missing_issue_section(reason: str) -> str:
    """Tell the reviewer that the linked issue could not be loaded, and why."""
    return (
        f"Linked issue: not available ({reason}).\n"
        f"{ISSUE_UNAVAILABLE_NOTE}. Do not treat the {say('PR')} description as the issue, "
        "and say in your summary that the acceptance criteria were not checked."
    )


def format_pr_description_section(body: str) -> str:
    """Format the PR description as its own labelled section of the review prompt."""
    heading = "PR description (written by the PR author; this is not the issue):"
    return f"\n{say(heading)}\n{body or '(empty)'}\n"


def truncate_review_diff(diff: str, limit: int) -> str:
    """Cut the diff to limit characters, noting the cut so the reviewer does not
    report code that was only truncated as missing."""
    if len(diff) <= limit:
        return diff
    return (
        f"{diff[:limit]}\n\n"
        f"[Diff truncated: showing the first {limit} of {len(diff)} characters. "
        "Do not report code as missing if it could be in the truncated part.]"
    )


def build_changed_files_manifest(file_list: list[str]) -> str:
    """Format a list of changed files as a bulleted manifest for the review prompt."""
    if not file_list:
        return "- (no files changed)"
    return "\n".join(f"- {f}" for f in file_list)


def _extract_review_json(text: str) -> dict | None:
    """Find the review verdict object in text and return it, or None.

    Tolerates a fenced block, code before the JSON, and prose before bare JSON by
    decoding from every `{`; the last object with an "approved" key wins.
    """
    decoder = json.JSONDecoder()
    found = None
    idx = text.find("{")
    while idx != -1:
        try:
            obj, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            end = idx + 1
        else:
            if isinstance(obj, dict) and "approved" in obj:
                found = obj
            else:
                end = idx + 1
        idx = text.find("{", end)
    return found


def parse_review_response(text: str) -> tuple[bool, str]:
    """Parse the review verdict JSON into an (approved, feedback) pair."""
    data = _extract_review_json(text)
    if data is None:
        excerpt = publishable(text)[:500]
        try:
            json.loads(text)
        except json.JSONDecodeError:
            return False, f"Review response was not valid JSON:\n{excerpt}"
        return False, f"Review response was malformed:\n{excerpt}"
    if data.get("approved"):
        return True, data.get("summary", "") or ""
    issues = data.get("issues") or []
    if isinstance(issues, list) and issues:
        feedback = "Review found issues:\n" + "\n".join(f"- {i}" for i in issues)
    else:
        feedback = data.get("summary") or "Review rejected the implementation."
    return False, feedback


def parse_review_findings(text: str) -> list:
    """Return the reviewer's "issues" list from the verdict JSON, or [] if there are none."""
    data = _extract_review_json(text)
    issues = data.get("issues") if data else None
    return list(issues) if isinstance(issues, list) else []


def review_implementation(
    issue: dict,
    branch: str,
    pr_number: int | None = None,
    repo_dir: Path | None = None,
    ctx: RepoContext | None = None,
) -> tuple[bool, str, ClaudeResult]:
    """Review the implementation for semantic quality via Claude.

    Returns (approved, feedback, result); result is the review call's ClaudeResult so the
    caller can count its cost and tokens.

    When pr_number is provided, uses `gh pr diff` for the canonical GitHub diff.
    Falls back to `git diff` for pre-PR reviews during implementation.
    Jev decisions are logged to ctx.data_dir; ctx is the main checkout's context, so
    pass it explicitly when repo_dir is a worktree.
    """
    if pr_number is not None:
        diff = subprocess.run(
            ["gh", "pr", "diff", str(pr_number), "--repo", cfg.repo],
            capture_output=True,
            text=True,
        ).stdout

        name_only = subprocess.run(
            ["gh", "pr", "diff", str(pr_number), "--repo", cfg.repo, "--name-only"],
            capture_output=True,
            text=True,
        ).stdout
    else:
        subprocess.run(
            ["git", "fetch", "origin", default_branch_name(cfg)],
            capture_output=True,
            cwd=repo_dir,
        )
        diff = subprocess.run(
            ["git", "diff", f"{default_branch_ref(cfg)}...{branch}"],
            capture_output=True,
            text=True,
            cwd=repo_dir,
        ).stdout

        name_only = subprocess.run(
            ["git", "diff", "--name-only", f"{default_branch_ref(cfg)}...{branch}"],
            capture_output=True,
            text=True,
            cwd=repo_dir,
        ).stdout
    changed_files = [f for f in name_only.strip().split("\n") if f]

    prompt = say(REVIEW_PROMPT).format(
        issue_section=format_issue_section(
            issue["number"], issue["title"], issue.get("body", "") or ""
        ),
        pr_description_section="",
        changed_files=build_changed_files_manifest(changed_files),
        file_count=len(changed_files),
        diff=truncate_review_diff(diff, cfg.diff_truncation),
    )
    result = run_claude(prompt, cfg.review_model, cfg.impl_timeout, repo_dir=repo_dir)
    if not result.success:
        approved, feedback = False, "Review call failed (timeout or non-zero exit)."
    else:
        approved, feedback = parse_review_response(result.text)

    if cfg.jev_mode == "shadow" and not result.error:
        from autoloop.jev import should_auto_merge
        from autoloop.jev_log import log_decision

        issue_text = f"Title: {issue.get('title', '')}\n\nBody:\n{issue.get('body') or ''}"
        jev_result = None
        jev_error = None
        t0 = time.monotonic()
        try:
            jev_result = should_auto_merge(
                issue_text,
                diff,
                api_key_env=cfg.jev_api_key_env,
                model=cfg.jev_model,
                timeout=cfg.jev_timeout_seconds,
                gate_low=cfg.jev_gate_low,
                gate_high=cfg.jev_gate_high,
                bands=cfg.jev_bands,
                mode=cfg.jev_mode,
            )
        except Exception as exc:
            jev_error = str(exc)
        latency = time.monotonic() - t0

        record = {
            "point": "auto-merge",
            "issue": issue["number"],
            "jev_call": jev_result if jev_error is None else {"error": jev_error},
            "incumbent_call": {"approved": approved, "feedback": feedback},
            "outcome": "incumbent",
            "ttft": round((jev_result or {}).get("latency", latency), 3),
            "cost": (jev_result or {}).get("cost", 0.0),
            "timestamp": datetime.now(UTC).isoformat(),
        }
        if pr_number is not None:
            record["pr"] = pr_number
        try:
            # Decisions belong to the main checkout's data dir, never one derived from repo_dir.
            log_ctx = ctx if ctx is not None else RepoContext(Path.cwd())
            log_decision(record, log_ctx, cfg)
        except Exception:
            logging.exception("Failed to log Jev auto-merge decision")

    return approved, feedback, result


def ensure_clean_main(repo_dir: Path | None = None):
    """Check out the latest default branch. A person's uncommitted edits go to the stash first."""
    base = default_branch_name(cfg)
    if stash := stash_edits(repo_dir or Path.cwd(), base):
        print(f"  The uncommitted edits in this checkout are in {stash}")
    run_command(["git", "checkout", base], own_session=False, cwd=repo_dir)
    subprocess.run(["git", "pull", "--ff-only", "origin", base], cwd=repo_dir)


@dataclass(frozen=True)
class KeptCode:
    """Where the code of a failed build is, on the machine that ran it."""

    commit: str = ""  # the last commit on the branch, or "" if the branch has none of its own
    edits: str = ""  # the commit with the edits that the agent hadn't committed, or ""
    only_edits: bool = False  # the agent had committed nothing itself
    folder: Path | None = None  # still has edits that couldn't be committed


@dataclass(frozen=True)
class OwnWork:
    """What only a person's checkout had before a build that runs there."""

    folder: Path
    files: set[str]  # not tracked by git, also ignored ones. A repo inside ends in a slash.
    commits: list[str]  # on the local default branch, but not on the remote's

    def find_in(self, branch: str) -> list[str]:
        """Return what the commits that a push of *branch* would publish have of it.

        A file counts by its name, also if a later commit removes it. The files of the commits
        count by name and content, because a cherry-pick or a squash gives a commit another ID.
        What the remote's default branch has now, such as after a squash merge, is public.
        """
        if not self.files and not self.commits:
            return []
        start = default_branch_ref(cfg)
        new = git_checked(self.folder, "rev-list", f"{start}..refs/heads/{branch}").split()
        names = {name.rstrip("/").casefold() for name in self.files}  # macOS ignores the case
        repos = tuple(name.casefold() for name in self.files if name.endswith("/"))
        unpushed = set(changed_entries(self.folder, self.commits))
        if unpushed:
            unpushed.difference_update(tree_entries(self.folder, start))
        found = {
            entry[0]
            for entry in changed_entries(self.folder, new)
            if entry in unpushed or (name := entry[0].casefold()) in names or name.startswith(repos)
        }
        return sorted(found) + [f"commit {c[:7]}" for c in self.commits if c in new]


def _unpushed_commits(folder: Path) -> list[str]:
    """Return the commits that only the local default branch has. There may be no such branch."""
    base = default_branch_name(cfg)
    if not get_branch_commit(base, folder):
        return []
    return git_checked(folder, "rev-list", f"{default_branch_ref(cfg)}..refs/heads/{base}").split()


def find_own_work(branch: str, work_dir: Path | None, own_work: OwnWork | None) -> list[str]:
    """Return what a push of *branch* would publish of a person's own work.

    *own_work* is None with worktree isolation. The person's files aren't there, but the branches
    are shared, so the agent can merge their commits, also those they made during the build. Only
    *work_dir* has the right branches: it can belong to another clone, which shares worktree_dir.
    """
    folder = work_dir or Path.cwd()
    return (own_work or OwnWork(folder, set(), _unpushed_commits(folder))).find_in(branch)


def note_own_work(folder: Path) -> OwnWork:
    """Note what is only in a person's checkout, and name the commits, which the build leaves out."""
    base, ref = default_branch_name(cfg), default_branch_ref(cfg)
    commits = _unpushed_commits(folder)
    if commits:
        print(f"  Commits on {base} that aren't on {ref}:\n{_describe_commits(folder, commits)}")
        print(f"  They stay on {base}. The build starts from {ref}, without them.")
    return OwnWork(folder, files_outside_git(folder), commits)


def _diagnose_empty_branch(work_dir: Path | None, earlier: Set[str] | None) -> str:
    """Say why the branch has no commits: nothing was done, or it wasn't committed."""
    try:
        if has_edits(work_dir or Path.cwd(), earlier):
            return NOTHING_COMMITTED_DIAGNOSTIC
    except UnsavedEditsError as exc:
        logging.warning("Can't tell whether the agent left edits: %s", exc)
    return EMPTY_BRANCH_DIAGNOSTIC


def _drop_failed_branch(branch: str, repo_dir: Path | None) -> str:
    """Delete a failed build's *branch*, unless it has or may have commits of its own.

    Returns the last commit of a branch that was kept, or "". A copy on the remote is deleted
    in any case: the build never got as far as pushing it.
    """
    kept = ""
    if has_no_own_commits(branch, default_branch_ref(cfg), repo_dir):
        wait_for_git_lock(subprocess.run, ["git", "branch", "-D", branch], cwd=repo_dir)
    else:
        try:
            kept = get_branch_commit(branch, repo_dir)
        except GitUnclearError as exc:
            logging.warning("Kept branch %s, but can't read it: %s", branch, exc)
    subprocess.run(
        ["git", "push", "origin", "--delete", branch],
        cwd=repo_dir,
        capture_output=True,
    )
    return kept


def _save_failed_build(
    work_dir: Path, branch: str, earlier: Set[str] | None = None
) -> tuple[KeptCode, bool]:
    """Commit the edits that the agent hadn't committed. Returns (what is kept, edits are safe)."""
    only_edits = has_no_own_commits(branch, default_branch_ref(cfg), work_dir)
    try:
        edits = save_edits(work_dir, branch, earlier)
    except UnsavedEditsError as exc:
        logging.warning("Uncommitted edits stay in %s: %s", work_dir, exc)
        return KeptCode(folder=work_dir), False
    return KeptCode(edits=edits, only_edits=only_edits and bool(edits)), True


def keep_leftovers(
    branch: str, issue_number: int, work_dir: Path | None, earlier: Set[str] | None
) -> None:
    """Save what a finished build left uncommitted, so that it isn't in the way of the next one.

    *earlier* is None in a worktree, and has a person's own untracked files in their checkout.
    """
    folder = work_dir or Path.cwd()
    try:
        name = save_leftovers(folder, branch, issue_number, earlier)
    except UnsavedEditsError as exc:
        logging.warning("What the build left uncommitted stays in %s: %s", folder, exc)
        return
    if name:
        print(f"  The build left changes that it didn't commit. They are on the branch {name}")


def leave_build_branch(branch: str, repo_dir: Path | None) -> None:
    """Check out the default branch in a person's checkout after a build, if nothing gets lost."""
    folder, base = repo_dir or Path.cwd(), default_branch_name(cfg)
    try:
        if name := keep_detached_commits(folder, branch):
            print(f"  Kept commits that were on no branch as {name}")
        check_can_switch(folder, base)
    except UnsavedEditsError as exc:
        print(f"  Didn't switch back to {base}: {exc}")
        return
    run_command(["git", "checkout", base], own_session=False, cwd=repo_dir)


def cleanup_branch(
    branch: str, repo_dir: Path | None = None, earlier: Set[str] = frozenset()
) -> KeptCode | None:
    """Leave a failed build's branch. Returns what was kept of its code, or None.

    *earlier* are the untracked files that were in the checkout before the build. They stay.
    """
    kept, _ = _save_failed_build(repo_dir or Path.cwd(), branch, earlier)
    leave_build_branch(branch, repo_dir)
    kept = replace(kept, commit=_drop_failed_branch(branch, repo_dir))
    return kept if kept.commit or kept.folder else None


def cleanup_worktree_branch(ctx: RepoContext, wt_path: Path, branch: str) -> KeptCode | None:
    """Remove a failed build's worktree. Returns what was kept of its code, or None.

    The worktree stays if it has edits that can't be committed.
    """
    kept, is_safe = KeptCode(), True
    if wt_path.exists():
        kept, is_safe = _save_failed_build(wt_path, branch)
    if is_safe:
        if not remove_worktree(wt_path, ctx) and unsaved_work(wt_path):
            kept = replace(kept, folder=wt_path)
    kept = replace(kept, commit=_drop_failed_branch(branch, ctx.repo_dir))
    return kept if kept.commit or kept.folder else None


def build_kept_branch_comment(number: int, branch: str, kept: KeptCode) -> str:
    """Build the issue comment that says where the code of a failed build is."""
    parts = []
    if kept.commit:
        if kept.only_edits:
            intro = "the agent hadn't committed anything. Its edits are in one commit"
        else:
            intro = "the agent had already committed changes"
        parts.append(
            f"{say('**The code of this build is kept.** There is no pull request')}, but {intro}:"
            f"\n\n- Branch: `{branch}`\n"
            f"- Commit: `{kept.commit}`"
        )
        if kept.edits:
            parts.append(
                f"The last commit, `{WIP_MESSAGE}`, holds edits that the agent hadn't committed. "
                "They are unfinished."
            )
    if kept.folder:
        folder = clean_output(str(kept.folder))
        parts.append(
            ("**Some edits are not in a commit.** " if kept.commit else "")
            + "The agent left edits that could not be committed. They are still in "
            f"`{folder}`, on the machine that ran the build. "
            + (
                "The next build of this issue moves that folder aside."
                if cfg.implement_isolation == "worktree"
                else "The next build puts edits to tracked files in the stash, or stops if it can't."
            )
        )
    if kept.commit:
        commands = [f"git log -p {default_branch_ref(cfg)}..{branch}"]
        if not kept.folder:
            # Otherwise the branch can still be checked out in that folder, and git refuses.
            commands.append(f"git worktree add ../autoloop-{number}-{kept.commit[:7]} {branch}")
        parts.append(
            "The branch is only on the machine that ran the build. Nothing was pushed. To look at "
            "the code, run this there, in the repo's folder:\n\n"
            "```bash\n" + "\n".join(commands) + "\n```"
        )
        parts.append(
            f"The next build of this issue starts again and renames the branch to "
            f"`{branch}-failed-{kept.commit[:7]}`. `autoloop prune` deletes it when the issue is "
            f"closed and its last commit is more than {KEEP_FAILED_DAYS} days old. The exception: "
            f"if a {say('pull request')} from this branch is open, or was merged without this "
            f"commit, or {say('GitHub')} can't be asked, the new name is "
            f"`{branch}-local-{kept.commit[:7]}` and the branch is never deleted."
        )
    return "\n\n".join(parts)


def post_kept_branch(number: int, branch: str, kept: KeptCode) -> None:
    """Say on the issue, and in the log, where the code of a failed build is."""
    if kept.commit:
        print(f"  Kept branch {branch} at {kept.commit}")
    if kept.folder:
        print(f"  Kept uncommitted edits in {kept.folder}")
    comment = build_kept_branch_comment(number, branch, kept)
    subprocess.run(
        ["gh", "issue", "comment", str(number), "--repo", cfg.repo, "--body", publishable(comment)],
    )


def report_blocked_worktree(number: int, wt_path: Path, reason: Exception) -> None:
    """Say why this issue can't be built, and leave it to a person. Other issues can go on."""
    if wt_path.exists():
        print(f"  #{number} can't be built: the worktree {wt_path} is still in use. {reason}")
        what = "worktree"
        folder = f"- Folder: `{clean_output(str(wt_path))}`, on the machine that runs the builds\n"
        advice = (
            "unlock it with `git worktree unlock` or remove it with `git worktree remove`, and take"
        )
    else:
        print(f"  #{number} can't be built: its old branch is in the way. {reason}")
        what, folder, advice = "branch", "", "free, rename or delete the branch, and take"
    subprocess.run(
        ["gh", "issue", "edit", str(number), "--repo", cfg.repo]
        + ["--remove-label", "in-progress", "--add-label", "ready", "--add-label", "needs-human"],
    )
    comment = (
        f"**This issue was not built.** The {what} of an earlier build is still there, and it "
        f"can't be reused without losing work.\n\n{folder}- Reason: {reason}\n\nSave what you "
        f"need, then {advice} the `needs-human` label off."
    )
    subprocess.run(
        ["gh", "issue", "comment", str(number), "--repo", cfg.repo, "--body", publishable(comment)],
    )


def remove_merged_worktree(ctx: RepoContext, wt_path: Path, branch: str) -> None:
    """Remove an auto-merged PR's worktree, then its local branch. The remote is left alone.

    Both stay if the worktree has unsaved work, or the branch a commit that the merged PR
    doesn't have. Failures only log a warning: the PR is already merged, and prune retries later.
    """
    from autoloop.prune import why_still_needed

    try:
        if reason := why_still_needed(wt_path, branch, ctx, cfg):
            logging.warning("Kept worktree %s after auto-merge: %s", wt_path, reason)
            return
        if not remove_worktree(wt_path, ctx):
            logging.warning("Could not remove worktree %s after auto-merge", wt_path)
            return
        if not delete_branch(branch, ctx):
            logging.warning("Could not delete local branch %s after auto-merge", branch)
    except (GitUnclearError, OSError, subprocess.SubprocessError) as exc:
        logging.warning("Post-merge cleanup of %s failed: %s", wt_path, exc)


def run_prune(ctx: RepoContext) -> None:
    """Prune stale worktrees and branches, printing the report. Failures only log a warning."""
    try:
        print(format_report(prune(ctx, cfg)))
    except Exception:
        logging.warning("Prune failed; continuing with implement", exc_info=True)


def create_pr(
    issue: dict,
    branch: str,
    attempts: int = 0,
    duration: float = 0,
    cost_usd: float = 0.0,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
    repo_dir: Path | None = None,
    permission_denials: list[str] | None = None,
    phases: dict[str, float] | None = None,
    flaky_tests: list[str] | None = None,
) -> int | None:
    """Create PR with conventional format. Returns its number, or None if `gh` didn't name it.

    Raises SystemicError if there is no PR, and UnclearPRError if GitHub can't say.
    """
    issue_type = detect_issue_type(issue.get("body", ""), issue.get("title", ""))
    clean_title = strip_type_prefix(issue["title"])[:60]
    title = f"{issue_type}: {clean_title} (#{issue['number']})"
    body = build_pr_body(
        issue,
        attempts=attempts,
        duration=duration,
        cost_usd=cost_usd,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_tokens=cache_creation_tokens,
        cache_read_tokens=cache_read_tokens,
        permission_denials=permission_denials,
        phases=phases,
        flaky_tests=flaky_tests,
    )
    result = subprocess.run(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            cfg.repo,
            "--title",
            publishable(title),
            "--body",
            publishable(body),
            "--head",
            branch,
            "--base",
            default_branch_name(cfg),
            *(["--assignee", cfg.pr_reviewer] if cfg.pr_reviewer else []),
        ],
        capture_output=True,
        text=True,
        cwd=repo_dir,
    )
    url = result.stdout
    if result.returncode != 0:
        no_login = r"\(HTTP 401\)|GitLab didn't renew the login"
        if cfg.forge == "gitlab" and re.search(no_login, result.stderr):  # so there is none
            stop_if_failed(result, "The pull request couldn't be created")
        # It also fails if GitHub opened the PR and only the answer got lost.
        try:
            url = _find_open_pr(cfg, branch, repo_dir)
        except RepoPRError as exc:
            problem = say(
                f"GitHub didn't say whether it opened a pull request for #{issue['number']}. The "
                f"branch {branch} stays there, and the issue stays in `in-review`. If there is no "
                "pull request, open one from the branch, or label the issue `ready` to build it "
                "again."
            )
            raise UnclearPRError(f"{problem} {clean_output(str(exc))}") from exc
        if not url:
            stop_if_failed(result, "The pull request couldn't be created")
    elif cfg.forge == "gitlab" and result.stderr:  # why it has no reviewer
        print(f"  {clean_output(result.stderr).strip()}")
    match = re.search(r"/(?:pull|merge_requests)/(\d+)", url)
    return int(match.group(1)) if match else None


def count_stopped_builds(number: int, ctx: RepoContext) -> int:
    """Count the latest builds of the issue that a failed call stopped, up to any other build.

    The retries of `autoloop run` don't count: they are about the same failure.
    """
    from autoloop.jev_log import load_run_history

    types = [
        run.get("type")
        for run in reversed(load_run_history(ctx))
        if run.get("issue") == number
        and run.get("type") in ("implement", STOPPED_RUN_TYPE)
        and not (run.get("retry") and run["type"] == STOPPED_RUN_TYPE)
    ]
    return (types + ["implement"]).index("implement")


BACK_TO_READY = ("--remove-label", "in-progress", "--add-label", "ready")


def _label_command(number: int, *options: str) -> list[str]:
    return ["gh", "issue", "edit", str(number), "--repo", cfg.repo, *options]


def change_labels(number: int, *options: str, **how) -> bool:
    """Change the issue's labels. If that fails, print the command for later.

    *how* is for `subprocess.run`. Returns whether it worked.
    """
    command = _label_command(number, *options)
    try:
        is_changed = subprocess.run(command, **how).returncode == 0
    except subprocess.TimeoutExpired:
        is_changed = False
    if not is_changed:
        what = f"The labels of #{number} couldn't be changed"
        print(say(f"  {what}. When GitHub can be reached, run:"))
        print(f"  {as_typed(command, cfg.forge)}")
    return is_changed


def label_unbuilt_issue(
    number: int, stopped: str, attempt: int, ctx: RepoContext, is_retry: bool = False
) -> None:
    """Label an issue that got no PR `ready` again, and `needs-human`.

    If a failed call *stopped* the build, a person is only needed after several of those in a row.
    """
    labels = list(BACK_TO_READY)
    if stopped and is_retry:
        change_labels(number, *labels)
        return
    stops = count_stopped_builds(number, ctx) + 1 if stopped else 0
    # Not at each one after the third: once a person took the label off, it gets three more tries.
    if stops % MAX_STOPPED_BUILDS == 0:
        labels += ["--add-label", "needs-human"]
        if stopped:
            reason = f"The last {stops} builds of this issue were stopped by a failed call."
            print(f"  {reason} Labeling needs-human.")
            post_attempt_failure(number, attempt, f"{reason} {stopped}")
    change_labels(number, *labels)


def settle_interrupted_build(
    number: int, branch: str, work_dir: Path | None, is_claimed: bool, has_pr: bool | None
) -> None:
    """Label the issue of a build that a signal ended, and say where the unfinished work is.

    *is_claimed*: this run labeled it `in-progress`, and nothing else since. *has_pr* is None if
    only GitHub knows whether it opened the pull request.
    """
    # In a session of its own, so that a second Ctrl-C can't stop the call.
    how = {"start_new_session": True}
    if is_claimed and has_pr is None:
        try:
            has_pr = bool(_find_open_pr(cfg, branch, work_dir, timeout=seconds_left(), **how))
        except RepoPRError:
            what = f"whether it opened a pull request for #{number}"
            print(say(f"  GitHub didn't say {what}, so the"))
            print("  issue stays `in-progress`. If there is none, run this to build it again:")
            print(f"  {back_to_ready_command(number)}")
            is_claimed = False
    if has_pr:
        clear_unfinished(branch, work_dir)
    if is_claimed:
        labels = ("--remove-label", "in-progress", "--add-label", "in-review")
        if change_labels(
            number, *(labels if has_pr else BACK_TO_READY), timeout=seconds_left(), **how
        ):
            print(f"  #{number} is `{'in-review' if has_pr else 'ready'}`.")
    if has_pr:
        what = f"The pull request of #{number} is open"
        print(say(f"  {what}. What comes after that wasn't finished."))
    else:
        print(f"  The unfinished work is on the branch {branch} in {work_dir or Path.cwd()}")
        print("  The next build of the issue doesn't delete it.")


def back_to_ready_command(number: int) -> str:
    return as_typed(_label_command(number, *BACK_TO_READY), cfg.forge)


def settle_killed_build(issue: dict, ctx: RepoContext) -> None:
    """Label the issue of a build that was killed, so that it couldn't do this itself."""
    number, branch = issue["number"], build_branch_name(issue)
    try:
        labels = {label["name"] for label in get_issue_by_number(number).get("labels", [])}
        if "in-progress" not in labels:
            return
        has_pr = bool(_find_open_pr(cfg, branch, ctx.repo_dir))
    except (SystemicError, RepoPRError) as exc:
        print(f"  {clean_output(str(exc))}")
        what = f"If #{number} is `in-progress` and has no pull request"
        print(say(f"  {what}, run this to build it again:"))
        print(f"  {back_to_ready_command(number)}")
        return
    if has_pr:
        clear_unfinished(branch, ctx.repo_dir)
        label_in_review(number)
    elif change_labels(number, *BACK_TO_READY):
        print(f"  #{number} is `ready`. The unfinished work is on the branch {branch}.")


def find_unblocked_issues() -> Iterator[dict]:
    """Yield the open issues labeled `blocked` whose dependencies are now met."""
    result = subprocess.run(
        [
            "gh",
            "issue",
            "list",
            "--repo",
            cfg.repo,
            "--label",
            "blocked",
            "--state",
            "open",
            "--json",
            "number,title,body,labels",
            "--limit",
            str(QUEUE_LIMIT),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return
    yield from filter(dependencies_met, json.loads(result.stdout))


def unblock_ready_issues():
    """Re-check blocked issues and restore ready label if deps are met."""
    for issue in find_unblocked_issues():
        subprocess.run(
            [
                "gh",
                "issue",
                "edit",
                str(issue["number"]),
                "--repo",
                cfg.repo,
                "--remove-label",
                "blocked",
                "--add-label",
                "ready",
            ],
        )
        print(f"  Unblocked #{issue['number']}: {issue['title']}")


def cleanup_merged_labels():
    """Remove in-review label from closed issues whose PR already merged."""
    result = subprocess.run(
        [
            "gh",
            "issue",
            "list",
            "--repo",
            cfg.repo,
            "--label",
            "in-review",
            "--state",
            "closed",
            "--json",
            "number",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return
    for issue in json.loads(result.stdout):
        subprocess.run(
            [
                "gh",
                "issue",
                "edit",
                str(issue["number"]),
                "--repo",
                cfg.repo,
                "--remove-label",
                "in-review",
            ],
        )


def post_in_progress_comment(number: int):
    """Comment on the issue noting the bot has started implementing it."""
    comment = say(
        "**AutoLoop:** The implementation bot has started working on "
        "this issue. It will open a PR when implementation is complete."
    )
    subprocess.run(
        ["gh", "issue", "comment", str(number), "--repo", cfg.repo, "--body", publishable(comment)],
    )


def label_in_review(number: int):
    """Move issue from in-progress to in-review."""
    change_labels(number, "--remove-label", "in-progress", "--add-label", "in-review")


# --- Auto-fix loop ---


def _get_last_review_comment(pr_number: int, repo: str) -> str:
    """Fetch the body of the most recent review-pr failure comment from a PR.

    Matches REVIEW_FAILURE_MARKER and skips Fix-PR comments, even ones that quote it.
    """
    result = subprocess.run(
        [
            "gh",
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo,
            "--json",
            "comments",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return ""
    try:
        data = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        return ""
    for comment in reversed(data.get("comments", [])):
        body = comment.get("body", "") or ""
        if REVIEW_FAILURE_MARKER in body and FIX_PR_COMMENT_PREFIX not in body:
            return body
    return ""


def parse_review_pr_findings(stdout: str) -> list:
    """Return the findings list from `autoloop review-pr --json` stdout, or [] if absent.

    review-pr prints progress before the JSON result, so the last JSON object line wins.
    """
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            findings = data.get("findings")
            return list(findings) if isinstance(findings, list) else []
    return []


def format_findings(findings: list) -> str:
    """Render review findings as a bulleted list, one finding per line."""
    return "\n".join(f"- {f}" for f in findings if str(f).strip())


def _get_pr_head_sha(pr_number: int, repo: str) -> str | None:
    """Return the PR head commit SHA, or None if it can't be determined."""
    result = subprocess.run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo, "--json", "headRefOid"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        sha = json.loads(result.stdout).get("headRefOid")
    except (json.JSONDecodeError, ValueError, AttributeError):
        return None
    return sha or None


def _get_commit_sha(ref: str, repo_dir: Path | None = None) -> str | None:
    """Return the commit SHA *ref* points to in the local repo, or None if it can't be resolved."""
    result = subprocess.run(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        cwd=repo_dir,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _run_autoloop(*args: str, repo_dir: Path | None) -> subprocess.CompletedProcess:
    """Run another autoloop command. If it ended with a SystemicError, this run ends with it too."""
    # It answers to Ctrl-C itself, and git may ask for a password in the terminal.
    command = ["autoloop", *args]
    result = run_command(command, own_session=False, capture_output=True, text=True, cwd=repo_dir)
    _, stopped, reason = (result.stderr or "").rpartition(RUN_STOPPED)
    if stopped and result.returncode != 0:
        raise SystemicError(reason.strip())
    return result


def _run_fix_pr(pr_number: int, findings: str, repo_dir: Path | None) -> None:
    """Run `autoloop fix-pr`, passing findings via a temp file that is always removed."""
    cmd = ["fix-pr", str(pr_number)]
    if not findings:
        _run_autoloop(*cmd, repo_dir=repo_dir)
        return
    fd, path = tempfile.mkstemp(prefix="autoloop-findings-", suffix=".md")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(findings)
        _run_autoloop(*cmd, "--findings-file", path, repo_dir=repo_dir)
    finally:
        Path(path).unlink(missing_ok=True)


def run_auto_fix_loop(
    pr_number: int, issue: dict, cfg: AutoLoopConfig, repo_dir: Path | None = None
) -> tuple[bool, str | None]:
    """Bounded review→fix loop on a PR. Labels needs-human on exhaustion.

    A round is a review and, if it fails, a fix that gets the review's findings. After
    cfg.max_pr_review_rounds fixes, a closing review checks the last one, so N rounds are
    at most N fixes and N + 1 reviews. The loop stops early when a fix leaves the PR head
    commit unchanged.

    Returns (passed, reviewed_sha): whether the last review passed, and the PR head commit
    it covered. reviewed_sha is None when the review didn't pass or the head is unknown.
    Raises SystemicError, and leaves the labels alone, if Claude or GitHub can't be reached.
    """
    labels = {lbl["name"] for lbl in issue.get("labels", [])}
    if "needs-human" in labels:
        return False, None

    findings = ""
    no_change_round = None
    # The attack comes after this loop, because it gets only one fix.
    depth = ("--depth", "basic") if cfg.review_depth == "attack" else ()
    max_fixes = cfg.max_pr_review_rounds
    for round_num in range(1, max_fixes + 2):
        is_closing_review = round_num > max_fixes
        # Read before the review: a commit pushed while it runs must not count as reviewed.
        reviewed_sha = _get_pr_head_sha(pr_number, cfg.repo)
        review = _run_autoloop("review-pr", str(pr_number), "--json", *depth, repo_dir=repo_dir)
        step = "closing review" if is_closing_review else f"round {round_num}/{max_fixes}: review"
        print(f"  Auto-fix {step} {'passed' if review.returncode == 0 else 'failed'}")

        if review.returncode == 0:
            return True, reviewed_sha

        findings = format_findings(parse_review_pr_findings(review.stdout))

        if not is_closing_review:
            head_before = _get_pr_head_sha(pr_number, cfg.repo)
            _run_fix_pr(pr_number, findings, repo_dir)
            head_after = _get_pr_head_sha(pr_number, cfg.repo)
            if head_before is not None and head_before == head_after:
                print(f"  Auto-fix round {round_num}: fix made no change, stopping")
                no_change_round = round_num
                break

    subprocess.run(
        [
            "gh",
            "issue",
            "edit",
            str(issue["number"]),
            "--repo",
            cfg.repo,
            "--add-label",
            "needs-human",
        ],
    )
    subprocess.run(
        [
            "gh",
            "pr",
            "edit",
            str(pr_number),
            "--repo",
            cfg.repo,
            "--add-label",
            "needs-human",
        ],
    )
    if not findings:
        findings = _get_last_review_comment(pr_number, cfg.repo).replace(REVIEW_FAILURE_MARKER, "")
        findings = findings.strip()
    if findings:
        body = code_block(publishable(findings)[-2000:])
    else:
        body = "No review findings available."
    if no_change_round is not None:
        comment = (
            f"**AutoLoop auto-fix stopped (round {no_change_round}):** the fix made no change "
            f"(no new commit on the {say('PR')}). Last review findings:\n\n{body}"
        )
    else:
        fixes = "1 fix" if max_fixes == 1 else f"{max_fixes} fixes"
        comment = f"**AutoLoop auto-fix exhausted ({fixes}):**\n\n{body}"
    subprocess.run(
        [
            "gh",
            "pr",
            "comment",
            str(pr_number),
            "--repo",
            cfg.repo,
            "--body",
            publishable(comment),
        ],
    )
    return False, None


# --- Auto-merge ---

# Always blocks auto-merge, whatever cfg.auto_merge_block_labels says.
ALWAYS_BLOCKING_LABEL = "needs-human"


def wait_for_ci(pr_number: int, timeout: int = 600, poll_interval: int = 30) -> bool:
    """Poll GitHub CI checks until they complete or timeout. Returns True if all pass.

    A cancelled job did not pass. Only the ``review-queue`` job is no test of the change, and
    GitHub cancels it whenever two pull requests change at the same time.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = subprocess.run(
            [
                "gh",
                "pr",
                "checks",
                str(pr_number),
                "--repo",
                cfg.repo,
                "--json",
                "bucket,name",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            time.sleep(poll_interval)
            continue
        try:
            checks = json.loads(result.stdout)
        except json.JSONDecodeError:
            time.sleep(poll_interval)
            continue
        if not checks:
            return True
        buckets = {c.get("bucket", "") for c in checks}
        if "pending" in buckets:
            time.sleep(poll_interval)
            continue
        cancelled = [
            c.get("name")
            for c in checks
            if c.get("bucket") == "cancel" and c.get("name") != REVIEW_QUEUE_CHECK_NAME
        ]
        if cancelled:
            print(f"  Auto-merge: CI did not run in full: {len(cancelled)} job(s) cancelled.")
        return "fail" not in buckets and not cancelled
    return False


def _get_labels(kind: str, number: int) -> set[str] | None:
    """Return the label names on an issue or PR (*kind* is "issue" or "pr"), None if unreadable."""
    result = subprocess.run(
        ["gh", kind, "view", str(number), "--repo", cfg.repo, "--json", "labels"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        return {lbl["name"] for lbl in json.loads(result.stdout)["labels"]}
    except (ValueError, KeyError, TypeError):
        return None


def find_label_block(issue_number: int, pr_number: int) -> str | None:
    """Return why the issue's or PR's current labels block auto-merge, or None if they don't.

    Labels that can't be read block too. Names compare case-insensitively, as on GitHub.
    """
    blocking = {name.casefold() for name in (ALWAYS_BLOCKING_LABEL, *cfg.auto_merge_block_labels)}
    for kind, number in (("issue", issue_number), ("pr", pr_number)):
        labels = _get_labels(kind, number)
        if labels is None:
            return f"could not read labels of {kind} #{number}"
        found = sorted(name for name in labels if name.casefold() in blocking)
        if found:
            return f"{kind} #{number} is labelled {', '.join(found)}"
    return None


def try_auto_merge(
    branch: str,
    pr_number: int | None,
    repo_dir: Path | None = None,
    ctx: RepoContext | None = None,
    *,
    issue_number: int,
    reviewed_sha: str | None,
) -> tuple[str, dict]:
    """Attempt auto-merge after review passes. Returns (decision, gate_metrics).

    Only *reviewed_sha*, the commit the passing review covered, can be merged; when it is
    unknown nothing is. Labels are read after CI, since they can change while it runs.

    Gate metrics come from the run history in ``ctx.data_dir``. When *ctx* is None it is
    resolved from *repo_dir* (or the cwd), the same way ``main`` builds it.
    """
    if not cfg.auto_merge:
        return "skipped-disabled", {}

    if pr_number is None:
        return "skipped-disabled", {}

    if not reviewed_sha:
        print("  Auto-merge: the reviewed commit is unknown, not merging.")
        return "skipped-review", {}

    from autoloop.eval import (
        compute_snapshot,
        enrich_pr_data_with_runs,
        fetch_pr_data,
        is_auto_merge_ready,
        load_run_history,
    )

    if ctx is None:
        ctx = RepoContext(repo_dir or Path())
    runs = load_run_history(ctx)
    pr_data = fetch_pr_data(cfg.repo)
    pr_data = enrich_pr_data_with_runs(pr_data, runs)
    snapshot = compute_snapshot(runs, pr_data, module_prefixes=cfg.module_prefixes or None)

    success_rate = snapshot.get("first_attempt_rate", 0)
    edit_rate = snapshot.get("human_edit_rate", 0)
    merged_clean = snapshot.get("merged_pr_count", 0) - snapshot.get("human_edit_count", 0)

    gates = {
        "success_rate": success_rate,
        "edit_rate": edit_rate,
        "merged_clean_count": merged_clean,
    }

    ready = is_auto_merge_ready(
        success_rate,
        edit_rate,
        merged_clean,
        edit_rate_threshold=cfg.auto_merge_edit_rate_threshold,
        success_threshold=cfg.auto_merge_success_threshold,
        volume_floor=cfg.auto_merge_volume_floor,
    )

    if ready != "Yes":
        return "skipped-unqualified", gates

    from autoloop.config import touches_protected_path

    diff = subprocess.run(
        ["git", "diff", "--name-only", f"{default_branch_ref(cfg)}...{branch}"],
        capture_output=True,
        text=True,
        cwd=repo_dir,
    )
    changed_files = [f for f in diff.stdout.strip().split("\n") if f]
    if touches_protected_path(changed_files, cfg.protected_paths):
        return "skipped-protected", gates

    print(f"  Auto-merge: waiting for CI on PR #{pr_number}...")
    if not wait_for_ci(pr_number):
        return "skipped-ci-failed", gates

    label_block = find_label_block(issue_number, pr_number)
    if label_block:
        print(f"  Auto-merge: {label_block}, not merging.")
        return "skipped-label", gates

    result = subprocess.run(
        [
            "gh",
            "pr",
            "merge",
            str(pr_number),
            "--repo",
            cfg.repo,
            "--squash",
            "--match-head-commit",
            reviewed_sha,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        print(f"  Auto-merge: PR #{pr_number} merged.")
        return "merged", gates

    return "skipped-merge-failed", gates


# --- Orchestration ---


def _sum_tokens(results: list[ClaudeResult]) -> tuple[int, int, int, int]:
    """Return the input, output, cache read and cache creation tokens of all *results*."""
    return (
        sum(r.input_tokens for r in results),
        sum(r.output_tokens for r in results),
        sum(r.cache_read_tokens for r in results),
        sum(r.cache_creation_tokens for r in results),
    )


def implement_single_issue(
    issue: dict,
    require_design: bool = False,
    auto_fix: bool = False,
    ctx: RepoContext | None = None,
    created_prs: list[dict] | None = None,
    is_retry: bool = False,
) -> bool | None:
    """Implement one issue end-to-end. Returns True if PR created successfully.

    Returns False if this issue couldn't be built, and None if it wasn't built yet, because a
    person has to approve its design. The next one can be tried then. Raises SystemicError if the
    run has to stop. *is_retry*: a failed call stopped the last build, only minutes ago.
    """
    repo_dir = ctx.repo_dir if ctx else None
    # If a signal ends the build: did this run label the issue `in-progress`, and is there a pull
    # request? None means that only GitHub knows.
    branch, is_claimed, has_pr = "", False, False
    running_build = None  # for `autoloop status`
    try:
        # Run rows belong to the main checkout's data dir, never one derived from work_dir.
        log_ctx = ctx if ctx is not None else RepoContext(Path.cwd())
        if _is_protected(issue):
            print(f"  #{issue['number']}: touches protected path, skipping.")
            subprocess.run(
                [
                    "gh",
                    "issue",
                    "edit",
                    str(issue["number"]),
                    "--repo",
                    cfg.repo,
                    "--add-label",
                    "needs-human",
                ],
            )
            return False

        # With worktree isolation the main checkout may hold someone's uncommitted work,
        # so leave it alone and only refresh the default branch for the worktree reset.
        use_worktree = cfg.implement_isolation == "worktree"
        if use_worktree:
            if ctx is None:
                raise ValueError("implement.isolation = 'worktree' requires a RepoContext (ctx)")
            wait_for_git_lock(
                subprocess.run,
                ["git", "fetch", "origin", default_branch_name(cfg)],
                cwd=repo_dir,
                capture_output=True,
            )
        else:
            ensure_clean_main(repo_dir)

        try:
            if not design_gate(issue, require_design, repo_dir=repo_dir):
                return None
        except SystemicError as exc:
            label_unbuilt_issue(issue["number"], str(exc), 1, log_ctx, is_retry)
            log_run(
                *(issue["number"], False, 0, 0, 0),
                ctx=log_ctx,
                model=cfg.impl_model,
                run_type=STOPPED_RUN_TYPE,
                is_retry=is_retry,
            )
            raise

        phases = PhaseTimes()
        claude_results: list[ClaudeResult] = []
        review_results: list[ClaudeResult] = []
        final_attempt = 0
        success = False

        print(f"Implementing #{issue['number']}: {issue['title']}")
        running_build = RunningBuild(issue["number"], log_ctx)

        own_work = earlier_files = None  # a worktree of our own has only the build's files
        # With worktree isolation, the agent and every git/gh step after branch creation
        # run in work_dir so the main checkout (repo_dir) stays on main.
        if use_worktree:
            try:
                branch, work_dir = create_worktree_branch(issue, ctx)
            except BlockedWorktreeError as exc:
                report_blocked_worktree(
                    issue["number"], ctx.worktree_dir / build_branch_name(issue), exc
                )
                return False
            print(f"  Worktree: {work_dir}")
        else:
            branch = create_branch(issue, repo_dir)
            work_dir = repo_dir
            own_work = note_own_work(repo_dir or Path.cwd())
            earlier_files = own_work.files
        print(f"  Branch: {branch}")

        # Only now: if git can't fetch the default branch, the issue has to stay `ready`.
        is_claimed = True
        subprocess.run(
            [
                "gh",
                "issue",
                "edit",
                str(issue["number"]),
                "--repo",
                cfg.repo,
                "--remove-label",
                "ready",
                "--add-label",
                "in-progress",
            ],
        )
        post_in_progress_comment(issue["number"])

        last_errors = None
        empty_branch_failure = False
        timeout_failure = False
        not_scored_failure = False
        stopped = ""  # the reason, if a call of Claude or GitHub failed
        approved = False
        reviewed_sha = None
        mutation_report = None
        denials: list[str] = []
        flaky_tests: list[str] = []
        leaked: list[str] = []
        for attempt in range(1, cfg.max_retries + 1):
            print(f"  Attempt {attempt}/{cfg.max_retries}...")
            with phases.measure("agent"):
                result = implement(issue, previous_errors=last_errors, repo_dir=work_dir)
            claude_results.append(result)
            final_attempt = attempt
            attempt_denials = format_permission_denials(result.permission_denials)
            for denial in attempt_denials:
                print(f"  Permission denied: {denial}")
            denials.extend(d for d in attempt_denials if d not in denials)

            if result.timed_out:
                print(f"  Implementation timed out after {cfg.impl_timeout}s.")
                post_timeout_failure(issue["number"], attempt, cfg.impl_timeout)
                timeout_failure = True
                break

            # Whatever it had already changed or committed is unfinished.
            if stopped := result.error:
                break

            if is_branch_empty(branch, work_dir):
                diagnostic = _diagnose_empty_branch(work_dir, earlier_files)
                print(f"  {diagnostic}")
                post_attempt_failure(issue["number"], attempt, diagnostic)
                empty_branch_failure = True
                break

            # Before the output of the tests or a review can say in public what is in the files.
            if leaked := find_own_work(branch, work_dir, own_work):
                break

            with phases.measure("tests"):
                valid, errors = verify_implementation(
                    branch,
                    issue_body=issue.get("body", ""),
                    title=issue.get("title", ""),
                    repo_dir=work_dir,
                )
            if not valid:
                print(f"  Verification failed:\n{errors}")
                last_errors = errors
                post_attempt_failure(issue["number"], attempt, errors)
                continue

            try:
                issue_type = detect_issue_type(issue.get("body", ""), issue.get("title", ""))
                with mutation_turn(issue_type), phases.measure("mutation_check"):
                    mutation_report = mutation_gate(branch, issue_type, work_dir)
            except (RuntimeError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as e:
                gate_msg = f"Mutation gate error: {e}"
                gate_report = getattr(e, "report", None)
                note_flaky_tests(gate_report, flaky_tests)
                if gate_report is not None and (gate_report.test_output or gate_report.hint):
                    # run_changed_lines_stage printed the details, with more of the output.
                    print(f"  Mutation gate error: {gate_report.result.not_scored}")
                else:
                    print(f"  {gate_msg}")
                if gate_report is not None and gate_report.result.hint:
                    # The unmutated tests failed.
                    if note := describe_default_branch_pass(branch, work_dir, ctx):
                        print(f"  {note}")
                        gate_msg += f"\n{note}"
                last_errors = gate_msg + build_mutation_fix_section(gate_report, auto_fix)
                post_attempt_failure(issue["number"], attempt, gate_msg)
                if gate_report is not None and gate_report.result.not_scored:
                    # Another attempt can't fix a timeout setting.
                    not_scored_failure = True
                    break
                continue

            note_flaky_tests(mutation_report, flaky_tests)
            print("  Verification passed. Reviewing implementation...")
            reviewed_sha = _get_commit_sha(branch, work_dir)
            with phases.measure("review"):
                approved, feedback, review_result = review_implementation(
                    issue, branch, repo_dir=work_dir, ctx=ctx
                )
            review_results.append(review_result)
            if stopped := review_result.error:
                break
            if not approved:
                print(f"  Review failed:\n{feedback}")
                last_errors = feedback
                post_attempt_failure(issue["number"], attempt, feedback)
                if auto_fix:
                    success = True
                    break
                continue

            success = True
            print("  Review passed.")
            break

        if success:  # right before the push
            leaked = find_own_work(branch, work_dir, own_work)
            success = not leaked

        impl_cost = sum(r.cost_usd for r in claude_results)
        review_cost = sum(r.cost_usd for r in review_results)
        total_cost = impl_cost + review_cost
        all_results = claude_results + review_results
        total_input, total_output, total_cache_read, total_cache_creation = _sum_tokens(all_results)

        if success:
            integrity = check_test_integrity(branch, work_dir)
            try:
                if cfg.forge == "gitlab":
                    # The branch and its commits have the title. Stops if it is confidential now.
                    get_issue_by_number(issue["number"])
                push = ["git", "push", "-u", "origin", branch]
                with phases.measure("push"):
                    pushed = wait_for_git_lock(
                        run_command, push, own_session=False, cwd=work_dir, capture_output=True
                    )
                phase_times = phases.so_far()
                stop_if_failed(pushed, "The branch couldn't be pushed")
                has_pr = None
                pr_number = create_pr(
                    issue,
                    branch,
                    attempts=final_attempt,
                    duration=sum(phase_times.values()),
                    cost_usd=total_cost,
                    input_tokens=total_input,
                    output_tokens=total_output,
                    cache_creation_tokens=total_cache_creation,
                    cache_read_tokens=total_cache_read,
                    repo_dir=work_dir,
                    permission_denials=denials,
                    phases=phase_times,
                    flaky_tests=flaky_tests,
                )
                has_pr = True
            except UnclearPRError as exc:
                # A rebuild would delete the branch of the PR, so it has to look built.
                pr_number, stopped = None, str(exc)
            except SystemicError as exc:
                stopped, success, has_pr = str(exc), False, False
        phase_times = phases.so_far()
        elapsed = sum(phase_times.values())

        if not success:
            if stopped:
                print("  A call failed. Stopping the build.")
            elif timeout_failure:
                print("  Implementation timed out. Labeling needs-human.")
            elif empty_branch_failure:
                what = (
                    "produced no changes"
                    if diagnostic == EMPTY_BRANCH_DIAGNOSTIC
                    else "committed nothing"
                )
                print(f"  Implementation {what}. Labeling needs-human.")
            elif not_scored_failure:
                print("  Mutants were not scored. Labeling needs-human.")
            elif leaked:
                hint = say(
                    "They are from commits on your local default branch that aren't on GitHub. "
                    "The agent merged or copied them. If they may be public, push them first."
                )
                if own_work:
                    commit = _get_commit_sha(branch, repo_dir)[:12]
                    hint = "If a file is missing there now, run: "
                    hint += f"git restore --source={commit} -- <file>"
                print(
                    "  Nothing was pushed, because the build's commits contain what was only in "
                    f"your checkout: {shown(leaked, limit=20)}\n  {hint}\n  Labeling needs-human."
                )
                post_attempt_failure(issue["number"], final_attempt, OWN_WORK_DIAGNOSTIC)
            else:
                print("  All retries exhausted. Labeling needs-human.")
            label_unbuilt_issue(issue["number"], stopped, final_attempt, log_ctx, is_retry)
            is_claimed = False
            if use_worktree:
                kept = cleanup_worktree_branch(ctx, work_dir, branch)
            else:
                kept = cleanup_branch(branch, repo_dir, earlier_files)
            if kept:
                post_kept_branch(issue["number"], branch, kept)
            log_run(
                issue["number"],
                False,
                final_attempt,
                elapsed,
                total_cost,
                total_input,
                total_output,
                total_cache_read,
                total_cache_creation,
                ctx=log_ctx,
                model=cfg.impl_model,
                run_type=STOPPED_RUN_TYPE if stopped else "implement",
                impl_cost_usd=impl_cost,
                review_cost_usd=review_cost,
                phases=phase_times,
                is_retry=is_retry,
            )
            print(f"  Duration: {elapsed:.0f}s ({describe_phases(phase_times)})")
            if stopped:
                raise SystemicError(stopped)
            return False

        if pr_number is not None:
            # From here on, the state of the PR decides what happens to the branch.
            clear_unfinished(branch, work_dir)
        if pr_number is not None and created_prs is not None:
            created_prs.append(
                {
                    "pr_number": pr_number,
                    "issue_number": issue["number"],
                    "title": issue["title"],
                }
            )
        label_in_review(issue["number"])
        is_claimed = False
        if not stopped:
            print(say(f"  PR created for #{issue['number']}."))

        report_integrity(integrity, issue["number"], pr_number)
        protected_changes = find_protected_changes(branch, work_dir)
        report_protected_changes(protected_changes, issue["number"], pr_number)
        check_fix = functools.partial(
            check_automatic_fix,
            known=integrity,
            known_protected=protected_changes,
            branch=branch,
            issue_number=issue["number"],
            pr_number=pr_number,
            repo_dir=work_dir,
        )
        has_guard = bool(cfg.test_integrity_guard and cfg.test_pattern)

        mutation_section = build_mutation_review_section(mutation_report)
        review_passed_comment = (
            (auto_fix or cfg.has_merge_rules) and pr_number is not None and approved
        )
        if mutation_section and pr_number is not None and not review_passed_comment:
            subprocess.run(
                [
                    "gh",
                    "pr",
                    "comment",
                    str(pr_number),
                    "--repo",
                    cfg.repo,
                    "--body",
                    publishable(mutation_section),
                ],
            )

        if auto_fix and pr_number is not None and not approved:
            try:
                approved, reviewed_sha = run_auto_fix_loop(pr_number, issue, cfg, repo_dir)
            except SystemicError as exc:
                # The PR exists, so the issue stays in review. A rebuild would delete the branch.
                stopped = (
                    say(f"PR #{pr_number} is open, but its review isn't finished.") + f" {exc}"
                )
            if has_guard:
                # Without an approved commit nothing is merged, but a person sees what was found.
                check_fix(reviewed_sha if approved else _get_pr_head_sha(pr_number, cfg.repo))
        elif review_passed_comment:
            from autoloop.would_merge import mark_review

            comment = mark_review(pr_number, reviewed_sha, work_dir or log_ctx.repo_dir, cfg) + (
                "**Review passed:** mutation gate and semantic review both passed."
                f"\n\n**Cost:** ${total_cost:.2f} total "
                f"(${impl_cost:.2f} implementation + ${review_cost:.2f} review), "
                f"tokens: {total_input:,} input / {total_output:,} output"
            )
            if mutation_section:
                comment += f"\n\n{mutation_section}"
            subprocess.run(
                [
                    "gh",
                    "pr",
                    "comment",
                    str(pr_number),
                    "--repo",
                    cfg.repo,
                    "--body",
                    publishable(comment),
                ],
            )

        attack = None
        may_merge = True
        if approved and pr_number is not None and cfg.review_depth == "attack":
            from autoloop.attack import NOT_ATTACKED, NOT_NEEDED, attack_and_fix, describe_attack

            attack_calls: list[ClaudeResult] = []
            attack_times = PhaseTimes()
            attack_results = ["stopped"]
            attacked: list[str] = []
            print(say(f"  Attack review of PR #{pr_number}..."))
            try:
                attack_results, may_merge = attack_and_fix(
                    pr_number,
                    cfg,
                    work_dir or log_ctx.repo_dir,
                    log_ctx,
                    attack_calls,
                    attack_times,
                    can_fix=auto_fix,
                    commits=attacked,
                )
            except SystemicError as exc:
                may_merge = False
                what = say(f"PR #{pr_number} is open")
                stopped = f"{what}, but its attack review isn't finished. {exc}"
            words = [NOT_ATTACKED if name == NOT_NEEDED else name for name in attack_results]
            print(f"  Attack review: {', then '.join(words)}")
            if has_guard and len(attacked) > 1:
                check_fix(attacked[-1])
            elif has_guard and auto_fix and stopped:  # maybe after the fix, but before its check
                check_fix(_get_pr_head_sha(pr_number, cfg.repo))
            seconds = attack_times.so_far()["review"]
            attack = describe_attack(attack_results, attack_calls, seconds)
            phase_times["review"] += seconds
            elapsed += seconds
            all_results += attack_calls
            attack_cost = sum(r.cost_usd for r in attack_calls)
            review_cost += attack_cost
            total_cost += attack_cost
            total_input, total_output, total_cache_read, total_cache_creation = _sum_tokens(
                all_results
            )

        if integrity.violations:
            auto_merge_decision, auto_merge_gates = "skipped-integrity", {}
        elif protected_changes:
            auto_merge_decision, auto_merge_gates = "skipped-protected", {}
        elif not approved:
            auto_merge_decision, auto_merge_gates = "skipped-review", {}
        elif not may_merge:
            auto_merge_decision, auto_merge_gates = "skipped-attack", {}
        else:
            auto_merge_decision, auto_merge_gates = try_auto_merge(
                branch,
                pr_number,
                work_dir,
                ctx=ctx,
                issue_number=issue["number"],
                reviewed_sha=reviewed_sha,
            )
        if cfg.auto_merge:
            print(f"  Auto-merge: {auto_merge_decision}")

        keep_leftovers(branch, issue["number"], work_dir, earlier_files)
        if not use_worktree:
            leave_build_branch(branch, repo_dir)

        total_all = total_input + total_cache_creation + total_cache_read + total_output
        print(f"\n--- AutoLoop Run Stats (#{issue['number']}) ---")
        print(f"  Duration: {elapsed:.0f}s ({describe_phases(phase_times)})")
        print(f"  Claude calls: {len(all_results)}")
        print(f"  Input tokens: {total_input:,}")
        print(f"  Cache creation tokens: {total_cache_creation:,}")
        print(f"  Cache read tokens: {total_cache_read:,}")
        print(f"  Output tokens: {total_output:,}")
        print(f"  Total tokens: {total_all:,}")
        is_known = attack is None or attack["cost_usd"] is not None
        note = "" if is_known else ", without the attack, whose cost is not known"
        print(f"  Cost: ${total_cost:.2f}{note}")
        log_run(
            issue["number"],
            True,
            final_attempt,
            elapsed,
            total_cost,
            total_input,
            total_output,
            total_cache_read,
            total_cache_creation,
            ctx=log_ctx,
            model=cfg.impl_model,
            impl_cost_usd=impl_cost,
            review_cost_usd=review_cost,
            phases=phase_times,
            auto_merge={
                "decision": auto_merge_decision,
                "gates": auto_merge_gates,
            },
            attack=attack,
        )

        # Otherwise the worktree stays for review and fix-pr until prune removes it.
        if use_worktree and auto_merge_decision == "merged":
            remove_merged_worktree(ctx, work_dir, branch)
        elif use_worktree and (left := unsaved_work(work_dir)):
            print(f"  The build left {describe_unsaved(left)}. Prune keeps the worktree for it.")

        if stopped:
            raise ReviewUnfinishedError(stopped)
        return True
    except Interrupted as exc:
        with contextlib.suppress(OSError):  # the output may be a terminal that was closed
            if branch:
                settle_interrupted_build(issue["number"], branch, work_dir, is_claimed, has_pr)
            print(f"Interrupted by {exc.signal_name}.", flush=True)
        raise
    except SystemicError:
        raise
    except Exception as exc:
        logging.exception("implement_single_issue failed for #%s", issue.get("number"))
        raise SystemicError(str(exc)) from exc
    finally:
        if running_build:
            running_build.close()


def implement_targeted_issue(
    number: int,
    require_design: bool = False,
    auto_fix: bool = False,
    ctx: RepoContext | None = None,
    ignore_open_prs: bool = False,
) -> bool | None:
    """Implement a specific issue by number, bypassing label and point checks.

    Stops if an open PR already closes the issue, unless *ignore_open_prs* is set.
    """
    issue = get_issue_by_number(number)
    if not dependencies_met(issue):
        print(f"#{number}: dependencies not met, aborting.")
        return False

    if not ignore_open_prs and targeted_issue_blocked(number):
        return False

    try:
        success = implement_single_issue(
            issue, require_design=require_design, auto_fix=auto_fix, ctx=ctx
        )
    except Exception:  # not after a signal: GitHub may hang
        _refresh_review_queue_safely()
        raise
    _refresh_review_queue_safely()
    print(f"\nImplemented {1 if success else 0} issue(s) this run.")
    return success


def _refresh_review_queue_safely() -> None:
    """Rebuild the review-queue issue; log any failure so it never fails the run."""
    try:
        refresh_review_queue(cfg)
    except Exception:
        logging.exception("Failed to refresh review queue")


@dataclass
class BatchResult:
    """What a batch run did."""

    # The issues it tried: True with a pull request, False if the build failed, and None if there
    # was no build, because a person has to act first.
    outcomes: dict[int, bool | None] = field(default_factory=dict)
    stopped: SystemicError | None = None  # the failed call that ended the batch
    # The builds that such a call stopped. With `--max-parallel`, others can end normally.
    stops: dict[int, SystemicError] = field(default_factory=dict)


def prepare_builds(ctx: RepoContext, issue: int | None = None) -> None:
    """Check the default branch if something will be built, and tidy up labels and branches."""
    # Before the first agent is paid for. It only warns, whatever it finds.
    if needs_default_branch_check() and has_issue_to_build(issue):
        check_default_branch(ctx)

    cleanup_merged_labels()
    unblock_ready_issues()
    run_prune(ctx)


def next_issue(tried: Set[int], skipped: set[int]) -> dict | None:
    """Return the top ready issue, or None. One that an open PR closes goes to *skipped*."""
    while top_issue := get_top_ready_issue(exclude=tried | skipped):
        number = top_issue["number"]
        block_reason = open_pr_block_reason(number)
        if block_reason is None:
            return top_issue
        print(f"#{number}: {block_reason}, skipping.")
        skipped.add(number)
    return None


def limit_parallel(max_parallel: int) -> int:
    """Return how many builds may run at the same time in this repo."""
    if max_parallel > 1 and cfg.implement_isolation != "worktree":
        print(
            "Building one issue at a time: --max-parallel needs worktree isolation, and "
            f'autoloop.toml has isolation = "{cfg.implement_isolation}".'
        )
        return 1
    return max_parallel


def has_living_builds(ctx: RepoContext) -> bool:
    """Say so if builds of a killed run are still going. Nothing may be started or tidied up then.

    The caller holds the lock.
    """
    from autoloop.parallel import find_living_builds

    if living := find_living_builds(ctx):
        print(f"An earlier run was killed, but its builds are still going: {living}.")
        print("Nothing is started or tidied up until they have ended.")
    return bool(living)


def run_batch(
    ctx: RepoContext,
    max_issues: int,
    require_design: bool = False,
    auto_fix: bool = False,
    exclude: Set[int] = frozenset(),
    before_build: Callable[[int], bool] | None = None,
    after_build: Callable[[int], None] | None = None,
    max_parallel: int = 1,
    **options,
) -> BatchResult:
    """Build up to *max_issues* ready issues. The caller holds the lock.

    *before_build* gets the number of each issue right before its build. The batch ends if it
    returns False. The *options* are for `implement_single_issue`. With *max_parallel* above 1,
    each build has a process of its own, and *after_build* gets the number when it has ended.
    """
    prepare_builds(ctx)
    # Each issue gets one attempt per run: a failed issue keeps its ready label, so
    # without this it would be picked again on every pass (#597).
    result = BatchResult()
    tried = result.outcomes
    # Issues left to an open PR; they count neither toward max_issues nor as failures.
    skipped = set(exclude)
    if max_parallel > 1:
        from autoloop.parallel import build_side_by_side

        options |= {"require_design": require_design, "auto_fix": auto_fix}
        result = build_side_by_side(
            ctx, max_issues, max_parallel, skipped, before_build, after_build, options
        )
        tried = result.outcomes
    while max_parallel == 1 and len(tried) < max_issues:
        top_issue = next_issue(tried.keys(), skipped)
        if not top_issue:
            print("No more ready issues.")
            break

        number = top_issue["number"]
        if before_build and not before_build(number):
            break
        tried[number] = False

        try:
            is_built = implement_single_issue(
                top_issue, require_design=require_design, auto_fix=auto_fix, ctx=ctx, **options
            )
            tried[number] = None if _is_protected(top_issue) else is_built
        except SystemicError as exc:
            result.stopped = result.stops[number] = exc
            break

    _refresh_review_queue_safely()

    implemented = sum(map(bool, tried.values()))
    print(f"\nImplemented {implemented} issue(s), {len(tried) - implemented} failed this run.")
    return result


@exit_on_signals()
def main(
    ctx: RepoContext | None = None,
    issue=None,
    max_issues=1,
    require_design=False,
    auto_fix=False,
    ignore_open_prs=False,
    max_parallel=1,
):
    """Implement *issue*, or a batch of ready issues. *ignore_open_prs* only affects *issue*.

    Raises SystemicError if a failed call of Claude or GitHub stopped the run, and Interrupted if
    a signal did.
    """
    global cfg
    if cfg is None:
        cfg = load_config()

    if ctx is None:
        repo_dir = Path(cfg.project_dir) if cfg.project_dir else Path()
        ctx = RepoContext(repo_dir)

    logging.debug("main: resolved project_dir=%s from ctx", ctx.repo_dir)
    if cfg.implement_isolation != "worktree":
        session_detected = detect_active_claude_session(str(ctx.repo_dir))
        if session_detected is True:
            print(
                "Active Claude Code session detected in this directory.\n"
                "Close it, or move the Claude Code session to a parent folder."
            )
            return

    try:
        if not acquire_lock(ctx.repo_dir):
            print("Another implementation is running. Exiting.")
            return
        if has_living_builds(ctx):
            return

        # Checked before the housekeeping below, which edits labels on GitHub: a blocked
        # --issue run must change nothing.
        if issue is not None and not ignore_open_prs and targeted_issue_blocked(issue):
            return

        if issue is not None:
            prepare_builds(ctx, issue)
            implement_targeted_issue(
                issue,
                require_design=require_design,
                auto_fix=auto_fix,
                ctx=ctx,
                ignore_open_prs=True,  # checked above, or the user asked to skip the check
            )
            return

        options = {"require_design": require_design, "auto_fix": auto_fix}
        result = run_batch(ctx, max_issues, max_parallel=limit_parallel(max_parallel), **options)
        if result.stopped:
            raise result.stopped
    finally:
        release_lock(ctx.repo_dir)


if __name__ == "__main__":
    main()

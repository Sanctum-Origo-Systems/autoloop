"""Fix a broken PR: merge conflicts, stale base, lint failures, or test failures.

Detects what's wrong with a PR and applies the appropriate fix:
- Stale base: rebase on main, push
- Merge conflicts: rebase, Claude resolves conflicts, push
- Lint/format failures: run ruff fix + format, commit, push
- Test failures: Claude fixes the code, verify, commit, push
- Review findings: Claude addresses them, even when checks are green
- Combinations: rebase first, then fix checks

The folder can be a person's own checkout. Files that git didn't track before the run are never
committed, and the run doesn't start if tracked files have uncommitted edits.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Collection, Set
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from autoloop.config import default_branch_name, default_branch_ref
from autoloop.edits import untracked_files
from autoloop.redact import publishable
from autoloop.shell import run_shell

if TYPE_CHECKING:
    from autoloop.config import AutoLoopConfig, RepoContext

CONFLICT_PROMPT = """\
The following files have merge conflicts after rebasing on main.
Resolve each conflict by choosing the correct code. Keep both sides
where they don't contradict. Preserve all new functionality from the
feature branch while incorporating upstream changes from main.

Conflicting files:
{files}

Change only the files listed above, and leave no conflict markers in them.
After resolving, stage the fixed files with `git add` and do NOT commit or run
`git rebase` or `git push` — the rebase will continue automatically.
"""

# How many conflicting commits one rebase may have, each costing a Claude call.
MAX_REBASE_STOPS = 10

# Markers git writes, 7 characters by default. Longer `=` runs are likely heading underlines.
CONFLICT_MARKER_RE = re.compile(rb"^(?:<{7,}|\|{7,}|>{7,}|={7})(?: .*)?\r?$", re.MULTILINE)

COMMENT_PREFIX = "**AutoLoop Fix-PR:**"

FIX_CHECKS_PROMPT = """\
This PR branch has failing checks after rebasing on main. Fix the issues
described below. Do not change the intent of the code — only fix what's broken.

Failing checks:
{errors}
{findings}
After fixing, run `{verify_cmd}` and `{lint_cmd}` to confirm everything passes.
Stage only the files you changed or created, by name, not with `git add -A` or `git add .`.
Commit the fixes with message: "{commit_msg}"
Do not run git push.
"""

FINDINGS_SECTION = """
A reviewer also reported the findings below. Address each one, even if no
checks are failing. Keep the changes scoped to what the findings ask for.

Review findings:
{findings}
"""

CHECKS_COMMIT_MSG = "fix: resolve failing checks after rebase"
FINDINGS_COMMIT_MSG = "fix: address review findings"


@dataclass
class PrState:
    """Detected state of a PR."""

    number: int
    branch: str
    state: str
    mergeable: str
    has_conflicts: bool
    failing_checks: list[str] = field(default_factory=list)


def ensure_pr_worktree(ctx: RepoContext, branch: str) -> Path:
    """Create or reuse a git worktree for a PR branch."""
    wt_path = ctx.worktree_dir / branch
    if wt_path.exists():
        return wt_path
    ctx.worktree_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "worktree", "add", "--quiet", "--detach", str(wt_path)],
        cwd=ctx.repo_dir,
        check=True,
    )
    return wt_path


def get_pr_info(pr_number: int, repo: str) -> PrState | None:
    """Fetch PR metadata: branch, state, mergeable status, and check results."""
    result = subprocess.run(
        [
            "gh",
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo,
            "--json",
            "headRefName,state,mergeable,statusCheckRollup",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None

    data = json.loads(result.stdout)
    failing = []
    for check in data.get("statusCheckRollup", []):
        if check.get("conclusion") == "FAILURE":
            failing.append(check.get("name", "unknown"))

    return PrState(
        number=pr_number,
        branch=data["headRefName"],
        state=data["state"],
        mergeable=data.get("mergeable", "UNKNOWN"),
        has_conflicts=data.get("mergeable") == "CONFLICTING",
        failing_checks=failing,
    )


def checkout_branch(branch: str, repo_dir: Path) -> bool:
    """Fetch and checkout the PR branch."""
    subprocess.run(["git", "fetch", "origin", branch], cwd=repo_dir, capture_output=True)
    result = subprocess.run(
        ["git", "checkout", branch], cwd=repo_dir, capture_output=True, text=True
    )
    return result.returncode == 0


def update_main(repo_dir: Path, cfg: AutoLoopConfig) -> None:
    """Fetch the latest default branch."""
    subprocess.run(
        ["git", "fetch", "origin", default_branch_name(cfg)], cwd=repo_dir, capture_output=True
    )


def _parse_conflicting_files(rebase_output: str) -> list[str]:
    """Extract conflicting file paths from rebase stderr/stdout."""
    files = set()
    for match in re.finditer(r"CONFLICT \([^)]+\): .* in (.+)", rebase_output):
        files.add(match.group(1).strip())
    for match in re.finditer(r"CONFLICT \([^)]+\): Merge conflict in (.+)", rebase_output):
        files.add(match.group(1).strip())
    return sorted(files)


def _git_output(repo_dir: Path, *args: str) -> str:
    """Run a git command and return its stdout, whether or not it succeeds."""
    result = subprocess.run(
        ["git", *args], cwd=repo_dir, capture_output=True, text=True, errors="replace"
    )
    return result.stdout


def _git_status(repo_dir: Path) -> list[tuple[str, str]]:
    """Return (path, two-letter state) for each changed or untracked file, paths unquoted."""
    output = _git_output(
        repo_dir, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all"
    )
    return [(entry[3:].strip(), entry[:2]) for entry in output.split("\0") if entry]


def _get_unmerged_files(repo_dir: Path) -> list[str]:
    """Get files with unresolved merge conflicts from git status."""
    unmerged = ("UU", "AA", "DD", "UD", "DU", "AU", "UA")
    return [path for path, state in _git_status(repo_dir) if state in unmerged]


def is_behind_main(branch: str, repo_dir: Path, cfg: AutoLoopConfig) -> bool:
    """Check if the branch is behind origin/<default branch>."""
    result = subprocess.run(
        ["git", "rev-list", "--count", f"{branch}..{default_branch_ref(cfg)}"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return False
    return int(result.stdout.strip() or "0") > 0


def rebase_on_main(repo_dir: Path, cfg: AutoLoopConfig) -> tuple[bool, list[str]]:
    """Attempt to rebase on origin/<default branch>. Returns (clean, conflicting_files)."""
    result = subprocess.run(
        ["git", "rebase", default_branch_ref(cfg)],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return True, []

    conflicting = _get_unmerged_files(repo_dir)
    if not conflicting:
        conflicting = _parse_conflicting_files(result.stdout + result.stderr)
    return False, conflicting


def resolve_conflicts_with_claude(
    conflicting_files: list[str], cfg: AutoLoopConfig, repo_dir: Path
) -> bool:
    """Use Claude to resolve merge conflicts. Returns True if successful."""
    from autoloop.claude_runner import run_claude

    prompt = CONFLICT_PROMPT.format(files="\n".join(f"- {f}" for f in conflicting_files))
    result = run_claude(prompt, cfg.impl_model, cfg.impl_timeout, repo_dir=repo_dir)
    if not result.success:
        return False

    return not _get_unmerged_files(repo_dir)


def _snapshot(repo_dir: Path) -> set[tuple[str, str]]:
    """Return (path, state) pairs for the index and worktree, to compare two moments.

    The index states are "<mode> <blob> <stage>", so an edit to a file that was already
    staged shows up too.
    """
    entries = set(_git_status(repo_dir))
    for entry in _git_output(repo_dir, "ls-files", "-s", "-z", "--full-name", ":/").split("\0"):
        state, tab, path = entry.partition("\t")
        if tab:
            entries.add((path.strip(), state))
    return entries


def _marker_lines(repo_dir: Path, path: str, snapshot: set[tuple[str, str]]) -> set[bytes]:
    """Return the lines that look like conflict markers in every staged version of a file."""
    lines: set[bytes] = set()
    for name, state in snapshot:
        if name != path or len(state) == 2:
            continue
        blob = state.split()[1]
        result = subprocess.run(
            ["git", "cat-file", "blob", blob], cwd=repo_dir, capture_output=True
        )
        lines.update(line.rstrip() for line in CONFLICT_MARKER_RE.findall(result.stdout))
    return lines


def _code_list(items: list[str]) -> str:
    """Format items as comma-separated Markdown code spans."""
    return ", ".join("`" + item.replace("`", "'") + "`" for item in items)


def _check_resolution(before: set[tuple[str, str]], conflicted: list[str], repo_dir: Path) -> str:
    """Return why a staged resolution must be refused, or "" if it is acceptable.

    `before` is the snapshot taken at the stop. Marker-like lines that a side already had,
    such as a heading underline, are not leftovers.
    """
    after = _snapshot(repo_dir)
    unrelated = sorted({path for path, _ in before ^ after} - set(conflicted))
    if unrelated:
        return f"the resolution changed files that were not conflicted: {_code_list(unrelated)}"
    marked = [
        path
        for path in conflicted
        if _marker_lines(repo_dir, path, after) - _marker_lines(repo_dir, path, before)
    ]
    if marked:
        return f"the resolution left conflict markers in {_code_list(marked)}"
    return ""


def _stopped_commit(repo_dir: Path) -> str:
    """Return the short hash and subject of the commit the rebase stopped at."""
    commit = _git_output(
        repo_dir, "log", "-1", "--no-show-signature", "--format=%h %s", "REBASE_HEAD"
    )
    return commit.strip() or "unknown"


def _rebase_in_progress(repo_dir: Path) -> bool:
    """Check for git's rebase state, which a worktree keeps outside its own directory."""
    paths = [
        _git_output(repo_dir, "rev-parse", "--git-path", name).strip()
        for name in ("rebase-merge", "rebase-apply")
    ]
    return any(path and (repo_dir / path).exists() for path in paths)


def continue_rebase(repo_dir: Path, max_rounds: int = 10) -> bool:
    """Continue the rebase after conflict resolution. Returns True once it has finished.

    Returns False at the next conflict, or if git still refuses to continue after max_rounds.
    """
    for _ in range(max_rounds):
        result = subprocess.run(
            ["git", "rebase", "--continue"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            env={**os.environ, "GIT_EDITOR": "true"},
        )
        if not _rebase_in_progress(repo_dir):
            return result.returncode == 0
        if _get_unmerged_files(repo_dir):
            return False
    return False


def run_lint_fix(cfg: AutoLoopConfig, repo_dir: Path) -> tuple[bool, str]:
    """Run ruff fix and format to auto-fix lint issues. Returns (fixed, output)."""
    fix_result = subprocess.run(
        ["uv", "run", "ruff", "check", "--fix"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    fmt_result = subprocess.run(
        ["uv", "run", "ruff", "format", "."],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )

    check_result = subprocess.run(
        cfg.lint_command,
        shell=True,
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    output = fix_result.stdout + fmt_result.stdout + check_result.stdout + check_result.stderr
    return check_result.returncode == 0, output


def build_fix_checks_prompt(errors: str, cfg: AutoLoopConfig, findings: str | None = None) -> str:
    """Format FIX_CHECKS_PROMPT with check errors and, if given, review findings."""
    findings = (findings or "").strip()
    return FIX_CHECKS_PROMPT.format(
        errors=errors[-2000:] or "(none)",
        findings=FINDINGS_SECTION.format(findings=findings) if findings else "",
        verify_cmd=cfg.verify_cmd,
        lint_cmd=cfg.lint_command,
        commit_msg=FINDINGS_COMMIT_MSG if findings else CHECKS_COMMIT_MSG,
    )


def fix_checks_with_claude(
    errors: str,
    cfg: AutoLoopConfig,
    *,
    repo_dir: Path | None = None,
    findings: str | None = None,
) -> bool:
    """Use Claude to fix failing test/lint issues and review findings. True if successful."""
    from autoloop.claude_runner import run_claude

    prompt = build_fix_checks_prompt(errors, cfg, findings)
    result = run_claude(prompt, cfg.impl_model, cfg.impl_timeout, repo_dir=repo_dir)
    return result.success


def verify(cfg: AutoLoopConfig, repo_dir: Path) -> tuple[bool, str]:
    """Run verify_cmd and return (passed, output)."""
    result = run_shell(
        cfg.verify_cmd,
        capture_output=True,
        text=True,
        cwd=repo_dir,
        timeout=cfg.test_timeout,
    )
    return result.returncode == 0, result.stdout + result.stderr


def lint_check(cfg: AutoLoopConfig, repo_dir: Path) -> tuple[bool, str]:
    """Run lint command and return (passed, output)."""
    result = subprocess.run(
        cfg.lint_command,
        shell=True,
        capture_output=True,
        text=True,
        cwd=repo_dir,
    )
    return result.returncode == 0, result.stdout + result.stderr


def has_staged_changes(repo_dir: Path) -> bool:
    """Check if there are staged or unstaged changes to commit."""
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    return bool(result.stdout.strip())


def _edited_tracked_files(repo_dir: Path) -> list[str]:
    """Return the tracked files with uncommitted edits, staged or not."""
    output = _git_checked(
        repo_dir, "diff", "--name-only", "-z", "--no-renames", "--ignore-submodules=dirty", "HEAD"
    )
    return [name for name in output.split("\0") if name]


def _files_outside_git(repo_dir: Path) -> set[str]:
    """Return every file that git doesn't track, also ignored ones.

    A run can change `.gitignore`, or add an ignored file by force.
    """
    output = _git_checked(repo_dir, "ls-files", "--others", "--full-name", "-z", ":/")
    return {name for name in output.split("\0") if name}


def _take_out_of_commits(repo_dir: Path, start: str, private: Set[str]) -> list[str]:
    """Take files that git didn't track before the run out of the commits made since *start*.

    Claude commits by itself, and can add too much. The files stay in the folder, and the commits
    since *start* become one. Returns the files that were in them.
    """
    output = _git_checked(repo_dir, "diff", "--name-only", "-z", "--no-renames", start, "HEAD")
    leaked = sorted(private.intersection(output.split("\0")))
    if leaked:
        message = _git_output(repo_dir, "log", "-1", "--format=%B").strip() or CHECKS_COMMIT_MSG
        _git_checked(repo_dir, "reset", "--soft", start)
        _unstage(repo_dir, leaked)
        if _git_checked(repo_dir, "diff", "--cached", "--name-only"):
            _git_checked(repo_dir, "commit", "--quiet", "-m", message)
    return leaked


def _unstage(repo_dir: Path, names: Collection[str]) -> None:
    """Take untracked files that were staged out of the index again, and leave them on disk."""
    if not names:
        return
    _git_checked(
        repo_dir,
        *("rm", "--cached", "--quiet", "--force", "--ignore-unmatch"),
        *("--pathspec-from-file=-", "--pathspec-file-nul"),
        input="\0".join(f":(top,literal){name}" for name in names),
    )


def _git_checked(repo_dir: Path, *args: str, **kwargs) -> str:
    """Run a git command that must work before anything is pushed, and return its stdout."""
    result = subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        **kwargs,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def commit_fixes(repo_dir: Path, new_files: Collection[str] = ()) -> bool:
    """Commit the changes to tracked files, and *new_files*. Returns False if there are none."""
    subprocess.run(["git", "add", "--update", ":/"], cwd=repo_dir, capture_output=True)
    if new_files:
        _git_checked(
            repo_dir,
            *("add", "--pathspec-from-file=-", "--pathspec-file-nul"),
            input="\0".join(f":(top,literal){name}" for name in new_files),
        )
    result = subprocess.run(
        ["git", "commit", "-m", CHECKS_COMMIT_MSG],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def force_push(branch: str, repo_dir: Path) -> bool:
    """Force-push the rebased branch."""
    result = subprocess.run(
        ["git", "push", "--force-with-lease", "origin", branch],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def post_pr_comment(pr_number: int, repo: str, message: str) -> None:
    """Post a comment on a GitHub PR."""
    subprocess.run(
        ["gh", "pr", "comment", str(pr_number), "--repo", repo, "--body", publishable(message)],
        capture_output=True,
    )


def abort_rebase(repo_dir: Path) -> None:
    """Abort an in-progress rebase."""
    subprocess.run(["git", "rebase", "--abort"], cwd=repo_dir, capture_output=True)


def restore_main(repo_dir: Path, cfg: AutoLoopConfig) -> None:
    """Return to the default branch."""
    subprocess.run(["git", "checkout", default_branch_name(cfg)], cwd=repo_dir, capture_output=True)


def _resolve_stop(conflicted: list[str], cfg: AutoLoopConfig, repo_dir: Path) -> str:
    """Have Claude resolve one conflict stop. Returns why it was refused, or ""."""
    head = _git_output(repo_dir, "rev-parse", "HEAD")
    before = _snapshot(repo_dir)
    if not resolve_conflicts_with_claude(conflicted, cfg, repo_dir):
        problem = "Claude could not resolve all conflicts"
    elif _git_output(repo_dir, "rev-parse", "HEAD") != head:
        problem = "Claude moved the rebase on by itself, so its resolution could not be checked"
    else:
        problem = _check_resolution(before, conflicted, repo_dir)

    if problem:
        # Aborting removes only staged files. A leftover untracked one could be committed by
        # the next run.
        created = [path for path, state in _snapshot(repo_dir) - before if state == "??"]
        if created:
            _git_output(repo_dir, "add", "--", *(f":(top,literal){path}" for path in created))
    return problem


def _rebase_with_claude(cfg: AutoLoopConfig, repo_dir: Path) -> str:
    """Rebase on main, resolving each conflict stop. Returns why it failed, or ""."""
    clean, conflicted = rebase_on_main(repo_dir, cfg)
    if clean:
        print("  Rebased cleanly (no conflicts).")
        return ""
    if not conflicted:
        return "Rebase failed but no conflicting files detected."

    stops = 0
    while True:
        stops += 1
        commit = _stopped_commit(repo_dir)
        print(f"  Conflicts at {commit} in {len(conflicted)} file(s): {', '.join(conflicted)}")
        if stops > MAX_REBASE_STOPS:
            problem = f"more than {MAX_REBASE_STOPS} commits conflict"
        else:
            print("  Resolving with Claude...")
            problem = _resolve_stop(conflicted, cfg, repo_dir)
        if not problem:
            if continue_rebase(repo_dir):
                print("  Conflicts resolved.")
                return ""
            if next_conflicted := _get_unmerged_files(repo_dir):
                conflicted = next_conflicted
                continue
            problem = "git refused to continue the rebase"
        where = f"{_code_list([commit])} (conflicted files: {_code_list(conflicted)})"
        return f"Stopped at commit {where}: {problem}."


def _branch_and_commit(repo_dir: Path) -> tuple[str, str]:
    """Return the checked-out branch and its commit."""
    branch = _git_output(repo_dir, "branch", "--show-current").strip()
    return branch, _git_output(repo_dir, "rev-parse", "HEAD").strip()


def _handle_rebase(cfg: AutoLoopConfig, repo_dir: Path, problems: list[str] | None = None) -> bool:
    """Rebase on main, resolving conflicts if needed. Returns True on success.

    On failure the branch is put back as it was, and the reason is printed and added to
    `problems` if given.
    """
    original = _branch_and_commit(repo_dir)
    problem = "Rebase interrupted."
    try:
        problem = _rebase_with_claude(cfg, repo_dir)
    finally:
        if problem:
            print(f"  {problem} Aborting.")
            abort_rebase(repo_dir)
            # Aborting does nothing if Claude finished or quit the rebase itself.
            if _branch_and_commit(repo_dir) != original:
                _git_output(repo_dir, "checkout", "--force", "-B", *original)
    if problem and problems is not None:
        problems.append(problem)
    return not problem


def _handle_checks(cfg: AutoLoopConfig, repo_dir: Path, findings: str = "") -> bool:
    """Fix lint and test failures, plus review findings if given. Returns True on success."""
    lint_ok, lint_output = lint_check(cfg, repo_dir)
    test_ok, test_output = verify(cfg, repo_dir)

    if lint_ok and test_ok and not findings:
        return True

    if findings:
        print("  Addressing review findings with Claude...")
        errors = "\n".join(
            output for ok, output in ((lint_ok, lint_output), (test_ok, test_output)) if not ok
        )
        if not fix_checks_with_claude(errors, cfg, repo_dir=repo_dir, findings=findings):
            print("  Claude could not address review findings.")
            return False
    else:
        if not lint_ok:
            print("  Lint check failed. Running auto-fix...")
            fixed, fix_output = run_lint_fix(cfg, repo_dir)
            if fixed:
                print("  Lint auto-fixed.")
            else:
                print("  Lint auto-fix insufficient. Asking Claude...")
                if not fix_checks_with_claude(lint_output, cfg, repo_dir=repo_dir):
                    print("  Claude could not fix lint issues.")
                    return False

        if not test_ok:
            print("  Tests failed. Asking Claude to fix...")
            if not fix_checks_with_claude(test_output, cfg, repo_dir=repo_dir):
                print("  Claude could not fix test failures.")
                return False

    print("  Re-verifying after fixes...")
    lint_ok, _ = lint_check(cfg, repo_dir)
    test_ok, test_output = verify(cfg, repo_dir)
    if not lint_ok or not test_ok:
        print(f"  Still failing after fix attempt:\n{test_output[-500:]}")
        return False

    print("  All checks pass.")
    return True


def fix_pr(
    ctx: RepoContext, pr_number: int, cfg: AutoLoopConfig, findings: str | None = None
) -> bool:
    """Fix a PR by detecting issues and applying appropriate fixes.

    Handles: stale base, merge conflicts, lint failures, test failures,
    and combinations thereof. When review findings are given, Claude addresses
    them even if the PR is up to date with green checks. Returns True if the
    PR was fixed and pushed. Posts a GitHub comment on the PR describing the outcome.
    """
    findings = (findings or "").strip()
    repo_dir = ctx.repo_dir
    print(f"Fixing PR #{pr_number}...")

    pr = get_pr_info(pr_number, cfg.repo)
    if not pr:
        print(f"  Could not find PR #{pr_number}.")
        return False

    if pr.state != "OPEN":
        print(f"  PR #{pr_number} is {pr.state.lower()}, nothing to fix.")
        return False

    if cfg.implement_isolation == "worktree":
        repo_dir = ensure_pr_worktree(ctx, pr.branch)

    print(f"  Branch: {pr.branch}")

    # Nothing has been changed yet, so everything uncommitted here is somebody's own work.
    try:
        edited = _edited_tracked_files(repo_dir)
        private = _files_outside_git(repo_dir)
    except (RuntimeError, OSError) as exc:
        print(f"  Could not tell what is uncommitted in {repo_dir}: {exc}")
        return False
    if edited:
        shown = ", ".join(edited[:3]) + (f" and {len(edited) - 3} more" if edited[3:] else "")
        print(f"  Uncommitted edits in {repo_dir}: {shown}")
        print("  They would end up in the pull request. Commit or stash them, then try again.")
        return False

    if not checkout_branch(pr.branch, repo_dir):
        print(f"  Could not checkout branch {pr.branch}.")
        post_pr_comment(
            pr_number,
            cfg.repo,
            f"{COMMENT_PREFIX} Failed — could not checkout branch `{pr.branch}`.",
        )
        return False

    try:
        update_main(repo_dir, cfg)
        actions: list[str] = []
        needs_rebase = is_behind_main(pr.branch, repo_dir, cfg)
        needs_check_fix = bool(pr.failing_checks)

        if not needs_rebase and not needs_check_fix and not findings:
            print("  PR is up-to-date and checks pass. Nothing to fix.")
            restore_main(repo_dir, cfg)
            return True

        if needs_rebase:
            print(f"  Branch is behind main.{' Has conflicts.' if pr.has_conflicts else ''}")
            problems: list[str] = []
            if not _handle_rebase(cfg, repo_dir, problems):
                msg = f"{COMMENT_PREFIX} Failed — could not rebase branch `{pr.branch}` on main."
                if pr.has_conflicts:
                    msg += " Merge conflicts could not be resolved automatically."
                post_pr_comment(pr_number, cfg.repo, " ".join([msg, *problems]))
                restore_main(repo_dir, cfg)
                return False
            actions.append(
                "resolved merge conflicts and rebased on main"
                if pr.has_conflicts
                else "rebased on main"
            )

        print("  Running checks...")
        start = _git_output(repo_dir, "rev-parse", "HEAD").strip()
        try:
            checks_pass = _handle_checks(cfg, repo_dir, findings)
        finally:
            # Also after a failure, because the next run would push these commits.
            if leaked := _take_out_of_commits(repo_dir, start, private):
                print(f"  Took files out of the commit that are not part of the fix: {leaked}")
        if not checks_pass:
            failing = ", ".join(pr.failing_checks) if pr.failing_checks else "lint/tests"
            reason = (
                "could not address review findings"
                if findings
                else f"could not fix failing checks ({failing})"
            )
            post_pr_comment(
                pr_number,
                cfg.repo,
                f"{COMMENT_PREFIX} Failed — {reason}. Manual intervention required.",
            )
            restore_main(repo_dir, cfg)
            return False

        if findings:
            actions.append("addressed review findings")

        if has_staged_changes(repo_dir):
            print("  Committing fixes...")
            staged = _git_checked(repo_dir, "diff", "--cached", "--name-only", "-z", "--no-renames")
            _unstage(repo_dir, sorted(private.intersection(staged.split("\0"))))
            # A repo inside, listed with a slash at the end, can't be committed.
            new_files = sorted(
                name for name in untracked_files(repo_dir) - private if not name.endswith("/")
            )
            if commit_fixes(repo_dir, new_files):
                actions.append("fixed failing checks")

        print("  Pushing...")
        if not force_push(pr.branch, repo_dir):
            print("  Push failed.")
            post_pr_comment(
                pr_number,
                cfg.repo,
                f"{COMMENT_PREFIX} Failed — force push to `{pr.branch}` was rejected.",
            )
            restore_main(repo_dir, cfg)
            return False

        summary = ", ".join(actions) if actions else "verified clean"
        post_pr_comment(
            pr_number,
            cfg.repo,
            f"{COMMENT_PREFIX} Successfully {summary}. CI should pass now.",
        )
        print(f"  PR #{pr_number} fixed and pushed.")
        restore_main(repo_dir, cfg)
        return True
    except Exception as exc:
        post_pr_comment(
            pr_number,
            cfg.repo,
            f"{COMMENT_PREFIX} Failed — unexpected error: {exc}",
        )
        restore_main(repo_dir, cfg)
        return False

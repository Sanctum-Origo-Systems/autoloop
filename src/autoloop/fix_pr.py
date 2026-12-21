"""Fix a broken PR: merge conflicts, stale base, lint failures, or test failures.

Detects what's wrong with a PR and applies the appropriate fix:
- Stale base: rebase on main, push
- Merge conflicts: rebase, Claude resolves conflicts, push
- Lint/format failures: run ruff fix + format, commit, push
- Test failures: Claude fixes the code, verify, commit, push
- Review findings: Claude addresses them, even when checks are green
- Combinations: rebase first, then fix checks
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from autoloop.config import default_branch_name, default_branch_ref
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

After resolving, stage the fixed files with `git add` and do NOT commit —
the rebase will continue automatically.
"""

COMMENT_PREFIX = "**AutoLoop Fix-PR:**"

FIX_CHECKS_PROMPT = """\
This PR branch has failing checks after rebasing on main. Fix the issues
described below. Do not change the intent of the code — only fix what's broken.

Failing checks:
{errors}
{findings}
After fixing, run `{verify_cmd}` and `{lint_cmd}` to confirm everything passes.
Stage and commit the fixes with message: "{commit_msg}"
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


def _get_unmerged_files(repo_dir: Path) -> list[str]:
    """Get files with unresolved merge conflicts from git status."""
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    files = []
    for line in result.stdout.splitlines():
        if line[:2] in ("UU", "AA", "UD", "DU"):
            files.append(line[3:].strip())
    return files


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

    combined = result.stdout + result.stderr
    conflicting = _parse_conflicting_files(combined)
    if not conflicting:
        conflicting = _get_unmerged_files(repo_dir)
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


def continue_rebase(repo_dir: Path, max_rounds: int = 10) -> bool:
    """Continue the rebase after conflict resolution.

    Handles multi-commit rebases where each commit may need a continue.
    Returns False if unresolved conflicts remain or max_rounds exceeded.
    """
    for _ in range(max_rounds):
        result = subprocess.run(
            ["git", "rebase", "--continue"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            env={**os.environ, "GIT_EDITOR": "true"},
        )
        if result.returncode == 0:
            return True
        if _get_unmerged_files(repo_dir):
            return False
        rebase_dir = repo_dir / ".git" / "rebase-merge"
        if not rebase_dir.exists():
            return True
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


def commit_fixes(repo_dir: Path) -> bool:
    """Stage all changes and commit."""
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, capture_output=True)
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
        ["gh", "pr", "comment", str(pr_number), "--repo", repo, "--body", message],
        capture_output=True,
    )


def abort_rebase(repo_dir: Path) -> None:
    """Abort an in-progress rebase."""
    subprocess.run(["git", "rebase", "--abort"], cwd=repo_dir, capture_output=True)


def restore_main(repo_dir: Path, cfg: AutoLoopConfig) -> None:
    """Return to the default branch."""
    subprocess.run(["git", "checkout", default_branch_name(cfg)], cwd=repo_dir, capture_output=True)


def _handle_rebase(cfg: AutoLoopConfig, repo_dir: Path) -> bool:
    """Rebase on main, resolving conflicts if needed. Returns True on success."""
    clean, conflicting_files = rebase_on_main(repo_dir, cfg)

    if clean:
        print("  Rebased cleanly (no conflicts).")
        return True

    if not conflicting_files:
        print("  Rebase failed but no conflicting files detected. Aborting.")
        abort_rebase(repo_dir)
        return False

    print(f"  Conflicts in {len(conflicting_files)} file(s): {', '.join(conflicting_files)}")
    print("  Resolving with Claude...")

    if not resolve_conflicts_with_claude(conflicting_files, cfg, repo_dir):
        print("  Claude could not resolve all conflicts. Aborting.")
        abort_rebase(repo_dir)
        return False

    if not continue_rebase(repo_dir):
        print("  Rebase --continue failed. Aborting.")
        abort_rebase(repo_dir)
        return False

    print("  Conflicts resolved.")
    return True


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
            if not _handle_rebase(cfg, repo_dir):
                msg = f"{COMMENT_PREFIX} Failed — could not rebase branch `{pr.branch}` on main."
                if pr.has_conflicts:
                    msg += " Merge conflicts could not be resolved automatically."
                post_pr_comment(pr_number, cfg.repo, msg)
                restore_main(repo_dir, cfg)
                return False
            actions.append(
                "resolved merge conflicts and rebased on main"
                if pr.has_conflicts
                else "rebased on main"
            )

        print("  Running checks...")
        if not _handle_checks(cfg, repo_dir, findings):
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
            commit_fixes(repo_dir)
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

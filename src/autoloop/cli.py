"""CLI entry point for autoloop."""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from autoloop import __version__
from autoloop.config import REVIEW_DEPTHS, exit_on_config_error

if TYPE_CHECKING:
    from autoloop.config import RepoContext


def _positive_int(value: str) -> int:
    """argparse type: an integer of at least 1."""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from None
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {number}")
    return number


def _add_build_options(parser: argparse.ArgumentParser) -> None:
    """Add the options that `implement` and `run` share."""
    parser.add_argument("--require-design", action="store_true", help="Require design review first")
    parser.add_argument(
        "--auto-fix",
        action="store_true",
        help="Automatically fix PR review findings, with up to max-pr-review-rounds fixes",
    )
    parser.add_argument(
        "--max-pr-review-rounds",
        type=_positive_int,
        default=None,
        metavar="N",
        help="Max fixes with --auto-fix, each after a failed review; the last fix is reviewed "
        "too (at least 1; default: 3, from config)",
    )
    parser.add_argument(
        "--max-parallel",
        type=_positive_int,
        default=1,
        metavar="N",
        help="Build up to N independent issues at the same time, with worktree isolation "
        "(default: 1)",
    )


# The order of `autoloop --help` and docs/commands.md. Every command is in exactly one group.
COMMAND_GROUPS = {
    "Every day": ("setup", "triage", "run", "status", "doctor"),
    "By hand": ("implement", "review-pr", "fix-pr", "plan", "prune", "upgrade"),
    "Reports": ("eval", "jev-report"),
    "Used by workflows": ("auto-close-parent", "review-queue"),
    "Other": ("init", "preflight", "version"),
}


class _GroupedHelpFormatter(argparse.HelpFormatter):
    """List the commands by group. argparse itself has no groups for subcommands."""

    def _format_action(self, action: argparse.Action) -> str:
        if not isinstance(action, argparse._SubParsersAction):
            return super()._format_action(action)
        lines = {c.dest: self._format_action(c) for c in self._iter_indented_subactions(action)}
        return "\n".join(
            f"  {title}:\n" + "".join(lines[name] for name in names)
            for title, names in COMMAND_GROUPS.items()
        )


def build_parser(origin_is_on_gitlab: bool = False):
    parser = argparse.ArgumentParser(
        prog="autoloop",
        formatter_class=_GroupedHelpFormatter,
        description="Config-driven AI pipeline for triaging and implementing GitHub issues",
    )
    parser.add_argument("--version", action="version", version=f"autoloop {__version__}")

    subparsers = parser.add_subparsers(dest="command", title="commands")

    # setup
    setup_parser = subparsers.add_parser(
        "setup", help="Add autoloop to this repo: detect what it needs and open a pull request"
    )
    setup_parser.add_argument("--repo", help="GitHub owner/repo (default: the origin remote)")
    setup_parser.add_argument(
        "--verify-cmd", metavar="COMMAND", help="Command that runs your tests (default: detected)"
    )
    setup_parser.add_argument(
        "--lint-cmd", metavar="COMMAND", help='Lint command (default: detected; "" for none)'
    )
    setup_parser.add_argument(
        "--test-pattern", metavar="GLOB", help="Glob that matches test files (default: detected)"
    )
    setup_parser.add_argument(
        "--reviewer", default="", help="GitHub username to assign pull requests to"
    )
    setup_parser.add_argument(
        "--dry-run", action="store_true", help="Only show the plan, even with --yes"
    )
    setup_parser.add_argument(
        "--yes",
        action="store_true",
        help="Never ask; stop with exit code 2 if something is unclear",
    )

    # init
    init_parser = subparsers.add_parser(
        "init", help="Write autoloop's files into this folder, without opening a pull request"
    )
    if origin_is_on_gitlab:
        init_parser.add_argument("--repo", help="GitLab group/name (default: the origin remote)")
    else:
        init_parser.add_argument("--repo", required=True, help="GitHub owner/repo")
    host = "GitLab" if origin_is_on_gitlab else "GitHub"
    init_parser.add_argument("--reviewer", default="", help=f"{host} username for PR reviews")
    init_parser.add_argument(
        "--verify-cmd", default="uv run pytest", help="Verify command (default: uv run pytest)"
    )
    init_parser.add_argument("--dry-run", action="store_true", help="Preview without running")
    init_parser.add_argument("--skip-labels", action="store_true", help="Skip label creation")
    init_parser.add_argument(
        "--test-pattern",
        default=None,
        metavar="GLOB",
        help="Test file glob for test_pattern (default: inferred from --verify-cmd)",
    )
    init_parser.add_argument(
        "--force", action="store_true", help="Skip the repo-root and origin-remote checks"
    )

    # plan
    plan_parser = subparsers.add_parser("plan", help="Create issues from a spec file")
    plan_parser.add_argument("--from-spec", required=True, metavar="PATH", help="Spec file path")
    plan_parser.add_argument(
        "--skip",
        type=lambda s: [int(x) for x in s.split(",")],
        default=[],
        help="Enhancement numbers to skip (e.g. --skip 1,2)",
    )
    plan_parser.add_argument("--dry-run", action="store_true", help="Print without creating")

    # triage
    triage_parser = subparsers.add_parser("triage", help="Triage untriaged issues")
    triage_parser.add_argument("--issue", type=int, metavar="NUMBER", help="Specific issue number")
    triage_parser.add_argument(
        "--drain",
        action="store_true",
        help="Loop until no untriaged issues remain",
    )
    triage_parser.add_argument(
        "--max-rounds",
        type=int,
        default=None,
        metavar="N",
        help="Max drain rounds (default: 5)",
    )

    # implement
    impl_parser = subparsers.add_parser("implement", help="Implement top ready issue")
    impl_parser.add_argument("--issue", type=int, metavar="NUMBER", help="Specific issue number")
    impl_parser.add_argument(
        "--max-issues",
        type=int,
        help="Max issues to attempt, each once per run (default: 1, or N with --max-parallel N)",
    )
    _add_build_options(impl_parser)
    impl_parser.add_argument(
        "--ignore-open-prs",
        action="store_true",
        help="With --issue, build without checking whether an open PR already closes the issue",
    )

    # run
    run_parser = subparsers.add_parser(
        "run", help="Build ready issues until nothing is left, and wait for merges in between"
    )
    _add_build_options(run_parser)
    run_parser.add_argument(
        "--stop",
        action="store_true",
        help="Let the `autoloop run` of this checkout finish its current build, and then end",
    )

    # status
    status_parser = subparsers.add_parser(
        "status", help="Show what needs you, what is running and what comes next"
    )
    status_parser.add_argument("--json", action="store_true", help="Print the same as JSON")

    # fix-pr
    fix_parser = subparsers.add_parser(
        "fix-pr", help="Fix a PR by rebasing on main and resolving conflicts"
    )
    fix_parser.add_argument("pr_number", type=int, help="PR number to fix")
    fix_parser.add_argument(
        "--findings-file",
        metavar="PATH",
        default=None,
        help="File of review findings for Claude to address, even when checks pass",
    )

    # review-pr
    review_parser = subparsers.add_parser(
        "review-pr", help="Review a PR (mutation gate + semantic review, no merge)"
    )
    review_parser.add_argument("pr_number", type=int, help="PR number to review")
    review_parser.add_argument(
        "--depth",
        choices=REVIEW_DEPTHS,
        default=None,
        help="Override review.depth: 'attack' also tries to break the PR, whether it is risky or not",
    )
    review_output = review_parser.add_mutually_exclusive_group()
    review_output.add_argument("--json", action="store_true", help="Output JSON result to stdout")
    review_output.add_argument(
        "--findings-json",
        action="store_true",
        help='Output {"success": ..., "findings": [...]} as JSON to stdout',
    )

    # auto-close-parent
    acp_parser = subparsers.add_parser(
        "auto-close-parent", help="Close parent issue when all sub-issues are done"
    )
    acp_parser.add_argument("pr_number", type=int, help="PR number to check")

    # review-queue
    subparsers.add_parser(
        "review-queue", help="Rebuild the Review Queue issue from live PR state (no Claude)"
    )

    # doctor
    doctor_parser = subparsers.add_parser("doctor", help="Run environment and config checks")
    doctor_parser.add_argument(
        "--live",
        action="store_true",
        help="Also run a paid claude -p probe that checks permission rules apply",
    )

    # preflight
    subparsers.add_parser("preflight", help="Run verify and lint commands on the current branch")

    # prune
    prune_parser = subparsers.add_parser(
        "prune", help="Remove worktrees and autoloop/* branches whose PRs are merged or closed"
    )
    prune_parser.add_argument(
        "--dry-run", action="store_true", help="Show what would be removed without removing it"
    )

    # upgrade
    upgrade_parser = subparsers.add_parser(
        "upgrade",
        help="Open a pull request with the changes this repo needs for the installed version",
    )
    upgrade_parser.add_argument(
        "--dry-run", action="store_true", help="Only show the preview, even with --yes"
    )
    upgrade_parser.add_argument(
        "--yes",
        action="store_true",
        help="Show the preview, then open the pull request without asking",
    )

    # eval
    eval_parser = subparsers.add_parser(
        "eval", help="Compute builder performance metrics from run history + PR data"
    )
    eval_parser.add_argument(
        "--compare",
        metavar="latest",
        const="latest",
        nargs="?",
        help="Compare current snapshot to the most recent saved snapshot",
    )
    eval_parser.add_argument(
        "--trend", action="store_true", help="Show metrics trend over all saved snapshots"
    )
    eval_parser.add_argument(
        "--output",
        choices=["json"],
        default=None,
        help="Output format: json for raw JSON to stdout",
    )
    eval_parser.add_argument(
        "--publish",
        action="store_true",
        help="Generate EVAL.md and commit to main",
    )
    eval_parser.add_argument(
        "--pr",
        action="store_true",
        help="With --publish, create a branch and PR instead of committing to main",
    )
    eval_parser.add_argument(
        "--force",
        action="store_true",
        help="With --publish, publish even when the metrics show no material change",
    )

    # jev-report
    jev_report_parser = subparsers.add_parser(
        "jev-report", help="Generate JEV calibration report from decision log"
    )
    jev_report_parser.add_argument(
        "--publish",
        action="store_true",
        help="Generate JEV.md and commit to main",
    )
    jev_report_parser.add_argument(
        "--pr",
        action="store_true",
        help="With --publish, create a branch and PR instead of committing to main",
    )
    jev_report_parser.add_argument(
        "--output",
        metavar="PATH",
        default=None,
        help="Without --publish, write the report to PATH instead of stdout",
    )

    # version (also accessible via --version)
    subparsers.add_parser("version", help="Print installed version")

    return parser


@exit_on_config_error()
def main():
    from autoloop.gitlab import check_before_run, prepare, read_origin, refuse_other_settings

    origin = read_origin(Path.cwd()) if sys.argv[1:2] == ["init"] else ("", "")
    parser = build_parser(origin_is_on_gitlab="gitlab" in origin[0])
    args = parser.parse_args()

    if args.command is None:
        parser.print_help()
        sys.exit(1)

    if args.command == "version":
        print(f"autoloop {__version__}")
        return

    if args.command == "implement" and args.ignore_open_prs and args.issue is None:
        parser.error("--ignore-open-prs requires --issue")

    from autoloop.config import RepoContext, load_config
    from autoloop.interrupt import exit_on_signals

    asks_gitlab = prepare(args.command, Path.cwd())

    if args.command == "run" and args.stop:
        from autoloop.run_loop import request_stop

        # Also from a folder further down, and with an autoloop.toml that can't be read.
        here = Path.cwd()
        folders = [f for f in (here, *here.parents) if (f / "autoloop.toml").exists()]
        request_stop(RepoContext(folders[0] if folders else here))
        return

    # setup and upgrade don't use it here, and creating a RepoContext can copy history files.
    needs_ctx = args.command not in ("init", "setup", "status", "upgrade")
    # Loaded before the RepoContext, which runs git, so that a config without a valid repo stops
    # the command before anything else happens. doctor reports that as a failed check instead.
    cfg = load_config() if needs_ctx and args.command != "doctor" else None
    if asks_gitlab and args.command in ("implement", "run", "review-pr", "fix-pr"):
        refuse_other_settings(cfg)
        if args.command != "run":  # that one checks it before each build
            depth = getattr(args, "depth", None) or cfg.review_depth
            with exit_on_signals():
                check_before_run(args.command, cfg.repo, Path.cwd(), attacks=depth == "attack")
    ctx = RepoContext(repo_dir=Path.cwd()) if needs_ctx else None

    if args.command == "init":
        from autoloop.init import run_init

        run_init(
            origin[1] if args.repo is None else args.repo,
            args.reviewer,
            args.verify_cmd,
            dry_run=args.dry_run,
            skip_labels=args.skip_labels,
            test_pattern=args.test_pattern,
            force=args.force,
            **({"on_gitlab": True} if asks_gitlab else {}),
        )

    elif args.command == "plan":
        from autoloop.create_issue import create_issues_from_spec
        from autoloop.implement_issue import detect_active_claude_session

        session_detected = detect_active_claude_session(cfg.project_dir)
        if session_detected is True:
            print(
                "Active Claude Code session detected in this directory.\n"
                "Close it, or move the Claude Code session to a parent folder."
            )
            sys.exit(1)
        create_issues_from_spec(ctx, args.from_spec, skip=args.skip, cfg=cfg, dry_run=args.dry_run)

    elif args.command == "triage":
        from autoloop.triage_issues import main as triage_main

        triage_main(ctx, issue=args.issue, drain=args.drain, max_rounds=args.max_rounds, cfg=cfg)

    elif args.command == "implement":
        import autoloop.implement_issue as impl

        if args.max_pr_review_rounds is not None:
            cfg.max_pr_review_rounds = args.max_pr_review_rounds
        impl.cfg = cfg
        impl.main(
            ctx,
            issue=args.issue,
            max_issues=args.max_parallel if args.max_issues is None else args.max_issues,
            require_design=args.require_design,
            auto_fix=args.auto_fix,
            ignore_open_prs=args.ignore_open_prs,
            max_parallel=args.max_parallel,
        )

    elif args.command == "run":
        from autoloop.run_loop import run

        if args.max_pr_review_rounds is not None:
            cfg.max_pr_review_rounds = args.max_pr_review_rounds
        options = {"require_design": args.require_design, "auto_fix": args.auto_fix}
        sys.exit(run(ctx, cfg, max_parallel=args.max_parallel, **options))

    elif args.command == "status":
        sys.exit(_show_status(args.json))

    elif args.command == "fix-pr":
        from autoloop.implement_issue import detect_active_claude_session

        findings = None
        if args.findings_file is not None:
            try:
                findings = Path(args.findings_file).read_text()
            except (OSError, UnicodeDecodeError) as exc:
                print(f"Could not read findings file {args.findings_file}: {exc}", file=sys.stderr)
                sys.exit(1)

        if cfg.implement_isolation != "worktree":
            session_detected = detect_active_claude_session(cfg.project_dir)
            if session_detected is True:
                print(
                    "Active Claude Code session detected in this directory.\n"
                    "Close it, or move the Claude Code session to a parent folder."
                )
                sys.exit(1)
        _refuse_outside_pr(cfg, args.pr_number)
        from autoloop.fix_pr import fix_pr

        success = fix_pr(ctx, args.pr_number, cfg, findings=findings)
        if not success:
            sys.exit(1)

    elif args.command == "review-pr":
        from autoloop.implement_issue import detect_active_claude_session

        if cfg.implement_isolation != "worktree":
            session_detected = detect_active_claude_session(cfg.project_dir)
            if session_detected is True:
                print(
                    "Active Claude Code session detected in this directory.\n"
                    "Close it, or move the Claude Code session to a parent folder."
                )
                sys.exit(1)
        _refuse_outside_pr(cfg, args.pr_number)
        if args.depth is not None:
            cfg.review_depth = args.depth
        repo_dir = ctx.repo_dir
        if cfg.implement_isolation == "worktree":
            pr_head = subprocess.run(
                [
                    "gh",
                    "pr",
                    "view",
                    str(args.pr_number),
                    "--repo",
                    cfg.repo,
                    "--json",
                    "headRefName",
                ],
                capture_output=True,
                text=True,
            )
            if pr_head.returncode == 0:
                try:
                    branch_name = json.loads(pr_head.stdout)["headRefName"]
                    from autoloop.fix_pr import checkout_branch, ensure_pr_worktree

                    repo_dir = ensure_pr_worktree(ctx, branch_name)
                    checkout_branch(branch_name, repo_dir)
                except (json.JSONDecodeError, KeyError):
                    pass
        must_attack = args.depth == "attack"
        result = review_pr(args.pr_number, cfg, repo_dir=repo_dir, ctx=ctx, must_attack=must_attack)
        if args.json:
            json.dump(result, sys.stdout)
            print()
        elif args.findings_json:
            json.dump({"success": result["success"], "findings": result["findings"]}, sys.stdout)
            print()
        if not result["success"]:
            sys.exit(1)

    elif args.command == "auto-close-parent":
        from autoloop.auto_close_parent import check_and_close_parent

        result = check_and_close_parent(ctx, args.pr_number, cfg=cfg)
        if result:
            print(f"Closed parent issue #{result}")
        else:
            print("No parent issue to close.")

    elif args.command == "review-queue":
        from autoloop.review_queue import refresh_review_queue

        refresh_review_queue(cfg)

    elif args.command == "eval":
        from autoloop.eval import main as eval_main

        eval_main(
            compare=args.compare,
            trend=args.trend,
            repo=cfg.repo,
            ctx=ctx,
            output=args.output,
            publish=args.publish,
            pr=args.pr,
            force=args.force,
            auto_merge_edit_rate_threshold=cfg.auto_merge_edit_rate_threshold,
            auto_merge_success_threshold=cfg.auto_merge_success_threshold,
            auto_merge_volume_floor=cfg.auto_merge_volume_floor,
            auto_merge_promotion_level=cfg.auto_merge_promotion_level,
            eval_min_n=cfg.eval_min_n,
            fixup_window_days=cfg.fixup_window_days,
            fixup_ignore=cfg.fixup_ignore,
            module_prefixes=cfg.module_prefixes,
            cfg=cfg,
        )

    elif args.command == "jev-report":
        from autoloop.jev_report import main as jev_report_main

        jev_report_main(
            ctx=ctx,
            publish=args.publish,
            pr=args.pr,
            gate_low=cfg.jev_gate_low,
            gate_high=cfg.jev_gate_high,
            bands=cfg.jev_bands,
            output=args.output,
            cfg=cfg,
        )

    elif args.command == "doctor":
        from autoloop.doctor import get_checks, run_checks

        results = run_checks(get_checks(ctx, live=args.live))
        if any(not r.passed for r in results):
            sys.exit(1)

    elif args.command == "preflight":
        from autoloop.preflight import check_ready_issue_sizes, run_preflight

        results = run_preflight(cfg, ctx)
        size_warning = check_ready_issue_sizes(cfg)
        if size_warning:
            print(f"  {size_warning}")
        any_failed = False
        for name, result in results.items():
            if result["skipped"]:
                print(f"  {name}: skipped")
                continue
            status = "pass" if result["passed"] else "FAIL"
            print(f"  {name}: {status} ({result['elapsed']:.2f}s)")
            if not result["passed"]:
                any_failed = True
                print(result["output"])
        sys.exit(1 if any_failed else 0)

    elif args.command == "prune":
        from autoloop.prune import main as prune_main

        sys.exit(prune_main(ctx, cfg, dry_run=args.dry_run))

    elif args.command == "setup":
        from autoloop.setup_repo import Options, run_setup

        options = Options(
            repo=args.repo,
            verify_cmd=args.verify_cmd,
            lint_cmd=args.lint_cmd,
            test_pattern=args.test_pattern,
            reviewer=args.reviewer,
            dry_run=args.dry_run,
            yes=args.yes,
        )
        sys.exit(run_setup(Path.cwd(), options))

    elif args.command == "upgrade":
        from autoloop.upgrade import run_upgrade

        sys.exit(run_upgrade(Path.cwd(), dry_run=args.dry_run, yes=args.yes))


def _run_jev_shadow(
    *,
    cfg,
    pr_number: int,
    linked_issue: int | None,
    pr_title: str,
    issue_body: str,
    diff: str,
    review_passed: bool,
    review_feedback: str,
    ctx: RepoContext,
) -> None:
    """Fire the Jev auto-merge shadow call and log the result to ctx.data_dir.

    ctx is the main checkout's context, never one derived from a worktree.
    Failures are swallowed so they never affect the review outcome.
    """
    from autoloop.jev import should_auto_merge
    from autoloop.jev_log import log_decision

    issue_text = f"Title: {pr_title}\n\nBody:\n{issue_body}"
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
        "issue": linked_issue or 0,
        "pr": pr_number,
        "jev_call": jev_result if jev_error is None else {"error": jev_error},
        "incumbent_call": {"approved": review_passed, "feedback": review_feedback},
        "outcome": "incumbent",
        "ttft": round((jev_result or {}).get("latency", latency), 3),
        "cost": (jev_result or {}).get("cost", 0.0),
        "timestamp": datetime.now(UTC).isoformat(),
    }
    try:
        log_decision(record, ctx, cfg)
    except Exception:
        logging.exception("Failed to log Jev auto-merge decision")


def _refuse_outside_pr(cfg, pr_number: int) -> None:
    """Exit unless the pull request comes from a branch of the configured repo."""
    from autoloop.gitlab import say
    from autoloop.repo_pr import outside_pr_problem

    if problem := outside_pr_problem(cfg, pr_number):
        print(
            f"{problem}, and this command would run its code on your machine.\n"
            + say("Review it by hand instead, for example on GitHub."),
            file=sys.stderr,
        )
        sys.exit(1)


def review_pr(
    pr_number,
    cfg,
    repo_dir: Path | None = None,
    ctx: RepoContext | None = None,
    *,
    must_attack: bool = False,
):
    """Review a PR: checkout, run mutation gate + semantic review, post findings.

    Never merges. Applies needs-human label on failure.
    Restores the previous branch after review.
    Review rows are logged to ctx.data_dir; ctx is the main checkout's context, so
    pass it explicitly when repo_dir is a worktree.
    Returns a dict with keys: success, cost_usd, input_tokens, output_tokens,
    cache_read_tokens, cache_creation_tokens, findings (the reviewer's parsed issues), and
    attack (its result) if review.depth is "attack" and the review itself passed.
    With must_attack, a change without a recognized risk is attacked too.
    Raises SystemicError, and leaves the PR alone, if there is no review because Claude or GitHub
    can't be reached.
    """
    import autoloop.implement_issue as impl
    from autoloop.claude_runner import run_claude
    from autoloop.config import RepoContext, SystemicError
    from autoloop.gitlab import say
    from autoloop.redact import clean_output, code_block, publishable
    from autoloop.shell import wait_for_git_lock

    cwd = repo_dir or Path.cwd()
    if ctx is None:
        ctx = RepoContext(cwd)
    impl.cfg = cfg
    start_time = time.time()

    def stop(reason: str, cost_usd: float = 0) -> NoReturn:
        impl.log_run(
            issue_number=0,
            success=False,
            attempts=1,
            duration=time.time() - start_time,
            cost_usd=cost_usd,
            run_type="review",
            pr_number=pr_number,
            ctx=ctx,
            model=cfg.review_model,
        )
        raise SystemicError(clean_output(reason).strip())

    def read_diff(*options: str) -> str:
        result = subprocess.run(
            ["gh", "pr", "diff", str(pr_number), "--repo", cfg.repo, *options],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            stop(say(f"Failed to get the diff of PR #{pr_number}: ") + f"{result.stderr}")
        return result.stdout

    original_branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        cwd=cwd,
    ).stdout.strip()

    from autoloop.prune import clear_local_branch, pr_commits

    # Clear any stale local branch before checkout to avoid conflicts
    # when the local branch exists with different commits than the remote.
    pr_head = subprocess.run(
        ["gh", "pr", "view", str(pr_number), "--repo", cfg.repo]
        + ["--json", "headRefName,headRefOid,commits"],
        capture_output=True,
        text=True,
    )
    if pr_head.returncode == 0:
        try:
            pr = json.loads(pr_head.stdout)
            clear_local_branch(pr["headRefName"], pr_commits(pr), ctx, cfg)
        except (json.JSONDecodeError, KeyError):
            pass
    subprocess.run(["git", "fetch", "origin"], capture_output=True, cwd=cwd)

    checkout = wait_for_git_lock(
        subprocess.run,
        ["gh", "pr", "checkout", str(pr_number), "--repo", cfg.repo],
        capture_output=True,
        cwd=cwd,
    )
    if checkout.returncode != 0:
        stop(say(f"Failed to checkout PR #{pr_number}: ") + f"{checkout.stderr}")
    # Read before the review: a commit that comes later must not count as reviewed.
    reviewed_sha = impl._get_commit_sha("HEAD", cwd) if cfg.has_merge_rules else None

    try:
        pr_view = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                str(pr_number),
                "--repo",
                cfg.repo,
                "--json",
                "headRefName,title,body",
            ],
            capture_output=True,
            text=True,
        )
        if pr_view.returncode != 0:
            stop(say(f"Failed to get PR #{pr_number} info: ") + f"{pr_view.stderr}")

        pr_data = json.loads(pr_view.stdout)
        branch = pr_data["headRefName"]
        body = pr_data.get("body", "") or ""

        # issue_body falls back to the PR description for issue-type detection and Jev,
        # but the review prompt only ever labels the real issue as the issue.
        issue_body = body
        issue_section = None
        missing_issue_reason = say("no linked issue found in the PR title or description")
        linked_issue = impl.extract_linked_issue_number(pr_data.get("title", ""), body)
        if linked_issue:
            missing_issue_reason = f"fetching issue #{linked_issue} failed"
            issue_view = subprocess.run(
                [
                    "gh",
                    "issue",
                    "view",
                    str(linked_issue),
                    "--repo",
                    cfg.repo,
                    "--json",
                    "title,body",
                ],
                capture_output=True,
                text=True,
            )
            if issue_view.returncode == 0:
                try:
                    issue_data = json.loads(issue_view.stdout)
                except json.JSONDecodeError:
                    issue_data = None
                if isinstance(issue_data, dict):
                    issue_body = issue_data.get("body", "") or ""
                    issue_section = impl.format_issue_section(
                        linked_issue, issue_data.get("title", "") or "", issue_body
                    )
        missing_issue_note = ""
        if issue_section is None:
            issue_section = impl.format_missing_issue_section(missing_issue_reason)
            missing_issue_note = (
                f"\n\n**Note:** {impl.ISSUE_UNAVAILABLE_NOTE} ({missing_issue_reason}); "
                f"the semantic review checked {say('the diff and PR description')} only."
            )

        gate_passed, gate_errors = impl.verify_implementation(
            branch, issue_body=issue_body, title=pr_data.get("title", ""), repo_dir=repo_dir
        )

        diff = read_diff()
        changed_files = [f for f in read_diff("--name-only").strip().split("\n") if f]

        prompt = say(impl.REVIEW_PROMPT).format(
            issue_section=issue_section,
            pr_description_section=impl.format_pr_description_section(body),
            changed_files=impl.build_changed_files_manifest(changed_files),
            file_count=len(changed_files),
            diff=impl.truncate_review_diff(diff, cfg.diff_truncation),
        )
        result = run_claude(prompt, cfg.review_model, cfg.impl_timeout, repo_dir=repo_dir)
        if result.error:  # says nothing about the PR, so it gets no comment and no label
            stop(result.error, result.cost_usd)
        review_findings = []
        if result.success:
            review_passed, review_feedback = impl.parse_review_response(result.text)
            review_findings = impl.parse_review_findings(result.text)
        else:
            review_passed, review_feedback = (
                False,
                "Review call failed (timeout or non-zero exit).",
            )

        if cfg.jev_mode != "off":
            _run_jev_shadow(
                cfg=cfg,
                pr_number=pr_number,
                linked_issue=linked_issue,
                pr_title=pr_data.get("title", ""),
                issue_body=issue_body,
                diff=diff,
                review_passed=review_passed,
                review_feedback=review_feedback,
                ctx=ctx,
            )

        cost_line = (
            f"\n\n**Review cost:** ${result.cost_usd:.2f}, "
            f"tokens: {result.input_tokens:,} input / {result.output_tokens:,} output"
        )

        findings = []
        if not gate_passed:
            findings.append(f"**Mutation gate failed:**\n{code_block(gate_errors)}")
        if not review_passed:
            findings.append(f"**Semantic review failed:**\n{review_feedback}")

        elapsed = time.time() - start_time
        success = not findings

        if findings:
            comment = (
                impl.REVIEW_FAILURE_MARKER
                + "\n"
                + "\n\n".join(findings)
                + missing_issue_note
                + cost_line
            )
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
                capture_output=True,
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
                capture_output=True,
            )
        else:
            # On approval, review_feedback is the reviewer's one-line summary.
            summary = str(review_feedback or "").strip()
            summary_line = f"\n\n**Reviewer summary:** {summary}" if summary else ""
            from autoloop.would_merge import mark_review

            comment = (
                mark_review(pr_number, reviewed_sha, cwd, cfg)
                + "**Review passed:** mutation gate and semantic review both passed."
                + summary_line
                + missing_issue_note
                + cost_line
            )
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
                capture_output=True,
            )

        calls = [result]
        attack = None
        if success and cfg.review_depth == "attack":
            from autoloop.attack import NOT_ATTACKED, NOT_NEEDED, attack_pr, describe_attack

            attack_calls = []
            attack_start = time.time()
            try:
                outcome = attack_pr(pr_number, cfg, cwd, ctx, attack_calls, must_attack=must_attack)
            except SystemicError as exc:
                stop(str(exc), sum(call.cost_usd for call in calls + attack_calls))
            elapsed = time.time() - start_time
            calls += attack_calls
            attack = describe_attack([outcome.result], attack_calls, time.time() - attack_start)
            success = outcome.is_ok
            review_findings += [str(finding) for finding in outcome.findings]
            if outcome.result != NOT_NEEDED:
                earlier = "" if attack_calls else ", by an earlier attack on the same change"
                note = f"{outcome.result}{earlier}. See the comments of the {say('pull request')}."
            elif must_attack:
                success = False
                note = say("not attacked, because the pull request changes nothing.")
            else:
                command = f"autoloop review-pr {pr_number} --depth attack"
                note = f"{NOT_ATTACKED}. To attack it anyway, run `{command}`."
            print(f"Attack review: {note}", file=sys.stderr)

        totals = {
            name: sum(getattr(call, name) for call in calls)
            for name in (
                *("cost_usd", "input_tokens", "output_tokens"),
                *("cache_read_tokens", "cache_creation_tokens"),
            )
        }
        impl.log_run(
            issue_number=0,
            success=success,
            attempts=1,
            duration=elapsed,
            **totals,
            run_type="review",
            pr_number=pr_number,
            ctx=ctx,
            model=cfg.review_model,
            attack=attack,
        )

        if success:
            subprocess.run(
                [
                    "gh",
                    "pr",
                    "edit",
                    str(pr_number),
                    "--repo",
                    cfg.repo,
                    "--remove-label",
                    "needs-human",
                ],
                capture_output=True,
            )

        return {
            "success": success,
            **totals,
            "findings": review_findings,
            **({"attack": attack["results"][-1]} if attack else {}),
        }
    finally:
        subprocess.run(
            ["git", "checkout", original_branch],
            capture_output=True,
            cwd=cwd,
        )


def _show_status(as_json: bool = False) -> int:
    """Show what needs a person, what is running and what comes next. Return the exit code."""
    from autoloop.status import show_status

    return show_status(Path.cwd(), as_json)


if __name__ == "__main__":
    main()

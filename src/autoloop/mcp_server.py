"""MCP server for remote control of the autoloop build pipeline.

Install with the mcp extra:
    uv tool install "autoloop[mcp] @ git+https://github.com/Sanctum-Origo-Systems/autoloop@<tag>"

Configure in .mcp.json:
    {"mcpServers": {"autoloop-mcp": {"command": "uv", "args": ["run", "autoloop-mcp"]}}}
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path

from autoloop.config import RepoContext


def _make_context(repo_dir: str | None) -> RepoContext:
    """Construct a RepoContext from a caller-supplied repo_dir, defaulting to '.'."""
    return RepoContext(repo_dir or ".")


def _check_config(repo_dir: str | None) -> None:
    """Raise if the target repo's config can't be used, which the MCP client sees as an error.

    A detached run would report it too, but only in its log file. That is still where a missing
    autoloop.toml is reported.
    """
    from autoloop.config import load_config

    try:
        load_config(Path(repo_dir or ".") / "autoloop.toml")
    except FileNotFoundError:
        pass


def _refuse_gitlab(ctx: RepoContext, instead: str) -> None:
    """Raise if the repo is on GitLab. This process would ask GitHub about it."""
    from autoloop.gitlab import is_on_gitlab

    if is_on_gitlab(ctx.repo_dir):
        raise ValueError(f"This doesn't work with GitLab yet{instead}.")


def _parse_last_json(stdout: str) -> dict:
    """Parse the last JSON object line in *stdout*, skipping any leading non-JSON output.

    Raises ValueError if no line parses as a JSON object.
    """
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    raise ValueError("no JSON object found in output")


def _read_last_runs(ctx: RepoContext) -> tuple[dict | None, dict | None]:
    """Read the last implement and last review entries from the data-dir run history."""
    from autoloop.eval import load_run_history

    last_impl = None
    last_review = None
    for entry in reversed(load_run_history(ctx)):
        run_type = entry.get("type", "implement")
        if run_type == "review" and last_review is None:
            last_review = entry
        elif run_type != "review" and last_impl is None:
            last_impl = entry
        if last_impl and last_review:
            break
    return last_impl, last_review


def _format_remaining(seconds: float) -> str:
    """Format a time-remaining duration like '12h 44min' (or '3d 2h 5min')."""
    total_min = max(int(seconds // 60), 0)
    days, rem = divmod(total_min, 24 * 60)
    hours, minutes = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}min"
    if hours:
        return f"{hours}h {minutes}min"
    return f"{minutes}min"


def _parse_systemd_timestamp(value: str) -> datetime | None:
    """Parse a systemd timestamp like 'Tue 2026-10-27 09:00:00 UTC' as a UTC datetime.

    The caller runs systemctl with TZ=UTC, so the wall-clock part is UTC.
    """
    parts = value.split()
    if len(parts) < 3:
        return None
    try:
        dt = datetime.strptime(f"{parts[1]} {parts[2]}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC)


def _get_timer_info(prefix: str = "autoloop", now: datetime | None = None) -> dict[str, str]:
    """Return next-run info for the active triage and implement timers with the given prefix.

    Queries each timer's properties with `systemctl --user show`. Timers that don't
    exist, are inactive, or have no next elapse time are left out.
    """
    now = now or datetime.now(UTC)
    env = {**os.environ, "TZ": "UTC"}
    timers = {}
    for kind in ("triage", "implement"):
        try:
            result = subprocess.run(
                [
                    "systemctl",
                    "--user",
                    "show",
                    f"{prefix}-{kind}.timer",
                    "-p",
                    "NextElapseUSecRealtime",
                    "-p",
                    "ActiveState",
                ],
                capture_output=True,
                text=True,
                env=env,
            )
        except FileNotFoundError:
            return {}
        if result.returncode != 0:
            continue
        props = {}
        for line in result.stdout.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                props[key.strip()] = value.strip()
        if props.get("ActiveState") != "active":
            continue
        next_run = _parse_systemd_timestamp(props.get("NextElapseUSecRealtime", ""))
        if next_run is None:
            continue
        remaining = _format_remaining((next_run - now).total_seconds())
        timers[kind] = f"{next_run:%Y-%m-%d %H:%M} UTC (in {remaining})"
    return timers


def _is_process_running(name: str) -> bool:
    """Check if a process matching the given command name is running."""
    try:
        result = subprocess.run(
            ["pgrep", "-f", name],
            capture_output=True,
            text=True,
        )
        return result.returncode == 0
    except FileNotFoundError:
        return False


_spawned: list[subprocess.Popen] = []


def _spawn_log_path(cmd: list[str], cwd: str | None) -> Path:
    """Return the log file path for a spawned run under the target repo's data dir."""
    ctx = _make_context(cwd)
    command = cmd[1] if cmd[0] == "autoloop" and len(cmd) > 1 else Path(cmd[0]).name
    # Microseconds keep two runs of the same command started in one second apart.
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    return ctx.data_dir / "mcp-runs" / f"{stamp}-{command}.log"


def _spawn(cmd: list[str], cwd: str | None = None) -> Path:
    """Start a detached subprocess without blocking, logging its output; reap it on exit.

    Returns the path of the log file that receives the child's stdout and stderr.
    """
    log_path = _spawn_log_path(cmd, cwd)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    _spawned[:] = [p for p in _spawned if p.returncode is None]
    _spawned.append(proc)
    threading.Thread(target=proc.wait, daemon=True).start()
    return log_path


def main():
    try:
        from fastmcp import FastMCP
    except ImportError:
        from autoloop import __version__
        from autoloop.upgrade_workflow import AUTOLOOP_REPO, parse_version

        tag = f"v{__version__}" if parse_version(__version__) else "<tag>"
        address = f"https://github.com/{AUTOLOOP_REPO}@{tag}"
        print("MCP server requires the 'fastmcp' package. Install with:")
        # Not just the name: on PyPI, `autoloop` is another project.
        print(f'  uv tool install --force "autoloop[mcp] @ git+{address}"')
        raise SystemExit(1)

    server = FastMCP("autoloop-mcp")

    @server.tool()
    def autoloop_implement(
        issue: int | None = None,
        max_issues: int = 1,
        auto_fix: bool = False,
        max_pr_review_rounds: int = 3,
        repo_dir: str | None = None,
    ) -> str:
        """Trigger autoloop implementation. Starts async, returns immediately.

        Args:
            issue: Specific issue number to implement.
            max_issues: Maximum number of issues to implement.
            auto_fix: Enable auto-fix mode (rebase, lint-fix, re-review loop).
            max_pr_review_rounds: Max fixes when auto_fix is True, each after a failed review.
                The last fix is reviewed too. Must be at least 1.
            repo_dir: Target repository directory. Defaults to server's working directory.
        """
        # The detached CLI would refuse this too, but only in its log file.
        if auto_fix and max_pr_review_rounds < 1:
            return (
                f"Not started: max_pr_review_rounds must be at least 1, got {max_pr_review_rounds}."
            )
        _check_config(repo_dir)

        cmd = ["autoloop", "implement"]
        if issue is not None:
            cmd.extend(["--issue", str(issue)])
        cmd.extend(["--max-issues", str(max_issues)])
        if auto_fix:
            cmd.append("--auto-fix")
            cmd.extend(["--max-pr-review-rounds", str(max_pr_review_rounds)])

        log_path = _spawn(cmd, cwd=repo_dir)

        if issue:
            msg = f"Started implementation of issue #{issue}"
        else:
            msg = f"Started implementation (max {max_issues} issue(s))"
        if auto_fix:
            msg += f" (auto-fix, max {max_pr_review_rounds} fix rounds)"
        return f"{msg}. Log: {log_path}"

    @server.tool()
    def autoloop_triage(
        drain: bool = False,
        max_rounds: int = 5,
        issue: int | None = None,
        repo_dir: str | None = None,
    ) -> str:
        """Trigger autoloop triage of untriaged issues.

        Args:
            drain: Enable drain mode (loop until no untriaged issues remain).
            max_rounds: Max triage rounds when drain is True.
            issue: Specific issue number to triage.
            repo_dir: Target repository directory. Defaults to server's working directory.
        """
        _check_config(repo_dir)

        cmd = ["autoloop", "triage"]
        if drain:
            cmd.append("--drain")
            cmd.extend(["--max-rounds", str(max_rounds)])
        if issue is not None:
            cmd.extend(["--issue", str(issue)])

        log_path = _spawn(cmd, cwd=repo_dir)

        if issue is not None:
            msg = f"Started triage of issue #{issue}"
        elif drain:
            msg = f"Started triage run (drain mode, max {max_rounds} rounds)"
        else:
            msg = "Started triage run"
        return f"{msg}. Log: {log_path}"

    @server.tool()
    def autoloop_fix_pr(pr_number: int, repo_dir: str | None = None) -> str:
        """Fix a PR by rebasing on main and resolving any merge conflicts.

        Args:
            pr_number: The PR number to fix.
            repo_dir: Target repository directory. Defaults to server's working directory.
        """
        _check_config(repo_dir)
        log_path = _spawn(["autoloop", "fix-pr", str(pr_number)], cwd=repo_dir)
        return f"Started fix-pr for PR #{pr_number}. Log: {log_path}"

    @server.tool()
    async def autoloop_review_pr(pr_number: int, repo_dir: str | None = None) -> str:
        """Review a PR (mutation gate + semantic review, no merge).

        Returns the review result with cost information. Runs as a subprocess
        so it does not change the server's working directory.

        Args:
            pr_number: The PR number to review.
            repo_dir: Target repository directory. Defaults to server's working directory.
        """
        import asyncio

        from autoloop.config import load_config

        ctx = _make_context(repo_dir)
        cfg = load_config(path=ctx.repo_dir / "autoloop.toml")

        timeout = cfg.impl_timeout
        if cfg.review_depth == "attack":
            timeout += cfg.review_attack_timeout

        loop = asyncio.get_event_loop()
        try:
            result = await loop.run_in_executor(
                None,
                lambda: subprocess.run(
                    ["autoloop", "review-pr", str(pr_number), "--json"],
                    cwd=ctx.repo_dir,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                ),
            )
        except subprocess.TimeoutExpired:
            return f"Review of PR #{pr_number} timed out after {timeout}s."

        if result.returncode != 0:
            try:
                data = _parse_last_json(result.stdout)
                cost = data.get("cost_usd", 0)
                inp = data.get("input_tokens", 0)
                out = data.get("output_tokens", 0)
                return (
                    f"Review failed for PR #{pr_number}. "
                    f"Cost: ${cost:.2f}, tokens: {inp:,} input / {out:,} output."
                )
            except (json.JSONDecodeError, ValueError):
                snippet = (result.stdout or result.stderr or "")[:300].strip()
                error = snippet or "Review failed (no details available)"
                return f"Review failed for PR #{pr_number}: {error}"

        try:
            data = _parse_last_json(result.stdout)
        except (json.JSONDecodeError, ValueError):
            snippet = (result.stdout or result.stderr or "")[:300].strip()
            return f"Review of PR #{pr_number} completed but returned invalid output: {snippet}"

        status = "passed" if data.get("success") else "failed"
        is_skipped = data.get("attack") == "not-needed"
        note = " Nothing was attacked, because no risk was recognized." if is_skipped else ""
        cost = data.get("cost_usd", 0)
        inp = data.get("input_tokens", 0)
        out = data.get("output_tokens", 0)
        return (
            f"Review {status} for PR #{pr_number}.{note} "
            f"Cost: ${cost:.2f}, tokens: {inp:,} input / {out:,} output."
        )

    @server.tool()
    def autoloop_preflight(repo_dir: str | None = None) -> str:
        """Run preflight checks (verify and lint commands) on the current branch.

        Args:
            repo_dir: Target repository directory. Defaults to server's working directory.
        """
        _check_config(repo_dir)
        log_path = _spawn(["autoloop", "preflight"], cwd=repo_dir)
        return f"Started preflight checks. Log: {log_path}"

    @server.tool()
    def autoloop_status(repo_dir: str | None = None) -> str:
        """Check last run result, active runs, ready issue count, and next scheduled runs.

        Args:
            repo_dir: Target repository directory. Defaults to server's working directory.
        """
        from autoloop.config import load_config
        from autoloop.running import list_running_builds, name_issues

        ctx = _make_context(repo_dir)
        _refuse_gitlab(ctx, ". Run `autoloop status` in the repo's folder instead")
        parts = []
        cfg = load_config(path=ctx.repo_dir / "autoloop.toml")

        last_impl, last_review = _read_last_runs(ctx)
        if last_impl:
            status = "success" if last_impl["success"] else "failed"
            parts.append(
                f"Last implement: issue #{last_impl['issue']} — {status} — "
                f"${last_impl.get('cost_usd', 0):.2f} — {last_impl['timestamp']}"
            )
        if last_review:
            status = "success" if last_review["success"] else "failed"
            parts.append(
                f"Last review: PR #{last_review['pr_number']} — {status} — "
                f"${last_review.get('cost_usd', 0):.2f} — {last_review['timestamp']}"
            )
        if not last_impl and not last_review:
            parts.append("Last run: no history")

        lockfile = ctx.repo_dir / ".autoloop.lock"
        active = []
        builds = list_running_builds(ctx)
        if len(builds) > 1:
            active.append(f"implementation of {name_issues(b['issue'] for b in builds)}")
        elif builds or lockfile.exists():
            active.append("implementation")
        if _is_process_running("autoloop triage"):
            active.append("triage")
        parts.append(f"Active: {', '.join(active)}" if active else "Active: idle")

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
                "number",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            count = len(json.loads(result.stdout))
            parts.append(f"Ready issues: {count}")

        timers = _get_timer_info(cfg.timer_prefix)
        if timers:
            timer_strs = [f"{k}: {v}" for k, v in timers.items()]
            parts.append(f"Next scheduled: {', '.join(timer_strs)}")
        else:
            parts.append("Next scheduled: no scheduled timers found")

        return "\n".join(parts)

    @server.tool()
    def autoloop_eval(
        compare: bool = False,
        trend: bool = False,
        publish: bool = False,
        pr: bool = False,
        repo_dir: str | None = None,
    ) -> str:
        """Run eval to compute builder performance metrics from run history + PR data.

        Args:
            compare: Compare current snapshot to the most recent saved snapshot.
            trend: Show metrics trend over all saved snapshots.
            publish: Generate and commit EVAL.md to the repository.
            pr: With publish, create a branch and PR instead of committing to main.
            repo_dir: Target repository directory. Defaults to server's working directory.
        """
        from autoloop.eval import (
            compare_snapshots,
            compute_snapshot,
            enrich_pr_data_with_runs,
            fetch_pr_data,
            format_comparison,
            format_snapshot,
            format_trend,
            generate_eval_md,
            load_all_snapshots,
            load_latest_snapshot,
            load_run_history,
            save_snapshot,
        )

        ctx = _make_context(repo_dir)
        _refuse_gitlab(ctx, "")

        if trend:
            snapshots = load_all_snapshots(ctx)
            return format_trend(snapshots)

        repo = None
        cfg = None
        try:
            from autoloop.config import load_config

            cfg = load_config(path=ctx.repo_dir / "autoloop.toml")
            repo = cfg.repo
        except FileNotFoundError:
            pass

        runs = load_run_history(ctx)
        pr_data = fetch_pr_data(repo) if repo else []
        pr_data = enrich_pr_data_with_runs(pr_data, runs)
        module_prefixes = (cfg.module_prefixes or None) if cfg else None
        current = compute_snapshot(runs, pr_data, module_prefixes=module_prefixes)

        if compare:
            previous = load_latest_snapshot(ctx)
            if previous is None:
                save_snapshot(current, ctx)
                return "No previous snapshot to compare against.\n\n" + format_snapshot(current)
            comparison = compare_snapshots(previous, current)
            save_snapshot(current, ctx)
            return format_comparison(comparison)

        save_snapshot(current, ctx)
        result = format_snapshot(current)

        if publish:
            from autoloop.eval import _publish_via_pr

            snap_path = save_snapshot(current, ctx, published=True)
            all_snaps = load_all_snapshots(ctx)
            md_content = generate_eval_md(
                current,
                all_snaps,
                edit_rate_threshold=cfg.auto_merge_edit_rate_threshold if cfg else 0.05,
                success_threshold=cfg.auto_merge_success_threshold if cfg else 0.90,
                volume_floor=cfg.auto_merge_volume_floor if cfg else 10,
                promotion_level=cfg.auto_merge_promotion_level if cfg else "module",
                min_n=cfg.eval_min_n if cfg else 20,
            )
            md_path = ctx.repo_dir / "EVAL.md"
            md_path.write_text(md_content)
            date = current["date"]

            if pr:
                pr_msg = _publish_via_pr(ctx, snap_path, md_path, date, cfg)
                return result + f"\n\n{pr_msg}"
            else:
                repo_dir_str = str(ctx.repo_dir)
                try:
                    add = subprocess.run(
                        ["git", "add", str(snap_path), str(md_path)],
                        cwd=repo_dir_str,
                        capture_output=True,
                        text=True,
                    )
                except FileNotFoundError:
                    return result + "\n\nError: git not found."
                if add.returncode != 0:
                    return result + "\n\nError: git add failed."

                commit_msg = f"chore: update eval report ({date})"
                try:
                    commit = subprocess.run(
                        # `--only` leaves out what a person has staged, and keeps it staged.
                        ["git", "commit", "-m", commit_msg]
                        + ["--only", "--", str(snap_path), str(md_path)],
                        cwd=repo_dir_str,
                        capture_output=True,
                        text=True,
                    )
                except FileNotFoundError:
                    return result + "\n\nError: git not found."
                if commit.returncode != 0:
                    return result + "\n\nError: git commit failed."

                try:
                    push = subprocess.run(
                        ["git", "push"],
                        cwd=repo_dir_str,
                        capture_output=True,
                        text=True,
                    )
                except FileNotFoundError:
                    return result + "\n\nError: git not found."
                if push.returncode != 0:
                    stderr = push.stderr
                    if "rule violations" in stderr or "protected branch" in stderr:
                        return (
                            result + "\n\nError: push failed — branch protection is enabled."
                            "\nHint: use publish with pr=True to create a PR instead."
                        )
                    return result + f"\n\nError: git push failed.\n{stderr}"

                result += "\n\nEVAL.md generated and committed."

        return result

    server.run()


if __name__ == "__main__":
    main()

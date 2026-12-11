"""Preflight checks: run verify and lint commands, report results."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from autoloop.config import AutoLoopConfig, RepoContext


def _run_command(cmd: str, cwd: Path | None = None) -> dict:
    """Run a shell command and return result dict with passed, elapsed, output."""
    start = time.monotonic()
    result = subprocess.run(cmd, shell=True, capture_output=True, text=True, cwd=cwd)
    elapsed = time.monotonic() - start
    output = result.stdout + result.stderr
    return {
        "skipped": False,
        "passed": result.returncode == 0,
        "elapsed": elapsed,
        "output": output,
    }


def run_preflight(cfg: AutoLoopConfig, ctx: RepoContext | None = None) -> dict:
    """Run preflight checks and return results for each command."""
    cwd = ctx.repo_dir if ctx else None
    results = {}

    results["verify_cmd"] = _run_command(cfg.verify_cmd, cwd=cwd)

    if cfg.lint_command:
        results["lint_command"] = _run_command(cfg.lint_command, cwd=cwd)
    else:
        results["lint_command"] = {
            "skipped": True,
            "passed": False,
            "elapsed": 0.0,
            "output": "",
        }

    return results


def oversized_issue_numbers(issues: list[dict], limit: int) -> list[int]:
    """Return numbers of issues whose body is longer than *limit* characters."""
    if limit <= 0:
        return []
    return [i["number"] for i in issues if len(i.get("body") or "") > limit]


def fetch_ready_issues(cfg: AutoLoopConfig) -> list[dict]:
    """Fetch open issues labelled ready, or an empty list if gh fails."""
    try:
        proc = subprocess.run(
            [
                "gh",
                "issue",
                "list",
                "--repo",
                cfg.repo,
                "--state",
                "open",
                "--label",
                "ready",
                "--json",
                "number,body",
                "--limit",
                "100",
            ],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return []
    if proc.returncode != 0:
        return []
    try:
        issues = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    return issues if isinstance(issues, list) else []


def check_ready_issue_sizes(cfg: AutoLoopConfig) -> str:
    """Return a warning listing ready issues whose bodies exceed spec_truncation, or ""."""
    numbers = oversized_issue_numbers(fetch_ready_issues(cfg), cfg.spec_truncation)
    if not numbers:
        return ""
    refs = ", ".join(f"#{n}" for n in numbers)
    return (
        f"Warning: ready issue(s) over spec_truncation ({cfg.spec_truncation} chars): {refs}. "
        "Implementation will see a truncated spec."
    )

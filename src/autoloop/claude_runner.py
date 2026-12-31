"""Shared helper: invoke `claude -p` with JSON output and parse real usage."""

from __future__ import annotations

import json
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from autoloop.config import AutoLoopConfig, default_branch_ref
from autoloop.redact import clean_output
from autoloop.shell import run_command


@dataclass
class ClaudeResult:
    """Outcome of a single `claude -p` call with exact token and cost data."""

    text: str
    cost_usd: float
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    success: bool
    timed_out: bool = False
    permission_denials: list[dict] = field(default_factory=list)
    # Why the call failed, without secrets. "" if it succeeded, and also if it timed out.
    error: str = ""


def _fetch_main_settings(repo_dir: Path, cfg: AutoLoopConfig | None = None) -> str | None:
    """Return .claude/settings.json from origin/<default branch>, or None on failure.

    The default branch comes from *cfg*, or is detected in *repo_dir* when no
    config is given.
    """
    ref = default_branch_ref(cfg or AutoLoopConfig(project_dir=str(repo_dir)))
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_dir), "show", f"{ref}:.claude/settings.json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    if result.returncode != 0:
        return None
    try:
        json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        return None
    return result.stdout


def run_claude(
    prompt: str,
    model: str,
    timeout: int,
    *,
    repo_dir: Path | None = None,
    cfg: AutoLoopConfig | None = None,
    env: dict[str, str] | None = None,
) -> ClaudeResult:
    """Run `claude -p` with JSON output and parse the response.

    When repo_dir is set, fetches .claude/settings.json from origin/<default
    branch> (resolved from cfg, else detected in repo_dir) and passes it via
    --settings so allow/deny rules apply in untrusted worktrees. *env* replaces the environment.

    On a timeout or a signal, everything that Claude started is ended too.

    Returns ClaudeResult(success=False) without raising on a timeout, and with the reason in
    `error` if the call failed: a non-zero exit, or `"is_error": true` in the response, which is
    how Claude reports a usage limit or a failed login. Falls back to success=True with zeroed
    usage if the response is not valid JSON (e.g. plain text output).
    """
    settings_file: Path | None = None
    try:
        if repo_dir is not None:
            settings_content = _fetch_main_settings(repo_dir, cfg)
            if settings_content is not None:
                tmp = tempfile.NamedTemporaryFile(
                    mode="w", suffix=".json", prefix="autoloop-settings-", delete=False
                )
                tmp.write(settings_content)
                tmp.close()
                settings_file = Path(tmp.name)

        cmd = ["claude", "-p", "--model", model, "--output-format", "json"]
        if settings_file is not None:
            cmd.extend(["--settings", str(settings_file)])
        cmd.append(prompt)

        try:
            result = run_command(
                cmd,
                cwd=repo_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return ClaudeResult("", 0, 0, 0, 0, 0, success=False, timed_out=True)
        except OSError as exc:
            error = f"Claude couldn't be started: {clean_output(str(exc))}"
            return ClaudeResult("", 0, 0, 0, 0, 0, success=False, error=error)
    finally:
        if settings_file is not None:
            settings_file.unlink(missing_ok=True)

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        data = {"result": result.stdout}
    text, error = data.get("result") or "", ""
    if result.returncode != 0 or data.get("is_error"):
        # Without a `result`, the reason is in `errors`, or only in the kind of error.
        reason = text.strip() or "\n".join(map(str, data.get("errors") or [])) or result.stderr
        reason = clean_output(reason).strip()[-1000:] or data.get("subtype")
        error = f"Claude failed: {reason or f'exit code {result.returncode}'}"
        text = ""
    usage = data.get("usage") or {}
    return ClaudeResult(
        text=text,
        cost_usd=data.get("total_cost_usd") or 0,
        input_tokens=usage.get("input_tokens", 0),
        output_tokens=usage.get("output_tokens", 0),
        cache_read_tokens=usage.get("cache_read_input_tokens", 0),
        cache_creation_tokens=usage.get("cache_creation_input_tokens", 0),
        success=not error,
        permission_denials=data.get("permission_denials") or [],
        error=error,
    )


def extract_json_object(text: str, *keys: str, before: int | None = None) -> dict | None:
    """Return the first JSON object in *text* that has any of *keys*, or None.

    Accepts bare JSON, a fenced block and surrounding prose by decoding from every `{`,
    and never edits the text. Requiring a key skips stray objects in prose and the inner
    objects of a truncated reply. Only an object that starts before the index *before* counts.
    """
    decoder = json.JSONDecoder()
    idx = text.find("{", 0, before)
    while idx != -1:
        try:
            obj, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            end = idx + 1
        else:
            if any(key in obj for key in keys):
                return obj
        idx = text.find("{", end, before)
    return None

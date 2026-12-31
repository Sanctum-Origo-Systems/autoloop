from __future__ import annotations

import ast
import dataclasses
import json
import logging
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import autoloop.claude_runner as claude_runner
import autoloop.implement_issue as implement_issue
from autoloop import mutation
from autoloop.claude_runner import ClaudeResult
from autoloop.config import AutoLoopConfig, RepoContext
from autoloop.edits import UnsavedEditsError, stash_edits
from autoloop.implement_issue import (
    acquire_lock,
    build_branch_name,
    build_changed_files_manifest,
    build_pr_body,
    build_protected_changes_comment,
    build_timeout_comment,
    check_test_integrity,
    cleanup_merged_labels,
    cleanup_worktree_branch,
    collect_verification_errors,
    create_branch,
    create_pr,
    create_worktree_branch,
    design_gate,
    design_issue,
    design_required,
    detect_active_claude_session,
    detect_issue_type,
    EMPTY_BRANCH_DIAGNOSTIC,
    ensure_clean_main,
    ensure_worktree,
    extract_linked_issue_number,
    find_protected_changes,
    format_findings,
    format_issue_section,
    format_missing_issue_section,
    format_pr_description_section,
    get_issue_by_number,
    _get_last_review_comment,
    _get_own_pid_chain,
    _get_ppid_via_proc,
    _get_ppid_via_ps,
    has_design_comment,
    has_needs_design_label,
    implement,
    implement_single_issue,
    implement_targeted_issue,
    is_branch_empty,
    log_run,
    mutation_gate,
    NO_CONVENTIONS_NOTE,
    open_pr_block_reason,
    OpenPRLookupError,
    parent_issue_number,
    parse_and_strip_metric_targets,
    parse_dependency_numbers,
    parse_review_findings,
    parse_review_pr_findings,
    parse_review_response,
    post_in_progress_comment,
    post_timeout_failure,
    priority_rank,
    read_conventions,
    release_lock,
    reset_worktree_branch,
    resolve_working_dir,
    REVIEW_FAILURE_MARKER,
    review_implementation,
    REVIEW_PROMPT,
    run_auto_fix_loop,
    scan_test_integrity_violations,
    select_top_issue,
    strip_type_prefix,
    SystemicError,
    truncate_spec,
    try_auto_merge,
    unblock_ready_issues,
    wait_for_ci,
)
from autoloop.integrity import Finding, IntegrityReport
from autoloop.prune import PruneResult
from autoloop.shell import run_shell


@pytest.fixture(autouse=True)
def _stub_prune(monkeypatch):
    """Keep main() from running a real prune; prune tests patch this again to observe it."""
    monkeypatch.setattr(implement_issue, "prune", lambda ctx, cfg: PruneResult())


@pytest.fixture(autouse=True)
def _stub_refresh_review_queue(monkeypatch):
    """Keep main() and implement_targeted_issue() from calling gh to rebuild the queue."""
    monkeypatch.setattr(implement_issue, "refresh_review_queue", lambda cfg: None)


@pytest.fixture(autouse=True)
def _stub_open_pr_check(monkeypatch):
    """Let every issue be built; the open-PR tests restore the real check (#653)."""
    monkeypatch.setattr(implement_issue, "open_pr_block_reason", lambda number: None)


@pytest.fixture(autouse=True)
def _shell_via_subprocess_run(monkeypatch):
    """Send verify_cmd runs through subprocess.run, which most tests here replace with a fake.

    Tests of the real process handling patch `run_shell` back to `autoloop.shell.run_shell`.
    """
    monkeypatch.setattr(
        implement_issue, "run_shell", lambda cmd, **kw: subprocess.run(cmd, shell=True, **kw)
    )


@pytest.fixture(autouse=True)
def _no_stash(monkeypatch):
    """Most tests here fake git. A test with a real repo puts `stash_edits` back."""
    monkeypatch.setattr(implement_issue, "save_leftovers", lambda *args: "")
    monkeypatch.setattr(implement_issue, "stash_edits", lambda folder, target: "")
    monkeypatch.setattr(implement_issue, "check_can_switch", lambda folder, target: None)


def _test_cfg(**overrides):
    """Build an AutoLoopConfig with test defaults."""
    defaults = {
        "repo": "acme-corp/widget",
        "impl_model": "opus",
        "impl_timeout": 600,
        "test_timeout": 60,
        "pr_reviewer": "review-bot",
        "max_retries": 3,
        "verify_cmd": "echo ok",
        # Pinned so faked subprocess.run calls never see an origin/HEAD detection probe.
        "default_branch": "main",
        # Most tests here run in one folder, as in a person's own checkout.
        "implement_isolation": "off",
    }
    defaults.update(overrides)
    return AutoLoopConfig(**defaults)


def _claude_result(
    cost_usd=1.5,
    input_tokens=1000,
    output_tokens=200,
    cache_read_tokens=500,
    cache_creation_tokens=300,
    success=True,
    timed_out=False,
):
    return ClaudeResult(
        text="",
        cost_usd=cost_usd,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_creation_tokens=cache_creation_tokens,
        success=success,
        timed_out=timed_out,
    )


def _free_review():
    """A review ClaudeResult with zero cost and tokens, so it leaves run totals unchanged."""
    return _claude_result(
        cost_usd=0.0, input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_creation_tokens=0
    )


# --- Pure function tests: parse_dependency_numbers ---


def test_parse_deps_single():
    assert parse_dependency_numbers("Depends on: #43") == [43]


def test_parse_deps_multiple():
    body = "Depends on: #43\nDepends on #44\nDepends on: #45"
    assert parse_dependency_numbers(body) == [43, 44, 45]


def test_parse_deps_none():
    assert parse_dependency_numbers("No dependencies here") == []


def test_parse_deps_comma_separated_list():
    # Regression (#470): only the first number on the line was read.
    assert parse_dependency_numbers("Depends on: #13, #14, #9, #12") == [13, 14, 9, 12]


def test_parse_deps_and_separated():
    assert parse_dependency_numbers("Depends on #13 and #14") == [13, 14]


def test_parse_deps_space_separated():
    assert parse_dependency_numbers("Depends on: #13 #14") == [13, 14]


def test_parse_deps_oxford_comma():
    assert parse_dependency_numbers("Depends on: #13, #14, and #15") == [13, 14, 15]


def test_parse_deps_multiple_lists_on_separate_lines():
    body = "## Dependencies\nDepends on: #305, #306\nDepends on: #310"
    assert parse_dependency_numbers(body) == [305, 306, 310]


def test_parse_deps_ignores_numbers_outside_depends_on_lines():
    body = "Fixes #99\nDepends on: #13, #14\n#77 is related\nSee #88"
    assert parse_dependency_numbers(body) == [13, 14]


def test_parse_deps_dedupes_repeated_numbers():
    assert parse_dependency_numbers("Depends on: #13, #14\nDepends on: #13") == [13, 14]


# --- Pure function tests: build_branch_name ---


def test_build_branch_name_basic():
    issue = {"number": 42, "title": "Add verbose flag"}
    assert build_branch_name(issue) == "autoloop/42-add-verbose-flag"


def test_build_branch_name_truncates_long_title():
    issue = {"number": 1, "title": "A" * 100}
    name = build_branch_name(issue)
    slug = name.split("/", 1)[1].split("-", 1)[1]
    assert len(slug) <= 50


# --- Pure function tests: parse_and_strip_metric_targets ---


def test_parse_metric_targets_no_targets():
    body = "## Summary\nAdd a feature\n\n## Acceptance Criteria\n- works"
    cleaned, targets = parse_and_strip_metric_targets(body)
    assert cleaned == body
    assert targets == []


def test_parse_metric_targets_single_target():
    body = "## Summary\nDo something\n**Metric Target:** latency < 100ms\n## End"
    cleaned, targets = parse_and_strip_metric_targets(body)
    assert "Metric Target" not in cleaned
    assert targets == ["**Metric Target:** latency < 100ms"]


# --- Pure function tests: detect_issue_type ---


def test_detect_issue_type_bug():
    assert detect_issue_type("## Summary\nFix\n\n## Type\nbug") == "fix"


def test_detect_issue_type_feature():
    assert detect_issue_type("## Summary\nAdd\n\n## Type\nfeature") == "feat"


def test_detect_issue_type_refactor():
    assert detect_issue_type("## Summary\nClean up\n\n## Type\nrefactor") == "refactor"


def test_detect_issue_type_migration():
    assert detect_issue_type("## Summary\nMigrate to uv\n\n## Type\nmigration") == "refactor"


def test_detect_issue_type_docs():
    assert detect_issue_type("## Summary\nUpdate docs\n\n## Type\ndocs") == "docs"


def test_detect_issue_type_chore():
    assert detect_issue_type("## Summary\nBump deps\n\n## Type\nchore") == "chore"


def test_detect_issue_type_default_feat():
    assert detect_issue_type("no type section here") == "feat"


def test_detect_issue_type_title_fallback_chore():
    assert detect_issue_type("no type section", title="chore: update data file") == "chore"


def test_detect_issue_type_title_fallback_docs():
    assert detect_issue_type("", title="docs: update README") == "docs"


def test_detect_issue_type_title_fallback_fix():
    assert detect_issue_type("", title="fix: correct typo") == "fix"


def test_detect_issue_type_title_fallback_refactor():
    assert detect_issue_type("", title="refactor: simplify logic") == "refactor"


def test_detect_issue_type_body_takes_precedence_over_title():
    assert detect_issue_type("## Summary\nFix\n\n## Type\nbug", title="chore: something") == "fix"


def test_detect_issue_type_no_body_no_title():
    assert detect_issue_type("", title="") == "feat"


def test_detect_issue_type_title_no_prefix():
    assert detect_issue_type("", title="update something without prefix") == "feat"


# --- Pure function tests: strip_type_prefix ---


def test_strip_type_prefix_removes_fix():
    assert strip_type_prefix("fix: remove dead config") == "remove dead config"


def test_strip_type_prefix_removes_feat():
    assert strip_type_prefix("feat: add new feature") == "add new feature"


def test_strip_type_prefix_removes_refactor():
    assert strip_type_prefix("refactor: simplify logic") == "simplify logic"


def test_strip_type_prefix_removes_docs():
    assert strip_type_prefix("docs: update readme") == "update readme"


def test_strip_type_prefix_removes_chore():
    assert strip_type_prefix("chore: bump deps") == "bump deps"


def test_strip_type_prefix_case_insensitive():
    assert strip_type_prefix("Fix: remove dead config") == "remove dead config"
    assert strip_type_prefix("FIX: remove dead config") == "remove dead config"


def test_strip_type_prefix_no_prefix_unchanged():
    assert strip_type_prefix("add verbose flag") == "add verbose flag"


def test_strip_type_prefix_empty_string():
    assert strip_type_prefix("") == ""


# --- Pure function tests: extract_linked_issue_number ---


def test_extract_linked_issue_number_closes():
    assert extract_linked_issue_number("Fix bug", "Closes #42\n\nSummary") == 42


def test_extract_linked_issue_number_fixes():
    assert extract_linked_issue_number("Fix bug", "Fixes #99") == 99


def test_extract_linked_issue_number_resolves():
    assert extract_linked_issue_number("Fix bug", "Resolves #7") == 7


def test_extract_linked_issue_number_title_parens():
    assert extract_linked_issue_number("fix: update docs (#124)", "") == 124


def test_extract_linked_issue_number_body_takes_precedence():
    assert extract_linked_issue_number("fix: thing (#99)", "Closes #42") == 42


def test_extract_linked_issue_number_none():
    assert extract_linked_issue_number("Fix bug", "No linked issue here") is None


def test_extract_linked_issue_number_case_insensitive():
    assert extract_linked_issue_number("", "CLOSES #55") == 55


# --- Pure function tests: collect_verification_errors ---


def test_verification_no_errors():
    errors = collect_verification_errors(
        ahead_count="3",
        test_rc=0,
        test_out="",
        lint_rc=0,
        changed_files=["tests/test_new.py", "src/x.py"],
    )
    assert errors == []


def test_verification_no_commits():
    errors = collect_verification_errors(
        ahead_count="0",
        test_rc=0,
        test_out="",
        lint_rc=0,
        changed_files=["tests/test_new.py"],
    )
    assert "No commits on branch" in errors


def test_verification_tests_failed():
    errors = collect_verification_errors(
        ahead_count="1",
        test_rc=1,
        test_out="FAILED test_x",
        lint_rc=0,
        changed_files=["tests/test_x.py"],
    )
    assert any("Tests failed" in e for e in errors)


def test_verification_lint_failed():
    errors = collect_verification_errors(
        ahead_count="1",
        test_rc=0,
        test_out="",
        lint_rc=1,
        changed_files=["tests/test_x.py"],
    )
    assert "Lint or format check failed" in errors


def test_verification_no_test_files():
    errors = collect_verification_errors(
        ahead_count="1",
        test_rc=0,
        test_out="",
        lint_rc=0,
        changed_files=["src/patina/store.py"],
    )
    assert "No test files were added or modified" in errors


def test_verification_multiple_errors():
    errors = collect_verification_errors(
        ahead_count="0",
        test_rc=1,
        test_out="fail",
        lint_rc=1,
        changed_files=[],
    )
    assert len(errors) == 4


def test_verification_default_pattern_matches_tests_py():
    errors = collect_verification_errors(
        ahead_count="1",
        test_rc=0,
        test_out="",
        lint_rc=0,
        changed_files=["src/app.py", "tests/test_foo.py"],
        test_pattern="tests/*.py",
    )
    assert errors == []


def test_verification_custom_pattern_matches():
    errors = collect_verification_errors(
        ahead_count="1",
        test_rc=0,
        test_out="",
        lint_rc=0,
        changed_files=["src/components/foo.test.ts", "src/app.ts"],
        test_pattern="src/**/*.test.ts",
    )
    assert errors == []


def test_verification_empty_pattern_skips_check():
    errors = collect_verification_errors(
        ahead_count="1",
        test_rc=0,
        test_out="",
        lint_rc=0,
        changed_files=["src/app.py"],
        test_pattern="",
    )
    assert errors == []


def test_verification_refactor_skips_test_gate():
    errors = collect_verification_errors(
        ahead_count="1",
        test_rc=0,
        test_out="",
        lint_rc=0,
        changed_files=["src/app.py"],
        test_pattern="tests/*.py",
        issue_type="refactor",
        test_gate_skip_types=["refactor", "docs", "chore"],
    )
    assert errors == []


def test_verification_docs_skips_test_gate():
    errors = collect_verification_errors(
        ahead_count="1",
        test_rc=0,
        test_out="",
        lint_rc=0,
        changed_files=["README.md"],
        test_pattern="tests/*.py",
        issue_type="docs",
        test_gate_skip_types=["refactor", "docs", "chore"],
    )
    assert errors == []


def test_verification_chore_skips_test_gate():
    errors = collect_verification_errors(
        ahead_count="1",
        test_rc=0,
        test_out="",
        lint_rc=0,
        changed_files=["pyproject.toml"],
        test_pattern="tests/*.py",
        issue_type="chore",
        test_gate_skip_types=["refactor", "docs", "chore"],
    )
    assert errors == []


def test_verification_feat_still_requires_test_files():
    errors = collect_verification_errors(
        ahead_count="1",
        test_rc=0,
        test_out="",
        lint_rc=0,
        changed_files=["src/app.py"],
        test_pattern="tests/*.py",
        issue_type="feat",
        test_gate_skip_types=["refactor", "docs", "chore"],
    )
    assert "No test files were added or modified" in errors


def test_verification_migration_sub_issue_skips_test_gate():
    """A migration issue (detected as refactor) with no test changes passes."""
    body = "## Summary\nMigrate to uv\n\n## Type\nmigration"
    issue_type = detect_issue_type(body)
    errors = collect_verification_errors(
        ahead_count="1",
        test_rc=0,
        test_out="",
        lint_rc=0,
        changed_files=["pyproject.toml", "uv.lock"],
        test_pattern="tests/*.py",
        issue_type=issue_type,
        test_gate_skip_types=["refactor", "docs", "chore"],
    )
    assert errors == []


def test_verification_skip_types_still_runs_tests():
    """Even skip-type issues fail if the test suite itself fails."""
    errors = collect_verification_errors(
        ahead_count="1",
        test_rc=1,
        test_out="FAILED test_something",
        lint_rc=0,
        changed_files=["pyproject.toml"],
        test_pattern="tests/*.py",
        issue_type="refactor",
        test_gate_skip_types=["refactor", "docs", "chore"],
    )
    assert any("Tests failed" in e for e in errors)
    assert "No test files were added or modified" not in errors


# --- Config-driven tests: build_pr_body uses cfg ---


def test_build_pr_body_uses_cfg_verify_cmd(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(verify_cmd="make test"))

    issue = {"number": 42, "title": "Add flag"}
    body = build_pr_body(issue)

    assert "`make test`" in body
    assert "uv run pytest" not in body


def test_build_pr_body_uses_cfg_max_retries(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=5))

    issue = {"number": 42, "title": "Add flag"}
    body = build_pr_body(issue, attempts=2, duration=120.5, cost_usd=3.42)

    assert "Attempts: 2/5" in body


def test_build_pr_body_includes_autoloop_stats(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())

    issue = {"number": 42, "title": "Add flag"}
    body = build_pr_body(
        issue,
        attempts=2,
        duration=120.5,
        cost_usd=3.42,
        input_tokens=45000,
        output_tokens=2300,
        cache_creation_tokens=5000,
        cache_read_tokens=16000,
    )
    assert "## AutoLoop Run Stats" in body
    assert "Input tokens: 45,000" in body
    assert "Cache creation tokens: 5,000" in body
    assert "Cache read tokens: 16,000" in body
    assert "Output tokens: 2,300" in body
    assert "Total tokens: 68,300" in body
    assert "Cost: $3.42" in body
    assert "Automated implementation by AutoLoop" in body


def test_build_pr_body_has_the_time_of_each_phase(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    phases = {"agent": 99.6, "mutation_check": 20.0, "other": 0.9}

    body = build_pr_body({"number": 42, "title": "Add flag"}, attempts=1, phases=phases)

    assert "- Phases: agent 100s, mutation check 20s, other 1s\n- Input tokens" in body


def test_build_pr_body_names_flaky_tests_as_text(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    names = [f"a.py::test_fox[```@example-user {n}]" for n in range(12)]

    body = build_pr_body({"number": 42, "title": "Add flag"}, flaky_tests=names)

    block = body.split("````\n")[1]
    assert block.splitlines() == [*names[:10], "and 2 more"]
    assert "Flaky" not in build_pr_body({"number": 42, "title": "Add flag"})


def test_build_pr_body_no_stats_when_zero_calls(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())

    issue = {"number": 42, "title": "Add flag"}
    body = build_pr_body(issue)
    assert "AutoLoop Run Stats" not in body


def test_build_pr_body_uses_cfg_lint_command(monkeypatch):
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(lint_command="eslint . && prettier --check .")
    )

    issue = {"number": 42, "title": "Add flag"}
    body = build_pr_body(issue)

    assert "`eslint . && prettier --check .`" in body
    assert "ruff" not in body


def test_build_pr_body_lists_permission_denials(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    body = build_pr_body({"number": 42, "title": "Add flag"}, permission_denials=["Bash: rm a.py"])
    assert "## Permission Denials" in body
    assert "- `Bash: rm a.py`" in body


def test_build_pr_body_omits_denials_section_when_none(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    body = build_pr_body({"number": 42, "title": "Add flag"})
    assert "Permission Denials" not in body


def test_format_permission_denials():
    denials = [
        {"tool_name": "Bash", "tool_input": {"command": "rm src/pkg/old_fox.py"}},
        {"tool_name": "Write", "tool_input": {"file_path": "/etc/hosts"}},
        {"tool_name": "WebFetch", "tool_input": {"url": "https://example.com"}},
        "not a dict",
    ]
    assert implement_issue.format_permission_denials(denials) == [
        "Bash: rm src/pkg/old_fox.py",
        "Write: /etc/hosts",
        "WebFetch",
    ]


_HEREDOC_COMMAND = (
    "mkdir -p src/fox\n"
    "cat > src/fox/jump.py <<'EOF'\n"
    "def jump(height: int) -> str:\n"
    '    """The quick brown fox."""\n'
    '    return f"jumped {height}"\n'
    "EOF\n"
    "./scripts/verify.sh"
)


def _format_bash_denials(*commands):
    return implement_issue.format_permission_denials(
        [{"tool_name": "Bash", "tool_input": {"command": c}} for c in commands]
    )


def test_format_permission_denials_omits_heredoc_body():
    """Regression for #632: draft files must not be repeated in the PR description."""
    assert _format_bash_denials(_HEREDOC_COMMAND) == [
        "Bash: mkdir -p src/fox; cat > src/fox/jump.py <<'EOF' [3 lines omitted]; "
        "./scripts/verify.sh"
    ]


def test_build_pr_body_has_no_heredoc_content(monkeypatch):
    """Regression for #632."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    body = build_pr_body(
        {"number": 42, "title": "Add flag"},
        permission_denials=_format_bash_denials(_HEREDOC_COMMAND),
    )
    section = body.split("## Permission Denials\n")[1]
    assert [line for line in section.splitlines() if line.startswith("- ")] == [
        "- `Bash: mkdir -p src/fox; cat > src/fox/jump.py <<'EOF' [3 lines omitted]; "
        "./scripts/verify.sh`"
    ]
    assert "def jump" not in body
    assert "quick brown fox" not in body


@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        ("<<EOF", "EOF"),
        ("<<'EOF'", "EOF"),
        ('<<"EOF"', "EOF"),
        ("<<-EOF", "\tEOF"),
        ("<< EOF", "EOF"),
        ("<<-'EOF'", "\tEOF"),
    ],
)
def test_format_permission_denials_two_heredocs(opening, closing):
    command = (
        f"cat > a.txt {opening}\nquick\nbrown\n{closing}\ncat > b.txt {opening}\nfox\n{closing}\nls"
    )
    assert _format_bash_denials(command) == [
        f"Bash: cat > a.txt {opening} [2 lines omitted]; cat > b.txt {opening} [1 lines omitted]; ls"
    ]


def test_format_permission_denials_two_heredocs_on_one_line():
    command = "diff <(cat <<A) <(cat <<B)\nquick\nA\nbrown\nfox\nB\nls"
    assert _format_bash_denials(command) == [
        "Bash: diff <(cat <<A) <(cat <<B) [3 lines omitted]; ls"
    ]


def test_format_permission_denials_indented_delimiter_only_closes_dash_heredoc():
    assert _format_bash_denials("cat <<EOF\nquick\n\tEOF\nfox\nEOF\nls") == [
        "Bash: cat <<EOF [3 lines omitted]; ls"
    ]


def test_format_permission_denials_unclosed_heredoc():
    assert _format_bash_denials("cat > a.txt <<EOF\nquick\n\nfox\n") == [
        "Bash: cat > a.txt <<EOF [3 lines omitted]"
    ]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("wc <<< hello\necho hi", "wc <<< hello; echo hi"),
        ("wc <<<hello\necho hi", "wc <<<hello; echo hi"),
        ("echo $((1<<2))\necho hi", "echo $((1<<2)); echo hi"),
        ("\n\nset -e\n\nrm a.py\n", "set -e; rm a.py"),
        ("echo `date`", "echo 'date'"),
        ("x" * 200, "x" * 200),
        ("x" * 500, "x" * 200 + " …"),
    ],
)
def test_format_permission_denials_shortens_command(command, expected):
    assert _format_bash_denials(command) == [f"Bash: {expected}"]


def test_format_permission_denials_blank_command_shows_tool_only():
    assert _format_bash_denials("\n \n") == ["Bash"]


def test_format_permission_denials_dedupes_after_shortening():
    assert _format_bash_denials("cat <<EOF\nquick\nEOF", "ls", "cat <<EOF\nbrown\nEOF") == [
        "Bash: cat <<EOF [1 lines omitted]",
        "Bash: ls",
    ]


def test_build_pr_body_omits_lint_line_when_lint_command_empty(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(lint_command=""))

    issue = {"number": 42, "title": "Add flag"}
    body = build_pr_body(issue)

    assert "ruff" not in body
    assert "lint" not in body.lower().split("autoloop")[0]


# --- Config-driven tests: subprocess calls use cfg.repo ---


def test_get_top_ready_issue_uses_cfg_repo(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return type("R", (), {"returncode": 0, "stdout": "[]"})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    implement_issue.get_top_ready_issue()

    assert "--repo" in captured["cmd"]
    assert captured["cmd"][captured["cmd"].index("--repo") + 1] == "my-org/my-repo"


def test_get_issue_by_number_uses_cfg_repo(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": '{"number": 28, "title": "T", "body": "", "labels": []}',
                "stderr": "",
            },
        )()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    get_issue_by_number(28)

    assert captured["cmd"][captured["cmd"].index("--repo") + 1] == "my-org/my-repo"


def test_dependencies_met_uses_cfg_repo(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        payload = '{"state": "closed", "state_reason": "completed"}'
        return type("R", (), {"returncode": 0, "stdout": payload})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    implement_issue.dependencies_met({"body": "Depends on: #10"})

    assert captured["cmd"][:2] == ["gh", "api"]
    assert captured["cmd"][2] == "repos/my-org/my-repo/issues/10"


def _fake_gh_states(states: dict[str, str | None]):
    """Return a fake subprocess.run mapping issue number -> state; None means gh fails.

    Mimics the REST issue object (``gh api repos/{repo}/issues/N``). A state may carry a
    reason as ``"CLOSED:NOT_PLANNED"``; bare ``"CLOSED"`` means completed, bare ``"OPEN"``
    has a null reason.
    """

    def fake_run(cmd, **kwargs):
        state = states[cmd[2].rsplit("/", 1)[1]]
        if state is None:
            return type("R", (), {"returncode": 1, "stdout": "", "stderr": "network error"})()
        state, _, reason = state.partition(":")
        if state == "CLOSED" and not reason:
            reason = "COMPLETED"
        payload = json.dumps({"state": state.lower(), "state_reason": reason.lower() or None})
        return type("R", (), {"returncode": 0, "stdout": payload})()

    return fake_run


def test_dependencies_met_all_closed(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    fake = _fake_gh_states({"13": "CLOSED", "14": "CLOSED"})
    monkeypatch.setattr(implement_issue.subprocess, "run", fake)
    assert implement_issue.dependencies_met({"body": "Depends on: #13, #14"}) is True


def test_dependencies_met_false_when_non_first_dep_open(monkeypatch):
    # Regression (#470): only the first dependency on the line was checked.
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    fake = _fake_gh_states({"13": "CLOSED", "14": "OPEN", "9": "CLOSED", "12": "CLOSED"})
    monkeypatch.setattr(implement_issue.subprocess, "run", fake)
    assert implement_issue.dependencies_met({"body": "Depends on: #13, #14, #9, #12"}) is False


def test_dependencies_met_stops_the_run_when_gh_fails(monkeypatch):
    # Regression (#470): a failed gh call used to count as "dependency met".
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.setattr(implement_issue.subprocess, "run", _fake_gh_states({"10": None}))
    with pytest.raises(SystemicError, match="Dependency #10 couldn't be read.*: network error"):
        implement_issue.dependencies_met({"body": "Depends on: #10"})


def test_dependencies_met_false_when_dep_closed_not_planned(monkeypatch):
    # Regression (#531): a decomposed parent is closed as not planned before its work merges.
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    fake = _fake_gh_states({"10": "CLOSED:NOT_PLANNED"})
    monkeypatch.setattr(implement_issue.subprocess, "run", fake)
    assert implement_issue.dependencies_met({"body": "Depends on: #10"}) is False


def test_dependencies_met_true_when_dep_closed_completed(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    fake = _fake_gh_states({"10": "CLOSED:COMPLETED"})
    monkeypatch.setattr(implement_issue.subprocess, "run", fake)
    assert implement_issue.dependencies_met({"body": "Depends on: #10"}) is True


def test_dependencies_met_false_when_dep_open_with_null_reason(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.setattr(implement_issue.subprocess, "run", _fake_gh_states({"10": "OPEN"}))
    assert implement_issue.dependencies_met({"body": "Depends on: #10"}) is False


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"number": 10, "state": "closed", "state_reason": "completed"}, True),
        ({"number": 10, "state": "closed", "state_reason": "not_planned"}, False),
        ({"number": 10, "state": "open", "state_reason": None}, False),
        ({"number": 10, "state": "open", "state_reason": "reopened"}, False),
        ({"number": 10, "state": "CLOSED", "state_reason": "COMPLETED"}, True),
    ],
)
def test_dependencies_met_parses_rest_issue_shape(monkeypatch, payload, expected):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 0, "stdout": json.dumps(payload)})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    assert implement_issue.dependencies_met({"body": "Depends on: #10"}) is expected


def test_dependencies_met_does_not_request_state_reason_json_field(monkeypatch):
    # Regression (#564): gh 2.46.0 rejects `--json stateReason` with "Unknown JSON field".
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        payload = '{"state": "closed", "state_reason": "completed"}'
        return type("R", (), {"returncode": 0, "stdout": payload})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    assert implement_issue.dependencies_met({"body": "Depends on: #10"}) is True

    assert "--json" not in captured["cmd"]
    assert not any("stateReason" in part for part in captured["cmd"])


@pytest.mark.parametrize(
    "stderr", ["gh: Not Found (HTTP 404)\n", "gh: This issue was deleted (HTTP 410)\n"]
)
def test_dependency_that_does_not_exist_is_unmet(monkeypatch, caplog, stderr):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": stderr})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    with caplog.at_level(logging.WARNING):
        assert implement_issue.dependencies_met({"body": "Depends on: #10"}) is False

    assert stderr.strip() in caplog.text
    assert "#10" in caplog.text


def test_has_design_comment_uses_cfg_repo(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return type("R", (), {"returncode": 0, "stdout": '{"comments": []}', "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    has_design_comment(44)

    assert captured["cmd"][captured["cmd"].index("--repo") + 1] == "my-org/my-repo"


def test_post_design_uses_cfg_repo(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    implement_issue.post_design(44, "design text")

    assert captured["cmd"][captured["cmd"].index("--repo") + 1] == "my-org/my-repo"


def test_post_attempt_failure_uses_cfg_repo(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    implement_issue.post_attempt_failure(42, 2, "Tests failed")

    assert captured["cmd"][captured["cmd"].index("--repo") + 1] == "my-org/my-repo"


# --- build_timeout_comment tests ---


def test_build_timeout_comment_includes_timeout_duration():
    comment = build_timeout_comment(1, 900)
    assert "implementation timeout (900s)" in comment


def test_build_timeout_comment_includes_attempt_number():
    comment = build_timeout_comment(2, 900)
    assert "Attempt 2 failed" in comment


def test_build_timeout_comment_suggests_doubled_timeout():
    comment = build_timeout_comment(1, 900)
    assert "impl_timeout = 1800" in comment
    assert "AUTOLOOP_TIMEOUT=1800" in comment


def test_build_timeout_comment_suggests_decomposition():
    comment = build_timeout_comment(1, 900)
    assert "Decompose the issue into smaller sub-issues" in comment


def test_build_timeout_comment_suggests_hints():
    comment = build_timeout_comment(1, 900)
    assert "implementation hints" in comment


def test_build_timeout_comment_with_custom_timeout():
    comment = build_timeout_comment(1, 1800)
    assert "implementation timeout (1800s)" in comment
    assert "impl_timeout = 3600" in comment
    assert "AUTOLOOP_TIMEOUT=3600" in comment


# --- post_timeout_failure tests ---


def test_post_timeout_failure_uses_cfg_repo(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    post_timeout_failure(42, 1, 900)

    assert captured["cmd"][captured["cmd"].index("--repo") + 1] == "my-org/my-repo"
    body = captured["cmd"][captured["cmd"].index("--body") + 1]
    assert "implementation timeout (900s)" in body
    assert "impl_timeout = 1800" in body


def test_cleanup_merged_labels_uses_cfg_repo(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        if cmd[:3] == ["gh", "issue", "list"]:
            return type("R", (), {"returncode": 0, "stdout": "[]", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    cleanup_merged_labels()

    assert captured["cmd"][captured["cmd"].index("--repo") + 1] == "my-org/my-repo"


def test_unblock_ready_issues_uses_cfg_repo(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        if cmd[:3] == ["gh", "issue", "list"]:
            return type("R", (), {"returncode": 0, "stdout": "[]", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    unblock_ready_issues()

    assert captured["cmd"][captured["cmd"].index("--repo") + 1] == "my-org/my-repo"


# --- Config-driven tests: create_pr uses cfg.pr_reviewer ---


def test_create_pr_uses_cfg_reviewer(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(pr_reviewer="review-bot"))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    create_pr({"number": 42, "title": "Add feature", "body": "## Type\nfeature"}, "autoloop/42-x")

    pr_calls = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
    assert len(pr_calls) == 1
    cmd = pr_calls[0]
    assert cmd[cmd.index("--assignee") + 1] == "review-bot"


def test_create_pr_assigns_nobody_without_reviewer(monkeypatch):
    """Regression: with no reviewer set, PRs were assigned to autoloop's own maintainer."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(pr_reviewer=AutoLoopConfig().pr_reviewer))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    create_pr({"number": 42, "title": "Add feature", "body": "## Type\nfeature"}, "autoloop/42-x")

    pr_calls = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
    assert len(pr_calls) == 1
    assert "--assignee" not in pr_calls[0]
    assert "" not in pr_calls[0]


def test_create_pr_uses_cfg_repo(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    create_pr({"number": 42, "title": "Add feature", "body": "## Type\nfeature"}, "autoloop/42-x")

    pr_calls = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
    cmd = pr_calls[0]
    assert cmd[cmd.index("--repo") + 1] == "my-org/my-repo"


def test_create_pr_no_duplicate_type_prefix(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    create_pr(
        {"number": 227, "title": "fix: remove dead config field", "body": "## Type\nbug"},
        "autoloop/227-x",
    )

    pr_calls = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
    title = pr_calls[0][pr_calls[0].index("--title") + 1]
    assert title == "fix: remove dead config field (#227)"


def test_create_pr_no_duplicate_type_prefix_case_insensitive(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    create_pr(
        {"number": 42, "title": "Fix: something broken", "body": "## Type\nbug"},
        "autoloop/42-x",
    )

    pr_calls = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
    title = pr_calls[0][pr_calls[0].index("--title") + 1]
    assert title == "fix: something broken (#42)"


def test_create_pr_adds_prefix_when_title_has_none(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    create_pr(
        {"number": 42, "title": "add verbose flag", "body": "## Type\nfeature"},
        "autoloop/42-x",
    )

    pr_calls = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
    title = pr_calls[0][pr_calls[0].index("--title") + 1]
    assert title == "feat: add verbose flag (#42)"


# --- Config-driven tests: implement uses cfg.impl_model / cfg.impl_timeout ---


def test_implement_uses_cfg_model_and_timeout(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(impl_model="haiku", impl_timeout=1800))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["timeout"] = kwargs.get("timeout")
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(
        implement_issue, "build_implementation_prompt", lambda issue, repo_dir=None: "prompt"
    )
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    implement({"number": 1, "title": "Test", "body": ""})

    assert captured["cmd"][captured["cmd"].index("--model") + 1] == "haiku"
    assert captured["timeout"] == 1800


# --- Config-driven tests: design_issue uses cfg.impl_model ---


def test_design_issue_uses_cfg_model(monkeypatch, tmp_path):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(impl_model="sonnet"))
    (tmp_path / "CLAUDE.md").write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)
    captured = {}

    def _json_result(text):
        return type(
            "R",
            (),
            {"returncode": 0, "stdout": json.dumps({"result": text}), "stderr": ""},
        )()

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return _json_result("design proposal")

    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)
    design_issue({"number": 1, "title": "Test", "body": ""})

    assert captured["cmd"][captured["cmd"].index("--model") + 1] == "sonnet"


# --- Config-driven tests: verify_implementation uses cfg.verify_cmd with shell=True ---


def test_verify_implementation_uses_cfg_verify_cmd_with_shell(monkeypatch):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(
            verify_cmd="make test",
            test_timeout=30,
            lint_command="eslint .",
        ),
    )
    captured_calls = []

    def fake_run(cmd_or_str, **kwargs):
        captured_calls.append({"cmd": cmd_or_str, "kwargs": kwargs})
        if isinstance(cmd_or_str, str) and "make test" in cmd_or_str:
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd_or_str, str) and "eslint" in cmd_or_str:
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    valid, _ = implement_issue.verify_implementation("branch")

    test_calls = [c for c in captured_calls if c["cmd"] == "make test"]
    assert len(test_calls) == 1
    assert test_calls[0]["kwargs"]["shell"] is True
    assert test_calls[0]["kwargs"]["cwd"] == Path()
    assert test_calls[0]["kwargs"]["timeout"] == 30

    lint_calls = [c for c in captured_calls if c["cmd"] == "eslint ."]
    assert len(lint_calls) == 1
    assert lint_calls[0]["kwargs"]["shell"] is True

    ruff_calls = [c for c in captured_calls if isinstance(c["cmd"], list) and "ruff" in c["cmd"]]
    assert len(ruff_calls) == 0

    assert valid is True


def test_verify_implementation_timeout_kills_test_process(monkeypatch, orphan_probe, tmp_path):
    monkeypatch.setattr(implement_issue, "run_shell", run_shell)
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(verify_cmd=orphan_probe.command("grandchild"), test_timeout=2, lint_command=""),
    )

    valid, errors = implement_issue.verify_implementation("branch", repo_dir=tmp_path)

    assert valid is False
    assert "stopped after 2 seconds" in errors and "test_timeout" in errors
    assert orphan_probe.alive() == []


def test_verify_implementation_empty_lint_command_skips_lint(monkeypatch):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(verify_cmd="echo ok", test_timeout=30, lint_command=""),
    )
    captured_calls = []

    def fake_run(cmd_or_str, **kwargs):
        captured_calls.append({"cmd": cmd_or_str, "kwargs": kwargs})
        if isinstance(cmd_or_str, str) and "echo ok" in cmd_or_str:
            return type("R", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    valid, errors = implement_issue.verify_implementation("branch")

    shell_calls = [c for c in captured_calls if isinstance(c["cmd"], str)]
    assert not any("ruff" in c["cmd"] for c in shell_calls)
    assert not any("lint" in c["cmd"] for c in shell_calls)
    assert valid is True
    assert errors == ""


def test_verify_implementation_lint_command_runs_as_shell(monkeypatch):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(
            verify_cmd="echo ok",
            test_timeout=30,
            lint_command="uv run ruff check && uv run ruff format --check",
        ),
    )
    captured_calls = []

    def fake_run(cmd_or_str, **kwargs):
        captured_calls.append({"cmd": cmd_or_str, "kwargs": kwargs})
        if isinstance(cmd_or_str, str):
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    valid, _ = implement_issue.verify_implementation("branch")

    lint_calls = [
        c for c in captured_calls if c["cmd"] == "uv run ruff check && uv run ruff format --check"
    ]
    assert len(lint_calls) == 1
    assert lint_calls[0]["kwargs"]["shell"] is True
    assert valid is True


# --- Config-driven tests: build_implementation_prompt uses cfg.verify_cmd ---


def test_build_implementation_prompt_references_cfg_verify_cmd(monkeypatch, tmp_path):
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(verify_cmd="npm test", repo="my-org/my-repo")
    )
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "Test", "body": "details"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "`npm test`" in prompt
    assert "uv run pytest" not in prompt


def test_build_implementation_prompt_uses_cfg_lint_command(monkeypatch, tmp_path):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(lint_command="eslint . && prettier --check .", repo="my-org/my-repo"),
    )
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "Test", "body": "details"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "`eslint . && prettier --check .`" in prompt
    assert "ruff" not in prompt


def test_build_implementation_prompt_omits_lint_when_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(lint_command="", repo="my-org/my-repo"))
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "Test", "body": "details"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "ruff" not in prompt
    assert "lint" not in prompt.lower().split("## rules")[0]


def test_build_implementation_prompt_omits_test_step_when_test_pattern_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(test_pattern="", repo="my-org/my-repo"))
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "Test issue", "body": "details"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "Add or update tests" not in prompt
    assert "Do not skip tests" not in prompt


def test_build_implementation_prompt_includes_test_step_when_test_pattern_set(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(test_pattern="src/**/*.test.ts", lint_command="eslint .", repo="my-org/my-repo"),
    )
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "Test issue", "body": "details"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "Add or update tests matching the nearest existing test file" in prompt
    assert "Do not skip tests or lint" in prompt


def test_build_implementation_prompt_skip_rule_lint_only(monkeypatch, tmp_path):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(test_pattern="", lint_command="eslint .", repo="my-org/my-repo"),
    )
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "Test issue", "body": "details"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "Do not skip lint" in prompt
    assert "Do not skip tests" not in prompt


def test_build_implementation_prompt_no_skip_rule_when_both_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(test_pattern="", lint_command="", repo="my-org/my-repo"),
    )
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "Test issue", "body": "details"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "Do not skip" not in prompt


# --- build_implementation_prompt: test step conditioned on issue type ---


def test_build_implementation_prompt_skips_test_step_for_skip_type(monkeypatch, tmp_path):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(
            test_pattern="tests/*.py",
            test_gate_skip_types=["docs", "chore", "refactor"],
            repo="my-org/my-repo",
        ),
    )
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "docs: update readme", "body": "## Type\ndocs\n\nDetails"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "Add or update tests" not in prompt
    assert "`echo ok`" in prompt


def test_build_implementation_prompt_includes_test_step_for_non_skip_type(monkeypatch, tmp_path):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(
            test_pattern="tests/*.py",
            test_gate_skip_types=["docs", "chore", "refactor"],
            repo="my-org/my-repo",
        ),
    )
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "feat: add widget", "body": "## Type\nfeat\n\nDetails"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "Add or update tests matching the nearest existing test file" in prompt


# --- build_implementation_prompt: commit types derived from config ---


def test_build_implementation_prompt_commit_types_include_skip_types(monkeypatch, tmp_path):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(
            test_gate_skip_types=["docs", "chore", "refactor"],
            repo="my-org/my-repo",
        ),
    )
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "Test", "body": "details"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "Types: chore, docs, feat, fix, refactor" in prompt


def test_build_implementation_prompt_commit_types_custom_skip_types(monkeypatch, tmp_path):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(
            test_gate_skip_types=["test"],
            repo="my-org/my-repo",
        ),
    )
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "Test", "body": "details"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "Types: feat, fix, refactor, test" in prompt


# --- build_implementation_prompt: no real names rule removed ---


def test_build_implementation_prompt_no_real_names_rule_absent(monkeypatch, tmp_path):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "Test", "body": "details"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "real person or company names in test data" not in prompt


# --- build_implementation_prompt: fix-the-implementation rule ---


def test_build_implementation_prompt_has_fix_implementation_rule(monkeypatch, tmp_path):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "Test", "body": "details"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "fix the implementation" in prompt
    assert "do not delete, skip, or loosen tests" in prompt
    assert "broad exception handlers" in prompt


# --- build_implementation_prompt: ambiguity rule ---


def test_build_implementation_prompt_has_ambiguity_rule(monkeypatch, tmp_path):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 1, "title": "Test", "body": "details"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "most conservative reading" in prompt
    assert "needs-human" in prompt
    assert "criteria conflict" in prompt


# --- Config-driven tests: review_implementation uses cfg.review_model and diff_truncation ---


def _run_review_implementation_capturing(monkeypatch, diff, **cfg_overrides):
    """Run review_implementation with a stubbed git diff; return the run_claude args."""
    defaults = {"impl_model": "impl-model-x", "review_model": "review-model-y", "jev_mode": "off"}
    defaults.update(cfg_overrides)
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(**defaults))

    def fake_run(cmd, **kwargs):
        if "--name-only" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="src/x.py\n", stderr="")
        if cmd[:2] == ["git", "diff"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=diff, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    captured = {}

    def fake_claude(prompt, model, timeout, *, repo_dir=None):
        captured["prompt"] = prompt
        captured["model"] = model
        return ClaudeResult(
            text='{"approved": true, "issues": [], "summary": "ok"}',
            cost_usd=0,
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=0,
            cache_creation_tokens=0,
            success=True,
        )

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(implement_issue, "run_claude", fake_claude)
    review_implementation(
        {"number": 1, "title": "fix: The quick brown fox", "body": "- [ ] criterion"},
        "fix/1-x",
        repo_dir=Path("."),
    )
    return captured


def test_review_implementation_uses_cfg_review_model(monkeypatch):
    """Regression for #598: the in-build review uses review_model, not impl_model."""
    captured = _run_review_implementation_capturing(monkeypatch, "diff content")
    assert captured["model"] == "review-model-y"


def test_review_implementation_includes_whole_diff_within_truncation(monkeypatch):
    """Regression for #598: a diff under diff_truncation is not cut at 8000 characters."""
    diff = "a" * 14_999 + "Z"
    captured = _run_review_implementation_capturing(monkeypatch, diff, diff_truncation=20_000)
    assert diff in captured["prompt"]
    assert "Diff truncated" not in captured["prompt"]


def test_review_implementation_truncates_diff_to_cfg_limit(monkeypatch):
    diff = "a" * 100 + "b" * 14_900
    captured = _run_review_implementation_capturing(monkeypatch, diff, diff_truncation=100)
    assert "a" * 100 in captured["prompt"]
    assert "a" * 100 + "b" not in captured["prompt"]
    assert "bbb" not in captured["prompt"]
    assert "Diff truncated: showing the first 100 of 15000 characters" in captured["prompt"]


def test_review_implementation_has_no_hardcoded_diff_limit():
    import inspect

    assert "8000" not in inspect.getsource(review_implementation)


def test_truncate_review_diff_returns_short_diff_unchanged():
    assert implement_issue.truncate_review_diff("abc", 3) == "abc"


def test_truncate_review_diff_cuts_and_notes_long_diff():
    out = implement_issue.truncate_review_diff("abcdef", 4)
    assert out.startswith("abcd\n")
    assert "ef" not in out
    assert "Diff truncated: showing the first 4 of 6 characters" in out


# --- Lockfile tests ---


def test_acquire_lock_succeeds_when_no_lockfile(tmp_path):
    lock_path = tmp_path / ".autoloop.lock"
    assert acquire_lock(tmp_path) is True
    assert lock_path.exists()
    assert lock_path.read_text().strip() == str(os.getpid())


def test_acquire_lock_fails_when_pid_alive(tmp_path):
    lock_path = tmp_path / ".autoloop.lock"
    lock_path.write_text(str(os.getpid()))
    assert acquire_lock(tmp_path) is False


def test_acquire_lock_succeeds_when_pid_stale(tmp_path):
    lock_path = tmp_path / ".autoloop.lock"
    lock_path.write_text("999999999")
    assert acquire_lock(tmp_path) is True


def test_acquire_lock_logs_holder_pid_when_alive(tmp_path, capsys):
    lock_path = tmp_path / ".autoloop.lock"
    lock_path.write_text(str(os.getpid()))
    assert acquire_lock(tmp_path) is False
    assert f"Skipping run: lock held by PID {os.getpid()}" in capsys.readouterr().out


def test_acquire_lock_permission_error_treated_as_held(tmp_path, monkeypatch, capsys):
    """Regression: PID owned by another user raises PermissionError from os.kill."""
    lock_path = tmp_path / ".autoloop.lock"
    lock_path.write_text("12345")

    def fake_kill(pid, sig):
        raise PermissionError

    monkeypatch.setattr(implement_issue.os, "kill", fake_kill)
    assert acquire_lock(tmp_path) is False
    assert lock_path.read_text() == "12345"
    assert "Skipping run: lock held by PID 12345" in capsys.readouterr().out


def test_acquire_lock_replaces_stale_lock_on_process_lookup_error(tmp_path, monkeypatch):
    lock_path = tmp_path / ".autoloop.lock"
    lock_path.write_text("12345")

    def fake_kill(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(implement_issue.os, "kill", fake_kill)
    assert acquire_lock(tmp_path) is True
    assert lock_path.read_text().strip() == str(os.getpid())


def test_acquire_lock_replaces_invalid_lock_contents(tmp_path):
    lock_path = tmp_path / ".autoloop.lock"
    lock_path.write_text("not-a-pid")
    assert acquire_lock(tmp_path) is True
    assert lock_path.read_text().strip() == str(os.getpid())


def test_release_lock_removes_file(tmp_path):
    lock_path = tmp_path / ".autoloop.lock"
    lock_path.write_text(str(os.getpid()))
    release_lock(tmp_path)
    assert not lock_path.exists()


# --- log_run tests ---


def _history_path(repo_dir: Path) -> Path:
    """run_history.jsonl in the data dir of the RepoContext built for repo_dir."""
    return RepoContext(repo_dir).data_dir / "run_history.jsonl"


def test_log_run_writes_json_entry(repo_ctx):
    log_path = repo_ctx.data_dir / "run_history.jsonl"
    log_run(17, True, 2, 120.0, 5.00, 45000, 2300, 16832, 2903, ctx=repo_ctx, model="model-a")

    lines = log_path.read_text().strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["issue"] == 17
    assert entry["success"] is True
    assert entry["type"] == "implement"
    assert entry["model"] == "model-a"
    assert entry["cache_creation_tokens"] == 2903
    assert entry["cache_read_tokens"] == 16832
    assert "pr_number" not in entry


def test_log_run_review_entry_includes_cost_fields(repo_ctx):
    log_path = repo_ctx.data_dir / "run_history.jsonl"
    log_run(
        0,
        True,
        1,
        30.0,
        0.12,
        1500,
        300,
        100,
        50,
        ctx=repo_ctx,
        model="model-b",
        run_type="review",
        pr_number=42,
    )

    lines = log_path.read_text().strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["type"] == "review"
    assert entry["model"] == "model-b"
    assert entry["pr_number"] == 42
    assert entry["success"] is True
    assert entry["cost_usd"] == 0.12
    assert entry["input_tokens"] == 1500
    assert entry["output_tokens"] == 300
    assert entry["cache_read_tokens"] == 100
    assert entry["cache_creation_tokens"] == 50
    assert entry["duration_seconds"] == 30
    assert "timestamp" in entry
    assert "impl_cost_usd" not in entry
    assert "review_cost_usd" not in entry


def test_log_run_records_impl_and_review_cost_split(repo_ctx):
    """log_run records impl_cost_usd and review_cost_usd next to the total cost_usd."""
    log_run(
        42,
        True,
        1,
        60.0,
        1.40,
        ctx=repo_ctx,
        model="model-a",
        impl_cost_usd=1.0,
        review_cost_usd=0.4,
    )

    entry = json.loads((repo_ctx.data_dir / "run_history.jsonl").read_text().strip())
    assert entry["cost_usd"] == 1.40
    assert entry["impl_cost_usd"] == 1.00
    assert entry["review_cost_usd"] == 0.40


def test_load_run_history_reads_rows_with_and_without_model(repo_ctx):
    """Rows logged before #462 have no model key; they load next to rows that do."""
    from autoloop.eval import load_run_history

    log_path = repo_ctx.data_dir / "run_history.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    legacy = {"type": "implement", "issue": 1, "success": True, "attempts": 1}
    log_path.write_text(json.dumps(legacy) + "\n")
    log_run(2, True, 1, 60.0, 1.50, ctx=repo_ctx, model="model-a")

    rows = load_run_history(repo_ctx)

    assert [r["issue"] for r in rows] == [1, 2]
    assert "model" not in rows[0]
    assert rows[1]["model"] == "model-a"


def test_eval_reads_rows_with_and_without_phases(repo_ctx):
    """Lines logged before #758 have no phases."""
    from autoloop.eval import load_run_history

    log_run(1, True, 1, 60.0, 1.50, ctx=repo_ctx, model="model-a")
    phases = {"agent": 50.4, "other": 9.6}
    log_run(2, False, 1, 60.0, 1.50, ctx=repo_ctx, model="model-a", phases=phases)

    rows = load_run_history(repo_ctx)

    assert "phases" not in rows[0]
    assert rows[1]["phases"] == {"agent": 50, "other": 10}


# --- create_branch tests ---


def test_create_branch_calls_in_order(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    calls = []
    issue = {"number": 18, "title": "Pull latest main"}

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    branch = create_branch(issue)

    assert calls[0] == ["git", "checkout", "main"]
    assert calls[1] == ["git", "fetch", "origin", "main"]
    # Before anything is deleted, an earlier build's branch is looked up.
    assert calls[2][:2] == ["git", "for-each-ref"]
    assert calls[3] == ["git", "push", "origin", "--delete", branch]
    [checkout] = [c for c in calls[4:] if c[:2] == ["git", "checkout"]]
    assert checkout[-3:] == ["-B", branch, "origin/main"]


def test_create_branch_succeeds_when_branch_already_exists(monkeypatch):
    """Regression: stale branch from a closed PR should not block re-implementation."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    calls = []
    issue = {"number": 99, "title": "Re-implement after closed PR"}

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    branch = create_branch(issue)

    assert branch == "autoloop/99-re-implement-after-closed-pr"
    delete_calls = [c for c in calls if c[:4] == ["git", "push", "origin", "--delete"]]
    assert len(delete_calls) == 1
    assert branch in delete_calls[0]
    checkout_calls = [c for c in calls if c[:2] == ["git", "checkout"] and "-B" in c]
    assert len(checkout_calls) == 1
    assert branch in checkout_calls[0]


def test_create_branch_ignores_remote_delete_failure(monkeypatch):
    """Remote branch may not exist; the delete should fail silently."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    issue = {"number": 50, "title": "Fresh branch"}

    def fake_run(cmd, **kwargs):
        if cmd[:4] == ["git", "push", "origin", "--delete"]:
            return type("R", (), {"returncode": 1, "stderr": "not found"})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    branch = create_branch(issue)
    assert branch == "autoloop/50-fresh-branch"


# --- ensure_clean_main tests ---


def test_ensure_clean_main_stashes_edits_then_updates_the_default_branch(monkeypatch, capsys):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(implement_issue, "stash_edits", lambda *a: calls.append(a) or "stash@{0}")
    ensure_clean_main()

    assert calls == [
        (Path.cwd(), "main"),
        ["git", "checkout", "main"],
        ["git", "pull", "--ff-only", "origin", "main"],
    ]
    assert "stash@{0}" in capsys.readouterr().out


# --- implement_single_issue tests ---


def _without_own_work(monkeypatch):
    """Skip the look at the person's own files, which needs a real repo (test_build_own_work.py)."""
    own_work = SimpleNamespace(files=set(), find_in=lambda branch: [])
    monkeypatch.setattr(implement_issue, "note_own_work", lambda folder: own_work)


_FAKE_ISSUE = {"number": 42, "title": "Add feature", "body": "## Type\nfeature", "labels": []}


def test_implement_single_issue_returns_true_on_success(monkeypatch, tmp_path):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.chdir(tmp_path)
    log_path = _history_path(tmp_path)

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-add-feature"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: None)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is True
    assert log_path.exists()
    assert not (tmp_path / "autoloop").exists()
    entry = json.loads(log_path.read_text().strip())
    assert entry["success"] is True


def test_implement_single_issue_reports_permission_denials_in_pr_body(
    monkeypatch, tmp_path, capsys
):
    """Regression for #602: a denied delete must show up, not vanish silently."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.chdir(tmp_path)
    pr_bodies = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["gh", "pr", "create"]:
            pr_bodies.append(cmd[cmd.index("--body") + 1])
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    impl_result = _claude_result()
    impl_result.permission_denials = [
        {
            "tool_name": "Bash",
            "tool_use_id": "toolu_1",
            "tool_input": {"command": "rm src/pkg/old_fox.py"},
        }
    ]
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(
        implement_issue, "build_implementation_prompt", lambda issue, repo_dir=None: "prompt"
    )
    monkeypatch.setattr(implement_issue, "run_claude", lambda *a, **kw: impl_result)
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-add-feature"
    )
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )

    implement_single_issue(_FAKE_ISSUE)

    assert len(pr_bodies) == 1
    assert "## Permission Denials" in pr_bodies[0]
    assert "rm src/pkg/old_fox.py" in pr_bodies[0]
    assert "Permission denied: Bash: rm src/pkg/old_fox.py" in capsys.readouterr().out


def test_implement_single_issue_dedupes_shortened_denials_across_attempts(monkeypatch, tmp_path):
    """Regression for #632: attempts that differ only in the omitted body give one entry."""
    _without_own_work(monkeypatch)
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=2))
    monkeypatch.chdir(tmp_path)
    results = []
    for word in ("quick", "brown"):
        result = _claude_result()
        result.permission_denials = [
            {"tool_name": "Bash", "tool_input": {"command": f"cat > a.txt <<EOF\n{word}\nEOF"}}
        ]
        results.append(result)
    verdicts = iter([(False, "Tests failed"), (True, "")])
    reported = []

    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda cmd, **kw: type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})(),
    )
    monkeypatch.setattr(implement_issue, "implement", lambda issue, **kw: results.pop(0))
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-add-feature"
    )
    monkeypatch.setattr(implement_issue, "verify_implementation", lambda *a, **kw: next(verdicts))
    monkeypatch.setattr(implement_issue, "mutation_gate", lambda *a, **kw: None)
    monkeypatch.setattr(implement_issue, "check_test_integrity", lambda *a, **kw: IntegrityReport())
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )
    monkeypatch.setattr(
        implement_issue,
        "create_pr",
        lambda *a, permission_denials=None, **kw: reported.extend(permission_denials),
    )

    implement_single_issue(_FAKE_ISSUE)

    assert results == []
    assert reported == ["Bash: cat > a.txt <<EOF [1 lines omitted]"]


def test_implement_single_issue_uses_cfg_max_retries(monkeypatch, tmp_path):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=2))
    monkeypatch.chdir(tmp_path)

    attempt_count = [0]

    def fake_implement(issue, previous_errors=None, **kwargs):
        attempt_count[0] += 1
        return _claude_result()

    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )
    monkeypatch.setattr(implement_issue, "implement", fake_implement)
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: False)
    monkeypatch.setattr(
        implement_issue,
        "verify_implementation",
        lambda branch, issue_body="", title="", repo_dir=None: (False, "Tests failed"),
    )
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)

    implement_single_issue(_FAKE_ISSUE)
    assert attempt_count[0] == 2


def test_implement_single_issue_returns_false_after_all_retries(monkeypatch, tmp_path):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.chdir(tmp_path)

    attempt_count = [0]

    def fake_implement(issue, previous_errors=None, **kwargs):
        attempt_count[0] += 1
        return _claude_result()

    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )
    monkeypatch.setattr(implement_issue, "implement", fake_implement)
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: False)
    monkeypatch.setattr(
        implement_issue,
        "verify_implementation",
        lambda branch, issue_body="", title="", repo_dir=None: (False, "Tests failed"),
    )
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is False
    assert attempt_count[0] == 3


def test_implement_single_issue_raises_systemic_error_on_unexpected_exception(monkeypatch):
    import pytest

    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.setattr(implement_issue, "ensure_clean_main", lambda repo_dir=None: None)
    monkeypatch.setattr(implement_issue, "design_gate", lambda i, require_design=False, **kw: True)

    def exploding_run(cmd, **kwargs):
        raise RuntimeError("unexpected failure")

    monkeypatch.setattr(implement_issue.subprocess, "run", exploding_run)

    with pytest.raises(SystemicError, match="unexpected failure"):
        implement_single_issue({"number": 99, "title": "Exploding issue", "body": "", "labels": []})


def test_implement_single_issue_logs_summed_token_totals(monkeypatch, tmp_path):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.chdir(tmp_path)
    log_path = _history_path(tmp_path)

    results = iter(
        [
            _claude_result(
                cost_usd=1.0,
                input_tokens=100,
                output_tokens=10,
                cache_read_tokens=5,
                cache_creation_tokens=50,
            ),
            _claude_result(
                cost_usd=2.5,
                input_tokens=250,
                output_tokens=30,
                cache_read_tokens=15,
                cache_creation_tokens=75,
            ),
        ]
    )
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: next(results)
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-test"
    )
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: None)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: False)

    verify_calls = [0]

    def fake_verify(branch, issue_body="", title="", repo_dir=None):
        verify_calls[0] += 1
        if verify_calls[0] < 2:
            return False, "attempt 1 failed"
        return True, ""

    monkeypatch.setattr(implement_issue, "verify_implementation", fake_verify)
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )

    assert implement_single_issue(_FAKE_ISSUE) is True
    entry = json.loads(log_path.read_text().strip())
    assert entry["cost_usd"] == 3.5
    assert entry["input_tokens"] == 350
    assert entry["output_tokens"] == 40
    assert entry["cache_read_tokens"] == 20
    assert entry["cache_creation_tokens"] == 125


# --- implement with previous_errors ---


def test_implement_appends_previous_errors_to_prompt(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(
        implement_issue, "build_implementation_prompt", lambda issue, repo_dir=None: "BASE_PROMPT"
    )
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    implement({"number": 1, "title": "Test", "body": ""}, previous_errors="test failure output")

    prompt_arg = captured["cmd"][-1]
    assert "Previous Attempt Failed" in prompt_arg
    assert "test failure output" in prompt_arg


def test_implement_no_previous_errors_omits_section(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(
        implement_issue, "build_implementation_prompt", lambda issue, repo_dir=None: "BASE_PROMPT"
    )
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)

    implement({"number": 1, "title": "Test", "body": ""})

    prompt_arg = captured["cmd"][-1]
    assert "Previous Attempt Failed" not in prompt_arg


# --- parent_issue_number tests ---


def test_parent_issue_number_found():
    issue = {"body": "Some text\nParent issue: #28\nmore"}
    assert parent_issue_number(issue) == 28


def test_parent_issue_number_none_when_standalone():
    issue = {"body": "A standalone issue with no parent reference"}
    assert parent_issue_number(issue) is None


# --- priority_rank tests ---


def test_priority_rank_orders_labels():
    p0 = {"labels": [{"name": "p0"}]}
    p1 = {"labels": [{"name": "p1"}]}
    p2 = {"labels": [{"name": "p2"}]}
    assert priority_rank(p0) < priority_rank(p1) < priority_rank(p2)


# --- select_top_issue tests ---


def _sub(number, parent, priority=None):
    labels = [{"name": priority}] if priority else []
    return {
        "number": number,
        "title": f"Step for #{parent}",
        "body": f"Parent issue: #{parent}",
        "labels": labels,
    }


def _standalone(number, priority=None):
    labels = [{"name": priority}] if priority else []
    return {
        "number": number,
        "title": f"Standalone #{number}",
        "body": "No parent here",
        "labels": labels,
    }


def test_select_top_issue_empty_returns_none():
    assert select_top_issue([]) is None


def test_select_top_issue_prefers_group_with_most_sub_issues(monkeypatch):
    monkeypatch.setattr(implement_issue, "dependencies_met", lambda i: True)
    issues = [
        _sub(101, parent=30),
        _sub(102, parent=28),
        _sub(103, parent=28),
    ]
    chosen = select_top_issue(issues)
    assert parent_issue_number(chosen) == 28


def test_select_top_issue_returns_lowest_step_within_group(monkeypatch):
    monkeypatch.setattr(implement_issue, "dependencies_met", lambda i: True)
    issues = [
        _sub(103, parent=28),
        _sub(101, parent=28),
        _sub(102, parent=28),
    ]
    chosen = select_top_issue(issues)
    assert chosen["number"] == 101


def test_select_top_issue_filters_unmet_dependencies(monkeypatch):
    monkeypatch.setattr(implement_issue, "dependencies_met", lambda i: i["number"] != 10)
    issues = [
        _standalone(10, priority="p0"),
        _standalone(11, priority="p1"),
    ]
    chosen = select_top_issue(issues)
    assert chosen["number"] == 11


# --- design_required tests ---


def test_design_required_true_with_flag():
    issue = {"number": 1, "labels": []}
    assert design_required(issue, require_design=True) is True


def test_design_required_true_with_label():
    issue = {"number": 1, "labels": [{"name": "design-required"}]}
    assert design_required(issue) is True


def test_design_required_false_without_flag_or_label():
    issue = {"number": 1, "labels": [{"name": "ready"}]}
    assert design_required(issue) is False


# --- has_needs_design_label tests ---


def test_has_needs_design_label_true():
    issue = {"labels": [{"name": "needs-design"}, {"name": "ready"}]}
    assert has_needs_design_label(issue) is True


def test_has_needs_design_label_false():
    issue = {"labels": [{"name": "ready"}]}
    assert has_needs_design_label(issue) is False


# --- design_gate tests ---


def test_design_gate_skips_when_not_required():
    issue = {"number": 44, "title": "T", "body": "b", "labels": []}
    assert design_gate(issue, require_design=False) is True


def test_design_gate_generates_design_when_missing(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    issue = {"number": 44, "title": "T", "body": "b", "labels": []}
    events = {}

    monkeypatch.setattr(implement_issue, "has_design_comment", lambda n: False)
    monkeypatch.setattr(
        implement_issue, "design_issue", lambda i, repo_dir=None: "generated design"
    )
    monkeypatch.setattr(implement_issue, "post_design", lambda n, d: events.update(posted=(n, d)))
    monkeypatch.setattr(
        implement_issue, "add_needs_design_label", lambda n: events.update(labeled=n)
    )

    assert design_gate(issue, require_design=True) is False
    assert events["posted"] == (44, "generated design")


def test_design_gate_proceeds_when_design_approved(monkeypatch):
    issue = {"number": 44, "title": "T", "body": "b", "labels": [{"name": "design-required"}]}
    monkeypatch.setattr(implement_issue, "has_design_comment", lambda n: True)
    assert design_gate(issue, require_design=True) is True


# --- build_changed_files_manifest tests ---


def test_build_changed_files_manifest_formats_file_list():
    files = ["src/autoloop/cli.py", "tests/test_cli.py"]
    result = build_changed_files_manifest(files)
    assert result == "- src/autoloop/cli.py\n- tests/test_cli.py"


def test_build_changed_files_manifest_empty_list():
    assert "(no files changed)" in build_changed_files_manifest([])


# --- review prompt grounding tests ---


def test_review_prompt_contains_grounding_instruction():
    assert "ONLY report issues you can directly point to" in REVIEW_PROMPT
    assert "Do not infer, assume, or speculate" in REVIEW_PROMPT
    assert "{changed_files}" in REVIEW_PROMPT
    assert "{file_count}" in REVIEW_PROMPT


def test_review_implementation_includes_file_manifest(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(impl_model="haiku"))
    captured = {}

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "git" and "--name-only" in cmd:
            return type(
                "R",
                (),
                {"returncode": 0, "stdout": "src/foo.py\ntests/test_foo.py\n", "stderr": ""},
            )()
        if isinstance(cmd, list) and cmd[0] == "git":
            return type("R", (), {"returncode": 0, "stdout": "diff content", "stderr": ""})()
        captured["prompt"] = cmd
        return type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps(
                    {"result": '{"approved": true, "issues": [], "summary": "ok"}'}
                ),
                "stderr": "",
            },
        )()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    review_implementation({"number": 1, "title": "T", "body": ""}, "branch")

    prompt_str = " ".join(str(x) for x in captured["prompt"])
    assert "src/foo.py" in prompt_str
    assert "tests/test_foo.py" in prompt_str
    assert "2 files" in prompt_str
    assert "ONLY report issues" in prompt_str


def test_review_implementation_prompt_contains_issue_number_title_and_body(monkeypatch):
    """Regression for #591: the shared prompt still carries the real issue."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(impl_model="haiku"))
    captured = {}

    def fake_claude(prompt, *args, **kwargs):
        captured["prompt"] = prompt
        return ClaudeResult(
            text='{"approved": true, "issues": [], "summary": "ok"}',
            cost_usd=0,
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=0,
            cache_creation_tokens=0,
            success=True,
        )

    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **k: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )
    monkeypatch.setattr(implement_issue, "run_claude", fake_claude)
    review_implementation(
        {"number": 314, "title": "Add gadget", "body": "- [ ] Gadget logs its id"},
        "branch",
    )

    prompt = captured["prompt"]
    assert "Issue #314: Add gadget" in prompt
    assert "- [ ] Gadget logs its id" in prompt
    assert "PR description" not in prompt


def test_format_issue_section():
    assert format_issue_section(7, "Title", "Body text") == "Issue #7: Title\nBody text"
    assert format_issue_section(7, "Title", "") == "Issue #7: Title\n"


def test_format_missing_issue_section_states_criteria_unavailable():
    section = format_missing_issue_section("no linked issue")
    assert "no linked issue" in section
    assert "acceptance criteria were not available" in section
    assert "Issue #" not in section


def test_format_pr_description_section_labels_description():
    section = format_pr_description_section("All tests pass")
    assert "PR description" in section
    assert "not the issue" in section
    assert "All tests pass" in section
    assert "(empty)" in format_pr_description_section("")


def test_review_implementation_uses_gh_pr_diff_when_pr_number_given(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(impl_model="haiku", repo="acme-corp/w"))
    captured_calls = []

    def fake_run(cmd, **kwargs):
        captured_calls.append(cmd)
        if isinstance(cmd, list) and cmd[:3] == ["gh", "pr", "diff"] and "--name-only" in cmd:
            return type("R", (), {"returncode": 0, "stdout": "src/foo.py\n", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["gh", "pr", "diff"]:
            return type("R", (), {"returncode": 0, "stdout": "gh diff content", "stderr": ""})()
        if isinstance(cmd, list) and cmd[0] == "git":
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps(
                    {"result": '{"approved": true, "issues": [], "summary": "ok"}'}
                ),
                "stderr": "",
            },
        )()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    review_implementation({"number": 1, "title": "T", "body": ""}, "branch", pr_number=99)

    gh_diff_calls = [
        c for c in captured_calls if isinstance(c, list) and c[:3] == ["gh", "pr", "diff"]
    ]
    assert len(gh_diff_calls) == 2
    assert "--repo" in gh_diff_calls[0]
    assert gh_diff_calls[0][gh_diff_calls[0].index("--repo") + 1] == "acme-corp/w"

    git_diff_calls = [
        c
        for c in captured_calls
        if isinstance(c, list) and c[:2] == ["git", "diff"] and "main.." in str(c)
    ]
    assert len(git_diff_calls) == 0


def test_review_implementation_falls_back_to_git_diff_without_pr_number(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(impl_model="haiku"))
    captured_calls = []

    def fake_run(cmd, **kwargs):
        captured_calls.append(cmd)
        if isinstance(cmd, list) and cmd[0] == "git":
            return type("R", (), {"returncode": 0, "stdout": "diff content", "stderr": ""})()
        return type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps(
                    {"result": '{"approved": true, "issues": [], "summary": "ok"}'}
                ),
                "stderr": "",
            },
        )()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    review_implementation({"number": 1, "title": "T", "body": ""}, "branch")

    git_diff_calls = [
        c
        for c in captured_calls
        if isinstance(c, list) and c[:2] == ["git", "diff"] and "origin/main...branch" in c
    ]
    assert len(git_diff_calls) >= 1

    gh_diff_calls = [
        c for c in captured_calls if isinstance(c, list) and c[:3] == ["gh", "pr", "diff"]
    ]
    assert len(gh_diff_calls) == 0


def test_review_implementation_fetches_origin_main_on_fallback(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(impl_model="haiku"))
    captured_calls = []

    def fake_run(cmd, **kwargs):
        captured_calls.append(cmd)
        if isinstance(cmd, list) and cmd[0] == "git":
            return type("R", (), {"returncode": 0, "stdout": "diff content", "stderr": ""})()
        return type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps(
                    {"result": '{"approved": true, "issues": [], "summary": "ok"}'}
                ),
                "stderr": "",
            },
        )()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    review_implementation({"number": 1, "title": "T", "body": ""}, "branch")

    fetch_calls = [
        c for c in captured_calls if isinstance(c, list) and c == ["git", "fetch", "origin", "main"]
    ]
    assert len(fetch_calls) == 1


# --- parse_review_response tests ---


def test_parse_review_response_approved():
    approved, feedback = parse_review_response(
        '{"approved": true, "issues": [], "summary": "looks good"}'
    )
    assert approved is True
    assert feedback == "looks good"


def test_parse_review_response_rejected_lists_issues():
    approved, feedback = parse_review_response(
        '{"approved": false, "issues": ["missing test", "wrong pattern"], "summary": "no"}'
    )
    assert approved is False
    assert "missing test" in feedback


def test_parse_review_response_non_json_is_failure():
    approved, feedback = parse_review_response("this is not json at all")
    assert approved is False
    assert "not valid JSON" in feedback


def test_parse_review_response_strips_code_fence():
    text = '```json\n{"approved": true, "issues": [], "summary": "ok"}\n```'
    approved, feedback = parse_review_response(text)
    assert approved is True


_REJECTED_REVIEW = (
    '{"approved": false, "issues": ["missing test", "wrong pattern"], "summary": "no"}'
)


@pytest.mark.parametrize(
    "text",
    [
        _REJECTED_REVIEW,
        f"```json\n{_REJECTED_REVIEW}\n```",
        f"```python\ndef f():\n    return {{'a': 1}}\n```\n\n{_REJECTED_REVIEW}",
        f"```python\nx = {{}}\n```\n```json\n{_REJECTED_REVIEW}\n```",
        f"I looked at the diff and found two problems.\n\n{_REJECTED_REVIEW}",
        f"Verdict follows: {{not json}}\n{_REJECTED_REVIEW}\nThanks.",
    ],
    ids=["bare", "fenced", "code-then-json", "code-then-fenced-json", "prose-then-json", "noisy"],
)
def test_parse_review_response_tolerates_common_formats(text):
    # Regression (#609): fenced JSON, code-then-JSON, and prose-then-bare-JSON parse alike.
    assert parse_review_response(text) == parse_review_response(_REJECTED_REVIEW)
    assert parse_review_findings(text) == ["missing test", "wrong pattern"]


def test_parse_review_response_json_without_approved_is_malformed():
    approved, feedback = parse_review_response('{"summary": "no verdict"}')
    assert approved is False
    assert "malformed" in feedback


def test_parse_review_findings_empty_when_approved_or_unparseable():
    assert parse_review_findings('{"approved": true, "summary": "ok"}') == []
    assert parse_review_findings('{"approved": false, "issues": "not a list"}') == []
    assert parse_review_findings("no json here") == []


# --- _get_last_review_comment tests ---


def _fake_comments(monkeypatch, bodies, returncode=0):
    payload = json.dumps({"comments": [{"body": b} for b in bodies]})

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode, stdout=payload, stderr="")

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)


def test_get_last_review_comment_returns_latest_marker_comment(monkeypatch):
    older = f"{REVIEW_FAILURE_MARKER}\n**Semantic review failed:**\nold finding"
    latest = f"{REVIEW_FAILURE_MARKER}\n**Mutation gate failed:**\nnew finding"
    _fake_comments(monkeypatch, [older, latest, "**Review passed:** unrelated"])
    assert _get_last_review_comment(7, "acme-corp/widget") == latest


def test_get_last_review_comment_skips_newer_fix_pr_comment(monkeypatch):
    review = f"{REVIEW_FAILURE_MARKER}\n**Semantic review failed:**\nreal finding"
    fix_pr = (
        f"{implement_issue.FIX_PR_COMMENT_PREFIX} Failed — could not fix failing checks.\n"
        f"{REVIEW_FAILURE_MARKER} review-pr quoted"
    )
    _fake_comments(monkeypatch, [review, fix_pr])
    assert _get_last_review_comment(7, "acme-corp/widget") == review


def test_get_last_review_comment_ignores_comments_without_marker(monkeypatch):
    _fake_comments(monkeypatch, ["**AutoLoop review-pr:** no marker", "mentions review-pr"])
    assert _get_last_review_comment(7, "acme-corp/widget") == ""


def test_get_last_review_comment_gh_failure_returns_empty(monkeypatch):
    _fake_comments(monkeypatch, [f"{REVIEW_FAILURE_MARKER}\nx"], returncode=1)
    assert _get_last_review_comment(7, "acme-corp/widget") == ""


# --- implement_targeted_issue tests ---


def test_implement_targeted_issue_bypasses_ready_and_points(monkeypatch, capsys):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    targeted = {"number": 28, "title": "Five point issue", "body": "", "labels": []}
    monkeypatch.setattr(implement_issue, "get_issue_by_number", lambda n: targeted)
    monkeypatch.setattr(implement_issue, "dependencies_met", lambda issue: True)

    implemented = []
    monkeypatch.setattr(
        implement_issue,
        "implement_single_issue",
        lambda issue, require_design=False, auto_fix=False, ctx=None: (
            implemented.append(issue["number"]) or True
        ),
    )

    assert implement_targeted_issue(28) is True
    assert implemented == [28]


def test_implement_targeted_issue_aborts_on_unmet_deps(monkeypatch, capsys):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    targeted = {"number": 28, "title": "Blocked", "body": "Depends on: #5", "labels": []}
    monkeypatch.setattr(implement_issue, "get_issue_by_number", lambda n: targeted)
    monkeypatch.setattr(implement_issue, "dependencies_met", lambda issue: False)

    assert implement_targeted_issue(28) is False
    assert "dependencies not met" in capsys.readouterr().out


def test_implement_targeted_issue_aborts_when_fetch_fails(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    failed = subprocess.CompletedProcess([], 1, "", "error connecting to api.github.com")
    monkeypatch.setattr(implement_issue.subprocess, "run", lambda *a, **kw: failed)

    with pytest.raises(SystemicError, match="#28: could not fetch issue: error connecting"):
        implement_targeted_issue(28)


# --- main() tests ---


def test_main_default_implements_one_issue(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(implement_issue, "load_config", lambda path=None: _test_cfg())
    monkeypatch.setattr(
        implement_issue, "detect_active_claude_session", lambda project_dir=None: False
    )

    issues = [{"number": 1, "title": "Issue one", "body": "", "labels": []}]
    call_count = [0]

    def fake_get_top(exclude=frozenset()):
        if call_count[0] < len(issues):
            return issues[call_count[0]]
        return None

    monkeypatch.setattr(implement_issue, "get_top_ready_issue", fake_get_top)
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    def fake_implement_single(
        issue, require_design=False, auto_fix=False, ctx=None, created_prs=None
    ):
        call_count[0] += 1
        return True

    monkeypatch.setattr(implement_issue, "implement_single_issue", fake_implement_single)

    implement_issue.cfg = None
    implement_issue.main()
    out = capsys.readouterr().out
    assert "Implemented 1 issue(s), 0 failed this run." in out
    assert call_count[0] == 1


def test_main_no_ready_issues_prints_message(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(implement_issue, "load_config", lambda path=None: _test_cfg())
    monkeypatch.setattr(
        implement_issue, "detect_active_claude_session", lambda project_dir=None: False
    )
    monkeypatch.setattr(implement_issue, "get_top_ready_issue", lambda exclude=frozenset(): None)
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    implement_issue.cfg = None
    implement_issue.main()
    out = capsys.readouterr().out
    assert "No more ready issues." in out


def test_main_issue_flag_targets_specific_issue(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(implement_issue, "load_config", lambda path=None: _test_cfg())
    monkeypatch.setattr(
        implement_issue, "detect_active_claude_session", lambda project_dir=None: False
    )
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    targeted = []
    monkeypatch.setattr(
        implement_issue,
        "implement_targeted_issue",
        lambda number, require_design=False, auto_fix=False, ctx=None, ignore_open_prs=False: (
            targeted.append(number) or True
        ),
    )

    implement_issue.cfg = None
    implement_issue.main(issue=28)
    assert targeted == [28]


# --- main() loop: non-systemic vs systemic failure behavior ---


def test_main_continues_to_next_issue_on_non_systemic_failure(monkeypatch, tmp_path, capsys):
    """Non-systemic failure (False return) skips to the next ready issue."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(implement_issue, "load_config", lambda path=None: _test_cfg())
    monkeypatch.setattr(
        implement_issue, "detect_active_claude_session", lambda project_dir=None: False
    )
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    issues = [
        {"number": 10, "title": "Bad issue", "body": "", "labels": []},
        {"number": 11, "title": "Good issue", "body": "", "labels": []},
    ]
    call_idx = [0]

    def fake_get_top(exclude=frozenset()):
        if call_idx[0] < len(issues):
            issue = issues[call_idx[0]]
            call_idx[0] += 1
            return issue
        return None

    monkeypatch.setattr(implement_issue, "get_top_ready_issue", fake_get_top)

    attempted = []

    def fake_implement_single(
        issue, require_design=False, auto_fix=False, ctx=None, created_prs=None
    ):
        attempted.append(issue["number"])
        return issue["number"] != 10

    monkeypatch.setattr(implement_issue, "implement_single_issue", fake_implement_single)

    implement_issue.cfg = None
    implement_issue.main(max_issues=5)
    out = capsys.readouterr().out
    assert attempted == [10, 11]
    assert "Implemented 1 issue(s), 1 failed this run." in out


def test_main_continues_past_multiple_non_systemic_failures(monkeypatch, tmp_path, capsys):
    """Multiple non-systemic failures in a row still reach the eventual success."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(implement_issue, "load_config", lambda path=None: _test_cfg())
    monkeypatch.setattr(
        implement_issue, "detect_active_claude_session", lambda project_dir=None: False
    )
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    issues = [
        {"number": 10, "title": "Bad one", "body": "", "labels": []},
        {"number": 11, "title": "Bad two", "body": "", "labels": []},
        {"number": 12, "title": "Good one", "body": "", "labels": []},
    ]
    call_idx = [0]

    def fake_get_top(exclude=frozenset()):
        if call_idx[0] < len(issues):
            issue = issues[call_idx[0]]
            call_idx[0] += 1
            return issue
        return None

    monkeypatch.setattr(implement_issue, "get_top_ready_issue", fake_get_top)

    attempted = []

    def fake_implement_single(
        issue, require_design=False, auto_fix=False, ctx=None, created_prs=None
    ):
        attempted.append(issue["number"])
        return issue["number"] == 12

    monkeypatch.setattr(implement_issue, "implement_single_issue", fake_implement_single)

    implement_issue.cfg = None
    implement_issue.main(max_issues=5)
    assert attempted == [10, 11, 12]
    assert "Implemented 1 issue(s), 2 failed this run." in capsys.readouterr().out


def test_main_aborts_on_systemic_failure(monkeypatch, tmp_path, capsys):
    """SystemicError aborts the run immediately, skipping remaining issues."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(implement_issue, "load_config", lambda path=None: _test_cfg())
    monkeypatch.setattr(
        implement_issue, "detect_active_claude_session", lambda project_dir=None: False
    )
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    issues = [
        {"number": 10, "title": "Systemic issue", "body": "", "labels": []},
        {"number": 11, "title": "Never reached", "body": "", "labels": []},
    ]
    call_idx = [0]

    def fake_get_top(exclude=frozenset()):
        if call_idx[0] < len(issues):
            issue = issues[call_idx[0]]
            call_idx[0] += 1
            return issue
        return None

    monkeypatch.setattr(implement_issue, "get_top_ready_issue", fake_get_top)

    attempted = []

    def fake_implement_single(
        issue, require_design=False, auto_fix=False, ctx=None, created_prs=None
    ):
        attempted.append(issue["number"])
        raise SystemicError("git auth failed")

    monkeypatch.setattr(implement_issue, "implement_single_issue", fake_implement_single)

    implement_issue.cfg = None
    with pytest.raises(SystemicError, match="git auth failed"):
        implement_issue.main(max_issues=5)
    out = capsys.readouterr().out
    assert attempted == [10]
    assert "Implemented 0 issue(s), 1 failed this run." in out


def test_main_aborts_on_systemic_after_successful_issue(monkeypatch, tmp_path, capsys):
    """A systemic failure after one success aborts, preserving the count."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(implement_issue, "load_config", lambda path=None: _test_cfg())
    monkeypatch.setattr(
        implement_issue, "detect_active_claude_session", lambda project_dir=None: False
    )
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    issues = [
        {"number": 10, "title": "OK issue", "body": "", "labels": []},
        {"number": 11, "title": "Systemic fail", "body": "", "labels": []},
        {"number": 12, "title": "Never reached", "body": "", "labels": []},
    ]
    call_idx = [0]

    def fake_get_top(exclude=frozenset()):
        if call_idx[0] < len(issues):
            issue = issues[call_idx[0]]
            call_idx[0] += 1
            return issue
        return None

    monkeypatch.setattr(implement_issue, "get_top_ready_issue", fake_get_top)

    attempted = []

    def fake_implement_single(
        issue, require_design=False, auto_fix=False, ctx=None, created_prs=None
    ):
        attempted.append(issue["number"])
        if issue["number"] == 11:
            raise SystemicError("disk full")
        return True

    monkeypatch.setattr(implement_issue, "implement_single_issue", fake_implement_single)

    implement_issue.cfg = None
    with pytest.raises(SystemicError, match="disk full"):
        implement_issue.main(max_issues=5)
    out = capsys.readouterr().out
    assert attempted == [10, 11]
    assert "Implemented 1 issue(s), 1 failed this run." in out


def test_main_releases_lock_on_systemic_failure(monkeypatch, tmp_path):
    """Lock is released even when the loop aborts on SystemicError."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(implement_issue, "load_config", lambda path=None: _test_cfg())
    monkeypatch.setattr(
        implement_issue, "detect_active_claude_session", lambda project_dir=None: False
    )
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    issues = [{"number": 10, "title": "Fail", "body": "", "labels": []}]
    call_idx = [0]

    def fake_get_top(exclude=frozenset()):
        if call_idx[0] < len(issues):
            issue = issues[call_idx[0]]
            call_idx[0] += 1
            return issue
        return None

    monkeypatch.setattr(implement_issue, "get_top_ready_issue", fake_get_top)

    def fake_implement_single(
        issue, require_design=False, auto_fix=False, ctx=None, created_prs=None
    ):
        raise SystemicError("auth error")

    monkeypatch.setattr(implement_issue, "implement_single_issue", fake_implement_single)

    implement_issue.cfg = None
    with pytest.raises(SystemicError, match="auth error"):
        implement_issue.main(max_issues=5)
    lock_path = tmp_path / ".autoloop.lock"
    assert not lock_path.exists()


# --- main() loop: one attempt per issue per run (#597) ---


def _issue(number: int, *labels: str, title: str = "fix: The quick brown fox", body: str = ""):
    return {
        "number": number,
        "title": title,
        "body": body,
        "labels": [{"name": name} for name in ("ready", *labels)],
    }


def _setup_batch_main(monkeypatch, tmp_path, ready: list[dict], **cfg_overrides) -> list:
    """Run main() against a fake `gh issue list` that always returns *ready*.

    The fake never changes labels, as when a failed issue keeps `ready`. It fails the
    test after 10 listings so a re-pick loop cannot hang the suite. Returns the list of
    every command passed to subprocess.run.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        implement_issue, "load_config", lambda path=None: _test_cfg(**cfg_overrides)
    )
    monkeypatch.setattr(
        implement_issue, "detect_active_claude_session", lambda project_dir=None: False
    )
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)
    monkeypatch.setattr(implement_issue, "run_prune", lambda ctx: None)
    monkeypatch.setattr(implement_issue, "_refresh_review_queue_safely", lambda: None)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        listings = sum(c[:3] == ["gh", "issue", "list"] for c in calls)
        assert listings <= 10, "main() keeps picking issues it already tried"
        stdout = json.dumps(ready) if cmd[:3] == ["gh", "issue", "list"] else ""
        return type("R", (), {"returncode": 0, "stdout": stdout, "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    implement_issue.cfg = None
    return calls


def test_main_tries_a_failing_issue_once(monkeypatch, tmp_path, capsys):
    """Regression (#597): a failed issue that keeps `ready` is not picked again."""
    _setup_batch_main(monkeypatch, tmp_path, [_issue(42)])
    attempted = []
    monkeypatch.setattr(
        implement_issue,
        "implement_single_issue",
        lambda issue, **kw: attempted.append(issue["number"]) or False,
    )

    implement_issue.main(max_issues=1)

    assert attempted == [42]
    assert "Implemented 0 issue(s), 1 failed this run." in capsys.readouterr().out


def test_main_tries_each_failing_issue_once(monkeypatch, tmp_path, capsys):
    """With max_issues=3 and three failing ready issues, each is tried exactly once."""
    _setup_batch_main(monkeypatch, tmp_path, [_issue(41), _issue(42), _issue(43)])
    attempted = []
    monkeypatch.setattr(
        implement_issue,
        "implement_single_issue",
        lambda issue, **kw: attempted.append(issue["number"]) or False,
    )

    implement_issue.main(max_issues=3)

    assert sorted(attempted) == [41, 42, 43]
    assert "Implemented 0 issue(s), 3 failed this run." in capsys.readouterr().out


def test_main_stops_when_only_tried_issues_remain(monkeypatch, tmp_path, capsys):
    """A large max_issues ends the run once every ready issue has had its attempt."""
    _setup_batch_main(monkeypatch, tmp_path, [_issue(41), _issue(42)])
    attempted = []
    monkeypatch.setattr(
        implement_issue,
        "implement_single_issue",
        lambda issue, **kw: attempted.append(issue["number"]) or issue["number"] == 41,
    )

    implement_issue.main(max_issues=15)

    out = capsys.readouterr().out
    assert sorted(attempted) == [41, 42]
    assert "No more ready issues." in out
    assert "Implemented 1 issue(s), 1 failed this run." in out


def test_main_protected_path_issue_is_skipped_once(monkeypatch, tmp_path, capsys):
    """Live trigger shape (#597): an issue whose spec names a protected file was picked
    every few seconds until the run timed out; it is now skipped once and the run ends."""
    issue = _issue(42, "p1", body="**Files:** `autoloop.toml`")
    calls = _setup_batch_main(monkeypatch, tmp_path, [issue], protected_paths=["autoloop.toml"])

    implement_issue.main(max_issues=15)

    out = capsys.readouterr().out
    assert out.count("#42: touches protected path, skipping.") == 1
    assert "No more ready issues." in out
    assert "Implemented 0 issue(s), 1 failed this run." in out
    assert sum(cmd[:3] == ["gh", "issue", "edit"] for cmd in calls) == 1


@pytest.mark.parametrize("label", ["needs-human", "needs-design", "external"])
def test_get_top_ready_issue_skips_parked_issue(monkeypatch, label):
    """A ready issue that also has needs-human, needs-design or external is not picked."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    stdout = json.dumps([_issue(42, label)])
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda cmd, **kw: type("R", (), {"returncode": 0, "stdout": stdout})(),
    )

    assert implement_issue.get_top_ready_issue() is None


def test_get_top_ready_issue_skips_excluded_numbers(monkeypatch):
    """Issue numbers in `exclude` are passed over for the next ready issue."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    stdout = json.dumps([_issue(41, "p0"), _issue(42, "p1")])
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda cmd, **kw: type("R", (), {"returncode": 0, "stdout": stdout})(),
    )

    assert implement_issue.get_top_ready_issue()["number"] == 41
    assert implement_issue.get_top_ready_issue(exclude={41})["number"] == 42
    assert implement_issue.get_top_ready_issue(exclude={41, 42}) is None


def test_main_issue_flag_runs_needs_human_issue(monkeypatch, tmp_path):
    """`implement --issue N` still implements an issue labelled needs-human."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(implement_issue, "load_config", lambda path=None: _test_cfg())
    monkeypatch.setattr(
        implement_issue, "detect_active_claude_session", lambda project_dir=None: False
    )
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)
    monkeypatch.setattr(implement_issue, "run_prune", lambda ctx: None)
    monkeypatch.setattr(implement_issue, "_refresh_review_queue_safely", lambda: None)
    monkeypatch.setattr(implement_issue, "get_issue_by_number", lambda n: _issue(n, "needs-human"))
    attempted = []
    monkeypatch.setattr(
        implement_issue,
        "implement_single_issue",
        lambda issue, **kw: attempted.append(issue["number"]) or True,
    )

    implement_issue.cfg = None
    implement_issue.main(issue=42)

    assert attempted == [42]


# --- open PRs that already close the issue (#653) ---


def _closing_pr(number=77, branch="fix-fox", *, fork=False, repo="acme-corp/widget", **extra):
    return {
        "number": number,
        "url": f"https://github.com/{repo}/pull/{number}",
        "state": "OPEN",
        "isCrossRepository": fork,
        "headRefName": branch,
        "repository": {"nameWithOwner": repo},
        **extra,
    }


def _pr_reply(*prs, repo="acme-corp/widget") -> tuple[int, str, str]:
    """(returncode, stdout, stderr) of a lookup that finds *prs*."""
    issue = {"closedByPullRequestsReferences": {"nodes": list(prs)}}
    data = {"data": {"repository": {"nameWithOwner": repo, "issue": issue}}}
    return 0, json.dumps(data), ""


FAILED_LOOKUPS = {
    "gh-fails": (1, "", "gh: Could not resolve to an Issue\nwith the number of 42."),
    "invalid-json": (0, "<html>", ""),
    "empty-output": (0, "", ""),
    "graphql-errors": (0, json.dumps({"errors": [{"message": "über limit"}]}), ""),
    "partial-with-errors": (
        0,
        json.dumps({**json.loads(_pr_reply()[1]), "errors": [{"message": "timeout"}]}),
        "",
    ),
    "no-issue": (0, json.dumps({"data": {"repository": {"issue": None}}}), ""),
    "no-repository": (0, json.dumps({"data": {"repository": None}}), ""),
    "null-reply": (0, "null", ""),
    "list-reply": (0, "[]", ""),
    "null-pr": _pr_reply(None),
    "gh-missing": FileNotFoundError("gh"),
}


def _setup_open_prs(monkeypatch, tmp_path, lookups: dict, ready=()) -> tuple[list, list]:
    """Run the real check and housekeeping against a fake gh; record builds instead of running.

    *lookups* maps issue numbers to the reply for each open-PR lookup. The fake has an
    in-review and a blocked issue, so housekeeping edits labels if it runs.
    Returns (numbers built, commands run).
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(implement_isolation="worktree", repo="acme-corp/widget")
    )
    monkeypatch.setattr(implement_issue, "open_pr_block_reason", open_pr_block_reason)
    built, calls = [], []
    monkeypatch.setattr(
        implement_issue,
        "implement_single_issue",
        lambda issue, **kw: built.append(issue["number"]) or True,
    )
    listings = {"ready": list(ready), "blocked": [_issue(50)], "in-review": [{"number": 60}]}

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        assert len(calls) < 100, "main() keeps picking issues it already skipped"
        reply = (0, "", "")
        if cmd[:3] == ["gh", "api", "graphql"]:
            number = next(a for a in cmd if a.startswith("number=")).removeprefix("number=")
            reply = lookups[int(number)]
        elif cmd[:3] == ["gh", "issue", "list"]:
            reply = (0, json.dumps(listings[cmd[cmd.index("--label") + 1]]), "")
        elif cmd[:3] == ["gh", "issue", "view"]:
            reply = (0, json.dumps(_issue(int(cmd[3]), "external")), "")
        if isinstance(reply, Exception):
            raise reply
        return subprocess.CompletedProcess(cmd, *reply)

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    return built, calls


def _lookups(calls: list) -> int:
    return sum(cmd[:3] == ["gh", "api", "graphql"] for cmd in calls)


BLOCKING_PRS = {
    "fork": _closing_pr(fork=True),
    "hand-written": _closing_pr(),
    "same-branch-in-fork": _closing_pr(branch="autoloop/42-fox", fork=True),
    "longer-number": _closing_pr(branch="autoloop/421-fox"),
    "other-repo": _closing_pr(branch="autoloop/42-fox", repo="acme-corp/gadget"),
}


@pytest.mark.parametrize("pr", BLOCKING_PRS.values(), ids=BLOCKING_PRS)
def test_main_batch_skips_issue_with_open_pr_and_builds_next(monkeypatch, tmp_path, capsys, pr):
    """Regression (#653): the skip names the PR and doesn't use up --max-issues."""
    ready = [_issue(42, "p0", title="fix: the quick brown fox — über"), _issue(43)]
    lookups = {42: _pr_reply(pr), 43: _pr_reply()}
    built, calls = _setup_open_prs(monkeypatch, tmp_path, lookups, ready)

    implement_issue.main(max_issues=1)

    out = capsys.readouterr().out
    assert built == [43]
    assert "#42: already being fixed by open pull request #77" in out
    assert pr["url"] in out
    assert "Implemented 1 issue(s), 0 failed this run." in out
    edited = [cmd[3] for cmd in calls if cmd[:3] == ["gh", "issue", "edit"]]
    assert "42" not in edited


@pytest.mark.parametrize(
    "prs",
    [
        [],
        [_closing_pr(branch="autoloop/42-fox")],
        [_closing_pr(fork=True, state="MERGED"), _closing_pr(78, state="CLOSED")],
    ],
    ids=["none", "own", "not-open"],
)
def test_main_batch_builds_issue_without_blocking_pr(monkeypatch, tmp_path, prs):
    built, _ = _setup_open_prs(monkeypatch, tmp_path, {42: _pr_reply(*prs)}, [_issue(42)])

    implement_issue.main(max_issues=1)

    assert built == [42]


def test_own_pr_is_recognised_when_configured_repo_name_differs(monkeypatch, tmp_path):
    """cfg.repo may differ in case from GitHub's name, or predate a rename."""
    own = _closing_pr(branch="autoloop/42-fox", repo="Acme-Corp/Widget")
    _setup_open_prs(monkeypatch, tmp_path, {42: _pr_reply(own, repo="Acme-Corp/Widget")})

    assert open_pr_block_reason(42) is None


def test_own_pr_does_not_hide_another_open_pr(monkeypatch, tmp_path):
    prs = [_closing_pr(branch="autoloop/42-fox"), _closing_pr(78, fork=True)]
    _setup_open_prs(monkeypatch, tmp_path, {42: _pr_reply(*prs)})

    reason = open_pr_block_reason(42)

    assert "#78" in reason
    assert "#77" not in reason


def test_is_own_pr():
    own = _closing_pr(branch="autoloop/42-fox")
    assert implement_issue.is_own_pr(own, 42, "acme-corp/widget") is True
    assert implement_issue.is_own_pr(own, 4, "acme-corp/widget") is False
    assert implement_issue.is_own_pr(own, 42, "acme-corp/gadget") is False


def test_fetch_blocking_prs_queries_configured_repo(monkeypatch, tmp_path):
    fork = _closing_pr(fork=True)
    _, calls = _setup_open_prs(monkeypatch, tmp_path, {42: _pr_reply(fork)})

    assert implement_issue.fetch_blocking_prs(42) == [fork]
    (cmd,) = calls
    assert {"owner=acme-corp", "name=widget", "number=42"} <= set(cmd)
    assert "closedByPullRequestsReferences(first: 20, includeClosedPrs: false)" in " ".join(cmd)


@pytest.mark.parametrize("reply", FAILED_LOOKUPS.values(), ids=FAILED_LOOKUPS)
def test_fetch_blocking_prs_raises_on_failed_lookup(monkeypatch, tmp_path, reply):
    _setup_open_prs(monkeypatch, tmp_path, {42: reply})

    with pytest.raises(OpenPRLookupError):
        implement_issue.fetch_blocking_prs(42)


@pytest.mark.parametrize("reply", FAILED_LOOKUPS.values(), ids=FAILED_LOOKUPS)
def test_main_batch_skips_issue_when_lookup_fails(monkeypatch, tmp_path, capsys, reply):
    lookups = {42: reply, 43: _pr_reply()}
    built, _ = _setup_open_prs(monkeypatch, tmp_path, lookups, [_issue(42, "p0"), _issue(43)])

    implement_issue.main(max_issues=1)

    out = capsys.readouterr().out
    assert built == [43]
    assert out.count("#42: could not check for open pull requests (") == 1
    assert "Implemented 1 issue(s), 0 failed this run." in out


def test_main_batch_prints_skipped_issue_once(monkeypatch, tmp_path, capsys):
    lookups = {42: _pr_reply(_closing_pr(fork=True)), 43: _pr_reply(), 44: _pr_reply()}
    ready = [_issue(42, "p0"), _issue(43), _issue(44)]
    built, calls = _setup_open_prs(monkeypatch, tmp_path, lookups, ready)

    implement_issue.main(max_issues=5)

    out = capsys.readouterr().out
    assert sorted(built) == [43, 44]
    assert out.count("#42:") == 1
    assert _lookups(calls) == 3
    assert "Implemented 2 issue(s), 0 failed this run." in out


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (_pr_reply(_closing_pr(fork=True)), "open pull request #77"),
        *((reply, implement_issue.LOOKUP_FAILED) for reply in FAILED_LOOKUPS.values()),
    ],
    ids=["open-pr", *FAILED_LOOKUPS],
)
def test_main_issue_flag_changes_nothing_when_blocked(monkeypatch, tmp_path, capsys, reply, reason):
    """A blocked --issue run stops before any command but the lookup, housekeeping included."""
    built, calls = _setup_open_prs(monkeypatch, tmp_path, {42: reply})
    pruned = []
    monkeypatch.setattr(implement_issue, "prune", lambda ctx, cfg: pruned.append(ctx))

    if reason == implement_issue.LOOKUP_FAILED:
        with pytest.raises(SystemicError) as error:
            implement_issue.main(issue=42)
        out = str(error.value)
    else:
        implement_issue.main(issue=42)
        out = capsys.readouterr().out
    assert built == pruned == []
    # RepoContext reads the remote URL to find its data dir; nothing else may run.
    commands = [cmd[:3] for cmd in calls if cmd[:3] != ["git", "remote", "get-url"]]
    assert commands == [["gh", "api", "graphql"]]
    assert reason in out
    assert "aborting" in out
    assert "--ignore-open-prs" in out
    assert not (tmp_path / ".autoloop.lock").exists()


def test_main_issue_flag_builds_external_issue_after_one_lookup(monkeypatch, tmp_path):
    built, calls = _setup_open_prs(monkeypatch, tmp_path, {42: _pr_reply()})

    implement_issue.main(issue=42)

    assert built == [42]
    assert _lookups(calls) == 1


def test_main_ignore_open_prs_builds_without_lookup(monkeypatch, tmp_path):
    built, calls = _setup_open_prs(monkeypatch, tmp_path, {})

    implement_issue.main(issue=42, ignore_open_prs=True)

    assert built == [42]
    assert _lookups(calls) == 0


def test_implement_targeted_issue_checks_open_prs(monkeypatch, tmp_path, capsys):
    """The function guards direct callers too, not only main()."""
    lookups = {42: _pr_reply(_closing_pr(fork=True))}
    built, _ = _setup_open_prs(monkeypatch, tmp_path, lookups)

    assert implement_targeted_issue(42) is False
    assert built == []
    assert "#77" in capsys.readouterr().out

    assert implement_targeted_issue(42, ignore_open_prs=True) is True
    assert built == [42]


def test_targeted_issue_blocked(monkeypatch, capsys):
    assert implement_issue.targeted_issue_blocked(42) is False
    assert capsys.readouterr().out == ""

    monkeypatch.setattr(implement_issue, "open_pr_block_reason", lambda number: "a reason")
    assert implement_issue.targeted_issue_blocked(42) is True
    assert "#42: a reason, aborting." in capsys.readouterr().out


# --- implement_single_issue: non-systemic failures return False ---


def test_implement_single_issue_empty_branch_returns_false_not_systemic(monkeypatch, tmp_path):
    """Empty branch (no changes produced) is non-systemic, returns False."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=3))
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: True)
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is False


def test_implement_single_issue_review_rejection_returns_false_not_systemic(monkeypatch, tmp_path):
    """Review rejection after all retries is non-systemic, returns False."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=1))
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: False)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (False, "Review rejected", _free_review()),
    )
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is False


def test_implement_single_issue_verification_failure_returns_false_not_systemic(
    monkeypatch, tmp_path
):
    """Verification failure after all retries is non-systemic, returns False."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=1))
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: False)
    monkeypatch.setattr(
        implement_issue,
        "verify_implementation",
        lambda branch, issue_body="", title="", repo_dir=None: (False, "Tests failed"),
    )
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is False


# --- post_in_progress_comment tests ---


def test_post_in_progress_comment_uses_cfg_repo(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    post_in_progress_comment(42)

    assert captured["cmd"][captured["cmd"].index("--repo") + 1] == "my-org/my-repo"
    body = captured["cmd"][captured["cmd"].index("--body") + 1]
    assert "bot" in body.lower()


# --- label_in_review tests ---


def test_label_in_review_uses_cfg_repo(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="my-org/my-repo"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    implement_issue.label_in_review(42)

    assert captured["cmd"][captured["cmd"].index("--repo") + 1] == "my-org/my-repo"


# --- is_branch_empty tests ---


def test_is_branch_empty_true_when_zero_commits(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 0, "stdout": "0\n", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    assert is_branch_empty("autoloop/42-feature") is True


def test_is_branch_empty_true_when_command_fails(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": "error"})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    assert is_branch_empty("autoloop/42-feature") is True


def test_is_branch_empty_false_when_commits_exist(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 0, "stdout": "3\n", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    assert is_branch_empty("autoloop/42-feature") is False


# --- Empty branch short-circuit in implement_single_issue ---


def test_implement_single_issue_empty_branch_no_retries(monkeypatch, tmp_path):
    """Empty branch after attempt 1 short-circuits with no retries."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=3))
    monkeypatch.chdir(tmp_path)

    attempt_count = [0]

    def fake_implement(issue, previous_errors=None, **kwargs):
        attempt_count[0] += 1
        return _claude_result()

    monkeypatch.setattr(implement_issue, "implement", fake_implement)
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: True)

    posted_comments = []
    monkeypatch.setattr(
        implement_issue,
        "post_attempt_failure",
        lambda n, a, e: posted_comments.append(e),
    )
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is False
    assert attempt_count[0] == 1
    assert len(posted_comments) == 1
    assert "No changes were produced" in posted_comments[0]
    assert "Missing .claude/settings.json" in posted_comments[0]


def test_implement_single_issue_empty_branch_posts_diagnostic(monkeypatch, tmp_path, capsys):
    """Diagnostic message is printed and posted, not lint/test noise."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=3))
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: True)
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )

    implement_single_issue(_FAKE_ISSUE)
    output = capsys.readouterr().out
    assert "No changes were produced" in output
    assert "Implementation produced no changes" in output


def test_implement_single_issue_nonempty_branch_still_retries(monkeypatch, tmp_path):
    """Non-empty branch failures (real test/lint errors) retain retry behavior."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=3))
    monkeypatch.chdir(tmp_path)

    attempt_count = [0]

    def fake_implement(issue, previous_errors=None, **kwargs):
        attempt_count[0] += 1
        return _claude_result()

    def fake_verify(branch, issue_body="", title="", repo_dir=None):
        return False, "Tests failed:\nsome test output"

    monkeypatch.setattr(implement_issue, "implement", fake_implement)
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: False)
    monkeypatch.setattr(implement_issue, "verify_implementation", fake_verify)
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is False
    assert attempt_count[0] == 3


# --- Timeout handling in implement_single_issue ---


def test_implement_single_issue_timeout_posts_guidance(monkeypatch, tmp_path):
    """Timeout after attempt 1 posts actionable guidance and short-circuits."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=3, impl_timeout=900))
    monkeypatch.chdir(tmp_path)

    attempt_count = [0]

    def fake_implement(issue, previous_errors=None, **kwargs):
        attempt_count[0] += 1
        return _claude_result(timed_out=True)

    posted_comments = []

    def fake_post_timeout(number, attempt, timeout_seconds):
        posted_comments.append((number, attempt, timeout_seconds))

    monkeypatch.setattr(implement_issue, "implement", fake_implement)
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)
    monkeypatch.setattr(implement_issue, "post_timeout_failure", fake_post_timeout)
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is False
    assert attempt_count[0] == 1
    assert len(posted_comments) == 1
    assert posted_comments[0] == (42, 1, 900)


def test_implement_single_issue_timeout_prints_message(monkeypatch, tmp_path, capsys):
    """Timeout prints the appropriate console message."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=3, impl_timeout=600))
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(
        implement_issue,
        "implement",
        lambda issue, previous_errors=None, **kw: _claude_result(timed_out=True),
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)
    monkeypatch.setattr(implement_issue, "post_timeout_failure", lambda n, a, t: None)
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )

    implement_single_issue(_FAKE_ISSUE)
    output = capsys.readouterr().out
    assert "timed out after 600s" in output
    assert "timed out. Labeling needs-human" in output


def test_implement_single_issue_non_timeout_failure_still_retries(monkeypatch, tmp_path):
    """Non-timeout failures (success=False but not timed_out) proceed normally."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=3))
    monkeypatch.chdir(tmp_path)

    attempt_count = [0]

    def fake_implement(issue, previous_errors=None, **kwargs):
        attempt_count[0] += 1
        return _claude_result()

    monkeypatch.setattr(implement_issue, "implement", fake_implement)
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: False)
    monkeypatch.setattr(
        implement_issue,
        "verify_implementation",
        lambda branch, issue_body="", title="", repo_dir=None: (False, "Tests failed"),
    )
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is False
    assert attempt_count[0] == 3


def test_empty_branch_diagnostic_content():
    """Verify the diagnostic lists all three probable causes."""
    assert "No changes were produced" in EMPTY_BRANCH_DIAGNOSTIC
    assert "Missing .claude/settings.json permissions" in EMPTY_BRANCH_DIAGNOSTIC
    assert "active Claude Code session" in EMPTY_BRANCH_DIAGNOSTIC


# --- detect_active_claude_session tests ---


def test_detect_active_claude_session_returns_none_when_pgrep_unavailable(monkeypatch):
    """Detection is inconclusive when pgrep is not installed."""

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            raise FileNotFoundError("pgrep not found")
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = detect_active_claude_session("/some/project")
    assert result is None


def test_detect_active_claude_session_returns_false_when_no_claude_processes(monkeypatch):
    """No claude processes running means no session detected."""

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = detect_active_claude_session("/some/project")
    assert result is False


def test_detect_active_claude_session_returns_true_when_session_in_same_dir(monkeypatch):
    """Detects a claude session when its cwd matches the project directory."""
    monkeypatch.setattr(implement_issue.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(implement_issue.os.path, "realpath", lambda p: p)

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return type("R", (), {"returncode": 0, "stdout": "12345 claude\n", "stderr": ""})()
        if cmd[0] == "lsof":
            return type(
                "R", (), {"returncode": 0, "stdout": "p12345\nn/my/project\n", "stderr": ""}
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = detect_active_claude_session("/my/project")
    assert result is True


def test_detect_active_claude_session_returns_false_when_session_in_other_dir(monkeypatch):
    """Claude running in a different directory does not trigger detection."""
    monkeypatch.setattr(implement_issue.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(implement_issue.os.path, "realpath", lambda p: p)

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return type("R", (), {"returncode": 0, "stdout": "12345 claude\n", "stderr": ""})()
        if cmd[0] == "lsof":
            return type(
                "R", (), {"returncode": 0, "stdout": "p12345\nn/other/dir\n", "stderr": ""}
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = detect_active_claude_session("/my/project")
    assert result is False


def test_detect_active_claude_session_ignores_headless_processes(monkeypatch):
    """Processes with --dangerously-skip-permissions are headless autoloop calls."""
    monkeypatch.setattr(implement_issue.os.path, "realpath", lambda p: p)

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": "12345 claude --dangerously-skip-permissions -p prompt\n",
                    "stderr": "",
                },
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = detect_active_claude_session("/my/project")
    assert result is False


def test_detect_active_claude_session_returns_none_when_lsof_unavailable(monkeypatch):
    """Inconclusive when lsof is not available on macOS."""
    monkeypatch.setattr(implement_issue.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(implement_issue.os.path, "realpath", lambda p: p)

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return type("R", (), {"returncode": 0, "stdout": "12345 claude\n", "stderr": ""})()
        if cmd[0] == "lsof":
            raise FileNotFoundError("lsof not found")
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = detect_active_claude_session("/my/project")
    assert result is None


def test_detect_active_claude_session_linux_proc(monkeypatch, tmp_path):
    """Linux path uses /proc/<pid>/cwd to resolve working directory."""
    monkeypatch.setattr(implement_issue.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        implement_issue.os.path, "realpath", lambda p: "/my/project" if "proc" in p else p
    )

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return type("R", (), {"returncode": 0, "stdout": "12345 claude\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = detect_active_claude_session("/my/project")
    assert result is True


def test_main_aborts_when_active_session_detected(monkeypatch, tmp_path, capsys):
    """main() aborts immediately when an active Claude session is detected."""
    monkeypatch.chdir(tmp_path)
    lock_path = tmp_path / ".autoloop.lock"
    monkeypatch.setattr(implement_issue, "load_config", lambda path=None: _test_cfg())
    monkeypatch.setattr(
        implement_issue, "detect_active_claude_session", lambda project_dir=None: True
    )

    implement_issue.cfg = None
    implement_issue.main()
    out = capsys.readouterr().out
    assert "Active Claude Code session detected" in out
    assert not lock_path.exists()


def test_main_proceeds_when_session_detection_inconclusive(monkeypatch, tmp_path, capsys):
    """main() proceeds normally when detection returns None (inconclusive)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(implement_issue, "load_config", lambda path=None: _test_cfg())
    monkeypatch.setattr(
        implement_issue, "detect_active_claude_session", lambda project_dir=None: None
    )
    monkeypatch.setattr(implement_issue, "get_top_ready_issue", lambda exclude=frozenset(): None)
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    implement_issue.cfg = None
    implement_issue.main()
    out = capsys.readouterr().out
    assert "Active Claude Code session" not in out
    assert "No more ready issues." in out


def test_detect_active_claude_session_uses_explicit_path_not_import_cwd(monkeypatch):
    """Passing an explicit project_dir evaluates against that path, not Path.cwd()."""
    monkeypatch.setattr(implement_issue.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(implement_issue.os.path, "realpath", lambda p: p)

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return type("R", (), {"returncode": 0, "stdout": "12345 claude\n", "stderr": ""})()
        if cmd[0] == "lsof":
            return type(
                "R", (), {"returncode": 0, "stdout": "p12345\nn/explicit/path\n", "stderr": ""}
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    assert detect_active_claude_session("/explicit/path") is True
    assert detect_active_claude_session("/different/path") is False


def test_main_passes_cfg_project_dir_to_detect_active_claude_session(monkeypatch, tmp_path, capsys):
    """main() passes ctx.repo_dir (derived from cfg.project_dir), not Path.cwd() or None."""
    monkeypatch.chdir(tmp_path)

    cfg_project = tmp_path / "cfg_project"
    cfg_project.mkdir()
    monkeypatch.setattr(
        implement_issue,
        "load_config",
        lambda path=None: _test_cfg(project_dir=str(cfg_project)),
    )
    monkeypatch.setattr(implement_issue, "get_top_ready_issue", lambda exclude=frozenset(): None)
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    captured_dirs = []

    def fake_detect(project_dir):
        captured_dirs.append(project_dir)
        return False

    monkeypatch.setattr(implement_issue, "detect_active_claude_session", fake_detect)

    implement_issue.cfg = None
    implement_issue.main()

    assert len(captured_dirs) == 1
    assert captured_dirs[0] == str(cfg_project.resolve()), (
        "main() must pass ctx.repo_dir, not Path.cwd()"
    )


# --- _get_own_pid_chain tests ---


def test_get_own_pid_chain_includes_current_pid():
    chain = _get_own_pid_chain()
    assert os.getpid() in chain


def test_get_own_pid_chain_includes_parent_pid():
    chain = _get_own_pid_chain()
    assert os.getppid() in chain


def test_get_own_pid_chain_returns_set_of_ints():
    chain = _get_own_pid_chain()
    assert isinstance(chain, set)
    assert all(isinstance(p, int) for p in chain)
    assert len(chain) >= 2


def test_get_own_pid_chain_handles_missing_proc(monkeypatch, tmp_path):
    """Falls back to ps when /proc/<pid>/stat is unreadable."""
    original_read_text = Path.read_text

    def patched_read_text(self, *args, **kwargs):
        if "/proc/" in str(self) and str(self).endswith("/stat"):
            raise OSError("Permission denied")
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", patched_read_text)
    chain = _get_own_pid_chain()
    assert os.getpid() in chain
    assert os.getppid() in chain


def test_get_ppid_via_proc_returns_parent(monkeypatch):
    """_get_ppid_via_proc returns a valid parent PID on Linux."""
    if not Path("/proc").is_dir():
        pid = os.getpid()
        monkeypatch.setattr(
            Path,
            "read_text",
            lambda self, *a, **kw: f"1 (test) S {os.getppid()} 1 1",
        )
        assert _get_ppid_via_proc(pid) == os.getppid()
    else:
        ppid = _get_ppid_via_proc(os.getpid())
        assert ppid == os.getppid()


def test_get_ppid_via_proc_returns_none_on_error():
    """_get_ppid_via_proc returns None when /proc is unavailable."""
    assert _get_ppid_via_proc(999999999) is None


def test_get_ppid_via_ps_returns_parent():
    """_get_ppid_via_ps returns the parent PID for the current process."""
    ppid = _get_ppid_via_ps(os.getpid())
    assert ppid == os.getppid()


def test_get_ppid_via_ps_returns_none_for_missing_pid():
    """_get_ppid_via_ps returns None for a nonexistent PID."""
    assert _get_ppid_via_ps(999999999) is None


def test_get_ppid_via_ps_returns_none_when_ps_missing(monkeypatch):
    """_get_ppid_via_ps returns None when ps binary is not found."""
    import subprocess as sp

    original_run = sp.run

    def fake_run(cmd, **kwargs):
        if cmd[0] == "ps":
            raise FileNotFoundError("ps not found")
        return original_run(cmd, **kwargs)

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    assert _get_ppid_via_ps(os.getpid()) is None


def test_get_own_pid_chain_uses_ps_when_no_proc(monkeypatch):
    """Full chain via ps fallback when /proc directory doesn't exist."""
    monkeypatch.setattr(Path, "is_dir", lambda self: False)
    chain = _get_own_pid_chain()
    assert os.getpid() in chain
    assert os.getppid() in chain
    assert len(chain) >= 2


# --- session detection excludes own process tree ---


def test_detect_session_excludes_own_pid_chain_linux(monkeypatch):
    """Session detection ignores claude processes in the current process tree."""
    monkeypatch.setattr(implement_issue.platform, "system", lambda: "Linux")
    own_pid = os.getpid()
    own_ppid = os.getppid()

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": f"{own_pid} claude\n{own_ppid} claude\n",
                    "stderr": "",
                },
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = detect_active_claude_session("/my/project")
    assert result is False


def test_detect_session_still_detects_external_session_linux(monkeypatch):
    """A claude process outside the current process tree is still detected."""
    monkeypatch.setattr(implement_issue.platform, "system", lambda: "Linux")
    own_chain = _get_own_pid_chain()
    external_pid = max(own_chain) + 9999

    monkeypatch.setattr(
        implement_issue.os.path, "realpath", lambda p: "/my/project" if "proc" in p else p
    )

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": f"{external_pid} claude\n",
                    "stderr": "",
                },
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = detect_active_claude_session("/my/project")
    assert result is True


def test_detect_session_mixed_own_and_external_pids_linux(monkeypatch):
    """Own-tree PIDs filtered, but external claude in same dir still detected."""
    monkeypatch.setattr(implement_issue.platform, "system", lambda: "Linux")
    own_pid = os.getpid()
    own_chain = _get_own_pid_chain()
    external_pid = max(own_chain) + 9999

    monkeypatch.setattr(
        implement_issue.os.path, "realpath", lambda p: "/my/project" if "proc" in p else p
    )

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": f"{own_pid} claude\n{external_pid} claude\n",
                    "stderr": "",
                },
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = detect_active_claude_session("/my/project")
    assert result is True


def test_detect_session_excludes_own_pid_chain_darwin(monkeypatch):
    """Own-tree PIDs are excluded on macOS (lsof path) too."""
    monkeypatch.setattr(implement_issue.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(implement_issue.os.path, "realpath", lambda p: p)
    own_pid = os.getpid()

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": f"{own_pid} claude\n",
                    "stderr": "",
                },
            )()
        if cmd[0] == "lsof":
            return type(
                "R",
                (),
                {"returncode": 0, "stdout": f"p{own_pid}\nn/my/project\n", "stderr": ""},
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = detect_active_claude_session("/my/project")
    assert result is False


def test_detect_active_claude_session_ignores_shell_snapshot_processes(monkeypatch):
    """Bash subshells sourcing .claude/shell-snapshots/ are not Claude sessions."""
    monkeypatch.setattr(implement_issue.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        implement_issue.os.path, "realpath", lambda p: "/my/project" if "proc" in p else p
    )

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": (
                        "54321 bash -c source /home/dev/.claude/shell-snapshots/"
                        "snapshot-abc.sh; cd /my/project && until false; do sleep 10; done\n"
                    ),
                    "stderr": "",
                },
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = detect_active_claude_session("/my/project")
    assert result is False


def test_detect_active_claude_session_detects_real_session_alongside_snapshot(monkeypatch):
    """A real Claude session is still detected even when shell-snapshot processes exist."""
    monkeypatch.setattr(implement_issue.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        implement_issue.os.path, "realpath", lambda p: "/my/project" if "proc" in p else p
    )

    own_chain = _get_own_pid_chain()
    external_pid = max(own_chain) + 9999

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": (
                        "54321 bash -c source /home/dev/.claude/shell-snapshots/"
                        "snapshot-abc.sh; cd /my/project && sleep 999\n"
                        f"{external_pid} claude\n"
                    ),
                    "stderr": "",
                },
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = detect_active_claude_session("/my/project")
    assert result is True


# --- truncate_spec tests ---


def test_truncate_spec_no_truncation_when_under_limit():
    body = "Short body"
    assert truncate_spec(body, 100) == body


def test_truncate_spec_no_truncation_when_exactly_at_limit():
    body = "x" * 50
    assert truncate_spec(body, 50) == body


def test_truncate_spec_truncates_when_over_limit():
    body = "a" * 100
    result = truncate_spec(body, 50, "https://github.com/acme-corp/widget/issues/1")
    assert result.startswith("a" * 50)
    assert "[Issue body truncated." in result
    assert "https://github.com/acme-corp/widget/issues/1" in result


def test_truncate_spec_preserves_beginning():
    body = "## Summary\nImportant info\n\n## Context\n" + "x" * 1000
    result = truncate_spec(body, 40)
    assert result.startswith("## Summary\nImportant info")


def test_truncate_spec_omits_url_when_empty():
    body = "a" * 100
    result = truncate_spec(body, 50)
    assert "[Issue body truncated.]" in result
    assert "Full issue:" not in result


def test_truncate_spec_includes_url_when_provided():
    body = "a" * 100
    result = truncate_spec(body, 50, "https://github.com/acme-corp/widget/issues/42")
    assert "Full issue: https://github.com/acme-corp/widget/issues/42" in result


def test_truncate_spec_zero_limit_returns_original():
    body = "some text"
    assert truncate_spec(body, 0) == body


def test_truncate_spec_negative_limit_returns_original():
    body = "some text"
    assert truncate_spec(body, -1) == body


# --- build_implementation_prompt applies spec_truncation ---


def test_build_implementation_prompt_truncates_large_body(monkeypatch, tmp_path):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(spec_truncation=50, repo="acme-corp/widget"),
    )
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    large_body = "a" * 200
    issue = {"number": 7, "title": "Big issue", "body": large_body}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "a" * 200 not in prompt
    assert "[Issue body truncated." in prompt
    assert "https://github.com/acme-corp/widget/issues/7" in prompt


def test_build_implementation_prompt_no_truncation_when_body_fits(monkeypatch, tmp_path):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(spec_truncation=4000, repo="acme-corp/widget"),
    )
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    body = "Short issue body"
    issue = {"number": 7, "title": "Small issue", "body": body}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "Short issue body" in prompt
    assert "[Issue body truncated." not in prompt


# --- build_implementation_prompt includes referenced spec sections ---

_SPEC_DOC = (
    "# Spec 01\n\nINTRO_MARKER overview.\n\n"
    "## Admission\n\nADMISSION_MARKER admits requests.\n\n"
    "## Eviction\n\nEVICTION_MARKER evicts entries.\n\n"
    "## Scheduling\n\nSCHEDULING_MARKER runs jobs.\n"
)


def _setup_spec_prompt(monkeypatch, tmp_path, spec_doc=_SPEC_DOC, **cfg_overrides):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(**cfg_overrides))
    (tmp_path / "CLAUDE.md").write_text("# Project\nTest project")
    spec_dir = tmp_path / "docs" / "specs"
    spec_dir.mkdir(parents=True)
    (spec_dir / "01.md").write_text(spec_doc)
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)


def test_parse_spec_references_finds_spec_lines():
    body = (
        "Intro\n\nSpec: docs/specs/01.md#admission\n"
        "- **Spec:** `docs/specs/02.md#eviction`\n"
        "spec: docs/specs/01.md#admission\n"
        "Not a Spec: line mid-sentence docs/x.md#y\n"
    )
    assert implement_issue.parse_spec_references(body) == [
        "docs/specs/01.md#admission",
        "docs/specs/02.md#eviction",
    ]


def test_parse_spec_references_none():
    assert implement_issue.parse_spec_references("Spec: docs/specs/01.md\nno refs") == []


def test_parse_spec_references_ignores_fenced_code():
    body = "```markdown\nSpec: docs/specs/sample.md#ignored\n```\n\nSpec: docs/specs/real.md#kept\n"
    assert implement_issue.parse_spec_references(body) == ["docs/specs/real.md#kept"]


@pytest.mark.parametrize("fenced", [True, False])
def test_protected_path_in_fenced_sample_does_not_add_needs_human(monkeypatch, fenced):
    """Only a **Files:** line outside a code fence routes to needs-human (#645)."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(protected_paths=["config/"]))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(implement_issue, "ensure_clean_main", lambda repo_dir=None: None)
    # The design gate is the first step after the protected-path check; stop there.
    gated = []
    monkeypatch.setattr(implement_issue, "design_gate", lambda issue, *a, **kw: gated.append(issue))

    line = "**Files:** `config/app.toml`"
    body = f"```markdown\n{line}\n```\n" if fenced else line
    implement_single_issue({"number": 42, "title": "Jump", "body": body, "labels": []})

    assert any("needs-human" in c for c in calls) is not fenced
    assert bool(gated) is fenced


def test_build_context_block_empty_without_context_paths(monkeypatch, tmp_path):
    _setup_spec_prompt(monkeypatch, tmp_path)
    block = implement_issue.build_context_block("Spec: docs/specs/01.md#admission", tmp_path)
    assert block == ""


def test_build_context_block_shares_budget_across_references(monkeypatch, tmp_path):
    _setup_spec_prompt(
        monkeypatch, tmp_path, context_paths=["docs/specs/*.md"], context_truncation=67
    )
    body = "Spec: docs/specs/01.md#admission\nSpec: docs/specs/01.md#eviction\n"
    block = implement_issue.build_context_block(body, tmp_path)
    # Admission (47 chars) fits whole; Eviction gets the remaining 20.
    assert "## Admission\n\nADMISSION_MARKER admits requests.\n\n" in block
    assert block.endswith("### docs/specs/01.md#eviction\n\n## Eviction\n\nEVICTIO\n\n")


def test_build_implementation_prompt_includes_only_referenced_section(monkeypatch, tmp_path):
    _setup_spec_prompt(monkeypatch, tmp_path, context_paths=["docs/specs/*.md"])
    issue = {"number": 7, "title": "Add admission", "body": "Spec: docs/specs/01.md#admission"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "## Referenced Spec Sections" in prompt
    assert "## Admission\n\nADMISSION_MARKER admits requests." in prompt
    assert "INTRO_MARKER" not in prompt
    assert "EVICTION_MARKER" not in prompt
    assert "SCHEDULING_MARKER" not in prompt


def test_build_implementation_prompt_unchanged_without_context_paths(monkeypatch, tmp_path):
    _setup_spec_prompt(monkeypatch, tmp_path)
    body = "Do it.\n\nSpec: docs/specs/01.md#admission"
    issue = {"number": 7, "title": "Add admission", "body": body}
    prompt = implement_issue.build_implementation_prompt(issue)

    expected = (
        "## Task\n\n"
        "Implement GitHub issue #7: Add admission\n\n"
        f"## Issue Details\n\n{body}\n\n"
        "## Project Conventions\n\n# Project\nTest project\n\n"
        "## Implementation Checklist\n\n"
        "1. Read the files listed in 'Files to Modify'\n"
        "2. Implement the changes described in the issue\n"
        "3. Add or update tests matching the nearest existing test file\n"
        "4. Run `echo ok` — all tests must pass\n"
        "5. If README.md needs updating (new tools, commands), update it\n"
        "6. Stage and commit:\n"
        "   `git add <specific files>`\n"
        "   `git commit -m '<type>: <description> (#7)'\n"
        "   Types: chore, docs, feat, fix, refactor\n"
        "   Keep first line under 70 chars\n\n"
        "## Rules\n\n"
        "- Follow existing code patterns in this repo\n"
        "- Do not add features beyond what the issue asks for\n"
        "- When verification fails, fix the implementation — do not delete, skip,"
        " or loosen tests, and do not add broad exception handlers to force green\n"
        "- When acceptance criteria are ambiguous, take the most conservative reading,"
        " state the assumption in the PR body, and label needs-human if criteria conflict\n"
        "- When code moves or a file is no longer needed, delete it with `git rm <path>`."
        " Do not leave an empty file.\n"
        "- Do not skip tests\n"
        "- Do not run git push\n"
    )
    assert prompt == expected
    assert "ADMISSION_MARKER" not in prompt


def test_build_implementation_prompt_includes_git_rm_rule(monkeypatch, tmp_path):
    """Regression for #602: moved code must not leave an empty file behind."""
    _setup_spec_prompt(monkeypatch, tmp_path)
    issue = {"number": 7, "title": "Move parse_fox", "body": "Move it."}
    prompt = implement_issue.build_implementation_prompt(issue)
    assert "delete it with `git rm <path>`. Do not leave an empty file." in prompt


def test_build_implementation_prompt_context_and_spec_budgets_independent(monkeypatch, tmp_path):
    section = "## Admission\n\n" + "x" * 500
    _setup_spec_prompt(
        monkeypatch,
        tmp_path,
        spec_doc=f"# Spec\n\n{section}\n\n## Eviction\n\nEVICTION_MARKER\n",
        context_paths=["docs/specs/*.md"],
        context_truncation=40,
        spec_truncation=60,
    )
    body = "b" * 200 + "\n\nSpec: docs/specs/01.md#admission"
    issue = {"number": 7, "title": "Add admission", "body": body}
    prompt = implement_issue.build_implementation_prompt(issue)

    # Section cut to exactly context_truncation, despite the long issue body.
    assert f"### docs/specs/01.md#admission\n\n{section[:40]}\n\n" in prompt
    assert section[:41] not in prompt
    # Issue body cut to exactly spec_truncation, regardless of the section length.
    assert f"## Issue Details\n\n{body[:60]}\n\n[Issue body truncated." in prompt
    assert body[:61] not in prompt
    assert "EVICTION_MARKER" not in prompt


def test_build_implementation_prompt_skips_missing_or_disallowed_refs(monkeypatch, tmp_path):
    _setup_spec_prompt(monkeypatch, tmp_path, context_paths=["docs/specs/*.md"])
    (tmp_path / "secret.md").write_text("## Admission\n\nSECRET_MARKER\n")
    (tmp_path.parent / "outside.md").write_text("## Admission\n\nOUTSIDE_MARKER\n")
    body = (
        "Spec: docs/specs/01.md#missing-section\n"
        "Spec: secret.md#admission\n"
        "Spec: ../outside.md#admission\n"
        "Spec: docs/specs/nope.md#admission\n"
    )
    issue = {"number": 7, "title": "Bad refs", "body": body}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "## Referenced Spec Sections" not in prompt
    for marker in ("SECRET_MARKER", "OUTSIDE_MARKER", "INTRO_MARKER", "ADMISSION_MARKER"):
        assert marker not in prompt


# --- mutation_gate tests ---

MERGE_BASE = "abc1234"


def test_mutation_gate_rejects_dead_green_test(monkeypatch):
    """Gate raises when tests still pass after reverting source files."""
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(test_pattern="tests/*.py", test_timeout=60)
    )

    def fake_run(cmd_or_str, **kwargs):
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "diff", "--name-status"]:
            return type(
                "R", (), {"returncode": 0, "stdout": "M\tsrc/app.py\nA\ttests/test_app.py\n"}
            )()
        if isinstance(cmd_or_str, list) and cmd_or_str[:2] == ["git", "merge-base"]:
            return type("R", (), {"returncode": 0, "stdout": f"{MERGE_BASE}\n"})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "checkout", MERGE_BASE]:
            return type("R", (), {"returncode": 0, "stdout": ""})()
        if isinstance(cmd_or_str, str):
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    import pytest

    with pytest.raises(RuntimeError, match="tests pass without the implementation"):
        mutation_gate("autoloop/42-feat", "feat")


def test_mutation_gate_timeout_kills_test_process_and_restores(monkeypatch, orphan_probe, tmp_path):
    """A timed-out verify_cmd leaves no process running and the tree is still restored."""
    monkeypatch.setattr(implement_issue, "run_shell", run_shell)
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(
            test_pattern="tests/*.py",
            verify_cmd=orphan_probe.command("grandchild", "nosigterm"),
            test_timeout=2,
        ),
    )
    restore_calls = []

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["git", "diff", "--name-status"]:
            return type("R", (), {"returncode": 0, "stdout": "M\tsrc/app.py\n"})()
        if cmd[:2] == ["git", "merge-base"]:
            return type("R", (), {"returncode": 0, "stdout": f"{MERGE_BASE}\n"})()
        if cmd[:3] == ["git", "checkout", "autoloop/42-feat"]:
            restore_calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    with pytest.raises(subprocess.TimeoutExpired):
        mutation_gate("autoloop/42-feat", "feat", repo_dir=tmp_path)

    assert orphan_probe.alive() == []
    assert restore_calls == [["git", "checkout", "autoloop/42-feat", "--", "src/app.py"]]


def test_mutation_gate_accepts_exercising_test(monkeypatch):
    """Gate passes when tests fail after reverting source files."""
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(test_pattern="tests/*.py", test_timeout=60)
    )

    def fake_run(cmd_or_str, **kwargs):
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "diff", "--name-status"]:
            return type(
                "R", (), {"returncode": 0, "stdout": "M\tsrc/app.py\nA\ttests/test_app.py\n"}
            )()
        if isinstance(cmd_or_str, list) and cmd_or_str[:2] == ["git", "merge-base"]:
            return type("R", (), {"returncode": 0, "stdout": f"{MERGE_BASE}\n"})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "checkout", MERGE_BASE]:
            return type("R", (), {"returncode": 0, "stdout": ""})()
        if isinstance(cmd_or_str, str):
            return type("R", (), {"returncode": 1, "stdout": "FAILED", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    mutation_gate("autoloop/42-feat", "feat")


def test_mutation_gate_restores_tree_on_success(monkeypatch):
    """Source files are restored via git checkout even when gate passes."""
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(test_pattern="tests/*.py", test_timeout=60)
    )
    restore_calls = []

    def fake_run(cmd_or_str, **kwargs):
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "diff", "--name-status"]:
            return type(
                "R", (), {"returncode": 0, "stdout": "M\tsrc/app.py\nA\ttests/test_app.py\n"}
            )()
        if isinstance(cmd_or_str, list) and cmd_or_str[:2] == ["git", "merge-base"]:
            return type("R", (), {"returncode": 0, "stdout": f"{MERGE_BASE}\n"})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "checkout", MERGE_BASE]:
            return type("R", (), {"returncode": 0, "stdout": ""})()
        if (
            isinstance(cmd_or_str, list)
            and "checkout" in cmd_or_str
            and MERGE_BASE not in cmd_or_str
        ):
            restore_calls.append(cmd_or_str)
            return type("R", (), {"returncode": 0, "stdout": ""})()
        if isinstance(cmd_or_str, str):
            return type("R", (), {"returncode": 1, "stdout": "FAILED", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    mutation_gate("autoloop/42-feat", "feat")

    assert len(restore_calls) == 1
    assert "src/app.py" in restore_calls[0]


def test_mutation_gate_restores_tree_on_failure(monkeypatch):
    """Source files are restored even when gate raises RuntimeError."""
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(test_pattern="tests/*.py", test_timeout=60)
    )
    restore_calls = []

    def fake_run(cmd_or_str, **kwargs):
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "diff", "--name-status"]:
            return type(
                "R", (), {"returncode": 0, "stdout": "M\tsrc/app.py\nA\ttests/test_app.py\n"}
            )()
        if isinstance(cmd_or_str, list) and cmd_or_str[:2] == ["git", "merge-base"]:
            return type("R", (), {"returncode": 0, "stdout": f"{MERGE_BASE}\n"})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "checkout", MERGE_BASE]:
            return type("R", (), {"returncode": 0, "stdout": ""})()
        if (
            isinstance(cmd_or_str, list)
            and "checkout" in cmd_or_str
            and MERGE_BASE not in cmd_or_str
        ):
            restore_calls.append(cmd_or_str)
            return type("R", (), {"returncode": 0, "stdout": ""})()
        if isinstance(cmd_or_str, str):
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    import pytest

    with pytest.raises(RuntimeError):
        mutation_gate("autoloop/42-feat", "feat")

    assert len(restore_calls) == 1
    assert "src/app.py" in restore_calls[0]


def test_mutation_gate_restores_tree_on_exception(monkeypatch):
    """Source files are restored when an unexpected exception occurs mid-gate."""
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(test_pattern="tests/*.py", test_timeout=60)
    )
    restore_calls = []

    def fake_run(cmd_or_str, **kwargs):
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "diff", "--name-status"]:
            return type(
                "R", (), {"returncode": 0, "stdout": "M\tsrc/app.py\nA\ttests/test_app.py\n"}
            )()
        if isinstance(cmd_or_str, list) and cmd_or_str[:2] == ["git", "merge-base"]:
            return type("R", (), {"returncode": 0, "stdout": f"{MERGE_BASE}\n"})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "checkout", MERGE_BASE]:
            return type("R", (), {"returncode": 0, "stdout": ""})()
        if (
            isinstance(cmd_or_str, list)
            and "checkout" in cmd_or_str
            and MERGE_BASE not in cmd_or_str
        ):
            restore_calls.append(cmd_or_str)
            return type("R", (), {"returncode": 0, "stdout": ""})()
        if isinstance(cmd_or_str, str):
            raise OSError("injected failure")
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    import pytest

    with pytest.raises(OSError, match="injected failure"):
        mutation_gate("autoloop/42-feat", "feat")

    assert len(restore_calls) == 1


def test_mutation_gate_skip_types_bypasses(monkeypatch):
    """Gate returns immediately when issue type is in skip list."""
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(
            test_pattern="tests/*.py",
            test_gate_skip_types=["refactor", "docs", "chore"],
        ),
    )
    calls = []

    def fake_run(cmd_or_str, **kwargs):
        calls.append(cmd_or_str)
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    mutation_gate("autoloop/42-refactor", "refactor")

    assert len(calls) == 0


def test_mutation_gate_new_source_file_passes(monkeypatch, tmp_path):
    """Gate passes when a newly added source file + test file exercises the code."""
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(test_pattern="tests/*.py", test_timeout=60)
    )
    monkeypatch.chdir(tmp_path)
    new_file = tmp_path / "src" / "eval.py"
    new_file.parent.mkdir(parents=True)
    new_file.write_text("def evaluate(): pass\n")

    checkout_main_calls = []
    remove_calls = []
    restore_calls = []

    def fake_run(cmd_or_str, **kwargs):
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "diff", "--name-status"]:
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": "A\tsrc/eval.py\nA\ttests/test_eval.py\n",
                },
            )()
        if isinstance(cmd_or_str, list) and cmd_or_str[:2] == ["git", "merge-base"]:
            return type("R", (), {"returncode": 0, "stdout": f"{MERGE_BASE}\n"})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "checkout", MERGE_BASE]:
            checkout_main_calls.append(cmd_or_str)
            return type("R", (), {"returncode": 0, "stdout": ""})()
        if (
            isinstance(cmd_or_str, list)
            and "checkout" in cmd_or_str
            and MERGE_BASE not in cmd_or_str
        ):
            restore_calls.append(cmd_or_str)
            return type("R", (), {"returncode": 0, "stdout": ""})()
        if isinstance(cmd_or_str, str):
            return type("R", (), {"returncode": 1, "stdout": "FAILED", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(implement_issue.os, "remove", lambda p: remove_calls.append(str(p)))

    mutation_gate("autoloop/42-feat", "feat")

    assert len(checkout_main_calls) == 0
    assert any("src/eval.py" in str(p) for p in remove_calls)
    assert len(restore_calls) == 1
    assert "src/eval.py" in restore_calls[0]


def test_mutation_gate_new_source_file_dead_test_fails(monkeypatch, tmp_path):
    """Gate rejects when a newly added source file has a dead test."""
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(test_pattern="tests/*.py", test_timeout=60)
    )
    monkeypatch.chdir(tmp_path)
    new_file = tmp_path / "src" / "eval.py"
    new_file.parent.mkdir(parents=True)
    new_file.write_text("def evaluate(): pass\n")

    checkout_main_calls = []
    remove_calls = []
    restore_calls = []

    def fake_run(cmd_or_str, **kwargs):
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "diff", "--name-status"]:
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": "A\tsrc/eval.py\nA\ttests/test_eval.py\n",
                },
            )()
        if isinstance(cmd_or_str, list) and cmd_or_str[:2] == ["git", "merge-base"]:
            return type("R", (), {"returncode": 0, "stdout": f"{MERGE_BASE}\n"})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "checkout", MERGE_BASE]:
            checkout_main_calls.append(cmd_or_str)
            return type("R", (), {"returncode": 0, "stdout": ""})()
        if (
            isinstance(cmd_or_str, list)
            and "checkout" in cmd_or_str
            and MERGE_BASE not in cmd_or_str
        ):
            restore_calls.append(cmd_or_str)
            return type("R", (), {"returncode": 0, "stdout": ""})()
        if isinstance(cmd_or_str, str):
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(implement_issue.os, "remove", lambda p: remove_calls.append(str(p)))

    import pytest

    with pytest.raises(RuntimeError, match="tests pass without the implementation"):
        mutation_gate("autoloop/42-feat", "feat")

    assert len(checkout_main_calls) == 0
    assert any("src/eval.py" in str(p) for p in remove_calls)
    assert len(restore_calls) == 1
    assert "src/eval.py" in restore_calls[0]


def test_implement_single_issue_mutation_gate_triggers_retry(monkeypatch, tmp_path):
    """Mutation gate failure appends to last_errors and triggers retry."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=2))
    monkeypatch.chdir(tmp_path)

    attempt_count = [0]
    gate_call_count = [0]

    def fake_implement(issue, previous_errors=None, **kwargs):
        attempt_count[0] += 1
        if attempt_count[0] == 2:
            assert previous_errors is not None
            assert "tests pass without the implementation" in previous_errors
        return _claude_result()

    def fake_mutation_gate(branch, issue_type, repo_dir=None):
        gate_call_count[0] += 1
        if gate_call_count[0] == 1:
            raise RuntimeError("tests pass without the implementation")

    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )
    monkeypatch.setattr(implement_issue, "implement", fake_implement)
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: False)
    monkeypatch.setattr(
        implement_issue,
        "verify_implementation",
        lambda branch, issue_body="", title="", repo_dir=None: (True, ""),
    )
    monkeypatch.setattr(implement_issue, "mutation_gate", fake_mutation_gate)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: None)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is True
    assert attempt_count[0] == 2
    assert gate_call_count[0] == 2


def test_implement_single_issue_mutation_gate_timeout_triggers_retry(monkeypatch, tmp_path):
    """subprocess.TimeoutExpired from mutation_gate triggers retry, not a crash."""
    import subprocess

    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=2))
    monkeypatch.chdir(tmp_path)

    attempt_count = [0]
    gate_call_count = [0]
    posted_errors = []

    def fake_implement(issue, previous_errors=None, **kwargs):
        attempt_count[0] += 1
        if attempt_count[0] == 2:
            assert previous_errors is not None
            assert "Mutation gate error" in previous_errors
        return _claude_result()

    def fake_mutation_gate(branch, issue_type, repo_dir=None):
        gate_call_count[0] += 1
        if gate_call_count[0] == 1:
            raise subprocess.TimeoutExpired(cmd="echo ok", timeout=60)

    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )
    monkeypatch.setattr(implement_issue, "implement", fake_implement)
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: False)
    monkeypatch.setattr(
        implement_issue,
        "verify_implementation",
        lambda branch, issue_body="", title="", repo_dir=None: (True, ""),
    )
    monkeypatch.setattr(implement_issue, "mutation_gate", fake_mutation_gate)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: None)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue, "post_attempt_failure", lambda n, a, e: posted_errors.append(e)
    )

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is True
    assert attempt_count[0] == 2
    assert gate_call_count[0] == 2
    assert len(posted_errors) == 1
    assert "Mutation gate error" in posted_errors[0]


def test_implement_single_issue_mutation_gate_called_process_error_triggers_retry(
    monkeypatch, tmp_path
):
    """subprocess.CalledProcessError from mutation_gate triggers retry, not a crash."""
    import subprocess

    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=2))
    monkeypatch.chdir(tmp_path)

    attempt_count = [0]
    gate_call_count = [0]
    posted_errors = []

    def fake_implement(issue, previous_errors=None, **kwargs):
        attempt_count[0] += 1
        if attempt_count[0] == 2:
            assert previous_errors is not None
            assert "Mutation gate error" in previous_errors
        return _claude_result()

    def fake_mutation_gate(branch, issue_type, repo_dir=None):
        gate_call_count[0] += 1
        if gate_call_count[0] == 1:
            raise subprocess.CalledProcessError(
                returncode=1, cmd=["git", "checkout", "main", "--", "src/app.py"]
            )

    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )
    monkeypatch.setattr(implement_issue, "implement", fake_implement)
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: False)
    monkeypatch.setattr(
        implement_issue,
        "verify_implementation",
        lambda branch, issue_body="", title="", repo_dir=None: (True, ""),
    )
    monkeypatch.setattr(implement_issue, "mutation_gate", fake_mutation_gate)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: None)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue, "post_attempt_failure", lambda n, a, e: posted_errors.append(e)
    )

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is True
    assert attempt_count[0] == 2
    assert gate_call_count[0] == 2
    assert len(posted_errors) == 1
    assert "Mutation gate error" in posted_errors[0]


def test_build_implementation_prompt_truncates_body_plus_comments(monkeypatch, tmp_path):
    """Truncation applies to the combined body + appended comments."""
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(spec_truncation=100, repo="acme-corp/widget"),
    )
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_fetch_comments(issue_number, cfg):
        return ["Implementation Detail: " + "x" * 200]

    monkeypatch.setattr("autoloop.triage_issues.fetch_issue_comments", fake_fetch_comments)

    issue = {"number": 7, "title": "Issue with comments", "body": "short body"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "[Issue body truncated." in prompt
    assert "x" * 200 not in prompt


# --- changed-lines mutation stage tests ---

CALC_SRC = "def add(a, b):\n    return a + b\n"
WEAK_CHECK = "import sys\nsys.path.insert(0, 'src')\nimport calc\ncalc.add(1, 2)\n"
STRONG_CHECK = "import sys\nsys.path.insert(0, 'src')\nimport calc\nassert calc.add(1, 2) == 3\n"


def _seed_repo(
    tmp_path: Path, monkeypatch, main_files: dict[str, str], branch_files: dict[str, str]
) -> Path:
    """Build a git repo with `main_files` on main and `branch_files` committed on `feature`.

    `origin/main` points at main, as it does after `git fetch origin main`.
    """
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "Test Bot")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "bot@example.com")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    for files in ({".gitignore": "__pycache__/\n", **main_files}, branch_files):
        for path, text in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text)
        _git("add", "-A", cwd=repo)
        _git("commit", "-q", "-m", "seed", cwd=repo)
        if files is not branch_files:
            _git("update-ref", "refs/remotes/origin/main", "main", cwd=repo)
            _git("checkout", "-q", "-b", "feature", cwd=repo)
    return repo


def _python_cmd(code_or_script: str) -> str:
    return f"{shlex.quote(sys.executable)} {code_or_script}"


def _calc_repo(tmp_path, monkeypatch, check: str) -> Path:
    """Seeded fixture: the branch adds src/calc.py and a check script under tests/."""
    return _seed_repo(
        tmp_path,
        monkeypatch,
        {"README.md": "fixture\n"},
        {"src/calc.py": CALC_SRC, "tests/check_calc.py": check},
    )


def _mutation_cfg(**overrides):
    defaults = {
        "test_pattern": "tests/*",
        "verify_cmd": _python_cmd("tests/check_calc.py"),
        "mutation_mode": "changed-lines",
    }
    defaults.update(overrides)
    return _test_cfg(**defaults)


def _report(
    survivors=None, skipped_files=None, killed=1, timed_out=None, not_scored="", warning=""
):
    from autoloop.mutation import MutationResult

    survivors = list(survivors or [])
    timed_out = list(timed_out or [])
    tested = killed + len(survivors)
    if not_scored or (timed_out and not tested):
        kill_rate = None
    else:
        kill_rate = killed / tested if tested else 1.0
    result = MutationResult(
        killed=killed,
        survived=len(survivors),
        kill_rate=kill_rate,
        passed=True,
        survivors=survivors,
        timed_out=timed_out,
        not_scored=not_scored,
        warning=warning,
    )
    return implement_issue.MutationReport(result, list(skipped_files or []))


def _mutant(line=2, description="drop statement `Assign`"):
    from autoloop.mutation import Mutant

    return Mutant("src/calc.py", "add", line, description, "")


def _survivor(file="src/calc.py", function="add", mutation="return value -> None"):
    from autoloop.mutation import Survivor

    return Survivor(file, function, mutation)


def test_weak_test_passes_revert_gate_but_changed_lines_names_survivor(monkeypatch, tmp_path):
    """A test that calls add() without asserting passes the revert check but leaves a survivor."""
    repo = _calc_repo(tmp_path, monkeypatch, WEAK_CHECK)

    monkeypatch.setattr(implement_issue, "cfg", _mutation_cfg(mutation_mode=""))
    assert mutation_gate("feature", "feature", repo) is None

    monkeypatch.setattr(implement_issue, "cfg", _mutation_cfg())
    report = mutation_gate("feature", "feature", repo)

    assert report is not None
    assert report.result.survived >= 1
    survivor = report.result.survivors[0]
    assert survivor.file == "src/calc.py"
    assert survivor.function == "add"
    assert survivor.mutation == "return value -> None"
    assert (repo / "src/calc.py").read_text() == CALC_SRC
    assert _git("status", "--porcelain", cwd=repo) == ""


def test_mutation_gate_mode_unset_never_runs_changed_lines(monkeypatch):
    """With mutation.mode unset, mutation_gate returns None and skips the runner."""
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(test_pattern="tests/*.py", test_timeout=60)
    )
    stage_calls = []
    monkeypatch.setattr(
        implement_issue, "run_changed_lines_stage", lambda *a, **kw: stage_calls.append(a)
    )

    def fake_run(cmd_or_str, **kwargs):
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "diff", "--name-status"]:
            return type("R", (), {"returncode": 0, "stdout": "M\tsrc/app.py\n"})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:2] == ["git", "merge-base"]:
            return type("R", (), {"returncode": 0, "stdout": f"{MERGE_BASE}\n"})()
        if isinstance(cmd_or_str, str):
            return type("R", (), {"returncode": 1, "stdout": "FAILED", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    assert mutation_gate("autoloop/42-feat", "feat") is None
    assert stage_calls == []


def test_mutation_gate_empty_test_pattern_skips_changed_lines(monkeypatch):
    """With test_pattern empty, the changed-lines stage is not invoked."""
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(test_pattern="", mutation_mode="changed-lines")
    )
    stage_calls = []
    monkeypatch.setattr(
        implement_issue, "run_changed_lines_stage", lambda *a, **kw: stage_calls.append(a)
    )
    run_calls = []
    monkeypatch.setattr(implement_issue.subprocess, "run", lambda *a, **kw: run_calls.append(a))

    assert mutation_gate("autoloop/42-feat", "feat") is None
    assert stage_calls == []
    assert run_calls == []


def test_mutation_gate_fails_below_nonzero_threshold(monkeypatch, tmp_path):
    """A kill rate below a non-zero threshold fails the gate and names the survivor."""
    repo = _calc_repo(tmp_path, monkeypatch, WEAK_CHECK)
    monkeypatch.setattr(implement_issue, "cfg", _mutation_cfg(mutation_threshold=50))

    with pytest.raises(implement_issue.MutationGateError) as excinfo:
        mutation_gate("feature", "feature", repo)

    assert isinstance(excinfo.value, RuntimeError)
    assert "below mutation.threshold 50%" in str(excinfo.value)
    assert "`src/calc.py` in `add`: return value -> None" in str(excinfo.value)
    assert excinfo.value.report.result.survived >= 1
    assert (repo / "src/calc.py").read_text() == CALC_SRC


def test_mutation_gate_zero_threshold_reports_survivors_without_failing(monkeypatch, tmp_path):
    """With threshold 0 the stage is report-only: survivors are returned, the gate passes."""
    repo = _calc_repo(tmp_path, monkeypatch, WEAK_CHECK)
    monkeypatch.setattr(implement_issue, "cfg", _mutation_cfg(mutation_threshold=0))

    report = mutation_gate("feature", "feature", repo)

    assert report.result.passed is True
    assert report.result.survived >= 1


def test_mutation_gate_passes_at_or_above_threshold(monkeypatch, tmp_path):
    """A kill rate at or above a non-zero threshold passes the gate."""
    repo = _calc_repo(tmp_path, monkeypatch, STRONG_CHECK)
    monkeypatch.setattr(implement_issue, "cfg", _mutation_cfg(mutation_threshold=100))

    report = mutation_gate("feature", "feature", repo)

    assert report.result.passed is True
    assert report.result.killed >= 1
    assert report.result.survived == 0
    assert report.result.kill_rate == 1.0


def test_mutation_gate_js_only_diff_skipped_and_passes(monkeypatch, tmp_path):
    """A diff touching only a .js file never fails the gate and lists the file as skipped."""
    repo = _seed_repo(
        tmp_path,
        monkeypatch,
        {"src/app.js": "module.exports = 1;\n"},
        {"src/app.js": "module.exports = 2;\n"},
    )
    check = "-c \"import sys; sys.exit('= 2' not in open('src/app.js').read())\""
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _mutation_cfg(verify_cmd=_python_cmd(check), mutation_threshold=80),
    )

    report = mutation_gate("feature", "feature", repo)

    assert report.skipped_files == ["src/app.js"]
    assert report.result.survivors == []
    assert report.result.passed is True
    section = implement_issue.build_mutation_review_section(report)
    assert "`src/app.js`" in section
    assert "no mutant was scored" in section
    assert "%" not in section


def _slow_fox_cfg(repo, **overrides):
    """Config whose mutation tests need 3 seconds but get 1. Writes the script into `repo`."""
    script = 'import time\ntime.sleep(3)\nprint("The quick brown fox — über")\n'
    (repo / "check_fox.py").write_text(script, encoding="utf-8")
    return _mutation_cfg(
        mutation_test_cmd=_python_cmd("check_fox.py"), mutation_timeout=1, **overrides
    )


def test_mutation_gate_fails_when_unmutated_tests_are_too_slow(monkeypatch, tmp_path):
    """Regression (#709): a timeout that is too short counted every mutant as killed."""
    repo = _calc_repo(tmp_path, monkeypatch, STRONG_CHECK)
    monkeypatch.setattr(implement_issue, "cfg", _slow_fox_cfg(repo, mutation_threshold=80))

    with pytest.raises(implement_issue.MutationGateError) as excinfo:
        mutation_gate("feature", "feature", repo)

    assert "the unmutated tests don't finish within 1 second " in str(excinfo.value)
    assert "kill rate" not in str(excinfo.value)
    assert excinfo.value.report.result.killed == 0


def test_mutation_gate_zero_threshold_reports_why_not_scored(monkeypatch, tmp_path, capsys):
    """With threshold 0 the build continues; the console and PR comment say why."""
    repo = _calc_repo(tmp_path, monkeypatch, STRONG_CHECK)
    monkeypatch.setattr(implement_issue, "cfg", _slow_fox_cfg(repo))

    report = mutation_gate("feature", "feature", repo)

    section = implement_issue.build_mutation_review_section(report)
    for text in (section, capsys.readouterr().out):
        assert "not scored" in text
        assert "the unmutated tests don't finish within 1 second " in text
        assert "%" not in text


# Fails unless Python keeps its bytecode next to the source, as it does in a normal run.
PYCACHE_CHECK = """\
import sys
sys.path.insert(0, 'src')
import calc
from importlib.util import cache_from_source
if not cache_from_source('src/calc.py').startswith('src/__pycache__'):
    print('FAILED tests/check_calc.py::test_bytecode_of_the_quick_fox')
    sys.exit(1)
assert calc.add(1, 2) == 3
"""


def _attempt_comment(monkeypatch, error) -> str:
    """Return the issue comment that a failed attempt with this error posts."""
    calls = []
    with monkeypatch.context() as patched:
        patched.setattr(implement_issue.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
        implement_issue.post_attempt_failure(42, 1, str(error))
    return calls[0][-1]


@pytest.fixture
def pycache_repo(monkeypatch, tmp_path):
    """A repo whose tests pass, but not under the variables that the mutation check sets."""
    for name in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"):
        monkeypatch.delenv(name, raising=False)
    return _calc_repo(tmp_path, monkeypatch, PYCACHE_CHECK)


def _assert_explains_pycache_failure(text: str) -> None:
    assert "test_bytecode_of_the_quick_fox" in text
    assert 'PYTHONDONTWRITEBYTECODE=1 PYTHONPYCACHEPREFIX="$(mktemp -d)" ' in text
    assert "tests/check_calc.py" in text
    assert "the unmutated tests fail" in text


def test_unmutated_failure_names_the_test_and_the_variables(monkeypatch, pycache_repo, capsys):
    """Regression (#732): tests that pass in the normal run failed here without any detail."""
    monkeypatch.setattr(implement_issue, "cfg", _mutation_cfg(mutation_threshold=50))
    assert implement_issue.verify_implementation("feature", repo_dir=pycache_repo) == (True, "")

    with pytest.raises(implement_issue.MutationGateError) as excinfo:
        mutation_gate("feature", "feature", pycache_repo)

    _assert_explains_pycache_failure(capsys.readouterr().out)
    comment = _attempt_comment(monkeypatch, excinfo.value)
    _assert_explains_pycache_failure(comment)
    # The reason goes before the output (#758).
    _, reason, output = comment.partition("Reason: the unmutated tests fail\n")
    assert reason and "test_bytecode_of_the_quick_fox" in output


def test_unmutated_failure_with_zero_threshold_is_explained_on_the_pr(
    monkeypatch, pycache_repo, capsys
):
    monkeypatch.setattr(implement_issue, "cfg", _mutation_cfg())

    report = mutation_gate("feature", "feature", pycache_repo)

    assert report.result.passed is True
    _assert_explains_pycache_failure(capsys.readouterr().out)
    _assert_explains_pycache_failure(implement_issue.build_mutation_review_section(report))


NOISY_CHECK = """\
import os, sys
sys.path.insert(0, 'src')
import calc
if os.environ.get('PYTHONPYCACHEPREFIX') or 'ALWAYS' in os.environ:
    print('START')
    print('fox\\n' * 1_300_000)
    print('```')
    print('key', os.environ['EXAMPLE_API_KEY'], 'home', os.environ['HOME'] + '/x')
    print('in', os.getcwd() + '/tests/a.py', file=sys.stderr)
    print('in', os.getcwd() + '/tests/b.py')
    sys.exit(1)
assert calc.add(1, 2) == 3
"""


@pytest.mark.parametrize("stage", ["tests", "mutation"])
def test_long_private_output_is_safe_in_the_issue_comment(monkeypatch, tmp_path, capsys, stage):
    repo = _calc_repo(tmp_path, monkeypatch, NOISY_CHECK)
    monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)
    monkeypatch.setenv("EXAMPLE_API_KEY", "quick/brown+fox==")
    monkeypatch.setattr(implement_issue, "cfg", _mutation_cfg(mutation_threshold=50))
    if stage == "tests":
        monkeypatch.setenv("ALWAYS", "1")
        valid, error = implement_issue.verify_implementation("feature", repo_dir=repo)
        assert not valid
        reason = "fox"  # the comment keeps the last 500 characters of the output
    else:
        with pytest.raises(implement_issue.MutationGateError) as excinfo:
            mutation_gate("feature", "feature", repo)
        error = excinfo.value
        reason = "Reason: the unmutated tests fail"
        log = capsys.readouterr().out
        assert log.count("\nfox") < implement_issue.LOG_OUTPUT_LINES

    comment = _attempt_comment(monkeypatch, error)

    assert reason in comment
    assert "key *** home ~/x" in comment
    assert "in ./tests/b.py" in comment
    for private in ("quick/brown+fox==", os.environ["HOME"], str(repo), "START"):
        assert private not in comment
    assert len(comment) < 2100
    title, _, block = comment.partition("\n\n")
    assert block.startswith("````\n")
    assert block.endswith("\n````")
    assert "\n```\n" in block


def test_changed_test_modules(monkeypatch, tmp_path):
    """Test data, conftest.py, deleted files and old names are left out (#759)."""
    moved = "".join(f"VALUE_{n} = {n}\n" for n in range(20))
    base = {"tests/test_old.py": moved, "tests/test_gone.py": "x = 1\n", "tests/test_same.py": ""}
    awkward = "tests/test_it's a ü.py"
    repo = _seed_repo(
        tmp_path,
        monkeypatch,
        {"tests/test_edited.py": "x = 1\n", **base},
        {
            "src/calc.py": CALC_SRC,
            "src/test_calc.py": "",
            "tests/test_edited.py": "x = 2\n",
            awkward: "",
            "tests/conftest.py": "",
            "tests/data.json": "{}",
            "tests/helpers.py": "",
        },
    )
    subprocess.run(["git", "mv", "tests/test_old.py", "tests/test_new.py"], cwd=repo, check=True)
    subprocess.run(["git", "rm", "-q", "tests/test_gone.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "move"], cwd=repo, check=True)
    monkeypatch.setattr(implement_issue, "cfg", _mutation_cfg())

    files = implement_issue._changed_test_modules("feature", repo)

    assert set(files) == {awkward, "tests/test_edited.py", "tests/test_new.py"}


def test_mutation_gate_runs_the_changed_tests_first(monkeypatch, tmp_path, capsys):
    repo = _seed_repo(
        tmp_path,
        monkeypatch,
        {"README.md": "fixture\n"},
        {"src/calc.py": CALC_SRC, "tests/test_calc.py": STRONG_CHECK},
    )
    cfg = _mutation_cfg(
        verify_cmd=_python_cmd("tests/test_calc.py"),
        mutation_targeted_cmd=f"{shlex.quote(sys.executable)} {{files}}",
        mutation_threshold=80,
    )
    monkeypatch.setattr(implement_issue, "cfg", cfg)

    report = mutation_gate("feature", "feature", repo)

    killed = report.result.killed
    assert killed > 0
    assert f"The changed tests caught {killed} of {killed} mutants" in capsys.readouterr().out


def test_run_changed_lines_stage_prints_counts_and_timed_out_mutants(monkeypatch, capsys):
    report = _report(survivors=[_survivor()], killed=3, timed_out=[_mutant()])
    monkeypatch.setattr(implement_issue, "cfg", _mutation_cfg())
    monkeypatch.setattr(implement_issue, "collect_diff", lambda *a: "")
    monkeypatch.setattr(implement_issue, "generate_mutants", lambda *a: ([], ["web/app.js"]))
    monkeypatch.setattr(implement_issue, "run_mutants", lambda *a: report.result)

    stage_report = implement_issue.run_changed_lines_stage("feature")

    assert stage_report.result is report.result
    assert stage_report.skipped_files == ["web/app.js"]
    out = capsys.readouterr().out
    assert "3/4 mutants killed (75%), 1 survived, 1 timed out" in out
    assert "Mutant timed out: `src/calc.py:2` in `add`: drop statement `Assign`" in out


# --- stale local main (#585) ---


def _stale_main_repo(tmp_path: Path, monkeypatch) -> Path:
    """Build a repo whose local main is one commit behind origin/main.

    The extra origin/main commit adds `autoloop/x.py` and `tests/test_other.py`. The
    `feature` branch starts from origin/main and changes only `src/app.py`.
    """
    repo = _seed_repo(
        tmp_path,
        monkeypatch,
        {"src/app.py": "VALUE = 1\n"},
        {"autoloop/x.py": "X = 1\n", "tests/test_other.py": "def test_other():\n    pass\n"},
    )
    # The commit seeded on `feature` is the one merged elsewhere; origin/main has it.
    _git("update-ref", "refs/remotes/origin/main", "feature", cwd=repo)
    (repo / "src" / "app.py").write_text("VALUE = 2\n")
    _git("commit", "-q", "-am", "change app", cwd=repo)
    return repo


def test_find_protected_changes_ignores_commits_missing_from_stale_main(monkeypatch, tmp_path):
    """Regression (#585): files merged to origin/main after the last pull are not reported."""
    repo = _stale_main_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(protected_paths=["autoloop/"]))

    assert find_protected_changes("feature", repo) == []


def test_verify_implementation_changed_files_ignore_stale_main(monkeypatch, tmp_path):
    """Regression (#585): another PR's test file does not satisfy the test-file check."""
    repo = _stale_main_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(verify_cmd="true", lint_command="", test_pattern="tests/*"),
    )
    received = {}

    def fake_collect(**kwargs):
        received.update(kwargs)
        return []

    monkeypatch.setattr(implement_issue, "collect_verification_errors", fake_collect)

    implement_issue.verify_implementation("feature", repo_dir=repo)

    assert received["changed_files"] == ["src/app.py"]
    assert received["ahead_count"].strip() == "1"


def test_mutation_gate_reverts_only_branch_files_from_merge_base(monkeypatch, tmp_path):
    """Regression (#585): the revert checks out the branch's files from the merge base
    with origin/main and leaves files merged elsewhere alone."""
    repo = _stale_main_repo(tmp_path, monkeypatch)
    check = "-c \"import sys; sys.exit('= 2' not in open('src/app.py').read())\""
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(test_pattern="tests/*", verify_cmd=_python_cmd(check), test_timeout=60),
    )
    removed = []
    monkeypatch.setattr(implement_issue.os, "remove", lambda p: removed.append(str(p)))
    checkouts = []
    real_run = subprocess.run

    def tracking_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["git", "checkout"]:
            checkouts.append(cmd)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(implement_issue.subprocess, "run", tracking_run)

    assert mutation_gate("feature", "feature", repo) is None

    merge_base = _git("rev-parse", "origin/main", cwd=repo)
    assert checkouts[0] == ["git", "checkout", merge_base, "--", "src/app.py"]
    assert checkouts[1] == ["git", "checkout", "feature", "--", "src/app.py"]
    assert removed == []
    assert _git("status", "--porcelain", cwd=repo) == ""


def test_is_branch_empty_true_when_local_main_is_behind(monkeypatch, tmp_path):
    """Regression (#585): a branch with no commits of its own is empty even when the
    local main lags origin/main."""
    repo = _stale_main_repo(tmp_path, monkeypatch)
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    _git("checkout", "-q", "-b", "untouched", "origin/main", cwd=repo)

    assert is_branch_empty("untouched", repo) is True
    assert is_branch_empty("feature", repo) is False


def test_build_mutation_review_section_lists_survivors_and_skipped_files():
    """The review section names each survivor's file, function and mutation, and skipped files."""
    report = _report(
        survivors=[
            _survivor(),
            _survivor("src/rules.py", "Box.check", "comparison `<` -> `>=`"),
        ],
        skipped_files=["web/app.js", "src/broken.py"],
    )

    section = implement_issue.build_mutation_review_section(report)

    assert "1/3 mutants killed (33%)" in section
    assert "- `src/calc.py` in `add`: return value -> None" in section
    assert "- `src/rules.py` in `Box.check`: comparison `<` -> `>=`" in section
    assert "- `web/app.js`" in section
    assert "- `src/broken.py`" in section


def test_build_mutation_review_section_empty_when_nothing_to_report():
    assert implement_issue.build_mutation_review_section(None) == ""
    assert implement_issue.build_mutation_review_section(_report()) == ""


def test_summarize_mutation_result():
    """The counts are always given, the kill rate only for a scored result."""
    summarize = implement_issue.summarize_mutation_result
    mutants = [_mutant(), _mutant(3)]

    scored = _report(survivors=[_survivor()], killed=3, timed_out=mutants[:1]).result
    assert summarize(scored) == "3/4 mutants killed (75%), 1 survived, 1 timed out"
    only_one = _report(killed=0, timed_out=mutants[:1]).result
    assert summarize(only_one) == "no mutant was scored (0 killed, 0 survived, 1 timed out)"
    not_scored = _report(killed=1, timed_out=mutants, not_scored="too many").result
    assert summarize(not_scored) == "not scored (1 killed, 0 survived, 2 timed out): too many"


def test_build_mutation_review_section_names_timed_out_mutants():
    section = implement_issue.build_mutation_review_section(_report(timed_out=[_mutant()]))

    assert "1/1 mutants killed (100%), 0 survived, 1 timed out" in section
    assert "- `src/calc.py:2` in `add`: drop statement `Assign`" in section


def test_build_mutation_review_section_shows_warning():
    section = implement_issue.build_mutation_review_section(_report(warning="slow tests"))

    assert "Warning: slow tests" in section


def test_not_scored_gate_error_keeps_reason_in_a_cut_comment(monkeypatch):
    """The issue comment keeps the last 2000 characters, which must include the reason."""
    calls = []
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.setattr(implement_issue.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    report = _report(timed_out=[_mutant(n) for n in range(100)], not_scored="too many timeouts")
    error = implement_issue.MutationGateError(report, 80)

    implement_issue.post_attempt_failure(42, 1, str(error))

    assert len(str(error)) > 2000
    assert "too many timeouts" in calls[0][-1]
    assert "timed out: `src/calc.py:99` in `add`" in calls[0][-1]


@pytest.mark.parametrize("output", ["", "." * 1500], ids=["no-output", "long-output"])
def test_memory_stop_gives_the_reason_and_the_advice_first(monkeypatch, output):
    """#758: the reason came after 20 lines of dots, so a person blamed the issue's code."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    reason = "the unmutated tests use more than 4096 MB (`mutation.memory_limit`)"
    report = _report(killed=0, not_scored=reason)
    result = dataclasses.replace(report.result, advice=mutation.MEMORY_ADVICE)
    report = dataclasses.replace(report, result=result, test_output=output)

    error = f"Mutation gate error: {implement_issue.MutationGateError(report, 80)}"
    lines = _attempt_comment(monkeypatch, error).splitlines()

    start = lines.index("```") + 1
    assert lines[start].startswith("Mutation gate error: mutation.threshold is 80%")
    assert lines[start + 1] == f"Reason: {reason}"
    assert "not necessarily the code of this issue" in lines[start + 2]
    assert ("...." in "".join(lines[start + 3 :])) is bool(output)
    assert mutation.MEMORY_ADVICE in implement_issue.build_mutation_review_section(report)


def test_reason_stays_when_the_details_are_too_long(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    report = dataclasses.replace(
        _report(killed=0, not_scored="the unmutated tests fail"),
        test_output="x" * 1500,
        hint="To repeat this run:\n" + "y" * 3000,
    )

    error = f"Mutation gate error: {implement_issue.MutationGateError(report, 80)}"

    assert "Reason: the unmutated tests fail" in _attempt_comment(monkeypatch, error)


def test_build_mutation_fix_section():
    """Each survivor becomes an add-a-test instruction only when auto-fix is on."""
    report = _report(survivors=[_survivor(), _survivor("src/b.py", "g", "constant 5 -> 6")])

    section = implement_issue.build_mutation_fix_section(report, auto_fix=True)

    assert "## Surviving Mutants" in section
    assert "Add a test that kills this mutant: `src/calc.py` in `add`" in section
    assert "Add a test that kills this mutant: `src/b.py` in `g`: constant 5 -> 6" in section
    assert implement_issue.build_mutation_fix_section(report, auto_fix=False) == ""
    assert implement_issue.build_mutation_fix_section(_report(), auto_fix=True) == ""
    assert implement_issue.build_mutation_fix_section(None, auto_fix=True) == ""


def test_build_mutation_fix_section_ignores_timed_out_mutants():
    build = implement_issue.build_mutation_fix_section
    assert build(_report(timed_out=[_mutant()]), auto_fix=True) == ""

    section = build(_report(survivors=[_survivor()], timed_out=[_mutant()]), auto_fix=True)
    assert "return value -> None" in section
    assert "drop statement" not in section


def _patch_single_issue(monkeypatch, mutation_gate_fn, calls, prompts=None, approved=True):
    """Stub implement_single_issue's collaborators, recording subprocess calls and prompts."""

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    if prompts is None:
        monkeypatch.setattr(implement_issue, "implement", lambda *a, **kw: _claude_result())
    else:
        monkeypatch.setattr(
            implement_issue, "build_implementation_prompt", lambda issue, repo_dir=None: "BASE"
        )
        monkeypatch.setattr(
            implement_issue,
            "run_claude",
            lambda prompt, *a, **kw: prompts.append(prompt) or _claude_result(),
        )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: False)
    monkeypatch.setattr(
        implement_issue,
        "verify_implementation",
        lambda branch, issue_body="", title="", repo_dir=None: (True, ""),
    )
    monkeypatch.setattr(implement_issue, "mutation_gate", mutation_gate_fn)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (approved, "", _free_review()),
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 99)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)
    monkeypatch.setattr(implement_issue, "try_auto_merge", lambda *a, **kw: ("skipped", {}))


def _pr_comments(calls) -> list[str]:
    return [
        c[c.index("--body") + 1]
        for c in calls
        if isinstance(c, list) and c[:4] == ["gh", "pr", "comment", "99"]
    ]


@pytest.mark.parametrize("auto_fix", [False, True])
def test_review_comment_includes_survivors_and_skipped_files(monkeypatch, tmp_path, auto_fix):
    """The PR review comment names each survivor and lists the skipped files."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.chdir(tmp_path)
    report = _report(
        survivors=[_survivor(), _survivor("src/rules.py", "check", "boolean `and` -> `or`")],
        skipped_files=["web/app.js"],
    )
    calls = []
    _patch_single_issue(monkeypatch, lambda *a, **kw: report, calls)

    assert implement_single_issue(_FAKE_ISSUE, auto_fix=auto_fix) is True

    comments = _pr_comments(calls)
    assert len(comments) == 1
    body = comments[0]
    assert "`src/calc.py` in `add`: return value -> None" in body
    assert "`src/rules.py` in `check`: boolean `and` -> `or`" in body
    assert "- `web/app.js`" in body
    if auto_fix:
        assert "Review passed" in body


def test_no_mutation_comment_when_stage_did_not_run(monkeypatch, tmp_path):
    """Without a mutation report, no mutation comment is posted."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.chdir(tmp_path)
    calls = []
    _patch_single_issue(monkeypatch, lambda *a, **kw: None, calls)

    assert implement_single_issue(_FAKE_ISSUE) is True
    assert _pr_comments(calls) == []


def _failing_then_passing_gate(error):
    state = {"calls": 0}

    def gate(*args, **kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            raise error
        return None

    return gate


@pytest.mark.parametrize("auto_fix", [True, False])
def test_auto_fix_prompt_lists_survivors(monkeypatch, tmp_path, auto_fix):
    """With --auto-fix, the fix prompt asks for a test that kills each survivor; not without."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=2, mutation_threshold=50))
    monkeypatch.chdir(tmp_path)
    survivors = [_survivor(), _survivor("src/rules.py", "check", "constant 3 -> 4")]
    error = implement_issue.MutationGateError(_report(survivors=survivors, killed=0), 50)
    calls, prompts = [], []
    _patch_single_issue(monkeypatch, _failing_then_passing_gate(error), calls, prompts)

    assert implement_single_issue(_FAKE_ISSUE, auto_fix=auto_fix) is True

    assert len(prompts) == 2
    assert "## Surviving Mutants" not in prompts[0]
    fix_prompt = prompts[1]
    assert "below mutation.threshold 50%" in fix_prompt
    if auto_fix:
        assert "## Surviving Mutants" in fix_prompt
        assert "Add a test that kills this mutant: `src/calc.py` in `add`" in fix_prompt
        assert "Add a test that kills this mutant: `src/rules.py` in `check`" in fix_prompt
    else:
        assert "## Surviving Mutants" not in fix_prompt
        assert "Add a test that kills this mutant" not in fix_prompt


def test_auto_fix_prompt_has_no_survivor_section_without_survivors(monkeypatch, tmp_path):
    """A gate failure that carries no survivors adds no survivor section, even with auto-fix."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=2))
    monkeypatch.chdir(tmp_path)
    error = RuntimeError("tests pass without the implementation")
    calls, prompts = [], []
    _patch_single_issue(monkeypatch, _failing_then_passing_gate(error), calls, prompts)

    assert implement_single_issue(_FAKE_ISSUE, auto_fix=True) is True

    assert len(prompts) == 2
    assert "tests pass without the implementation" in prompts[1]
    assert "## Surviving Mutants" not in prompts[1]


@pytest.mark.parametrize("auto_fix", [False, True])
def test_result_not_scored_stops_without_another_attempt(monkeypatch, tmp_path, auto_fix):
    """Another attempt can't fix a timeout setting: post the reason and hand over to a person."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=3))
    monkeypatch.chdir(tmp_path)
    reason = "the unmutated tests don't finish within 1 second"
    error = implement_issue.MutationGateError(_report(killed=0, not_scored=reason), 80)
    calls, prompts, posted = [], [], []
    _patch_single_issue(monkeypatch, _failing_then_passing_gate(error), calls, prompts)
    monkeypatch.setattr(
        implement_issue, "post_attempt_failure", lambda n, a, e: posted.append((n, a, e))
    )

    assert implement_single_issue(_FAKE_ISSUE, auto_fix=auto_fix) is False

    assert len(prompts) == 1
    assert len(posted) == 1
    assert posted[0][:2] == (_FAKE_ISSUE["number"], 1)
    assert reason in posted[0][2]
    handoffs = [c for c in calls if isinstance(c, list) and "needs-human" in c]
    assert len(handoffs) == 1
    assert handoffs[0][:4] == ["gh", "issue", "edit", str(_FAKE_ISSUE["number"])]
    assert "in-progress" in handoffs[0]
    assert not [c for c in calls if isinstance(c, list) and c[:3] == ["git", "push", "-u"]]


# --- run_auto_fix_loop tests ---


def test_auto_fix_loop_review_passes_first_round(monkeypatch):
    """Review passes on first try: one review-pr call, zero fix-pr calls."""
    test_cfg = _test_cfg(max_pr_review_rounds=3)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd[:2] == ["autoloop", "review-pr"]:
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 42, "title": "Test", "body": "", "labels": []}
    run_auto_fix_loop(99, issue, test_cfg)

    review_calls = [c for c in calls if c[:2] == ["autoloop", "review-pr"]]
    fix_calls = [c for c in calls if c[:2] == ["autoloop", "fix-pr"]]
    assert len(review_calls) == 1
    assert len(fix_calls) == 0


def test_auto_fix_loop_fails_then_passes(monkeypatch):
    """Review fails N-1 times then passes: fix-pr called N-1 times, review-pr N times."""
    test_cfg = _test_cfg(max_pr_review_rounds=5)
    calls = []
    review_count = [0]

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd[:2] == ["autoloop", "review-pr"]:
            review_count[0] += 1
            rc = 0 if review_count[0] == 3 else 1
            return type("R", (), {"returncode": rc, "stdout": "output", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 42, "title": "Test", "body": "", "labels": []}
    run_auto_fix_loop(99, issue, test_cfg)

    review_calls = [c for c in calls if c[:2] == ["autoloop", "review-pr"]]
    fix_calls = [c for c in calls if c[:2] == ["autoloop", "fix-pr"]]
    assert len(review_calls) == 3
    assert len(fix_calls) == 2
    # No needs-human labeling since review eventually passed
    label_calls = [
        c
        for c in calls
        if isinstance(c, list)
        and len(c) >= 3
        and c[:3] in (["gh", "issue", "edit"], ["gh", "pr", "edit"])
    ]
    assert len(label_calls) == 0


def test_auto_fix_loop_exhaustion_labels_needs_human(monkeypatch):
    """All rounds fail: labels needs-human on both issue and PR, posts comment."""
    test_cfg = _test_cfg(max_pr_review_rounds=3, repo="acme-corp/widget")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd[:2] == ["autoloop", "review-pr"]:
            return type("R", (), {"returncode": 1, "stdout": "review findings", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 42, "title": "Test", "body": "", "labels": []}
    run_auto_fix_loop(99, issue, test_cfg)

    review_calls = [c for c in calls if c[:2] == ["autoloop", "review-pr"]]
    fix_calls = [c for c in calls if c[:2] == ["autoloop", "fix-pr"]]
    assert len(review_calls) == 4
    assert len(fix_calls) == 3

    issue_edit_calls = [
        c
        for c in calls
        if isinstance(c, list)
        and c[:3] == ["gh", "issue", "edit"]
        and "--add-label" in c
        and "needs-human" in c
    ]
    assert len(issue_edit_calls) == 1
    assert str(42) in issue_edit_calls[0]

    pr_edit_calls = [
        c
        for c in calls
        if isinstance(c, list)
        and c[:3] == ["gh", "pr", "edit"]
        and "--add-label" in c
        and "needs-human" in c
    ]
    assert len(pr_edit_calls) == 1
    assert str(99) in pr_edit_calls[0]

    comment_calls = [c for c in calls if isinstance(c, list) and c[:3] == ["gh", "pr", "comment"]]
    assert len(comment_calls) == 1
    body_idx = comment_calls[0].index("--body") + 1
    assert "auto-fix exhausted" in comment_calls[0][body_idx].lower()


def test_auto_fix_loop_never_merges(monkeypatch):
    """No code path calls gh pr merge."""
    test_cfg = _test_cfg(max_pr_review_rounds=3)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd[:2] == ["autoloop", "review-pr"]:
            return type("R", (), {"returncode": 1, "stdout": "findings", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 42, "title": "Test", "body": "", "labels": []}
    run_auto_fix_loop(99, issue, test_cfg)

    merge_calls = [
        c for c in calls if isinstance(c, list) and len(c) >= 3 and c[:3] == ["gh", "pr", "merge"]
    ]
    assert len(merge_calls) == 0


def test_auto_fix_loop_uses_subprocess_calls(monkeypatch):
    """Each review-pr and fix-pr invocation is a separate subprocess call."""
    test_cfg = _test_cfg(max_pr_review_rounds=2)
    calls = []
    review_count = [0]

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd[:2] == ["autoloop", "review-pr"]:
            review_count[0] += 1
            rc = 0 if review_count[0] == 2 else 1
            return type("R", (), {"returncode": rc, "stdout": "", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 42, "title": "Test", "body": "", "labels": []}
    run_auto_fix_loop(99, issue, test_cfg)

    review_calls = [c for c in calls if c[:2] == ["autoloop", "review-pr"]]
    fix_calls = [c for c in calls if c[:2] == ["autoloop", "fix-pr"]]
    assert len(review_calls) == 2
    assert len(fix_calls) == 1
    for c in review_calls:
        assert c == ["autoloop", "review-pr", "99", "--json"]
    # No findings in the review output, so fix-pr gets no findings file.
    for c in fix_calls:
        assert c == ["autoloop", "fix-pr", "99"]


def test_auto_fix_not_called_without_flag(monkeypatch, tmp_path):
    """When --auto-fix is not passed, review-pr and fix-pr subprocess calls are zero."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.chdir(tmp_path)
    calls = []

    def fake_subprocess_run(cmd, **kwargs):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-add-feature"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 99)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )

    result = implement_single_issue(_FAKE_ISSUE, auto_fix=False)
    assert result is True

    review_calls = [c for c in calls if isinstance(c, list) and c[:2] == ["autoloop", "review-pr"]]
    fix_calls = [c for c in calls if isinstance(c, list) and c[:2] == ["autoloop", "fix-pr"]]
    assert len(review_calls) == 0
    assert len(fix_calls) == 0


def test_auto_fix_loop_skips_needs_human_issues(monkeypatch):
    """Issues labeled needs-human are skipped — loop body never entered."""
    test_cfg = _test_cfg(max_pr_review_rounds=3)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 42, "title": "Test", "body": "", "labels": [{"name": "needs-human"}]}
    run_auto_fix_loop(99, issue, test_cfg)

    review_calls = [c for c in calls if isinstance(c, list) and c[:2] == ["autoloop", "review-pr"]]
    fix_calls = [c for c in calls if isinstance(c, list) and c[:2] == ["autoloop", "fix-pr"]]
    assert len(review_calls) == 0
    assert len(fix_calls) == 0


def test_auto_fix_protected_path_skips_loop(monkeypatch):
    """Protected-path issues return False from implement_single_issue, never entering the loop."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(protected_paths=["autoloop/"]))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    import autoloop.create_issue as create_issue_mod

    monkeypatch.setattr(
        create_issue_mod, "extract_files_from_spec", lambda body: ["autoloop/config.py"]
    )

    issue = {"number": 42, "title": "Modify config", "body": "", "labels": []}
    result = implement_single_issue(issue, auto_fix=True)
    assert result is False

    review_calls = [c for c in calls if isinstance(c, list) and c[:2] == ["autoloop", "review-pr"]]
    assert len(review_calls) == 0


def test_auto_fix_loop_logs_per_round(monkeypatch, capsys):
    """Each round logs cost/stats output."""
    test_cfg = _test_cfg(max_pr_review_rounds=3)
    review_count = [0]

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:2] == ["autoloop", "review-pr"]:
            review_count[0] += 1
            rc = 0 if review_count[0] == 2 else 1
            return type("R", (), {"returncode": rc, "stdout": "", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 42, "title": "Test", "body": "", "labels": []}
    run_auto_fix_loop(99, issue, test_cfg)

    output = capsys.readouterr().out
    assert "Auto-fix round 1/3" in output
    assert "Auto-fix round 2/3" in output


def test_auto_fix_exhaustion_includes_review_findings(monkeypatch):
    """Exhaustion comment contains the latest review comment from the PR."""
    test_cfg = _test_cfg(max_pr_review_rounds=2, repo="acme-corp/widget")
    calls = []
    review_body = "## Mutation Gate\n- FAIL: missing test for foo()"

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd[:2] == ["autoloop", "review-pr"]:
            return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["gh", "pr", "view"]:
            if "--json" in cmd and "comments" in cmd:
                payload = {
                    "comments": [
                        {"body": "unrelated comment"},
                        {"body": f"{implement_issue.REVIEW_FAILURE_MARKER}\n{review_body}"},
                    ]
                }
                return type(
                    "R", (), {"returncode": 0, "stdout": json.dumps(payload), "stderr": ""}
                )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 42, "title": "Test", "body": "", "labels": []}
    run_auto_fix_loop(99, issue, test_cfg)

    comment_calls = [c for c in calls if isinstance(c, list) and c[:3] == ["gh", "pr", "comment"]]
    assert len(comment_calls) == 1
    body_idx = comment_calls[0].index("--body") + 1
    body = comment_calls[0][body_idx]
    assert review_body in body
    assert "No review findings available" not in body
    assert implement_issue.REVIEW_FAILURE_MARKER not in body


def test_auto_fix_exhaustion_no_review_comment(monkeypatch):
    """Exhaustion comment says 'No review findings available' when no review comment exists."""
    test_cfg = _test_cfg(max_pr_review_rounds=2, repo="acme-corp/widget")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd[:2] == ["autoloop", "review-pr"]:
            return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["gh", "pr", "view"]:
            if "--json" in cmd and "comments" in cmd:
                payload = {"comments": [{"body": "unrelated comment"}]}
                return type(
                    "R", (), {"returncode": 0, "stdout": json.dumps(payload), "stderr": ""}
                )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    issue = {"number": 42, "title": "Test", "body": "", "labels": []}
    run_auto_fix_loop(99, issue, test_cfg)

    comment_calls = [c for c in calls if isinstance(c, list) and c[:3] == ["gh", "pr", "comment"]]
    assert len(comment_calls) == 1
    body_idx = comment_calls[0].index("--body") + 1
    body = comment_calls[0][body_idx]
    assert "No review findings available" in body


# --- review-pr findings → fix-pr wiring ---

_FOX = "The quick brown fox is not handled"


def _review_json(findings=None, success=False, include_findings=True):
    payload = {"success": success, "approved": success}
    if include_findings:
        payload["findings"] = findings if findings is not None else []
    return "Reviewing PR #99...\n" + json.dumps(payload) + "\n"


def _auto_fix_fake_run(review_stdouts, fix_commits=True, fix_hook=None):
    """Build a fake subprocess.run for run_auto_fix_loop.

    review_stdouts: list of (returncode, stdout) returned by successive review-pr calls.
    fix_commits: whether each fix-pr call advances the PR head SHA.
    fix_hook: called with (cmd, kwargs) on each fix-pr call; may raise.
    """
    state = {"calls": [], "fix_files": [], "head": 0, "reviews": 0}

    def fake_run(cmd, **kwargs):
        state["calls"].append(cmd)
        if cmd[:2] == ["autoloop", "review-pr"]:
            rc, out = review_stdouts[min(state["reviews"], len(review_stdouts) - 1)]
            state["reviews"] += 1
            return type("R", (), {"returncode": rc, "stdout": out, "stderr": ""})()
        if cmd[:2] == ["autoloop", "fix-pr"]:
            if "--findings-file" in cmd:
                path = Path(cmd[cmd.index("--findings-file") + 1])
                state["fix_files"].append((path, path.read_text()))
            if fix_commits:
                state["head"] += 1
            if fix_hook is not None:
                return fix_hook(cmd, kwargs)
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if cmd[:3] == ["gh", "pr", "view"] and "headRefOid" in cmd:
            out = json.dumps({"headRefOid": f"sha{state['head']}"})
            return type("R", (), {"returncode": 0, "stdout": out, "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    return fake_run, state


def _comment_bodies(calls):
    return [c[c.index("--body") + 1] for c in calls if c[:3] == ["gh", "pr", "comment"]]


def test_parse_review_pr_findings_reads_last_json_line():
    out = _review_json([_FOX, "second"])
    assert parse_review_pr_findings(out) == [_FOX, "second"]


def test_parse_review_pr_findings_missing_key_returns_empty():
    assert parse_review_pr_findings(_review_json(include_findings=False)) == []


def test_parse_review_pr_findings_non_json_returns_empty():
    assert parse_review_pr_findings("Review failed\nno json here") == []
    assert parse_review_pr_findings("") == []


def test_format_findings_bullets_each_finding():
    assert format_findings([_FOX, "  ", "other"]) == f"- {_FOX}\n- other"
    assert format_findings([]) == ""


def test_get_pr_head_sha(monkeypatch):
    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 0, "stdout": '{"headRefOid": "abc123"}'})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    assert implement_issue._get_pr_head_sha(99, "acme-corp/widget") == "abc123"


def test_get_pr_head_sha_failure_returns_none(monkeypatch):
    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 1, "stdout": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    assert implement_issue._get_pr_head_sha(99, "acme-corp/widget") is None


def test_auto_fix_loop_passes_review_findings_to_fix_pr(monkeypatch):
    """End to end: the review-pr --json finding text reaches the fix-pr invocation."""
    test_cfg = _test_cfg(max_pr_review_rounds=3)
    fake_run, state = _auto_fix_fake_run([(1, _review_json([_FOX])), (0, _review_json([], True))])
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    run_auto_fix_loop(99, {"number": 42, "labels": []}, test_cfg)

    review_calls = [c for c in state["calls"] if c[:2] == ["autoloop", "review-pr"]]
    fix_calls = [c for c in state["calls"] if c[:2] == ["autoloop", "fix-pr"]]
    assert all("--json" in c for c in review_calls)
    assert len(fix_calls) == 1
    assert "--findings-file" in fix_calls[0]
    assert len(state["fix_files"]) == 1
    assert _FOX in state["fix_files"][0][1]
    assert _comment_bodies(state["calls"]) == []


def test_auto_fix_loop_review_output_without_findings_key(monkeypatch):
    """review-pr --json output with no findings key does not crash the loop."""
    test_cfg = _test_cfg(max_pr_review_rounds=2)
    fake_run, state = _auto_fix_fake_run([(1, _review_json(include_findings=False))])
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    run_auto_fix_loop(99, {"number": 42, "labels": []}, test_cfg)

    fix_calls = [c for c in state["calls"] if c[:2] == ["autoloop", "fix-pr"]]
    assert fix_calls == [["autoloop", "fix-pr", "99"]] * 2
    assert len(_comment_bodies(state["calls"])) == 1


def test_auto_fix_loop_stops_when_fix_makes_no_commit(monkeypatch):
    """A fix round that leaves the head SHA unchanged ends the loop with an explanation."""
    test_cfg = _test_cfg(max_pr_review_rounds=3)
    fake_run, state = _auto_fix_fake_run([(1, _review_json([_FOX]))], fix_commits=False)
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    run_auto_fix_loop(99, {"number": 42, "labels": []}, test_cfg)

    review_calls = [c for c in state["calls"] if c[:2] == ["autoloop", "review-pr"]]
    fix_calls = [c for c in state["calls"] if c[:2] == ["autoloop", "fix-pr"]]
    assert len(review_calls) == 1
    assert len(fix_calls) == 1
    bodies = _comment_bodies(state["calls"])
    assert len(bodies) == 1
    assert "fix made no change" in bodies[0]
    assert _FOX in bodies[0]
    assert "exhausted" not in bodies[0]
    label_calls = [c for c in state["calls"] if "needs-human" in c and "--add-label" in c]
    assert len(label_calls) == 2


def test_auto_fix_loop_exhaustion_quotes_last_findings(monkeypatch):
    """Every fix commits but review keeps failing: exhausted comment quotes last findings."""
    test_cfg = _test_cfg(max_pr_review_rounds=3)
    fake_run, state = _auto_fix_fake_run(
        [
            (1, _review_json(["first round finding"])),
            (1, _review_json(["second round finding"])),
            (1, _review_json(["third round finding"])),
            (1, _review_json([_FOX])),
        ]
    )
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    run_auto_fix_loop(99, {"number": 42, "labels": []}, test_cfg)

    review_calls = [c for c in state["calls"] if c[:2] == ["autoloop", "review-pr"]]
    fix_calls = [c for c in state["calls"] if c[:2] == ["autoloop", "fix-pr"]]
    assert len(review_calls) == 4
    assert len(fix_calls) == 3
    assert [text for _, text in state["fix_files"]] == [
        "- first round finding",
        "- second round finding",
        "- third round finding",
    ]
    bodies = _comment_bodies(state["calls"])
    assert len(bodies) == 1
    assert "**AutoLoop auto-fix exhausted (3 fixes):**" in bodies[0]
    assert _FOX in bodies[0]
    assert "round finding" not in bodies[0]
    assert "No review findings available." not in bodies[0]


@pytest.mark.parametrize(("rounds", "fixes_text"), [(1, "1 fix"), (2, "2 fixes"), (3, "3 fixes")])
def test_auto_fix_loop_rounds_count_fixes(monkeypatch, rounds, fixes_text):
    """Regression (#636): N rounds are N fixes and N + 1 reviews, then needs-human once each."""
    fake_run, state = _auto_fix_fake_run([(1, _review_json([_FOX]))])
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    result = run_auto_fix_loop(
        99, {"number": 42, "labels": []}, _test_cfg(max_pr_review_rounds=rounds)
    )

    assert result == (False, None)
    steps = [c[1] for c in state["calls"] if c[0] == "autoloop"]
    assert steps == ["review-pr", "fix-pr"] * rounds + ["review-pr"]
    labelled = [c[1:4] for c in state["calls"] if "--add-label" in c and "needs-human" in c]
    assert labelled == [["issue", "edit", "42"], ["pr", "edit", "99"]]
    (body,) = _comment_bodies(state["calls"])
    assert f"**AutoLoop auto-fix exhausted ({fixes_text}):**" in body


def test_auto_fix_loop_one_round_passes_after_fix(monkeypatch, capsys):
    """Regression (#636): with 1 round, a PR repaired by the only fix is not sent to a person."""
    fake_run, state = _auto_fix_fake_run([(1, _review_json([_FOX])), (0, _review_json([], True))])
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    result = run_auto_fix_loop(99, {"number": 42, "labels": []}, _test_cfg(max_pr_review_rounds=1))

    assert result == (True, "sha1")
    steps = [c[1] for c in state["calls"] if c[0] == "autoloop"]
    assert steps == ["review-pr", "fix-pr", "review-pr"]
    assert not any("needs-human" in c for c in state["calls"])
    assert _comment_bodies(state["calls"]) == []
    out = capsys.readouterr().out
    assert "Auto-fix round 1/1: review failed" in out
    assert "Auto-fix closing review passed" in out


def test_auto_fix_loop_last_fix_without_commit_stops(monkeypatch):
    """The last allowed fix also stops the loop when it makes no commit: no closing review."""
    fake_run, state = _auto_fix_fake_run([(1, _review_json([_FOX]))], fix_commits=False)
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    run_auto_fix_loop(99, {"number": 42, "labels": []}, _test_cfg(max_pr_review_rounds=1))

    assert [c[1] for c in state["calls"] if c[0] == "autoloop"] == ["review-pr", "fix-pr"]
    (body,) = _comment_bodies(state["calls"])
    assert "**AutoLoop auto-fix stopped (round 1):** the fix made no change" in body


def test_auto_fix_loop_approved_first_round_never_fixes(monkeypatch):
    """A passing review in round 1 skips fix-pr and posts no exhaustion comment."""
    test_cfg = _test_cfg(max_pr_review_rounds=3)
    fake_run, state = _auto_fix_fake_run([(0, _review_json([], success=True))])
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    run_auto_fix_loop(99, {"number": 42, "labels": []}, test_cfg)

    assert [c for c in state["calls"] if c[:2] == ["autoloop", "fix-pr"]] == []
    assert _comment_bodies(state["calls"]) == []


def test_auto_fix_loop_removes_findings_file(monkeypatch):
    """The findings temp file is deleted after each fix-pr call."""
    test_cfg = _test_cfg(max_pr_review_rounds=3)
    fake_run, state = _auto_fix_fake_run([(1, _review_json([_FOX]))])
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    run_auto_fix_loop(99, {"number": 42, "labels": []}, test_cfg)

    assert len(state["fix_files"]) == 3
    for path, _ in state["fix_files"]:
        assert not path.exists()


def test_auto_fix_loop_removes_findings_file_when_fix_pr_fails(monkeypatch):
    """The findings temp file is deleted when fix-pr exits non-zero."""
    test_cfg = _test_cfg(max_pr_review_rounds=2)

    def failing_fix(cmd, kwargs):
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": "boom"})()

    fake_run, state = _auto_fix_fake_run([(1, _review_json([_FOX]))], fix_hook=failing_fix)
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    run_auto_fix_loop(99, {"number": 42, "labels": []}, test_cfg)

    assert len(state["fix_files"]) == 2
    for path, _ in state["fix_files"]:
        assert not path.exists()


def test_auto_fix_loop_removes_findings_file_when_fix_pr_raises(monkeypatch):
    """The findings temp file is deleted even when launching fix-pr raises."""
    test_cfg = _test_cfg(max_pr_review_rounds=2)

    def raising_fix(cmd, kwargs):
        raise FileNotFoundError("autoloop")

    fake_run, state = _auto_fix_fake_run([(1, _review_json([_FOX]))], fix_hook=raising_fix)
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    with pytest.raises(FileNotFoundError):
        run_auto_fix_loop(99, {"number": 42, "labels": []}, test_cfg)

    assert len(state["fix_files"]) == 1
    assert not state["fix_files"][0][0].exists()


def test_auto_fix_skipped_when_review_passes(monkeypatch, tmp_path):
    """When --auto-fix is set but initial review passes, auto-fix loop is not called."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.chdir(tmp_path)
    calls = []

    def fake_subprocess_run(cmd, **kwargs):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-add-feature"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 99)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )

    result = implement_single_issue(_FAKE_ISSUE, auto_fix=True)
    assert result is True

    review_calls = [c for c in calls if isinstance(c, list) and c[:2] == ["autoloop", "review-pr"]]
    fix_calls = [c for c in calls if isinstance(c, list) and c[:2] == ["autoloop", "fix-pr"]]
    assert len(review_calls) == 0
    assert len(fix_calls) == 0


def test_auto_fix_posts_comment_when_review_passes(monkeypatch, tmp_path):
    """When --auto-fix is set and initial review passes, a PR comment is posted."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.chdir(tmp_path)
    calls = []

    def fake_subprocess_run(cmd, **kwargs):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-add-feature"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 99)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )

    result = implement_single_issue(_FAKE_ISSUE, auto_fix=True)
    assert result is True

    comment_calls = [
        c
        for c in calls
        if isinstance(c, list) and len(c) >= 4 and c[:3] == ["gh", "pr", "comment"] and c[3] == "99"
    ]
    assert len(comment_calls) == 1
    body = comment_calls[0][comment_calls[0].index("--body") + 1]
    assert "Review passed" in body
    assert "**Cost:**" in body


def test_auto_fix_runs_when_review_fails(monkeypatch, tmp_path):
    """When --auto-fix is set and review fails, auto-fix loop runs after PR creation."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=1))
    monkeypatch.chdir(tmp_path)
    calls = []

    def fake_subprocess_run(cmd, **kwargs):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:2] == ["autoloop", "review-pr"]:
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-add-feature"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 99)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (False, "needs work", _free_review()),
    )

    result = implement_single_issue(_FAKE_ISSUE, auto_fix=True)
    assert result is True

    review_calls = [c for c in calls if isinstance(c, list) and c[:2] == ["autoloop", "review-pr"]]
    assert len(review_calls) >= 1


# --- In-implement review cost accounting (#451) ---


def _stub_cost_run(monkeypatch, tmp_path, impl_results, review_outcomes, max_retries=3):
    """Stub implement_single_issue's collaborators for cost-accounting tests.

    impl_results and review_outcomes are consumed one per attempt; review_outcomes holds
    (approved, feedback, ClaudeResult) tuples. Returns the list of subprocess calls.
    """
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=max_retries))
    monkeypatch.chdir(tmp_path)
    calls = []

    def fake_subprocess_run(cmd, **kwargs):
        calls.append(cmd)
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    impl_iter = iter(impl_results)
    review_iter = iter(review_outcomes)
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: next(impl_iter)
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-add-feature"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 99)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)
    monkeypatch.setattr(
        implement_issue, "review_implementation", lambda issue, branch, **kw: next(review_iter)
    )
    return calls


def _implement_rows(tmp_path):
    lines = _history_path(tmp_path).read_text().strip().splitlines()
    return [json.loads(line) for line in lines if json.loads(line)["type"] == "implement"]


def test_review_implementation_returns_review_claude_result(monkeypatch):
    """review_implementation returns the review call's ClaudeResult alongside the verdict."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    review_result = ClaudeResult(
        text='{"approved": true, "issues": [], "summary": "ok"}',
        cost_usd=0.4,
        input_tokens=10,
        output_tokens=5,
        cache_read_tokens=0,
        cache_creation_tokens=0,
        success=True,
    )
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda cmd, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )
    monkeypatch.setattr(implement_issue, "run_claude", lambda *a, **kw: review_result)

    approved, feedback, result = review_implementation(
        {"number": 1, "title": "T", "body": ""}, "branch"
    )

    assert approved is True
    assert result is review_result


def test_implement_logs_review_cost_in_run_total(monkeypatch, tmp_path):
    """Regression (#451): the logged row includes the review call's cost and tokens."""
    impl = _claude_result(cost_usd=1.00, input_tokens=1000, output_tokens=200)
    review = _claude_result(cost_usd=0.40, input_tokens=300, output_tokens=50)
    _stub_cost_run(monkeypatch, tmp_path, [impl], [(True, "", review)])

    assert implement_single_issue(_FAKE_ISSUE) is True

    rows = _implement_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["cost_usd"] == 1.40
    assert rows[0]["impl_cost_usd"] == 1.00
    assert rows[0]["review_cost_usd"] == 0.40
    assert rows[0]["input_tokens"] == 1300
    assert rows[0]["output_tokens"] == 250
    assert rows[0]["cache_read_tokens"] == 1000
    assert rows[0]["cache_creation_tokens"] == 600


def test_implement_sums_impl_and_review_cost_across_attempts(monkeypatch, tmp_path):
    """Regression (#451): two attempts that each reach review log all four Claude calls."""
    impls = [_claude_result(cost_usd=1.00), _claude_result(cost_usd=0.75)]
    reviews = [
        (False, "needs work", _claude_result(cost_usd=0.40)),
        (True, "", _claude_result(cost_usd=0.25)),
    ]
    _stub_cost_run(monkeypatch, tmp_path, impls, reviews)

    assert implement_single_issue(_FAKE_ISSUE) is True

    rows = _implement_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["attempts"] == 2
    assert rows[0]["cost_usd"] == 2.40
    assert rows[0]["impl_cost_usd"] == 1.75
    assert rows[0]["review_cost_usd"] == 0.65
    assert rows[0]["input_tokens"] == 4000
    assert rows[0]["output_tokens"] == 800


def test_implement_failed_run_logs_review_cost(monkeypatch, tmp_path):
    """Regression (#451): a run whose reviews all reject still logs the review cost."""
    impl = _claude_result(cost_usd=1.00)
    review = _claude_result(cost_usd=0.40)
    _stub_cost_run(monkeypatch, tmp_path, [impl], [(False, "needs work", review)], max_retries=1)
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)

    assert implement_single_issue(_FAKE_ISSUE) is False

    rows = _implement_rows(tmp_path)
    assert rows[0]["success"] is False
    assert rows[0]["cost_usd"] == 1.40
    assert rows[0]["impl_cost_usd"] == 1.00
    assert rows[0]["review_cost_usd"] == 0.40


def test_review_passed_comment_splits_implementation_and_review_cost(monkeypatch, tmp_path):
    """Regression (#451): the comment shows total, implementation and review cost separately."""
    impl = _claude_result(cost_usd=1.00)
    review = _claude_result(cost_usd=0.40)
    calls = _stub_cost_run(monkeypatch, tmp_path, [impl], [(True, "", review)])

    assert implement_single_issue(_FAKE_ISSUE, auto_fix=True) is True

    comment_calls = [c for c in calls if isinstance(c, list) and c[:3] == ["gh", "pr", "comment"]]
    assert len(comment_calls) == 1
    body = comment_calls[0][comment_calls[0].index("--body") + 1]
    assert "Review passed" in body
    assert "**Cost:** $1.40 total ($1.00 implementation + $0.40 review)" in body
    assert "Review cost" not in body


# --- review_implementation Jev shadow-mode wiring ---


def _review_cfg(**overrides):
    """Build config for review_implementation Jev tests."""
    defaults = {
        "impl_model": "haiku",
        "impl_timeout": 600,
        "repo": "acme-corp/widget",
        "jev_mode": "off",
        "jev_api_key_env": "OPENROUTER_API_KEY",
        "jev_model": "typesafe/jev-1.13",
        "jev_timeout_seconds": 10,
        "jev_gate_low": 0.15,
        "jev_gate_high": 0.85,
    }
    defaults.update(overrides)
    return AutoLoopConfig(**defaults)


def _stub_subprocess_for_review(monkeypatch):
    """Stub subprocess.run to return plausible git/claude output for review tests."""

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "git":
            return type("R", (), {"returncode": 0, "stdout": "src/foo.py\n", "stderr": ""})()
        return type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps(
                    {"result": '{"approved": true, "issues": [], "summary": "ok"}'}
                ),
                "stderr": "",
            },
        )()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)


def test_review_implementation_jev_off_no_jev_call(monkeypatch, tmp_path):
    """With jev_mode='off', no Jev calls are made and no log is written."""
    monkeypatch.setattr(implement_issue, "cfg", _review_cfg(jev_mode="off"))
    monkeypatch.chdir(tmp_path)
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    _stub_subprocess_for_review(monkeypatch)

    jev_called = []
    monkeypatch.setattr(
        "autoloop.jev.should_auto_merge",
        lambda *a, **kw: jev_called.append(True) or {},
    )

    approved, feedback, _ = review_implementation(
        {"number": 1, "title": "T", "body": "body"}, "branch", ctx=ctx
    )

    assert approved is True
    assert len(jev_called) == 0
    assert not (ctx.data_dir / "jev_decisions.jsonl").exists()
    assert not (tmp_path / "autoloop").exists()


def test_review_implementation_jev_shadow_logs_decision(monkeypatch, tmp_path):
    """With jev_mode='shadow', Jev is called and the decision is logged."""
    monkeypatch.setattr(implement_issue, "cfg", _review_cfg(jev_mode="shadow"))
    monkeypatch.chdir(tmp_path)
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    _stub_subprocess_for_review(monkeypatch)

    jev_response = {
        "meets_acceptance_criteria": 0.9,
        "latency": 0.05,
        "cost": 0.000014,
        "would_fallback": False,
    }
    monkeypatch.setattr("autoloop.jev.should_auto_merge", lambda *a, **kw: jev_response)

    approved, feedback, _ = review_implementation(
        {"number": 5, "title": "Test", "body": "body"}, "branch", ctx=ctx
    )

    assert approved is True

    log_file = ctx.data_dir / "jev_decisions.jsonl"
    assert log_file.exists()
    entry = json.loads(log_file.read_text().strip())
    assert entry["point"] == "auto-merge"
    assert entry["issue"] == 5
    assert entry["jev_call"] == {
        **jev_response,
        "band": {"meets_acceptance_criteria": {"low": 0.15, "high": 0.85}},
    }
    assert entry["incumbent_call"]["approved"] is True
    assert entry["outcome"] == "incumbent"
    assert entry["ttft"] == 0.05
    assert entry["cost"] == 0.000014
    assert "timestamp" in entry


def test_review_implementation_jev_shadow_returns_incumbent(monkeypatch, tmp_path):
    """With jev_mode='shadow', the return value matches the incumbent-only result."""
    monkeypatch.setattr(implement_issue, "cfg", _review_cfg(jev_mode="shadow"))
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "git":
            return type("R", (), {"returncode": 0, "stdout": "src/foo.py\n", "stderr": ""})()
        return type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps(
                    {
                        "result": json.dumps(
                            {
                                "approved": False,
                                "issues": ["missing test"],
                                "summary": "nope",
                            }
                        )
                    }
                ),
                "stderr": "",
            },
        )()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    jev_response = {
        "meets_acceptance_criteria": 0.95,
        "latency": 0.05,
        "cost": 0.000014,
        "would_fallback": False,
    }
    monkeypatch.setattr("autoloop.jev.should_auto_merge", lambda *a, **kw: jev_response)

    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    approved, feedback, _ = review_implementation(
        {"number": 7, "title": "Test", "body": "body"}, "branch", ctx=ctx
    )

    assert approved is False
    assert "missing test" in feedback

    log_file = ctx.data_dir / "jev_decisions.jsonl"
    entry = json.loads(log_file.read_text().strip())
    assert entry["issue"] == 7
    assert entry["incumbent_call"]["approved"] is False
    assert entry["jev_call"] == {
        **jev_response,
        "band": {"meets_acceptance_criteria": {"low": 0.15, "high": 0.85}},
    }


def test_review_implementation_jev_shadow_failure_continues(monkeypatch, tmp_path):
    """Jev failure in shadow mode does not affect the review result."""
    monkeypatch.setattr(implement_issue, "cfg", _review_cfg(jev_mode="shadow"))
    monkeypatch.chdir(tmp_path)
    _stub_subprocess_for_review(monkeypatch)

    def exploding_jev(*a, **kw):
        raise TimeoutError("jev endpoint timed out")

    monkeypatch.setattr("autoloop.jev.should_auto_merge", exploding_jev)
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)

    approved, feedback, _ = review_implementation(
        {"number": 9, "title": "Test", "body": "body"}, "branch", ctx=ctx
    )

    assert approved is True

    log_file = ctx.data_dir / "jev_decisions.jsonl"
    entry = json.loads(log_file.read_text().strip())
    assert entry["point"] == "auto-merge"
    assert entry["issue"] == 9
    assert entry["jev_call"]["error"] == "jev endpoint timed out"
    assert entry["incumbent_call"]["approved"] is True


def test_review_implementation_jev_shadow_passes_diff_and_issue(monkeypatch, tmp_path):
    """Jev receives the issue text and diff from the review context."""
    monkeypatch.setattr(implement_issue, "cfg", _review_cfg(jev_mode="shadow"))
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "git":
            if "diff" in cmd and "--name-only" not in cmd:
                return type(
                    "R",
                    (),
                    {"returncode": 0, "stdout": "+added line\n", "stderr": ""},
                )()
            return type("R", (), {"returncode": 0, "stdout": "src/foo.py\n", "stderr": ""})()
        return type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps(
                    {"result": '{"approved": true, "issues": [], "summary": "ok"}'}
                ),
                "stderr": "",
            },
        )()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    captured = {}

    def capture_jev(issue_text, diff, **kw):
        captured["issue_text"] = issue_text
        captured["diff"] = diff
        captured["mode"] = kw.get("mode")
        return {
            "meets_acceptance_criteria": 0.8,
            "latency": 0.05,
            "cost": 0.000014,
            "would_fallback": False,
        }

    monkeypatch.setattr("autoloop.jev.should_auto_merge", capture_jev)

    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    review_implementation(
        {"number": 11, "title": "Add widget", "body": "Widget spec"}, "branch", ctx=ctx
    )

    assert "Add widget" in captured["issue_text"]
    assert "Widget spec" in captured["issue_text"]
    assert "+added line" in captured["diff"]
    assert captured["mode"] == "shadow"


_JEV_RESPONSE = {
    "meets_acceptance_criteria": 0.9,
    "latency": 0.05,
    "cost": 0.000014,
    "would_fallback": False,
}


def test_review_implementation_jev_shadow_worktree_logs_to_main_ctx(monkeypatch, tmp_path):
    """Regression (#480): with a worktree repo_dir, the decision goes to the main ctx."""
    monkeypatch.setattr(implement_issue, "cfg", _review_cfg(jev_mode="shadow"))
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")
    wt_path = ctx.worktree_dir / "autoloop/5-add-widget"
    wt_path.mkdir(parents=True)
    monkeypatch.chdir(wt_path)
    _stub_subprocess_for_review(monkeypatch)
    monkeypatch.setattr("autoloop.jev.should_auto_merge", lambda *a, **kw: _JEV_RESPONSE)

    approved, _, _ = review_implementation(
        {"number": 5, "title": "Test", "body": "body"}, "branch", repo_dir=wt_path, ctx=ctx
    )

    assert approved is True
    entry = json.loads((ctx.data_dir / "jev_decisions.jsonl").read_text().strip())
    assert entry["point"] == "auto-merge"
    assert entry["issue"] == 5
    assert "pr" not in entry
    assert not (wt_path / "autoloop").exists()
    assert not (ctx.repo_dir / "autoloop").exists()


def test_review_implementation_jev_shadow_main_checkout_logs_to_ctx(monkeypatch, tmp_path):
    """Without worktree isolation (repo_dir is the main checkout), it still logs to ctx."""
    monkeypatch.setattr(implement_issue, "cfg", _review_cfg(jev_mode="shadow"))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=checkout)
    _stub_subprocess_for_review(monkeypatch)
    monkeypatch.setattr("autoloop.jev.should_auto_merge", lambda *a, **kw: _JEV_RESPONSE)

    review_implementation(
        {"number": 6, "title": "Test", "body": "body"},
        "branch",
        pr_number=99,
        repo_dir=checkout,
        ctx=ctx,
    )

    entry = json.loads((ctx.data_dir / "jev_decisions.jsonl").read_text().strip())
    assert entry["issue"] == 6
    assert entry["pr"] == 99
    assert not (checkout / "autoloop").exists()


def test_review_implementation_jev_log_failure_does_not_fail_review(monkeypatch, tmp_path, caplog):
    """A log_decision failure is logged and swallowed; the review result stands."""
    monkeypatch.setattr(implement_issue, "cfg", _review_cfg(jev_mode="shadow"))
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    _stub_subprocess_for_review(monkeypatch)
    monkeypatch.setattr("autoloop.jev.should_auto_merge", lambda *a, **kw: _JEV_RESPONSE)

    def broken_log(record, ctx_arg):
        raise OSError("disk full")

    monkeypatch.setattr("autoloop.jev_log.log_decision", broken_log)

    approved, feedback, _ = review_implementation(
        {"number": 8, "title": "Test", "body": "body"}, "branch", ctx=ctx
    )

    assert approved is True
    assert feedback
    assert "Failed to log Jev auto-merge decision" in caplog.text


def test_implement_single_issue_worktree_passes_main_ctx_to_review(monkeypatch, tmp_path):
    """Regression (#480): implement_single_issue hands review_implementation the main ctx."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(implement_isolation="worktree"))
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")
    wt_path = ctx.worktree_dir / "autoloop/42-add-feature"
    _patch_single_issue_steps(monkeypatch, ctx, wt_path, {})
    review_kwargs = []

    def fake_review(*args, **kwargs):
        review_kwargs.append(kwargs)
        return True, "", _free_review()

    monkeypatch.setattr(implement_issue, "review_implementation", fake_review)

    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is True

    assert len(review_kwargs) == 1
    assert review_kwargs[0]["ctx"] is ctx
    assert review_kwargs[0]["repo_dir"] == wt_path


# --- scan_test_integrity_violations tests ---


def test_scan_detects_deleted_test_function():
    diff = "-def test_something():\n-    assert True\n"
    violations = scan_test_integrity_violations(diff, [])
    assert any("Deleted test function" in v for v in violations)


def test_scan_detects_deleted_test_class():
    diff = "-class TestWidget:\n-    def test_create(self):\n"
    violations = scan_test_integrity_violations(diff, [])
    assert any("Deleted test class" in v for v in violations)


def test_scan_detects_removed_assertion():
    diff = "-    assert result == 42\n"
    violations = scan_test_integrity_violations(diff, [])
    assert any("Removed assertion" in v for v in violations)


def test_scan_detects_removed_assertion_no_space():
    diff = "-    assert(result == 42)\n"
    violations = scan_test_integrity_violations(diff, [])
    assert any("Removed assertion" in v for v in violations)


def test_scan_detects_skip_marker():
    diff = "+    @pytest.mark.skip(reason='broken')\n"
    violations = scan_test_integrity_violations(diff, ["pytest.mark.skip", "pytest.mark.xfail"])
    assert any("Added weakening marker" in v for v in violations)


def test_scan_detects_xfail_marker():
    diff = "+    @pytest.mark.xfail\n"
    violations = scan_test_integrity_violations(diff, ["pytest.mark.skip", "pytest.mark.xfail"])
    assert any("Added weakening marker" in v for v in violations)


def test_scan_detects_bare_except():
    diff = "+        except:\n"
    violations = scan_test_integrity_violations(diff, [])
    assert any("Added bare exception handler" in v for v in violations)


def test_scan_detects_except_exception():
    diff = "+        except Exception:\n"
    violations = scan_test_integrity_violations(diff, [])
    assert any("Added bare exception handler" in v for v in violations)


def test_scan_clean_diff_no_violations():
    diff = "+def test_new_feature():\n+    result = compute()\n+    assert result == 42\n"
    violations = scan_test_integrity_violations(diff, ["pytest.mark.skip", "pytest.mark.xfail"])
    assert violations == []


def test_scan_ignores_diff_header_lines():
    diff = "--- a/tests/test_foo.py\n+++ b/tests/test_foo.py\n+    assert True\n"
    violations = scan_test_integrity_violations(diff, [])
    assert violations == []


def test_scan_custom_patterns():
    diff = "+    @unittest.skip('reason')\n"
    violations = scan_test_integrity_violations(diff, ["unittest.skip"])
    assert any("Added weakening marker" in v for v in violations)


def test_scan_multiple_violations():
    diff = (
        "-def test_old():\n-    assert old_result == 1\n+    @pytest.mark.skip\n+        except:\n"
    )
    violations = scan_test_integrity_violations(diff, ["pytest.mark.skip", "pytest.mark.xfail"])
    assert len(violations) == 4


# --- check_test_integrity tests ---


def test_check_test_integrity_disabled_returns_empty(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(test_integrity_guard=False))
    assert check_test_integrity("some-branch") == IntegrityReport()


def test_check_test_integrity_no_test_pattern_returns_empty(monkeypatch):
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(test_integrity_guard=True, test_pattern="")
    )
    assert check_test_integrity("some-branch") == IntegrityReport()


def test_check_test_integrity_no_test_files_changed_returns_empty(monkeypatch):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(test_integrity_guard=True, test_pattern="tests/*.py"),
    )
    _record_subprocess(monkeypatch, stdout="M\0src/foo.py\0")

    assert check_test_integrity("branch") == IntegrityReport()


# --- test_integrity_guard integration in implement_single_issue ---

_INTEGRITY_VIOLATION = IntegrityReport(
    violations=[Finding("tests/test_x.py", "test_old", "test deleted, or renamed and changed")]
)
_INTEGRITY_CHANGE = IntegrityReport(
    changes=[
        Finding("tests/test_x.py", "test_b", "class decorators changed", "@pytest.mark.parametrize")
    ]
)


def test_implement_single_issue_integrity_guard_labels_on_violation(monkeypatch, tmp_path):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(
            test_integrity_guard=True,
            test_pattern="tests/*.py",
            test_integrity_patterns=["pytest.mark.skip"],
        ),
    )
    monkeypatch.chdir(tmp_path)
    gh_calls = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "gh":
            gh_calls.append(cmd)
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-feat"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 99)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )
    monkeypatch.setattr(
        implement_issue,
        "check_test_integrity",
        lambda branch, repo_dir=None: _INTEGRITY_VIOLATION,
    )

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is True

    needs_human_calls = [c for c in gh_calls if "needs-human" in c and "--add-label" in c]
    assert [c[1:4] for c in needs_human_calls] == [["issue", "edit", "42"], ["pr", "edit", "99"]]
    (comment,) = [c for c in gh_calls if c[1:3] == ["pr", "comment"]]
    assert comment[3] == "99"
    assert "`test_old`" in comment[-1]
    assert "test deleted, or renamed and changed" in comment[-1]


def test_implement_single_issue_integrity_guard_no_violation_no_label(monkeypatch, tmp_path):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(test_integrity_guard=True, test_pattern="tests/*.py"),
    )
    monkeypatch.chdir(tmp_path)
    gh_calls = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "gh":
            gh_calls.append(cmd)
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-feat"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 99)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )
    monkeypatch.setattr(
        implement_issue, "check_test_integrity", lambda branch, repo_dir=None: IntegrityReport()
    )

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is True

    needs_human_after_pr = [
        c for c in gh_calls if "needs-human" in c and "--add-label" in c and "issue" in c[1]
    ]
    assert len(needs_human_after_pr) == 0


# --- protected-path check on the real diff ---


def _fake_run_with_diff(diff_stdout: str, gh_calls: list):
    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "gh":
            gh_calls.append(cmd)
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": diff_stdout, "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    return fake_run


def test_find_protected_changes_returns_only_protected_files(monkeypatch):
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(protected_paths=["autoloop.toml", "scripts/"])
    )
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        _fake_run_with_diff("src/app.py\nautoloop.toml\nscripts/verify.sh\n", []),
    )
    assert find_protected_changes("branch") == ["autoloop.toml", "scripts/verify.sh"]


def test_find_protected_changes_empty_when_no_protected_paths(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(protected_paths=[]))
    monkeypatch.setattr(
        implement_issue.subprocess, "run", _fake_run_with_diff("autoloop.toml\n", [])
    )
    assert find_protected_changes("branch") == []


def test_build_protected_changes_comment_lists_files():
    comment = build_protected_changes_comment(["autoloop.toml", "scripts/verify.sh"])
    assert "`autoloop.toml`" in comment
    assert "`scripts/verify.sh`" in comment


def _setup_protected_diff_run(monkeypatch, tmp_path, diff_stdout, gh_calls):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        implement_issue.subprocess, "run", _fake_run_with_diff(diff_stdout, gh_calls)
    )
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-feat"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 99)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )
    monkeypatch.setattr(
        implement_issue, "check_test_integrity", lambda branch, repo_dir=None: IntegrityReport()
    )


def test_implement_single_issue_flags_unannounced_protected_change(monkeypatch, tmp_path):
    """Regression (#519): a protected file in the real diff, not named by the issue, is flagged."""
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(auto_merge=False, protected_paths=["autoloop.toml"])
    )
    gh_calls = []
    _setup_protected_diff_run(
        monkeypatch, tmp_path, "src/app.py\ntests/test_app.py\nautoloop.toml\n", gh_calls
    )
    try_merge_called = []
    monkeypatch.setattr(
        implement_issue,
        "try_auto_merge",
        lambda *a, **kw: try_merge_called.append(1) or ("skipped-disabled", {}),
    )
    issue = {
        "number": 42,
        "title": "Add feature",
        "body": "## Type\nfeature\n\n## Files to Modify\n- src/app.py\n",
        "labels": [],
    }

    assert implement_single_issue(issue) is True

    needs_human = [
        c for c in gh_calls if c[1:3] == ["issue", "edit"] and "needs-human" in c and "42" in c
    ]
    assert len(needs_human) == 1
    pr_comments = [c for c in gh_calls if c[1:3] == ["pr", "comment"] and "99" in c]
    assert len(pr_comments) == 1
    assert "autoloop.toml" in pr_comments[0][pr_comments[0].index("--body") + 1]
    assert try_merge_called == []
    entry = json.loads(_history_path(tmp_path).read_text().strip())
    assert entry["auto_merge"]["decision"] == "skipped-protected"


def test_implement_single_issue_no_protected_change_no_label_or_comment(monkeypatch, tmp_path):
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(auto_merge=False, protected_paths=["autoloop.toml"])
    )
    gh_calls = []
    _setup_protected_diff_run(monkeypatch, tmp_path, "src/app.py\ntests/test_app.py\n", gh_calls)

    assert implement_single_issue(_FAKE_ISSUE) is True

    assert [c for c in gh_calls if "needs-human" in c] == []
    assert [c for c in gh_calls if c[1:3] == ["pr", "comment"]] == []
    entry = json.loads(_history_path(tmp_path).read_text().strip())
    assert entry["auto_merge"]["decision"] == "skipped-disabled"


# --- wait_for_ci tests ---


def test_wait_for_ci_all_pass(monkeypatch):
    """Returns True when all CI checks pass."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="acme-corp/widget"))

    def fake_run(cmd, **kwargs):
        return type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps([{"bucket": "pass"}, {"bucket": "pass"}]),
                "stderr": "",
            },
        )()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    assert wait_for_ci(99, timeout=5, poll_interval=1) is True


def test_wait_for_ci_has_failure(monkeypatch):
    """Returns False when any CI check fails."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="acme-corp/widget"))

    def fake_run(cmd, **kwargs):
        return type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps([{"bucket": "pass"}, {"bucket": "fail"}]),
                "stderr": "",
            },
        )()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    assert wait_for_ci(99, timeout=5, poll_interval=1) is False


def test_wait_for_ci_no_checks(monkeypatch):
    """Returns True when no CI checks are configured."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="acme-corp/widget"))

    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 0, "stdout": "[]", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    assert wait_for_ci(99, timeout=5, poll_interval=1) is True


# --- try_auto_merge tests ---

_SHA = "a1" * 20


def test_try_auto_merge_disabled(monkeypatch):
    """When cfg.auto_merge is False, is_auto_merge_ready is not called."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(auto_merge=False))

    is_ready_called = []
    monkeypatch.setattr(
        "autoloop.eval.is_auto_merge_ready",
        lambda *a, **kw: is_ready_called.append(True) or "Yes",
    )

    decision, gates = try_auto_merge("branch", 99, issue_number=42, reviewed_sha=_SHA)
    assert decision == "skipped-disabled"
    assert gates == {}
    assert len(is_ready_called) == 0


def test_try_auto_merge_unqualified(monkeypatch, tmp_path):
    """When is_auto_merge_ready returns 'No', gh pr merge is not called."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(auto_merge=True))

    monkeypatch.setattr("autoloop.eval.load_run_history", lambda ctx: [])
    monkeypatch.setattr("autoloop.eval.fetch_pr_data", lambda repo: [])
    monkeypatch.setattr("autoloop.eval.enrich_pr_data_with_runs", lambda pd, r: pd)
    monkeypatch.setattr(
        "autoloop.eval.compute_snapshot",
        lambda r, pd, **kw: {
            "first_attempt_rate": 0.5,
            "human_edit_rate": 0.2,
            "merged_pr_count": 5,
            "human_edit_count": 1,
        },
    )
    monkeypatch.setattr("autoloop.eval.is_auto_merge_ready", lambda *a, **kw: "No")

    merge_calls = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 3 and cmd[:3] == ["gh", "pr", "merge"]:
            merge_calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    decision, gates = try_auto_merge(
        "branch",
        99,
        ctx=RepoContext.for_data_dir(tmp_path),
        issue_number=42,
        reviewed_sha=_SHA,
    )
    assert decision == "skipped-unqualified"
    assert gates["success_rate"] == 0.5
    assert len(merge_calls) == 0


def test_try_auto_merge_protected(monkeypatch, tmp_path):
    """When touches_protected_path returns True, gh pr merge is not called."""
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(auto_merge=True, protected_paths=["autoloop/"]),
    )

    monkeypatch.setattr("autoloop.eval.load_run_history", lambda ctx: [])
    monkeypatch.setattr("autoloop.eval.fetch_pr_data", lambda repo: [])
    monkeypatch.setattr("autoloop.eval.enrich_pr_data_with_runs", lambda pd, r: pd)
    monkeypatch.setattr(
        "autoloop.eval.compute_snapshot",
        lambda r, pd, **kw: {
            "first_attempt_rate": 0.95,
            "human_edit_rate": 0.02,
            "merged_pr_count": 15,
            "human_edit_count": 0,
        },
    )
    monkeypatch.setattr("autoloop.eval.is_auto_merge_ready", lambda *a, **kw: "Yes")

    merge_calls = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 3 and cmd[:3] == ["gh", "pr", "merge"]:
            merge_calls.append(cmd)
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type(
                "R",
                (),
                {"returncode": 0, "stdout": "autoloop/config.py\n", "stderr": ""},
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    decision, gates = try_auto_merge(
        "branch",
        99,
        ctx=RepoContext.for_data_dir(tmp_path),
        issue_number=42,
        reviewed_sha=_SHA,
    )
    assert decision == "skipped-protected"
    assert len(merge_calls) == 0


def test_try_auto_merge_merged(monkeypatch, tmp_path):
    """When all gates pass and CI passes, gh pr merge --squash is called."""
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(auto_merge=True, protected_paths=["autoloop/"], repo="acme-corp/widget"),
    )

    monkeypatch.setattr("autoloop.eval.load_run_history", lambda ctx: [])
    monkeypatch.setattr("autoloop.eval.fetch_pr_data", lambda repo: [])
    monkeypatch.setattr("autoloop.eval.enrich_pr_data_with_runs", lambda pd, r: pd)
    monkeypatch.setattr(
        "autoloop.eval.compute_snapshot",
        lambda r, pd, **kw: {
            "first_attempt_rate": 0.95,
            "human_edit_rate": 0.02,
            "merged_pr_count": 15,
            "human_edit_count": 0,
        },
    )
    monkeypatch.setattr("autoloop.eval.is_auto_merge_ready", lambda *a, **kw: "Yes")

    merge_calls = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 3 and cmd[:3] == ["gh", "pr", "merge"]:
            merge_calls.append(cmd)
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type(
                "R",
                (),
                {"returncode": 0, "stdout": "src/app.py\ntests/test_app.py\n", "stderr": ""},
            )()
        if cmd[:3] in (["gh", "issue", "view"], ["gh", "pr", "view"]):
            return type("R", (), {"returncode": 0, "stdout": '{"labels": []}', "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["gh", "pr", "checks"]:
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": json.dumps([{"bucket": "pass"}]),
                    "stderr": "",
                },
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    decision, gates = try_auto_merge(
        "branch",
        99,
        ctx=RepoContext.for_data_dir(tmp_path),
        issue_number=42,
        reviewed_sha=_SHA,
    )
    assert decision == "merged"
    assert gates["success_rate"] == 0.95
    assert len(merge_calls) == 1
    assert "--squash" in merge_calls[0]
    assert "--repo" in merge_calls[0]


def test_try_auto_merge_no_pr_number(monkeypatch):
    """When pr_number is None, returns skipped-disabled."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(auto_merge=True))

    decision, gates = try_auto_merge("branch", None, issue_number=42, reviewed_sha=_SHA)
    assert decision == "skipped-disabled"
    assert gates == {}


def test_try_auto_merge_ci_failed(monkeypatch, tmp_path):
    """When CI fails, gh pr merge is not called and decision is skipped-ci-failed."""
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(auto_merge=True, protected_paths=[], repo="acme-corp/widget"),
    )

    monkeypatch.setattr("autoloop.eval.load_run_history", lambda ctx: [])
    monkeypatch.setattr("autoloop.eval.fetch_pr_data", lambda repo: [])
    monkeypatch.setattr("autoloop.eval.enrich_pr_data_with_runs", lambda pd, r: pd)
    monkeypatch.setattr(
        "autoloop.eval.compute_snapshot",
        lambda r, pd, **kw: {
            "first_attempt_rate": 0.95,
            "human_edit_rate": 0.02,
            "merged_pr_count": 15,
            "human_edit_count": 0,
        },
    )
    monkeypatch.setattr("autoloop.eval.is_auto_merge_ready", lambda *a, **kw: "Yes")

    merge_calls = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 3 and cmd[:3] == ["gh", "pr", "merge"]:
            merge_calls.append(cmd)
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "src/app.py\n", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["gh", "pr", "checks"]:
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": json.dumps([{"bucket": "fail"}]),
                    "stderr": "",
                },
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    decision, gates = try_auto_merge(
        "branch",
        99,
        ctx=RepoContext.for_data_dir(tmp_path),
        issue_number=42,
        reviewed_sha=_SHA,
    )
    assert decision == "skipped-ci-failed"
    assert gates["success_rate"] == 0.95
    assert len(merge_calls) == 0


def test_try_auto_merge_merge_failed(monkeypatch, tmp_path):
    """When gh pr merge fails, decision is skipped-merge-failed."""
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(auto_merge=True, protected_paths=[], repo="acme-corp/widget"),
    )

    monkeypatch.setattr("autoloop.eval.load_run_history", lambda ctx: [])
    monkeypatch.setattr("autoloop.eval.fetch_pr_data", lambda repo: [])
    monkeypatch.setattr("autoloop.eval.enrich_pr_data_with_runs", lambda pd, r: pd)
    monkeypatch.setattr(
        "autoloop.eval.compute_snapshot",
        lambda r, pd, **kw: {
            "first_attempt_rate": 0.95,
            "human_edit_rate": 0.02,
            "merged_pr_count": 15,
            "human_edit_count": 0,
        },
    )
    monkeypatch.setattr("autoloop.eval.is_auto_merge_ready", lambda *a, **kw: "Yes")

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 3 and cmd[:3] == ["gh", "pr", "merge"]:
            return type("R", (), {"returncode": 1, "stdout": "", "stderr": "error"})()
        if cmd[:3] in (["gh", "issue", "view"], ["gh", "pr", "view"]):
            return type("R", (), {"returncode": 0, "stdout": '{"labels": []}', "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "src/app.py\n", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["gh", "pr", "checks"]:
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": json.dumps([{"bucket": "pass"}]),
                    "stderr": "",
                },
            )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    decision, gates = try_auto_merge(
        "branch",
        99,
        ctx=RepoContext.for_data_dir(tmp_path),
        issue_number=42,
        reviewed_sha=_SHA,
    )
    assert decision == "skipped-merge-failed"
    assert gates["success_rate"] == 0.95


def _write_run_history(data_dir: Path, rows: list[dict]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "run_history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_try_auto_merge_gates_from_ctx_history_implementations_only(monkeypatch, tmp_path):
    """Regression (#406): with auto_merge on, try_auto_merge loads run history via ctx and
    computes gate metrics from implementation rows only (triage rows ignored)."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(auto_merge=True, repo="acme/widget"))
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    _write_run_history(
        ctx.data_dir,
        [
            {"type": "implement", "issue": 1, "success": True, "attempts": 1},
            {"type": "implement", "issue": 2, "success": True, "attempts": 2},
            {"type": "triage", "issue": 3, "success": True, "attempts": 1},
            {"type": "triage", "issue": 4, "success": True, "attempts": 1},
            {"type": "triage", "issue": 0, "success": True, "attempts": 1},
        ],
    )
    monkeypatch.setattr(
        "autoloop.eval.fetch_pr_data",
        lambda repo: [
            {"issue": 1, "merged": True, "human_edited": False, "changed_files": ["src/a.py"]},
            {"issue": 2, "merged": True, "human_edited": True, "changed_files": ["src/b.py"]},
        ],
    )
    ready_args = []
    monkeypatch.setattr(
        "autoloop.eval.is_auto_merge_ready",
        lambda *a, **kw: ready_args.append(a) or "No",
    )

    decision, gates = try_auto_merge("branch", 99, ctx=ctx, issue_number=42, reviewed_sha=_SHA)

    assert decision == "skipped-unqualified"
    # 1 of 2 implementations succeeded first try; counting the triage rows would inflate it.
    assert gates == {"success_rate": 0.5, "edit_rate": 0.5, "merged_clean_count": 1}
    assert ready_args == [(0.5, 0.5, 1)]


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(["api/", "worker/"], ["api/", "worker/"]), ([], None)],
)
def test_try_auto_merge_passes_module_prefixes(monkeypatch, tmp_path, configured, expected):
    """try_auto_merge passes configured module_prefixes, or None to auto-detect when empty."""
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(auto_merge=True, module_prefixes=configured)
    )
    monkeypatch.setattr("autoloop.eval.load_run_history", lambda ctx: [])
    monkeypatch.setattr("autoloop.eval.fetch_pr_data", lambda repo: [])
    monkeypatch.setattr("autoloop.eval.enrich_pr_data_with_runs", lambda pd, r: pd)
    seen = []
    monkeypatch.setattr(
        "autoloop.eval.compute_snapshot",
        lambda r, pd, **kw: seen.append(kw.get("module_prefixes")) or {},
    )
    monkeypatch.setattr("autoloop.eval.is_auto_merge_ready", lambda *a, **kw: "No")

    try_auto_merge(
        "branch",
        99,
        ctx=RepoContext.for_data_dir(tmp_path),
        issue_number=42,
        reviewed_sha=_SHA,
    )

    assert seen == [expected]


def test_try_auto_merge_resolves_ctx_from_repo_dir(monkeypatch, tmp_path):
    """When ctx is omitted, try_auto_merge builds a RepoContext from repo_dir."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(auto_merge=True, repo="acme/widget"))
    _write_run_history(
        RepoContext(tmp_path).data_dir,
        [{"type": "implement", "issue": 7, "success": True, "attempts": 1}],
    )
    monkeypatch.setattr("autoloop.eval.fetch_pr_data", lambda repo: [])
    monkeypatch.setattr("autoloop.eval.is_auto_merge_ready", lambda *a, **kw: "No")

    decision, gates = try_auto_merge("branch", 99, tmp_path, issue_number=42, reviewed_sha=_SHA)

    assert decision == "skipped-unqualified"
    assert gates["success_rate"] == 1.0


def test_wait_for_ci_pending_until_timeout(monkeypatch):
    """When checks stay pending until timeout, returns False."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="acme-corp/widget"))

    call_count = []

    def fake_run(cmd, **kwargs):
        call_count.append(1)
        return type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps([{"bucket": "pending"}]),
                "stderr": "",
            },
        )()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(implement_issue.time, "sleep", lambda s: None)

    start = 0.0
    times = iter([start, start, start + 1, start + 2, start + 3, start + 100])
    monkeypatch.setattr(implement_issue.time, "time", lambda: next(times))

    assert wait_for_ci(99, timeout=5, poll_interval=1) is False
    assert len(call_count) >= 1


# --- Auto-merge integration in implement_single_issue ---


def _auto_merge_integration_setup(monkeypatch, tmp_path, auto_merge_decision, auto_merge_gates):
    """Common setup for auto-merge integration tests."""
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-add-feature"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 99)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )
    monkeypatch.setattr(
        implement_issue,
        "try_auto_merge",
        lambda branch, pr_number, repo_dir=None, ctx=None, **kw: (
            auto_merge_decision,
            auto_merge_gates,
        ),
    )


def test_implement_single_issue_auto_merge_disabled_logged(monkeypatch, tmp_path):
    """When auto_merge is False, 'skipped-disabled' is recorded in run_history."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(auto_merge=False))
    _auto_merge_integration_setup(monkeypatch, tmp_path, "skipped-disabled", {})

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is True

    log_path = _history_path(tmp_path)
    entry = json.loads(log_path.read_text().strip())
    assert entry["auto_merge"]["decision"] == "skipped-disabled"


def test_implement_single_issue_auto_merge_unqualified_logged(monkeypatch, tmp_path):
    """When is_auto_merge_ready returns 'No', 'skipped-unqualified' is in run_history."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(auto_merge=True))
    gates = {"success_rate": 0.5, "edit_rate": 0.2, "merged_clean_count": 4}
    _auto_merge_integration_setup(monkeypatch, tmp_path, "skipped-unqualified", gates)

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is True

    log_path = _history_path(tmp_path)
    entry = json.loads(log_path.read_text().strip())
    assert entry["auto_merge"]["decision"] == "skipped-unqualified"
    assert entry["auto_merge"]["gates"]["success_rate"] == 0.5


def test_implement_single_issue_auto_merge_protected_logged(monkeypatch, tmp_path):
    """When touches_protected_path is True, 'skipped-protected' is in run_history."""
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(auto_merge=True, protected_paths=["autoloop/"]),
    )
    gates = {"success_rate": 0.95, "edit_rate": 0.02, "merged_clean_count": 15}
    _auto_merge_integration_setup(monkeypatch, tmp_path, "skipped-protected", gates)

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is True

    log_path = _history_path(tmp_path)
    entry = json.loads(log_path.read_text().strip())
    assert entry["auto_merge"]["decision"] == "skipped-protected"


def test_implement_single_issue_passes_ctx_to_try_auto_merge(monkeypatch, tmp_path):
    """Regression (#406): implement_single_issue threads its RepoContext into try_auto_merge."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(auto_merge=True))
    _auto_merge_integration_setup(monkeypatch, tmp_path, "skipped-unqualified", {})
    seen_ctx = []
    monkeypatch.setattr(
        implement_issue,
        "try_auto_merge",
        lambda branch, pr_number, repo_dir=None, ctx=None, **kw: (
            seen_ctx.append(ctx) or ("skipped-unqualified", {})
        ),
    )
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)

    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is True
    assert seen_ctx == [ctx]


def test_implement_single_issue_auto_merge_merged_logged(monkeypatch, tmp_path):
    """When all gates pass and CI passes, 'merged' is in run_history."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(auto_merge=True))
    gates = {"success_rate": 0.95, "edit_rate": 0.02, "merged_clean_count": 15}
    _auto_merge_integration_setup(monkeypatch, tmp_path, "merged", gates)

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is True

    log_path = _history_path(tmp_path)
    entry = json.loads(log_path.read_text().strip())
    assert entry["auto_merge"]["decision"] == "merged"
    assert entry["auto_merge"]["gates"]["merged_clean_count"] == 15


def test_implement_single_issue_auto_merge_skipped_integrity(monkeypatch, tmp_path):
    """When integrity violations exist, try_auto_merge is NOT called."""
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(auto_merge=True, test_integrity_guard=True, test_pattern="tests/*.py"),
    )
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-feat"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 99)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )
    monkeypatch.setattr(
        implement_issue,
        "check_test_integrity",
        lambda branch, repo_dir=None: _INTEGRITY_VIOLATION,
    )

    try_merge_called = []
    original_try_auto_merge = try_auto_merge
    monkeypatch.setattr(
        implement_issue,
        "try_auto_merge",
        lambda *a, **kw: try_merge_called.append(True) or original_try_auto_merge(*a, **kw),
    )

    result = implement_single_issue(_FAKE_ISSUE)
    assert result is True
    assert len(try_merge_called) == 0

    log_path = _history_path(tmp_path)
    entry = json.loads(log_path.read_text().strip())
    assert entry["auto_merge"]["decision"] == "skipped-integrity"


def test_implement_single_issue_integrity_changes_only_inform(monkeypatch, tmp_path, capsys):
    """Changes are posted on the PR, but add no label and don't stop auto-merge (#681)."""
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(auto_merge=True, test_integrity_guard=True, test_pattern="tests/*.py"),
    )
    monkeypatch.chdir(tmp_path)
    gh_calls = []

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "gh":
            gh_calls.append(cmd)
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-feat"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 99)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )
    monkeypatch.setattr(
        implement_issue,
        "check_test_integrity",
        lambda branch, repo_dir=None: _INTEGRITY_CHANGE,
    )

    merged = []
    monkeypatch.setattr(
        implement_issue,
        "try_auto_merge",
        lambda *a, **kw: merged.append(a) or ("merged", {}),
    )

    assert implement_single_issue(_FAKE_ISSUE) is True

    assert len(merged) == 1
    entry = json.loads(_history_path(tmp_path).read_text().strip())
    assert entry["auto_merge"]["decision"] == "merged"
    assert not [c for c in gh_calls if "needs-human" in c]
    (comment,) = [c for c in gh_calls if c[1:3] == ["pr", "comment"]]
    assert "`test_b`" in comment[-1]
    assert "`@pytest.mark.parametrize`" in comment[-1]
    assert "Test guard, changed: tests/test_x.py: test_b" in capsys.readouterr().out


# --- auto-merge needs a passing review and no blocking label (#633) ---


class _FakeMergeRepo:
    """subprocess.run stand-in with label, PR head and review state for auto-merge runs.

    reviews: exit codes of successive `autoloop review-pr` calls. Like the real command, a
    failing review labels the PR needs-human and a passing one removes that label.
    """

    def __init__(self, reviews=(), issue_labels=(), pr_labels=()):
        self.reviews = list(reviews)
        self.labels = {"issue": set(issue_labels), "pr": set(pr_labels)}
        self.head = _SHA
        self.calls = []
        self.on_ci = lambda: None
        self.on_review = lambda: None
        self.label_reply = None  # (returncode, stdout) override for label reads

    def run(self, cmd, **kwargs):
        self.calls.append(cmd)
        code, out = self._reply(cmd)
        return type("R", (), {"returncode": code, "stdout": out, "stderr": ""})()

    def _reply(self, cmd):
        if cmd[:2] == ["autoloop", "review-pr"]:
            code = self.reviews.pop(0)
            if code:
                self.labels["pr"].add("needs-human")
            else:
                self.labels["pr"].discard("needs-human")
            self.on_review()
            return code, ""
        if cmd[:2] == ["autoloop", "fix-pr"]:
            self.head = f"{int(self.head, 16) + 1:040x}"
        elif cmd[:2] == ["git", "rev-parse"]:
            return 0, f"{self.head}\n"
        elif cmd[:3] == ["git", "diff", "--name-only"]:
            return 0, "src/fox/jump.py\n"
        elif cmd[:3] == ["gh", "pr", "checks"]:
            self.on_ci()
            return 0, json.dumps([{"bucket": "pass"}])
        elif cmd[0] == "gh" and cmd[2] == "edit" and "--add-label" in cmd:
            self.labels[cmd[1]].add(cmd[cmd.index("--add-label") + 1])
        elif cmd[0] == "gh" and cmd[2] == "view" and "headRefOid" in cmd:
            return 0, json.dumps({"headRefOid": self.head})
        elif cmd[0] == "gh" and cmd[2] == "view" and "labels" in cmd:
            if self.label_reply is not None:
                return self.label_reply
            return 0, json.dumps({"labels": [{"name": n} for n in sorted(self.labels[cmd[1]])]})
        return 0, ""

    @property
    def merges(self):
        return [c for c in self.calls if c[:3] == ["gh", "pr", "merge"]]


def _run_with_auto_merge(monkeypatch, tmp_path, repo, *, approved, **cfg_overrides):
    """Run implement_single_issue with the real try_auto_merge and qualifying metrics.

    Returns the auto-merge decision recorded in the run log.
    """
    overrides = {"auto_merge": True, "max_retries": 1, "max_pr_review_rounds": 2}
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(**(overrides | cfg_overrides)))
    monkeypatch.chdir(tmp_path)
    _patch_single_issue(monkeypatch, lambda *a, **kw: None, [], approved=approved)
    monkeypatch.setattr(implement_issue.subprocess, "run", repo.run)
    monkeypatch.setattr(implement_issue, "try_auto_merge", try_auto_merge)
    monkeypatch.setattr("autoloop.eval.fetch_pr_data", lambda repo: [])
    monkeypatch.setattr(
        "autoloop.eval.compute_snapshot",
        lambda r, pd, **kw: {
            "first_attempt_rate": 0.95,
            "human_edit_rate": 0.0,
            "merged_pr_count": 15,
        },
    )
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)

    assert implement_single_issue(_FAKE_ISSUE, auto_fix=True, ctx=ctx) is True

    return json.loads((ctx.data_dir / "run_history.jsonl").read_text())["auto_merge"]["decision"]


def test_auto_merge_skipped_when_review_never_passes(monkeypatch, tmp_path):
    """Regression (#633): a PR that failed every review is not merged."""
    repo = _FakeMergeRepo(reviews=[1, 1, 1])

    decision = _run_with_auto_merge(monkeypatch, tmp_path, repo, approved=False)

    assert decision == "skipped-review"
    assert repo.merges == []
    assert repo.reviews == []
    assert "needs-human" in repo.labels["pr"]


@pytest.mark.parametrize("where", ["issue", "pr"])
@pytest.mark.parametrize(
    ("label", "block_labels"),
    [
        ("needs-human", []),
        ("needs-human", ["needs-owner-review"]),
        ("needs-owner-review", ["needs-owner-review"]),
        ("Needs-Owner-Review", ["needs-owner-review"]),
    ],
)
def test_auto_merge_skipped_on_blocking_label(monkeypatch, tmp_path, where, label, block_labels):
    """Regression (#633): a blocking label on the issue or the PR stops the merge."""
    repo = _FakeMergeRepo(**{f"{where}_labels": ["in-review", label]})

    decision = _run_with_auto_merge(
        monkeypatch, tmp_path, repo, approved=True, auto_merge_block_labels=block_labels
    )

    assert decision == "skipped-label"
    assert repo.merges == []


def test_auto_merge_ignores_labels_that_do_not_block(monkeypatch, tmp_path):
    repo = _FakeMergeRepo(issue_labels=["in-review"], pr_labels=["needs-owner-review"])

    assert _run_with_auto_merge(monkeypatch, tmp_path, repo, approved=True) == "merged"
    assert len(repo.merges) == 1


def test_auto_merge_after_review_passes_on_second_round(monkeypatch, tmp_path):
    """A review that fails and then passes after a fix merges the fixed commit."""
    repo = _FakeMergeRepo(reviews=[1, 0])

    decision = _run_with_auto_merge(monkeypatch, tmp_path, repo, approved=False)

    assert decision == "merged"
    assert repo.head != _SHA
    (merge,) = repo.merges
    assert merge[merge.index("--match-head-commit") + 1] == repo.head


@pytest.mark.parametrize("where", ["issue", "pr"])
def test_auto_merge_label_added_during_ci_blocks(monkeypatch, tmp_path, where):
    """Labels are read after wait_for_ci, so one added while it waits still counts."""
    repo = _FakeMergeRepo()
    repo.on_ci = lambda: repo.labels[where].add("needs-human")

    decision = _run_with_auto_merge(monkeypatch, tmp_path, repo, approved=True)

    assert decision == "skipped-label"
    assert repo.merges == []


@pytest.mark.parametrize(
    "reply", [(1, ""), (1, '{"labels": []}'), (0, ""), (0, "not json"), (0, "{}"), (0, "[]")]
)
def test_auto_merge_skipped_when_labels_unreadable(monkeypatch, tmp_path, reply):
    repo = _FakeMergeRepo()
    repo.label_reply = reply

    decision = _run_with_auto_merge(monkeypatch, tmp_path, repo, approved=True)

    assert decision == "skipped-label"
    assert repo.merges == []


def test_auto_merge_pins_commit_reviewed_in_build(monkeypatch, tmp_path):
    """A commit that lands after the in-build review is not the one passed to gh pr merge."""
    repo = _FakeMergeRepo()
    repo.on_ci = lambda: setattr(repo, "head", "b2" * 20)

    _run_with_auto_merge(monkeypatch, tmp_path, repo, approved=True)

    (merge,) = repo.merges
    assert merge[merge.index("--match-head-commit") + 1] == _SHA


def test_auto_merge_pins_head_from_before_review_pr(monkeypatch, tmp_path):
    """A commit pushed while review-pr runs does not count as reviewed."""
    repo = _FakeMergeRepo(reviews=[0])
    repo.on_review = lambda: setattr(repo, "head", "b2" * 20)

    _run_with_auto_merge(monkeypatch, tmp_path, repo, approved=False)

    (merge,) = repo.merges
    assert merge[merge.index("--match-head-commit") + 1] == _SHA


def test_try_auto_merge_unknown_reviewed_commit(monkeypatch):
    """Without a reviewed commit there is nothing to pin the merge to, so it is skipped."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(auto_merge=True))
    repo = _FakeMergeRepo()
    monkeypatch.setattr(implement_issue.subprocess, "run", repo.run)

    decision, gates = try_auto_merge("branch", 99, issue_number=42, reviewed_sha=None)

    assert (decision, gates) == ("skipped-review", {})
    assert repo.calls == []


@pytest.mark.parametrize(
    ("reviews", "labels", "expected"),
    [
        ([0], [], (True, _SHA)),
        ([1, 1, 1], [], (False, None)),
        ([], ["needs-human"], (False, None)),
    ],
)
def test_auto_fix_loop_returns_last_review_result(monkeypatch, reviews, labels, expected):
    monkeypatch.setattr(implement_issue.subprocess, "run", _FakeMergeRepo(reviews=reviews).run)
    issue = {"number": 42, "labels": [{"name": n} for n in labels]}

    assert run_auto_fix_loop(99, issue, _test_cfg(max_pr_review_rounds=2)) == expected


def test_auto_fix_loop_no_change_returns_not_passed(monkeypatch):
    fake_run, _ = _auto_fix_fake_run([(1, _review_json([_FOX]))], fix_commits=False)
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    result = run_auto_fix_loop(99, {"number": 42, "labels": []}, _test_cfg())

    assert result == (False, None)


def test_get_commit_sha(tmp_path):
    def git(*args):
        cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
        return subprocess.run(cmd, cwd=tmp_path, check=True, capture_output=True, text=True).stdout

    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "first")

    assert implement_issue._get_commit_sha("main", tmp_path) == git("rev-parse", "HEAD").strip()
    assert implement_issue._get_commit_sha("no-such-branch", tmp_path) is None


# --- log_run auto_merge field ---


def test_log_run_includes_auto_merge_field(repo_ctx):
    """auto_merge dict is written to the run_history entry."""
    log_path = repo_ctx.data_dir / "run_history.jsonl"
    log_run(
        42,
        True,
        1,
        60.0,
        1.50,
        ctx=repo_ctx,
        model="model-a",
        auto_merge={"decision": "merged", "gates": {"success_rate": 0.95}},
    )

    entry = json.loads(log_path.read_text().strip())
    assert entry["auto_merge"]["decision"] == "merged"
    assert entry["auto_merge"]["gates"]["success_rate"] == 0.95


def test_log_run_omits_auto_merge_when_none(repo_ctx):
    """auto_merge field is absent when not provided."""
    log_path = repo_ctx.data_dir / "run_history.jsonl"
    log_run(42, True, 1, 60.0, 1.50, ctx=repo_ctx, model="model-a")

    entry = json.loads(log_path.read_text().strip())
    assert "auto_merge" not in entry


# --- RepoContext threading tests ---


def _make_ctx(tmp_path):
    """Create a RepoContext rooted at tmp_path for tests."""
    return RepoContext(tmp_path)


def test_implement_single_issue_uses_ctx_repo_dir(monkeypatch, tmp_path):
    """implement_single_issue threads ctx.repo_dir through file operations."""
    ctx = _make_ctx(tmp_path)
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())

    captured_cwds = []

    def fake_run(cmd, **kwargs):
        if "cwd" in kwargs and kwargs["cwd"] is not None:
            captured_cwds.append(kwargs["cwd"])
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-feat"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: None)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue, "review_implementation", lambda *a, **kw: (True, "", _free_review())
    )

    result = implement_single_issue(_FAKE_ISSUE, ctx=ctx)
    assert result is True
    for cwd in captured_cwds:
        assert Path(cwd) == ctx.repo_dir, (
            f"subprocess cwd {cwd} does not match ctx.repo_dir {ctx.repo_dir}"
        )


def test_main_with_explicit_ctx_uses_repo_dir(monkeypatch, tmp_path, capsys):
    """main() uses the provided RepoContext instead of constructing one."""
    ctx = _make_ctx(tmp_path)
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())

    captured_dirs = []

    def fake_detect(project_dir):
        captured_dirs.append(project_dir)
        return False

    monkeypatch.setattr(implement_issue, "detect_active_claude_session", fake_detect)
    monkeypatch.setattr(implement_issue, "get_top_ready_issue", lambda exclude=frozenset(): None)
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    implement_issue.main(ctx=ctx)
    out = capsys.readouterr().out

    assert len(captured_dirs) == 1
    assert captured_dirs[0] == str(ctx.repo_dir)
    assert "No more ready issues." in out


def test_acquire_lock_uses_repo_dir(tmp_path):
    """acquire_lock creates the lockfile at repo_dir, not cwd."""
    assert acquire_lock(tmp_path) is True
    lock_path = tmp_path / ".autoloop.lock"
    assert lock_path.exists()


def test_release_lock_uses_repo_dir(tmp_path):
    """release_lock removes the lockfile from repo_dir, not cwd."""
    lock_path = tmp_path / ".autoloop.lock"
    lock_path.write_text(str(os.getpid()))
    release_lock(tmp_path)
    assert not lock_path.exists()


def test_log_run_appends_one_line_to_ctx_data_dir(repo_ctx):
    """Regression (#438): log_run writes to ctx.data_dir, never repo_dir/autoloop."""
    log_path = repo_ctx.data_dir / "run_history.jsonl"
    log_run(41, True, 1, 30.0, 0.50, ctx=repo_ctx, model="model-a")
    before = log_path.read_text().splitlines()

    log_run(42, True, 1, 60.0, 1.50, ctx=repo_ctx, model="model-a")

    lines = log_path.read_text().splitlines()
    assert len(lines) == len(before) + 1
    assert json.loads(lines[-1])["issue"] == 42
    assert not (repo_ctx.repo_dir / "autoloop").exists()


def test_legacy_run_history_path_only_in_init_and_config():
    """Regression (#438): only init.py (gitignore) and config.py (migration) name the legacy path."""
    src = Path(implement_issue.__file__).parent
    needles = ('"autoloop" / "run_history.jsonl"', "autoloop/run_history.jsonl")
    hits = {
        path.name
        for path in src.rglob("*.py")
        if any(needle in path.read_text() for needle in needles)
    }
    assert hits <= {"init.py", "config.py"}, f"legacy run_history path referenced in {hits}"


def test_log_run_requires_ctx_and_rejects_repo_dir(repo_ctx):
    """Regression (#438): no cwd fallback and no repo_dir parameter."""
    with pytest.raises(TypeError):
        log_run(42, True, 1, 60.0, 1.50, model="model-a")
    with pytest.raises(TypeError):
        log_run(42, True, 1, 60.0, 1.50, model="model-a", repo_dir=repo_ctx.repo_dir)
    with pytest.raises(TypeError):
        log_run(42, True, 1, 60.0, 1.50, ctx=repo_ctx, model="model-a", repo_dir=repo_ctx.repo_dir)
    assert not (repo_ctx.data_dir / "run_history.jsonl").exists()
    assert not (repo_ctx.repo_dir / "autoloop").exists()


def test_create_branch_uses_repo_dir(monkeypatch, tmp_path):
    """create_branch passes repo_dir as cwd to git commands."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    captured_cwds = []

    def fake_run(cmd, **kwargs):
        if "cwd" in kwargs:
            captured_cwds.append(kwargs["cwd"])
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    create_branch({"number": 1, "title": "Test"}, repo_dir=tmp_path)

    assert all(cwd == tmp_path for cwd in captured_cwds)


def test_verify_implementation_uses_repo_dir(monkeypatch, tmp_path):
    """verify_implementation uses the provided repo_dir for all subprocesses."""
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(verify_cmd="echo ok", test_timeout=30, lint_command=""),
    )
    captured_cwds = []

    def fake_run(cmd_or_str, **kwargs):
        if "cwd" in kwargs:
            captured_cwds.append(kwargs["cwd"])
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd_or_str, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd_or_str, list) and cmd_or_str[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    valid, _ = implement_issue.verify_implementation("branch", repo_dir=tmp_path)

    assert valid is True
    assert all(cwd == tmp_path for cwd in captured_cwds)


# --- Worktree lifecycle helper tests ---


def test_ensure_worktree_creates_worktree(monkeypatch, tmp_path):
    """ensure_worktree calls git worktree add when path doesn't exist."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["cwd"] = kwargs.get("cwd")
        (ctx.worktree_dir / "autoloop/42-add-feature").mkdir(parents=True, exist_ok=True)
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = ensure_worktree(ctx, "autoloop/42-add-feature")

    assert result == ctx.worktree_dir / "autoloop/42-add-feature"
    assert captured["cmd"][0:3] == ["git", "worktree", "add"]
    assert str(ctx.worktree_dir / "autoloop/42-add-feature") in captured["cmd"]
    assert captured["cwd"] == ctx.repo_dir


def test_ensure_worktree_skips_when_exists(monkeypatch, tmp_path):
    """ensure_worktree skips git worktree add when path already exists."""
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    wt_path = ctx.worktree_dir / "autoloop/42-add-feature"
    wt_path.mkdir(parents=True)

    called = [False]

    def fake_run(cmd, **kwargs):
        called[0] = True
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = ensure_worktree(ctx, "autoloop/42-add-feature")

    assert result == wt_path
    assert called[0] is False


def test_ensure_worktree_path_under_worktree_dir(tmp_path):
    """ensure_worktree returns a path under ctx.worktree_dir, not under cwd."""
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    wt_path = ctx.worktree_dir / "autoloop/42-test"
    wt_path.mkdir(parents=True)

    result = ensure_worktree(ctx, "autoloop/42-test")
    assert str(result).startswith(str(ctx.worktree_dir))


def test_reset_worktree_branch_runs_checkout(monkeypatch, tmp_path):
    """reset_worktree_branch cleans up, then runs git checkout -B, all in the worktree."""
    monkeypatch.setattr(implement_issue, "unsaved_work", lambda *args: [])
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("cwd")))
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    reset_worktree_branch(tmp_path, "autoloop/42-add-feature")

    assert [cmd for cmd, _ in calls] == [
        ["git", "reset", "--hard"],
        ["git", "clean", "-fd"],
        ["git", "checkout", "-B", "autoloop/42-add-feature", "origin/main"],
    ]
    assert all(cwd == tmp_path for _, cwd in calls)


def test_resolve_working_dir_off_returns_cwd(monkeypatch, tmp_path):
    """resolve_working_dir returns cwd when isolation is 'off'."""
    monkeypatch.chdir(tmp_path)
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    result = resolve_working_dir("off", ctx, "autoloop/42-test")

    assert result == Path.cwd()


def test_resolve_working_dir_worktree_returns_worktree_path(monkeypatch, tmp_path):
    """resolve_working_dir creates/reuses worktree when isolation is 'worktree'."""
    monkeypatch.setattr(implement_issue, "unsaved_work", lambda *args: [])
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        wt_path = ctx.worktree_dir / "autoloop/42-test"
        wt_path.mkdir(parents=True, exist_ok=True)
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = resolve_working_dir("worktree", ctx, "autoloop/42-test")

    assert result == ctx.worktree_dir / "autoloop/42-test"
    assert any(c[0:3] == ["git", "worktree", "add"] for c in calls)
    assert any("checkout" in c[1] for c in calls if len(c) > 1)


def test_resolve_working_dir_worktree_does_not_create_under_cwd(monkeypatch, tmp_path):
    """The worktree path should never be under cwd."""
    monkeypatch.setattr(implement_issue, "unsaved_work", lambda *args: [])
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    data_dir = tmp_path / "data"
    cwd = tmp_path / "project"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    ctx = RepoContext.for_data_dir(data_dir, repo_dir=cwd)

    def fake_run(cmd, **kwargs):
        wt_path = ctx.worktree_dir / "autoloop/42-test"
        wt_path.mkdir(parents=True, exist_ok=True)
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    result = resolve_working_dir("worktree", ctx, "autoloop/42-test")

    assert not str(result).startswith(str(cwd))


def test_resolve_working_dir_dry_run_creates_nothing(monkeypatch, tmp_path):
    """dry_run returns the worktree path without running git or creating directories."""
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    calls = []
    monkeypatch.setattr(implement_issue.subprocess, "run", lambda cmd, **kw: calls.append(cmd))

    result = resolve_working_dir("worktree", ctx, "autoloop/42-test", dry_run=True)

    assert result == ctx.worktree_dir / "autoloop/42-test"
    assert calls == []
    assert not ctx.worktree_dir.exists()


def test_create_worktree_branch_resolves_worktree(monkeypatch, tmp_path):
    """create_worktree_branch resolves a worktree and never switches the main checkout."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(implement_isolation="worktree"))
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("cwd")))
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    resolved = []

    def fake_resolve(isolation, ctx_arg, branch, dry_run=False, start=""):
        resolved.append((isolation, ctx_arg, branch))
        return ctx_arg.worktree_dir / branch

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(implement_issue, "resolve_working_dir", fake_resolve)

    branch, wt_path = create_worktree_branch({"number": 42, "title": "Add feature"}, ctx)

    assert branch == "autoloop/42-add-feature"
    assert wt_path == ctx.worktree_dir / branch
    assert resolved == [("worktree", ctx, branch)]
    assert not any(cmd[:2] == ["git", "checkout"] for cmd, _ in calls)


def test_cleanup_worktree_branch_removes_worktree_then_branch(monkeypatch, tmp_path):
    """cleanup_worktree_branch removes the worktree before deleting a branch without commits."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    wt_path = ctx.worktree_dir / "autoloop/42-test"
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("cwd")))
        stdout = "0\n" if cmd[:2] == ["git", "rev-list"] else ""
        return type("R", (), {"returncode": 0, "stdout": stdout})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    assert cleanup_worktree_branch(ctx, wt_path, "autoloop/42-test") is None

    cmds = [cmd for cmd, _ in calls if cmd[:2] != ["git", "rev-list"]]
    assert cmds[0] == ["git", "worktree", "remove", "--force", str(wt_path)]
    assert cmds[1] == ["git", "branch", "-D", "autoloop/42-test"]
    assert cmds[2] == ["git", "push", "origin", "--delete", "autoloop/42-test"]
    assert not any(cmd[:2] == ["git", "checkout"] for cmd in cmds)
    assert all(cwd == ctx.repo_dir for _, cwd in calls)


def _patch_single_issue_steps(monkeypatch, ctx, wt_path, received, *, verify_ok=True):
    """Stub implement_single_issue's steps, recording the repo_dir/cwd each one receives."""
    monkeypatch.setattr(implement_issue, "design_gate", lambda issue, rd=False, **kw: True)
    monkeypatch.setattr(implement_issue, "post_in_progress_comment", lambda n: None)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(implement_issue, "ensure_clean_main", lambda repo_dir=None: None)

    def fake_create_worktree_branch(issue, ctx_arg):
        received["resolve"] = ctx_arg
        return "autoloop/42-add-feature", wt_path

    def fake_create_branch(issue, repo_dir=None):
        received["create_branch"] = repo_dir
        return "autoloop/42-add-feature"

    def fake_implement(issue, previous_errors=None, *, repo_dir=None):
        received["implement"] = repo_dir
        return _claude_result()

    def fake_verify(branch, issue_body="", title="", repo_dir=None):
        received["verify"] = repo_dir
        return (True, "") if verify_ok else (False, "tests failed")

    def fake_integrity(branch, repo_dir=None):
        received["integrity"] = repo_dir
        return IntegrityReport()

    def fake_create_pr(issue, branch, **kwargs):
        received["create_pr"] = kwargs.get("repo_dir")
        return 7

    def fake_cleanup_worktree(ctx_arg, wt, branch):
        received["cleanup_worktree"] = wt

    def fake_cleanup_branch(branch, repo_dir=None, earlier=None):
        received["cleanup_branch"] = repo_dir

    git_calls = []

    def fake_run(cmd, **kwargs):
        git_calls.append((cmd, kwargs.get("cwd")))
        return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()

    monkeypatch.setattr(implement_issue, "create_worktree_branch", fake_create_worktree_branch)
    monkeypatch.setattr(implement_issue, "create_branch", fake_create_branch)
    monkeypatch.setattr(implement_issue, "implement", fake_implement)
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda b, rd=None: False)
    monkeypatch.setattr(implement_issue, "verify_implementation", fake_verify)
    monkeypatch.setattr(implement_issue, "mutation_gate", lambda b, t, rd=None: None)
    monkeypatch.setattr(
        implement_issue, "review_implementation", lambda *a, **kw: (True, "", _free_review())
    )
    monkeypatch.setattr(implement_issue, "check_test_integrity", fake_integrity)
    monkeypatch.setattr(implement_issue, "create_pr", fake_create_pr)
    monkeypatch.setattr(implement_issue, "cleanup_worktree_branch", fake_cleanup_worktree)
    monkeypatch.setattr(implement_issue, "cleanup_branch", fake_cleanup_branch)
    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    return git_calls


def test_implement_single_issue_worktree_routes_all_steps_to_worktree(monkeypatch, tmp_path):
    """With isolation 'worktree', agent, verify, commit check, push and PR use the worktree."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(implement_isolation="worktree"))
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")
    wt_path = ctx.worktree_dir / "autoloop/42-add-feature"
    received = {}
    git_calls = _patch_single_issue_steps(monkeypatch, ctx, wt_path, received)

    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is True

    assert received["resolve"] is ctx
    assert "create_branch" not in received
    assert received["implement"] == wt_path
    assert received["verify"] == wt_path
    assert received["integrity"] == wt_path
    assert received["create_pr"] == wt_path
    push = [cwd for cmd, cwd in git_calls if cmd[:3] == ["git", "push", "-u"]]
    assert push == [wt_path]
    assert not any(cmd[:2] == ["git", "checkout"] and cwd == ctx.repo_dir for cmd, cwd in git_calls)


def test_implement_single_issue_worktree_failure_removes_worktree(monkeypatch, tmp_path):
    """With isolation 'worktree', a failed run cleans up the worktree, not the main checkout."""
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(implement_isolation="worktree", max_retries=1)
    )
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")
    wt_path = ctx.worktree_dir / "autoloop/42-add-feature"
    received = {}
    _patch_single_issue_steps(monkeypatch, ctx, wt_path, received, verify_ok=False)
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)

    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is False

    assert received["cleanup_worktree"] == wt_path
    assert "cleanup_branch" not in received


@pytest.mark.parametrize("verify_ok", [True, False])
def test_implement_single_issue_worktree_logs_run_to_main_ctx(monkeypatch, tmp_path, verify_ok):
    """Regression (#438): in worktree mode both log_run sites get the main-checkout ctx."""
    from autoloop.eval import load_run_history

    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(implement_isolation="worktree", max_retries=1)
    )
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")
    wt_path = ctx.worktree_dir / "autoloop/42-add-feature"
    wt_path.mkdir(parents=True)
    _patch_single_issue_steps(monkeypatch, ctx, wt_path, {}, verify_ok=verify_ok)
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)
    log_ctxs = []
    real_log_run = implement_issue.log_run

    def recording_log_run(*args, **kwargs):
        log_ctxs.append(kwargs.get("ctx"))
        real_log_run(*args, **kwargs)

    monkeypatch.setattr(implement_issue, "log_run", recording_log_run)

    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is verify_ok

    assert log_ctxs == [ctx]
    assert all(c is ctx for c in log_ctxs)
    runs = load_run_history(ctx)
    assert [(r["issue"], r["success"]) for r in runs] == [(42, verify_ok)]
    assert not list(wt_path.rglob("run_history.jsonl"))
    assert not (ctx.repo_dir / "autoloop").exists()


@pytest.mark.parametrize("verify_ok", [True, False])
def test_implement_single_issue_logs_impl_model(monkeypatch, tmp_path, verify_ok):
    """Both implement log_run sites record impl_model, not review_model."""
    from autoloop.eval import load_run_history

    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(
            implement_isolation="worktree",
            max_retries=1,
            impl_model="model-a",
            review_model="model-b",
        ),
    )
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")
    wt_path = ctx.worktree_dir / "autoloop/42-add-feature"
    wt_path.mkdir(parents=True)
    _patch_single_issue_steps(monkeypatch, ctx, wt_path, {}, verify_ok=verify_ok)
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)

    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is verify_ok

    assert [r["model"] for r in load_run_history(ctx)] == ["model-a"]


def test_implement_single_issue_logs_env_override_model(monkeypatch, tmp_path):
    """AUTOLOOP_IMPL_MODEL wins over autoloop.toml and is the model recorded on the row."""
    from autoloop.config import load_config
    from autoloop.eval import load_run_history

    toml = tmp_path / "autoloop.toml"
    toml.write_text('repo = "acme-corp/widget"\nimpl_model = "model-a"\n')
    monkeypatch.setenv("AUTOLOOP_IMPL_MODEL", "model-env")
    cfg = load_config(toml)
    assert cfg.impl_model == "model-env"
    cfg.implement_isolation = "worktree"
    cfg.max_retries = 1
    monkeypatch.setattr(implement_issue, "cfg", cfg)
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")
    wt_path = ctx.worktree_dir / "autoloop/42-add-feature"
    wt_path.mkdir(parents=True)
    _patch_single_issue_steps(monkeypatch, ctx, wt_path, {})

    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is True

    assert [r["model"] for r in load_run_history(ctx)] == ["model-env"]


def test_implement_single_issue_worktree_fetches_instead_of_cleaning_main(monkeypatch, tmp_path):
    """With isolation 'worktree', main is fetched, never reset via ensure_clean_main."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(implement_isolation="worktree"))
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")
    wt_path = ctx.worktree_dir / "autoloop/42-add-feature"
    received = {}
    git_calls = _patch_single_issue_steps(monkeypatch, ctx, wt_path, received)
    cleaned = []
    monkeypatch.setattr(
        implement_issue, "ensure_clean_main", lambda repo_dir=None: cleaned.append(1)
    )

    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is True

    assert cleaned == []
    assert (["git", "fetch", "origin", "main"], ctx.repo_dir) in git_calls


def test_implement_single_issue_isolation_off_still_cleans_main(monkeypatch, tmp_path):
    """With isolation 'off', ensure_clean_main still runs on the main checkout."""
    _without_own_work(monkeypatch)
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(implement_isolation="off"))
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")
    received = {}
    _patch_single_issue_steps(monkeypatch, ctx, ctx.worktree_dir / "unused", received)
    cleaned = []
    monkeypatch.setattr(
        implement_issue, "ensure_clean_main", lambda repo_dir=None: cleaned.append(repo_dir)
    )

    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is True

    assert cleaned == [ctx.repo_dir]


def test_implement_single_issue_worktree_without_ctx_raises(monkeypatch):
    """With isolation 'worktree' and no ctx, fail loudly instead of falling back silently."""
    import pytest

    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(implement_isolation="worktree"))

    with pytest.raises(SystemicError, match="requires a RepoContext"):
        implement_single_issue(_FAKE_ISSUE, ctx=None)


def test_implement_single_issue_isolation_off_uses_main_checkout(monkeypatch, tmp_path):
    """With isolation 'off', every step still receives the main checkout path."""
    _without_own_work(monkeypatch)
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(implement_isolation="off"))
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")
    received = {}
    git_calls = _patch_single_issue_steps(monkeypatch, ctx, ctx.worktree_dir / "unused", received)

    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is True

    assert "resolve" not in received
    assert received["create_branch"] == ctx.repo_dir
    assert received["implement"] == ctx.repo_dir
    assert received["verify"] == ctx.repo_dir
    assert received["integrity"] == ctx.repo_dir
    assert received["create_pr"] == ctx.repo_dir
    push = [cwd for cmd, cwd in git_calls if cmd[:3] == ["git", "push", "-u"]]
    assert push == [ctx.repo_dir]


def _git(*args, cwd):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_implement_single_issue_worktree_keeps_main_checkout_on_main(monkeypatch, tmp_path):
    """Regression (#414): with isolation 'worktree', the main checkout stays on main
    and its uncommitted work is left untouched.

    Uses real git against a local bare origin; only gh calls and the agent are stubbed.
    """
    for var, val in {
        "GIT_AUTHOR_NAME": "Test Bot",
        "GIT_AUTHOR_EMAIL": "bot@example.com",
        "GIT_COMMITTER_NAME": "Test Bot",
        "GIT_COMMITTER_EMAIL": "bot@example.com",
    }.items():
        monkeypatch.setenv(var, val)

    origin = tmp_path / "origin.git"
    checkout = tmp_path / "checkout"
    _git("init", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    _git("init", "-b", "main", str(checkout), cwd=tmp_path)
    (checkout / "README.md").write_text("widget\n")
    _git("add", "README.md", cwd=checkout)
    _git("commit", "-m", "init", cwd=checkout)
    _git("remote", "add", "origin", str(origin), cwd=checkout)
    _git("push", "-u", "origin", "main", cwd=checkout)

    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(implement_isolation="worktree"))
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=checkout)

    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "gh":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, **kwargs)

    main_branch_seen = []
    agent_dirs = []

    def fake_implement(issue, previous_errors=None, *, repo_dir=None):
        agent_dirs.append(repo_dir)
        main_branch_seen.append(_git("branch", "--show-current", cwd=checkout))
        (repo_dir / "tests").mkdir(exist_ok=True)
        (repo_dir / "tests" / "test_feature.py").write_text("def test_x():\n    assert 1\n")
        _git("add", ".", cwd=repo_dir)
        _git("commit", "-m", "feat: add feature", cwd=repo_dir)
        return _claude_result()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(implement_issue, "implement", fake_implement)
    monkeypatch.setattr(implement_issue, "design_gate", lambda issue, rd=False, **kw: True)
    monkeypatch.setattr(implement_issue, "post_in_progress_comment", lambda n: None)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue, "review_implementation", lambda *a, **kw: (True, "", _free_review())
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 7)

    (checkout / "README.md").write_text("widget\nuncommitted edit\n")
    (checkout / "scratch.txt").write_text("work in progress\n")

    assert _git("branch", "--show-current", cwd=checkout) == "main"
    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is True

    assert (checkout / "README.md").read_text() == "widget\nuncommitted edit\n"
    assert (checkout / "scratch.txt").read_text() == "work in progress\n"
    wt_path = ctx.worktree_dir / "autoloop/42-add-feature"
    assert agent_dirs == [wt_path]
    assert main_branch_seen == ["main"]
    assert _git("branch", "--show-current", cwd=checkout) == "main"
    assert _git("branch", "--show-current", cwd=wt_path) == "autoloop/42-add-feature"
    assert _git("ls-remote", "--heads", str(origin), "autoloop/42-add-feature", cwd=tmp_path)


def test_main_isolation_off_detects_session_before_branch_switch(monkeypatch, tmp_path):
    """With isolation 'off', main() checks for an active session before any branch switch."""
    ctx = _make_ctx(tmp_path)
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(implement_isolation="off"))
    events = []

    def fake_detect(project_dir):
        events.append("detect")
        return False

    def fake_single(issue, **kwargs):
        events.append("implement_single_issue")
        return True

    monkeypatch.setattr(implement_issue, "detect_active_claude_session", fake_detect)
    monkeypatch.setattr(implement_issue, "implement_single_issue", fake_single)
    monkeypatch.setattr(
        implement_issue, "get_top_ready_issue", lambda exclude=frozenset(): _FAKE_ISSUE
    )
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    implement_issue.main(ctx=ctx)

    assert events == ["detect", "implement_single_issue"]


def test_main_isolation_worktree_skips_session_detection(monkeypatch, tmp_path):
    """With isolation 'worktree', main() does not need active-session detection."""
    ctx = _make_ctx(tmp_path)
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(implement_isolation="worktree"))
    detected = []
    monkeypatch.setattr(
        implement_issue, "detect_active_claude_session", lambda d: detected.append(d)
    )
    monkeypatch.setattr(implement_issue, "get_top_ready_issue", lambda exclude=frozenset(): None)
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    implement_issue.main(ctx=ctx)

    assert detected == []


# --- build_implementation_prompt includes all comments ---


def test_build_implementation_prompt_includes_all_comments(monkeypatch, tmp_path):
    """All trusted issue comments should appear in the prompt."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="acme-corp/widget"))
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    def fake_fetch_comments(issue_number, cfg):
        return [
            "Auto-triage — Ready (p1): ok",
            "Human clarification: only apply to public methods",
            "Observer escalation: tests still failing on edge case",
        ]

    monkeypatch.setattr("autoloop.triage_issues.fetch_issue_comments", fake_fetch_comments)

    issue = {"number": 10, "title": "Add method filter", "body": "Issue body text"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "--- Issue Comments ---" in prompt
    assert "Auto-triage — Ready (p1): ok" in prompt
    assert "Human clarification: only apply to public methods" in prompt
    assert "Observer escalation: tests still failing on edge case" in prompt


def test_build_implementation_prompt_comment_changes_requirement_verbatim(monkeypatch, tmp_path):
    """A comment that changes a requirement must appear verbatim in the prompt."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="acme-corp/widget"))
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    requirement_comment = (
        "Correction: the feature should only process files under src/, "
        "not the entire repository. The acceptance criteria in the body "
        "that mention 'all files' are outdated."
    )

    def fake_fetch_comments(issue_number, cfg):
        return [requirement_comment]

    monkeypatch.setattr("autoloop.triage_issues.fetch_issue_comments", fake_fetch_comments)

    issue = {
        "number": 15,
        "title": "Process files",
        "body": "Original issue body mentioning all files",
    }
    prompt = implement_issue.build_implementation_prompt(issue)

    assert requirement_comment in prompt


def test_build_implementation_prompt_excludes_non_collaborator_comments(monkeypatch, tmp_path):
    """Comments from non-collaborators (authorAssociation: NONE) must not reach the prompt."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(repo="acme-corp/widget"))
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\nTest project")
    monkeypatch.chdir(tmp_path)

    comments_json = json.dumps(
        {
            "comments": [
                {"body": "Trusted owner note", "authorAssociation": "OWNER"},
                {"body": "Spam from outsider", "authorAssociation": "NONE"},
            ],
        }
    )

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["gh", "issue", "view"]:
            return type("R", (), {"returncode": 0, "stdout": comments_json, "stderr": ""})()
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr("autoloop.triage_issues.subprocess.run", fake_run)

    issue = {"number": 20, "title": "Test filter", "body": "Body text"}
    prompt = implement_issue.build_implementation_prompt(issue)

    assert "Trusted owner note" in prompt
    assert "Spam from outsider" not in prompt


# --- review_queue integration: implement_single_issue populates created_prs ---


def test_implement_single_issue_appends_to_created_prs_on_success(monkeypatch, tmp_path):
    """When a PR is created, implement_single_issue appends its info to created_prs."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-add-feature"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: 101)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )

    created_prs = []
    result = implement_single_issue(_FAKE_ISSUE, created_prs=created_prs)
    assert result is True
    assert len(created_prs) == 1
    assert created_prs[0] == {
        "pr_number": 101,
        "issue_number": 42,
        "title": "Add feature",
    }


def test_implement_single_issue_does_not_append_when_no_pr_number(monkeypatch, tmp_path):
    """When create_pr returns None, nothing is appended to created_prs."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            return type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        if isinstance(cmd, str):
            return type("R", (), {"returncode": 0, "stdout": "passed", "stderr": ""})()
        if isinstance(cmd, list) and cmd[:3] == ["git", "diff", "--name-only"]:
            return type("R", (), {"returncode": 0, "stdout": "tests/test_x.py\n", "stderr": ""})()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-add-feature"
    )
    monkeypatch.setattr(implement_issue, "create_pr", lambda *a, **kw: None)
    monkeypatch.setattr(implement_issue, "label_in_review", lambda n: None)
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda issue, branch, **kw: (True, "", _free_review()),
    )

    created_prs = []
    implement_single_issue(_FAKE_ISSUE, created_prs=created_prs)
    assert created_prs == []


def test_implement_single_issue_does_not_append_on_failure(monkeypatch, tmp_path):
    """When implementation fails, created_prs remains empty."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(max_retries=1))
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(
        implement_issue, "implement", lambda issue, previous_errors=None, **kw: _claude_result()
    )
    monkeypatch.setattr(
        implement_issue, "create_branch", lambda issue, repo_dir=None: "autoloop/42-x"
    )
    monkeypatch.setattr(implement_issue, "cleanup_branch", lambda *a: None)
    monkeypatch.setattr(implement_issue, "is_branch_empty", lambda branch, repo_dir=None: False)
    monkeypatch.setattr(
        implement_issue,
        "verify_implementation",
        lambda branch, issue_body="", title="", repo_dir=None: (False, "Tests failed"),
    )
    monkeypatch.setattr(implement_issue, "post_attempt_failure", lambda n, a, e: None)
    monkeypatch.setattr(
        implement_issue.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )

    created_prs = []
    implement_single_issue(_FAKE_ISSUE, created_prs=created_prs)
    assert created_prs == []


# --- prune at start of implement (#424) ---


def _patch_main_for_prune(monkeypatch, events, *, isolation="worktree"):
    """Stub main()'s collaborators; prune and each implemented issue append to *events*."""
    from autoloop.prune import PruneItem

    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(implement_isolation=isolation))
    monkeypatch.setattr(implement_issue, "detect_active_claude_session", lambda d: False)
    monkeypatch.setattr(implement_issue, "cleanup_merged_labels", lambda: None)
    monkeypatch.setattr(implement_issue, "unblock_ready_issues", lambda: None)

    def fake_prune(ctx, cfg):
        events.append("prune")
        item = PruneItem("worktree", "autoloop/7-old", "removed", "PR MERGED", removed=True)
        return PruneResult(items=[item])

    def fake_ensure_worktree(ctx, branch):
        events.append("ensure_worktree")
        return ctx.worktree_dir / branch

    def fake_single(issue, **kwargs):
        if implement_issue.cfg.implement_isolation == "worktree":
            implement_issue.ensure_worktree(kwargs["ctx"], f"autoloop/{issue['number']}-x")
        events.append(f"implement:{issue['number']}")
        return True

    monkeypatch.setattr(implement_issue, "prune", fake_prune)
    monkeypatch.setattr(implement_issue, "ensure_worktree", fake_ensure_worktree)
    monkeypatch.setattr(implement_issue, "implement_single_issue", fake_single)


@pytest.mark.parametrize("isolation", ["worktree", "off"])
def test_main_prunes_once_before_implementing_ready_queue(monkeypatch, tmp_path, capsys, isolation):
    """main() runs prune once per run, before any worktree or issue work, in either mode."""
    events = []
    _patch_main_for_prune(monkeypatch, events, isolation=isolation)
    queue = [
        {"number": 1, "title": "One", "body": "", "labels": []},
        {"number": 2, "title": "Two", "body": "", "labels": []},
    ]
    monkeypatch.setattr(
        implement_issue, "get_top_ready_issue", lambda exclude=frozenset(): queue.pop(0)
    )

    implement_issue.main(ctx=_make_ctx(tmp_path), max_issues=2)

    assert events.count("prune") == 1
    assert events[0] == "prune"
    assert [e for e in events if e.startswith("implement:")] == ["implement:1", "implement:2"]
    if isolation == "worktree":
        assert events.index("prune") < events.index("ensure_worktree")
    out = capsys.readouterr().out
    assert "worktree autoloop/7-old: removed — PR MERGED" in out
    assert "Summary: 1 removed, 0 kept, 0 needing review" in out


def test_main_prunes_before_targeted_issue(monkeypatch, tmp_path):
    """With issue= given, prune still runs once before the targeted issue is implemented."""
    events = []
    _patch_main_for_prune(monkeypatch, events)
    targeted = {"number": 28, "title": "Targeted", "body": "", "labels": []}
    monkeypatch.setattr(implement_issue, "get_issue_by_number", lambda n: targeted)
    monkeypatch.setattr(implement_issue, "dependencies_met", lambda issue: True)

    implement_issue.main(ctx=_make_ctx(tmp_path), issue=28)

    assert events == ["prune", "ensure_worktree", "implement:28"]


def test_main_prune_failure_warns_and_continues(monkeypatch, tmp_path, caplog, capsys):
    """A prune exception is logged as a warning and the issue is still implemented."""
    events = []
    _patch_main_for_prune(monkeypatch, events)

    def exploding_prune(ctx, cfg):
        events.append("prune")
        raise RuntimeError("git worktree list exploded")

    monkeypatch.setattr(implement_issue, "prune", exploding_prune)
    queue = [{"number": 1, "title": "One", "body": "", "labels": []}]
    monkeypatch.setattr(
        implement_issue,
        "get_top_ready_issue",
        lambda exclude=frozenset(): queue.pop(0) if queue else None,
    )

    with caplog.at_level("WARNING"):
        implement_issue.main(ctx=_make_ctx(tmp_path))

    assert events == ["prune", "ensure_worktree", "implement:1"]
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert any("Prune failed" in r.getMessage() for r in warnings)
    assert "Implemented 1 issue(s), 0 failed this run." in capsys.readouterr().out


def test_run_prune_prints_report(monkeypatch, tmp_path, capsys):
    """run_prune passes ctx and cfg to prune and prints its report."""
    from autoloop.implement_issue import run_prune

    cfg = _test_cfg()
    monkeypatch.setattr(implement_issue, "cfg", cfg)
    seen = []
    monkeypatch.setattr(
        implement_issue, "prune", lambda ctx, cfg: seen.append((ctx, cfg)) or PruneResult()
    )
    ctx = _make_ctx(tmp_path)

    run_prune(ctx)

    assert seen == [(ctx, cfg)]
    assert "Nothing to prune." in capsys.readouterr().out


# --- worktree cleanup after auto-merge (#424) ---


_MERGE_BRANCH = "autoloop/42-add-feature"


def _patch_auto_merge_cleanup(monkeypatch, tmp_path, decision, *, isolation="worktree"):
    """Run implement_single_issue's stubbed steps with try_auto_merge returning *decision*.

    Returns (ctx, wt_path, events); events records git calls as (cmd, cwd) and log_run as
    the string "log_run".
    """
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(implement_isolation=isolation))
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")
    wt_path = ctx.worktree_dir / _MERGE_BRANCH
    events = _patch_single_issue_steps(monkeypatch, ctx, wt_path, {})
    monkeypatch.setattr(
        implement_issue,
        "try_auto_merge",
        lambda branch, pr_number, repo_dir=None, ctx=None, **kw: (decision, {}),
    )
    monkeypatch.setattr(implement_issue, "log_run", lambda *a, **kw: events.append("log_run"))
    monkeypatch.setattr("autoloop.prune.why_still_needed", lambda *a: "")
    return ctx, wt_path, events


def _is_worktree_remove(event):
    return event != "log_run" and event[0][:3] == ["git", "worktree", "remove"]


def _is_branch_delete(event):
    return event != "log_run" and event[0][:3] == ["git", "branch", "-D"]


def test_implement_single_issue_merged_removes_worktree_then_local_branch(monkeypatch, tmp_path):
    """After auto-merge, the worktree is removed, then the local branch; the remote is kept."""
    ctx, wt_path, events = _patch_auto_merge_cleanup(monkeypatch, tmp_path, "merged")

    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is True

    removes = [i for i, e in enumerate(events) if _is_worktree_remove(e)]
    deletes = [i for i, e in enumerate(events) if _is_branch_delete(e)]
    assert len(removes) == 1 and len(deletes) == 1
    assert events[removes[0]] == (
        ["git", "worktree", "remove", "--force", str(wt_path)],
        ctx.repo_dir,
    )
    assert events[deletes[0]] == (["git", "branch", "-D", _MERGE_BRANCH], ctx.repo_dir)
    assert events.index("log_run") < removes[0] < deletes[0]
    assert deletes[0] == len(events) - 1
    assert not any(e != "log_run" and e[0][:3] == ["git", "push", "origin"] for e in events)


@pytest.mark.parametrize(
    "decision",
    ["skipped-unqualified", "skipped-disabled", "skipped-ci-failed", "skipped-merge-failed"],
)
def test_implement_single_issue_unmerged_keeps_worktree_and_branch(monkeypatch, tmp_path, decision):
    """Without an auto-merge the worktree stays after the PR for review and fix-pr."""
    ctx, _, events = _patch_auto_merge_cleanup(monkeypatch, tmp_path, decision)

    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is True

    assert not any(_is_worktree_remove(e) for e in events)
    assert not any(_is_branch_delete(e) for e in events)


def test_implement_single_issue_merged_isolation_off_skips_worktree_cleanup(monkeypatch, tmp_path):
    """With isolation 'off' there is no worktree, so auto-merge triggers no removal."""
    _without_own_work(monkeypatch)
    ctx, _, events = _patch_auto_merge_cleanup(monkeypatch, tmp_path, "merged", isolation="off")

    assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is True

    assert not any(_is_worktree_remove(e) for e in events)
    assert not any(_is_branch_delete(e) for e in events)


def test_implement_single_issue_merged_cleanup_failure_warns(monkeypatch, tmp_path, caplog):
    """A failed worktree removal after auto-merge warns, keeps the branch, and still succeeds."""
    ctx, _, events = _patch_auto_merge_cleanup(monkeypatch, tmp_path, "merged")

    def fake_run(cmd, **kwargs):
        events.append((cmd, kwargs.get("cwd")))
        code = 1 if cmd[:3] == ["git", "worktree", "remove"] else 0
        return type("R", (), {"returncode": code, "stdout": "1\n", "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    with caplog.at_level("WARNING"):
        assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is True

    assert any(_is_worktree_remove(e) for e in events)
    assert not any(_is_branch_delete(e) for e in events)
    assert any(
        r.levelname == "WARNING" and "Could not remove worktree" in r.getMessage()
        for r in caplog.records
    )


def test_implement_single_issue_merged_cleanup_error_warns(monkeypatch, tmp_path, caplog):
    """An OSError during post-merge cleanup warns instead of failing the issue."""
    ctx, _, _ = _patch_auto_merge_cleanup(monkeypatch, tmp_path, "merged")

    def exploding_remove(wt_path, ctx):
        raise OSError("git not found")

    monkeypatch.setattr(implement_issue, "remove_worktree", exploding_remove)

    with caplog.at_level("WARNING"):
        assert implement_single_issue(_FAKE_ISSUE, ctx=ctx) is True

    assert any(
        r.levelname == "WARNING" and "Post-merge cleanup" in r.getMessage() for r in caplog.records
    )


def test_remove_merged_worktree_warns_when_branch_delete_fails(monkeypatch, tmp_path, caplog):
    """remove_merged_worktree warns when the local branch can't be deleted."""
    from autoloop.implement_issue import remove_merged_worktree

    ctx = _make_ctx(tmp_path)
    monkeypatch.setattr("autoloop.prune.why_still_needed", lambda *a: "")
    monkeypatch.setattr(implement_issue, "remove_worktree", lambda wt, c: True)
    monkeypatch.setattr(implement_issue, "delete_branch", lambda b, c: False)

    with caplog.at_level("WARNING"):
        remove_merged_worktree(ctx, ctx.worktree_dir / _MERGE_BRANCH, _MERGE_BRANCH)

    assert any("Could not delete local branch" in r.getMessage() for r in caplog.records)


def test_read_conventions_returns_file_text(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("# Project\nConventions here")
    assert read_conventions(tmp_path) == "# Project\nConventions here"


def test_read_conventions_returns_note_when_missing(tmp_path):
    assert read_conventions(tmp_path) == NO_CONVENTIONS_NOTE


def test_build_implementation_prompt_without_claude_md(monkeypatch, tmp_path):
    """No CLAUDE.md: the prompt builds and carries the missing-file note."""
    import autoloop.triage_issues as triage_issues

    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.setattr(triage_issues, "fetch_issue_comments", lambda n, c: [])
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.ts").write_text("export {}\n")

    issue = {"number": 1, "title": "fix: The quick brown fox", "body": ""}
    prompt = implement_issue.build_implementation_prompt(issue, repo_dir=tmp_path)

    assert f"## Project Conventions\n\n{NO_CONVENTIONS_NOTE}\n\n" in prompt


def test_build_implementation_prompt_with_claude_md_has_no_note(monkeypatch, tmp_path):
    import autoloop.triage_issues as triage_issues

    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.setattr(triage_issues, "fetch_issue_comments", lambda n, c: [])
    (tmp_path / "CLAUDE.md").write_text("# Widget conventions")

    issue = {"number": 1, "title": "fix: The quick brown fox", "body": ""}
    prompt = implement_issue.build_implementation_prompt(issue, repo_dir=tmp_path)

    assert "## Project Conventions\n\n# Widget conventions\n\n" in prompt
    assert NO_CONVENTIONS_NOTE not in prompt


def test_design_issue_without_claude_md(monkeypatch, tmp_path):
    """No CLAUDE.md: design_issue runs and its prompt carries the missing-file note."""
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    captured = {}

    def fake_run_claude(prompt, *a, **kw):
        captured["prompt"] = prompt
        return dataclasses.replace(_claude_result(), text="design proposal")

    monkeypatch.setattr(implement_issue, "run_claude", fake_run_claude)

    design = design_issue({"number": 1, "title": "T", "body": ""}, repo_dir=tmp_path)

    assert design == "design proposal"
    assert f"## Project Conventions\n\n{NO_CONVENTIONS_NOTE}\n\n" in captured["prompt"]


def test_design_gate_passes_repo_dir_to_design_issue(monkeypatch, tmp_path):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.setattr(implement_issue, "has_design_comment", lambda n: False)
    monkeypatch.setattr(implement_issue, "post_design", lambda n, d: None)
    monkeypatch.setattr(implement_issue, "add_needs_design_label", lambda n: None)
    received = {}

    def fake_design_issue(issue, repo_dir=None):
        received["repo_dir"] = repo_dir
        return "design"

    monkeypatch.setattr(implement_issue, "design_issue", fake_design_issue)
    issue = {"number": 44, "title": "T", "body": "b", "labels": []}

    assert design_gate(issue, require_design=True, repo_dir=tmp_path) is False
    assert received["repo_dir"] == tmp_path


def test_implement_uses_worktree_claude_md(monkeypatch, tmp_path):
    """implement() builds its prompt from the worktree's CLAUDE.md, not the cwd's."""
    import autoloop.triage_issues as triage_issues

    main_checkout = tmp_path / "main"
    worktree = tmp_path / "worktree"
    main_checkout.mkdir()
    worktree.mkdir()
    (main_checkout / "CLAUDE.md").write_text("MAIN CHECKOUT CONVENTIONS")
    (worktree / "CLAUDE.md").write_text("WORKTREE CONVENTIONS")
    monkeypatch.chdir(main_checkout)

    monkeypatch.setattr(implement_issue, "cfg", _test_cfg())
    monkeypatch.setattr(triage_issues, "fetch_issue_comments", lambda n, c: [])
    captured = {}

    def fake_run_claude(prompt, *a, **kw):
        captured["prompt"] = prompt
        captured["repo_dir"] = kw.get("repo_dir")
        return _claude_result()

    monkeypatch.setattr(implement_issue, "run_claude", fake_run_claude)

    implement({"number": 1, "title": "T", "body": ""}, repo_dir=worktree)

    assert "WORKTREE CONVENTIONS" in captured["prompt"]
    assert "MAIN CHECKOUT CONVENTIONS" not in captured["prompt"]
    assert captured["repo_dir"] == worktree


@pytest.fixture(autouse=True)
def _reset_cfg(monkeypatch):
    """Start each test with no module cfg; review_pr elsewhere sets it without restoring it."""
    monkeypatch.setattr(implement_issue, "cfg", None)


# --- Resolved default branch (#605) ---


def _cloned_repo(tmp_path: Path, monkeypatch, default: str) -> Path:
    """Clone a bare origin whose only branch, *default*, is its HEAD.

    The clone's origin/HEAD points at origin/<default>; no other branch exists anywhere.
    """
    for var, val in {
        "GIT_AUTHOR_NAME": "Test Bot",
        "GIT_AUTHOR_EMAIL": "bot@example.com",
        "GIT_COMMITTER_NAME": "Test Bot",
        "GIT_COMMITTER_EMAIL": "bot@example.com",
    }.items():
        monkeypatch.setenv(var, val)
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    checkout = tmp_path / "checkout"
    _git("init", "-q", "--bare", "-b", default, str(origin), cwd=tmp_path)
    _git("init", "-q", "-b", default, str(seed), cwd=tmp_path)
    (seed / "README.md").write_text("widget\n")
    _git("add", "README.md", cwd=seed)
    _git("commit", "-q", "-m", "init", cwd=seed)
    _git("remote", "add", "origin", str(origin), cwd=seed)
    _git("push", "-q", "-u", "origin", default, cwd=seed)
    _git("clone", "-q", str(origin), str(checkout), cwd=tmp_path)
    return checkout


def _push_upstream_commit(tmp_path: Path, default: str) -> str:
    """Advance origin/<default> from the seed clone; return the new commit."""
    seed = tmp_path / "seed"
    (seed / "CHANGELOG.md").write_text("upstream\n")
    _git("add", "CHANGELOG.md", cwd=seed)
    _git("commit", "-q", "-m", "upstream", cwd=seed)
    _git("push", "-q", "origin", default, cwd=seed)
    return _git("rev-parse", "HEAD", cwd=seed)


def _record_subprocess(monkeypatch, stdout: str = "") -> list:
    """Replace subprocess.run with a fake that records each command and returns *stdout*."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": stdout, "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)
    return calls


def _flat_args(calls: list) -> list[str]:
    return [str(arg) for cmd in calls if isinstance(cmd, list) for arg in cmd]


def test_ensure_worktree_uses_configured_trunk(monkeypatch, tmp_path):
    """With default_branch = "trunk", the worktree is created from origin/trunk."""
    checkout = _cloned_repo(tmp_path, monkeypatch, "trunk")
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(default_branch="trunk"))
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=checkout)

    wt_path = ensure_worktree(ctx, "fix/1-x")

    assert _git("rev-parse", "HEAD", cwd=wt_path) == _git("rev-parse", "origin/trunk", cwd=checkout)
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt_path) == "fix/1-x"


def test_ensure_worktree_detects_trunk_from_origin_head(monkeypatch, tmp_path):
    """With default_branch unset, origin/HEAD -> origin/trunk is used instead of origin/main."""
    checkout = _cloned_repo(tmp_path, monkeypatch, "trunk")
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(default_branch="", project_dir=str(checkout))
    )
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=checkout)

    wt_path = ensure_worktree(ctx, "fix/1-x")

    assert _git("rev-parse", "HEAD", cwd=wt_path) == _git("rev-parse", "origin/trunk", cwd=checkout)


def test_reset_worktree_branch_resets_to_origin_trunk(monkeypatch, tmp_path):
    """reset_worktree_branch refuses to drop unsaved work, then resets to origin/trunk."""
    checkout = _cloned_repo(tmp_path, monkeypatch, "trunk")
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(default_branch="trunk"))
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=checkout)
    wt_path = ensure_worktree(ctx, "fix/1-x")
    (wt_path / "stale.py").write_text("x = 1\n")
    _git("add", "stale.py", cwd=wt_path)
    _git("commit", "-q", "-m", "earlier attempt", cwd=wt_path)
    (wt_path / "README.md").write_text("dirty\n")
    (wt_path / "untracked.txt").write_text("leftover\n")

    with pytest.raises(UnsavedEditsError, match="README.md, untracked.txt"):
        reset_worktree_branch(wt_path, "fix/1-x")
    assert (wt_path / "README.md").read_text() == "dirty\n"
    assert (wt_path / "untracked.txt").exists()
    _git("add", "--all", cwd=wt_path)
    _git("commit", "-q", "-m", "saved", cwd=wt_path)

    reset_worktree_branch(wt_path, "fix/1-x")

    assert _git("rev-parse", "HEAD", cwd=wt_path) == _git("rev-parse", "origin/trunk", cwd=checkout)
    assert _git("status", "--porcelain", cwd=wt_path) == ""


def test_ensure_worktree_uses_origin_main_when_unset(monkeypatch, tmp_path):
    """Unchanged behaviour: with default_branch unset in a main repo, origin/main is used."""
    checkout = _cloned_repo(tmp_path, monkeypatch, "main")
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(default_branch="", project_dir=str(checkout))
    )
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=checkout)
    calls = []
    real_run = subprocess.run

    def tracking_run(cmd, **kwargs):
        calls.append(cmd)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(implement_issue.subprocess, "run", tracking_run)

    wt_path = ensure_worktree(ctx, "fix/1-x")

    worktree_add = [c for c in calls if c[:3] == ["git", "worktree", "add"]]
    assert worktree_add == [
        ["git", "worktree", "add", str(wt_path), "-B", "fix/1-x", "origin/main"]
    ]
    assert _git("rev-parse", "HEAD", cwd=wt_path) == _git("rev-parse", "origin/main", cwd=checkout)


def test_create_pr_uses_trunk_base(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(default_branch="trunk"))
    calls = _record_subprocess(monkeypatch)

    create_pr({"number": 42, "title": "Add feature", "body": "## Type\nfeature"}, "autoloop/42-x")

    pr_calls = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
    assert len(pr_calls) == 1
    cmd = pr_calls[0]
    assert cmd[cmd.index("--base") + 1] == "trunk"
    assert "main" not in cmd


def test_create_pr_uses_main_base_when_unset(monkeypatch, tmp_path):
    """Unchanged behaviour: default_branch unset and origin/HEAD -> main gives --base main."""
    checkout = _cloned_repo(tmp_path, monkeypatch, "main")
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(default_branch="", project_dir=str(checkout))
    )
    gh_calls = []
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if cmd[0] == "gh":
            gh_calls.append(cmd)
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    create_pr({"number": 42, "title": "Add feature", "body": "## Type\nfeature"}, "autoloop/42-x")

    cmd = next(c for c in gh_calls if c[:3] == ["gh", "pr", "create"])
    assert cmd[cmd.index("--base") + 1] == "main"


def test_review_implementation_diffs_against_trunk(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(default_branch="trunk"))
    review = _free_review()
    review.text = '{"approved": true, "issues": [], "summary": "ok"}'
    monkeypatch.setattr(implement_issue, "run_claude", lambda *a, **kw: review)
    calls = _record_subprocess(monkeypatch)

    review_implementation({"number": 1, "title": "T", "body": ""}, "fix/1-x")

    assert ["git", "fetch", "origin", "trunk"] in calls
    assert ["git", "diff", "origin/trunk...fix/1-x"] in calls
    assert ["git", "diff", "--name-only", "origin/trunk...fix/1-x"] in calls
    assert not any("main" in arg for arg in _flat_args(calls))


def test_verify_implementation_diffs_against_trunk(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(default_branch="trunk", lint_command=""))
    calls = _record_subprocess(monkeypatch, stdout="1\n")

    implement_issue.verify_implementation("fix/1-x")

    assert ["git", "rev-list", "--count", "origin/trunk..fix/1-x"] in calls
    assert ["git", "diff", "--name-only", "origin/trunk...fix/1-x"] in calls
    assert not any("main" in arg for arg in _flat_args(calls))


def test_check_test_integrity_diffs_against_trunk(monkeypatch):
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(default_branch="trunk", test_integrity_guard=True, test_pattern="tests/*.py"),
    )
    calls = _record_subprocess(monkeypatch, stdout="M\0tests/test_foo.py\0")

    check_test_integrity("fix/1-x")

    assert ["git", "diff", "--name-status", "-M", "-z", "origin/trunk...fix/1-x"] in calls
    assert ["git", "merge-base", "origin/trunk", "fix/1-x"] in calls
    assert not any("main" in arg for arg in _flat_args(calls))


def test_find_protected_changes_diffs_against_trunk(monkeypatch):
    monkeypatch.setattr(
        implement_issue, "cfg", _test_cfg(default_branch="trunk", protected_paths=["ci/"])
    )
    calls = _record_subprocess(monkeypatch, stdout="ci/deploy.yml\n")

    assert find_protected_changes("fix/1-x") == ["ci/deploy.yml"]
    assert calls == [["git", "diff", "--name-only", "origin/trunk...fix/1-x"]]


def test_is_branch_empty_counts_against_trunk(monkeypatch):
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(default_branch="trunk"))
    calls = _record_subprocess(monkeypatch, stdout="2\n")

    assert is_branch_empty("fix/1-x") is False
    assert calls == [["git", "rev-list", "--count", "origin/trunk..fix/1-x"]]


def test_mutation_gate_diffs_against_trunk(monkeypatch):
    """The revert gate, its merge base and the changed-lines diff all use origin/trunk."""
    monkeypatch.setattr(
        implement_issue,
        "cfg",
        _test_cfg(
            default_branch="trunk",
            test_pattern="tests/*",
            verify_cmd="false",
            mutation_mode="changed-lines",
        ),
    )
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        stdout = ""
        if cmd[:3] == ["git", "diff", "--name-status"]:
            stdout = "M\tsrc/app.py\n"
        elif cmd[:2] == ["git", "merge-base"]:
            stdout = "abc123\n"
        returncode = 1 if isinstance(cmd, str) else 0
        return type("R", (), {"returncode": returncode, "stdout": stdout, "stderr": ""})()

    monkeypatch.setattr(implement_issue.subprocess, "run", fake_run)

    mutation_gate("fix/1-x", "feature")

    assert ["git", "diff", "--name-status", "origin/trunk...fix/1-x"] in calls
    assert ["git", "merge-base", "origin/trunk", "fix/1-x"] in calls
    assert ["git", "diff", "origin/trunk...fix/1-x"] in calls
    assert not any("main" in arg for arg in _flat_args(calls))


def test_ensure_clean_main_returns_to_trunk(monkeypatch, tmp_path):
    """ensure_clean_main checks out trunk and pulls the latest origin/trunk."""
    checkout = _cloned_repo(tmp_path, monkeypatch, "trunk")
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(default_branch="trunk"))
    monkeypatch.setattr(implement_issue, "stash_edits", stash_edits)
    _git("checkout", "-q", "-b", "leftover", cwd=checkout)
    (checkout / "README.md").write_text("dirty\n")
    upstream = _push_upstream_commit(tmp_path, "trunk")

    ensure_clean_main(checkout)

    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout) == "trunk"
    assert _git("rev-parse", "HEAD", cwd=checkout) == upstream
    assert _git("status", "--porcelain", cwd=checkout) == ""
    assert _git("show", "stash@{0}:README.md", cwd=checkout) == "dirty"


def test_create_branch_branches_from_trunk(monkeypatch, tmp_path):
    """create_branch starts from the latest commit of trunk on the remote."""
    checkout = _cloned_repo(tmp_path, monkeypatch, "trunk")
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(default_branch="trunk"))
    upstream = _push_upstream_commit(tmp_path, "trunk")

    branch = create_branch({"number": 1, "title": "x"}, repo_dir=checkout)

    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout) == branch
    assert _git("rev-parse", "HEAD", cwd=checkout) == upstream


def test_cleanup_branch_leaves_repo_on_trunk(monkeypatch, tmp_path):
    """cleanup_branch returns to trunk and deletes the failed branch."""
    checkout = _cloned_repo(tmp_path, monkeypatch, "trunk")
    monkeypatch.setattr(implement_issue, "cfg", _test_cfg(default_branch="trunk"))
    branch = create_branch({"number": 1, "title": "x"}, repo_dir=checkout)

    implement_issue.cleanup_branch(branch, checkout)

    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout) == "trunk"
    assert _git("branch", "--list", branch, cwd=checkout) == ""


def test_implement_issue_has_no_hardcoded_main_branch():
    """The default branch comes from the config helpers, never a literal in this module."""
    source = Path(implement_issue.__file__).read_text()
    assert "origin/main" not in source

    offenders = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.List) or not node.elts:
            continue
        first = node.elts[0]
        if not (isinstance(first, ast.Constant) and first.value in ("git", "gh")):
            continue
        offenders += [
            node.lineno
            for elt in node.elts
            if isinstance(elt, ast.Constant) and elt.value == "main"
        ]
    assert offenders == []

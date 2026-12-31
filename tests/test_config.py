from __future__ import annotations

import ast
import hashlib
import re
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from autoloop.config import (
    AutoLoopConfig,
    RepoConfigError,
    RepoContext,
    default_branch_name,
    default_branch_ref,
    exit_on_config_error,
    load_config,
    repo_problem,
    touches_protected_path,
    verify_implementation,
)


def test_load_from_toml(autoloop_toml, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
        "AUTOLOOP_TRIAGE_TIMEOUT",
        "AUTOLOOP_TEST_TIMEOUT",
        "AUTOLOOP_MAX_RETRIES",
        "AUTOLOOP_REPO",
    ):
        monkeypatch.delenv(var, raising=False)

    config = load_config(autoloop_toml)

    assert config.repo == "acme-corp/widget"
    assert config.triage_model == "haiku"
    assert config.impl_model == "opus"
    assert config.impl_timeout == 600
    assert config.triage_timeout == 45
    assert config.test_timeout == 60
    assert config.pr_reviewer == "review-bot"
    assert config.max_retries == 5
    assert config.tree_truncation == 2000
    assert config.diff_truncation == 6000
    assert config.error_truncation == 1500
    assert config.spec_truncation == 3000
    assert config.verify_cmd == "echo ok"
    assert config.lint_command == "echo lint"
    assert config.max_story_points == 3
    assert config.triage_labels == ["ready", "blocked"]


def test_load_config_sets_project_dir_from_config_path(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)

    subdir = tmp_path / "nested" / "project"
    subdir.mkdir(parents=True)
    toml_path = subdir / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')

    config = load_config(toml_path)
    assert config.project_dir == str(subdir.resolve())


def test_partial_toml_keeps_defaults(tmp_path, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
    ):
        monkeypatch.delenv(var, raising=False)

    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\ntriage_model = "haiku"\n')

    config = load_config(toml_path)

    assert config.triage_model == "haiku"
    assert config.impl_model == "claude-opus-5-6"
    assert config.impl_timeout == 1800
    assert config.verify_cmd == "uv run pytest"
    assert config.lint_command == ""
    assert config.max_story_points == 5
    assert len(config.triage_labels) == 8
    assert "review-queue" in config.triage_labels
    assert "external" in config.triage_labels


def test_env_var_overrides_toml(autoloop_toml, monkeypatch):
    monkeypatch.setenv("AUTOLOOP_TRIAGE_MODEL", "sonnet")
    monkeypatch.setenv("AUTOLOOP_TIMEOUT", "1200")
    monkeypatch.delenv("AUTOLOOP_IMPL_MODEL", raising=False)
    monkeypatch.delenv("AUTOLOOP_REVIEWER", raising=False)
    monkeypatch.delenv("AUTOLOOP_TRIAGE_TIMEOUT", raising=False)
    monkeypatch.delenv("AUTOLOOP_TEST_TIMEOUT", raising=False)
    monkeypatch.delenv("AUTOLOOP_MAX_RETRIES", raising=False)
    monkeypatch.delenv("AUTOLOOP_REPO", raising=False)

    config = load_config(autoloop_toml)

    assert config.triage_model == "sonnet"
    assert config.impl_timeout == 1200
    assert config.impl_model == "opus"


def test_env_var_overrides_all_mapped_fields(autoloop_toml, monkeypatch):
    monkeypatch.setenv("AUTOLOOP_TRIAGE_MODEL", "env-triage")
    monkeypatch.setenv("AUTOLOOP_IMPL_MODEL", "env-impl")
    monkeypatch.setenv("AUTOLOOP_TIMEOUT", "999")
    monkeypatch.setenv("AUTOLOOP_TRIAGE_TIMEOUT", "30")
    monkeypatch.setenv("AUTOLOOP_TEST_TIMEOUT", "15")
    monkeypatch.setenv("AUTOLOOP_REVIEWER", "env-reviewer")
    monkeypatch.setenv("AUTOLOOP_MAX_RETRIES", "7")
    monkeypatch.setenv("AUTOLOOP_MAX_STORY_POINTS", "5")
    monkeypatch.setenv("AUTOLOOP_REPO", "env-org/env-repo")

    config = load_config(autoloop_toml)

    assert config.triage_model == "env-triage"
    assert config.impl_model == "env-impl"
    assert config.impl_timeout == 999
    assert config.triage_timeout == 30
    assert config.test_timeout == 15
    assert config.pr_reviewer == "env-reviewer"
    assert config.max_retries == 7
    assert config.max_story_points == 5
    assert config.repo == "env-org/env-repo"


def test_missing_toml_raises(tmp_path):
    with pytest.raises(FileNotFoundError, match="Run autoloop from the folder that has it"):
        load_config(tmp_path / "nonexistent.toml")


def test_missing_toml_error_includes_path(tmp_path):
    missing = tmp_path / "absent.toml"
    with pytest.raises(FileNotFoundError, match=str(missing)):
        load_config(missing)


# --- repo is required ---

REPO_NOT_SET = 'repo is not set in autoloop.toml. Add repo = "owner/name", or run autoloop setup.'


def test_defaults_name_no_repo_or_person():
    config = AutoLoopConfig()
    assert config.repo == ""
    assert config.pr_reviewer == ""


@pytest.mark.parametrize("toml", ['verify_cmd = "true"\n', 'repo = ""\n'], ids=["missing", "empty"])
def test_config_without_repo_is_refused(tmp_path, monkeypatch, toml):
    monkeypatch.delenv("AUTOLOOP_REPO", raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(toml)
    with pytest.raises(RepoConfigError) as exc:
        load_config(toml_path)
    assert str(exc.value) == REPO_NOT_SET


@pytest.mark.parametrize(
    ("toml_value", "shown"),
    [
        ('"fox"', "'fox'"),
        ('"über — fox/app"', "'über — fox/app'"),
        ('"über/app"', "'über/app'"),
        ('"example/fox/app"', "'example/fox/app'"),
        ('"https://github.com/example/fox"', "'https://github.com/example/fox'"),
        ('"example/"', "'example/'"),
        ('"example/fox\\n"', r"'example/fox\n'"),
        ("5", "5"),
    ],
)
def test_repo_in_another_form_is_refused(tmp_path, monkeypatch, toml_value, shown):
    monkeypatch.delenv("AUTOLOOP_REPO", raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(f"repo = {toml_value}\n", encoding="utf-8")
    with pytest.raises(RepoConfigError) as exc:
        load_config(toml_path)
    assert 'repo must be "owner/name"' in str(exc.value)
    assert shown in str(exc.value)


@pytest.mark.parametrize("toml", ["", 'repo = ""\n', 'repo = "fox"\n', 'repo = "über — fox/app"\n'])
def test_env_var_supplies_the_repo(tmp_path, monkeypatch, toml):
    monkeypatch.setenv("AUTOLOOP_REPO", "example/fox")
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(toml, encoding="utf-8")
    assert load_config(toml_path).repo == "example/fox"


def test_invalid_env_var_is_refused(autoloop_toml, monkeypatch):
    monkeypatch.setenv("AUTOLOOP_REPO", "fox")
    with pytest.raises(RepoConfigError, match="AUTOLOOP_REPO sets it to 'fox'"):
        load_config(autoloop_toml)


def test_repo_is_not_checked_on_request(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOLOOP_REPO", raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('verify_cmd = "true"\n')
    config = load_config(toml_path, require_repo=False)
    assert (config.repo, config.verify_cmd) == ("", "true")


@pytest.mark.parametrize("repo", ["example/fox", "Example-1/fox_app.js", "e/.github"])
def test_repo_problem_accepts_owner_name(repo):
    assert repo_problem(repo) == ""


def test_exit_on_config_error_prints_only_the_message(capsys):
    with pytest.raises(SystemExit) as exc, exit_on_config_error():
        raise RepoConfigError(REPO_NOT_SET)
    assert exc.value.code == 1
    assert capsys.readouterr() == ("", f"{REPO_NOT_SET}\n")


def test_exit_on_config_error_leaves_other_errors_alone():
    with pytest.raises(ValueError, match="something else"), exit_on_config_error():
        raise ValueError("something else")


def test_verify_implementation_passing_command():
    config = AutoLoopConfig(verify_cmd="true")
    assert verify_implementation(config) == 0


def test_verify_implementation_failing_command():
    config = AutoLoopConfig(verify_cmd="false")
    result = verify_implementation(config)
    assert result != 0


def test_verify_implementation_specific_exit_code():
    config = AutoLoopConfig(verify_cmd="exit 42")
    assert verify_implementation(config) == 42


def test_verify_implementation_uses_config_verify_cmd():
    config = AutoLoopConfig(verify_cmd="echo hello")
    assert verify_implementation(config) == 0


def test_touches_protected_path_match():
    assert touches_protected_path(["autoloop/config.py"], ["autoloop/"]) is True


def test_touches_protected_path_no_match():
    assert touches_protected_path(["src/patina/cli.py"], ["autoloop/"]) is False


def test_touches_protected_path_exact_file():
    assert touches_protected_path(["autoloop.toml"], ["autoloop.toml"]) is True


def test_touches_protected_path_empty_files():
    assert touches_protected_path([], ["autoloop/"]) is False


def test_touches_protected_path_multiple_protected():
    assert touches_protected_path(["scripts/demo.py"], ["autoloop/", "autoloop.toml"]) is False
    assert (
        touches_protected_path(["autoloop.toml", "src/main.py"], ["autoloop/", "autoloop.toml"])
        is True
    )


def test_lint_command_defaults_to_empty():
    config = AutoLoopConfig()
    assert config.lint_command == ""


def test_lint_command_loaded_from_toml(autoloop_toml, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
        "AUTOLOOP_TRIAGE_TIMEOUT",
        "AUTOLOOP_TEST_TIMEOUT",
        "AUTOLOOP_MAX_RETRIES",
        "AUTOLOOP_REPO",
    ):
        monkeypatch.delenv(var, raising=False)
    config = load_config(autoloop_toml)
    assert config.lint_command == "echo lint"


def test_test_pattern_default():
    config = AutoLoopConfig()
    assert config.test_pattern == "tests/*.py"


def test_test_pattern_loaded_from_toml(tmp_path, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
    ):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\ntest_pattern = "src/**/*.test.ts"\n')
    config = load_config(toml_path)
    assert config.test_pattern == "src/**/*.test.ts"


def test_test_pattern_empty_from_toml(tmp_path, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
    ):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\ntest_pattern = ""\n')
    config = load_config(toml_path)
    assert config.test_pattern == ""


def test_review_model_defaults_to_impl_model(tmp_path, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
    ):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\nimpl_model = "claude-sonnet-4-6"\n')
    config = load_config(toml_path)
    assert config.review_model == "claude-sonnet-4-6"


def test_review_model_explicit_value_preserved(tmp_path, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
    ):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(
        'repo = "acme-corp/widget"\nimpl_model = "opus"\nreview_model = "sonnet"\n'
    )
    config = load_config(toml_path)
    assert config.review_model == "sonnet"
    assert config.impl_model == "opus"


def test_review_model_defaults_to_dataclass_impl_model(tmp_path, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
    ):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    config = load_config(toml_path)
    assert config.review_model == config.impl_model
    assert config.review_model == "claude-opus-5-6"


def test_test_gate_skip_types_default():
    config = AutoLoopConfig()
    assert config.test_gate_skip_types == ["refactor", "docs", "chore"]


def test_test_gate_skip_types_custom_from_toml(tmp_path, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
    ):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\ntest_gate_skip_types = ["docs"]\n')
    config = load_config(toml_path)
    assert config.test_gate_skip_types == ["docs"]


def test_test_integrity_guard_default():
    config = AutoLoopConfig()
    assert config.test_integrity_guard is False


def test_test_integrity_guard_from_toml(tmp_path, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
    ):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\ntest_integrity_guard = true\n')
    config = load_config(toml_path)
    assert config.test_integrity_guard is True


def test_test_integrity_patterns_default():
    config = AutoLoopConfig()
    assert config.test_integrity_patterns == ["pytest.mark.skip", "pytest.mark.xfail"]


def test_test_integrity_patterns_from_toml(tmp_path, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
    ):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\ntest_integrity_patterns = ["unittest.skip"]\n')
    config = load_config(toml_path)
    assert config.test_integrity_patterns == ["unittest.skip"]


# --- implement.isolation config field ---


def test_implement_isolation_default():
    config = AutoLoopConfig()
    assert config.implement_isolation == "worktree"


def test_implement_isolation_omitted_yields_worktree(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    config = load_config(toml_path)
    assert config.implement_isolation == "worktree"


def test_implement_isolation_worktree_from_toml(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n[implement]\nisolation = "worktree"\n')
    config = load_config(toml_path)
    assert config.implement_isolation == "worktree"


def test_implement_isolation_off_explicit(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n[implement]\nisolation = "off"\n')
    config = load_config(toml_path)
    assert config.implement_isolation == "off"


def test_implement_isolation_invalid_raises(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('[implement]\nisolation = "docker"\n')
    with pytest.raises(ValueError, match="must be 'off' or 'worktree'"):
        load_config(toml_path)


# --- mutation.* config fields ---

MUTATION_FIELDS = (
    "mutation_mode",
    "mutation_test_cmd",
    "mutation_targeted_cmd",
    "mutation_max_mutants",
    "mutation_timeout",
    "mutation_threshold",
    "mutation_memory_limit",
    "mutation_workers",
)


def test_mutation_defaults_without_mutation_table(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    config = load_config(toml_path)
    assert config.mutation_mode == ""
    assert config.mutation_test_cmd == ""
    assert config.mutation_threshold == 0
    assert config.mutation_max_mutants == 20
    assert config.mutation_timeout == 120
    assert config.mutation_memory_limit == 4096


def test_mutation_all_keys_from_toml(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(
        'repo = "acme-corp/widget"\n'
        "[mutation]\n"
        'mode = "changed-lines"\n'
        'test_cmd = "pytest -x"\n'
        "max_mutants = 5\n"
        "timeout = 30\n"
        "threshold = 60\n"
    )
    config = load_config(toml_path)
    assert config.mutation_mode == "changed-lines"
    assert config.mutation_test_cmd == "pytest -x"
    assert config.mutation_max_mutants == 5
    assert config.mutation_timeout == 30
    assert config.mutation_threshold == 60


def test_mutation_partial_table_keeps_other_defaults(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n[mutation]\nmode = "changed-lines"\n')
    config = load_config(toml_path)
    defaults = AutoLoopConfig()
    assert config.mutation_mode == "changed-lines"
    assert config.mutation_test_cmd == defaults.mutation_test_cmd
    assert config.mutation_max_mutants == defaults.mutation_max_mutants
    assert config.mutation_timeout == defaults.mutation_timeout
    assert config.mutation_threshold == defaults.mutation_threshold
    assert config.mutation_memory_limit == defaults.mutation_memory_limit


def test_mutation_dataclass_defaults_match_loader(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    loaded = load_config(toml_path)
    direct = AutoLoopConfig()
    for name in MUTATION_FIELDS:
        assert getattr(direct, name) == getattr(loaded, name), name


def test_mutation_invalid_mode_raises(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('[mutation]\nmode = "all-lines"\n')
    with pytest.raises(ValueError, match="must be empty or 'changed-lines'"):
        load_config(toml_path)


@pytest.mark.parametrize("limit", [0, 1, 512, 8192])
def test_mutation_memory_limit_loads_unchanged(tmp_path, limit):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(f'repo = "acme-corp/widget"\n[mutation]\nmemory_limit = {limit}\n')
    assert load_config(toml_path).mutation_memory_limit == limit


def test_mutation_negative_memory_limit_raises(tmp_path):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text("[mutation]\nmemory_limit = -1\n")
    with pytest.raises(ValueError, match=r"mutation\.memory_limit"):
        load_config(toml_path)


@pytest.mark.parametrize(
    "toml",
    ['repo = "acme-corp/widget"\n', 'repo = "acme-corp/widget"\n[mutation]\ntimeout = 30\n'],
    ids=["no-table", "table-without-workers"],
)
def test_mutation_workers_defaults_to_one(tmp_path, toml):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(toml)
    assert load_config(toml_path).mutation_workers == 1


@pytest.mark.parametrize("workers", [1, 4])
def test_mutation_workers_loads_unchanged(tmp_path, workers):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(f'repo = "acme-corp/widget"\n[mutation]\nworkers = {workers}\n')
    assert load_config(toml_path).mutation_workers == workers


@pytest.mark.parametrize("workers", ["0", "-1", '"4"', "2.0", "2.5", "true", "false"])
def test_mutation_invalid_workers_raises(tmp_path, workers):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(f'repo = "acme-corp/widget"\n[mutation]\nworkers = {workers}\n')
    with pytest.raises(ValueError, match=r"mutation\.workers must be an integer of 1 or more"):
        load_config(toml_path)


def test_mutation_several_workers_need_a_memory_limit(tmp_path):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text("[mutation]\nworkers = 2\nmemory_limit = 0\n")
    with pytest.raises(ValueError, match="needs a memory limit") as excinfo:
        load_config(toml_path)
    assert "mutation.workers" in str(excinfo.value)
    assert "mutation.memory_limit" in str(excinfo.value)


def test_mutation_one_worker_loads_without_a_memory_limit(tmp_path):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n[mutation]\nworkers = 1\nmemory_limit = 0\n')
    config = load_config(toml_path)
    assert config.mutation_workers == 1
    assert config.mutation_memory_limit == 0


def test_docs_describes_mutation_workers():
    settings = (Path(__file__).parent.parent / "docs" / "settings.md").read_text(encoding="utf-8")
    rows = [line for line in settings.splitlines() if line.startswith("| `mutation.workers` |")]
    assert len(rows) == 1
    for text in ("| `1` |", "integer of 1 or more", "`mutation.memory_limit`"):
        assert text in rows[0], text
    assert "no effect yet" not in rows[0]
    page = (Path(__file__).parent.parent / "docs" / "mutation-tests.md").read_text(encoding="utf-8")
    section = page.split("## Choosing `mutation.workers`")[1].split("\n## ")[0]
    for text in ("75% of the available memory", "50% of the physical memory", "only now and then"):
        assert text in section, text


def test_docs_describes_mutation_memory_limit():
    settings = (Path(__file__).parent.parent / "docs" / "settings.md").read_text(encoding="utf-8")
    rows = [
        line for line in settings.splitlines() if line.startswith("| `mutation.memory_limit` |")
    ]
    assert len(rows) == 1
    for text in ("| `4096` |", "MB", "`0` turns the limit off", "between polls", "own session"):
        assert text in rows[0], text


@pytest.mark.parametrize("command", ["", "pytest -q -x {files}"])
def test_mutation_targeted_cmd(tmp_path, command):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(f'repo = "acme-corp/widget"\n[mutation]\ntargeted_cmd = "{command}"\n')
    assert load_config(toml_path).mutation_targeted_cmd == command


def test_mutation_targeted_cmd_needs_files(tmp_path):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n[mutation]\ntargeted_cmd = "pytest -q"\n')
    with pytest.raises(ValueError, match=r"mutation.targeted_cmd must contain \{files\}"):
        load_config(toml_path)


def test_docs_documents_mutation_keys():
    settings = (Path(__file__).parent.parent / "docs" / "settings.md").read_text()
    for key in ("mode", "test_cmd", "targeted_cmd", "max_mutants", "timeout", "threshold"):
        assert f"`mutation.{key}`" in settings, key


# --- context_paths / context_truncation config fields ---


def test_context_fields_default_without_toml_keys(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    config = load_config(toml_path)
    assert config.context_paths == []
    assert config.context_truncation == 4000
    assert config.context_truncation == AutoLoopConfig().context_truncation


def test_context_fields_from_toml(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(
        'repo = "acme-corp/widget"\n'
        'context_paths = ["docs/specs/*.md", "docs/adr/"]\ncontext_truncation = 1500\n'
    )
    config = load_config(toml_path)
    assert config.context_paths == ["docs/specs/*.md", "docs/adr/"]
    assert config.context_truncation == 1500


def test_context_paths_default_not_shared():
    a = AutoLoopConfig()
    a.context_paths.append("docs/**")
    assert AutoLoopConfig().context_paths == []


def test_tree_paths_default_and_from_toml(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    assert load_config(toml_path).tree_paths == []
    toml_path.write_text('repo = "acme-corp/widget"\ntree_paths = ["app/", "lib/"]\n')
    assert load_config(toml_path).tree_paths == ["app/", "lib/"]


def test_tree_paths_default_not_shared():
    a = AutoLoopConfig()
    a.tree_paths.append("app/")
    assert AutoLoopConfig().tree_paths == []


def test_docs_documents_tree_paths():
    settings = (Path(__file__).parent.parent / "docs" / "settings.md").read_text()
    assert "| `tree_paths` | `[]`" in settings


def test_docs_documents_context_keys():
    settings = (Path(__file__).parent.parent / "docs" / "settings.md").read_text()
    assert "| `context_paths` | `[]`" in settings
    assert "| `context_truncation` | `4000`" in settings


def test_protected_paths_default():
    config = AutoLoopConfig()
    assert config.protected_paths == ["autoloop/"]


def test_protected_paths_loaded_from_toml(tmp_path, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
    ):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(
        'repo = "acme-corp/widget"\nprotected_paths = ["autoloop/", "autoloop.toml", ".github/"]\n'
    )
    config = load_config(toml_path)
    assert config.protected_paths == ["autoloop/", "autoloop.toml", ".github/"]


def test_max_pr_review_rounds_default():
    config = AutoLoopConfig()
    assert config.max_pr_review_rounds == 3


def test_max_pr_review_rounds_loaded_from_toml(tmp_path, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
    ):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\nmax_pr_review_rounds = 7\n')
    config = load_config(toml_path)
    assert config.max_pr_review_rounds == 7


@pytest.mark.parametrize("value", [0, -1])
def test_max_pr_review_rounds_below_one_refused(tmp_path, value):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(f"max_pr_review_rounds = {value}\n")
    with pytest.raises(ValueError, match=f"max_pr_review_rounds must be at least 1, got {value}"):
        load_config(toml_path)


def test_max_pr_review_rounds_one_accepted(tmp_path):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\nmax_pr_review_rounds = 1\n')
    assert load_config(toml_path).max_pr_review_rounds == 1


def test_max_pr_review_rounds_omitted_uses_default(tmp_path, monkeypatch):
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
    ):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    config = load_config(toml_path)
    assert config.max_pr_review_rounds == 3


def test_no_default_config_path_at_module_scope():
    """DEFAULT_CONFIG_PATH must not exist as a module-level constant in config.py."""
    import autoloop.config as mod

    source = ast.parse(open(mod.__file__).read())
    names = {
        target.id
        for node in ast.walk(source)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert "DEFAULT_CONFIG_PATH" not in names


def test_no_repo_dir_assigned_at_module_scope():
    """REPO_DIR must not be assigned via Path.cwd() at module scope."""
    import autoloop.config as mod

    source = ast.parse(open(mod.__file__).read())
    names = {
        target.id
        for node in ast.walk(source)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert "REPO_DIR" not in names


def test_load_config_resolves_from_cwd(tmp_path, monkeypatch):
    """load_config() without a path loads autoloop.toml from the current directory."""
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
    ):
        monkeypatch.delenv(var, raising=False)
    toml = tmp_path / "autoloop.toml"
    toml.write_text('repo = "cwd-org/cwd-repo"\n')
    monkeypatch.chdir(tmp_path)

    config = load_config()
    assert config.repo == "cwd-org/cwd-repo"
    assert config.project_dir == str(tmp_path.resolve())


def test_load_config_no_path_missing_toml(tmp_path, monkeypatch):
    """load_config() raises FileNotFoundError when cwd has no autoloop.toml."""
    monkeypatch.chdir(tmp_path)
    with pytest.raises(FileNotFoundError, match="Run autoloop from the folder that has it"):
        load_config()


# --- auto_merge boolean flag ---


def test_auto_merge_default_false():
    config = AutoLoopConfig()
    assert config.auto_merge is False


def test_auto_merge_omitted_yields_false(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    config = load_config(toml_path)
    assert config.auto_merge is False


def test_auto_merge_true_from_toml(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\nauto_merge = true\n')
    config = load_config(toml_path)
    assert config.auto_merge is True


def test_auto_merge_block_labels_default_empty(tmp_path):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    assert load_config(toml_path).auto_merge_block_labels == []


def test_auto_merge_block_labels_from_toml(tmp_path):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(
        'repo = "acme-corp/widget"\nauto_merge_block_labels = ["needs-owner-review", "on-hold"]\n'
    )
    assert load_config(toml_path).auto_merge_block_labels == ["needs-owner-review", "on-hold"]


@pytest.mark.parametrize("value", ['"needs-owner-review"', "[1]", "true"])
def test_auto_merge_block_labels_rejects_non_list_of_strings(tmp_path, value):
    """A bare string must not turn into single letters that block nothing."""
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(f"auto_merge_block_labels = {value}\n")
    with pytest.raises(ValueError, match="auto_merge_block_labels must be a list"):
        load_config(toml_path)


# --- upgrade.skip ---


def test_upgrade_skip_default_empty(tmp_path):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    assert load_config(toml_path).upgrade_skip == []


def test_upgrade_skip_from_toml(tmp_path):
    """The names aren't checked here, so an unknown one doesn't break other commands."""
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(
        'repo = "acme-corp/widget"\n[upgrade]\nskip = ["git-rm-rule", "other-step"]\n'
    )
    assert load_config(toml_path).upgrade_skip == ["git-rm-rule", "other-step"]


@pytest.mark.parametrize("value", ['"git-rm-rule"', "[1]", "true"])
def test_upgrade_skip_rejects_non_list_of_strings(tmp_path, value):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(f"[upgrade]\nskip = {value}\n")
    with pytest.raises(ValueError, match=r"upgrade\.skip must be a list of step names"):
        load_config(toml_path)


def test_upgrade_must_be_a_table(tmp_path):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('upgrade = "git-rm-rule"\n')
    with pytest.raises(ValueError, match="upgrade must be a table"):
        load_config(toml_path)


def test_docs_documents_upgrade_skip():
    settings = (Path(__file__).parent.parent / "docs" / "settings.md").read_text()
    assert "| `upgrade.skip` | `[]` (list of strings) |" in settings


# --- auto-merge gate config fields ---


def test_auto_merge_success_threshold_default():
    config = AutoLoopConfig()
    assert config.auto_merge_success_threshold == 0.90


def test_auto_merge_volume_floor_default():
    config = AutoLoopConfig()
    assert config.auto_merge_volume_floor == 10


def test_eval_min_n_default():
    config = AutoLoopConfig()
    assert config.eval_min_n == 20


def test_eval_min_n_from_toml(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\neval_min_n = 5\n')
    config = load_config(toml_path)
    assert config.eval_min_n == 5


# --- eval.fixup_window_days / eval.fixup_ignore config fields ---


def test_fixup_defaults():
    config = AutoLoopConfig()
    assert config.fixup_window_days == 7
    assert config.fixup_ignore == []


def test_fixup_ignore_default_not_shared():
    a = AutoLoopConfig()
    b = AutoLoopConfig()
    assert a.fixup_ignore is not b.fixup_ignore
    a.fixup_ignore.append("docs/**")
    assert b.fixup_ignore == []


def test_fixup_fields_from_toml(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(
        'repo = "acme-corp/widget"\n'
        '[eval]\nfixup_window_days = 14\nfixup_ignore = ["docs/**", "*.lock"]\n'
    )
    config = load_config(toml_path)
    assert config.fixup_window_days == 14
    assert config.fixup_ignore == ["docs/**", "*.lock"]


def test_fixup_fields_absent_from_eval_section_yield_defaults(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "example-org/example-repo"\n\n[eval]\n')
    config = load_config(toml_path)
    assert config.fixup_window_days == 7
    assert config.fixup_ignore == []


def test_module_prefixes_default_empty():
    assert AutoLoopConfig().module_prefixes == []


def test_module_prefixes_from_toml(tmp_path):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(
        'repo = "acme-corp/widget"\n[eval]\nmodule_prefixes = ["api/", "worker/", "shared/"]\n'
    )
    config = load_config(toml_path)
    assert config.module_prefixes == ["api/", "worker/", "shared/"]


def test_module_prefixes_absent_from_toml_yields_empty(tmp_path):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "example-org/example-repo"\n\n[eval]\nfixup_window_days = 3\n')
    assert load_config(toml_path).module_prefixes == []


def test_fixup_fields_no_eval_section_yield_defaults(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "example-org/example-repo"\n')
    config = load_config(toml_path)
    assert config.fixup_window_days == 7
    assert config.fixup_ignore == []


def test_auto_merge_promotion_level_default():
    config = AutoLoopConfig()
    assert config.auto_merge_promotion_level == "module"


def test_auto_merge_success_threshold_from_toml(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\nauto_merge_success_threshold = 0.95\n')
    config = load_config(toml_path)
    assert config.auto_merge_success_threshold == 0.95


def test_auto_merge_volume_floor_from_toml(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\nauto_merge_volume_floor = 25\n')
    config = load_config(toml_path)
    assert config.auto_merge_volume_floor == 25


def test_auto_merge_promotion_level_repo(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\nauto_merge_promotion_level = "repo"\n')
    config = load_config(toml_path)
    assert config.auto_merge_promotion_level == "repo"


def test_auto_merge_promotion_level_invalid(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('auto_merge_promotion_level = "invalid"\n')
    with pytest.raises(ValueError, match="must be 'repo' or 'module'"):
        load_config(toml_path)


# --- jev config block ---


def test_jev_defaults():
    config = AutoLoopConfig()
    assert config.jev_mode == "off"
    assert config.jev_api_key_env == "OPENROUTER_API_KEY"
    assert config.jev_model == "typesafe/jev-1.13"
    assert config.jev_timeout_seconds == 10
    assert config.jev_gate_low == 0.15
    assert config.jev_gate_high == 0.85


def test_jev_absent_block_yields_defaults(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT", "JEV_MODE"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    config = load_config(toml_path)
    assert config.jev_mode == "off"
    assert config.jev_api_key_env == "OPENROUTER_API_KEY"
    assert config.jev_model == "typesafe/jev-1.13"
    assert config.jev_timeout_seconds == 10
    assert config.jev_gate_low == 0.15
    assert config.jev_gate_high == 0.85


def test_jev_full_block_from_toml(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT", "JEV_MODE"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(
        'repo = "acme-corp/widget"\n'
        "\n"
        "[jev]\n"
        'mode = "shadow"\n'
        'api_key_env = "CUSTOM_KEY"\n'
        'model = "custom/model-2.0"\n'
        "timeout_seconds = 30\n"
        "gate_low = 0.20\n"
        "gate_high = 0.90\n"
    )
    config = load_config(toml_path)
    assert config.jev_mode == "shadow"
    assert config.jev_api_key_env == "CUSTOM_KEY"
    assert config.jev_model == "custom/model-2.0"
    assert config.jev_timeout_seconds == 30
    assert config.jev_gate_low == 0.20
    assert config.jev_gate_high == 0.90


def test_jev_band_defaults_match_jev_module_constants():
    """Regression for #490: config and jev.triage/should_auto_merge defaults must agree."""
    from autoloop.jev import GATE_HIGH, GATE_LOW

    config = AutoLoopConfig()
    assert config.jev_gate_low == GATE_LOW
    assert config.jev_gate_high == GATE_HIGH


def _load_jev_toml(tmp_path, monkeypatch, body: str) -> AutoLoopConfig:
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT", "JEV_MODE"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n\n' + body)
    return load_config(toml_path)


def test_jev_bands_defaults():
    config = AutoLoopConfig()
    assert config.jev_gate_low == 0.15
    assert config.jev_gate_high == 0.85
    assert config.jev_bands == {"triage": {"needs_decomposition": {"low": 0.35}}}
    assert config.jev_band("triage", "needs_decomposition") == (0.35, 0.85)
    assert config.jev_band("triage", "well_formed") == (0.15, 0.85)
    assert config.jev_band("auto-merge", "meets_acceptance_criteria") == (0.15, 0.85)


def test_jev_bands_default_is_a_copy():
    """Mutating one config's bands must not leak into DEFAULT_BANDS or another config."""
    from autoloop.jev import DEFAULT_BANDS

    a = AutoLoopConfig()
    a.jev_bands["triage"]["needs_decomposition"]["low"] = 0.5
    assert DEFAULT_BANDS["triage"]["needs_decomposition"]["low"] == 0.35
    assert AutoLoopConfig().jev_band("triage", "needs_decomposition") == (0.35, 0.85)


def test_jev_bands_absent_block_keeps_defaults(tmp_path, monkeypatch):
    config = _load_jev_toml(tmp_path, monkeypatch, '[jev]\nmode = "shadow"\n')
    assert config.jev_band("triage", "needs_decomposition") == (0.35, 0.85)
    assert config.jev_band("triage", "well_formed") == (0.15, 0.85)


def test_jev_bands_low_override_from_toml(tmp_path, monkeypatch):
    config = _load_jev_toml(
        tmp_path, monkeypatch, "[jev.bands.triage.needs_decomposition]\nlow = 0.35\n"
    )
    assert config.jev_bands["triage"]["needs_decomposition"] == {"low": 0.35}
    assert config.jev_band("triage", "needs_decomposition") == (0.35, config.jev_gate_high)


def test_jev_bands_high_only_falls_back_to_gate_low(tmp_path, monkeypatch):
    config = _load_jev_toml(
        tmp_path,
        monkeypatch,
        "[jev]\ngate_low = 0.10\ngate_high = 0.90\n\n"
        "[jev.bands.auto-merge.meets_acceptance_criteria]\nhigh = 0.75\n",
    )
    assert config.jev_band("auto-merge", "meets_acceptance_criteria") == (0.10, 0.75)
    assert config.jev_band("triage", "well_formed") == (0.10, 0.90)


def test_jev_bands_empty_table_falls_back_to_gate(tmp_path, monkeypatch):
    config = _load_jev_toml(tmp_path, monkeypatch, "[jev.bands.triage.needs_decomposition]\n")
    assert config.jev_band("triage", "needs_decomposition") == (
        config.jev_gate_low,
        config.jev_gate_high,
    )


def test_jev_bands_key_not_warned_as_unexpected(tmp_path, monkeypatch, capsys):
    _load_jev_toml(tmp_path, monkeypatch, "[jev.bands.triage.well_formed]\nlow = 0.2\n")
    assert "bands" not in capsys.readouterr().err


def test_jev_bands_unknown_point_raises(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="jev.bands.review"):
        _load_jev_toml(tmp_path, monkeypatch, "[jev.bands.review.well_formed]\nlow = 0.2\n")


def test_jev_bands_unknown_probability_raises(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="jev.bands.triage.is_spam"):
        _load_jev_toml(tmp_path, monkeypatch, "[jev.bands.triage.is_spam]\nlow = 0.2\n")


def test_jev_bands_probability_from_other_point_raises(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="jev.bands.auto-merge.well_formed"):
        _load_jev_toml(tmp_path, monkeypatch, "[jev.bands.auto-merge.well_formed]\nlow = 0.2\n")


def test_jev_bands_unknown_edge_raises(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="lo"):
        _load_jev_toml(tmp_path, monkeypatch, "[jev.bands.triage.well_formed]\nlo = 0.2\n")


def test_parse_jev_bands_rejects_non_table():
    from autoloop.config import _parse_jev_bands

    with pytest.raises(ValueError, match="jev.bands.triage"):
        _parse_jev_bands({"triage": 0.3})
    with pytest.raises(ValueError, match="jev.bands.triage.well_formed"):
        _parse_jev_bands({"triage": {"well_formed": 0.3}})


def test_jev_endpoint_field_removed():
    """jev_endpoint was a dead config field (never read by jev.py); it must not exist."""
    config = AutoLoopConfig()
    assert not hasattr(config, "jev_endpoint")


def test_jev_endpoint_toml_key_ignored(tmp_path, monkeypatch):
    """A [jev] endpoint key in TOML must not set any attribute on the config."""
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT", "JEV_MODE"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n[jev]\nendpoint = "https://example.com/jev"\n')
    config = load_config(toml_path)
    assert not hasattr(config, "jev_endpoint")


def test_jev_mode_gate_valid(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT", "JEV_MODE"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n[jev]\nmode = "gate"\n')
    config = load_config(toml_path)
    assert config.jev_mode == "gate"


def test_jev_mode_invalid_raises(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT", "JEV_MODE"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('[jev]\nmode = "auto"\n')
    with pytest.raises(ValueError, match="got 'auto'"):
        load_config(toml_path)


def test_jev_mode_invalid_lists_accepted(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT", "JEV_MODE"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('[jev]\nmode = "bogus"\n')
    with pytest.raises(ValueError, match="'off', 'shadow', or 'gate'"):
        load_config(toml_path)


def test_jev_mode_env_var_override(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("JEV_MODE", "gate")
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n[jev]\nmode = "off"\n')
    config = load_config(toml_path)
    assert config.jev_mode == "gate"


def test_jev_mode_env_var_override_no_toml_block(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("JEV_MODE", "shadow")
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    config = load_config(toml_path)
    assert config.jev_mode == "shadow"


def test_jev_mode_env_var_invalid_raises(tmp_path, monkeypatch):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("JEV_MODE", "auto")
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    with pytest.raises(ValueError, match="got 'auto'"):
        load_config(toml_path)


# --- jev unexpected-key warning ---


def test_jev_unexpected_keys_warning(tmp_path, monkeypatch, capsys):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT", "JEV_MODE"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(
        'repo = "acme-corp/widget"\n'
        "\n"
        "[jev]\n"
        'mode = "off"\n'
        'triage_labels = ["ready"]\n'
        "some_other = 42\n"
    )
    load_config(toml_path)
    captured = capsys.readouterr()
    assert "Warning: unexpected key(s) in [jev]:" in captured.err
    assert "some_other" in captured.err
    assert "triage_labels" in captured.err


def test_jev_no_warning_for_valid_keys(tmp_path, monkeypatch, capsys):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT", "JEV_MODE"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text(
        'repo = "acme-corp/widget"\n\n[jev]\nmode = "shadow"\ntimeout_seconds = 30\n'
    )
    load_config(toml_path)
    captured = capsys.readouterr()
    assert captured.err == ""


def test_jev_model_key_not_warned_as_unexpected(tmp_path, monkeypatch, capsys):
    """Regression for #731: the documented model key worked but printed a warning."""
    config = _load_jev_toml(tmp_path, monkeypatch, '[jev]\nmodel = "example/model-1"\n')
    assert config.jev_model == "example/model-1"
    assert capsys.readouterr().err == ""


def test_jev_misspelled_model_key_still_warns(tmp_path, monkeypatch, capsys):
    config = _load_jev_toml(tmp_path, monkeypatch, '[jev]\nmodle = "example/model-1"\n')
    assert config.jev_model == AutoLoopConfig().jev_model
    assert capsys.readouterr().err == "Warning: unexpected key(s) in [jev]: modle\n"


def test_jev_documented_keys_load_without_warning(tmp_path, monkeypatch, capsys):
    """Every key in the settings table of docs/jev.md, set to its documented default."""
    page = (Path(__file__).resolve().parent.parent / "docs" / "jev.md").read_text(encoding="utf-8")
    settings = page.split("\n## Settings\n", 1)[1].split("\n## ", 1)[0]
    rows = re.findall(r"^\| `(\w+)` \| `([^`]+)` \|", settings, re.M)
    # A row the pattern doesn't match must fail here, not go unchecked.
    table_lines = [line for line in settings.splitlines() if line.startswith("|")]
    assert rows
    assert len(rows) == len(table_lines) - 2  # header and separator

    body = "[jev]\n" + "".join(f"{key} = {default}\n" for key, default in rows)
    _load_jev_toml(tmp_path, monkeypatch, body)
    assert capsys.readouterr().err == ""


def test_jev_no_warning_when_block_absent(tmp_path, monkeypatch, capsys):
    for var in ("AUTOLOOP_TRIAGE_MODEL", "AUTOLOOP_IMPL_MODEL", "AUTOLOOP_TIMEOUT", "JEV_MODE"):
        monkeypatch.delenv(var, raising=False)
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    load_config(toml_path)
    captured = capsys.readouterr()
    assert captured.err == ""


def test_triage_labels_from_repo_autoloop_toml(monkeypatch):
    """The repo's own autoloop.toml must parse triage_labels as a top-level key."""
    for var in (
        "AUTOLOOP_TRIAGE_MODEL",
        "AUTOLOOP_IMPL_MODEL",
        "AUTOLOOP_TIMEOUT",
        "AUTOLOOP_REVIEWER",
        "AUTOLOOP_TRIAGE_TIMEOUT",
        "AUTOLOOP_TEST_TIMEOUT",
        "AUTOLOOP_MAX_RETRIES",
        "AUTOLOOP_REPO",
        "JEV_MODE",
    ):
        monkeypatch.delenv(var, raising=False)

    repo_toml = Path(__file__).resolve().parent.parent / "autoloop.toml"
    config = load_config(repo_toml)
    assert "ready" in config.triage_labels
    assert "rejected" in config.triage_labels
    assert "needs-human" in config.triage_labels
    assert "review-queue" in config.triage_labels
    assert "external" in config.triage_labels
    assert "reserved" in config.triage_labels
    assert len(config.triage_labels) == 9


# --- RepoContext ---


def _mock_git_remote(url):
    """Return a side_effect for subprocess.run that fakes git remote get-url origin."""

    def side_effect(cmd, **kwargs):
        if cmd == ["git", "remote", "get-url", "origin"]:
            import subprocess

            result = subprocess.CompletedProcess(cmd, 0, stdout=url + "\n", stderr="")
            return result
        import subprocess

        return subprocess.run(cmd, **kwargs)

    return side_effect


def _mock_git_remote_fail():
    """Return a side_effect for subprocess.run that fakes a missing remote."""

    def side_effect(cmd, **kwargs):
        if cmd == ["git", "remote", "get-url", "origin"]:
            import subprocess

            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: no remote")
        import subprocess

        return subprocess.run(cmd, **kwargs)

    return side_effect


@pytest.fixture()
def fake_home(tmp_path):
    """Redirect Path.home() to a temp directory so RepoContext tests are isolated."""
    home = tmp_path / "fakehome"
    home.mkdir()
    with patch("autoloop.config.Path.home", return_value=home):
        yield home


def test_repo_context_attributes_with_remote(tmp_path, fake_home):
    remote_url = "https://github.com/acme-corp/widget.git"
    expected_hash = hashlib.sha256(remote_url.encode()).hexdigest()[:16]
    expected_data_dir = fake_home / ".autoloop" / expected_hash

    with patch("autoloop.config.subprocess.run", side_effect=_mock_git_remote(remote_url)):
        ctx = RepoContext(repo_dir=tmp_path)

    assert ctx.repo_dir == tmp_path.resolve()
    assert ctx.data_dir == expected_data_dir
    assert ctx.worktree_dir == expected_data_dir / "worktrees"


def test_repo_context_same_remote_same_data_dir(tmp_path, fake_home):
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    repo_b = tmp_path / "repo_b"
    repo_b.mkdir()
    remote_url = "https://github.com/acme-corp/widget.git"

    with patch("autoloop.config.subprocess.run", side_effect=_mock_git_remote(remote_url)):
        ctx_a = RepoContext(repo_dir=repo_a)
        ctx_b = RepoContext(repo_dir=repo_b)

    assert ctx_a.data_dir == ctx_b.data_dir
    assert ctx_a.repo_dir != ctx_b.repo_dir


def test_repo_context_different_remotes_different_data_dir(tmp_path, fake_home):
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    repo_b = tmp_path / "repo_b"
    repo_b.mkdir()

    with patch(
        "autoloop.config.subprocess.run",
        side_effect=_mock_git_remote("https://github.com/acme-corp/alpha.git"),
    ):
        ctx_a = RepoContext(repo_dir=repo_a)

    with patch(
        "autoloop.config.subprocess.run",
        side_effect=_mock_git_remote("https://github.com/acme-corp/beta.git"),
    ):
        ctx_b = RepoContext(repo_dir=repo_b)

    assert ctx_a.data_dir != ctx_b.data_dir


def test_repo_context_fallback_no_remote(tmp_path, fake_home):
    expected_hash = hashlib.sha256(str(tmp_path.resolve()).encode()).hexdigest()[:16]
    expected_data_dir = fake_home / ".autoloop" / expected_hash

    with patch("autoloop.config.subprocess.run", side_effect=_mock_git_remote_fail()):
        ctx = RepoContext(repo_dir=tmp_path)

    assert ctx.data_dir == expected_data_dir


def test_repo_context_migrates_run_history(tmp_path, fake_home):
    autoloop_dir = tmp_path / "autoloop"
    autoloop_dir.mkdir()
    (autoloop_dir / "run_history.jsonl").write_text("history data")
    remote_url = "https://github.com/acme-corp/widget.git"

    with patch("autoloop.config.subprocess.run", side_effect=_mock_git_remote(remote_url)):
        ctx = RepoContext(repo_dir=tmp_path)

    assert (ctx.data_dir / "run_history.jsonl").read_text() == "history data"
    assert (autoloop_dir / "run_history.jsonl").exists()


def test_repo_context_migrates_jev_decisions(tmp_path, fake_home):
    autoloop_dir = tmp_path / "autoloop"
    autoloop_dir.mkdir()
    (autoloop_dir / "jev_decisions.jsonl").write_text("decisions data")
    remote_url = "https://github.com/acme-corp/widget.git"

    with patch("autoloop.config.subprocess.run", side_effect=_mock_git_remote(remote_url)):
        ctx = RepoContext(repo_dir=tmp_path)

    assert (ctx.data_dir / "jev_decisions.jsonl").read_text() == "decisions data"
    assert (autoloop_dir / "jev_decisions.jsonl").exists()


def test_repo_context_no_migration_files(tmp_path, fake_home):
    remote_url = "https://github.com/acme-corp/widget.git"

    with patch("autoloop.config.subprocess.run", side_effect=_mock_git_remote(remote_url)):
        ctx = RepoContext(repo_dir=tmp_path)

    assert not (ctx.data_dir / "run_history.jsonl").exists()
    assert not (ctx.data_dir / "jev_decisions.jsonl").exists()


def test_repo_context_migration_idempotent(tmp_path, fake_home):
    autoloop_dir = tmp_path / "autoloop"
    autoloop_dir.mkdir()
    (autoloop_dir / "run_history.jsonl").write_text("original")
    remote_url = "https://github.com/acme-corp/widget.git"

    with patch("autoloop.config.subprocess.run", side_effect=_mock_git_remote(remote_url)):
        ctx1 = RepoContext(repo_dir=tmp_path)
        (autoloop_dir / "run_history.jsonl").write_text("modified after first migration")
        ctx2 = RepoContext(repo_dir=tmp_path)

    assert ctx1.data_dir == ctx2.data_dir
    assert (ctx2.data_dir / "run_history.jsonl").read_text() == "original"


def test_repo_context_migrates_both_files(tmp_path, fake_home):
    autoloop_dir = tmp_path / "autoloop"
    autoloop_dir.mkdir()
    (autoloop_dir / "run_history.jsonl").write_text("history")
    (autoloop_dir / "jev_decisions.jsonl").write_text("decisions")
    remote_url = "https://github.com/acme-corp/widget.git"

    with patch("autoloop.config.subprocess.run", side_effect=_mock_git_remote(remote_url)):
        ctx = RepoContext(repo_dir=tmp_path)

    assert (ctx.data_dir / "run_history.jsonl").read_text() == "history"
    assert (ctx.data_dir / "jev_decisions.jsonl").read_text() == "decisions"


def test_repo_context_no_remote_temp_path_no_spam_dir(tmp_path, fake_home):
    """RepoContext with no git remote and temp path must not create ~/.autoloop/ dir."""
    with patch("autoloop.config.subprocess.run", side_effect=_mock_git_remote_fail()):
        ctx = RepoContext(repo_dir=tmp_path)

    assert not ctx.data_dir.exists()
    autoloop_root = fake_home / ".autoloop"
    if autoloop_root.exists():
        children = list(autoloop_root.iterdir())
        assert children == [], f"Unexpected directories in ~/.autoloop/: {children}"


def test_repo_context_no_migration_no_mkdir(tmp_path, fake_home):
    """data_dir should not be created when there are no files to migrate."""
    remote_url = "https://github.com/acme-corp/widget.git"

    with patch("autoloop.config.subprocess.run", side_effect=_mock_git_remote(remote_url)):
        ctx = RepoContext(repo_dir=tmp_path)

    assert not ctx.data_dir.exists()


# --- default_branch config field and resolution helpers ---


def test_default_branch_from_toml(tmp_path):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\ndefault_branch = "trunk"\n')
    assert load_config(toml_path).default_branch == "trunk"


def test_default_branch_absent_from_toml_is_empty(tmp_path):
    toml_path = tmp_path / "autoloop.toml"
    toml_path.write_text('repo = "acme-corp/widget"\n')
    assert load_config(toml_path).default_branch == ""
    assert AutoLoopConfig().default_branch == ""


def test_default_branch_name_configured_skips_git():
    cfg = AutoLoopConfig(default_branch="trunk")
    with patch("autoloop.config.subprocess.run") as mock_run:
        assert default_branch_name(cfg) == "trunk"
        assert default_branch_ref(cfg) == "origin/trunk"
    mock_run.assert_not_called()


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, check=True)


def _make_clone(tmp_path: Path, branch: str, monkeypatch) -> Path:
    """Bare remote with HEAD on *branch* and a work clone with origin/HEAD set."""
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "Test Bot")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "bot@example.com")
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", branch, str(origin)], capture_output=True, check=True
    )
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", branch)
    (seed / "README.md").write_text("seed\n")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "init")
    _git(seed, "push", str(origin), branch)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", str(origin), str(work)], capture_output=True, check=True)
    _git(work, "remote", "set-head", "origin", "--auto")
    return work


def test_default_branch_detected_from_origin_head(tmp_path, monkeypatch):
    work = _make_clone(tmp_path, "trunk", monkeypatch)
    cfg = AutoLoopConfig(project_dir=str(work))
    assert default_branch_name(cfg) == "trunk"
    assert default_branch_ref(cfg) == "origin/trunk"


def test_default_branch_detection_uses_cwd_without_project_dir(tmp_path, monkeypatch):
    work = _make_clone(tmp_path, "trunk", monkeypatch)
    monkeypatch.chdir(work)
    assert default_branch_name(AutoLoopConfig()) == "trunk"


def test_default_branch_unset_in_main_repo_resolves_main(tmp_path, monkeypatch):
    work = _make_clone(tmp_path, "main", monkeypatch)
    cfg = AutoLoopConfig(project_dir=str(work))
    assert default_branch_name(cfg) == "main"
    assert default_branch_ref(cfg) == "origin/main"


def _completed(returncode: int, stdout: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


@pytest.mark.parametrize(
    "run_kwargs",
    [
        {"return_value": _completed(128, "")},
        {"return_value": _completed(0, "")},
        {"return_value": _completed(0, "\n")},
        {"side_effect": FileNotFoundError("git")},
    ],
    ids=["nonzero-exit", "empty-output", "blank-output", "git-missing"],
)
def test_default_branch_falls_back_to_main(tmp_path, run_kwargs):
    cfg = AutoLoopConfig(project_dir=str(tmp_path))
    with patch("autoloop.config.subprocess.run", **run_kwargs):
        assert default_branch_name(cfg) == "main"
        assert default_branch_ref(cfg) == "origin/main"


def test_default_branch_falls_back_to_main_without_origin_head(tmp_path):
    _git(tmp_path, "init", "-b", "trunk")
    cfg = AutoLoopConfig(project_dir=str(tmp_path))
    assert default_branch_name(cfg) == "main"
    assert default_branch_ref(cfg) == "origin/main"


def test_default_branch_detection_runs_once(tmp_path):
    cfg = AutoLoopConfig(project_dir=str(tmp_path))
    with patch(
        "autoloop.config.subprocess.run", return_value=_completed(0, "origin/trunk\n")
    ) as mock_run:
        assert default_branch_name(cfg) == "trunk"
        assert default_branch_name(cfg) == "trunk"
        assert default_branch_ref(cfg) == "origin/trunk"
    mock_run.assert_called_once()
    args, kwargs = mock_run.call_args
    assert args[0] == ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"]
    assert kwargs["cwd"] == tmp_path


def test_default_branch_fallback_is_cached(tmp_path):
    cfg = AutoLoopConfig(project_dir=str(tmp_path))
    with patch("autoloop.config.subprocess.run", return_value=_completed(128, "")) as mock_run:
        default_branch_name(cfg)
        default_branch_name(cfg)
    mock_run.assert_called_once()


def test_default_branch_cache_not_shared_between_configs(tmp_path):
    with patch("autoloop.config.subprocess.run", return_value=_completed(0, "origin/trunk\n")):
        assert default_branch_name(AutoLoopConfig(project_dir=str(tmp_path))) == "trunk"
    with patch("autoloop.config.subprocess.run", return_value=_completed(0, "origin/dev\n")):
        assert default_branch_name(AutoLoopConfig(project_dir=str(tmp_path))) == "dev"


def test_docs_documents_default_branch():
    settings = (Path(__file__).parent.parent / "docs" / "settings.md").read_text()
    assert '| `default_branch` | `""` (auto-detect) |' in settings


@pytest.mark.parametrize(
    "argv", [["triage"], ["implement"], ["review-pr", "5"], ["fix-pr", "5"], ["preflight"]]
)
def test_command_without_config_file_says_what_to_do(monkeypatch, tmp_path, capsys, argv):
    """Regression: a folder without autoloop.toml ended every command in a traceback."""
    from autoloop import cli

    folder = tmp_path / "über — fox"
    folder.mkdir()
    monkeypatch.chdir(folder)
    monkeypatch.setattr("sys.argv", ["autoloop", *argv])

    def no_calls(*args, **kwargs):
        raise AssertionError(f"called before the config was checked: {args}")

    monkeypatch.setattr("subprocess.run", no_calls)
    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert err == (
        f"There is no {folder / 'autoloop.toml'}. Run autoloop from the folder that has it, or run"
        " `autoloop setup` to add autoloop to this repo.\n"
    )

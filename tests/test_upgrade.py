"""Tests for the upgrade preview: real git against a local bare origin, through the CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from autoloop import __version__, upgrade
from autoloop.cli import main
from autoloop.config import AutoLoopConfig
from autoloop.upgrade import (
    ALLOW_KEY,
    GIT_RM_RULE,
    MORE_ACCESS,
    SETTINGS_PATH,
    Change,
    Message,
    UpgradeError,
    _rule_matches,
    format_preview,
    git_rm_rule,
    load_state,
)

TOML = 'repo = "acme-corp/widget"\n'
RM_CHANGE = Change(SETTINGS_PATH, ALLOW_KEY, (GIT_RM_RULE,))
SKIP_RM = '[upgrade]\nskip = ["git-rm-rule"]\n'
PASTE_LINE = '    "Bash(git rm *)"'

_REAL_RUN = subprocess.run


def _git(cwd: Path, *args: str) -> str:
    return _REAL_RUN(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _settings(allow=("Read",), deny=()) -> str:
    return json.dumps({"permissions": {"allow": list(allow), "deny": list(deny)}})


class Commands:
    """Stand-in for subprocess.run: records calls and only lets git through.

    Set `failures["git fetch"]` and the like to make a git command fail with that stderr.
    """

    def __init__(self):
        self.calls: list[list[str]] = []
        self.failures: dict[str, str] = {}

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        assert cmd[0] == "git", f"unexpected command: {cmd}"
        if stderr := self.failures.get(" ".join(cmd[:2])):
            return subprocess.CompletedProcess(cmd, 128, b"", stderr.encode())
        return _REAL_RUN(cmd, **kwargs)


@pytest.fixture()
def commands(monkeypatch) -> Commands:
    stub = Commands()
    monkeypatch.setattr(subprocess, "run", stub)
    return stub


@pytest.fixture()
def repo(tmp_path, monkeypatch) -> Path:
    """A clone with only a README; use _publish() to put autoloop's files on origin."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test Bot")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "bot@example.com")
    monkeypatch.delenv("AUTOLOOP_REPO", raising=False)
    origin, seed, clone = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "repo"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "init", "-b", "main", str(seed))
    (seed / "README.md").write_text("widget\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "init")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "origin", "main")
    _git(tmp_path, "clone", str(origin), str(clone))
    monkeypatch.chdir(clone)
    return clone


def _publish(repo: Path, settings: str | None, toml: str | None = TOML, branch="main") -> str:
    """Commit the given files to *branch* on origin from another clone; return the commit."""
    seed = repo.parent / "seed"
    _git(seed, "checkout", "-B", branch)
    for name, content in (("autoloop.toml", toml), (SETTINGS_PATH, settings)):
        path = seed / name
        path.parent.mkdir(exist_ok=True)
        path.unlink(missing_ok=True)
        if content is not None:
            path.write_text(content)
    _git(seed, "add", "--all")
    _git(seed, "commit", "--allow-empty", "-m", "publish")
    _git(seed, "push", "origin", branch)
    return _git(seed, "rev-parse", "HEAD")


def _run_cli(monkeypatch, *flags: str) -> int:
    """Run `autoloop upgrade` and return its exit code; reading input fails the test."""

    def no_input(*args):
        pytest.fail("upgrade read input")

    monkeypatch.setattr("builtins.input", no_input)
    monkeypatch.setattr(sys, "argv", ["autoloop", "upgrade", *flags])
    with patch.object(sys.stdin, "read", no_input), patch.object(sys.stdin, "readline", no_input):
        with pytest.raises(SystemExit) as exc:
            main()
    return exc.value.code


def _snapshot(repo: Path) -> dict:
    """Everything in the main checkout, and origin's branches, that a preview must not change."""
    files = [p for p in repo.rglob("*") if p.is_file() and ".git" not in p.relative_to(repo).parts]
    return {
        "files": {str(p): p.read_bytes() for p in files},
        "head": _git(repo, "rev-parse", "HEAD"),
        "branch": _git(repo, "branch", "--show-current"),
        "branches": _git(repo, "for-each-ref", "refs/heads", "refs/tags"),
        "status": _git(repo, "status", "--porcelain"),
        "worktrees": _git(repo, "worktree", "list", "--porcelain"),
        "origin": _git(repo.parent / "origin.git", "for-each-ref"),
    }


# --- Preview ---


def test_preview_lists_missing_rule(repo, commands, monkeypatch, capsys):
    _publish(repo, _settings())

    assert _run_cli(monkeypatch, "--dry-run") == 0

    assert capsys.readouterr().out == (
        f"autoloop {__version__}\n"
        "Repo: acme-corp/widget\n"
        "Default branch: main\n"
        "\n"
        "Will change:\n"
        "  .claude/settings.json\n"
        "    add to permissions.allow: Bash(git rm *)  GIVES AGENTS MORE ACCESS\n"
        "\n"
        "This is a preview. Nothing was changed.\n"
    )


@pytest.mark.parametrize("flags", [["--dry-run"], []], ids=["dry-run", "no-flags"])
def test_preview_changes_nothing(repo, commands, monkeypatch, capsys, isolated_home, flags):
    _publish(repo, _settings())
    # A RepoContext would copy this file to the data dir under the home directory.
    (repo / "autoloop").mkdir()
    (repo / "autoloop" / "run_history.jsonl").write_text("{}\n")
    before = _snapshot(repo)

    assert _run_cli(monkeypatch, *flags) == 0

    assert "Will change:" in capsys.readouterr().out
    assert _snapshot(repo) == before
    assert not (isolated_home / ".autoloop").exists()
    assert {cmd[1] for cmd in commands.calls} == {"ls-remote", "fetch", "ls-tree", "show"}


def test_no_flags_prints_same_preview(repo, monkeypatch, capsys):
    _publish(repo, _settings())
    _run_cli(monkeypatch, "--dry-run")
    dry_run = capsys.readouterr().out
    _run_cli(monkeypatch)
    assert capsys.readouterr().out == dry_run


def test_nothing_to_do(repo, monkeypatch, capsys):
    _publish(repo, _settings(["Read", GIT_RM_RULE]))

    assert _run_cli(monkeypatch, "--dry-run") == 0

    out = capsys.readouterr().out
    assert "Nothing to do." in out
    assert "Will change" not in out
    assert "Needs a person" not in out


@pytest.mark.parametrize(
    "settings",
    ["{not json", json.dumps({"permissions": {"allow": "Bash(git status)"}})],
    ids=["invalid-json", "allow-not-a-list"],
)
def test_unrecognised_settings_give_rule_to_paste(repo, monkeypatch, capsys, settings):
    _publish(repo, settings)
    _git(repo, "pull")
    before = _snapshot(repo)

    assert _run_cli(monkeypatch, "--dry-run") == 0

    out = capsys.readouterr().out
    assert "Will change" not in out
    assert "Nothing to do" not in out
    assert ".claude/settings.json" in out
    assert "permissions.allow" in out
    assert PASTE_LINE in out.splitlines()
    assert _snapshot(repo) == before
    assert (repo / SETTINGS_PATH).read_text() == settings


def test_format_preview_only_marks_allow_rules():
    results = [
        Change("a.json", "permissions.allow", ("Bash(one)", "Bash(two)")),
        Change("a.json", "permissions.deny", ("Bash(three)",)),
        Message("b.yml", "needs a new job:", "job:\n  run: true"),
        None,
    ]
    lines = format_preview(AutoLoopConfig(default_branch="trunk"), results).splitlines()
    assert f"    add to permissions.allow: Bash(one)  {MORE_ACCESS}" in lines
    assert f"    add to permissions.allow: Bash(two)  {MORE_ACCESS}" in lines
    assert "    add to permissions.deny: Bash(three)" in lines
    start = lines.index("  b.yml needs a new job:")
    assert lines[start + 1 : start + 3] == ["    job:", "      run: true"]


# --- Skipped steps ---


@pytest.mark.parametrize("settings", [_settings(), "{not json"], ids=["change", "message"])
def test_skipped_step_prints_nothing_and_others_run(repo, monkeypatch, capsys, settings):
    other = Change("other.json", "some.list", ("entry",))
    monkeypatch.setitem(upgrade.STEPS, "other-step", lambda state: other)
    _publish(repo, settings, TOML + SKIP_RM)

    assert _run_cli(monkeypatch, "--dry-run") == 0

    out = capsys.readouterr().out
    assert "    add to some.list: entry\n" in out
    assert SETTINGS_PATH not in out
    assert "git rm" not in out
    assert "git-rm-rule" not in out


def test_skipping_every_step_leaves_nothing_to_do(repo, monkeypatch, capsys):
    _publish(repo, _settings(), TOML + SKIP_RM)
    assert _run_cli(monkeypatch, "--dry-run") == 0
    assert capsys.readouterr().out.endswith("Default branch: main\n\nNothing to do.\n")


def test_step_added_later_can_be_skipped(repo, monkeypatch, capsys):
    monkeypatch.setitem(upgrade.STEPS, "other-step", lambda state: pytest.fail("step ran"))
    _publish(repo, _settings(), TOML + '[upgrade]\nskip = ["other-step"]\n')
    assert _run_cli(monkeypatch, "--dry-run") == 0
    assert GIT_RM_RULE in capsys.readouterr().out


@pytest.mark.parametrize("checkout_skips", [True, False])
def test_skip_is_read_from_the_default_branch(repo, monkeypatch, capsys, checkout_skips):
    skipping = TOML + SKIP_RM
    _publish(repo, _settings(), TOML if checkout_skips else skipping)
    (repo / "autoloop.toml").write_text(skipping if checkout_skips else TOML)

    assert _run_cli(monkeypatch, "--dry-run") == 0

    assert (GIT_RM_RULE in capsys.readouterr().out) is checkout_skips


# --- Left alone ---


def test_custom_model_is_left_alone(repo, monkeypatch, capsys):
    _publish(repo, _settings([GIT_RM_RULE]), TOML + 'impl_model = "claude-old-1"\n')

    assert _run_cli(monkeypatch, "--dry-run") == 0

    default = AutoLoopConfig().impl_model
    assert capsys.readouterr().out.endswith(
        "Default branch: main\n"
        "\n"
        "Left alone:\n"
        "  autoloop.toml\n"
        f'    impl_model = "claude-old-1" (the default is now {default})\n'
        "\n"
        "Nothing to do.\n"
    )


def test_review_and_triage_models_are_left_alone(repo, monkeypatch, capsys):
    toml = TOML + 'review_model = "claude-old-1"\ntriage_model = "claude-old-2"\n'
    _publish(repo, _settings(), toml)

    assert _run_cli(monkeypatch, "--dry-run") == 0

    out = capsys.readouterr().out
    defaults = AutoLoopConfig()
    # review_model has no default of its own: it follows impl_model.
    assert f'review_model = "claude-old-1" (the default is now {defaults.impl_model})' in out
    assert f'triage_model = "claude-old-2" (the default is now {defaults.triage_model})' in out
    assert "impl_model =" not in out
    assert "Will change:" in out
    assert "Nothing to do" not in out


@pytest.mark.parametrize("models", ["unset", "default", "empty-review"])
def test_default_models_are_not_listed(repo, monkeypatch, capsys, models):
    defaults = AutoLoopConfig()
    toml = {
        "unset": "",
        "default": f'impl_model = "{defaults.impl_model}"\n'
        f'review_model = "{defaults.impl_model}"\n'
        f'triage_model = "{defaults.triage_model}"\n',
        "empty-review": 'review_model = ""\n',
    }[models]
    # Only autoloop.toml counts, not the environment.
    monkeypatch.setenv("AUTOLOOP_IMPL_MODEL", "claude-old-1")
    _publish(repo, _settings(), TOML + toml)

    assert _run_cli(monkeypatch, "--dry-run") == 0

    assert "Left alone" not in capsys.readouterr().out


# --- Source of truth ---


def test_reads_latest_default_branch_not_the_checkout(repo, monkeypatch, capsys):
    """The checkout has the rule and another repo name; an unfetched commit has neither."""
    _publish(repo, _settings([GIT_RM_RULE]), 'repo = "acme-corp/old"\n')
    _git(repo, "pull")
    _git(repo, "checkout", "-b", "local-work")
    (repo / "autoloop.toml").write_text('repo = "acme-corp/local"\ndefault_branch = "local"\n')
    (repo / "untracked.txt").write_text("untracked\n")
    latest = _publish(repo, _settings())
    assert _git(repo, "rev-parse", "origin/main") != latest
    before = _snapshot(repo)

    assert _run_cli(monkeypatch, "--dry-run") == 0

    out = capsys.readouterr().out
    assert "Repo: acme-corp/widget\nDefault branch: main\n" in out
    assert f"{GIT_RM_RULE}  {MORE_ACCESS}" in out
    assert _snapshot(repo) == before
    assert _git(repo, "rev-parse", "origin/main") == latest


def test_updates_only_the_default_branch_ref(repo):
    _publish(repo, _settings(), branch="dev")
    _git(repo, "fetch", "origin")
    dev = _git(repo, "rev-parse", "origin/dev")
    _publish(repo, _settings([GIT_RM_RULE]), branch="dev")
    latest = _publish(repo, _settings())
    seed = repo.parent / "seed"
    _git(seed, "tag", "v1")
    _git(seed, "push", "origin", "v1")

    load_state(repo)

    assert _git(repo, "rev-parse", "origin/main") == latest
    assert _git(repo, "rev-parse", "origin/dev") == dev
    assert _git(repo, "tag") == ""


def test_works_in_a_subdirectory(repo, monkeypatch, capsys):
    _publish(repo, _settings())
    (repo / "sub").mkdir()
    monkeypatch.chdir(repo / "sub")
    assert _run_cli(monkeypatch, "--dry-run") == 0
    assert "Will change:" in capsys.readouterr().out


@pytest.mark.parametrize("local_head", ["stale", "unset"])
def test_asks_origin_for_its_default_branch(repo, local_head):
    _publish(repo, _settings(), branch="trunk")
    _git(repo.parent / "origin.git", "symbolic-ref", "HEAD", "refs/heads/trunk")
    if local_head == "unset":
        _git(repo, "remote", "set-head", "origin", "--delete")
    assert load_state(repo).cfg.default_branch == "trunk"


def test_configured_default_branch_wins(repo):
    _publish(repo, _settings([GIT_RM_RULE]), TOML + 'default_branch = "dev"\n')
    # dev's own autoloop.toml doesn't send it back.
    _publish(repo, _settings(), 'repo = "acme-corp/dev"\ndefault_branch = "main"\n', branch="dev")

    state = load_state(repo)

    assert (state.cfg.repo, state.cfg.default_branch) == ("acme-corp/dev", "dev")
    assert git_rm_rule(state) == RM_CHANGE


def test_repo_env_var_wins(repo, monkeypatch):
    _publish(repo, _settings())
    monkeypatch.setenv("AUTOLOOP_REPO", "acme-corp/override")
    assert load_state(repo).cfg.repo == "acme-corp/override"


# --- Errors ---


def _assert_fails(monkeypatch, capsys, *expected: str) -> None:
    assert _run_cli(monkeypatch, "--dry-run") == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    for text in expected:
        assert text in captured.err


def test_failed_fetch(repo, commands, monkeypatch, capsys):
    _publish(repo, _settings())
    _git(repo, "fetch", "origin")
    commands.failures["git fetch"] = "fatal: the remote end hung up"
    _assert_fails(monkeypatch, capsys, "git fetch failed", "fatal: the remote end hung up")


def test_unreachable_origin(repo, monkeypatch, capsys):
    _publish(repo, _settings())
    _git(repo, "fetch", "origin")
    _git(repo, "remote", "set-url", "origin", str(repo.parent / "gone.git"))
    _assert_fails(monkeypatch, capsys, "gone.git")


def test_missing_toml_on_default_branch(repo, monkeypatch, capsys):
    _publish(repo, _settings(), toml=None)
    (repo / "autoloop.toml").write_text(TOML)
    _assert_fails(monkeypatch, capsys, "autoloop.toml not found on origin/main", "`autoloop init`")


@pytest.mark.parametrize(
    ("toml", "error"),
    [
        ("repo = ", "not valid TOML"),
        ("repo = 3\n", "repo in autoloop.toml must be a string"),
        ("impl_model = 3\n", "impl_model in autoloop.toml must be a string"),
        ('[upgrade]\nskip = "git-rm-rule"\n', "upgrade.skip must be a list of step names"),
    ],
)
def test_invalid_toml(repo, monkeypatch, capsys, toml, error):
    _publish(repo, _settings(), toml)
    _assert_fails(monkeypatch, capsys, error)


def test_unknown_step_in_skip(repo, monkeypatch, capsys):
    monkeypatch.setitem(upgrade.STEPS, "other-step", lambda state: pytest.fail("step ran"))
    _publish(repo, _settings(), TOML + '[upgrade]\nskip = ["git-rm-rule", "no-such-step"]\n')
    _assert_fails(
        monkeypatch,
        capsys,
        "on origin/main: no-such-step. Valid steps: git-rm-rule",
        f"Valid steps: {', '.join(upgrade.STEPS)}\n",
        "other-step",
    )


def test_git_not_installed(tmp_path, monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(UpgradeError, match="could not run git"):
        load_state(tmp_path)


# --- git-rm-rule ---


class FakeState:
    """A RepoState whose settings file has the given content."""

    def __init__(self, settings: str | bytes | None):
        self.settings = settings.encode() if isinstance(settings, str) else settings

    def read(self, path: str) -> bytes | None:
        assert path == SETTINGS_PATH
        return self.settings


def test_step_is_registered():
    assert upgrade.STEPS["git-rm-rule"] is git_rm_rule


@pytest.mark.parametrize(
    "rule",
    [
        "Bash(git rm *)",
        "Bash(git rm*)",
        "Bash(git rm:*)",
        "Bash(git *)",
        "Bash(git:*)",
        "Bash(*)",
        "Bash",
    ],
)
@pytest.mark.parametrize("section", ["allow", "deny"])
def test_nothing_proposed_when_allowed_or_denied(rule, section):
    assert git_rm_rule(FakeState(_settings(**{section: ["Read", rule]}))) is None


@pytest.mark.parametrize("rule", ["Bash(git rm *)", "Bash(git rm)", "Bash(git:*)"])
def test_nothing_proposed_when_user_wants_to_be_asked(rule):
    settings = json.dumps({"permissions": {"allow": ["Read"], "ask": [rule]}})
    assert git_rm_rule(FakeState(settings)) is None


def test_nothing_proposed_when_bare_command_denied():
    assert git_rm_rule(FakeState(_settings(deny=["Bash(git rm)"]))) is None


@pytest.mark.parametrize(
    "settings",
    [
        "{}",
        '{"permissions": {}}',
        '{"permissions": {"deny": []}}',
        _settings(["Read", "Bash(git rm)"]),
        _settings(["Bash(git rm --cached *)", "Bash(git rm docs/*)", "Bash(git rm *.md)"]),
        _settings(["Bash(git add *)", "Bash(rm *)", "Read(git rm *)"]),
        _settings(deny=["Bash(git rm -rf *)", "Bash(rm -rf*)", "Bash(git push*)"]),
    ],
)
def test_change_proposed_when_not_covered(settings):
    assert git_rm_rule(FakeState(settings)) == RM_CHANGE


@pytest.mark.parametrize(
    ("settings", "reason"),
    [
        (None, "is missing"),
        ("", "not valid JSON"),
        (b'{"permissions": "\xff"}', "not valid JSON"),
        ("[]", "not a JSON object"),
        ('{"permissions": []}', "`permissions` that is not an object"),
        ('{"permissions": {"allow": null}}', "`permissions.allow` that is not a list"),
        ('{"permissions": {"allow": [1]}}', "`permissions.allow` that is not a list"),
        ('{"permissions": {"deny": "Bash"}}', "`permissions.deny` that is not a list"),
        ('{"permissions": {"ask": "Bash"}}', "`permissions.ask` that is not a list"),
    ],
)
def test_message_for_unrecognised_settings(settings, reason):
    result = git_rm_rule(FakeState(settings))
    assert isinstance(result, Message)
    assert result.path == SETTINGS_PATH
    assert reason in result.text
    assert result.paste == '"Bash(git rm *)"'


@pytest.mark.parametrize(
    ("rule", "command", "expected"),
    [
        ("Bash(git status)", "git status", True),
        ("Bash(git status)", "git status -s", False),
        ("Bash(git rm:*)", "git rmdir", False),
        ("Bash(git rm*)", "git rmdir", True),
        ("Bash(git * main)", "git push origin main", True),
        ("Bash(git.rm)", "git rm", False),
        ("Edit", "git rm", False),
    ],
)
def test_rule_matches(rule, command, expected):
    assert _rule_matches(rule, command) is expected

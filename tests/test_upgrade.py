"""Tests for `autoloop upgrade`: real git against a local bare origin, with every gh call stubbed."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from autoloop import __version__, upgrade
from autoloop.cli import main
from autoloop.config import AutoLoopConfig
from autoloop.init import (
    DENY_LIST,
    LABELS,
    TOML_TEMPLATE,
    WORKFLOW_TEMPLATE,
    build_settings_allowlist,
)
from autoloop.upgrade import (
    ALLOW_KEY,
    DENY_KEY,
    GIT_RM_RULE,
    MORE_ACCESS,
    SETTINGS_PATH,
    Change,
    Message,
    UpgradeError,
    _add_to_json_list,
    _bash_pattern,
    _deny_covers,
    _overlaps,
    _pattern_matches,
    _resolve_tool_globs,
    _rule_matches,
    deny_rules,
    format_pr_body,
    format_preview,
    git_rm_rule,
    load_state,
)
from autoloop.upgrade_workflow import WORKFLOW_PATH, ForkCondition, NewPins

TOML = 'repo = "acme-corp/widget"\n'
RM_CHANGE = Change(SETTINGS_PATH, ALLOW_KEY, (GIT_RM_RULE,))
SKIP_RM = '[upgrade]\nskip = ["git-rm-rule"]\n'
SKIP_SETTINGS = '[upgrade]\nskip = ["git-rm-rule", "deny-rules"]\n'
PASTE_LINE = '    "Bash(git rm *)"'
BRANCH = "chore/autoloop-upgrade"
PROMPT = "Open a pull request with these changes? [y/N] "
PR_URL = "https://github.com/acme-corp/widget/pull/7"

_REAL_RUN = subprocess.run


def _git(cwd: Path, *args: str) -> str:
    return _REAL_RUN(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _settings(allow=("Read",), deny=DENY_LIST) -> str:
    return json.dumps({"permissions": {"allow": list(allow), "deny": list(deny)}})


class Commands:
    """Stand-in for subprocess.run: records calls, stubs gh, and passes git through.

    Set `failures["git fetch"]` and the like to make a command fail with that stderr, `open_prs`
    to what `gh pr list` returns, and `labels` to the names of the repo's labels.
    """

    def __init__(self):
        self.calls: list[list[str]] = []
        self.failures: dict[str, str] = {}
        self.open_prs: list[dict] = []
        self.labels: list[str] = ["ready", "external", "question"]

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        if cmd[0] == "gh" and (stderr := self.failures.get(" ".join(cmd[:3]))):
            return subprocess.CompletedProcess(cmd, 1, "", stderr)
        if cmd[:3] == ["gh", "label", "list"]:
            limit = int(cmd[cmd.index("--limit") + 1]) if "--limit" in cmd else 30
            names = [{"name": name} for name in self.labels[:limit]]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(names), "")
        if cmd[:3] == ["gh", "label", "create"]:
            self.labels.append(cmd[3])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.open_prs), "")
        if cmd[:3] == ["gh", "pr", "create"]:
            return subprocess.CompletedProcess(cmd, 0, f"{PR_URL}\n", "")
        assert cmd[0] == "git", f"unexpected command: {cmd}"
        if stderr := self.failures.get(" ".join(cmd[:2])):
            if kwargs.get("text"):
                return subprocess.CompletedProcess(cmd, 128, "", stderr)
            return subprocess.CompletedProcess(cmd, 128, b"", stderr.encode())
        return _REAL_RUN(cmd, **kwargs)

    def created_pr(self) -> dict[str, str]:
        """Return the options of the only `gh pr create` call, such as `--body`."""
        (create,) = [cmd for cmd in self.calls if cmd[:3] == ["gh", "pr", "create"]]
        return dict(zip(create[3::2], create[4::2], strict=True))

    def assert_nothing_published(self) -> None:
        """Fail if a command that makes a worktree, branch, commit or pull request was run."""
        assert not {" ".join(cmd[:2]) for cmd in self.calls if cmd[0] == "git"} & {
            "git branch",
            "git worktree",
            "git add",
            "git commit",
            "git push",
        }
        assert not [cmd for cmd in self.calls if cmd[0] == "gh" and cmd[2] != "list"]

    def label_writes(self) -> list[list[str]]:
        """Return the gh calls that would change a label."""
        return [cmd for cmd in self.calls if cmd[:2] == ["gh", "label"] and cmd[2] != "list"]


@pytest.fixture()
def commands(monkeypatch) -> Commands:
    stub = Commands()
    monkeypatch.setattr(subprocess, "run", stub)
    return stub


@pytest.fixture()
def repo(tmp_path, monkeypatch, commands) -> Path:
    """A clone with only a README; use _publish() to put autoloop's files on origin."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test Bot")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "bot@example.com")
    monkeypatch.delenv("AUTOLOOP_REPO", raising=False)
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_dir))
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


def _publish(
    repo: Path,
    settings: str | None,
    toml: str | None = TOML,
    branch: str = "main",
    workflow: str | None = WORKFLOW_TEMPLATE,
) -> str:
    """Commit the given files to *branch* on origin from another clone; return the commit."""
    seed = repo.parent / "seed"
    _git(seed, "checkout", "-B", branch)
    files = {"autoloop.toml": toml, SETTINGS_PATH: settings, WORKFLOW_PATH: workflow}
    for name, content in files.items():
        path = seed / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        if content is not None:
            path.write_bytes(content.encode())
    _git(seed, "add", "--all")
    _git(seed, "commit", "--allow-empty", "-m", "publish")
    _git(seed, "push", "origin", branch)
    return _git(seed, "rev-parse", "HEAD")


def _run_cli(monkeypatch, *flags: str, answer: str | None = None) -> int:
    """Run `autoloop upgrade` and return its exit code.

    *answer* is the reply to the confirmation prompt. Without it, reading input fails the test.
    """

    def no_input(*args):
        pytest.fail("upgrade read input")

    def reply(prompt):
        print(prompt)
        return answer

    monkeypatch.setattr("builtins.input", no_input if answer is None else reply)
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


@pytest.mark.parametrize("flags", [["--dry-run"], ["--dry-run", "--yes"]], ids=["alone", "yes"])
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
    names = {" ".join(cmd[:3]) if cmd[0] == "gh" else cmd[1] for cmd in commands.calls}
    assert names == {"ls-remote", "fetch", "ls-tree", "show", "gh label list"}


def test_no_flags_prints_same_preview(repo, commands, monkeypatch, capsys):
    _publish(repo, _settings())
    _run_cli(monkeypatch, "--dry-run")
    preview = capsys.readouterr().out.removesuffix("This is a preview. Nothing was changed.\n")
    _run_cli(monkeypatch, answer="n")
    assert capsys.readouterr().out == f"{preview}{PROMPT}\nNothing was changed.\n"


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


def test_format_preview_puts_permission_changes_first():
    results = [
        Change("a.json", "labels", ("one",)),
        Change(SETTINGS_PATH, DENY_KEY, ("Bash(two)",)),
        RM_CHANGE,
    ]
    preview = format_preview(AutoLoopConfig(default_branch="trunk"), results)
    assert preview.index(GIT_RM_RULE) < preview.index("Bash(two)") < preview.index("a.json")


# --- Publishing ---


def _add_step(monkeypatch, *rules: str, key: str = DENY_KEY, path: str = SETTINGS_PATH) -> None:
    """Register a step that adds the *rules* missing from the list at *key* (section.name)."""

    def step(state):
        section, name = key.split(".")
        present = json.loads(state.read(path)).get(section, {}).get(name, [])
        missing = tuple(rule for rule in rules if rule not in present)
        return Change(path, key, missing) if missing else None

    # First, so that the order of the preview and the pull request is not that of the steps.
    monkeypatch.setattr(upgrade, "STEPS", {"stub": step, **upgrade.STEPS})


def _committed(repo: Path, path: str = SETTINGS_PATH) -> str:
    """Return the exact content of *path* on the upgrade branch on origin."""
    cmd = ["git", "show", f"{BRANCH}:{path}"]
    result = _REAL_RUN(cmd, cwd=repo.parent / "origin.git", capture_output=True, check=True)
    return result.stdout.decode()


def _changed_files(repo: Path) -> list[str]:
    return _git(
        repo.parent / "origin.git", "diff", "--name-only", f"{BRANCH}^", BRANCH
    ).splitlines()


def _dirty_checkout(repo: Path) -> dict:
    """Leave the checkout on another branch with modified and untracked files; snapshot it."""
    _git(repo, "checkout", "-b", "local-work")
    (repo / "local.txt").write_text("committed\n")
    _git(repo, "add", "local.txt")
    _git(repo, "commit", "-m", "local-only commit")
    (repo / "README.md").write_text("modified\n")
    (repo / "untracked.txt").write_text("untracked\n")
    return _snapshot(repo)


def _assert_checkout_unchanged(repo: Path, before: dict) -> None:
    """Fail if the checkout differs from *before* or a temporary worktree or branch is left."""
    after = _snapshot(repo)
    assert {**after, "origin": None} == {**before, "origin": None}
    assert BRANCH not in after["branches"]
    assert list((repo.parent / "temp").iterdir()) == []


@pytest.mark.parametrize("answer", ["y", " YES "])
def test_confirmed_upgrade_adds_exactly_the_missing_rules(
    repo, commands, monkeypatch, capsys, answer
):
    settings = {
        "model": "opus",
        "permissions": {
            "allow": ["Write", "Bash(git add*)", "Read"],
            "deny": [DENY_LIST[2], "Bash(sudo *)", DENY_LIST[0]],
            "ask": ["WebFetch"],
        },
        "env": {"DEBUG": "1"},
    }
    _publish(repo, json.dumps(settings, indent=2) + "\n")

    assert _run_cli(monkeypatch, answer=answer) == 0

    settings["permissions"]["allow"].append(GIT_RM_RULE)
    settings["permissions"]["deny"] += [DENY_LIST[1], DENY_LIST[3]]
    assert _committed(repo) == json.dumps(settings, indent=2) + "\n"
    assert _changed_files(repo) == [SETTINGS_PATH]
    out = capsys.readouterr().out
    assert PROMPT in out
    assert out.endswith(f"Pull request: {PR_URL}\n")
    pr = commands.created_pr()
    assert (pr["--head"], pr["--base"], pr["--repo"]) == (BRANCH, "main", "acme-corp/widget")


def test_formatting_and_non_ascii_text_are_kept(repo, commands, monkeypatch):
    lines = [
        "{",
        '\t"note" : "Größe – 日本語 \\u00e9 🚀",',
        '\t"permissions": {',
        '\t\t"allow": [ "Read",  "Bash(écho *)" ],',
        "",
        '\t\t"deny": [',
        '\t\t\t\t"Bash(git push*)"',
        "\t\t]",
        "\t} }",
    ]
    _publish(repo, "\r\n".join(lines))
    _add_step(monkeypatch, "Bash(ünsafe *)")

    assert _run_cli(monkeypatch, "--yes") == 0

    lines[3] = '\t\t"allow": [ "Read",  "Bash(écho *)",  "Bash(git rm *)" ],'
    lines[6] += ","
    added = ["Bash(ünsafe *)", *(rule for rule in DENY_LIST if rule != "Bash(git push*)")]
    lines[7:7] = ",\r\n".join(f'\t\t\t\t"{rule}"' for rule in added).split("\r\n")
    committed = _committed(repo)
    assert committed == "\r\n".join(lines)
    assert json.loads(committed)["permissions"]["allow"][-1] == GIT_RM_RULE


@pytest.mark.parametrize("answer", ["", "n", "yep"])
def test_declined_upgrade_changes_nothing(repo, commands, monkeypatch, capsys, answer):
    _publish(repo, _settings())
    before = _dirty_checkout(repo)

    assert _run_cli(monkeypatch, answer=answer) == 0

    assert "Nothing was changed." in capsys.readouterr().out
    commands.assert_nothing_published()
    assert _snapshot(repo) == before


@pytest.mark.parametrize("stop", [EOFError, KeyboardInterrupt])
def test_no_answer_means_no(repo, commands, monkeypatch, capsys, stop):
    _publish(repo, _settings())

    def no_answer(prompt):
        raise stop

    monkeypatch.setattr("builtins.input", no_answer)
    assert upgrade.run_upgrade(repo) == 0

    assert "Nothing was changed." in capsys.readouterr().out
    commands.assert_nothing_published()


def test_yes_publishes_without_asking(repo, commands, monkeypatch, capsys):
    _publish(repo, _settings())

    assert _run_cli(monkeypatch, "--yes") == 0

    out = capsys.readouterr().out
    assert f"{GIT_RM_RULE}  {MORE_ACCESS}" in out
    assert PROMPT not in out
    assert "Nothing was changed" not in out
    assert PR_URL in out
    assert commands.created_pr()["--head"] == BRANCH
    assert _git(repo.parent / "origin.git", "rev-list", "--count", f"main..{BRANCH}") == "1"


def test_pr_body_starts_with_permission_changes(repo, commands, monkeypatch):
    _publish(repo, _settings(deny=[rule for rule in DENY_LIST if rule != "Bash(gh *)"]))

    assert _run_cli(monkeypatch, "--yes") == 0

    body = commands.created_pr()["--body"]
    assert body.startswith("## Permission changes\n")
    grants, rest = body.split("## All changes")
    assert "- `Bash(git rm *)` lets agents delete tracked files with `git rm`." in grants
    assert "Bash(gh *)" not in grants
    assert rest.startswith("\n\n- `.claude/settings.json`\n")
    assert "  - `add to permissions.deny: Bash(gh *)`\n" in rest


def test_deny_rules_are_not_shown_as_grants(repo, commands, monkeypatch, capsys):
    _publish(repo, _settings([GIT_RM_RULE], deny=()))

    assert _run_cli(monkeypatch, "--yes") == 0

    out = capsys.readouterr().out
    assert f"add to permissions.deny: {DENY_LIST[0]}" in out
    assert MORE_ACCESS not in out
    body = commands.created_pr()["--body"]
    assert "Permission changes" not in body
    assert "lets agents" not in body
    assert f"  - `add to permissions.deny: {DENY_LIST[0]}`\n" in body


def test_pr_body_explains_unknown_allow_rules():
    body = format_pr_body([Change(SETTINGS_PATH, ALLOW_KEY, ("Bash(make *)", "WebFetch"))])
    assert "- `Bash(make *)` lets agents run commands that match `make *`." in body
    assert "- `WebFetch` lets agents use `WebFetch`." in body


@pytest.mark.parametrize("flags", [[], ["--yes"]], ids=["no-flags", "yes"])
def test_every_rule_present_publishes_nothing(repo, commands, monkeypatch, capsys, flags):
    _publish(repo, _settings([GIT_RM_RULE], DENY_LIST))
    _add_step(monkeypatch, *DENY_LIST)
    before = _snapshot(repo)

    assert _run_cli(monkeypatch, *flags) == 0

    assert "Nothing to do." in capsys.readouterr().out
    commands.assert_nothing_published()
    assert _snapshot(repo) == before


def test_only_messages_publishes_nothing(repo, commands, monkeypatch, capsys):
    _publish(repo, "{not json")

    assert _run_cli(monkeypatch, "--yes") == 0

    assert PASTE_LINE in capsys.readouterr().out.splitlines()
    commands.assert_nothing_published()


def test_open_pr_is_reported(repo, commands, monkeypatch, capsys):
    _publish(repo, _settings())
    url = "https://github.com/acme-corp/widget/pull/3"
    commands.open_prs = [{"url": url, "isCrossRepository": False}]
    before = _snapshot(repo)

    # No answer: there is nothing to ask, so reading input fails the test.
    assert _run_cli(monkeypatch) == 0

    assert f"already open: {url}\n" in capsys.readouterr().out
    commands.assert_nothing_published()
    assert _snapshot(repo) == before


def test_commit_is_based_on_the_default_branch(repo, commands, monkeypatch):
    _publish(repo, _settings(["Old"]))
    _git(repo, "pull")
    before = _dirty_checkout(repo)
    latest = _publish(repo, _settings(["New"]))

    assert _run_cli(monkeypatch, "--yes") == 0

    assert _git(repo.parent / "origin.git", "rev-parse", f"{BRANCH}^") == latest
    assert json.loads(_committed(repo))["permissions"]["allow"] == ["New", GIT_RM_RULE]
    _assert_checkout_unchanged(repo, before)


def test_failed_push_leaves_nothing_behind(repo, commands, monkeypatch, capsys):
    _publish(repo, _settings())
    before = _dirty_checkout(repo)
    commands.failures["git push"] = "remote: quota exceeded"

    assert _run_cli(monkeypatch, "--yes") == 1

    assert "remote: quota exceeded" in capsys.readouterr().err
    _assert_checkout_unchanged(repo, before)
    assert BRANCH not in _git(repo.parent / "origin.git", "for-each-ref")


def test_default_branch_changed_since_the_preview(repo, commands, monkeypatch, capsys):
    """Another rule is needed after the preview, so what was confirmed is not published."""
    _publish(repo, _settings(deny=["Bash(gh *)"]))
    _add_step(monkeypatch, "Bash(gh *)")

    def publish_then_confirm(question):
        _publish(repo, _settings())
        return True

    monkeypatch.setattr(upgrade, "_confirm", publish_then_confirm)
    before = _snapshot(repo)

    assert _run_cli(monkeypatch) == 1

    assert "origin/main changed since the preview" in capsys.readouterr().err
    _assert_checkout_unchanged(repo, before)
    assert BRANCH not in _git(repo.parent / "origin.git", "for-each-ref")


def test_autoloop_toml_is_unchanged(repo, commands, monkeypatch):
    toml = TOML + 'impl_model = "custom-model"  # ours\n'
    _publish(repo, _settings(), toml)

    assert _run_cli(monkeypatch, answer="y") == 0

    assert _committed(repo, "autoloop.toml") == toml
    assert _changed_files(repo) == [SETTINGS_PATH]


def test_changes_to_other_files_are_applied(repo, commands, monkeypatch):
    _publish(repo, _settings())
    seed = repo.parent / "seed"
    (seed / "other.json").write_text('{"tools": {"names": ["a"]}}\n')
    _publish(repo, _settings())
    _add_step(monkeypatch, "b", key="tools.names", path="other.json")

    assert _run_cli(monkeypatch, "--yes") == 0

    assert _changed_files(repo) == [SETTINGS_PATH, "other.json"]
    assert _committed(repo, "other.json") == '{"tools": {"names": ["a", "b"]}}\n'


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ([], {"dry_run": False, "yes": False}),
        (["--yes"], {"dry_run": False, "yes": True}),
        (["--dry-run", "--yes"], {"dry_run": True, "yes": True}),
    ],
)
def test_cli_passes_flags(monkeypatch, tmp_path, flags, expected):
    monkeypatch.chdir(tmp_path)
    with patch("autoloop.upgrade.run_upgrade", return_value=0) as run_upgrade:
        assert _run_cli(monkeypatch, *flags) == 0
    run_upgrade.assert_called_once_with(Path.cwd(), **expected)


# --- Editing JSON text ---


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"p": {"a": ["x"]}}', '{"p": {"a": ["x", "1", "2"]}}'),
        ('{"p":{"a":["x","y"]}}', '{"p":{"a":["x","y","1","2"]}}'),
        ('{"p": {"a": []}}', '{"p": {"a": ["1", "2"]}}'),
        ('{"p": {"b": ["]}"]}}', '{"p": {"b": ["]}"], "a": ["1", "2"]}}'),
        ("{}", '{\n  "p": {\n    "a": [\n      "1",\n      "2"\n    ]\n  }\n}'),
        (
            '{\n    "p": {\n        "a": []\n    }\n}\n',
            '{\n    "p": {\n        "a": [\n            "1",\n            "2"\n        ]\n    }\n}\n',
        ),
        (
            '{\n  "p": {\n    "a": [\n    ]\n  }\n}\n',
            '{\n  "p": {\n    "a": [\n      "1",\n      "2"\n    ]\n  }\n}\n',
        ),
        (
            '{\r\n  "é": 1\r\n}\r\n',
            '{\r\n  "é": 1,\r\n  "p": {\r\n    "a": [\r\n      "1",\r\n      "2"\r\n    ]\r\n  }'
            "\r\n}\r\n",
        ),
        (
            '{"p": {"a": [\n    "x"\n  , "y"\n]}}',
            '{"p": {"a": [\n    "x"\n  , "y"\n  , "1"\n  , "2"\n]}}',
        ),
        ('{"p": {"a": ["1"]}}', '{"p": {"a": ["1", "2"]}}'),
        ('{"p": {"a": ["2", "1"]}}', '{"p": {"a": ["2", "1"]}}'),
        ('{"p": 0, "p": {"a": ["x"]}}', '{"p": 0, "p": {"a": ["x", "1", "2"]}}'),
        ('\ufeff{"p": {"a": ["x"]}}', '\ufeff{"p": {"a": ["x", "1", "2"]}}'),
    ],
    ids=[
        "one-line",
        "compact",
        "empty-inline",
        "missing-list-inline",
        "empty-file",
        "empty-list",
        "empty-list-two-lines",
        "missing-parent-crlf",
        "comma-first",
        "one-present",
        "all-present",
        "duplicate-key",
        "byte-order-mark",
    ],
)
def test_add_to_json_list(text, expected):
    result = _add_to_json_list(text, "p.a", ("1", "2"))
    assert result == expected
    assert {"1", "2"} <= set(json.loads(result.removeprefix("\ufeff"))["p"]["a"])


@pytest.mark.parametrize("text", ["{", "[]", '{"p": []}', '{"p": {"a": "x"}}'])
def test_add_to_json_list_refuses_other_shapes(text):
    with pytest.raises(ValueError):
        _add_to_json_list(text, "p.a", ("1",))


@pytest.mark.parametrize("content", [None, b"[]", b"\xff"], ids=["missing", "shape", "encoding"])
def test_apply_reports_a_file_it_cannot_edit(tmp_path, content):
    if content is not None:
        (tmp_path / "a.json").write_bytes(content)
    with pytest.raises(UpgradeError, match="could not add to p.a in a.json"):
        Change("a.json", "p.a", ("1",)).apply(tmp_path)


# --- Skipped steps ---


@pytest.mark.parametrize("settings", [_settings(deny=()), "{not json"], ids=["change", "message"])
def test_skipped_step_prints_nothing_and_others_run(repo, monkeypatch, capsys, settings):
    other = Change("other.json", "some.list", ("entry",))
    monkeypatch.setitem(upgrade.STEPS, "other-step", lambda state: other)
    _publish(repo, settings, TOML + SKIP_SETTINGS)

    assert _run_cli(monkeypatch, "--dry-run") == 0

    out = capsys.readouterr().out
    assert "    add to some.list: entry\n" in out
    assert SETTINGS_PATH not in out
    assert "git rm" not in out
    assert "git-rm-rule" not in out


def test_skipping_every_step_leaves_nothing_to_do(repo, monkeypatch, capsys):
    _publish(repo, _settings(deny=()), TOML + SKIP_SETTINGS)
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


def test_skipped_step_is_left_out_of_the_pull_request(repo, commands, monkeypatch):
    _publish(repo, _settings(deny=()), TOML + SKIP_RM)

    assert _run_cli(monkeypatch, "--yes") == 0

    permissions = json.loads(_committed(repo))["permissions"]
    assert permissions == {"allow": ["Read"], "deny": DENY_LIST}
    assert "Permission changes" not in commands.created_pr()["--body"]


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


@pytest.mark.parametrize(("points", "listed"), [(3, True), (8, True), (5, False)])
def test_own_max_story_points_is_left_alone(repo, monkeypatch, capsys, points, listed):
    """init used to write 3, which looks the same as a value someone chose."""
    monkeypatch.setenv("AUTOLOOP_MAX_STORY_POINTS", "2")
    _publish(repo, _settings([GIT_RM_RULE]), TOML + f"max_story_points = {points}\n")

    assert _run_cli(monkeypatch, "--dry-run") == 0

    out = capsys.readouterr().out
    line = f"    max_story_points = {points} (the default is now 5; triage splits larger issues)"
    assert (line in out.splitlines()) is listed
    assert out.endswith("Nothing to do.\n")


@pytest.mark.parametrize(
    ("seconds", "listed"),
    [("900", True), ("1800", False), ("3600", False), ("900.5", False), ('"900"', False)],
)
def test_own_impl_timeout_is_left_alone(repo, monkeypatch, capsys, seconds, listed):
    """init used to write 900. Only a limit below the default can stop a good build."""
    monkeypatch.setenv("AUTOLOOP_TIMEOUT", "60")
    _publish(repo, _settings([GIT_RM_RULE]), TOML + f"impl_timeout = {seconds}\n")

    assert _run_cli(monkeypatch, "--dry-run") == 0

    out = capsys.readouterr().out
    line = "    impl_timeout = 900 (the default is now 1800; a build that takes longer is stopped)"
    assert (line in out.splitlines()) is listed
    assert ("impl_timeout" in out) is listed
    assert out.endswith("Nothing to do.\n")


def test_max_story_points_must_be_a_whole_number(repo, monkeypatch, capsys):
    _publish(repo, _settings([GIT_RM_RULE]), TOML + 'max_story_points = "3"\n')

    assert _run_cli(monkeypatch, "--dry-run") == 1
    assert "max_story_points in autoloop.toml must be a whole number" in capsys.readouterr().err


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
    _assert_fails(monkeypatch, capsys, "autoloop.toml not found on origin/main", "`autoloop setup`")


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


# --- deny-rules ---


def _run_with(repo, monkeypatch, capsys, settings: str) -> str:
    """Return the preview for a repo whose default branch has the given settings file."""
    _publish(repo, settings)
    assert _run_cli(monkeypatch, "--dry-run") == 0
    return capsys.readouterr().out


def _proposed(out: str) -> list[str]:
    """Return the deny rules that the preview lists under `Will change`."""
    section = out.partition("Will change:\n")[2].partition("\n\n")[0]
    prefix = f"    add to {DENY_KEY}: "
    return [line.removeprefix(prefix) for line in section.splitlines() if line.startswith(prefix)]


def test_deny_step_is_registered():
    assert upgrade.STEPS["deny-rules"] is deny_rules


def test_deny_list_entries_end_in_their_only_star():
    """_deny_covers() and _overlaps() rely on this."""
    for entry in DENY_LIST:
        pattern = _bash_pattern(entry)
        assert pattern is not None and pattern.index("*") == len(pattern) - 1


def test_only_missing_deny_rules_are_proposed(repo, monkeypatch, capsys):
    settings = _settings([GIT_RM_RULE], ["Bash(gh *)", "Read(.env)", "Bash(rm -rf*)"])

    out = _run_with(repo, monkeypatch, capsys, settings)

    assert _proposed(out) == ["Bash(git push*)", "Bash(git reset*)"]
    assert "Bash(gh *)" not in out
    assert "Bash(rm -rf*)" not in out
    assert "Needs a person" not in out
    assert MORE_ACCESS not in out


def test_deny_rule_that_would_block_an_allowed_command(repo, monkeypatch, capsys):
    settings = _settings([GIT_RM_RULE, "Bash(gh issue view*)"], ["Bash(git push*)"])

    out = _run_with(repo, monkeypatch, capsys, settings)

    assert _proposed(out) == ["Bash(git reset*)", "Bash(rm -rf*)"]
    message = next(line for line in out.splitlines() if "is left out" in line)
    assert "`Bash(gh issue view*)` in permissions.allow" in message
    assert "`Bash(gh *)`" in message
    assert '    "Bash(gh *)"' in out.splitlines()


@pytest.mark.parametrize(
    "settings",
    [
        json.dumps({"permissions": {"allow": [GIT_RM_RULE]}}),
        _settings([GIT_RM_RULE], []),
    ],
    ids=["missing", "empty"],
)
def test_every_deny_rule_is_proposed_when_there_are_none(repo, monkeypatch, capsys, settings):
    out = _run_with(repo, monkeypatch, capsys, settings)
    assert _proposed(out) == DENY_LIST
    assert "Needs a person" not in out


@pytest.mark.parametrize(
    "settings",
    [
        json.dumps({"permissions": {"allow": [GIT_RM_RULE], "deny": "Bash(git push*)"}}),
        "{not json",
    ],
    ids=["deny-not-a-list", "invalid-json"],
)
def test_unrecognised_settings_give_deny_rules_to_paste(repo, monkeypatch, capsys, settings):
    out = _run_with(repo, monkeypatch, capsys, settings)

    assert "Will change" not in out
    lines = out.splitlines()
    start = next(i for i, line in enumerate(lines) if line.endswith("to permissions.deny:")) + 1
    pasted = "".join(lines[start : start + len(DENY_LIST)])
    assert json.loads(f"[{pasted}]") == DENY_LIST


def test_ask_rule_also_keeps_a_deny_rule_out():
    permissions = {
        "allow": ["Bash(gh pr view*)"],
        "ask": ["Bash(gh pr create*)"],
        "deny": [rule for rule in DENY_LIST if rule != "Bash(gh *)"],
    }
    [message] = deny_rules(FakeState(json.dumps({"permissions": permissions})))
    assert isinstance(message, Message)
    assert "`Bash(gh pr view*)` in permissions.allow" in message.text
    assert "`Bash(gh pr create*)` in permissions.ask" in message.text


def test_covered_deny_rule_is_not_reported_as_a_conflict():
    """The commands are blocked already, so there is nothing to add or decide."""
    assert deny_rules(FakeState(_settings(["Bash(gh issue view*)"]))) == []


def test_tool_globs_count_in_deny_and_ask_but_not_in_allow():
    assert deny_rules(FakeState(_settings(deny=["*"]))) == []
    asks = deny_rules(FakeState(json.dumps({"permissions": {"ask": ["*"]}})))
    assert [json.loads(message.paste) for message in asks] == DENY_LIST
    change = Change(SETTINGS_PATH, DENY_KEY, tuple(DENY_LIST))
    assert deny_rules(FakeState(_settings(["*"], []))) == [change]


def test_allow_rules_from_init_do_not_conflict():
    settings = build_settings_allowlist("uv run pytest", "uv run ruff check")
    assert deny_rules(FakeState(json.dumps(settings))) == []
    del settings["permissions"]["deny"]
    change = Change(SETTINGS_PATH, DENY_KEY, tuple(DENY_LIST))
    assert deny_rules(FakeState(json.dumps(settings))) == [change]


@pytest.mark.parametrize(
    ("rule", "entry"),
    [
        ("Bash(git push*)", "Bash(git push*)"),
        ("Bash(git push *)", "Bash(git push*)"),
        ("Bash(git push:*)", "Bash(git push*)"),
        ("Bash(git *)", "Bash(git push*)"),
        ("Bash(git:*)", "Bash(git reset*)"),
        ("Bash(gh:*)", "Bash(gh *)"),
        ("Bash(gh*)", "Bash(gh *)"),
        ("Bash(rm *)", "Bash(rm -rf*)"),
        ("Bash(rm -r*)", "Bash(rm -rf*)"),
        ("Bash(*)", "Bash(gh *)"),
        ("Bash", "Bash(gh *)"),
    ],
)
def test_equivalent_or_broader_deny_rule_counts_as_present(rule, entry):
    assert _deny_covers(rule, entry)
    others = [other for other in DENY_LIST if other != entry]
    assert deny_rules(FakeState(_settings(deny=[*others, rule]))) == []


@pytest.mark.parametrize(
    ("rule", "entry"),
    [
        ("Bash(git push)", "Bash(git push*)"),
        ("Bash(git push --force*)", "Bash(git push*)"),
        ("Bash(git push * main)", "Bash(git push*)"),
        ("Bash(git reset --hard*)", "Bash(git reset*)"),
        ("Bash(gh pr merge*)", "Bash(gh *)"),
        ("Read(git push*)", "Bash(git push*)"),
    ],
)
def test_narrower_deny_rule_does_not_count_as_present(rule, entry):
    assert not _deny_covers(rule, entry)
    others = [other for other in DENY_LIST if other != entry]
    change = Change(SETTINGS_PATH, DENY_KEY, (entry,))
    assert deny_rules(FakeState(_settings(deny=[*others, rule]))) == [change]


@pytest.mark.parametrize(
    ("rule", "entry", "expected"),
    [
        ("Bash(gh issue view*)", "Bash(gh *)", True),
        ("Bash(gh issue list)", "Bash(gh *)", True),
        ("Bash(gh:*)", "Bash(gh *)", True),
        ("Bash(gh)", "Bash(gh *)", True),
        ("Bash(g*)", "Bash(gh *)", True),
        ("Bash(* --version)", "Bash(gh *)", True),
        ("Bash(git *)", "Bash(git push*)", True),
        ("Bash(git * main)", "Bash(git push*)", True),
        ("Bash(rm *)", "Bash(rm -rf*)", True),
        ("Bash(*)", "Bash(rm -rf*)", True),
        ("Bash", "Bash(rm -rf*)", True),
        ("Bash(ghq *)", "Bash(gh *)", False),
        ("Bash(git status)", "Bash(git push*)", False),
        ("Bash(git pus)", "Bash(git push*)", False),
        ("Bash(rm docs/*)", "Bash(rm -rf*)", False),
        ("Bash(echo gh *)", "Bash(gh *)", False),
        ("Read", "Bash(gh *)", False),
    ],
)
def test_overlaps(rule, entry, expected):
    assert _overlaps(rule, entry) is expected


@pytest.mark.parametrize(
    ("rule", "expected"),
    [
        ("Bash", "*"),
        ("Bash(git rm:*)", "git rm *"),
        ("Bash(git:* push)", "git:* push"),
        ("Read(docs/*)", None),
    ],
)
def test_bash_pattern(rule, expected):
    assert _bash_pattern(rule) == expected


@pytest.mark.parametrize(
    ("pattern", "command", "expected"),
    [("git * main", "git push main", True), ("git", "git push", False), ("", "", True)],
)
def test_pattern_matches(pattern, command, expected):
    assert _pattern_matches(pattern, command) is expected


def test_resolve_tool_globs():
    rules = ["*", "B*", "mcp__*", "Bash(gh *)", "Read"]
    assert _resolve_tool_globs(rules) == ["Bash", "Bash", "mcp__*", "Bash(gh *)", "Read"]


# --- external-label ---

UP_TO_DATE = _settings([GIT_RM_RULE])
LISTED = (
    TOML + 'triage_labels = [\n    "ready",  # first\n    # Résumé — nicht ändern\n    "mine",\n]\n'
)
LISTED_AFTER = LISTED.replace('    "mine",\n', '    "mine",\n    "external",\n')
CREATE_LINE = '    create the label "external"\n'
ENTRY_LINE = '    add "external" to triage_labels\n'
SKIP_LABEL = '[upgrade]\nskip = ["external-label", "question-label"]\n'


def test_label_and_list_entry_are_added(repo, commands, monkeypatch, capsys):
    commands.labels = ["ready", "question"]
    _publish(repo, UP_TO_DATE, LISTED)
    before = _dirty_checkout(repo)

    assert _run_cli(monkeypatch, answer="y") == 0

    out = capsys.readouterr().out
    assert f"  autoloop.toml\n{ENTRY_LINE}  GitHub\n{CREATE_LINE}" in out
    assert 'Create the label "external" on GitHub now, and open a pull request' in out
    color, description = next(label[1:] for label in LABELS if label[0] == "external")
    assert commands.label_writes() == [
        ["gh", "label", "create", "external", "--repo", "acme-corp/widget"]
        + ["--color", color, "--description", description]
    ]
    assert _committed(repo, "autoloop.toml") == LISTED_AFTER
    assert _changed_files(repo) == ["autoloop.toml"]
    body = commands.created_pr()["--body"]
    assert '  - `add "external" to triage_labels`' in body
    assert "create the label" not in body
    _assert_checkout_unchanged(repo, before)


@pytest.mark.parametrize(("flags", "answer"), [(["--dry-run", "--yes"], None), ([], "n")])
def test_label_is_not_created_without_a_yes(repo, commands, monkeypatch, capsys, flags, answer):
    commands.labels = ["question"]
    _publish(repo, UP_TO_DATE, LISTED)

    assert _run_cli(monkeypatch, *flags, answer=answer) == 0

    out = capsys.readouterr().out
    assert CREATE_LINE in out and ENTRY_LINE in out
    commands.assert_nothing_published()


def test_only_a_missing_label_opens_no_pull_request(repo, commands, monkeypatch, capsys):
    commands.labels = ["question"]
    # An open pull request doesn't matter when there is nothing to put into one.
    commands.open_prs = [{"url": PR_URL, "isCrossRepository": False}]
    _publish(repo, UP_TO_DATE, TOML)

    assert _run_cli(monkeypatch, answer="y") == 0

    out = capsys.readouterr().out
    assert 'Create the label "external" on GitHub? [y/N]' in out
    assert out.endswith('Created the label "external".\n')
    assert "autoloop.toml" not in out
    assert len(commands.label_writes()) == 1
    assert not [cmd for cmd in commands.calls if cmd[:2] in (["gh", "pr"], ["git", "push"])]


def test_yes_creates_the_label_without_asking(repo, commands, monkeypatch):
    commands.labels = ["question"]
    _publish(repo, UP_TO_DATE, TOML)
    assert _run_cli(monkeypatch, "--yes") == 0
    assert len(commands.label_writes()) == 1


@pytest.mark.parametrize("name", ["external", "External"])
def test_existing_label_is_found_and_left_alone(repo, commands, monkeypatch, capsys, name):
    commands.labels = [*(f"label-{n}" for n in range(40)), "question", name]
    _publish(repo, UP_TO_DATE, TOML)
    assert _run_cli(monkeypatch, "--yes") == 0
    assert "Nothing to do." in capsys.readouterr().out
    assert commands.label_writes() == []


def test_failed_label_lookup_is_an_error(repo, commands, monkeypatch, capsys):
    commands.failures["gh label list"] = "HTTP 502"
    _publish(repo, _settings(), LISTED)
    assert _run_cli(monkeypatch, "--yes") == 1
    captured = capsys.readouterr()
    assert "gh label list failed (exit 1): HTTP 502" in captured.err
    assert "Will change" not in captured.out
    commands.assert_nothing_published()


@pytest.mark.parametrize("output", ["not json", "[1]", '[{"id": 1}]'])
def test_unreadable_label_list_is_an_error(monkeypatch, output):
    done = subprocess.CompletedProcess([], 0, output, "")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: done)
    with pytest.raises(UpgradeError, match="could not read gh label list output"):
        upgrade.missing_labels(AutoLoopConfig())


def test_failed_label_creation_opens_no_pull_request(repo, commands, monkeypatch, capsys):
    commands.labels = ["question"]
    commands.failures["gh label create"] = "HTTP 403"
    _publish(repo, _settings(), LISTED)
    before = _dirty_checkout(repo)
    assert _run_cli(monkeypatch, "--yes") == 1
    assert "HTTP 403" in capsys.readouterr().err
    assert not [cmd for cmd in commands.calls if cmd[:2] == ["git", "push"]]
    _assert_checkout_unchanged(repo, before)


@pytest.mark.parametrize("labels", ["", 'triage_labels = ["ready", "external"]\n'])
def test_toml_is_left_alone_when_nothing_is_missing(repo, commands, monkeypatch, labels):
    toml = TOML + labels
    _publish(repo, _settings(), toml)
    assert _run_cli(monkeypatch, "--yes") == 0
    assert _committed(repo, "autoloop.toml") == toml


@pytest.mark.parametrize("value", ["[1]", '"ready"', '["""ready"""]'])
def test_label_list_in_another_shape_gives_text_to_paste(
    repo, commands, monkeypatch, capsys, value
):
    commands.labels = ["question"]
    _publish(repo, UP_TO_DATE, f"{TOML}triage_labels = {value}\n")

    assert _run_cli(monkeypatch, "--yes") == 0

    out = capsys.readouterr().out
    assert '\n    "external"\n' in out.partition("Needs a person:")[2]
    assert ENTRY_LINE not in out
    # The label doesn't depend on the list.
    assert len(commands.label_writes()) == 1
    assert not [cmd for cmd in commands.calls if cmd[:2] == ["git", "push"]]


def test_external_label_can_be_skipped(repo, commands, monkeypatch, capsys):
    commands.labels = ["question"]
    _publish(repo, UP_TO_DATE, LISTED + SKIP_LABEL)
    assert _run_cli(monkeypatch, "--yes") == 0
    assert "Nothing to do." in capsys.readouterr().out
    assert not [cmd for cmd in commands.calls if cmd[0] == "gh"]


@pytest.mark.parametrize("name", ["question", "Question", None])
def test_missing_question_label_is_created(repo, commands, monkeypatch, name):
    commands.labels = ["external", *([name] if name else [])]
    _publish(repo, UP_TO_DATE, LISTED_AFTER)

    assert _run_cli(monkeypatch, "--yes") == 0

    created = [cmd[3] for cmd in commands.label_writes()]
    assert created == ([] if name else ["question"])
    assert not [cmd for cmd in commands.calls if cmd[:2] in (["gh", "pr"], ["git", "push"])]


def test_config_from_init_needs_no_label_change(repo, commands, monkeypatch, capsys):
    _publish(
        repo, UP_TO_DATE, TOML + TOML_TEMPLATE.partition("protected_paths")[2].partition("\n")[2]
    )
    assert _run_cli(monkeypatch, "--dry-run") == 0
    assert "Nothing to do." in capsys.readouterr().out


def test_second_run_after_the_merge_finds_nothing(repo, commands, monkeypatch, capsys):
    commands.labels = ["question"]
    _publish(repo, _settings(), LISTED)
    assert _run_cli(monkeypatch, "--yes") == 0
    pr = commands.created_pr()
    assert "Permission changes" in pr["--body"]
    assert _changed_files(repo) == [SETTINGS_PATH, "autoloop.toml"]

    _git(repo.parent / "origin.git", "update-ref", "refs/heads/main", BRANCH)
    commands.calls.clear()
    capsys.readouterr()

    assert _run_cli(monkeypatch, "--yes") == 0
    assert "Nothing to do." in capsys.readouterr().out
    commands.assert_nothing_published()


# --- A config without a valid repo (#725) ---

NO_REPO = pytest.mark.parametrize(
    ("toml", "shown", "problem"),
    [
        ('verify_cmd = "true"\n', "(not set)", "repo is not set in autoloop.toml."),
        ('repo = "fox"\n', "fox", "sets it to 'fox'"),
    ],
    ids=["missing", "invalid"],
)


@NO_REPO
def test_preview_works_without_a_valid_repo(
    repo, commands, monkeypatch, capsys, toml, shown, problem
):
    _publish(repo, _settings(), toml, workflow=None)
    assert _run_cli(monkeypatch, "--dry-run") == 0
    out = capsys.readouterr().out
    assert f"Repo: {shown}\n" in out
    assert "add to permissions.allow: Bash(git rm *)" in out
    needs_a_person = out.partition("Needs a person:")[2]
    assert problem in needs_a_person
    assert '\n    repo = "owner/name"\n' in needs_a_person
    assert "\n    autoloop init --repo owner/name\n" in needs_a_person
    assert not [cmd for cmd in commands.calls if cmd[0] == "gh"]


@NO_REPO
def test_no_pull_request_without_a_valid_repo(
    repo, commands, monkeypatch, capsys, toml, shown, problem
):
    _publish(repo, _settings(), toml)
    assert _run_cli(monkeypatch, "--yes") == 1
    captured = capsys.readouterr()
    assert "Will change:" in captured.out
    assert captured.err.startswith("Error: can't open a pull request: repo ")
    assert problem in captured.err
    commands.assert_nothing_published()
    assert not [cmd for cmd in commands.calls if cmd[0] == "gh"]


def test_without_a_repo_and_nothing_to_change(repo, commands, monkeypatch, capsys):
    _publish(repo, UP_TO_DATE, 'verify_cmd = "true"\n')
    assert _run_cli(monkeypatch, "--yes") == 0
    assert "repo is not set in autoloop.toml." in capsys.readouterr().out
    assert not [cmd for cmd in commands.calls if cmd[0] == "gh"]


def test_docs_list_every_step():
    page = (Path(__file__).parent.parent / "docs" / "upgrading.md").read_text()
    documented = [name for name in upgrade.STEPS if f"| `{name}` | " in page]
    assert documented == list(upgrade.STEPS)


def test_list_entry_is_added_to_the_file_as_it_is_now(tmp_path):
    """Another step may have edited the file after this one read it."""
    file = tmp_path / "autoloop.toml"
    file.write_text(LISTED.replace('"mine"', '"edited-later"') + "timeout = 5\n")
    upgrade.TomlListEntry("triage_labels", "external").apply(tmp_path)
    expected = LISTED_AFTER.replace('"mine"', '"edited-later"') + "timeout = 5\n"
    assert file.read_text() == expected


def test_edit_that_fails_the_toml_check_gives_text_to_paste(repo, commands, monkeypatch, capsys):
    """The only list that can be edited is inside a string, so the parsed result would be wrong."""
    toml = f'{TOML}note = """\ntriage_labels = ["x"]\n"""\ntriage_labels = [1]\n'
    _publish(repo, UP_TO_DATE, toml)
    assert _run_cli(monkeypatch, "--yes") == 0
    out = capsys.readouterr().out
    assert '\n    "external"\n' in out.partition("Needs a person:")[2]
    assert "Will change" not in out
    commands.assert_nothing_published()


def test_all_kinds_of_change_are_shown_with_permissions_first():
    changes = [
        ForkCondition(),
        upgrade.TomlListEntry("triage_labels", "external"),
        NewPins(("v0.1.0",), (0, 2, 0)),
        RM_CHANGE,
    ]
    preview = format_preview(AutoLoopConfig(default_branch="trunk"), changes)
    body = format_pr_body(upgrade._file_changes(changes))
    assert f"    add to permissions.allow: {GIT_RM_RULE}  {MORE_ACCESS}\n" in preview
    assert body.startswith("## Permission changes\n")
    for text in (preview, body.partition("## All changes")[2]):
        positions = [text.index(change.summary[0]) for change in (RM_CHANGE, *changes[:3])]
        assert positions[0] == min(positions)
        assert text.count(WORKFLOW_PATH) == 1


def test_workflow_change_alone_is_not_a_permission_change():
    body = format_pr_body([ForkCondition()])
    assert "Permission changes" not in body and MORE_ACCESS not in body
    assert f"- `{WORKFLOW_PATH}`\n  - `{ForkCondition().summary[0]}`\n" in body

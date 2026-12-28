"""Tests for `autoloop setup`: real git against a local bare origin, with gh and claude stubbed."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import pytest

from autoloop import __version__, init, setup_repo, upgrade
from autoloop.cli import main
from autoloop.init import DENY_LIST, LABELS, build_settings_allowlist
from autoloop.setup_repo import SETUP_BRANCH, _covers

PR_URL = "https://github.com/example/fox/pull/7"
SETTINGS = ".claude/settings.json"
WORKFLOW = ".github/workflows/autoloop-cleanup.yml"
OK = f"{shlex.quote(sys.executable)} -c pass"
NPM = {"package.json": json.dumps({"scripts": {"test": "jest"}}), "src/a/b.test.ts": ""}
# A test command that works anywhere: pytest configured, with one file that matches.
QUESTION = "Open a pull request with this setup? [Y/n]"

_REAL_RUN = subprocess.run


def _git(cwd: Path, *args: str) -> str:
    done = _REAL_RUN(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout.strip()


class World:
    """The user's clone, its origin and GitHub. Stands in for subprocess.run.

    git is real, except that its github.com is the bare repo. `failures["gh pr create"]` and the
    like make a command fail with that stderr.
    """

    def __init__(self, tmp_path: Path):
        self.origin = tmp_path / "remotes" / "example" / "fox.git"
        self.clone = tmp_path / "fox"
        self.calls: list[list[str]] = []
        self.shell: list[str] = []
        self.failures: dict[str, str] = {}
        self.github = {"viewerPermission": "ADMIN", "hasIssuesEnabled": True, "isArchived": False}
        self.labels: list[str] = []
        self.issues: list[dict] = []
        self.prs: list[dict] = []
        self.released = True
        self.test_exit = 0

    def commit(self, files: dict[str, str], branch: str = "main") -> None:
        """Create origin and the clone with *files* on *branch*."""
        self.origin.mkdir(parents=True)
        _git(self.origin, "init", "--bare", "-b", branch)
        self.clone.mkdir()
        _git(self.clone, "init", "-b", branch)
        for name, content in files.items():
            path = self.clone / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode())
        _git(self.clone, "add", "--all", "--force")
        _git(self.clone, "commit", "-m", "init")
        # Serve git@github.com:example/fox.git from the bare repo, without a network.
        ssh = self.origin.parents[2] / "ssh"
        ssh.write_text(
            f'#!/bin/sh\nfor last; do :; done\ncd "{self.origin.parents[1]}" && eval "$last"\n'
        )
        ssh.chmod(0o755)
        _git(self.clone, "config", "core.sshCommand", str(ssh))
        _git(self.clone, "config", "ssh.variant", "simple")
        _git(self.clone, "remote", "add", "origin", "git@github.com:example/fox.git")
        _git(self.clone, "push", "origin", branch)

    def __call__(self, cmd, **kwargs):
        if kwargs.get("shell"):
            self.shell.append(cmd)
            return subprocess.CompletedProcess(cmd, self.test_exit, "", "")
        self.calls.append(cmd)
        name = " ".join(cmd[:3] if cmd[0] == "gh" else cmd[:2])
        if (stderr := self.failures.get(name)) is not None:
            if kwargs.get("text"):
                return subprocess.CompletedProcess(cmd, 1, "", stderr)
            return subprocess.CompletedProcess(cmd, 1, b"", stderr.encode())
        if cmd[0] == "claude":
            return subprocess.CompletedProcess(cmd, 0, '--settings {"loggedIn": true}', "")
        if cmd[0] == "gh":
            return subprocess.CompletedProcess(cmd, 0, self._gh(name, cmd), "")
        if cmd[:3] == ["git", "ls-remote", "--tags"]:
            return subprocess.CompletedProcess(cmd, 0, b"tag\n" if self.released else b"", b"")
        assert cmd[0] == "git", f"unexpected command: {cmd}"
        return _REAL_RUN(cmd, **kwargs)

    def _gh(self, name: str, cmd: list[str]) -> str:
        if name == "gh repo view":
            return json.dumps(self.github)
        if name == "gh label list":
            return json.dumps([{"name": label} for label in self.labels])
        if name == "gh label create":
            assert "--force" not in cmd, "setup must not change a label that exists"
            self.labels.append(cmd[3])
        if name == "gh issue list":
            return json.dumps(self.issues)
        if name == "gh issue create":
            self.issues.append({"number": 2})
            return "https://github.com/example/fox/issues/2\n"
        if name == "gh pr list":
            return json.dumps(self.prs)
        if name == "gh pr create":
            self.prs.append({"url": PR_URL, "isCrossRepository": False})
            return f"{PR_URL}\n"
        return ""

    def snapshot(self) -> list[str]:
        """Everything in the clone and on the default branch that setup must not change."""
        branches = _git(self.clone, "for-each-ref", "--format=%(refname) %(objectname)")
        return [
            _git(self.clone, "status", "--porcelain", "--ignored"),
            _git(self.clone, "stash", "list"),
            _git(self.clone, "symbolic-ref", "HEAD"),
            _git(self.clone, "worktree", "list"),
            # Pushing records the new branch under refs/remotes/.
            "\n".join(ref for ref in branches.splitlines() if f"origin/{SETUP_BRANCH}" not in ref),
        ]

    def writes(self) -> list[str]:
        """Return the gh calls that change something on GitHub."""
        reads = ("view", "list", "status")
        return [" ".join(cmd[:3]) for cmd in self.calls if cmd[0] == "gh" and cmd[2] not in reads]

    def branches(self) -> list[str]:
        return _git(self.origin, "for-each-ref", "--format=%(refname:short)").split()

    def published(self, path: str) -> str:
        """Return the file *path* on the pull request's branch."""
        done = _REAL_RUN(
            ["git", "show", f"{SETUP_BRANCH}:{path}"], cwd=self.origin, capture_output=True
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.decode()

    def config(self) -> dict:
        return tomllib.loads(self.published("autoloop.toml"))

    def pr_body(self) -> str:
        (cmd,) = [cmd for cmd in self.calls if cmd[:3] == ["gh", "pr", "create"]]
        return cmd[cmd.index("--body") + 1]

    def merge(self, branch: str = "main") -> None:
        _git(self.origin, "update-ref", f"refs/heads/{branch}", f"refs/heads/{SETUP_BRANCH}")
        self.prs.clear()
        _git(self.clone, "pull", "origin", branch)


@pytest.fixture()
def world(tmp_path, monkeypatch) -> World:
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test Bot")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "bot@example.com")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("AUTOLOOP_REPO", raising=False)
    monkeypatch.delenv("JEV_MODE", raising=False)
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setattr("autoloop.doctor.check_claude_session", lambda ctx: (True, "none"))
    stub = World(tmp_path)
    monkeypatch.setattr(subprocess, "run", stub)
    return stub


@pytest.fixture()
def run(world, monkeypatch):
    """Run `autoloop setup` in the clone and return its exit code.

    *answers* are typed at the questions, one each. Without them there is no terminal, and
    reading input fails the test.
    """

    def _run(*flags: str, answers: list[str] | None = None, command: str = "setup") -> int:
        left = list(answers or [])

        def reply(prompt=""):
            assert answers is not None, "read input without a terminal"
            print(prompt)
            if not left:
                raise EOFError
            return left.pop(0)

        monkeypatch.setattr("builtins.input", reply)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: answers is not None, raising=False)
        monkeypatch.setattr(sys, "argv", ["autoloop", command, *flags])
        monkeypatch.chdir(world.clone)
        try:
            main()
        except SystemExit as exc:
            assert not left, f"never asked for {left}"
            return exc.code or 0
        return 0

    return _run


def _assert_nothing_created(world: World) -> None:
    assert world.writes() == []
    assert SETUP_BRANCH not in world.branches()


# --- The whole way ---


@pytest.mark.parametrize(
    ("files", "verify_cmd", "lint_cmd", "pattern"),
    [
        (NPM, "npm test", "", "src/**/*.test.*"),
        (
            {
                "pyproject.toml": '[dependency-groups]\ndev = ["pytest", "ruff"]\n',
                "uv.lock": "",
                "tests/test_fox.py": "",
            },
            "uv run pytest",
            "uv run ruff check",
            "tests/*.py",
        ),
        ({"go.mod": "module fox\n", "fox_test.go": ""}, "go test ./...", "", "*_test.go"),
    ],
)
def test_yes_opens_a_pull_request_without_other_flags(
    world, run, capsys, files, verify_cmd, lint_cmd, pattern
):
    world.commit(files)
    main_before = _git(world.origin, "rev-parse", "main")
    assert run("--yes") == 0
    assert PR_URL in capsys.readouterr().out
    config = world.config()
    assert config["repo"] == "example/fox"
    assert config["verify_cmd"] == verify_cmd
    assert config.get("lint_command", "") == lint_cmd
    assert config["test_pattern"] == pattern
    assert "default_branch" not in config
    assert world.shell == [verify_cmd], "the test command runs once"
    assert _git(world.origin, "rev-parse", "main") == main_before
    assert world.labels == [name for name, _, _ in LABELS]
    assert world.issues


def test_after_the_merge_doctor_passes_and_upgrade_has_nothing_to_do(world, run, capsys):
    world.commit(NPM)
    assert run("--yes") == 0
    world.merge()
    capsys.readouterr()
    assert run(command="doctor") == 0
    assert "\u2717" not in capsys.readouterr().out
    assert run(command="upgrade") == 0
    out = capsys.readouterr().out
    assert "Nothing to do." in out
    assert "Left alone" not in out


def test_default_branch_other_than_main(world, run, capsys):
    world.commit(NPM, branch="develop")
    assert run("--yes") == 0
    assert world.config()["default_branch"] == "develop"
    (create,) = [cmd for cmd in world.calls if cmd[:3] == ["gh", "pr", "create"]]
    assert create[create.index("--base") + 1] == "develop"
    world.merge("develop")
    capsys.readouterr()
    assert run(command="doctor") == 0


def test_the_checkout_stays_as_it_is(world, run):
    world.commit({**NPM, ".gitignore": "*.log\n"})
    _git(world.clone, "checkout", "-b", "my-work")
    (world.clone / "package.json").write_text("half-finished \u2014 \u00fcber")
    (world.clone / "new.txt").write_text("new")
    (world.clone / "debug.log").write_text("ignored")
    _git(world.clone, "add", "package.json")
    before = world.snapshot()
    assert run("--yes") == 0
    assert world.snapshot() == before
    assert SETUP_BRANCH in world.branches()


def test_runs_from_a_subfolder(world, run, monkeypatch, capsys):
    world.commit(NPM)
    monkeypatch.chdir(world.clone / "src")
    assert setup_repo.run_setup(Path.cwd(), setup_repo.Options(yes=True), lambda: False) == 0
    assert world.config()["verify_cmd"] == "npm test"
    assert not (world.clone / "src" / "autoloop.toml").exists()


def test_files_are_those_of_init(world, run, tmp_path, monkeypatch):
    world.commit({**NPM, ".gitignore": "*.log\n"})
    assert run("--yes", "--reviewer", "jordan-example", "--lint-cmd", "npm run lint") == 0
    target = tmp_path / "by-init"
    target.mkdir()
    (target / ".gitignore").write_text("*.log\n")
    monkeypatch.chdir(target)
    init.run_init(
        "example/fox", "jordan-example", "npm test", "npm run lint", force=True, skip_labels=True
    )
    for name in (SETTINGS, ".gitignore"):
        assert world.published(name) == (target / name).read_text()
    pinned = (target / WORKFLOW).read_text().replace("autoloop@main", f"autoloop@v{__version__}")
    assert world.published(WORKFLOW) == pinned
    lines = world.published("autoloop.toml").splitlines()
    assert [line for line in lines if not line.startswith("lint_command")] == (
        target / "autoloop.toml"
    ).read_text().splitlines()
    assert 'lint_command = "npm run lint"' in lines


def test_unreleased_version_is_not_pinned(world, run):
    world.commit(NPM)
    world.released = False
    assert run("--yes") == 0
    assert world.published(WORKFLOW).count("autoloop@main") == 2


@pytest.mark.parametrize(
    "command",
    [
        'npm test -- --grep "\u00fcber \u2014 fox"',
        "npm test -- --grep 'a && b; c'",
        r"pytest -k 'a\b'",
    ],
)
def test_commands_survive_quotes_and_non_ascii(world, run, command):
    world.commit(NPM)
    assert run("--yes", "--verify-cmd", command, "--lint-cmd", command) == 0
    config = world.config()
    assert (config["verify_cmd"], config["lint_command"]) == (command, command)
    allow = json.loads(world.published(SETTINGS))["permissions"]["allow"]
    assert f"Bash({command}*)" in allow
    assert command in world.shell


# --- Questions ---


def test_enter_means_yes(world, run, capsys):
    world.commit(NPM)
    assert run(answers=[""]) == 0
    out = capsys.readouterr().out
    # What agents may do has to be on the screen before the question.
    assert (
        out.index("Agents will be allowed to") < out.index("They can't push") < out.index(QUESTION)
    )
    assert SETUP_BRANCH in world.branches()


@pytest.mark.parametrize("answers", [["n"], ["what?", "NO"], []])
def test_no_or_ctrl_d_changes_nothing(world, run, capsys, answers):
    world.commit(NPM)
    before = world.snapshot()
    assert run(answers=answers) == 0
    assert capsys.readouterr().out.rstrip().endswith("Nothing was changed.")
    assert world.snapshot() == before
    _assert_nothing_created(world)


TWO = {**NPM, "Makefile": "test:\n\ttrue\n"}


@pytest.mark.parametrize(
    ("answers", "command"),
    [
        (["2", ""], "make test"),
        (["9", "", "1", "y"], "npm test"),
        (["npm run all", ""], "npm run all"),
    ],
)
def test_two_test_commands_lead_to_a_question(world, run, answers, command):
    world.commit(TWO)
    assert run(answers=answers) == 0
    assert world.config()["verify_cmd"] == command


@pytest.mark.parametrize("files", [TWO, {"README.md": "fox"}])
@pytest.mark.parametrize("flags", [["--yes"], [], ["--dry-run"]])
def test_unclear_test_command_without_a_question(world, run, capsys, files, flags):
    world.commit(files)
    assert run(*flags) == 2
    err = capsys.readouterr().err
    assert "autoloop setup --verify-cmd " in err
    assert "Nothing was changed." in err
    _assert_nothing_created(world)


def test_missing_test_command_is_explained_and_asked_for(world, run, capsys):
    world.commit({"README.md": "fox"})
    assert run(answers=["./check.sh", ""]) == 0
    assert "autoloop needs one to check its work" in capsys.readouterr().out
    assert world.config()["verify_cmd"] == "./check.sh"


LINTS = {
    "package.json": json.dumps({"scripts": {"test": "jest", "lint": "eslint ."}}),
    "Makefile": "lint:\n\ttrue\n",
}


def test_lint_command_next_to_the_test_command_wins(world, run):
    world.commit(LINTS)
    assert run("--yes") == 0
    assert world.config()["lint_command"] == "npm run lint"


def test_two_lint_commands_elsewhere_are_unclear(world, run, capsys):
    world.commit(LINTS)
    assert run("--yes", "--verify-cmd", OK) == 2
    assert "autoloop setup --lint-cmd 'npm run lint'" in capsys.readouterr().err
    _assert_nothing_created(world)
    assert run("--verify-cmd", OK, answers=["0", ""]) == 0
    assert "lint_command" not in world.config()


def test_flags_override_detection(world, run, capsys):
    world.commit(TWO)
    flags = ["--verify-cmd", OK, "--lint-cmd", "", "--test-pattern", "checks/*"]
    assert run("--yes", "--repo", "Example/Fox", "--reviewer", "jordan-example", *flags) == 0
    config = world.config()
    assert config["repo"] == "Example/Fox"
    assert (config["verify_cmd"], config["test_pattern"]) == (OK, "checks/*")
    assert config["pr_reviewer"] == "jordan-example"
    assert "lint_command" not in config


def test_no_terminal(world, run, capsys):
    world.commit(NPM)
    assert run() == 2
    captured = capsys.readouterr()
    assert "npm test" in captured.out
    assert "`autoloop setup --yes`" in captured.err
    _assert_nothing_created(world)


@pytest.mark.parametrize("flags", [["--dry-run"], ["--dry-run", "--yes"]])
def test_dry_run(world, run, capsys, flags):
    world.commit(NPM)
    before = world.snapshot()
    assert run(*flags) == 0
    out = capsys.readouterr().out
    assert "Agents will be allowed to" in out
    assert "Nothing was changed." in out
    assert world.snapshot() == before
    _assert_nothing_created(world)
    assert world.shell == []


# --- Existing files and labels ---


def test_existing_labels_are_left_alone(world, run, capsys):
    world.commit(NPM)
    world.labels = ["Ready", "p1", "mine"]
    assert run("--yes") == 0
    created = [cmd[3] for cmd in world.calls if cmd[:3] == ["gh", "label", "create"]]
    assert created == [name for name, _, _ in LABELS if name not in ("ready", "p1")]


def test_existing_settings_are_extended(world, run, capsys):
    settings = {"permissions": {"allow": ["Read", "Bash(npm:*)"]}, "model": "fox"}
    world.commit({**NPM, SETTINGS: json.dumps(settings, indent=4)})
    assert run(answers=[""]) == 0
    out = capsys.readouterr().out
    assert out.index("add to permissions.allow: Edit  GIVES AGENTS MORE ACCESS") < out.index(
        QUESTION
    )
    published = json.loads(world.published(SETTINGS))
    assert published["model"] == "fox"
    allow = published["permissions"]["allow"]
    assert allow[:2] == ["Read", "Bash(npm:*)"]
    assert "Bash(npm test*)" not in allow, "Bash(npm:*) covers it"
    assert "Bash(git commit *)" in allow
    assert published["permissions"]["deny"] == DENY_LIST
    assert "`add to permissions.allow: Edit" in world.pr_body()
    world.merge()
    assert run(command="upgrade") == 0
    assert "Nothing to do." in capsys.readouterr().out


def test_complete_settings_are_not_part_of_the_pull_request(world, run, capsys):
    text = json.dumps(build_settings_allowlist("npm test"))
    world.commit({**NPM, SETTINGS: text})
    assert run("--yes") == 0
    assert "is kept as it is" in capsys.readouterr().out
    assert world.published(SETTINGS) == text
    assert f"- `{SETTINGS}`:" not in world.pr_body()


def test_rules_the_user_blocked_are_not_added(world, run, capsys):
    permissions = {"deny": ["Bash(git commit *)"], "ask": ["Edit"]}
    world.commit({**NPM, SETTINGS: json.dumps({"permissions": permissions})})
    assert run("--yes") == 0
    out = capsys.readouterr().out
    assert "has a rule in permissions.deny that stops agents from using `Bash(git commit *)`" in out
    assert "has a rule in permissions.ask that stops agents from using `Edit`" in out
    published = json.loads(world.published(SETTINGS))["permissions"]
    assert not {"Bash(git commit *)", "Edit"} & set(published["allow"])
    assert published["ask"] == ["Edit"]


def test_unreadable_settings_are_left_alone(world, run, capsys):
    world.commit({**NPM, SETTINGS: "{oops"})
    assert run("--yes") == 0
    out = capsys.readouterr().out
    assert "is not valid JSON" in out
    assert '"Bash(npm test*)"' in out, "the rules to paste"
    assert world.published(SETTINGS) == "{oops"


def test_ignored_claude_folder_is_committed_anyway(world, run):
    world.commit({**NPM, ".gitignore": ".claude/\r\n"})
    assert run("--yes") == 0
    assert json.loads(world.published(SETTINGS))["permissions"]["allow"]
    assert world.published(".gitignore") == (
        ".claude/\r\nautoloop/run_history.jsonl\r\n.autoloop.lock\r\n"
    )


@pytest.mark.parametrize(
    ("rules", "rule", "covered"),
    [
        (["Bash(git *)"], "Bash(git add *)", True),
        (["Bash"], "Bash(git status)", True),
        (["Bash(git status)"], "Bash(git status)", True),
        (["Bash(git add)"], "Bash(git add *)", False),
        (["Bash(npm test)"], "Bash(npm test*)", False),
        (["Bash(npm test:*)"], "Bash(npm test*)", True),
        (["Edit(**)"], "Edit", True),
        (["Edit(src/**)"], "Edit", False),
    ],
)
def test_covers(rules, rule, covered):
    assert _covers(rules, rule) is covered


# --- Already set up ---


def test_repo_that_uses_autoloop(world, run, capsys):
    world.commit({**NPM, "autoloop.toml": 'repo = "example/fox"\n'})
    assert run("--yes") == 0
    out = capsys.readouterr().out
    assert "`autoloop upgrade`" in out and "`git pull`" in out
    _assert_nothing_created(world)


def test_open_setup_pull_request(world, run, capsys):
    world.commit(NPM)
    world.prs = [{"url": PR_URL, "isCrossRepository": False}]
    assert run("--yes") == 0
    assert PR_URL in capsys.readouterr().out
    _assert_nothing_created(world)


# --- Errors ---


def _origin(world: World, url: str | None) -> None:
    args = ["remove", "origin"] if url is None else ["set-url", "origin", url]
    _git(world.clone, "remote", *args)


def test_outside_a_git_repo(tmp_path, world, capsys):
    assert setup_repo.run_setup(tmp_path, setup_repo.Options(yes=True), lambda: False) == 1
    assert "`gh repo clone owner/name`" in capsys.readouterr().err


def test_no_origin(world, run, capsys):
    world.commit(NPM)
    _origin(world, None)
    assert run("--yes") == 1
    assert "gh repo create --source . --push" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("url", "flags", "code", "hint"),
    [
        ("/srv/git/fox.git", [], 2, "autoloop setup --repo owner/name"),
        ("git@github.com:example/hen.git", ["--repo", "example/fox"], 1, "git remote set-url"),
        ("git@github.com:example/fox.git", ["--repo", "fox"], 2, "must look like owner/name"),
    ],
)
def test_repo_that_does_not_fit(world, run, capsys, url, flags, code, hint):
    world.commit(NPM)
    _origin(world, url)
    assert run("--yes", *flags) == code
    assert hint in capsys.readouterr().err
    _assert_nothing_created(world)


def test_origin_without_a_commit(world, run, capsys):
    world.commit(NPM)
    _git(world.origin, "update-ref", "-d", "refs/heads/main")
    assert run("--yes") == 1
    assert "git push -u origin main" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("github", "hint"),
    [
        ({"viewerPermission": "READ"}, "write access"),
        ({"viewerPermission": None}, "write access"),
        ({"hasIssuesEnabled": False}, "https://github.com/example/fox/settings"),
        ({"isArchived": True}, "archived"),
    ],
)
def test_repo_that_autoloop_cannot_work_with(world, run, capsys, github, hint):
    world.commit(NPM)
    world.github.update(github)
    assert run("--yes") == 1
    assert hint in capsys.readouterr().err
    _assert_nothing_created(world)


def test_missing_gh(world, run, capsys, monkeypatch):
    world.commit(NPM)

    def without_gh(cmd, **kwargs):
        if cmd[0] == "gh":
            raise FileNotFoundError("gh")
        return world(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", without_gh)
    assert run("--yes") == 1
    err = capsys.readouterr().err
    assert "https://cli.github.com" in err and "gh auth login" in err


@pytest.mark.parametrize("command", ["gh repo view", "gh pr list", "gh label list", "git fetch"])
def test_failure_before_the_question(world, run, capsys, command):
    world.commit(NPM)
    world.failures[command] = "HTTP 502"
    assert run("--yes") == 1
    assert "HTTP 502" in capsys.readouterr().err
    _assert_nothing_created(world)


SCOPE = (
    "refusing to allow an OAuth App to create or update workflow "
    "`.github/workflows/autoloop-cleanup.yml` without `workflow` scope"
)


@pytest.mark.parametrize(
    ("command", "stderr", "hint"),
    [
        ("gh label create", "HTTP 403", "HTTP 403"),
        ("git worktree", "disk full", "disk full"),
        ("git commit", "hook says no", "hook says no"),
        ("git push", SCOPE, "gh auth refresh -s workflow"),
    ],
)
def test_failure_after_the_question_can_be_repeated(world, run, capsys, command, stderr, hint):
    world.commit(NPM)
    (world.clone / "mine.txt").write_text("mine")
    before = world.snapshot()
    world.failures[command] = stderr
    assert run("--yes") == 1
    err = capsys.readouterr().err
    assert hint in err and "run `autoloop setup` again" in err
    assert world.snapshot() == before
    assert SETUP_BRANCH not in world.branches()

    world.failures.clear()
    assert run("--yes") == 0
    assert world.labels == [name for name, _, _ in LABELS], "each label is created once"
    assert len(world.issues) == 1
    assert SETUP_BRANCH in world.branches()


def test_failed_pull_request_says_what_was_pushed(world, run, capsys):
    world.commit(NPM)
    world.failures["gh pr create"] = "HTTP 502"
    assert run("--yes") == 1
    assert f"Branch {SETUP_BRANCH} was pushed" in capsys.readouterr().err


def test_failed_issue_does_not_stop_setup(world, run, capsys):
    world.commit(NPM)
    world.failures["gh issue create"] = "HTTP 502"
    assert run("--yes") == 0
    out = capsys.readouterr().out
    assert "autoloop works without this issue" in out
    assert PR_URL in out


def test_default_branch_that_moved_on(world, run, capsys, monkeypatch):
    world.commit(NPM)
    real = setup_repo._create_on_github

    def someone_pushes(plan):
        real(plan)
        (world.clone / ".gitignore").write_text("*.log\n")
        _git(world.clone, "add", ".gitignore")
        _git(world.clone, "commit", "-m", "ignore logs")
        _git(world.clone, "push", "origin", "main")

    monkeypatch.setattr(setup_repo, "_create_on_github", someone_pushes)
    assert run("--yes") == 1
    assert "origin/main changed in the meantime" in capsys.readouterr().err
    assert SETUP_BRANCH not in world.branches()


# --- Doctor ---


def test_checks_that_need_the_files_wait(world, run, capsys):
    world.commit(NPM)
    assert run("--yes") == 0
    out = capsys.readouterr().out
    (waiting,) = [line for line in out.splitlines() if "waiting for the pull request" in line]
    assert "default branch settings" in waiting and "autoloop.toml" in waiting
    assert "\u2717" not in out
    assert "Fix the problems" not in out


def test_failing_tests_are_reported_and_setup_stays(world, run, capsys):
    world.commit(NPM)
    world.test_exit = 1
    assert run("--yes") == 0
    out = capsys.readouterr().out
    assert "verify_cmd failed" in out
    assert out.index("Next:") < out.index("Fix the problems") < out.index("Review and merge")
    assert SETUP_BRANCH in world.branches()


def test_ctrl_c_during_the_tests_still_shows_the_next_steps(world, run, capsys, monkeypatch):
    world.commit(NPM)

    def interrupt(ctx, cfg):
        raise KeyboardInterrupt

    monkeypatch.setattr("autoloop.doctor.check_verify_cmd", interrupt)
    assert run("--yes") == 0
    out = capsys.readouterr().out
    assert "The setup itself is done." in out
    assert f"Review and merge {PR_URL}" in out


def test_upgrade_points_to_setup(world, run, capsys):
    world.commit(NPM)
    assert run(command="upgrade") == 1
    assert "`autoloop setup`" in capsys.readouterr().err
    assert upgrade.CONFIG_PATH == "autoloop.toml"

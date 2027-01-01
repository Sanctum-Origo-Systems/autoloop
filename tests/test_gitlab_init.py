"""`autoloop init` in a project on GitLab, and the page that leads to the first build (#814).

`origin` has an address on gitlab.com. A stand-in for `ssh` takes git to a local bare repo, and the
other stand-ins are those of test_gitlab.py.
"""

import os
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from autoloop import gitlab
from autoloop.config import AutoLoopConfig, default_branch_name
from autoloop.doctor import GITLAB_LABELS
from tests.test_docs import ROOT
from tests.test_gitlab import (
    PROJECT,
    REPO,
    _autoloop,
    _autoloop_with_any_words,
    _git,
    _lacks,
    repo,
    server,
)

__all__ = ["repo", "server"]

URL = f"git@gitlab.com:{REPO}.git"
TEST_COMMAND = "test -f fox.py"
GUIDE = (ROOT / "docs" / "gitlab.md").read_text(encoding="utf-8")


@pytest.fixture()
def clone(server, repo, tmp_path, monkeypatch) -> Path:
    """A fresh clone over SSH of a project that has never seen autoloop."""
    _git(repo, "rm", "-q", "autoloop.toml")
    (repo / "fox.py").write_text("fox = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "fox")
    _git(repo, "push", "-q")
    ssh = server.folder / "ssh"
    origin = shlex.quote(str(server.folder / "origin.git"))
    # The last argument is such as: git-upload-pack 'acme/widget.git'
    ssh.write_text(f'#!/bin/sh\nfor last; do :; done\nexec "${{last%% *}}" {origin}\n', "utf-8")
    ssh.chmod(0o755)
    monkeypatch.setenv("GIT_SSH", str(ssh))
    monkeypatch.setenv("GIT_SSH_VARIANT", "simple")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", URL, str(clone))
    return clone


def _config(folder: Path) -> dict:
    return tomllib.loads((folder / "autoloop.toml").read_text(encoding="utf-8"))


def _commands(text: str) -> list[str]:
    """Return the commands for git that `init` prints."""
    return re.findall(r"^     (git .+)$", text, re.MULTILINE)


def test_from_a_clone_to_the_first_merge_request(server, clone):
    """Only with the commands of the guide, and those that `init` prints."""
    server.change(lambda state: state["issues"].pop("4"))
    result = _autoloop(clone, "init", "--verify-cmd", TEST_COMMAND)
    assert result.returncode == 0, result.stderr
    config = _config(clone)
    assert (config["repo"], config["forge"], config["default_branch"]) == (REPO, "gitlab", "trunk")
    assert config["verify_cmd"] == TEST_COMMAND
    changed = _git(clone, "status", "--porcelain", "-uall").split()[1::2]
    assert changed == [".claude/settings.json", ".gitignore", "autoloop.toml"]
    assert set(server.state["labels"]) >= {*GITLAB_LABELS, "p0", "p1", "p2"}
    assert "triage" not in result.stdout and "workflow" not in result.stdout.lower()

    commands = _commands(result.stdout)
    assert len(commands) == 3
    for command in commands:
        _git(clone, *shlex.split(command)[1:])
    claude = server.folder / "claude"
    agent = claude.read_text(encoding="utf-8")
    claude.write_text('#!/bin/sh\necho "2.1.358 --settings"\n', encoding="utf-8")
    doctor = _autoloop(clone, "doctor")
    assert doctor.returncode == 0, doctor.stdout
    claude.write_text(agent, encoding="utf-8")

    build = _autoloop(clone, "implement", "--issue", "2")
    assert "Merge request created for #2." in build.stdout, build.stdout + build.stderr
    mr = server.state["merge_requests"]["3"]
    assert mr["target_branch"] == "trunk"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@gitlab.com:acme/widget.git", ("gitlab.com", "acme/widget")),
        ("ssh://git@altssh.gitlab.com:443/acme/widget.git", ("altssh.gitlab.com", "acme/widget")),
        (f"https://oauth2:secret@GitLab.com/{REPO}", ("gitlab.com", REPO)),
        ("https://gitlab.com/acme/widget/", ("gitlab.com", "acme/widget")),
        ("git@github.com:acme/widget.git", ("github.com", "acme/widget")),
        ("git@github.com:acme/gitlab.com.git", ("github.com", "acme/gitlab.com")),
        ("/srv/gitlab.com/acme/widget.git", ("", "")),
        ("", ("", "")),
    ],
)
def test_project_of_origin(tmp_path, url, expected):
    _git(tmp_path, "init", "-q")
    if url:
        _git(tmp_path, "remote", "add", "origin", url)
    assert gitlab.read_origin(tmp_path) == expected
    is_there = expected[0].endswith("gitlab.com")
    assert gitlab._has_origin_there(tmp_path) == is_there


@pytest.mark.parametrize("command", ["init", "init --repo acme/widget", "setup"])
def test_own_server_is_refused_before_anything_is_done(server, clone, command):
    _git(clone, "remote", "set-url", "origin", "git@gitlab.acme.example:acme/widget.git")
    result = _autoloop(clone, *command.split())
    assert result.returncode == 1
    assert "`origin` is on gitlab.acme.example, but AutoLoop only works with gitlab.com" in (
        result.stderr
    )
    assert gitlab.GUIDE in result.stderr
    assert _git(clone, "status", "--porcelain") == "" and server.asked() == []


def test_setup_names_init(server, clone):
    result = _autoloop(clone, "setup", "--yes")
    assert result.returncode == 1
    assert "doesn't work with GitLab yet. Use `autoloop init` instead. See http" in result.stderr


def test_files_that_are_there_stay(server, clone):
    texts = {"autoloop.toml": 'repo = "x/y"\n', ".claude/settings.json": "{}", ".gitignore": "a\n"}
    (clone / ".claude").mkdir()
    for name, text in texts.items():
        (clone / name).write_text(text, encoding="utf-8")
    server.change(lambda state: state["labels"].update(ready={"color": "#000000"}))

    out = _autoloop_with_any_words(clone, "init").stdout  # it lists the rule for `gh`

    for name in ("autoloop.toml", ".claude/settings.json"):
        assert (clone / name).read_text(encoding="utf-8") == texts[name]
    assert (clone / ".gitignore").read_text(encoding="utf-8").startswith("a\n")
    assert 'It lacks `forge = "gitlab"`' in out
    assert "label exists: ready" in out
    assert server.state["labels"]["ready"] == {"color": "#000000"}

    assert "label exists: p2" in _autoloop_with_any_words(clone, "init").stdout
    assert len([call for call in server.asked("POST") if "/labels" in call[1]]) == 9


def test_ignored_settings_are_added_anyway(server, clone):
    """Many projects have `.claude/` in .gitignore, but builds read the rules from the commit."""
    (clone / ".gitignore").write_text(".claude/\nCLAUDE.md\n", encoding="utf-8")
    for command in _commands(_autoloop(clone, "init").stdout)[:2]:
        _git(clone, *shlex.split(command)[1:])
    assert ".claude/settings.json" in _git(clone, "ls-files").splitlines()


@pytest.mark.parametrize("kind", ["no login", "no permission"])
def test_labels_that_cannot_be_created_are_printed(server, clone, monkeypatch, kind):
    if kind == "no login":
        monkeypatch.delenv("GITLAB_TOKEN")
    else:
        server.fail(f"POST {PROJECT}/labels", _lacks("Label: Create"), "glab: HTTP 403\n")
        # Reading them is another question.
        server.change(lambda state: state["labels"].update(ready={}))
    result = _autoloop(clone, "init")
    assert result.returncode == 0
    expected = {"no login": "Log in with `glab auth login", "no permission": "[Label: Create]"}
    assert expected[kind] in result.stdout
    commands = re.findall(r"^  (glab label create .+)$", result.stdout, re.MULTILINE)
    names = [shlex.split(command)[6] for command in commands]
    assert ("ready" in names) == (kind == "no login") and "in-review" in names
    assert set(names) >= {*GITLAB_LABELS} - {"ready"}
    assert shlex.split(commands[-1])[:5] == ["glab", "label", "create", "--repo", REPO]
    assert _config(clone)["forge"] == "gitlab"


def test_only_the_labels_that_are_missing_are_printed(server, clone):
    """The third one fails, after two were created."""
    server.change(lambda state: state.update(labels={}, refused_label="in-review"))
    out = _autoloop(clone, "init").stdout
    assert re.findall(r"created label: (\S+)", out) == ["ready", "in-progress"]
    assert list(server.state["labels"]) == ["ready", "in-progress"]
    names = re.findall(r"^  glab label create .* --name (\S+) ", out, re.MULTILINE)
    assert names[0] == "in-review" and len(names) == 8 and not {"ready", "in-progress"} & {*names}


def test_toml_that_cannot_be_read_is_not_said_to_lack_a_line(server, clone):
    (clone / "autoloop.toml").write_text('forge = "gitlab\n', encoding="utf-8")
    out = _autoloop(clone, "init", "--skip-labels").stdout
    assert "It can't be read: " in out and "(at line 1, column" in out
    assert "It lacks" not in out


@pytest.mark.parametrize("url", [URL, "git@github.com:acme/widget.git"])
def test_empty_name_of_a_repo_is_refused(server, clone, url):
    _git(clone, "remote", "set-url", "origin", url)
    result = _autoloop_with_any_words(clone, "init", "--repo", "")
    assert result.returncode == 1
    assert f"  error: origin is {url}, which does not match --repo \n" in result.stdout
    assert _git(clone, "status", "--porcelain") == ""


@pytest.mark.parametrize("url", [URL, "git@github.com:acme/widget.git"])
@pytest.mark.parametrize(
    "text", ["{oh", "[]", '{"permissions": []}', '{"permissions": {"deny": 1}}']
)
def test_settings_that_cannot_be_read_stop_init_first(server, clone, url, text):
    _git(clone, "remote", "set-url", "origin", url)
    (clone / ".claude").mkdir()
    (clone / ".claude" / "settings.json").write_text(text, encoding="utf-8")
    name = REPO if url == URL else "acme/widget"
    result = _autoloop_with_any_words(clone, "init", "--repo", name)
    assert (result.returncode, result.stderr) == (1, "")
    assert "error: .claude/settings.json can't be read: " in result.stdout
    assert "Correct that file, or move it away, and run init again." in result.stdout
    assert _git(clone, "status", "--porcelain", "-uall").split() == ["??", ".claude/settings.json"]
    assert server.started() == []


def test_help_has_the_words_of_the_host(server, clone):
    assert "GitLab username" in " ".join(
        _autoloop_with_any_words(clone, "init", "--help").stdout.split()
    )


def test_dry_run_changes_and_asks_nothing(server, clone):
    out = _autoloop(clone, "init", "--dry-run").stdout
    assert "[dry-run] write autoloop.toml" in out and "[dry-run] glab label create" in out
    assert _git(clone, "status", "--porcelain") == "" and server.started() == []
    out = _autoloop(clone, "init", "--skip-labels").stdout
    assert "label" not in out.split("Done!")[0].lower() and server.started() == []


def test_init_outside_the_root_or_for_another_project(server, clone):
    (clone / "src").mkdir()
    result = _autoloop(clone / "src", "init")
    assert result.returncode == 1 and "is not the top level" in result.stdout
    _git(
        clone,
        "remote",
        "set-url",
        "origin",
        f"https://fox:{os.environ['GITLAB_TOKEN']}@gitlab.com/a/b",
    )
    result = _autoloop(clone, "init", "--repo", REPO)
    assert result.returncode == 1 and "does not match --repo" in result.stdout
    assert "quick_brown" not in result.stdout


def test_default_branch_main_needs_no_line(server, clone):
    _git(server.folder / "origin.git", "branch", "-m", "trunk", "main")
    _autoloop(clone, "init", "--skip-labels")
    assert "default_branch" not in _config(clone)


def test_default_branch_without_network(server, clone, monkeypatch):
    monkeypatch.setenv("GIT_SSH", "/bin/false")
    _autoloop(clone, "init", "--skip-labels")
    assert _config(clone)["default_branch"] == "trunk"  # as the clone knows it
    assert default_branch_name(AutoLoopConfig(project_dir=str(clone))) == "trunk"


def test_repo_on_github_still_has_to_be_named(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "remote", "add", "origin", "git@github.com:acme/widget.git")
    command = [sys.executable, "-P", "-m", "autoloop.cli", "init"]
    env = os.environ | {"COLUMNS": "80"}
    result = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode == 2
    assert result.stderr.startswith("usage: autoloop init [-h] --repo REPO ")
    assert "error: the following arguments are required: --repo\n" in result.stderr


# --- The page ---


def test_guide_has_the_permissions_that_are_checked():
    rows = re.findall(r"^ +\| ([A-Z][\w ]+) \| ([\w, ]+) \|$", GUIDE, re.MULTILINE)[1:]
    listed = {f"{name}: {right}" for name, rights in rows for right in rights.split(", ")}
    # Git has its own access in most clones. And only `init` creates labels.
    assert listed == {*gitlab.NEEDED, "Label: Create"} - {*gitlab._GIT.values()}
    assert "**Code: Download, Push**" in GUIDE


def test_guide_names_every_command_that_works():
    works, not_yet = re.search(r"\n\| (`init`.+?) \| (.+?) \|\n", GUIDE).groups()
    assert set(re.findall(r"`([\w-]+)`", works)) == set(gitlab.COMMANDS)
    assert {"setup", "triage"} <= set(re.findall(r"`([\w-]+)`", not_yet))
    assert not set(re.findall(r"`([\w-]+)`", not_yet)) & set(gitlab.COMMANDS)


def test_guide_is_where_the_messages_say():
    path = gitlab.GUIDE.partition("/blob/main/")[2]
    assert (ROOT / path).read_text(encoding="utf-8") == GUIDE

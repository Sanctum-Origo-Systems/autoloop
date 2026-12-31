"""A failed call of Claude or GitHub stops the run, and says nothing about the issue (#767).

These tests run the real `autoloop` command in real git repos with a local bare remote. Only
`claude` and `gh` are stand-ins: small programs that are first on the PATH.
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BRANCH = "autoloop/{}-fix-greet-the-fox"
TOKEN = "ghp_" + "a1B2" * 9
LIMIT = f"You've hit your session limit · resets 3pm (über) {TOKEN}"
APPROVED = json.dumps({"approved": True, "summary": "fine", "issues": []})
REJECTED = json.dumps({"approved": False, "issues": ["the fox isn't greeted"]})

CLAUDE = """\
import json, subprocess, sys
from pathlib import Path
world = Path(__file__).parent.parent
steps = json.loads((world / "steps.json").read_text())
step = steps.pop(0)
(world / "steps.json").write_text(json.dumps(steps))
subprocess.run(step.get("do", "true"), shell=True, check=True)
print(step["out"])
print(step.get("err", ""), file=sys.stderr)
sys.exit(step.get("code", 0))
"""

GH = """\
import json, os, sys
from pathlib import Path
world, args = Path(__file__).parent.parent, sys.argv[1:]
state = json.loads((world / "github.json").read_text())
state["calls"].append(args)
what, number = " ".join(args[:2]), args[2] if len(args) > 2 else ""

def option(name):
    return args[args.index(name) + 1]

def git(*command):
    import subprocess  # slow to import, and most calls don't need it
    return subprocess.run(["git", *command], check=True, capture_output=True, text=True).stdout

def reply():
    if what in state["down"]:
        print("error connecting to api.github.com with TOKEN", file=sys.stderr)
        return 1
    if what == "issue list":
        label = option("--label")
        issues = state["issues"].values() if option("--state") == "open" else []
        print(json.dumps([i for i in issues if {"name": label} in i["labels"]]))
    elif what == "issue view":
        print(json.dumps({**state["issues"][number], "comments": [], "state": "OPEN"}))
    elif what == "issue edit":
        labels = [label["name"] for label in state["issues"][number]["labels"]]
        for flag, name in zip(args, args[1:]):
            if flag == "--remove-label" and name in labels:
                labels.remove(name)
            elif flag == "--add-label" and name not in labels:
                labels.append(name)
        state["issues"][number]["labels"] = [{"name": name} for name in labels]
    elif what == "pr list":
        url = {"url": "https://github.com/acme-corp/widget/pull/7", "isCrossRepository": False}
        found = state["pr"] and state["pr"]["headRefName"] == option("--head")
        print(json.dumps([{"state": "OPEN", **url}] if found else []))
    elif what == "pr create":
        state["pr"] = {"headRefName": option("--head"), "title": option("--title")}
        if "answer of pr create" in state["down"]:  # GitHub opened it, and the answer got lost
            print("Post https://api.github.com/graphql: net/http: timeout", file=sys.stderr)
            return 1
        print("https://github.com/acme-corp/widget/pull/7")
    elif what == "pr view":
        head = git("ls-remote", "origin", state["pr"]["headRefName"]).split()[0]
        print(json.dumps({**state["pr"], "headRefOid": head, "commits": [{"oid": head}],
            "body": "Closes #1", "isCrossRepository": False, "comments": [], "labels": [],
            "state": "OPEN", "mergeable": "MERGEABLE", "statusCheckRollup": []}))
    elif what == "pr diff":
        print(git("diff", "origin/main", "origin/" + state["pr"]["headRefName"]))
    elif what == "pr checkout":
        git("checkout", state["pr"]["headRefName"])
    elif what == "api graphql":
        issue = {"closedByPullRequestsReferences": {"nodes": []}}
        repository = {"nameWithOwner": "acme-corp/widget", "issue": issue}
        print(json.dumps({"data": {"repository": repository}}))
    return 0

code = reply()
# Replaced as a whole, because a call at the same time must not read half a file.
new = world / f"github-{os.getpid()}.json"
new.write_text(json.dumps(state))
new.replace(world / "github.json")
sys.exit(code)
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(name: str) -> str:
    return f"echo fox > {name} && git add {name} && git commit -qm 'add {name}'"


def works(do: str = "true", result: str = "Done.") -> dict:
    return {"do": do, "out": json.dumps({"result": result, "is_error": False, "usage": {}})}


def fails(do: str = "true", **how) -> dict:
    return {"do": do, "out": "", "err": LIMIT, "code": 1, **how}


class World:
    """A clone with a bare origin, two ready issues, and stand-ins for GitHub and Claude."""

    def __init__(self, root: Path, isolation: str):
        self.root, self.origin, self.repo = root, root / "origin.git", root / "repo"
        self.isolation = isolation
        (root / "bin").mkdir()
        for name, code in (("claude", CLAUDE), ("gh", GH.replace("TOKEN", TOKEN))):
            (root / "bin" / name).write_text(f"#!{sys.executable}\n{code}")
            (root / "bin" / name).chmod(0o755)
        _git(root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        _git(root, "clone", "-q", str(self.origin), str(self.repo))
        _git(self.repo, "checkout", "-q", "-B", "main")
        (self.repo / "autoloop.toml").write_text(
            'repo = "acme-corp/widget"\ndefault_branch = "main"\nverify_cmd = "true"\n'
            f'test_pattern = ""\n[implement]\nisolation = "{isolation}"\n'
        )
        (self.repo / ".gitignore").write_text(".autoloop.lock\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "start")
        _git(self.repo, "push", "-q", "-u", "origin", "main")
        issues = {
            str(n): {"number": n, "title": "fix: greet the fox", "body": "", "labels": self.ready}
            for n in (1, 2)
        }
        self.github = {"issues": issues, "calls": [], "down": [], "pr": None}

    ready = [{"name": "ready"}]

    @property
    def github(self) -> dict:
        return json.loads((self.root / "github.json").read_text())

    @github.setter
    def github(self, state: dict) -> None:
        (self.root / "github.json").write_text(json.dumps(state))

    def run(
        self, *steps: dict, args=("--max-issues", "5"), down=(), command=None
    ) -> tuple[int, str]:
        """Run `autoloop implement`. Each call of Claude does the next one of *steps*."""
        self.github = {**self.github, "down": list(down), "calls": []}
        (self.root / "steps.json").write_text(json.dumps(steps))
        done = subprocess.run(
            ["autoloop", *(command or ["implement", *args])],
            cwd=self.repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        assert json.loads((self.root / "steps.json").read_text()) == [], done.stdout
        if "issue edit" not in down:  # its output isn't captured
            assert TOKEN not in done.stdout
        assert not (self.repo / ".autoloop.lock").exists()
        assert _git(self.repo, "branch", "--show-current") == "main"
        return done.returncode, done.stdout

    def labels(self, number: int = 1) -> set[str]:
        return {label["name"] for label in self.github["issues"][str(number)]["labels"]}

    def calls(self, *start: str) -> list[list[str]]:
        return [call for call in self.github["calls"] if call[: len(start)] == list(start)]

    def files(self, branch: str) -> list[str]:
        return _git(self.repo, "ls-tree", "--name-only", branch).split()

    def local_branches(self) -> list[str]:
        found = _git(self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()
        return [name for name in found if name != "main"]

    def remote_branches(self) -> list[str]:
        return _git(self.origin, "for-each-ref", "--format=%(refname:short)").split()

    def assert_stopped(self, code: int, output: str, reason: str = "hit your session limit"):
        """The run ended because of *reason*. Issue 1 is ready again, issue 2 wasn't touched."""
        assert code == 1, output
        assert reason in output.splitlines()[-1]
        assert "PR created" not in output
        assert "Labeling needs-human" not in output
        assert self.labels(1) == self.labels(2) == {"ready"}
        assert not [call for call in self.github["calls"] if call[2:3] == ["2"]]
        assert self.remote_branches() == ["main"]
        worktrees = _git(self.repo, "worktree", "list").splitlines()
        assert len(worktrees) == 1


@pytest.fixture(params=["off", "worktree"])
def world(request, tmp_path, monkeypatch):
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "Test Bot")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "bot@example.com")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for var in [name for name in os.environ if name.startswith("AUTOLOOP_")]:
        monkeypatch.delenv(var)
    path = [str(tmp_path / "bin"), str(Path(sys.executable).parent), os.environ["PATH"]]
    monkeypatch.setenv("PATH", os.pathsep.join(path))
    return World(tmp_path, request.param)


@pytest.mark.parametrize(
    "how",
    [
        {},
        {"out": json.dumps({"subtype": "success", "is_error": True, "result": LIMIT}), "err": ""},
        {
            "out": json.dumps({"subtype": "success", "is_error": True, "result": LIMIT}),
            "code": 0,
        },
    ],
    ids=["exit-1", "exit-1-json", "is-error"],
)
def test_failed_call_stops_the_run(world, how):
    """Regression: the run parked every ready issue with `needs-human`, and exited with 0."""
    code, output = world.run(fails(**how))

    world.assert_stopped(code, output)
    assert "Implemented 0 issue(s), 1 failed" in output
    assert world.local_branches() == []


def test_one_issue(world):
    code, output = world.run(fails(), args=("--issue", "1"))
    world.assert_stopped(code, output)


def test_claude_is_not_installed(world, monkeypatch):
    (world.root / "bin" / "claude").unlink()
    # Without the system's folders, which may have the real one.
    (world.root / "bin" / "git").symlink_to(shutil.which("git"))
    path = [str(world.root / "bin"), str(Path(sys.executable).parent)]
    monkeypatch.setenv("PATH", os.pathsep.join(path))
    assert shutil.which("claude") is None
    code, output = world.run()
    world.assert_stopped(code, output, "Claude couldn't be started")


@pytest.mark.parametrize("work", ["echo fox > fox.txt && git add fox.txt", _commit("fox.txt")])
def test_unfinished_work_is_kept_and_not_reviewed(world, work):
    """Regression: with passing tests, a commit went on to the review as if it were finished."""
    code, output = world.run(fails(work))

    world.assert_stopped(code, output)
    assert world.calls("pr", "create") == []
    branch = BRANCH.format(1)
    assert "fox.txt" in world.files(branch)
    commit = _git(world.repo, "rev-parse", branch)

    code, output = world.run(
        works(_commit("den.txt")), works(result=APPROVED), args=("--max-issues", "1")
    )

    assert code == 0, output
    assert world.labels() == {"in-review"}
    assert "fox.txt" in world.files(f"{branch}-failed-{commit[:7]}")
    assert "fox.txt" not in world.files(branch)


def test_failed_call_in_a_later_attempt(world):
    """The first attempt is rejected, and the limit is reached in the second one."""
    code, output = world.run(
        works(_commit("fox.txt")), works(result=REJECTED), fails(_commit("den.txt"))
    )
    world.assert_stopped(code, output)
    assert {"fox.txt", "den.txt"} <= set(world.files(BRANCH.format(1)))


@pytest.mark.parametrize("options", [(), ("--auto-fix",)])
def test_failed_review_call(world, options):
    code, output = world.run(
        works(_commit("fox.txt")), fails(), args=("--max-issues", "5", *options)
    )
    world.assert_stopped(code, output)
    assert world.calls("pr", "create") == []
    assert "fox.txt" in world.files(BRANCH.format(1))


def test_failed_design_call(world):
    """Regression: the issue got `needs-design` without a design."""
    code, output = world.run(fails(), args=("--max-issues", "5", "--require-design"))
    world.assert_stopped(code, output)
    assert world.calls("issue", "comment") == []


def test_third_failure_in_a_row_needs_a_person(world):
    for _ in range(2):
        world.assert_stopped(*world.run(fails()))

    code, output = world.run(fails())

    assert code == 1
    assert world.labels() == {"ready", "needs-human"}
    assert world.labels(2) == {"ready"}
    comment = world.calls("issue", "comment")[-1][-1]
    assert "last 3 builds" in comment and "hit your session limit" in comment
    assert TOKEN not in comment and "***" in comment

    # Once a person took the label off, the issue gets new tries.
    state = world.github
    state["issues"]["1"]["labels"] = World.ready
    world.github = state
    world.assert_stopped(*world.run(fails(), args=("--issue", "1")))


@pytest.mark.parametrize(
    "between",
    [
        [works(_commit("fox.txt")), works(result=APPROVED)],
        [works()],  # changes nothing: the call itself worked
    ],
    ids=["success", "no-changes"],
)
def test_another_build_in_between_starts_the_count_again(world, between):
    one = ("--issue", "1")
    for _ in range(2):
        assert world.run(fails(), args=one)[0] == 1
    assert world.run(*between, args=one)[0] == 0
    state = world.github
    state["issues"]["1"]["labels"] = World.ready
    world.github = state
    for _ in range(2):
        world.run(fails(), args=one)
        assert world.labels() == {"ready"}
    # The failures of another issue don't count.
    assert world.run(fails(), args=("--issue", "2"))[0] == 1
    assert world.labels(2) == {"ready"}


@pytest.mark.parametrize("failing", ["review", "fix"])
def test_failed_call_after_the_pr_exists(world, failing):
    """A rebuild would delete the branch of the PR, so the issue stays in review."""
    steps = [works(_commit("fox.txt")), works(result=REJECTED)]
    steps += [fails()] if failing == "review" else [works(result=REJECTED), fails()]

    code, output = world.run(*steps, args=("--max-issues", "5", "--auto-fix"))

    assert code == 1, output
    assert "PR #7 is open" in output and "hit your session limit" in output.splitlines()[-1]
    assert world.labels() == {"in-review"}
    assert world.labels(2) == {"ready"}
    branch = BRANCH.format(1)
    assert sorted(world.remote_branches()) == [branch, "main"]
    assert _git(world.origin, "log", "--format=%s", f"main..{branch}") == "add fox.txt"
    pr_comments = [call[-1] for call in world.calls("pr", "comment")]
    if failing == "review":
        assert pr_comments == [] and world.calls("pr", "edit") == []
    else:  # the review was one, and is on the PR
        assert len(pr_comments) == 1 and "the fox isn't greeted" in pr_comments[0]
    assert all(TOKEN not in comment for comment in pr_comments)


def test_github_fails_after_the_pr_exists(world):
    code, output = world.run(
        works(_commit("fox.txt")),
        works(result=REJECTED),
        args=("--max-issues", "5", "--auto-fix"),
        down=["pr checkout"],
    )
    assert code == 1, output
    assert "error connecting" in output.splitlines()[-1]
    assert world.labels() == {"in-review"}


@pytest.mark.parametrize("failing", ["push", "pr create"])
def test_failed_push_or_pr(world, failing):
    """Regression: the output said "PR created", and the issue was labeled `in-review`."""
    hook = world.origin / "hooks" / "pre-receive"
    if failing == "push":
        hook.write_text("#!/bin/sh\necho 'error connecting to github.com' >&2\nexit 1\n")
        hook.chmod(0o755)

    build = [works(_commit("fox.txt")), works(result=APPROVED)]
    code, output = world.run(*build, down=[failing])

    assert "error connecting" in output
    world.assert_stopped(code, output, output.splitlines()[-1])
    commit = _git(world.repo, "rev-parse", BRANCH.format(1))
    assert "fox.txt" in world.files(commit)

    hook.unlink(missing_ok=True)
    code, output = world.run(*build, args=("--max-issues", "1"))
    assert code == 0 and world.labels() == {"in-review"}
    assert f"{BRANCH.format(1)}-failed-{commit[:7]}" in world.local_branches()


BUILD = [works(_commit("fox.txt")), works(result=APPROVED)]


def test_pr_exists_although_gh_failed(world):
    """Regression: the clean-up deleted the branch on GitHub, which closes the pull request."""
    code, output = world.run(*BUILD, args=("--max-issues", "1"), down=["answer of pr create"])

    assert code == 0, output
    assert "PR created for #1" in output
    assert world.labels() == {"in-review"}
    assert BRANCH.format(1) in world.remote_branches()


@pytest.mark.parametrize("down", [[], ["issue edit"]])
def test_github_does_not_say_whether_the_pr_exists(world, down):
    code, output = world.run(*BUILD, down=["answer of pr create", "pr list", *down])

    assert code == 1, output
    assert "PR created" not in output
    assert "GitHub didn't say whether it opened a pull request" in output.splitlines()[-1]
    assert BRANCH.format(1) in world.remote_branches()
    assert BRANCH.format(1) in world.local_branches()
    assert world.labels(2) == {"ready"}
    if down:
        assert "gh issue edit 1 --repo acme-corp/widget --remove-label in-progress" in output
    else:
        assert world.labels() == {"in-review"}


def test_tests_that_take_too_long_are_a_failed_attempt(world):
    """Regression: the run stopped, and the issue stayed `in-progress`."""
    config = world.repo / "autoloop.toml"
    config.write_text(
        "test_timeout = 1\nmax_retries = 2\n"
        + config.read_text().replace('verify_cmd = "true"', 'verify_cmd = "sleep 30"')
    )
    _git(world.repo, "commit", "-qam", "slow tests")
    _git(world.repo, "push", "-q")

    code, output = world.run(*(works(_commit(f"{n}.txt")) for n in range(4)))

    assert code == 0, output
    assert world.labels(1) == world.labels(2) == {"ready", "needs-human"}
    assert "Implemented 0 issue(s), 2 failed" in output
    comments = [c[-1] for c in world.calls("issue", "comment", "1") if "Attempt" in c[-1]]
    assert len(comments) == 2
    for text in ("`sleep 30`", "after 1 seconds", "test_timeout"):
        assert text in comments[0]


def test_diff_of_the_pr_cannot_be_read(world):
    """Regression: Claude reviewed an empty diff, and could approve it."""
    assert world.run(*BUILD, args=("--max-issues", "1"))[0] == 0

    code, output = world.run(command=["review-pr", "7"], down=["pr diff"])

    assert code == 1
    assert "Run stopped: Failed to get the diff of PR #7: error connecting" in output
    assert world.calls("pr", "comment") == world.calls("pr", "edit") == []


@pytest.mark.parametrize("args", [("--max-issues", "5"), ("--issue", "1")])
def test_dependency_cannot_be_read(world, args):
    state = world.github
    for issue in state["issues"].values():
        issue["body"] = "Depends on: #9"
    world.github = state
    code, output = world.run(args=args, down=["api repos/acme-corp/widget/issues/9"])
    world.assert_stopped(code, output, "Dependency #9 couldn't be read from GitHub")


def test_labels_cannot_be_changed_back(world):
    """GitHub is down too, so the output has the command."""
    code, output = world.run(fails(), down=["issue edit"])
    assert code == 1
    command = next(line for line in output.splitlines() if "gh issue edit 1" in line)
    world.github = {**world.github, "down": []}
    state = world.github
    state["issues"]["1"]["labels"] = [{"name": "in-progress"}]
    world.github = state
    subprocess.run(shlex.split(command), check=True, cwd=world.repo)
    assert world.labels() == {"ready"}


def test_no_changes_still_needs_a_person(world):
    code, output = world.run(works(), works())
    assert code == 0
    assert "produced no changes" in output
    assert world.labels(1) == world.labels(2) == {"ready", "needs-human"}


@pytest.mark.parametrize(
    ("args", "down"),
    [
        (("--max-issues", "5"), "issue list"),
        (("--issue", "1"), "api graphql"),
        (("--issue", "1", "--ignore-open-prs"), "issue view"),
    ],
)
def test_github_cannot_be_read(world, args, down):
    """Regression: the output said "No more ready issues." and the exit code was 0."""
    code, output = world.run(args=args, down=[down])
    world.assert_stopped(code, output, "error connecting to api.github.com")
    assert "No more ready issues" not in output


def test_no_ready_issues(world):
    state = world.github
    for issue in state["issues"].values():
        issue["labels"] = []
    world.github = state
    code, output = world.run()
    assert code == 0
    assert "No more ready issues." in output


def test_remote_is_gone(world):
    """Regression: without isolation, the issue stayed `in-progress` forever.

    In a worktree, only the push notices it.
    """
    _git(world.repo, "remote", "set-url", "origin", str(world.root / "gone.git"))
    build = [works(_commit("fox.txt")), works(result=APPROVED)]
    code, output = world.run(*(build if world.isolation == "worktree" else []))
    world.assert_stopped(code, output, output.splitlines()[-1])

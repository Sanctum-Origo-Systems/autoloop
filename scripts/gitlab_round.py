"""A short real round on gitlab.com, before a release. It isn't part of the test suite.

    GITLAB_TEST_PROJECT=group/name GITLAB_TOKEN=... uv run python scripts/gitlab_round.py

It builds an issue with a stand-in for Claude, reviews the merge request, looks at the status, and
closes both again. The next round uses the same issue. Its branch stays until then, because
AutoLoop deletes it when it builds the issue again. It needs `glab`, and one commit in the project.

It only runs on a private project that says itself that it is for this: with a label
`autoloop-test-project` that has the project's own path as its description. A copy of the project
doesn't have the right path.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from autoloop import gitlab
from autoloop.interrupt import exit_on_signals
from autoloop.shell import run_command

SERVER = f"https://{gitlab.HOST}"
MARK = "autoloop-test-project"
ISSUE_LABEL = "autoloop-round"
# GitLab would obey such a line. The title is in the description of the merge request.
TITLE = "/close the gate behind the fox"
BODY = "Made by scripts/gitlab_round.py.\n\n/close is only a word here.\n"

CLAUDE = """\
#!{python}
import json, pathlib, subprocess, sys
answer = "done"
if '"approved": true | false' in sys.argv[-1]:
    answer = pathlib.Path({verdict!r}).read_text()
else:
    pathlib.Path("autoloop-round.txt").write_text("fox\\n")
    subprocess.run(["git", "add", "autoloop-round.txt"], check=True)
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "feat: fox"], check=True)
print(json.dumps({{"result": answer, "total_cost_usd": 0, "usage": {{}}}}))
"""

CONFIG = """\
repo = "{repo}"
forge = "gitlab"
default_branch = "{branch}"
verify_cmd = "test -f autoloop-round.txt"
test_pattern = ""
max_retries = 1
[implement]
isolation = "worktree"
"""


class RoundError(Exception):
    """The round can't go on, or something came out wrong."""


def check_project(repo: str) -> dict:
    """Return the project. Raises RoundError unless it is clearly one for tests."""
    try:
        project = gitlab.ask(gitlab._project(repo))
        path, visibility = project["path_with_namespace"], project["visibility"]
    except (gitlab.GitLabError, KeyError, TypeError) as exc:
        raise RoundError(f"The project can't be read. {exc}") from exc
    if visibility != "private":
        raise RoundError(f"{path} isn't private, so this script doesn't touch it.")
    try:
        mark = gitlab.ask(f"{gitlab._project(repo)}/labels/{MARK}")["description"]
    except (gitlab.GitLabError, KeyError, TypeError) as exc:
        mark = f"none ({exc})"
    if mark != path:
        raise RoundError(
            f"{path} isn't marked as a test project, so this script doesn't touch it. If it is "
            f"one, create the label `{MARK}` there by hand, with the description `{path}`. "
            f"The description is now: {mark}"
        )
    return project


class Round:
    """The clone, the stand-in for Claude and the issue of one round."""

    def __init__(self, project: dict, folder: Path):
        self.repo, self.branch = project["path_with_namespace"], project["default_branch"]
        self.path = gitlab._project(self.repo)
        self.clone, self.verdict = folder / "clone", folder / "verdict.json"
        self.output: list[str] = []
        programs = folder / "bin"
        programs.mkdir()
        claude = programs / "claude"
        claude.write_text(CLAUDE.format(python=sys.executable, verdict=str(self.verdict)))
        claude.chmod(0o755)
        (folder / "home").mkdir()
        # Nothing else of the user's environment, such as keys for other services.
        self.env = {
            "PATH": f"{programs}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(folder / "home"),
            "LANG": "C.UTF-8",
            "GITLAB_TOKEN": os.environ["GITLAB_TOKEN"],
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "4",
            "GIT_CONFIG_KEY_0": f"credential.https://{gitlab.HOST}.helper",
            "GIT_CONFIG_VALUE_0": "!glab auth git-credential",
            "GIT_CONFIG_KEY_1": "user.name",
            "GIT_CONFIG_VALUE_1": "Test Bot",
            "GIT_CONFIG_KEY_2": "user.email",
            "GIT_CONFIG_VALUE_2": "bot@example.com",
            "GIT_CONFIG_KEY_3": "advice.detachedHead",
            "GIT_CONFIG_VALUE_3": "false",
        }
        self.number = 0

    def run(self, *command: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        # A signal ends the build too, and then `main` cleans up.
        result = run_command(list(command), cwd=cwd, env=self.env, capture_output=True, text=True)
        self.output += [result.stdout, result.stderr]
        return result

    def autoloop(self, *args: str, code: int = 0) -> str:
        """Run an autoloop command, and check its exit code."""
        command = [sys.executable, "-P", "-m", "autoloop.cli", *args]
        result = self.run(*command, cwd=self.clone)
        self.check(f"autoloop {args[0]} ends with {code}", result.returncode == code)
        return result.stdout

    def check(self, what: str, is_right: bool) -> None:
        print(f"{'ok' if is_right else 'WRONG'}: {what}")
        if not is_right:
            raise RoundError(f"{what}: no. The output was:\n{''.join(self.output)[-3000:]}")

    def list_issues(self) -> list[dict]:
        return gitlab.ask_all(f"{self.path}/issues", labels=ISSUE_LABEL, state="all")

    def list_open_mrs(self) -> list[dict]:
        """Return the open merge requests of this script's issue, and no other ones."""
        prefix = f"autoloop/{self.number}-"
        mrs = gitlab.ask_all(f"{self.path}/merge_requests", state="opened")
        return [mr for mr in mrs if mr["source_branch"].startswith(prefix)]

    def read_issue(self) -> dict:
        return gitlab.ask(f"{self.path}/issues/{self.number}")

    def prepare(self) -> None:
        """Clone the project, and get the issue ready."""
        url = f"{SERVER}/{self.repo}.git"
        self.check("git can clone", self.run("git", "clone", "-q", url, self.clone).returncode == 0)
        config = CONFIG.format(repo=self.repo, branch=self.branch)
        (self.clone / "autoloop.toml").write_text(config)
        # GitLab obeys commands in a new description, too.
        body, labels = gitlab.for_gitlab(BODY), f"{ISSUE_LABEL},ready"
        fields = {"title": TITLE, "description": body, "labels": labels}
        if issues := self.list_issues():
            self.number = issues[0]["iid"]
            self.close_mrs()  # of a round that was killed
            if issues[0]["state"] == "closed":
                fields["state_event"] = "reopen"
            gitlab.ask(f"{self.path}/issues/{self.number}", "PUT", fields)
        else:
            self.number = gitlab.ask(f"{self.path}/issues", "POST", fields)["iid"]
        print(f"ok: issue #{self.number} is ready")

    def build(self) -> int:
        """Build the issue. Returns the number of the merge request."""
        self.autoloop("implement", "--issue", str(self.number))
        mrs = self.list_open_mrs()
        self.check("there is one open merge request", len(mrs) == 1)
        [mr] = mrs
        closes = mr["description"].startswith(f"Closes #{self.number}\n")
        self.check("it closes the issue when it is merged", closes)
        self.check("it goes into the default branch", mr["target_branch"] == self.branch)
        issue = self.read_issue()
        self.check("the issue is still open", issue["state"] == "opened")
        labels = set(issue["labels"])
        self.check("the issue is in review", labels == {ISSUE_LABEL, "in-review"})
        return mr["iid"]

    def review(self, mr_number: int) -> None:
        path = f"{self.path}/merge_requests/{mr_number}"
        verdict = {"approved": False, "issues": ["the fox is missing\n/close\n/Draft"]}
        self.verdict.write_text(json.dumps(verdict))
        self.autoloop("review-pr", str(mr_number), code=1)
        mr = gitlab.ask(path)
        self.check("the review's text is no command", mr["state"] == "opened" and not mr["draft"])
        self.check("a failed review needs a person", "needs-human" in mr["labels"])
        self.verdict.write_text('{"approved": true, "summary": "Fine."}')
        self.autoloop("review-pr", str(mr_number))
        self.check("a passed one doesn't", "needs-human" not in gitlab.ask(path)["labels"])
        out = self.autoloop("status")
        self.check("the status has the merge request", f"/merge_requests/{mr_number}\n" in out)

    def close_mrs(self) -> None:
        for mr in self.list_open_mrs():
            path = f"{self.path}/merge_requests/{mr['iid']}"
            gitlab.ask(path, "PUT", {"state_event": "close"})

    def clean_up(self) -> None:
        """Close what this round has opened."""
        if not self.number:
            return
        self.close_mrs()
        fields = {"state_event": "close", "labels": ISSUE_LABEL}
        gitlab.ask(f"{self.path}/issues/{self.number}", "PUT", fields)
        print(f"ok: issue #{self.number} and its merge requests are closed")


@exit_on_signals()
def main() -> int:
    repo, token = os.environ.get("GITLAB_TEST_PROJECT"), os.environ.get("GITLAB_TOKEN")
    if not repo or not token:
        print("Set GITLAB_TEST_PROJECT and GITLAB_TOKEN.", file=sys.stderr)
        return 1
    try:
        project = check_project(repo)
        with tempfile.TemporaryDirectory(prefix="autoloop-gitlab-round-") as folder:
            this = Round(project, Path(folder).resolve())
            try:
                this.verdict.write_text('{"approved": true}')
                this.prepare()
                this.review(this.build())
                this.check("the token is in no output", token not in "".join(this.output))
                config = (this.clone / ".git" / "config").read_text()
                this.check("the token isn't in the clone's settings", token not in config)
            finally:
                this.clean_up()
    except (RoundError, gitlab.GitLabError) as exc:
        print(f"The round failed. {str(exc).replace(token, '***')}", file=sys.stderr)
        return 1
    print("The round passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

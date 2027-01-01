"""Which pull requests could be merged without the owner, and why: the `[merge]` settings (#773).

These tests use real git repos with a local bare remote. GitHub and Claude are fakes.
"""

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from autoloop import attack, implement_issue, review_queue, would_merge
from autoloop.cli import main, review_pr
from autoloop.config import AutoLoopConfig, RepoContext, load_config
from tests.test_attack import BRANCH, ME, answer, finding, said
from tests.test_attack import world as attacked
from tests.test_attack_in_commands import _build, _decision, _with_ci, risky
from tests.test_failed_builds import _git
from tests.test_failed_builds import world as builds

__all__ = ["attacked", "builds", "risky"]

REPO = "example-org/fox"
MERGE = """
[merge]
low_paths = ["docs/"]
high_paths = ["src/auth/"]
high_labels = ["Risky"]
"""
BOT = attack.GITHUB_BOT
OTHER = "autoloop/8-greet"


class World:
    """One pull request of autoloop, whose files, commits and comments come from real git repos."""

    def __init__(self, world, monkeypatch, capsys):
        self.world, self.monkeypatch, self.capsys = world, monkeypatch, capsys
        self.settings('repo = "example-org/fox"\ndefault_branch = "main"\n' + MERGE)
        self.set_files({"docs/guide.md": "Fox\n"})
        self.checks = [{"bucket": "pass", "name": "test", "link": ""}]
        self.pr = {
            "number": 7,
            "title": "docs: greet the fox (#7)",
            "body": "Closes #7",
            "url": f"https://github.com/{REPO}/pull/7",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "labels": [],
            "files": [],
            "headRefName": BRANCH,
            "baseRefName": "main",
            "isCrossRepository": False,
        }
        self.issue_labels: list[str] = []
        self.labels_of: dict[int, list[str]] = {}  # of one issue, by its number
        self.issue_answer: dict | None = None
        self.state = "OPEN"
        self.change_answer = lambda files: files
        self.more_prs: list[dict] = []
        self.down = ""  # a command that starts with this fails
        self.queue = ""
        world.gh = self.gh
        monkeypatch.chdir(world.repo)

    # --- What happens to the pull request ---

    def settings(self, text: str) -> None:
        """Change autoloop.toml on the default branch and in the clone."""
        author = self.world.author
        _git(author, "checkout", "-q", "main")
        self.world.write("main", **{"autoloop.toml": text})
        _git(author, "checkout", "-q", BRANCH)
        _git(self.world.repo, "pull", "-q", "origin", "main")
        self.world.cfg = load_config(self.world.repo / "autoloop.toml")

    def set_files(self, files: dict[str, str]) -> str:
        """Start the branch again, with a commit that changes only *files*. Return the commit."""
        author = self.world.author
        _git(author, "checkout", "-q", "-B", BRANCH, "main")
        for name, text in files.items():
            (author / name).parent.mkdir(parents=True, exist_ok=True)
            (author / name).write_text(text)
        _git(author, "add", "-A")
        _git(author, "commit", "-q", "-m", "change")
        _git(author, "push", "-q", "--force", "origin", BRANCH)
        return self.world.head()

    def review(self, login: str = ME) -> None:
        """Comment as `review-pr` and builds do after a passed review."""
        marker = would_merge.mark_review(7, self.world.head(), self.world.repo, self.world.cfg)
        assert marker
        self.comment(f"{marker}**Review passed:** fine", login)

    def attack(self, result: str = attack.PASSED, login: str = ME) -> None:
        change = attack._fetch_change(self.pr, self.world.repo, self.world.cfg)
        marker = attack._MARKER.format(result, change.commit, change.patch_id)
        self.comment(f"{marker}\n\n**Attack review**", login)

    def comment(self, body: str, login: str = ME) -> None:
        self.world.comments.append({"login": login, "body": body})

    # --- GitHub ---

    def _pr_now(self) -> dict:
        files = self._list_files()
        return self.pr | {"headRefOid": self.world.head(), "changedFiles": len(files)}

    def _list_files(self) -> list[dict]:
        out = _git(self.world.author, "diff", "--name-status", "-M", f"main...{BRANCH}")
        kinds = {"A": "added", "M": "modified", "D": "removed", "R": "renamed"}
        files = []
        for line in out.splitlines():
            kind, *names = line.split("\t")
            files.append({"filename": names[-1], "status": kinds[kind[0]]})
            if len(names) == 2:
                files[-1]["previous_filename"] = names[0]
        return files

    def gh(self, cmd):
        self.world.gh_calls.append(cmd)
        call = " ".join(cmd[1:])

        def done(out, code=0, err=""):
            return subprocess.CompletedProcess(cmd, code, out, err)

        if self.down and self.down in call:
            return done("", 1, "error connecting to api.github.com")
        if call.startswith("pr list"):
            prs = [self._pr_now()] if self.state == "OPEN" else []
            fields = cmd[cmd.index("--json") + 1].split(",")
            return done(json.dumps([{k: pr[k] for k in fields} for pr in prs + self.more_prs]))
        if call.startswith("pr view"):
            return done(json.dumps(self._pr_now() | {"state": self.state}))
        if call.startswith("pr checks"):
            return done(json.dumps(self.checks))
        if call.startswith("issue view"):
            if self.issue_answer is not None:
                return done(json.dumps(self.issue_answer))
            names = self.labels_of.get(int(cmd[3]), self.issue_labels)
            labels = [{"name": name} for name in names]
            return done(json.dumps({"title": "Fox", "body": "", "labels": labels}))
        if call.startswith("issue list"):
            return done(json.dumps([{"number": 1}] if "--label" in cmd else []))
        if call.startswith("issue edit"):
            self.queue = Path(cmd[cmd.index("--body-file") + 1]).read_text()
        if call.startswith("api user"):
            return done(f"{self.world.me}\n") if self.world.me else done("{}", 1, "HTTP 403")
        if "/comments" in call:
            return done("".join(json.dumps(c) + "\n" for c in self.world.comments))
        if "/files" in call:
            return done(json.dumps(self.change_answer(self._list_files())))
        if "state=closed" in call or call.startswith("run list"):
            return done("[]")
        return done("")

    # --- The commands ---

    def refresh(self) -> str:
        """Run `autoloop review-queue`, and return the cell of the pull request in the queue."""
        self.monkeypatch.setattr("sys.argv", ["autoloop", "review-queue"])
        main()
        [row] = [line for line in self.queue.splitlines() if "docs: greet the fox" in line]
        return row.split(" | ")[-1].removesuffix(" |")

    def status(self, *options: str) -> str:
        self.monkeypatch.setattr("sys.argv", ["autoloop", "status", *options])
        with pytest.raises(SystemExit):
            main()
        return self.capsys.readouterr().out

    def says(self) -> str:
        """Return what the Review Queue says. `status` has to say the same, if it lists it."""
        said = self.refresh()
        entries = json.loads(self.status("--json"))["needs_you"]
        for entry in entries:
            if entry["type"] == "pull request" and entry["number"] == 7:
                assert review_queue.describe_merge(entry["merge"]) == said
                assert f"\n    {said}\n" in self.status()
        assert not [cmd for cmd in self.world.gh_calls if "merge" in cmd[1:3]]
        return said

    def log(self) -> list[dict]:
        file = RepoContext(self.world.repo).data_dir / would_merge.STATEMENTS_FILE
        lines = file.read_text().splitlines() if file.exists() else []
        return [json.loads(line) for line in lines]


@pytest.fixture()
def fox(attacked, monkeypatch, capsys):
    return World(attacked, monkeypatch, capsys)


READY = "low, would merge: only files in `merge.low_paths`, CI and the review passed"
MEDIUM = {"src/fox.py": "print('fox')\n"}


# --- The levels, and what a pull request needs ---


def test_docs_only_change(fox):
    assert fox.says() == "low, for the owner: no passed review of the newest commit"
    fox.review()
    assert fox.says() == READY
    fox.checks.append({"bucket": "cancel", "name": "lint", "link": ""})
    assert fox.says() == "low, for the owner: CI not run"


@pytest.mark.parametrize(
    ("checks", "reason"),
    [
        ([{"bucket": "pending", "name": "test", "link": ""}], "CI pending"),
        ([{"bucket": "fail", "name": "test", "link": ""}], "CI failing"),
        ([], "no checks"),
        ([{"bucket": "skipping", "name": "cleanup", "link": ""}], "no CI job ran"),
        (
            [
                {"bucket": "skipping", "name": "cleanup", "link": ""},
                {"bucket": "skipping", "name": "auto-close-parent", "link": ""},
                {"bucket": "pass", "name": "review-queue", "link": ""},
            ],
            "no CI job ran",
        ),
    ],
)
def test_ci_has_to_pass(fox, checks, reason):
    fox.review()
    fox.checks = checks
    assert fox.says() == f"low, for the owner: {reason}"


def test_skipped_job_next_to_one_that_passed(fox):
    fox.review()
    fox.checks.append({"bucket": "skipping", "name": "cleanup", "link": ""})
    assert fox.says() == READY


def test_one_file_outside_is_not_low(fox):
    fox.set_files({"docs/guide.md": "Fox\n", "src/fox.py": "print('fox')\n"})
    fox.review()
    assert fox.says() == "medium, for the owner: no attack review of this change"


def test_medium_change_needs_the_attack_review_of_exactly_this_change(fox):
    fox.set_files(MEDIUM)
    fox.review()
    assert fox.says() == "medium, for the owner: no attack review of this change"
    fox.attack()
    passed = "medium, would merge: CI and the review passed, and so did the attack review"
    assert fox.says() == passed

    fox.set_files({"src/fox.py": "print('fox') \n"})
    assert fox.says() == "medium, for the owner: no passed review of the newest commit"
    fox.review()
    assert fox.says() == "medium, for the owner: no attack review of this change"


def test_attack_review_still_counts_after_merging_the_default_branch(fox):
    """The change is the same, but the commit is new. So it needs a review, and no attack."""
    fox.set_files(MEDIUM)
    fox.review()
    fox.attack()
    author = fox.world.author
    _git(author, "checkout", "-q", "main")
    fox.world.write("main", **{"other.txt": "hen\n"})
    _git(author, "checkout", "-q", BRANCH)
    _git(author, "merge", "-q", "--no-edit", "main")
    _git(author, "push", "-q", "origin", BRANCH)

    assert fox.says() == "medium, for the owner: no passed review of the newest commit"
    fox.review()
    assert fox.says().startswith("medium, would merge: ")


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (attack.FAULTS, "the attack review found faults"),
        (attack.INCOMPLETE, "the attack review didn't finish"),
    ],
)
def test_failed_attack_holds_back_a_low_change_too(fox, result, reason):
    fox.review()
    fox.attack(result)
    assert fox.says() == f"low, for the owner: {reason}"


def test_last_attack_of_a_change_counts(fox):
    fox.set_files(MEDIUM)
    fox.review()
    fox.attack(attack.INCOMPLETE)
    fox.attack()
    assert "would merge" in fox.says()
    fox.attack(attack.FAULTS)
    assert fox.says() == "medium, for the owner: the attack review found faults"


def test_change_without_a_risk_needs_an_attack_that_somebody_asks_for(fox):
    fox.set_files(MEDIUM)
    fox.review()
    world = fox.world

    def attack_it(*answers, **options):
        world.answers = [said(text) for text in answers]
        attack.attack_pr(7, world.cfg, world.repo, world.ctx, world.calls, **options)
        posts = [cmd[-1] for cmd in world.gh_calls if cmd[1:3] == ["pr", "comment"]]
        if answers:
            fox.comment(posts[-1])
        return fox.says()

    assert attack_it() == "medium, for the owner: no attack review of this change"
    passed = "medium, would merge: CI and the review passed, and so did the attack review"
    assert attack_it(answer(), must_attack=True) == passed
    damaged = answer(finding(harm="damaged-data", met="rarely"))
    found = "medium, for the owner: the attack review found faults"
    assert attack_it(damaged, must_attack=True) == found


@pytest.mark.parametrize("is_low", [False, True])
def test_reason_names_accepted_faults_and_known_limits(fox, is_low):
    if not is_low:
        fox.set_files(MEDIUM)
    fox.review()
    fox.pr["labels"] = [{"name": attack.LABEL}]
    texts = [finding(), finding(reproduction="B"), finding(harm="crash", met="rarely")]
    fox.world.answers = [said(answer(*texts))]
    world = fox.world
    attack.attack_pr(7, world.cfg, world.repo, world.ctx, world.calls)
    [body] = [cmd[-1] for cmd in world.gh_calls if cmd[1:3] == ["pr", "comment"]]
    fox.comment(body)
    fox.pr["labels"] = []
    ids = [attack.Finding("", text["reproduction"], "", harm=text["harm"]).id for text in texts[:2]]
    level = "low" if is_low else "medium"
    found = f"{level}, for the owner: the attack review found faults"
    assert fox.says() == found

    fox.comment(f"autoloop accept {ids[0]}: fine")
    fox.comment(f"autoloop accept {ids[1]}: fine", "somebody")
    assert fox.says() == found
    fox.comment(f"autoloop accept {ids[1]}: fine")
    where = "only files in `merge.low_paths`, " if is_low else ""
    assert fox.says() == (
        f"{level}, would merge: {where}CI and the review passed, and so did the attack review, "
        "with 2 accepted faults and 1 known limit"
    )


@pytest.mark.parametrize(
    ("files", "reason"),
    [
        ({"src/auth/key.py": "1\n"}, "it changes `src/auth/` (`merge.high_paths`)"),
        ({"autoloop/x.md": "1\n"}, "it changes `autoloop/` (`protected_paths`)"),
    ],
)
def test_high_path(fox, files, reason):
    fox.set_files({"docs/guide.md": "Fox\n"} | files)
    fox.review()
    fox.attack()
    assert fox.says() == f"high, for the owner: {reason}"


@pytest.mark.parametrize("place", ["pull request", "issue"])
@pytest.mark.parametrize(
    ("label", "level"), [("needs-human", "low"), ("Ask-First", "low"), ("risky", "high")]
)
def test_labels(fox, place, label, level):
    blocking = 'auto_merge_block_labels = ["ask-first"]\n'
    fox.settings(f'repo = "{REPO}"\ndefault_branch = "main"\n{blocking}{MERGE}')
    fox.review()
    if place == "issue":
        fox.issue_labels = [label]
    else:
        fox.pr["labels"] = [{"name": label}]
    where = "issue #7" if place == "issue" else "the pull request"
    assert fox.says() == f"{level}, for the owner: label `{label}` on {where}"


@pytest.mark.parametrize("answer", [{}, {"labels": None}, {"labels": [{}]}])
@pytest.mark.parametrize("is_listed", [False, True])
def test_unknown_labels_of_the_issue(fox, answer, is_listed):
    """`autoloop status` has the labels from its list of issues, if that has the issue."""
    fox.review()
    fox.issue_answer = {"title": "Fox", "body": ""} | answer
    if is_listed and answer:
        issues = [{"number": 7, **fox.issue_answer}]
        cfg = fox.world.cfg
        [row] = review_queue.build_open_rows(review_queue.list_open_prs(cfg), cfg, issues)
        said = review_queue.describe_merge(row["merge"])
    else:
        said = fox.says()
    assert said == "high, for the owner: the labels of issue #7 couldn't be read"


def test_pull_request_that_closes_two_issues(fox):
    fox.pr["body"] = "Closes #8\nCloses #7"
    fox.review()
    assert fox.says() == READY
    for number in (7, 8):
        fox.labels_of = {number: ["risky"]}
        assert fox.says() == f"high, for the owner: label `risky` on issue #{number}"


def test_file_moved_out_of_a_high_path(fox):
    author = fox.world.author
    _git(author, "checkout", "-q", "main")
    (author / "src/auth").mkdir(parents=True)
    (author / "docs").mkdir(exist_ok=True)
    fox.world.write("main", **{"src/auth/key.md": "Fox\n" * 9, "docs/a.md": "Hen\n" * 9})
    for old, level in (("src/auth/key.md", "high"), ("docs/a.md", "low")):
        _git(author, "checkout", "-q", "-B", BRANCH, "main")
        _git(author, "mv", old, "docs/new.md")
        _git(author, "commit", "-qm", "move")
        _git(author, "push", "-q", "--force", "origin", BRANCH)
        assert fox.says().startswith(f"{level}, for the owner: ")


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"isCrossRepository": True}, "it comes from a fork"),
        ({"isCrossRepository": None}, "it comes from a fork"),
        ({"headRefName": "greet-the-fox"}, "autoloop didn't build it"),
        ({"headRefName": "autoloop/eval-report"}, "autoloop didn't build it"),
        ({"baseRefName": "next"}, "it doesn't go into the default branch"),
        ({"body": "Closes #8"}, "it doesn't say that it closes issue #7"),
        ({"labels": None}, "GitHub's answer couldn't be read"),
    ],
)
def test_in_doubt_it_is_high(fox, changes, reason):
    fox.review()
    fox.pr |= changes
    assert fox.refresh() == f"high, for the owner: {reason}"


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (lambda files: files * 100, "GitHub listed 100 of 1 changed files"),
        (lambda files: [], "GitHub listed 0 of 1 changed files"),
        (lambda files: {"message": "no"}, "the changed files couldn't be read"),
        (lambda files: ["docs/a.md"], "GitHub's answer couldn't be read"),
        (
            lambda files: [{"filename": "docs/a.md", "status": "renamed"}],
            "GitHub's answer couldn't be read",
        ),
    ],
)
def test_unclear_files_are_high(fox, answer, reason):
    fox.review()
    fox.change_answer = answer
    assert fox.says() == f"high, for the owner: {reason}"


def test_no_changed_files(fox):
    """For example after a commit that undoes the first one."""
    _git(fox.world.author, "revert", "--no-edit", "HEAD")
    _git(fox.world.author, "push", "-q", "origin", BRANCH)
    assert fox.says() == "high, for the owner: GitHub listed 0 of 0 changed files"


def test_copy_of_a_file_in_a_high_path(fox):
    fox.review()
    copy = {"status": "copied", "previous_filename": "src/auth/key.md"}
    fox.change_answer = lambda files: [files[0] | copy]
    assert fox.says() == "high, for the owner: it changes `src/auth/` (`merge.high_paths`)"


def test_more_files_than_github_lists(fox):
    fox.set_files({f"docs/{number}.md": "Fox\n" for number in range(101)})
    fox.review()
    fox.change_answer = lambda files: files[:100]
    assert fox.says() == "high, for the owner: GitHub listed 100 of 101 changed files"


@pytest.mark.parametrize(
    ("down", "level", "reason"),
    [
        ("/files", "high", "the changed files couldn't be read"),
        ("issue view", "high", "the labels of issue #7 couldn't be read"),
        ("/comments", "low", "its comments couldn't be read"),
        ("pr checks", "low", "CI unknown"),
    ],
)
def test_github_does_not_answer(fox, down, level, reason):
    fox.review()
    fox.down = down
    assert fox.refresh() == f"{level}, for the owner: {reason}"
    unknown = json.loads(fox.status("--json"))["unknown"]
    assert any("error connecting" in item["reason"] for item in unknown)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"isDraft": True}, "it is a draft"),
        ({"mergeable": "CONFLICTING"}, "merge conflict"),
        ({"mergeable": "UNKNOWN"}, "merge status pending"),
    ],
)
def test_what_cannot_be_merged_now(fox, monkeypatch, changes, reason):
    monkeypatch.setattr(review_queue, "_sleep", lambda seconds: None)
    fox.review()
    fox.pr |= changes
    assert fox.says() == f"low, for the owner: {reason}"


# --- Which reviews count ---


def test_newer_commit_or_failed_review(fox):
    unreviewed = "low, for the owner: no passed review of the newest commit"
    fox.review()
    fox.comment(f"{implement_issue.REVIEW_FAILURE_MARKER}\nIt isn't good")
    assert fox.says() == unreviewed
    fox.review()
    assert fox.says() == READY
    fox.set_files({"docs/guide.md": "Fox and hen\n"})
    assert fox.says() == unreviewed


def test_comment_without_the_commit_does_not_count(fox):
    """Comments from before the settings say only that the review passed, but not of what."""
    fox.comment("**Review passed:** mutation gate and semantic review both passed.")
    assert fox.says() == "low, for the owner: no passed review of the newest commit"


@pytest.mark.parametrize(("login", "counts"), [(ME, True), (BOT, True), ("somebody", False)])
def test_whose_comments_count(fox, login, counts):
    fox.set_files(MEDIUM)
    fox.review(login)
    fox.attack(login=login)
    assert ("would merge" in fox.says()) is counts


def test_quoted_marker_does_not_count(fox):
    fox.review("somebody")
    fox.comment(f"> {fox.world.comments[0]['body']}")
    fox.comment(f"Look:\n{fox.world.comments[0]['body']}")
    assert "for the owner" in fox.says()


def test_workflow_needs_the_account(fox):
    """In a workflow, GitHub doesn't say which account runs autoloop elsewhere."""
    fox.review()
    fox.world.me = ""
    reason = "it isn't known which account runs autoloop (`merge.account`)"
    assert fox.says() == f"low, for the owner: {reason}"
    fox.settings(f'repo = "{REPO}"\ndefault_branch = "main"\n{MERGE}account = "Example-Owner"\n')
    fox.set_files({"docs/guide.md": "Fox\n"})
    fox.world.me = ME
    fox.review()
    fox.world.me = ""
    assert fox.says() == READY
    fox.world.me = "somebody"  # runs `autoloop status` in another clone
    fox.comment(f"{implement_issue.REVIEW_FAILURE_MARKER}\nno", "somebody")
    assert fox.says() == READY


def test_shallow_clone(fox, tmp_path, monkeypatch):
    """The workflow's checkout has one commit, so git can't say there what the change is."""
    fox.set_files(MEDIUM)
    fox.review()
    fox.attack()
    _git(fox.world.author, "checkout", "-q", "main")
    fox.world.write("main", **{"other.txt": "hen\n"})
    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--depth", "1", fox.world.origin.as_uri(), str(shallow))
    monkeypatch.chdir(shallow)
    assert fox.refresh().startswith("medium, would merge: ")


# --- The settings ---


def test_settings_come_from_the_default_branch(fox):
    fox.review()
    toml = fox.world.repo / "autoloop.toml"
    toml.write_text(toml.read_text().replace('"docs/"', '"docs/", "src/"'))
    fox.set_files(MEDIUM)
    assert fox.says().startswith("medium, ")


def test_settings_do_not_come_from_the_branch_that_is_checked_out(fox):
    """For example the pull request's own branch, with isolation turned off."""
    repo = fox.world.repo
    toml = repo / "autoloop.toml"
    _git(repo, "checkout", "-q", "-b", BRANCH)
    toml.write_text(toml.read_text().replace('"docs/"', '"docs/", "src/"'))
    _git(repo, "commit", "-qam", "change the settings")
    fox.set_files(MEDIUM)
    assert fox.says().startswith("medium, ")


def test_settings_that_are_not_on_the_default_branch_yet(fox):
    toml = fox.world.repo / "autoloop.toml"
    text = toml.read_text()
    fox.settings(f'repo = "{REPO}"\ndefault_branch = "main"\n')
    toml.write_text(text)
    reason = "there are no `[merge]` settings in `autoloop.toml` on origin/main"
    assert fox.says() == f"high, for the owner: {reason}"


@pytest.mark.parametrize("text", ['low_paths = "docs/"', "high_labels = [1]"])
def test_wrong_settings_are_refused(tmp_path, text):
    (tmp_path / "autoloop.toml").write_text(f'repo = "{REPO}"\n[merge]\n{text}\n')
    with pytest.raises(ValueError, match="must be a list of strings"):
        load_config(tmp_path / "autoloop.toml")


def test_misspelled_setting_gets_a_warning(tmp_path, capsys):
    (tmp_path / "autoloop.toml").write_text(f'repo = "{REPO}"\n[merge]\nhigh_path = ["a"]\n')
    load_config(tmp_path / "autoloop.toml")
    assert "unexpected key(s) in [merge]: high_path" in capsys.readouterr().err


def test_without_the_settings_everything_is_as_before(fox, monkeypatch):
    fox.settings(f'repo = "{REPO}"\ndefault_branch = "main"\n')
    assert would_merge.mark_review(7, fox.world.head(), fox.world.repo, fox.world.cfg) == ""
    fox.world.gh_calls.clear()
    monkeypatch.setattr(would_merge, "Judge", None)

    fox.refresh()
    fox.status()
    report = json.loads(fox.status("--json"))

    assert (
        "| Next | PR | Issue | Title | State | CI | Notes |\n"
        "| --- | --- | --- | --- | --- | --- | --- |\n"
        "| next | #7 | #7 | docs: greet the fox (#7) | ready | pass |  |\n"
    ) in fox.queue
    assert set(report["needs_you"][0]) == {
        *("type", "number", "title", "reason", "url", "command"),
    }
    calls = [" ".join(cmd[1:]) for cmd in fox.world.gh_calls]
    assert not [c for c in calls if "/files" in c or "/comments" in c or c.startswith("api user")]
    fields = "number,title,body,url,isDraft,mergeable,labels,files"
    assert {c.split("--json ")[1] for c in calls if c.startswith("pr list")} == {fields}
    assert fox.log() == []


# --- The comments of the reviews ---


@pytest.mark.parametrize("has_rules", [True, False])
def test_review_pr_says_which_commit_it_reviewed(fox, monkeypatch, has_rules):
    if not has_rules:
        fox.settings(f'repo = "{REPO}"\ndefault_branch = "main"\n')
    world = fox.world
    checkout = ["checkout", "-q", "--detach"]
    gh = world.gh

    def answer_gh(cmd):
        if cmd[1:3] == ["pr", "checkout"]:
            _git(world.repo, "fetch", "-q", "origin")
            _git(world.repo, *checkout, f"origin/{BRANCH}")
        done = gh(cmd)
        if cmd[1:3] == ["pr", "comment"]:
            fox.comment(cmd[-1])
        return done

    world.gh = answer_gh
    monkeypatch.setattr(implement_issue, "verify_implementation", lambda *a, **kw: (True, ""))
    world.answers = [said(json.dumps({"approved": True, "summary": "ok", "issues": []}))]

    assert review_pr(7, world.cfg, repo_dir=world.repo, ctx=world.ctx)["success"]

    [comment] = world.comments
    assert comment["body"].startswith("<!-- " if has_rules else "**Review passed:**")
    if has_rules:
        assert fox.says() == READY


def test_push_during_the_review_is_not_reviewed(fox):
    old = fox.world.head()
    fox.set_files({"docs/guide.md": "Fox and hen\n"})
    assert would_merge.mark_review(7, old, fox.world.repo, fox.world.cfg) == ""


def test_review_against_another_branch_is_not_marked(fox):
    """Otherwise it would count after the pull request is changed to the default branch."""
    _git(fox.world.author, "push", "-q", "origin", "main:next")
    fox.pr["baseRefName"] = "next"
    assert would_merge.mark_review(7, fox.world.head(), fox.world.repo, fox.world.cfg) == ""


@pytest.mark.parametrize("auto_fix", [False, True])
def test_build_says_which_commit_was_reviewed(risky, auto_fix):
    risky.cfg.merge_low_paths = ["docs/"]
    assert _build(risky, answer(), auto_fix=auto_fix) is True
    [comment, _] = [cmd[-1] for cmd in risky.gh_calls if cmd[1:3] == ["pr", "comment"]]
    marker, text = comment.split("\n", 1)
    head = _git(risky.origin, "for-each-ref", "--format=%(objectname)", "refs/heads/autoloop")
    assert would_merge._REVIEW_MARKER_RE.fullmatch(marker)[1] == head
    assert text.startswith("**Review passed:**")


# --- Nothing is merged because of this ---


@pytest.mark.parametrize("auto_merge", [False, True])
@pytest.mark.parametrize("has_rules", [False, True])
@pytest.mark.parametrize("text", [answer(), answer(finding())])
def test_auto_merge_is_as_before(risky, monkeypatch, auto_merge, has_rules, text):
    """The settings would leave this change to the owner, and that changes no decision."""
    _with_ci(risky, monkeypatch, "pass")
    risky.cfg.auto_merge = auto_merge
    if has_rules:
        risky.cfg.merge_high_paths = [""]

    _build(risky, text)

    may_merge = auto_merge and text == answer()
    expected = "merged" if may_merge else "skipped-attack" if text != answer() else None
    assert _decision(risky) == (expected or "skipped-disabled")
    merges = [cmd for cmd in risky.gh_calls if cmd[1:3] == ["pr", "merge"]]
    assert len(merges) == may_merge


# --- The log ---


def test_log_has_a_line_per_change(fox):
    first = fox.world.head()
    for _ in range(3):
        fox.says()
    fox.review()
    fox.says()
    second = fox.set_files({"docs/guide.md": "Fox and hen\n"})
    fox.says()
    fox.state = "MERGED"
    fox.status()
    fox.world.gh_calls.clear()
    fox.status()
    assert not [cmd for cmd in fox.world.gh_calls if cmd[1:3] == ["pr", "view"]]  # it is known

    lines = fox.log()
    assert all(line.pop("time").endswith("+00:00") for line in lines)
    unreviewed = {
        "pr": 7,
        "level": "low",
        "verdict": "for the owner",
        "reason": "no passed review of the newest commit",
    }
    reason = "only files in `merge.low_paths`, CI and the review passed"
    assert lines == [
        unreviewed | {"commit": first},
        unreviewed | {"commit": first, "verdict": "would merge", "reason": reason},
        unreviewed | {"commit": second},
        {"pr": 7, "commit": second, "outcome": "merged"},
    ]


def test_two_refreshes_at_once_log_one_line(fox, monkeypatch):
    read = would_merge._last_entries

    def read_slowly(file):
        entries = read(file)
        time.sleep(0.1)  # without the lock, the others read the log now too
        return entries

    monkeypatch.setattr(would_merge, "_last_entries", read_slowly)
    cfg, ctx = fox.world.cfg, RepoContext(fox.world.repo)
    prs = review_queue.list_open_prs(cfg)
    rows = review_queue.build_open_rows(prs, cfg)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: would_merge.log_statements(prs, rows, cfg, ctx), range(4)))
    assert len(fox.log()) == 1


def test_closed_and_opened_again(fox):
    fox.status()
    fox.state = "CLOSED"
    fox.status()
    fox.state = "OPEN"
    fox.status()
    fox.status()
    assert [line.get("outcome") for line in fox.log()] == [None, "closed", None]


def test_no_outcome_while_github_does_not_say(fox):
    fox.status()
    fox.state = "MERGED"
    for down in ("pr list", "pr view"):
        fox.down = down
        fox.status()
        assert len(fox.log()) == 1
    fox.down = ""
    fox.status()
    assert fox.log()[-1]["outcome"] == "merged"


def test_only_autoloops_own_pull_requests_are_logged(fox):
    own = {"number": 8, "headRefName": OTHER, "headRefOid": "b" * 40, "changedFiles": 1}
    fox.pr["headRefName"] = "greet-the-fox"
    fork = {"number": 9, "headRefName": "autoloop/9-x", "isCrossRepository": True}
    fox.more_prs = [
        fox.pr | own | {"title": "Private words", "body": "Closes #8"},
        fox.pr | own | fork | {"title": "From a fork"},
    ]
    fox.refresh()
    [line] = fox.log()
    assert line["pr"] == 8
    assert "Private words" not in json.dumps(line)


def test_log_that_cannot_be_written_is_a_warning(fox, capsys):
    file = RepoContext(fox.world.repo).data_dir / would_merge.STATEMENTS_FILE
    file.mkdir(parents=True)
    assert fox.refresh().startswith("low, ")
    assert "merge_statements.jsonl couldn't be written" in capsys.readouterr().err


def test_log_with_a_broken_line(fox):
    fox.status()
    file = RepoContext(fox.world.repo).data_dir / would_merge.STATEMENTS_FILE
    file.write_text('{"pr": 7, "commit"\n' + file.read_text())
    fox.status()
    assert len(file.read_text().splitlines()) == 2


def test_defaults_are_off():
    assert not AutoLoopConfig().has_merge_rules

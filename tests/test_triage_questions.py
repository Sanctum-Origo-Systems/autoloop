"""Triage lists the open questions of an issue (#771). `gh` and Claude are stand-ins."""

from __future__ import annotations

import json
import re
import subprocess

import pytest

from autoloop import implement_issue, triage_issues
from autoloop.claude_runner import ClaudeResult
from autoloop.config import AutoLoopConfig, RepoContext

ISSUE_LINE = "- Old foxes are deleted after 30 days"
SPEC_LINE = "Foxes are never deleted."
BODY = f"## Expected Behavior\n{ISSUE_LINE}\n\nSpec: docs/foxes.md#keeping\n"
READY = {
    "verdict": "ready",
    "points": 2,
    "priority": "p1",
    "reason": "complete",
    "files_missing": False,
}
CONTRADICTION = {
    "question": "Does the issue change the rule in the spec?",
    "issue_line": ISSUE_LINE,
    "spec_line": SPEC_LINE,
}
NO_FAILURE = {
    "question": "What happens to the other foxes when one can't be deleted?",
    "issue_line": ISSUE_LINE,
}


class World:
    """One issue on GitHub, and what Claude answers. *fails* names gh calls that fail."""

    def __init__(self):
        self.body = BODY
        self.labels: set[str] = set()
        self.repo_labels = {"ready", "rejected", "p1", "question"}
        self.comments: list[dict] = []
        self.answer: dict | str = READY
        self.prompts: list[str] = []
        self.fails: set[str] = set()
        self.association = "OWNER"
        self.edits: list[list[str]] = []

    def gh(self, cmd, **kwargs):
        def reply(code=0, out=""):
            return subprocess.CompletedProcess(cmd, code, out, "")

        if cmd[0] != "gh":
            return reply(1)
        for arg in cmd:
            arg.encode()  # a real process can't be started with half a character either
        fields = cmd[cmd.index("--json") + 1] if "--json" in cmd else ""
        if " ".join(cmd[1:3]) in self.fails or fields in self.fails:
            return reply(1)
        if cmd[1:3] == ["issue", "list"]:
            return reply(out="[]")
        if fields == "comments":
            return reply(out=json.dumps({"comments": self.comments}))
        if cmd[1:3] == ["issue", "comment"]:
            self.add_comment(cmd[cmd.index("--body") + 1])
        if cmd[1:3] == ["issue", "edit"]:
            self.edits.append(cmd)
            if "--body" in cmd:
                self.body = cmd[cmd.index("--body") + 1].strip().replace("\n", "\r\n")
            if "--add-label" in cmd:
                names = set(cmd[cmd.index("--add-label") + 1].split(","))
                if not names <= self.repo_labels:
                    return reply(1)
                self.labels |= names
        return reply()

    def add_comment(self, body, association=None, mine=True):
        author = {"authorAssociation": association or self.association, "viewerDidAuthor": mine}
        self.comments.append({"body": body} | author)

    def claude(self, prompt, *args, **kwargs):
        self.prompts.append(prompt)
        text = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
        return ClaudeResult(text, 0.01, 1, 1, 0, 0, True)

    def triage(self, **cfg):
        config = AutoLoopConfig(repo="acme/widget", **cfg)
        issue = {"number": 7, "title": "Delete old foxes", "body": self.body}
        issue["labels"] = [{"name": name} for name in self.labels]
        return triage_issues.triage_issue(self.ctx, issue, config)

    def ask(self, *questions):
        self.answer = READY | {"questions": list(questions)}
        self.triage()

    def questions(self) -> list[str]:
        return [c["body"] for c in self.comments if "Open questions" in c["body"]]


@pytest.fixture()
def world(monkeypatch, tmp_path) -> World:
    world = World()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/foxes.md").write_text(f"# Foxes\n\n## Keeping\n\n{SPEC_LINE}\n")
    world.ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)
    monkeypatch.setattr(triage_issues.subprocess, "run", world.gh)
    monkeypatch.setattr(triage_issues, "run_claude", world.claude)
    return world


# --- The prompt ---


def test_prompt_asks_the_three_questions(world):
    world.triage(context_paths=["docs/foxes.md"])

    (prompt,) = world.prompts
    rules = " ".join(prompt.partition("OPEN QUESTIONS")[2].partition("Respond with")[0].split())
    assert "contradict a line of a referenced spec section" in rules
    assert "leave out a file that has to change too" in rules
    assert "delete, overwrite, publish or migrate" in rules
    assert "when a step fails" in rules
    assert (
        "never change the verdict, the points, the priority, the reason or files_missing" in rules
    )
    assert "already asks or answers" in rules
    assert '"questions": [...]' in prompt
    assert ISSUE_LINE in prompt and SPEC_LINE in prompt


# --- The comment and the label ---


def test_contradiction_names_both_lines_and_the_issue_stays_ready(world):
    world.ask(CONTRADICTION)

    (comment,) = world.questions()
    assert CONTRADICTION["question"] in comment
    assert f"Issue: `{ISSUE_LINE}`" in comment
    assert f"Spec: `{SPEC_LINE}`" in comment
    assert world.labels == {"ready", "p1", "question"}
    assert world.body == BODY
    assert not [cmd for cmd in world.edits if "--body" in cmd or "--remove-label" in cmd]
    assert len(world.prompts) == 1


def test_missing_failure_handling_gets_the_question(world):
    world.ask(NO_FAILURE)

    (comment,) = world.questions()
    assert NO_FAILURE["question"] in comment
    assert f"Issue: `{ISSUE_LINE}`" in comment
    assert "Spec:" not in comment
    assert "question" in world.labels


@pytest.mark.parametrize(
    "answer",
    [
        READY,
        *(READY | {"questions": value} for value in ([], None, "none", 3, {"question": "Why?"})),
        READY | {"questions": ["Why?", None, 1, {}, {"question": "Why?"}, {"issue_line": "x"}]},
        READY | {"questions": [{"question": ["Why?"], "issue_line": {"a": 1}}]},
        READY | {"questions": [{"question": " ", "issue_line": "\n"}]},
    ],
)
def test_no_usable_question_means_no_comment_and_no_label(world, answer):
    world.answer = answer
    results = world.triage()

    assert len(results) == len(world.prompts) == 1
    assert world.labels == {"ready", "p1"}
    assert [c["body"] for c in world.comments] == ["**Auto-triage — Ready (p1):** complete"]


def test_a_broken_question_does_not_lose_the_others(world):
    world.ask({"question": 5}, CONTRADICTION | {"spec_line": 5})

    (comment,) = world.questions()
    assert "1. " + CONTRADICTION["question"] in comment
    assert "Spec:" not in comment


@pytest.mark.parametrize("line", [r"files match \d+", 'the "old" foxes', "never ends"])
def test_a_quoted_line_that_breaks_the_json_does_not_lose_the_verdict(world, line):
    text = json.dumps(READY)[:-1] + f', "questions": [{{"question": "Why?", "issue_line": "{line}"'
    world.answer = text if "ends" in line else f'{text}, "spec_line": ""}}]}}'
    world.triage()

    assert world.labels == {"ready", "p1"}
    assert not world.questions()


def test_a_broken_answer_that_lacks_more_than_the_questions_is_rejected_as_before():
    rejected = {"verdict": "rejected", "reason": "Failed to parse triage response"}
    for text in (
        r'{"verdict": "ready", "questions": ["\d"], "priority": "p1", "reason": "fine"}',
        r'{"verdict": "needs-decomposition", "priority": "p1", "reason": "big", '
        r'"questions": ["\d"], "decomposition": []}',
    ):
        assert triage_issues.parse_triage_response(text) == rejected


# Unescaped quotes, as an issue about triage itself could have.
QUOTED_VERDICTS = [
    '{"verdict": "rejected"}',
    '{"verdict": "rejected", "priority": "p2", "reason": "vague", "questions": []}',
]


@pytest.mark.parametrize("line", QUOTED_VERDICTS)
def test_a_quoted_verdict_is_not_the_answer(world, line):
    questions = f'"questions": [{{"question": "Why?", "issue_line": "{line}"}}]'
    world.answer = f"{json.dumps(READY)[:-1]}, {questions}}}"
    world.triage()

    assert len(world.prompts) == 1, "the issue isn't rewritten"
    assert world.labels == {"ready", "p1"}
    assert not world.questions()

    # With the questions first, nothing of the answer can be read.
    unreadable = triage_issues.parse_triage_response("no JSON")
    answer = f"{{{questions}, {json.dumps(READY)[1:]}"
    assert triage_issues.parse_triage_response(answer) == unreadable


def test_a_quoted_verdict_in_valid_json_is_kept_in_its_question(world):
    world.ask(NO_FAILURE | {"issue_line": QUOTED_VERDICTS[1]})
    assert f"Issue: `{QUOTED_VERDICTS[1]}`" in world.questions()[0]


@pytest.mark.parametrize("verdict", ["rejected", "needs-human"])
def test_an_issue_that_is_not_ready_gets_no_questions(world, verdict):
    world.repo_labels.add("needs-human")
    if verdict == "rejected":
        world.answer = READY | {"verdict": "rejected", "questions": [NO_FAILURE]}
        world.triage()
    else:
        world.body += "\n**File:** autoloop/fox.sh\n"
        world.ask(NO_FAILURE)
    assert world.labels == {verdict}
    assert not world.questions()


@pytest.mark.parametrize("depth", [0, 1])
def test_an_issue_approved_after_a_split_verdict_gets_its_questions(world, monkeypatch, depth):
    """Depth 0: the parts collapse into one. Depth 1: small enough for a part."""
    monkeypatch.setattr(triage_issues, "get_decomposition_depth", lambda *args: depth)
    step = {"order": 1, "title": "Delete", "points": 5, "files": ["src/fox.py"]}
    split = {"verdict": "needs-decomposition", "points": 5, "decomposition": [step]}
    world.answer = READY | split | {"questions": [NO_FAILURE]}
    world.triage()

    assert world.labels == {"ready", "p1", "question"}
    assert len(world.questions()) == 1


# --- Asked once ---


def test_second_triage_of_the_same_text_asks_nothing_again(world):
    world.ask(CONTRADICTION)
    world.labels.discard("question")  # a person took it off
    world.body = BODY.replace("\n", "\r\n") + "\n"  # GitHub can change line ends

    world.ask(CONTRADICTION | {"question": "Is the spec still right about foxes?"}, NO_FAILURE)

    assert len(world.questions()) == 1
    assert world.labels == {"ready", "p1"}


def test_changed_text_can_get_new_questions(world):
    world.ask(CONTRADICTION)
    world.body += "\nThe archive is deleted too.\n"
    world.ask(NO_FAILURE)

    assert len(world.questions()) == 2
    assert world.questions()[0] in world.prompts[1], "Claude sees what was already asked"


def test_rewritten_issue_is_asked_once(world, monkeypatch, tmp_path):
    """The text on GitHub is a cleaned one, so the next triage reads another text than Claude wrote."""
    monkeypatch.setenv("HOME", str(tmp_path / "ann"))
    answers = [
        READY | {"verdict": "rejected"},
        f"## Expected Behavior\nDelete {tmp_path}/ann/foxes\n",
        *[READY | {"questions": [NO_FAILURE]}] * 2,
    ]

    def claude(prompt, *args, **kwargs):
        world.answer = answers.pop(0)
        return world.claude(prompt)

    monkeypatch.setattr(triage_issues, "run_claude", claude)
    world.triage()
    world.triage()

    assert answers == []
    assert len(world.questions()) == 1


def test_only_autoloops_own_or_a_trusted_comment_counts_as_asked(world):
    world.association = "NONE"  # a bot account
    world.ask(NO_FAILURE)
    world.ask(NO_FAILURE)
    assert len(world.questions()) == 1

    for comment in world.comments:
        comment["viewerDidAuthor"] = False
    world.ask(NO_FAILURE)
    assert len(world.questions()) == 2


def test_unreadable_comments_post_nothing(world, capsys):
    world.fails = {"comments"}
    world.ask(NO_FAILURE)

    assert not world.questions()
    assert world.labels == {"ready", "p1"}
    assert NO_FAILURE["question"] in capsys.readouterr().out


# --- When GitHub refuses ---


def test_missing_label_still_posts_the_comment(world, capsys):
    world.repo_labels.remove("question")
    world.ask(NO_FAILURE)

    assert len(world.questions()) == 1
    assert world.labels == {"ready", "p1"}
    assert "autoloop upgrade" in capsys.readouterr().out


def test_failed_comment_sets_no_label_and_shows_the_questions(world, capsys):
    world.fails = {"issue comment"}
    world.ask(NO_FAILURE)

    assert world.labels == {"ready", "p1"}
    assert NO_FAILURE["question"] in capsys.readouterr().out


# --- A public comment ---


def test_comment_mentions_nobody_and_closes_nothing(world, monkeypatch):
    token = "gh" + "p_" + "q1F2" * 9
    text = f"Does this close #12, @jordan-example?\n\nCloses #13 {token} \ud800"
    world.ask({"question": text, "issue_line": f"`x` @jordan-example #14 {token}", "spec_line": ""})

    (comment,) = world.questions()
    assert token[:12] not in comment
    prose = re.sub(r"(`+).*?(?<!`)\1(?!`)", "", comment)
    assert not re.search(r"@\w|#\d", prose)
    assert "\nCloses" not in comment
    assert "`` `x` @jordan-example #14 *** ``" in comment, "a code span, in which nothing is linked"


def test_question_can_not_hide_text_as_html(world):
    text = "<!-- Is <name> kept? --> <b>@jordan-example"
    world.ask(CONTRADICTION | {"question": text})

    comment = world.questions()[0].partition("-->")[2]  # after the marker
    assert not re.search(r"<\S*[\w!/?]", comment.replace("<\u200b", ""))
    assert comment.replace("\u200b", "").count(text) == 1, "the question can still be read"
    assert f"Issue: `{ISSUE_LINE}`" in comment and f"Spec: `{SPEC_LINE}`" in comment


def test_long_answers_are_cut_after_cleaning(world):
    token = "gh" + "p_" + "q1F2" * 9
    long = {"question": "x " * 145 + token, "issue_line": "y " * 145 + token}
    world.ask(*[long] * 50)

    (comment,) = world.questions()
    assert "ghp_" not in comment
    assert len(comment) < 4_000
    assert "5. " in comment and "6. " not in comment


# --- The label blocks nothing ---


def test_label_is_no_reason_to_skip_an_issue(monkeypatch):
    cfg = AutoLoopConfig(repo="acme/widget")
    issue = {"number": 7, "title": "Foxes", "body": "", "labels": [{"name": "question"}]}
    issues = [issue]

    def gh(cmd, **kwargs):
        out = json.dumps(issues) if cmd[:3] == ["gh", "issue", "list"] else "[]"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(subprocess, "run", gh)
    monkeypatch.setattr(implement_issue, "cfg", cfg)
    assert triage_issues.list_untriaged_issues(cfg) == [issue]
    issue["labels"].append({"name": "ready"})
    assert implement_issue.get_top_ready_issue() == issue


def test_parts_of_a_split_issue_do_not_inherit_the_label():
    labels = [{"name": "question"}, {"name": "backend"}]
    assert triage_issues.inherited_labels(labels, AutoLoopConfig()) == ["backend"]

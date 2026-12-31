"""Everything that AutoLoop posts to GitHub goes through `publishable` (#740).

The first part reads the source, so that a new `gh` call can't be forgotten. The second part runs
the code with a fake `gh`. All secrets are made up.
"""

import ast
import json
import subprocess
from pathlib import Path

import pytest

from autoloop import attack, cli, fix_pr, implement_issue, triage_issues, would_merge
from autoloop.config import AutoLoopConfig, RepoContext

SOURCE = Path(implement_issue.__file__).parent

TEXT_FLAGS = {"--body", "--body-file", "--comment", "--notes", "--notes-file", "--title"}
SHORT_FLAGS = {"-b", "-c", "-F", "-n", "-t"}  # of `gh issue` and `gh pr`
JOINED = tuple(f"{flag}=" for flag in TEXT_FLAGS) + ("body=", "title=")  # the last two: `gh api -f`

# (file, function, expression) -> why this text is posted as it is.
EXCEPTIONS = {
    ("triage_issues.py", "redirect_dependents", "new_body"): (
        "a person's issue body, in which only the `Depends on` line changes"
    ),
    ("create_issue.py", "update_issue", "title"): "a person confirmed it at the prompt",
    ("create_issue.py", "update_issue", "body"): "a person confirmed it at the prompt",
    ("create_issue.py", "main", "title"): "a person confirmed it at the prompt",
    ("create_issue.py", "main", "body"): "a person confirmed it at the prompt",
    ("init.py", "create_review_queue_issue", "REVIEW_QUEUE_BODY"): "a fixed text",
    ("review_queue.py", "refresh_review_queue", "path"): (
        "a table of pull requests with their titles, which people wrote and GitHub already shows"
    ),
}


def _is_clean(node: ast.expr) -> bool:
    """A fixed text, or a direct call of `publishable`."""
    if isinstance(node, ast.Constant):
        return True
    if not isinstance(node, ast.Call):
        return False
    return getattr(node.func, "id", getattr(node.func, "attr", "")) == "publishable"


def find_unclean_posts(source: str) -> list[tuple[str, str]]:
    """Return (function, expression) for each text given to `gh` without `publishable`."""
    tree = ast.parse(source)
    functions, seen, found = {}, set(), []
    for node in ast.walk(tree):  # outer functions come first, so the innermost name wins
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions |= {id(inner): node.name for inner in ast.walk(node)}
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument":
            seen |= {id(arg) for arg in node.args}  # AutoLoop's own command line

    def report(node: ast.AST) -> None:
        found.append((functions.get(id(node), ""), ast.unparse(node)))

    for node in ast.walk(tree):
        if not isinstance(node, (ast.List, ast.Tuple)):
            continue
        words = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
        short = SHORT_FLAGS if words[:1] == ["gh"] and words[1:2] != ["api"] else set()
        for flag, value in zip(node.elts, node.elts[1:]):
            if isinstance(flag, ast.Constant) and flag.value in TEXT_FLAGS | short:
                seen.add(id(flag))
                if not _is_clean(value):
                    report(value)
    for node in ast.walk(tree):
        # A flag whose text can't be found, such as in cmd.append("--body").
        if isinstance(node, ast.Constant) and node.value in TEXT_FLAGS and id(node) not in seen:
            report(node)
        # "--body=" + text, f"--body={text}" and `gh api -f body=...`
        first = node.values[0] if isinstance(node, ast.JoinedStr) and node.values else None
        first = node.left if isinstance(node, ast.BinOp) else first
        if isinstance(first, ast.Constant) and str(first.value).startswith(JOINED):
            report(node)
    return found


@pytest.mark.parametrize("path", sorted(SOURCE.glob("**/*.py")), ids=lambda p: p.name)
def test_every_post_goes_through_publishable(path):
    unclean = {(path.name, *post) for post in find_unclean_posts(path.read_text(encoding="utf-8"))}
    assert unclean - set(EXCEPTIONS) == set(), "Wrap the text in redact.publishable(...)"


def test_exceptions_are_still_needed():
    found = {
        (path.name, *post)
        for path in SOURCE.glob("**/*.py")
        for post in find_unclean_posts(path.read_text(encoding="utf-8"))
    }
    assert set(EXCEPTIONS) == found


@pytest.mark.parametrize(
    ("call", "expression"),
    [
        ('run(["gh", "issue", "comment", "1", "--body", text])', "text"),
        ('run(["gh", "issue", "comment", "1", "-b", text])', "text"),
        ('run(["gh", "pr", "create", "--title", f"fix: {text}", "--body", "x"])', "f'fix: {text}'"),
        ('run(["gh", "pr", "close", "1", "--comment", clean(text)])', "clean(text)"),
        ('run(["gh", "pr", "comment", "1", "--body", publishable(a) + b])', "publishable(a) + b"),
        ('run(["gh", "release", "create", "--notes", text])', "text"),
        ('cmd += ["--body", text]', "text"),
        ('cmd.append("--body")', "'--body'"),
        ('run(("gh", "issue", "edit", "1", "--body-file", path))', "path"),
        ('run(["gh", "issue", "edit", "1", f"--body={text}"])', "f'--body={text}'"),
        ('run(["gh", "issue", "edit", "1", "--body=" + text])', "'--body=' + text"),
        ('run(["gh", "api", "x", "-f", f"body={text}"])', "f'body={text}'"),
    ],
)
def test_a_new_unclean_post_is_found(call, expression):
    assert find_unclean_posts(f"def post(text):\n    {call}\n") == [("post", expression)]


@pytest.mark.parametrize(
    "call",
    [
        'run(["gh", "issue", "comment", "1", "--body", "Superseded."])',
        'run(["gh", "issue", "comment", "1", "--body", publishable(f"a {text}")])',
        'run(["gh", "issue", "comment", "1", "--body", redact.publishable(text)])',
        'run(["gh", "api", "graphql", "-F", f"number={number}"])',
        'run(["git", "checkout", "-b", branch])',
        'parser.add_argument("--title", help=text)',
    ],
)
def test_other_calls_are_not_reported(call):
    assert find_unclean_posts(call) == []


# --- What the fake gh receives ---

TOKEN = "gh" + "p_" + "q1F2" * 9
VALUE = "quick+brown/fox"


@pytest.fixture()
def dirty(monkeypatch, tmp_path) -> str:
    """A text with a home folder, a pytest folder, a token and a value of the environment."""
    monkeypatch.setenv("HOME", str(tmp_path / "ann"))
    monkeypatch.setenv("EXAMPLE_PASSWD", VALUE)
    return f"see {tmp_path}/ann/notes, /tmp/pytest-of-ann/pytest-0/a, {TOKEN} and {VALUE}"


@pytest.fixture()
def posts(monkeypatch, tmp_path):
    """Collect every gh command that posts something. Every command succeeds."""
    sent = []

    def run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "gh" and TEXT_FLAGS & set(cmd):
            sent.append(cmd)
        url = "https://github.com/example-org/fox/issues/9\n"
        return subprocess.CompletedProcess(cmd, 0, url if "create" in cmd else "", "")

    monkeypatch.setattr(subprocess, "run", run)
    cfg = AutoLoopConfig(repo="example-org/fox", default_branch="main")
    monkeypatch.setattr(implement_issue, "cfg", cfg)
    return sent


ISSUE = {"number": 7, "title": "fix: greet the fox", "body": ""}


def _denied_command(dirty, cfg):
    """The token crosses the place where a denied command is cut."""
    padding = "x" * (implement_issue._MAX_DENIAL_DETAIL_CHARS - 20)
    denials = [
        {"tool_name": "Bash", "tool_input": {"command": f"cat {dirty}"}},
        {"tool_name": "Bash", "tool_input": {"command": f"{padding} {TOKEN}"}},
    ]
    lines = implement_issue.format_permission_denials(denials)
    implement_issue.create_pr(ISSUE, "autoloop/7-fox", permission_denials=lines)


def _sub_issues(dirty, cfg):
    steps = [
        {"order": n, "title": f"feat: {dirty} {n}", "points": 5, "files": [f"src/{n}.py", dirty]}
        | {"why_first": dirty}
        for n in (1, 2)
    ]
    triage_issues.decompose_issue(7, {"decomposition": steps, "points": 10}, cfg, dirty)


POSTS = {
    "failing review": lambda text, cfg: implement_issue.post_attempt_failure(7, 1, text),
    "review cut in a token": lambda text, cfg: implement_issue.post_attempt_failure(
        7, 1, f"{text} {'x' * 1990}"
    ),
    "malformed review": lambda text, cfg: implement_issue.post_attempt_failure(
        7, 1, implement_issue.parse_review_response("x" * 480 + f" {TOKEN} {text}")[1]
    ),
    "denied command": _denied_command,
    "design": lambda text, cfg: implement_issue.post_design(7, text),
    "fix-pr comment": lambda text, cfg: fix_pr.post_pr_comment(7, cfg.repo, text),
    "rejected": lambda text, cfg: triage_issues.reject_issue(7, text, cfg),
    "approved": lambda text, cfg: triage_issues.approve_issue(7, "p2", text, cfg),
    "rewritten": lambda text, cfg: triage_issues.apply_rewrite(7, text, cfg),
    "files": lambda text, cfg: triage_issues.enrich_issue_with_files(
        7, [{"path": text, "reason": text}], cfg
    ),
    "duplicate": lambda text, cfg: triage_issues.flag_duplicate(
        7, [{"number": 3, "title": text, "reason": text}], cfg
    ),
    "sub-issues": _sub_issues,
}


def _assert_clean(posts, tmp_path):
    assert posts
    for cmd in posts:
        text = "\n".join(cmd)
        for private in (f"{tmp_path}/ann", "pytest-of-ann", TOKEN[:12], TOKEN[-12:], VALUE):
            assert private not in text


@pytest.mark.parametrize("name", POSTS)
def test_private_values_do_not_reach_gh(posts, dirty, tmp_path, name):
    POSTS[name](dirty, implement_issue.cfg)
    _assert_clean(posts, tmp_path)
    if name == "sub-issues":
        assert [cmd[2] for cmd in posts].count("create") == 2
    if "cut" not in name and name != "malformed review":
        assert any("~/notes" in "\n".join(cmd) for cmd in posts)


@pytest.mark.parametrize("approved", [True, False])
def test_review_pr_comment(monkeypatch, posts, dirty, tmp_path, approved):
    pr = {"headRefName": "fix/7", "title": "Fix (#7)", "body": ""}
    record = subprocess.run

    def run(cmd, *args, **kwargs):
        record(cmd, *args, **kwargs)
        out = json.dumps(pr) if isinstance(cmd, list) and "view" in cmd else "1\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(implement_issue, "verify_implementation", lambda *a, **kw: (False, dirty))
    monkeypatch.setattr(implement_issue, "log_run", lambda *a, **kw: None)
    review = json.dumps({"approved": approved, "issues": [dirty], "summary": dirty})
    result = type(
        "R", (), dict.fromkeys(_NUMBERS, 0) | {"text": review, "success": True, "error": ""}
    )()
    monkeypatch.setattr("autoloop.claude_runner.run_claude", lambda *a, **kw: result)
    ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path)

    cli.review_pr(7, implement_issue.cfg, repo_dir=tmp_path, ctx=ctx)

    _assert_clean(posts, tmp_path)


_NUMBERS = (
    *("cost_usd", "input_tokens", "output_tokens"),
    *("cache_read_tokens", "cache_creation_tokens", "timed_out"),
)


def test_a_persons_issue_body_is_not_rewritten(monkeypatch, posts, dirty):
    """Only the `Depends on` line changes, byte for byte."""
    body = f"Depends on: #7\r\n\r\n{dirty}\t \r\nBearer abcdefghij0123456789\n"
    dependent = {"number": 9, "body": body}
    monkeypatch.setattr(triage_issues, "list_open_dependents", lambda parent, cfg: [dependent])

    assert triage_issues.redirect_dependents(7, [11, 12], implement_issue.cfg) == [9]

    edit = next(cmd for cmd in posts if cmd[2] == "edit")
    assert edit[-1] == triage_issues.replace_dependency(body, 7, [11, 12])
    assert edit[-1].endswith(body.split("#7", 1)[1])


def test_texts_that_autoloop_reads_back_are_unchanged(monkeypatch, posts):
    monkeypatch.setenv("EXAMPLE_API_KEY", VALUE)
    texts = [
        implement_issue.REVIEW_FAILURE_MARKER,
        implement_issue.DESIGN_COMMENT_MARKER,
        fix_pr.COMMENT_PREFIX,
        "Closes #42\n\n## Summary\nfix: über (#42)\n",
        "Depends on: #12, #13\nParent issue: #7\nSpec: docs/spec.md#fox\n- [ ] `src/fox.py`\n",
        triage_issues.build_dependency_rewrite_comment(7, [8, 9]),
        triage_issues.build_sub_issue_summary_comment(7, [8, 9]),
        implement_issue.build_timeout_comment(1, 1800),
        attack._MARKER.format("passed", "0123abcd" * 5, "4567cdef" * 5),
        would_merge._REVIEW_MARKER.format("0123abcd" * 5, "4567cdef" * 5),
        f"- Branch: `autoloop/7-fox`\n- Commit: `{'0123abcd' * 5}`\n",
    ]
    for text in texts:
        assert implement_issue.publishable(text) == text

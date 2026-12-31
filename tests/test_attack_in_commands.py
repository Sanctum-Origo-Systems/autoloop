"""`review.depth = "attack"` in builds, in `review-pr` and in the MCP server (#760)."""

import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest

from autoloop import attack, claude_runner, implement_issue
from autoloop.cli import main, review_pr
from autoloop.config import SystemicError
from autoloop.eval import load_run_history
from tests.test_attack import ME, _check, answer, finding, said
from tests.test_attack import world as attacked
from tests.test_failed_builds import BRANCH, _git
from tests.test_failed_builds import world as builds
from tests.test_mcp_repo_dir import mcp_tools

__all__ = ["attacked", "builds", "mcp_tools"]


# --- Builds ---


@pytest.fixture()
def risky(builds, monkeypatch):
    """A `world` whose agent adds code that deletes a folder."""
    world = builds
    world.answers, world.prompts, world.fixes, world.labels = [], [], [], set()
    gh = world.gh

    def agent(issue, previous_errors=None, *, repo_dir=None):
        world.builds += 1
        (repo_dir / "store.py").write_text("import shutil\nshutil.rmtree('old')\n")
        _git(repo_dir, "add", "store.py")
        _git(repo_dir, "commit", "-q", "-m", "feat: clean up")
        return world.claude()

    def answer_gh(cmd):
        done = gh(cmd)
        if cmd[1:3] == ["pr", "view"] and "baseRefName" in cmd[-1]:
            pr = {"title": "fix (#42)", "body": "", "baseRefName": "main", "headRefName": BRANCH}
            labels = [{"name": name} for name in world.labels]
            done.stdout = json.dumps(pr | {"labels": labels, "isCrossRepository": False})
        elif cmd[1:3] == ["pr", "edit"]:
            {"--add-label": world.labels.add, "--remove-label": world.labels.discard}[cmd[-2]](
                cmd[-1]
            )
        return done

    def run_claude(prompt, *args, **kwargs):
        world.prompts.append(prompt)
        return world.answers.pop(0)

    def fix(pr_number, findings, repo_dir):
        world.fixes.append(findings)
        folder = world.repo.parent / "fix"
        _git(world.repo, "worktree", "add", "-q", "--detach", str(folder), f"origin/{BRANCH}")
        (folder / "store.py").write_text("import shutil\nshutil.rmtree('older')\n")
        _git(folder, "commit", "-qam", "fix: address review findings")
        _git(folder, "push", "-q", "origin", f"HEAD:{BRANCH}")

    world.gh = answer_gh
    world.cfg.review_depth = "attack"
    monkeypatch.setattr(implement_issue, "implement", agent)
    monkeypatch.setattr(implement_issue, "_run_fix_pr", fix)
    monkeypatch.setattr(claude_runner, "run_claude", run_claude)
    return world


def _build(world, *answers, auto_fix=False) -> bool:
    world.answers = [a if not isinstance(a, str) else said(a) for a in answers]
    issue = {"number": 42, "title": "fix: greet the fox — über", "body": "", "labels": []}
    return implement_issue.implement_single_issue(issue, ctx=world.ctx, auto_fix=auto_fix)


def _comments(world) -> list[str]:
    return [cmd[-1] for cmd in world.gh_calls if cmd[:3] == ["gh", "pr", "comment"]]


def test_build_attacks_a_risky_change(risky, capsys):
    assert _build(risky, answer()) is True

    [comment] = _comments(risky)
    assert "**Attack review: nothing found.**" in comment
    [row] = load_run_history(risky.ctx)
    assert (row["cost_usd"], row["review_cost_usd"], row["input_tokens"]) == (1.5, 1.5, 1000)
    assert (row["attack"]["results"], row["attack"]["cost_usd"]) == (["passed"], 1.5)
    assert abs(sum(row["phases"].values()) - row["duration_seconds"]) <= 4  # each is rounded
    out = capsys.readouterr().out
    assert "Attack review: passed" in out and "Cost: $1.50" in out and "Claude calls: 3" in out


def test_time_of_the_attack_is_in_the_review_phase(risky, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr("autoloop.phases.time", SimpleNamespace(monotonic=lambda: clock.now))

    def slow(*args, **kwargs):
        clock.now += 300
        return said(_check(False) if risky.fixes else answer(finding()))

    monkeypatch.setattr(claude_runner, "run_claude", slow)
    _build(risky, auto_fix=True)

    [row] = load_run_history(risky.ctx)
    assert (row["phases"]["review"], row["duration_seconds"]) == (600, 600)
    assert row["attack"] == {"results": ["faults", "passed"], "cost_usd": 3.0, "seconds": 600}


@pytest.fixture()
def merges(risky, monkeypatch) -> list:
    risky.cfg.auto_merge = True
    tried = []
    merge = lambda *args, **kwargs: tried.append(args) or ("merged-in-test", {})  # noqa: E731
    monkeypatch.setattr(implement_issue, "try_auto_merge", merge)
    return tried


def _decision(world) -> str:
    return load_run_history(world.ctx)[-1]["auto_merge"]["decision"]


def test_only_an_attack_that_found_nothing_can_be_merged(risky, merges):
    _build(risky, answer())
    assert (len(merges), _decision(risky)) == (1, "merged-in-test")


def test_known_limit_is_not_fixed_and_does_not_stop_the_merge(risky, merges):
    _build(risky, answer(finding(harm="crash", met="rarely")), auto_fix=True)
    assert (len(merges), _decision(risky)) == (1, "merged-in-test")
    assert (risky.fixes, risky.labels) == ([], set())
    assert "**1 known limit**" in _comments(risky)[-1]


@pytest.mark.parametrize(
    "answers", [[answer(finding())], ["unreadable"], [said(success=False, timed_out=True)]]
)
def test_without_a_passed_attack_nothing_is_merged(risky, merges, answers):
    assert _build(risky, *answers) is True
    assert (merges, _decision(risky)) == ([], "skipped-attack")
    assert "needs-human" in risky.labels


def _with_ci(world, monkeypatch, bucket: str) -> list:
    """Let CI end with *bucket*, for a repo with a record that is good enough to merge."""
    gh, asked = world.gh, []

    def answer_gh(cmd):
        done = gh(cmd)
        if cmd[1:3] == ["pr", "checks"]:
            asked.append(cmd)
            done.stdout = json.dumps([{"bucket": bucket, "name": "test"}])
        elif cmd[-2:] == ["--json", "labels"]:
            done.stdout = '{"labels": []}'
        return done

    world.gh = answer_gh
    world.cfg.auto_merge = True
    world.cfg.protected_paths = []
    monkeypatch.setattr("autoloop.eval.fetch_pr_data", lambda repo: [])
    monkeypatch.setattr("autoloop.eval.is_auto_merge_ready", lambda *args, **kwargs: "Yes")
    return asked


@pytest.mark.parametrize(
    ("text", "bucket", "decision", "asks_ci"),
    [
        (answer(), "pass", "merged", True),
        (answer(), "cancel", "skipped-ci-failed", True),
        (answer(finding()), "pass", "skipped-attack", False),
        ("unreadable", "pass", "skipped-attack", False),
    ],
)
def test_merge_needs_a_passed_attack_and_all_of_ci(
    risky, monkeypatch, text, bucket, decision, asks_ci
):
    asked = _with_ci(risky, monkeypatch, bucket)
    _build(risky, text)
    assert (_decision(risky), bool(asked)) == (decision, asks_ci)
    assert any(cmd[1:3] == ["pr", "merge"] for cmd in risky.gh_calls) is (decision == "merged")


def test_build_fixes_once_and_checks_once(risky, merges):
    _build(risky, answer(finding()), _check(False), _check(False), auto_fix=True)

    assert (len(risky.prompts), len(risky.fixes)) == (2, 1)
    assert (merges, _decision(risky)) == ([], "skipped-attack")
    assert risky.labels == set()


def test_attack_that_crashes_is_not_finished(risky, merges, capsys):
    crash = said(success=False, error="Claude failed: usage limit")

    assert _build(risky, crash, auto_fix=True) is True

    assert (merges, _decision(risky), risky.fixes) == ([], "skipped-attack", [])
    assert "Claude failed: usage limit" in _comments(risky)[-1]
    assert "needs-human" in risky.labels
    assert load_run_history(risky.ctx)[0]["cost_usd"] == 1.5


def test_attack_without_an_answer_from_github_stops_the_run(risky, merges, monkeypatch):
    def fail(*args):
        raise SystemicError("PR #7 couldn't be read from GitHub.")

    monkeypatch.setattr(attack, "_read_pr", fail)
    # `autoloop run` doesn't build the issue again after this kind of error.
    unfinished = implement_issue.ReviewUnfinishedError
    with pytest.raises(unfinished, match="PR #7 is open, but its attack review isn't finished"):
        _build(risky)
    assert (merges, _decision(risky)) == ([], "skipped-attack")


def test_build_says_if_the_cost_of_the_attack_is_unknown(risky, capsys):
    _build(risky, said(success=False, timed_out=True, cost_usd=0))
    assert "Cost: $0.00, without the attack, whose cost is not known" in capsys.readouterr().out
    assert load_run_history(risky.ctx)[0]["attack"]["cost_usd"] is None


def test_basic_build_has_no_attack(risky):
    risky.cfg.review_depth = "basic"

    assert _build(risky) is True

    assert (risky.prompts, _comments(risky)) == ([], [])
    assert not [cmd for cmd in risky.gh_calls if cmd[1] == "api"]
    assert "attack" not in load_run_history(risky.ctx)[0]


@pytest.mark.parametrize(
    ("depth", "options"), [("basic", ("--json",)), ("attack", ("--json", "--depth", "basic"))]
)
def test_auto_fix_rounds_do_not_attack(risky, monkeypatch, depth, options):
    """Otherwise each of them could attack, and fix what that found."""
    commands = []

    def run(*args, repo_dir):
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    risky.cfg.review_depth = depth
    monkeypatch.setattr(implement_issue, "_run_autoloop", run)
    implement_issue.run_auto_fix_loop(7, {"number": 42}, risky.cfg, risky.repo)
    assert commands == [("review-pr", "7", *options)]


# --- review-pr ---


@pytest.fixture()
def reviewed(attacked, monkeypatch):
    """`review-pr` with a reviewer that approves. The next answers are for the attack."""
    monkeypatch.setattr(implement_issue, "verify_implementation", lambda *a, **kw: (True, ""))

    def review(*answers, approved=True) -> dict:
        first = json.dumps({"approved": approved, "issues": ["ISSUE 1"], "summary": "ok"})
        attacked.answers = [said(first), *map(said, answers)]
        return review_pr(7, attacked.cfg, repo_dir=attacked.repo, ctx=attacked.ctx)

    attacked.review = review
    return attacked


def _row(world) -> dict:
    return load_run_history(world.ctx)[-1]


def test_review_with_an_attack(reviewed):
    result = reviewed.review(answer())

    assert (result["success"], result["cost_usd"], result["output_tokens"]) == (True, 3.0, 400)
    assert ["Review passed" in c["body"] for c in reviewed.comments] == [True, False]
    assert (_row(reviewed)["cost_usd"], _row(reviewed)["success"]) == (3.0, True)
    assert _row(reviewed)["attack"]["results"] == ["passed"]


def test_review_with_a_fault(reviewed):
    result = reviewed.review(answer(finding()))

    assert result["success"] is False
    assert "REPRO" in result["findings"][-1]
    assert reviewed.labels == {"needs-human"}
    assert _row(reviewed)["success"] is False


def test_review_after_the_fault_was_accepted(reviewed):
    """The review itself is repeated, but not the attack."""
    reviewed.review(answer(finding()))
    fault_id = attack.Finding("", finding()["reproduction"], "", harm="broken-line").id
    reviewed.comments.append({"login": ME, "body": f"autoloop accept {fault_id}: fine"})

    result = reviewed.review()

    assert (result["success"], len(reviewed.prompts)) == (True, 3)
    assert reviewed.labels == set()
    assert _row(reviewed)["attack"]["results"] == ["passed"]


def test_failed_review_is_not_attacked(reviewed):
    assert reviewed.review(approved=False)["success"] is False
    assert len(reviewed.prompts) == 1


@pytest.mark.parametrize(
    "unfinished",
    [
        said("unreadable"),
        said(success=False, timed_out=True, cost_usd=0),
        said(success=False, error="Claude failed: usage limit"),
    ],
)
def test_review_whose_attack_did_not_finish(reviewed, unfinished):
    reviewed.answers = [said(json.dumps({"approved": True, "summary": "ok"})), unfinished]

    result = review_pr(7, reviewed.cfg, repo_dir=reviewed.repo, ctx=reviewed.ctx)

    assert (result["success"], _row(reviewed)["success"]) == (False, False)
    assert reviewed.labels == {"needs-human"}
    assert "Attack review: not finished" in reviewed.comments[-1]["body"]


def test_basic_review_is_as_before(reviewed):
    reviewed.cfg.review_depth = "basic"

    result = reviewed.review()

    assert result == {
        "success": True,
        "cost_usd": 1.5,
        "input_tokens": 1000,
        "output_tokens": 200,
        "cache_read_tokens": 3,
        "cache_creation_tokens": 4,
        "findings": ["ISSUE 1"],
    }
    assert (len(reviewed.prompts), len(reviewed.comments)) == (1, 1)
    assert not [cmd for cmd in reviewed.gh_calls if cmd[1] == "api"]
    assert "attack" not in _row(reviewed)


@pytest.mark.parametrize(
    ("setting", "option", "expected"),
    [
        ("basic", [], "basic"),
        ("basic", ["--depth", "attack"], "attack"),
        ("attack", [], "attack"),
        ("attack", ["--depth", "basic"], "basic"),
    ],
)
def test_depth_option(attacked, monkeypatch, capsys, setting, option, expected):
    """Also: `--json` prints nothing but the result to stdout."""
    attacked.cfg.review_depth = setting
    attacked.cfg.implement_isolation = "off"
    monkeypatch.chdir(attacked.repo)
    monkeypatch.setattr("autoloop.config.load_config", lambda: attacked.cfg)
    monkeypatch.setattr(implement_issue, "detect_active_claude_session", lambda folder: False)
    monkeypatch.setattr(implement_issue, "verify_implementation", lambda *a, **kw: (True, ""))
    attacked.answers = [said(json.dumps({"approved": True})), said(answer(finding()))]
    monkeypatch.setattr("sys.argv", ["autoloop", "review-pr", "7", "--json", *option])

    if expected == "attack":
        with pytest.raises(SystemExit):
            main()
    else:
        main()

    assert len(attacked.prompts) == (2 if expected == "attack" else 1)
    assert json.loads(capsys.readouterr().out)["success"] is (expected == "basic")


NOT_ATTACKED = "not attacked, because no risk was recognized in the change"


def test_not_risky_says_so(reviewed, monkeypatch, capsys):
    monkeypatch.setattr(attack, "find_risks", lambda *args: {})

    result = reviewed.review()

    assert (result["success"], result["attack"]) == (True, "not-needed")
    said = capsys.readouterr().err
    assert f"Attack review: {NOT_ATTACKED}. To attack it anyway, run `autoloop review-pr 7" in said
    assert "attack passed" not in said and "review: passed" not in said
    [comment] = reviewed.comments
    assert "attack" not in comment["body"].lower()


def test_build_says_that_it_did_not_attack(risky, merges, monkeypatch, capsys):
    monkeypatch.setattr(attack, "find_risks", lambda *args: {})
    _build(risky)
    assert f"Attack review: {NOT_ATTACKED}\n" in capsys.readouterr().out
    assert (risky.prompts, len(merges), _comments(risky)) == ([], 1, [])


def _type(world, monkeypatch, *options) -> int:
    """Run `autoloop review-pr 7` with *options*, and return the exit code."""
    world.cfg.implement_isolation = "off"
    monkeypatch.chdir(world.repo)
    monkeypatch.setattr("autoloop.config.load_config", lambda: world.cfg)
    monkeypatch.setattr(implement_issue, "detect_active_claude_session", lambda folder: False)
    monkeypatch.setattr(implement_issue, "verify_implementation", lambda *a, **kw: (True, ""))
    monkeypatch.setattr("sys.argv", ["autoloop", "review-pr", "7", *options])
    try:
        main()
    except SystemExit as exc:
        return exc.code
    return 0


@pytest.mark.parametrize("setting", ["basic", "attack"])
@pytest.mark.parametrize(
    ("text", "code", "shown"),
    [
        (answer(), 0, "passed"),
        (answer(finding(harm="damaged-data", met="rarely")), 1, "faults"),
        (answer(finding(harm="crash", met="rarely")), 0, "passed"),
        ("unreadable", 1, "incomplete"),
    ],
)
def test_depth_on_the_command_line_always_attacks(
    attacked, monkeypatch, capsys, setting, text, code, shown
):
    monkeypatch.setattr(attack, "find_risks", lambda *args: {})
    attacked.cfg.review_depth = setting
    attacked.answers = [said(json.dumps({"approved": True})), said(text)]

    assert _type(attacked, monkeypatch, "--depth", "attack") == code

    assert len(attacked.prompts) == 2
    assert f"Attack review: {shown}. See the comments" in capsys.readouterr().err
    assert f"result={shown} " in attacked.comments[-1]["body"].split("\n")[0]
    assert attacked.labels == ({"needs-human"} if code else set())


def test_pull_request_without_a_change_cannot_be_attacked(attacked, monkeypatch, capsys):
    attacked.edit("if is_old is not None:", "if is_old:")
    attacked.answers = [said(json.dumps({"approved": True}))]
    assert _type(attacked, monkeypatch, "--depth", "attack") == 1
    err = capsys.readouterr().err
    assert "Attack review: not attacked, because the pull request changes nothing" in err


def test_result_of_an_earlier_attack_says_so(reviewed, capsys):
    reviewed.review(answer())
    assert "passed. See the comments" in capsys.readouterr().err
    reviewed.review()
    assert "passed, by an earlier attack on the same change. See" in capsys.readouterr().err


# --- MCP server ---


@pytest.mark.parametrize("extra", ["", ', "attack": "not-needed"'])
def test_mcp_server_says_if_nothing_was_attacked(mcp_tools, tmp_path, monkeypatch, extra):
    done = SimpleNamespace(returncode=0, stdout=f'{{"success": true{extra}}}', stderr="")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: done)
    (tmp_path / "autoloop.toml").write_text('repo = "example-org/fox"\n')
    text = asyncio.run(mcp_tools["autoloop_review_pr"](pr_number=7, repo_dir=str(tmp_path)))
    assert text.startswith("Review passed for PR #7.")
    assert ("Nothing was attacked" in text) is bool(extra)


@pytest.mark.parametrize(("depth", "expected"), [("basic", 100), ("attack", 130)])
def test_mcp_server_waits_for_the_attack(mcp_tools, tmp_path, monkeypatch, depth, expected):
    timeouts = []

    def run(command, **kwargs):
        if command[0] == "autoloop":
            timeouts.append(kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout='{"success": true}', stderr="")

    monkeypatch.delenv("AUTOLOOP_TIMEOUT", raising=False)
    (tmp_path / "autoloop.toml").write_text(
        f'repo = "example-org/fox"\nimpl_timeout = 100\n'
        f'[review]\ndepth = "{depth}"\nattack_timeout = 30\n'
    )
    monkeypatch.setattr(subprocess, "run", run)
    asyncio.run(mcp_tools["autoloop_review_pr"](pr_number=7, repo_dir=str(tmp_path)))
    assert timeouts == [expected]

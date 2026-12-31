"""The test guard looks at the pull request again after each automatic fix (#722).

These tests use real git repos with a local bare remote. Only gh, the agent, the reviewer and
the fixes are fakes. A fix is pushed from another clone, so the build's repo doesn't have it.
"""

import json
import subprocess

import pytest

from autoloop import attack, implement_issue
from autoloop.config import SystemicError
from tests.test_attack import _check, answer, finding, said
from tests.test_attack_in_commands import _comments, _decision, risky
from tests.test_failed_builds import BRANCH, ISSUE, _git
from tests.test_failed_builds import world as builds

__all__ = ["builds", "risky"]

TESTS = "tests/test_fox.py"
GOOD = (
    "def test_jump(fox):\n    assert fox.jump() == 3\n\ndef test_nap(fox):\n    assert fox.nap()\n"
)
NO_JUMP = GOOD[GOOD.index("def test_nap") :]
NO_NAP = GOOD[: GOOD.index("def test_nap")]
OPTIONS = "[pytest]\naddopts = --deselect tests/test_fox.py::test_nap\n"


def _start(world, monkeypatch) -> None:
    """Turn on the guard, and give `main` a test file."""
    (world.repo / "tests").mkdir()
    (world.repo / TESTS).write_text(GOOD)
    _git(world.repo, "add", "tests")
    _git(world.repo, "commit", "-q", "-m", "test: add the fox")
    _git(world.repo, "push", "-q", "origin", "main")
    world.cfg.test_integrity_guard = True
    world.cfg.test_pattern = "tests/test_*.py"
    world.cfg.protected_paths = ["autoloop.toml"]
    world.merges = []
    monkeypatch.setattr(implement_issue, "verify_implementation", lambda *a, **kw: (True, ""))
    monkeypatch.setattr(implement_issue, "mutation_gate", lambda *a, **kw: None)


def _push(world, files: dict[str, str | None]) -> str:
    """Push a commit with *files* to the pull request, from another clone. Return the commit."""
    folder = world.repo.parent / "other"
    if not folder.exists():
        _git(world.repo.parent, "clone", "-q", str(world.origin), str(folder))
        _git(folder, "checkout", "-q", BRANCH)
    _git(folder, "pull", "-q", "--ff-only", "origin", BRANCH)
    for name, text in files.items():
        (folder / name).parent.mkdir(exist_ok=True)
        (folder / name).write_text(text)
    _git(folder, "add", "-A")
    _git(folder, "commit", "-q", "-m", "fix: address review findings")
    _git(folder, "push", "-q", "origin", BRANCH)
    return _git(folder, "rev-parse", "HEAD")


def _labels(world) -> list[list[str]]:
    return [c[1:4] for c in world.gh_calls if c[-2:] == ["--add-label", "needs-human"]]


@pytest.fixture()
def rounds(builds, monkeypatch):
    """A `world` whose build fails its review. `fixes` has the files of each fix.

    The review passes after the last fix, if `passes` is True.
    """
    world, gh = builds, builds.gh
    _start(world, monkeypatch)
    world.approved, world.fixes, world.passes = False, [], True
    world.after_review = lambda: None
    world.has_head = True

    def answer_gh(cmd):
        done = gh(cmd)
        if cmd[1:3] == ["pr", "view"] and cmd[-1] == "headRefOid" and world.has_head:
            head = _git(world.origin, "rev-parse", f"refs/heads/{BRANCH}")
            done.stdout = json.dumps({"headRefOid": head})
        return done

    def run_autoloop(command, *args, repo_dir):
        code = 0
        if command == "review-pr":
            code = 0 if world.passes and not world.fixes else 1
            world.after_review()
        else:
            fix = world.fixes.pop(0)
            if isinstance(fix, Exception):
                raise fix
            _push(world, fix)
        return subprocess.CompletedProcess(command, code, "", "")

    def merge(*args, reviewed_sha, **kwargs):
        world.merges.append(reviewed_sha)
        return "merged-in-test", {}

    world.gh = answer_gh
    monkeypatch.setattr(implement_issue, "_run_autoloop", run_autoloop)
    monkeypatch.setattr(implement_issue, "try_auto_merge", merge)
    return world


def _build(world, *fixes) -> list[str]:
    """Build with these fixes, and return the comments of the test guard."""
    world.fixes = list(fixes)
    implement_issue.implement_single_issue(ISSUE, ctx=world.ctx, auto_fix=True)
    return [c for c in _comments(world) if "Test guard" in c or "Protected paths" in c]


BOTH = [["issue", "edit", "42"], ["pr", "edit", "7"]]


@pytest.mark.parametrize("auto_merge", [True, False])
@pytest.mark.parametrize(
    ("files", "text"),
    [({TESTS: NO_JUMP}, "`test_jump`"), ({"pytest.ini": OPTIONS}, "`pytest.ini`")],
)
def test_fix_that_weakens_the_tests_needs_a_person(rounds, auto_merge, files, text):
    rounds.cfg.auto_merge = auto_merge

    (comment,) = _build(rounds, files)

    assert "needs a person" in comment and "new after an automatic fix" in comment
    assert text in comment
    assert (_labels(rounds), _decision(rounds)) == (BOTH, "skipped-integrity")
    assert rounds.merges == []


def test_harmless_fix_can_be_merged(rounds):
    assert _build(rounds, {"fox.py": "JUMP = 3\n"}, {TESTS: GOOD + "    assert fox\n"}) == []
    head = _git(rounds.origin, "rev-parse", BRANCH)
    assert (rounds.merges, _labels(rounds), _decision(rounds)) == ([head], [], "merged-in-test")


def test_guard_looks_at_the_commit_that_was_reviewed(rounds):
    """A person's commit that came after the review isn't merged, and isn't the fix."""
    reviewed = []

    def push_later():
        if not rounds.fixes:
            reviewed.append(_git(rounds.origin, "rev-parse", BRANCH))
            _push(rounds, {TESTS: NO_JUMP})

    rounds.after_review = push_later
    assert _build(rounds, {"fox.py": "JUMP = 3\n"}) == []
    assert rounds.merges == reviewed


def test_weaker_test_that_a_person_repaired_later_is_still_flagged(rounds):
    rounds.after_review = lambda: rounds.fixes or _push(rounds, {TESTS: GOOD, "fox.py": "1\n"})
    (comment,) = _build(rounds, {TESTS: NO_JUMP})
    assert "`test_jump`" in comment


def _update_branch(world, main: dict[str, str], pr: dict[str, str]) -> None:
    """Push *main* to the default branch, and merge that into the PR, with *pr* on top."""
    folder = world.repo.parent / "colleague"
    _git(world.repo.parent, "clone", "-q", str(world.origin), str(folder))
    for name, text in main.items():
        (folder / name).write_text(text)
    _git(folder, "add", "-A")
    _git(folder, "commit", "-q", "-m", "feat: main moves on")
    _git(folder, "push", "-q", "origin", "HEAD:main")
    _git(folder, "checkout", "-q", BRANCH)
    _git(folder, "merge", "-q", "--no-commit", "--no-ff", "origin/main")
    for name, text in pr.items():
        (folder / name).write_text(text)
    _git(folder, "add", "-A")
    _git(folder, "commit", "-q", "-m", "chore: merge main")
    _git(folder, "push", "-q", "origin", BRANCH)


@pytest.mark.parametrize("is_dropped", [False, True])
def test_newer_main_that_was_merged_during_a_fix(rounds, is_dropped):
    """The edits of main aren't the PR's. A test of main that the merge drops is."""
    if is_dropped:
        main, pr = {TESTS: GOOD + "\ndef test_run(fox):\n    assert fox.run()\n"}, {TESTS: GOOD}
    else:
        main, pr = {TESTS: NO_JUMP, "autoloop.toml": "x = 1\n"}, {}
    updates = [(main, pr)]
    rounds.after_review = lambda: updates and _update_branch(rounds, *updates.pop())

    comments = _build(rounds, {"fox.py": "JUMP = 3\n"})

    if is_dropped:
        assert "`test_run`" in comments[0]
        assert (_labels(rounds), _decision(rounds)) == (BOTH, "skipped-integrity")
    else:
        assert (comments, _labels(rounds), len(rounds.merges)) == ([], [], 1)


def test_failed_fetch_is_a_violation(rounds, monkeypatch):
    real_run = implement_issue.run_command

    def run(cmd, **kwargs):
        if cmd[:2] == ["git", "fetch"]:
            return subprocess.CompletedProcess(cmd, 128, b"", b"")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(implement_issue, "run_command", run)
    head = lambda *args: (True, _git(rounds.repo, "rev-parse", BRANCH))  # noqa: E731
    monkeypatch.setattr(implement_issue, "run_auto_fix_loop", head)
    (comment,) = _build(rounds)
    assert "git can't fetch the newest commits" in comment
    assert (_labels(rounds), _decision(rounds)) == (BOTH, "skipped-integrity")


def _agent_deletes(world, monkeypatch, text):
    def agent(issue, previous_errors=None, *, repo_dir=None):
        (repo_dir / TESTS).write_text(text)
        _git(repo_dir, "commit", "-q", "-am", "fix: greet the fox")
        return world.claude()

    monkeypatch.setattr(implement_issue, "implement", agent)


def test_same_findings_are_commented_once(rounds, monkeypatch):
    _agent_deletes(rounds, monkeypatch, NO_JUMP)
    (comment,) = _build(rounds, {"fox.py": "JUMP = 3\n"})
    assert "`test_jump`" in comment and "automatic fix" not in comment
    assert (_labels(rounds), _decision(rounds)) == (BOTH, "skipped-integrity")


def test_second_comment_has_only_what_is_new(rounds, monkeypatch):
    _agent_deletes(rounds, monkeypatch, NO_JUMP)
    first, second = _build(rounds, {TESTS: NO_JUMP.replace("    assert fox.nap()", "    pass")})
    assert "`test_jump`" in first and "`test_nap`" not in first
    assert "`test_nap`" in second and "`test_jump`" not in second


def test_second_equal_finding_in_a_file_is_new(rounds, monkeypatch):
    """The finding from the diff names no test, so both say the same."""
    added = "\ndef test_{}(fox):\n    pytest.mark.skip\n"
    _agent_deletes(rounds, monkeypatch, GOOD + added.format("a"))
    fixed = GOOD + added.format("a") + added.format("b")
    first, second = _build(rounds, {TESTS: fixed})
    assert first.count("pytest.mark.skip") == second.count("pytest.mark.skip") == 1


def test_repaired_test_still_needs_a_person(rounds, monkeypatch):
    _agent_deletes(rounds, monkeypatch, NO_JUMP)
    assert len(_build(rounds, {TESTS: GOOD, "fox.py": "JUMP = 3\n"})) == 1
    assert not [c for c in rounds.gh_calls if "--remove-label" in c and "needs-human" in c]
    assert (rounds.merges, _decision(rounds)) == ([], "skipped-integrity")


def test_changed_test_after_a_fix_is_listed(rounds):
    (comment,) = _build(rounds, {TESTS: GOOD.replace("test_nap", "test_sleep")})
    assert "blocks nothing" in comment
    assert (_labels(rounds), _decision(rounds)) == ([], "merged-in-test")


@pytest.mark.parametrize("auto_merge", [True, False])
def test_protected_file_in_a_fix(rounds, auto_merge):
    rounds.cfg.auto_merge = auto_merge
    (comment,) = _build(rounds, {"autoloop.toml": "x = 1\n"}, {"fox.py": "JUMP = 3\n"})
    assert "**Protected paths changed:**" in comment and "`autoloop.toml`" in comment
    assert (_labels(rounds), _decision(rounds)) == (BOTH[:1], "skipped-protected")
    assert rounds.merges == []


def test_protected_file_from_the_build_is_commented_once(rounds, monkeypatch):
    rounds.cfg.protected_paths = ["build1-0.txt", "autoloop.toml"]
    first, second = _build(rounds, {"autoloop.toml": "x = 1\n"})
    assert "`build1-0.txt`" in first
    assert "`autoloop.toml`" in second and "`build1-0.txt`" not in second


def test_unknown_commit_is_a_violation(rounds, monkeypatch):
    monkeypatch.setattr(implement_issue, "run_auto_fix_loop", lambda *args: (True, None))
    (comment,) = _build(rounds)
    assert "the commit after the automatic fix is unknown" in comment
    assert (_labels(rounds), _decision(rounds)) == (BOTH, "skipped-integrity")


def test_commit_that_can_not_be_fetched_is_a_violation(rounds, monkeypatch):
    monkeypatch.setattr(implement_issue, "run_auto_fix_loop", lambda *args: (True, "1" * 40))
    (comment,) = _build(rounds)
    assert "git can't compare the branch with its base" in comment
    assert (_labels(rounds), _decision(rounds)) == (BOTH, "skipped-integrity")


def test_weaker_test_is_shown_if_the_last_review_failed_too(rounds):
    rounds.passes = False
    rounds.cfg.max_pr_review_rounds = 1
    (comment,) = _build(rounds, {TESTS: NO_JUMP})
    assert "`test_jump`" in comment
    assert (rounds.merges, _decision(rounds)) == ([], "skipped-integrity")


def test_weaker_test_is_shown_if_the_next_call_failed(rounds):
    with pytest.raises(implement_issue.ReviewUnfinishedError):
        _build(rounds, {TESTS: NO_JUMP}, SystemicError("usage limit"))
    assert "`test_jump`" in "".join(_comments(rounds))
    assert (_labels(rounds), _decision(rounds)) == (BOTH, "skipped-integrity")


@pytest.mark.parametrize("off", [{"test_integrity_guard": False}, {"test_pattern": ""}])
def test_nothing_is_checked_without_the_guard(rounds, off):
    for key, value in off.items():
        setattr(rounds.cfg, key, value)
    assert _build(rounds, {TESTS: NO_JUMP, "autoloop.toml": "x = 1\n"}) == []
    assert (len(rounds.merges), _labels(rounds)) == (1, [])


# --- the fix after an attack ---


@pytest.fixture()
def attacked(risky, monkeypatch):
    """A `world` whose attack finds a fault. `fixed` has the files of the fix."""
    _start(risky, monkeypatch)
    risky.fixed = {"store.py": "import shutil\nshutil.rmtree('older')\n"}
    monkeypatch.setattr(implement_issue, "_run_fix_pr", lambda *args: _push(risky, risky.fixed))
    return risky


def _attack(world, *answers) -> list[str]:
    world.answers = [said(text) for text in answers]
    implement_issue.implement_single_issue(ISSUE, ctx=world.ctx, auto_fix=True)
    return [c for c in _comments(world) if "Test guard" in c or "Protected paths" in c]


@pytest.mark.parametrize("is_fixed", [True, False])
def test_fix_after_an_attack_that_weakens_a_test(attacked, is_fixed):
    attacked.fixed[TESTS] = NO_NAP
    (comment,) = _attack(attacked, answer(finding()), _check(not is_fixed))
    assert "`test_nap`" in comment and "new after an automatic fix" in comment
    assert _decision(attacked) == "skipped-integrity"
    # The attack takes its own label off if the fault is gone. The guard's comes after that.
    assert attacked.labels == {"needs-human"}
    assert ["issue", "edit", "42"] in _labels(attacked)


def test_protected_file_in_the_fix_after_an_attack(attacked):
    attacked.fixed["autoloop.toml"] = "x = 1\n"
    (comment,) = _attack(attacked, answer(finding()), _check(False))
    assert "`autoloop.toml`" in comment
    assert _decision(attacked) == "skipped-protected"


def test_harmless_fix_after_an_attack(attacked):
    assert _attack(attacked, answer(finding()), _check(False)) == []
    assert (attacked.labels, _decision(attacked)) == (set(), "skipped-attack")


def test_fix_after_an_attack_without_a_check(attacked, monkeypatch):
    """GitHub can't be read any more after the fix."""
    attacked.fixed[TESTS] = NO_NAP
    read, gh = attack._read_pr, attacked.gh

    def read_once(*args):
        monkeypatch.setattr(attack, "_read_pr", fail)
        return read(*args)

    def fail(*args):
        raise SystemicError("PR #7 couldn't be read from GitHub.")

    def answer_gh(cmd):
        done = gh(cmd)
        if cmd[1:3] == ["pr", "view"] and cmd[-1] == "headRefOid":
            head = _git(attacked.origin, "rev-parse", f"refs/heads/{BRANCH}")
            done.stdout = json.dumps({"headRefOid": head})
        return done

    attacked.gh = answer_gh
    monkeypatch.setattr(attack, "_read_pr", read_once)
    with pytest.raises(implement_issue.ReviewUnfinishedError):
        _attack(attacked, answer(finding()))
    assert "`test_nap`" in "".join(_comments(attacked))
    assert (attacked.labels, _decision(attacked)) == ({"needs-human"}, "skipped-integrity")

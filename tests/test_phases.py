"""Builds log the time of each phase, and go on after a flaky test (#758)."""

import json
import re
import subprocess
from types import SimpleNamespace

import pytest

from autoloop import implement_issue, phases
from autoloop.eval import load_run_history
from autoloop.mutation import MutationResult
from tests.test_default_branch_check import CHECK, FAIL, real_builds
from tests.test_failed_builds import _git, _low_kill_rate, world

__all__ = ["real_builds", "world"]


def _pr_body(world) -> str:
    [body] = [c[c.index("--body") + 1] for c in world.gh_calls if c[:3] == ["gh", "pr", "create"]]
    return body


@pytest.fixture()
def timed(world, monkeypatch):
    """A `world` in which each phase takes a fixed time, and every `gh` call one second."""
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(phases, "time", SimpleNamespace(monotonic=lambda: clock.now))

    def takes(seconds, function):
        def slow(*args, **kwargs):
            clock.now += seconds
            return function(*args, **kwargs)

        return slow

    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        clock.now += {"gh": 1, "git": 7 if cmd[1] == "push" else 0}.get(cmd[0], 0)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    for name, seconds in (
        ("implement", 100),
        ("verify_implementation", 30),
        ("mutation_gate", 40),
        ("review_implementation", 20),
    ):
        monkeypatch.setattr(implement_issue, name, takes(seconds, getattr(implement_issue, name)))
    world.cfg.max_retries = 2
    world.takes = takes
    return world


def _logged(world) -> dict:
    [row] = load_run_history(world.ctx)
    assert sum(row["phases"].values()) == row["duration_seconds"]
    return row["phases"]


def test_build_with_two_attempts(timed, monkeypatch, capsys):
    reviews = iter([False, True])
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        timed.takes(20, lambda *a, **kw: (next(reviews), "not good", timed.claude())),
    )

    assert timed.build() is True

    logged = _logged(timed)
    other = logged.pop("other")
    assert logged == {"agent": 200, "tests": 60, "mutation_check": 80, "review": 40, "push": 7}
    assert 0 < other < 20
    text = "agent 200s, tests 60s, mutation check 80s, review 40s, push 7s, other "
    assert f"  Duration: {387 + other}s ({text}{other}s)\n" in capsys.readouterr().out
    stats = re.search(rf"- Duration: (\d+)s\n- Phases: {text}(\d+)s\n", _pr_body(timed))
    assert int(stats[1]) == 387 + int(stats[2])


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("tests", {"agent": 200, "tests": 60, "mutation_check": 0, "review": 0, "push": 0}),
        ("kill-rate", {"agent": 200, "tests": 60, "mutation_check": 80, "review": 0, "push": 0}),
        ("push", {"agent": 100, "tests": 30, "mutation_check": 40, "review": 20, "push": 7}),
    ],
)
def test_failed_build(timed, monkeypatch, capsys, failure, expected):
    if failure == "tests":
        timed.cfg.verify_cmd = "false"
    elif failure == "kill-rate":
        monkeypatch.setattr(implement_issue, "mutation_gate", timed.takes(40, _low_kill_rate))
    else:
        _git(timed.repo, "remote", "set-url", "--push", "origin", str(timed.repo / "gone"))

    if failure == "push":
        with pytest.raises(implement_issue.SystemicError):
            timed.build()
    else:
        assert timed.build() is False

    logged = _logged(timed)
    assert logged.pop("other") > 0
    assert logged == expected
    assert f"({phases.describe_phases(expected)}, other " in capsys.readouterr().out


def _build_with_check(builds, monkeypatch, behavior: str) -> None:
    """Build with an agent whose tests do *behavior* under the mutation settings."""

    def agent(issue, previous_errors=None, *, repo_dir=None):
        (repo_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        check = CHECK.replace("BEHAVIOR", behavior)
        (repo_dir / "tests" / "check.py").write_text(
            f"{check}sys.path.insert(0, '.')\nimport calc\nassert calc.add(1, 2) == 3\n"
        )
        _git(repo_dir, "add", "calc.py", "tests")
        _git(repo_dir, "commit", "-q", "--allow-empty", "-m", "feat: add")
        return builds.world.claude()

    builds.push("pass")
    monkeypatch.setattr(implement_issue, "implement", agent)
    builds.run_batch()


@pytest.mark.parametrize("attempts", [1, 2])
def test_pull_request_names_a_flaky_test(real_builds, monkeypatch, capsys, attempts):
    """Also if a later attempt, in which the test passed, made the pull request."""
    real_builds.cfg.max_retries = attempts
    reviews = iter([False] * (attempts - 1) + [True])
    monkeypatch.setattr(
        implement_issue,
        "review_implementation",
        lambda *a, **kw: (next(reviews), "not good", real_builds.world.claude()),
    )

    # Run 1 is the check of the default branch.
    _build_with_check(real_builds, monkeypatch, f"if run == 2: {FAIL}")

    body = _pr_body(real_builds.world)
    assert "## Probably Flaky Tests" in body
    assert "```\ntests/check.py::test_fox\n```" in body
    out = capsys.readouterr().out
    assert "They are probably flaky:\ntests/check.py::test_fox\n" in out
    assert json.loads((real_builds.ctx.data_dir / "run_history.jsonl").read_text())["success"]


def test_pull_request_names_a_flaky_test_of_an_attempt_with_a_low_kill_rate(world, monkeypatch):
    world.cfg.max_retries = 2
    low = MutationResult(0, 1, 0.0, False, flaky_tests=["tests/check.py::test_fox"])
    outcomes = iter([implement_issue.MutationGateError(implement_issue.MutationReport(low), 50)])

    def gate(*args):
        if error := next(outcomes, None):
            raise error

    monkeypatch.setattr(implement_issue, "mutation_gate", gate)

    assert world.build() is True

    assert world.builds == 2
    assert "```\ntests/check.py::test_fox\n```" in _pr_body(world)


def test_test_that_always_fails_runs_twice(real_builds, monkeypatch):
    _build_with_check(real_builds, monkeypatch, f"if run > 1: {FAIL}")

    assert len(real_builds.runs) == 3  # the first is the check of the default branch
    [comment] = [c[-1] for c in real_builds.changes() if "Attempt 1 failed" in c[-1]]
    assert "Reason: the unmutated tests fail\n" in comment
    assert not [c for c in real_builds.changes() if c[:3] == ["gh", "pr", "create"]]

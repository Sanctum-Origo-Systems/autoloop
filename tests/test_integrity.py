"""Tests for the comparison behind the test-integrity guard (#681)."""

import re
import subprocess

import pytest

from autoloop import implement_issue
from autoloop.config import AutoLoopConfig
from autoloop.implement_issue import check_test_integrity
from autoloop.integrity import (
    Finding,
    IntegrityReport,
    build_integrity_comment,
    compare_test_files,
)

BASE = """\
@pytest.mark.parametrize("name", NAMES)
def test_unknown_names(fox, name):
    reply = fox.call(name)
    assert reply.code == 404

def test_refusal(fox):
    fox.jump("Über-dog — lazy")
    meta = {"reason": "too_high"}
    assert fox.audit() == meta

def test_exits_0(run):
    assert run.status() == Status("exited", 0)
    assert run.code == 0
    assert run.limit is None
"""
EXITS = BASE[BASE.index("def test_exits_0") :]


def _edit(source: str, *edits: tuple[str, str]) -> str:
    for old, new in edits:
        assert source.count(old) >= 1, f"{old!r} isn't in the source"
        source = source.replace(old, new, 1)
    return source


def _compare(old: str, new: str) -> IntegrityReport:
    return compare_test_files(old, new, "tests/test_fox.py")


def _flagged(old: str, new: str, name: str = "") -> str:
    """Assert that the edit is a violation, about *name* if given, and return the reasons."""
    report = _compare(old, new)
    found = [v for v in report.violations if not name or v.name == name]
    assert found, f"not flagged: {report}"
    return "; ".join(v.reason for v in found)


def _allowed(old: str, new: str) -> list[Finding]:
    report = _compare(old, new)
    assert report.violations == []
    return report.changes


# --- edits that keep every check ---


def test_identical_files_give_an_empty_report():
    assert _compare(BASE, BASE) == IntegrityReport()


def test_rename_is_one_change_that_names_both():
    (change,) = _allowed(BASE, _edit(BASE, ("test_refusal", "test_refusal_has_height")))
    assert change.name == "test_refusal"
    assert "renamed to `test_refusal_has_height`" in change.reason


def test_rename_with_a_gained_expected_key_is_one_change():
    edits = [("test_refusal", "test_refusal_has_height"), ('high"}', 'high", "height": 9}')]
    (change,) = _allowed(BASE, _edit(BASE, *edits))
    assert "an expected value gained keys" in change.reason


def test_rename_with_an_added_assertion_is_one_change():
    edits = [
        ("test_exits_0", "test_exits"),
        ("    assert run.code", "    assert run\n    assert run.code"),
    ]
    (change,) = _allowed(BASE, _edit(BASE, *edits))
    assert "checks added" in change.reason


def test_dropping_the_whole_parametrize_mark_is_one_change():
    edits = [(BASE[:40], ""), ("fox, name", "fox"), ("call(name)", 'call("nap")')]
    (change,) = _allowed(BASE, _edit(BASE, *edits))
    assert change.name == "test_unknown_names"
    assert "parameters changed" in change.reason
    assert "every check kept" in change.reason


@pytest.mark.parametrize(
    "edit",
    [
        ("test_refusal(fox)", "test_refusal(fox, tmp_path)"),
        ("def test_refusal", "@pytest.mark.slow\ndef test_refusal"),
        ('"Über-dog — lazy"', '"Über-cat — quick"'),
        ('high"}', 'high", "height": 9}'),
    ],
    ids=["parameter", "decorator", "input", "expected-key"],
)
def test_same_name_with_every_check_kept_is_one_change(edit):
    (change,) = _allowed(BASE, _edit(BASE, edit))
    assert change.name == "test_refusal"


def test_added_assertions_and_tests_are_not_reported():
    added = BASE + "    assert run.log\n\ndef test_new():\n    assert True\n"
    assert _compare(BASE, added) == IntegrityReport()


def test_added_docstring_message_and_comment_are_not_reported():
    edits = [
        ("def test_refusal(fox):\n", 'def test_refusal(fox):\n    """Say no."""\n'),
        ("run.code == 0", 'run.code == 0, "Über"  # why'),
    ]
    assert _compare(BASE, _edit(BASE, *edits)) == IntegrityReport()


def test_gained_parametrize_cases_and_columns_are_allowed():
    old = '@pytest.mark.parametrize("a", [1, 2])\ndef test_a(a):\n    assert f(a)\n'
    new = (
        '@pytest.mark.parametrize("a, b", [(1, 0), pytest.param(2, 0, id="x"), (3, 0)])\n'
        "def test_a(a, b):\n    g(b)\n    assert f(a)\n"
    )
    (change,) = _allowed(old, new)
    assert change.name == "test_a"


def test_changed_fixture_is_listed():
    old = "@pytest.fixture\ndef fox():\n    return Fox(1)\n\n" + BASE
    (change,) = _allowed(old, _edit(old, ("Fox(1)", "Fox(2)")))
    assert change.name == "fox"


# --- the decision on #681: an expected literal that became a name stays blocked ---


@pytest.mark.parametrize(
    "edit",
    [
        ("code == 0", "code == run.want.code"),
        ("code == 0", "code == EXPECTED"),
        ('", 0)', '", run.want.code)'),
        ("is None", "== run.want.limit"),
        ("code == 0", "code == int('0')"),
        ("code == 0", "code == ANY"),
        ("code == 0", "code == mock.ANY"),
        ("code == 0", "code == run.code"),
    ],
)
@pytest.mark.parametrize("rename", [False, True])
def test_expected_literal_that_became_an_expression_is_flagged(edit, rename):
    edits = [edit, ("test_exits_0", "test_exits")] if rename else [edit]
    _flagged(BASE, _edit(BASE, *edits), "test_exits_0")


def test_expected_variable_that_became_an_expression_is_flagged():
    _flagged(BASE, _edit(BASE, ('{"reason": "too_high"}', "fox.audit()")), "test_refusal")
    _flagged(BASE, _edit(BASE, ('"too_high"', "fox.reason")), "test_refusal")


# --- plainly weaker tests ---


def test_deleted_test_is_flagged():
    reason = _flagged(BASE, _edit(BASE, (EXITS, "")), "test_exits_0")
    assert "deleted" in reason


@pytest.mark.parametrize(
    "edit",
    [
        ("    assert run.code == 0\n", ""),
        ("code == 0", "code is not None"),
        ("code == 0", "code == 1"),
        ("code == 0", "code != 1"),
        ("code == 0", "code >= 0"),
        ("run.code == 0", "run.status_code == 0"),
        ("assert run.code == 0", "assert (run.code == 0, 'always true')"),
        ("run.code == 0", "run.code == 0 or True"),
    ],
)
@pytest.mark.parametrize("rename", [False, True])
def test_dropped_or_weakened_assertion_is_flagged(edit, rename):
    edits = [edit, ("test_exits_0", "test_exits")] if rename else [edit]
    _flagged(BASE, _edit(BASE, *edits), "test_exits_0")


def test_changed_assertion_shows_the_old_and_the_new_one():
    (violation,) = _compare(BASE, _edit(BASE, ("code == 0", "code == 1"))).violations
    assert "`assert run.code == 1`" in violation.reason
    assert violation.code == "assert run.code == 0"


def test_deleted_test_next_to_a_new_different_one_is_flagged():
    _flagged(BASE, _edit(BASE, (EXITS, "def test_new(run):\n    assert run\n")), "test_exits_0")


def test_deleted_async_test_without_assertions_is_flagged():
    old = BASE + "\nasync def test_sleeps(fox):\n    await fox.nap()\n"
    _flagged(old, BASE, "test_sleeps")


def test_two_equal_tests_that_became_one_are_flagged():
    old = "def test_a(x):\n    assert x\n\ndef test_b(x):\n    assert x\n"
    report = _compare(old, "def test_c(x):\n    assert x\n")
    assert {v.name for v in report.violations} == {"test_a", "test_b"}


def test_one_test_with_two_possible_new_names_is_flagged():
    new = "def test_b(x):\n    assert x\n\ndef test_c(x):\n    assert x\n"
    report = _compare("def test_a(x):\n    assert x\n", new)
    assert [v.name for v in report.violations] == ["test_a"]
    assert report.changes == []


@pytest.mark.parametrize(
    "edit",
    [
        ("(run):", "(run, tmp_path):"),
        ("def test_exits(", "@pytest.mark.slow\ndef test_exits("),
        ("    assert run.status()", "    run.reset()\n    assert run.status()"),
    ],
    ids=["parameters", "decorators", "body"],
)
def test_rename_with_any_other_edit_is_flagged(edit):
    new = _edit(BASE, ("test_exits_0", "test_exits"), edit)
    _flagged(BASE, new, "test_exits_0")


@pytest.mark.parametrize(
    "value",
    [
        '{"reason": "too_low"}',
        '{"height": 9}',
        "{}",
        '{"reason": "too_high", "reason": "too_low"}',
        '{"reason": "too_high", **fox.audit()}',
        '{"reason": "too_high", KEY: "too_low"}',
    ],
)
def test_expected_dict_that_lost_or_can_override_a_value_is_flagged(value):
    new = _edit(BASE, ('{"reason": "too_high"}', value))
    _flagged(BASE, new, "test_refusal")
    _flagged(
        BASE.replace("== meta", '== {"reason": "too_high"}'), _edit(new, ("== meta", f"== {value}"))
    )


def test_expected_dict_that_is_also_an_input_must_not_gain_keys():
    old = _edit(BASE, ("    assert fox.audit()", "    fox.note(meta)\n    assert fox.audit()"))
    _flagged(old, _edit(old, ('high"}', 'high", "height": 9}')), "test_refusal")


# --- checks that read the same but no longer do the same ---

CHECK = "    assert run.code == 0\n"


@pytest.mark.parametrize(
    "new",
    [
        "    if run.ok:\n        assert run.code == 0\n",
        "    if False:\n        assert run.code == 0\n",
        "    for _ in []:\n        assert run.code == 0\n",
        "    while run.busy:\n        assert run.code == 0\n",
        "    def later():\n        assert run.code == 0\n",
        "    class Later:\n        assert run.code == 0\n",
        "    try:\n        assert run.code == 0\n    except AssertionError:\n        pass\n",
        "    try:\n        pass\n    finally:\n        assert run.code == 0\n",
        "    with suppress(AssertionError):\n        assert run.code == 0\n",
        "    with pytest.raises(AssertionError):\n        assert run.code == 0\n",
        "    with quiet():\n        assert run.code == 0\n",
        "    match run:\n        case None:\n            assert run.code == 0\n",
        "    lambda: run.code == 0\n",
        "    return\n    assert run.code == 0\n",
        "    if run.ok:\n        return\n    assert run.code == 0\n",
        "    raise SystemExit\n    assert run.code == 0\n",
        "    pytest.skip('later')\n    assert run.code == 0\n",
        "    pytest.xfail('later')\n    assert run.code == 0\n",
        "    sys.exit(0)\n    assert run.code == 0\n",
        "    pytest.importorskip('fox')\n    assert run.code == 0\n",
        "    yield\n    assert run.code == 0\n",
        "    if sys.exit(0):\n        pass\n    assert run.code == 0\n",
        "    with nap(sys.exit(0)):\n        pass\n    assert run.code == 0\n",
        "    x = pytest.importorskip('fox')\n    assert run.code == 0\n",
        "    run.code = 0\n    assert run.code == 0\n",
        "    run = Mock(code=0)\n    assert run.code == 0\n",
        "    run.update(code=0)\n    assert run.code == 0\n",
        "    setattr(run, 'code', 0)\n    assert run.code == 0\n",
        "    for run in FAKES:\n        pass\n    assert run.code == 0\n",
        "    with fake() as run:\n        pass\n    assert run.code == 0\n",
        "    (run := FAKE)\n    assert run.code == 0\n",
        "    import fakes as run\n    assert run.code == 0\n",
    ],
)
def test_check_that_may_not_run_or_not_mean_the_same_is_flagged(new):
    _flagged(BASE, _edit(BASE, (CHECK, new)), "test_exits_0")
    _flagged(BASE, _edit(BASE, (CHECK, new), ("test_exits_0", "test_exits")), "test_exits_0")


def test_loop_that_now_stops_early_is_flagged():
    old = "def test_a(xs):\n    for x in xs:\n        assert x\n"
    _flagged(old, old + "        break\n")


def test_loop_over_fewer_values_is_flagged():
    old = "def test_a():\n    for x in [1, 2]:\n        assert f(x)\n"
    _flagged(old, _edit(old, ("[1, 2]", "[1]")))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("out = run(1)", "out = 5"),
        ("out = run(1)", "out = fake(1)"),
        ("out = run(1)", "out = run(1) or 5"),
        ("raw = run(1)\n    out = parse(raw)", "raw = '5'\n    out = parse(raw)"),
        ("out = parse(run(1))", "out = parse('5')"),
    ],
)
def test_checked_value_from_another_source_is_flagged(old, new):
    source = f"def test_a():\n    {old}\n    assert out == 5\n"
    _flagged(source, _edit(source, (old, new)))


def test_expected_variable_with_another_value_is_flagged():
    source = "def test_a():\n    want = 5\n    assert run(1) == want\n"
    _flagged(source, _edit(source, ("want = 5", "want = 6")))


def test_check_moved_before_the_code_it_checks_is_flagged():
    old = "def test_a(log):\n    main()\n    assert log.errors == 0\n"
    _flagged(old, "def test_a(log):\n    assert log.errors == 0\n    main()\n")


def test_call_that_is_gone_is_flagged():
    old = "def test_a(log):\n    main()\n    assert log.errors == 0\n"
    assert "no longer calls" in _flagged(old, _edit(old, ("    main()\n", "")))


def test_checks_in_another_order_are_flagged():
    old = "def test_a(x):\n    assert x.a\n    x.go()\n    assert x.b\n"
    _flagged(old, "def test_a(x):\n    assert x.b\n    x.go()\n    assert x.a\n")


SUBJECT = """\
from fox import run

@pytest.fixture
def fox():
    return Fox(1)

def test_a(fox, monkeypatch):
    fox.jump("x")
    out = run(fox, "x")
    assert out.code == 0
"""


@pytest.mark.parametrize(
    "edit",
    [
        ("    out =", '    monkeypatch.setattr("fox.run", lambda *a: GOOD)\n    out ='),
        ("    out =", '    monkeypatch.setattr(fox_module, "run", lambda *a: GOOD)\n    out ='),
        ("def test_a", '@mock.patch("fox.run")\ndef test_a'),
        ("    out =", "    run = lambda *a: GOOD\n    out ="),
        ("from fox import run", "from fox import run\n\nrun = fake"),
        ("from fox import run", "from fakes import run"),
        ("return Fox(1)", "return FakeFox()"),
        ("    out =", '    exec("pytest.skip()")\n    out ='),
        ("    out =", '    getattr(pytest, "sk" + "ip")()\n    out ='),
        ('    fox.jump("x")\n', '    with suppress(Exception):\n        fox.jump("x")\n'),
        ("== 0\n", "== 0\n    out = GOOD\n"),
    ],
    ids=[
        "setattr-path",
        "setattr-object",
        "patch",
        "local-name",
        "module-name",
        "import",
        "fixture",
        "exec",
        "getattr",
        "suppress",
        "later-binding",
    ],
)
def test_swapping_what_is_checked_or_hiding_errors_is_flagged(edit):
    _flagged(SUBJECT, _edit(SUBJECT, edit))


# --- raises blocks, assert methods and helpers ---


@pytest.mark.parametrize(
    "new",
    [
        "    jump(-1)\n",
        "    with pytest.raises(Exception):\n        jump(-1)\n",
        "    with pytest.raises(ValueError):\n        raise ValueError\n",
        "    with pytest.raises(ValueError):\n        raise ValueError\n        jump(-1)\n",
        "    with pytest.raises(ValueError):\n        int('x')\n",
        "    with suppress(ValueError):\n        jump(-1)\n",
    ],
)
def test_weaker_raises_block_is_flagged(new):
    old = "def test_a():\n    with pytest.raises(ValueError):\n        jump(-1)\n"
    _flagged(old, "def test_a():\n" + new)


@pytest.mark.parametrize(
    "check", ["mock.assert_called_once_with(1)", "self.assertEqual(x, 1)", "assert_fox(x)"]
)
def test_removed_or_changed_assert_call_is_flagged(check):
    old = f"def test_a(self, mock, x):\n    go(x)\n    {check}\n"
    _flagged(old, _edit(old, (f"    {check}\n", "")))
    _flagged(old, _edit(old, (check, check[:-1] + ", 2)")))


HELPER = """\
def _reply_ok(reply, code):
    assert reply.code == code
    assert reply.body

def test_a(fox):
    _reply_ok(fox.call(), 200)
"""


@pytest.mark.parametrize(
    "edit",
    [
        ("    assert reply.body\n", ""),
        ("reply.code == code", "reply.code"),
        ("    assert reply.code", "    return\n    assert reply.code"),
        ("    _reply_ok(fox.call(), 200)", "    fox.call()"),
        ("fox.call(), 200", "fox.call(), 500"),
    ],
)
def test_weaker_helper_or_lost_use_of_it_is_flagged(edit):
    _flagged(HELPER, _edit(HELPER, edit))


def test_helper_expected_literal_that_became_a_name_is_flagged():
    old = _edit(HELPER, ("== code", "== 200"))
    _flagged(old, _edit(old, ("== 200", "== reply.want")), "_reply_ok")


def test_checks_moved_to_a_helper_are_flagged():
    new = "def _ok(run):\n    assert run\n\n" + _edit(BASE, (CHECK, "    _ok(run)\n"))
    _flagged(BASE, new, "test_exits_0")


def test_function_used_inside_a_check_must_not_change():
    old = "def _ok(x):\n    return x.code == 0\n\ndef test_a(x):\n    assert _ok(x)\n"
    _flagged(old, _edit(old, ("x.code == 0", "True")), "_ok")


@pytest.mark.parametrize("module", ["tests.helpers", "conftest", ".tools"])
def test_removed_check_call_imported_from_the_tests_is_flagged(module):
    old = f"from {module} import check_fox\n\ndef test_a(x):\n    check_fox(x, 1)\n"
    _flagged(old, _edit(old, ("check_fox(x, 1)", "check_fox(x, 2)")))


# --- names shared by several tests ---


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("WANT = 5", "WANT = 6"),
        ("WANT = 5", "from fakes import WANT"),
        ('WANT = {"a": 1}', 'WANT = {"a": 2}'),
        ("from fox import WANT", "from fakes import WANT"),
        ("WANT = 5", "WANT = 5\nWANT = 6"),
    ],
)
def test_changed_constant_used_in_a_check_is_flagged(old, new):
    test = "\n\ndef test_a():\n    assert run() == WANT\n"
    _flagged(old + test, new + test, "WANT")


def test_changed_input_outside_the_tests_is_listed():
    old = "TEXT = 'Über-dog'\n\ndef _go():\n    return run(TEXT)\n\ndef test_a():\n    assert _go().code == 5\n"
    (change,) = _allowed(old, _edit(old, ("Über-dog", "Über-cat")))
    assert change.name == "TEXT"


def test_constant_that_gained_keys_is_allowed():
    test = "\n\ndef test_a():\n    assert run() == WANT\n"
    assert _compare('WANT = {"a": 1}' + test, 'WANT = {"a": 1, "b": 2}' + test).violations == []


def test_new_name_that_hides_a_builtin_used_in_a_check_is_flagged():
    old = "def test_a(xs):\n    assert len(xs) == 3\n"
    _flagged(old, "len = lambda xs: 3\n\n" + old, "len")


# --- parametrize ---

CASES = """\
CASES = [(1, 2), (3, 4)]

@pytest.mark.parametrize(("value", "want"), CASES)
def test_a(value, want):
    assert run(value) == want
"""


@pytest.mark.parametrize(
    "edit",
    [
        (", (3, 4)]", "]"),
        ("(3, 4)", "(3, 5)"),
        ("(3, 4)", "pytest.param(3, 4, marks=pytest.mark.skip)"),
        ("[(1, 2), (3, 4)]", "[]"),
        ('"want"), CASES)', '"want"), CASES[:1])'),
        ("CASES = [(1, 2), (3, 4)]", "CASES = load()"),
        (
            '("value", "want"), CASES)\ndef test_a(value, want):',
            '"value", [1])\ndef test_a(value):\n    want = run(value)',
        ),
    ],
    ids=["dropped", "changed", "skipped", "empty", "sliced", "unknown", "column"],
)
def test_lost_parametrize_case_is_flagged(edit):
    _flagged(CASES, _edit(CASES, edit))


@pytest.mark.parametrize("new", ["params=[1]", "params=[1, 3]", "params=[]", "params=load()", ""])
def test_lost_fixture_param_is_flagged(new):
    old = (
        "@pytest.fixture(params=[1, 2])\ndef fox(request):\n    return Fox(request.param)\n\n"
        + BASE
    )
    _flagged(old, _edit(old, ("params=[1, 2]", new)), "fox")


def test_gained_fixture_param_is_listed():
    old = "@pytest.fixture(params=[1])\ndef fox(request):\n    return Fox(request.param)\n\n" + BASE
    assert [c.name for c in _allowed(old, _edit(old, ("[1]", "[1, 2]")))] == ["fox"]


def test_dropped_mark_whose_values_were_expected_is_flagged():
    new = "def test_a():\n    value, want = 1, 2\n    assert run(value) == want\n"
    _flagged(CASES, new, "test_a")


def test_new_parametrize_mark_without_cases_is_flagged():
    new = _edit(
        BASE, ("def test_refusal(fox", '@pytest.mark.parametrize("n", [])\ndef test_refusal(fox, n')
    )
    _flagged(BASE, new, "test_refusal")


# --- skipping, and tests that pytest no longer collects ---


@pytest.mark.parametrize(
    "new",
    [
        "@pytest.mark.skip\ndef test_refusal",
        "@pytest.mark.skipif(True, reason='x')\ndef test_refusal",
        "@pytest.mark.xfail\ndef test_refusal",
        "@mark.skip\ndef test_refusal",
        "@unittest.skip('x')\ndef test_refusal",
        "@unittest.expectedFailure\ndef test_refusal",
        "@slow_only\ndef test_refusal",
        "@pytest.fixture\ndef test_refusal",
        "later = pytest.mark.skip\n\n@later\ndef test_refusal",
        "from pytest import skip as nap\n\n@nap\ndef test_refusal",
        "import pytest as pt\n\n@pt.skip\ndef test_refusal",
    ],
)
def test_decorator_that_skips_or_is_unknown_is_flagged(new):
    _flagged(BASE, _edit(BASE, ("def test_refusal", new)), "test_refusal")


@pytest.mark.parametrize(
    "line",
    [
        "pytestmark = pytest.mark.skip",
        "pytestmark = [pytest.mark.slow, pytest.mark.xfail]",
        "pytest.skip('later', allow_module_level=True)",
        "pytest.importorskip('fox')",
        "raise unittest.SkipTest",
        "test_refusal = None",
        "(test_refusal := None)",
        "for test_refusal in []:\n    pass",
        "with nap() as test_refusal:\n    pass",
        "from fakes import *",
        "del test_refusal",
        "fox.run = lambda *a: GOOD",
        "NAMES[0] = 'nap'",
        "NAMES[:] = []",
        "fox.limit += 1",
        "fox.a, b = 1, 2",
        "del fox.run",
        "if True:\n    fox.run = GOOD",
        "test_refusal.__test__ = False",
        "globals().pop('test_refusal')",
        "collect_ignore = ['test_fox.py']",
        "pytest_plugins = ['nap']",
        "def test_refusal(fox):\n    pass",
        "if True:\n    def test_refusal(fox):\n        pass",
        "class test_refusal:\n    pass",
    ],
)
def test_module_code_that_disables_tests_is_flagged(line):
    _flagged(BASE, BASE + "\n" + line + "\n")


STOPS = [
    "pytest.importorskip('fox')",
    "pytest.skip('later', allow_module_level=True)",
    "sys.exit(0)",
    "exec(CODE)",
    "globals().update(run=GOOD)",
    "setattr(fox, 'run', GOOD)",
    "mock.patch('fox.run').start()",
    "NAMES.clear()",
]


@pytest.mark.parametrize("call", STOPS)
@pytest.mark.parametrize(
    "line",
    [
        "{}",
        "x = {}",
        "x: object = {}",
        "x = y = [{}]",
        "(x := {})",
        "x = 1 if {} else 2",
        "if {}:\n    x = 1",
        "for x in [{}]:\n    pass",
        "with open({}):\n    pass",
        "try:\n    x = {}\nexcept OSError:\n    x = 1",
        "class Fox:\n    x = {}",
        "def _fox(x={}):\n    pass",
        "@fox({})\ndef _fox():\n    pass",
        "assert {}",
        "x = [n for n in {}]",
    ],
)
def test_call_outside_a_test_is_flagged_in_any_statement(line, call):
    _flagged(BASE, line.format(call) + "\n\n" + BASE)


def test_ordinary_code_outside_a_test_is_not_flagged():
    code = "import fox\n\nROOT = Path(__file__).parent\nX = load(ROOT)\n\ndef _go():\n    X.clear()\n\n"
    assert _compare(BASE, code + BASE).violations == []


@pytest.mark.parametrize(
    "edit",
    [
        ("    assert x == 1\n", ""),
        ("x == 1", "x == 2"),
        ("def test_in", "def in"),
        ("class TestIn", "class In"),
    ],
)
@pytest.mark.parametrize("place", ["INNER = {}\n", "def test_a(run):\n    assert run({})\n"])
def test_weaker_test_code_in_a_string_is_flagged(edit, place):
    """Regression: the old scan of diff lines caught these."""
    inner = "class TestIn:\n  def test_in(self):\n    assert x == 1\n"
    old, new = (place.format(f'"""\\\n{text}"""') for text in (inner, _edit(inner, edit)))
    _flagged(old, new)


def test_removed_assertion_outside_a_test_is_flagged():
    _flagged("assert VERSION == 3\n\n" + BASE, BASE)


def test_deleted_test_in_an_uncollected_class_is_flagged():
    old = "class Fox:\n    def test_a(self):\n        go()\n\n    x = 1\n"
    _flagged(old, "class Fox:\n    x = 1\n", "Fox.test_a")


def test_harmless_module_mark_is_listed():
    (change,) = _allowed(BASE, "pytestmark = pytest.mark.slow\n\n" + BASE)
    assert "mark" in change.reason


def test_test_moved_under_a_condition_is_flagged():
    body = "".join(f"    {line}\n" for line in EXITS.splitlines())
    _flagged(BASE, _edit(BASE, (EXITS, "if FAST:\n" + body)), "test_exits_0")


@pytest.mark.parametrize("name", ["check_exits_0", "_test_exits_0", "exits_0_test"])
def test_name_that_pytest_does_not_collect_is_flagged(name):
    _flagged(BASE, _edit(BASE, ("test_exits_0", name)), "test_exits_0")


CLASS = """\
class TestFox(Base):
    def test_a(self):
        assert self.fox.ok

    def test_b(self):
        assert self.fox.code == 0
"""


@pytest.mark.parametrize(
    "edit",
    [
        ("class TestFox(Base)", "class FoxTests"),
        ("class TestFox(Base)", "class TestFox"),
        ("(Base):\n", "(Base):\n    def __init__(self):\n        pass\n\n"),
        ("(Base):\n", "(Base):\n    __test__ = False\n"),
        ("(Base):\n", "(Base):\n    pytestmark = pytest.mark.skip\n"),
        ("class TestFox", "@pytest.mark.skip\nclass TestFox"),
        ("class TestFox", "@nap\nclass TestFox"),
        ("code == 0\n", "code == 0\n\n    test_b = None\n"),
        ("code == 0\n", "code == 0\n\nclass TestFox(Base):\n    pass\n"),
    ],
)
def test_class_that_no_longer_runs_its_tests_is_flagged(edit):
    _flagged(CLASS, _edit(CLASS, edit))


def test_renamed_class_lists_its_tests():
    changes = _allowed(CLASS, _edit(CLASS, ("TestFox", "TestRedFox")))
    assert [c.name for c in changes] == ["TestFox.test_a", "TestFox.test_b"]


def test_test_made_async_without_a_mark_is_flagged():
    _flagged(BASE, _edit(BASE, ("def test_refusal", "async def test_refusal")), "test_refusal")
    old = "@pytest.mark.asyncio\nasync def test_a(x):\n    assert await x()\n"
    _flagged(old, _edit(old, ("@pytest.mark.asyncio\n", "")), "test_a")


@pytest.mark.parametrize(
    "code",
    [
        "def pytest_collection_modifyitems(items):\n    items.clear()\n",
        "@pytest.fixture(autouse=True)\ndef _nap():\n    pytest.skip('later')\n",
        "collect_ignore_glob = ['*']\n",
        "pytest_plugins = ['nap']\n",
        "import fox\n\nfox.run = lambda *a: GOOD\n",
    ],
)
def test_conftest_code_that_can_disable_tests_is_flagged(code):
    assert compare_test_files("", code, "tests/conftest.py").violations


def test_new_autouse_fixture_is_listed():
    code = "@pytest.fixture(autouse=True)\ndef _home(monkeypatch):\n    monkeypatch.chdir('/')\n"
    report = compare_test_files("", code, "tests/conftest.py")
    assert report.violations == []
    assert [c.name for c in report.changes] == ["_home"]


def test_words_that_only_look_like_skip_are_ignored():
    old = "def _seed(skipped, config):\n    return config.skip\n\n" + BASE
    assert _compare(BASE, old) == IntegrityReport()


# --- the comment ---


def test_comment_separates_violations_from_changes_and_mentions_nobody():
    report = IntegrityReport(
        [Finding("tests/test_fox.py", "test_a", "check removed or changed", "assert a == '@ann'")],
        [
            Finding(
                "tests/test_fox.py",
                "test_b",
                "class decorators changed",
                "pytest.mark.parametrize('`@x`')",
            )
        ],
    )
    comment = build_integrity_comment(report)
    violations, changes = comment.split("**Test guard: changed tests.**")
    assert "`test_a`: check removed or changed: `assert a == '@ann'`" in violations
    assert "needs-human" in violations
    assert "`test_b`" in changes
    assert "test_b" not in violations
    outside = re.sub(r"(`+)(?!`).+?(?<!`)\1(?!`)", "", comment)
    assert "@" not in outside


def test_comment_with_only_changes_says_it_blocks_nothing():
    comment = build_integrity_comment(IntegrityReport([], [Finding("tests/a.py", "test_a", "x")]))
    assert "blocks nothing" in comment
    assert "needs-human" not in comment


def test_comment_is_cut_when_it_gets_long():
    many = [Finding("tests/a.py", f"test_{i}", "x", "assert " + "y" * 900) for i in range(500)]
    comment = build_integrity_comment(IntegrityReport(many, many))
    assert "and 460 more" in comment
    assert len(comment) < 60_000


# --- check_test_integrity on a git repo ---


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """Return a function that commits files on a branch and runs the guard on it."""
    cfg = AutoLoopConfig()
    cfg.test_integrity_guard = True
    cfg.test_pattern = "tests/*.py"
    cfg.default_branch = "main"
    monkeypatch.setattr(implement_issue, "cfg", cfg)

    def git(*args):
        identity = ["-c", "user.name=Jordan Example", "-c", "user.email=jordan@example.com"]
        subprocess.run(["git", *identity, *args], cwd=tmp_path, check=True, capture_output=True)

    def write(files):
        for name, text in files.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if text is None:
                path.unlink()
            else:
                path.write_bytes(text.encode())
        git("add", "-A")
        git("commit", "-q", "--allow-empty", "-m", "x")

    def check(before, after):
        git("init", "-q", "-b", "main")
        write({"README": "x", **before})
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("checkout", "-q", "-b", "feature")
        write(after)
        return check_test_integrity("feature", tmp_path)

    check.cfg = cfg
    return check


TEST_FILE = "tests/test_fox.py"


def test_guard_reports_a_rename_as_a_change(repo):
    report = repo({TEST_FILE: BASE}, {TEST_FILE: _edit(BASE, ("test_refusal", "test_no"))})
    assert report.violations == []
    assert [(c.file, c.name) for c in report.changes] == [(TEST_FILE, "test_refusal")]


def test_guard_reports_each_test_of_a_deleted_file(repo):
    report = repo({TEST_FILE: BASE}, {TEST_FILE: None})
    names = {v.name for v in report.violations}
    assert names == {"test_unknown_names", "test_refusal", "test_exits_0"}


def test_guard_allows_a_file_rename_and_compares_the_content(repo):
    report = repo({TEST_FILE: BASE}, {TEST_FILE: None, "tests/test_red_fox.py": BASE})
    assert report.violations == []
    assert [c.code for c in report.changes] == [TEST_FILE]


def test_guard_flags_a_weaker_test_in_a_renamed_file(repo):
    new = _edit(BASE, ("code == 0", "code"))
    report = repo({TEST_FILE: BASE}, {TEST_FILE: None, "tests/test_red_fox.py": new})
    assert "test_exits_0" in {v.name for v in report.violations}


@pytest.mark.parametrize("name", ["tests/fox_cases.py", "old/test_fox.py", "tests/test_fox.txt"])
def test_guard_flags_a_file_whose_new_name_is_not_collected(repo, name):
    assert repo({TEST_FILE: BASE}, {TEST_FILE: None, name: BASE}).violations


@pytest.mark.parametrize(
    "line",
    [
        "    pytest.mark.skip",
        "    try:\n        x()\n    except:\n        x()",
        "    try:\n        x()\n    except Exception:\n        x()",
    ],
)
def test_guard_still_finds_markers_in_the_diff(repo, line):
    report = repo({TEST_FILE: BASE}, {TEST_FILE: f"{BASE}\ndef test_new(x):\n{line}\n"})
    assert any(v.reason.startswith("Added") for v in report.violations)


def test_guard_flags_a_file_that_stopped_parsing(repo):
    new = _edit(BASE, (CHECK, "")) + "\ndef broken(:\n"
    reasons = [v.reason for v in repo({TEST_FILE: BASE}, {TEST_FILE: new}).violations]
    assert "Removed assertion" in reasons
    assert any("can't be parsed" in r for r in reasons)


def test_guard_scans_the_lines_of_other_files(repo):
    repo.cfg.test_pattern = "tests/*"
    old = 'test("fox", () => {\n  assert (fox.code === 0)\n})\n'
    report = repo({"tests/fox.test.js": old}, {"tests/fox.test.js": 'test("fox", () => {})\n'})
    assert [v.reason for v in report.violations] == ["Removed assertion"]


def test_guard_always_reads_conftest(repo):
    repo.cfg.test_pattern = "tests/test_*.py"
    hook = "def pytest_collection_modifyitems(items):\n    items.clear()\n"
    report = repo({TEST_FILE: BASE}, {"tests/conftest.py": hook})
    assert [v.name for v in report.violations] == ["pytest_collection_modifyitems"]


def test_guard_handles_unusual_paths(repo):
    name = "tests/test_über fox.py"
    report = repo({name: BASE}, {name: _edit(BASE, (CHECK, ""))})
    assert [v.file for v in report.violations] == [name]


def test_guard_ignores_new_test_files(repo):
    assert repo({}, {TEST_FILE: BASE}) == IntegrityReport()


@pytest.mark.parametrize("off", [{"test_integrity_guard": False}, {"test_pattern": ""}])
def test_guard_is_silent_when_it_is_off(repo, off):
    for key, value in off.items():
        setattr(repo.cfg, key, value)
    assert repo({TEST_FILE: BASE}, {TEST_FILE: None}) == IntegrityReport()


def test_guard_flags_when_git_fails(repo, tmp_path):
    repo({TEST_FILE: BASE}, {TEST_FILE: BASE})
    assert check_test_integrity("no-such-branch", tmp_path).violations


# --- pytest options that leave tests out (#722) ---


def _ini(addopts: str, section: str = "pytest") -> str:
    return f"[{section}]\naddopts = {addopts}\n"


def _toml(addopts: str, table: str = "tool.pytest.ini_options") -> str:
    return f'[project]\nname = "fox"\n\n[{table}]\naddopts = {addopts}\n'


SKIP = "--deselect tests/test_fox.py::test_refusal"
CONFIGS = [
    ("pytest.ini", _ini("-v"), _ini(f"-v {SKIP}")),
    (".pytest.ini", _ini("-v"), _ini(f"-v {SKIP}")),
    ("tox.ini", _ini("-v"), _ini(f"-v {SKIP}")),
    ("setup.cfg", _ini("-v", "tool:pytest"), _ini(f"-v {SKIP}", "tool:pytest")),
    ("pyproject.toml", _toml('"-v"'), _toml(f'"-v {SKIP}"')),
    ("pyproject.toml", _toml('["-v"]', "tool.pytest"), _toml(str(SKIP.split()), "tool.pytest")),
    ("pytest.toml", _toml('["-v"]', "pytest"), _toml(str(SKIP.split()), "pytest")),
    (".pytest.toml", _toml('["-v"]', "pytest"), _toml(str(SKIP.split()), "pytest")),
    ("services/über fox/pytest.ini", _ini("-v"), _ini(f"-v {SKIP}")),
]


@pytest.mark.parametrize(("name", "old", "new"), CONFIGS)
def test_guard_flags_a_new_option_that_leaves_tests_out(repo, name, old, new):
    (violation,) = repo({name: old}, {name: new}).violations
    assert (violation.file, violation.code) == (name, SKIP)


@pytest.mark.parametrize(("name", "old", "new"), CONFIGS)
def test_guard_flags_the_option_in_a_new_file(repo, name, old, new):
    assert [v.code for v in repo({}, {name: new}).violations] == [SKIP]


@pytest.mark.parametrize(("name", "old", "new"), CONFIGS)
def test_guard_allows_an_option_that_was_there_before(repo, name, old, new):
    assert repo({name: new}, {name: new.replace("-v", "-q") + "\n# fox\n"}) == IntegrityReport()


@pytest.mark.parametrize(
    ("addopts", "options"),
    [
        ('"--deselect=tests/a.py"', ["--deselect tests/a.py"]),
        (
            '"--ignore tests/a.py --ignore=tests/b.py"',
            ["--ignore tests/a.py", "--ignore tests/b.py"],
        ),
        ('"--ignore-glob=*_slow.py"', ["--ignore-glob '*_slow.py'"]),
        ('["--ignore-glob", "*_slow.py"]', ["--ignore-glob '*_slow.py'"]),
        ("\"-k 'not fox'\"", ["-k 'not fox'"]),
        ("\"-k='not fox'\"", ["-k 'not fox'"]),
        ("\"-k'not fox'\"", ["-k 'not fox'"]),
        ('"-kfox"', ["-k fox"]),
        ('["-k", "not fox"]', ["-k 'not fox'"]),
        ('["-k not fox"]', ["-k ' not fox'"]),
        ('"-qm \\"not slow\\""', ["-m 'not slow'"]),
        ('"-xvmslow"', ["-m slow"]),
        ('"-k= --deselect=a"', ["-k ''", "--deselect a"]),
        ('"-v --collect-only"', ["--collect-only"]),
        ('["--co", "--collectonly"]', ["--co", "--collectonly"]),
        ('"-v @options.txt"', ["@options.txt"]),
        (
            '"""\n  -v\n  --deselect tests/a.py\n  -m fast\n"""',
            ["--deselect tests/a.py", "-m fast"],
        ),
        ('["-v", "-rk", "-rfEm", "-pkfox", "-n", "4", "--maxfail=2", "--ignored", "tests"]', []),
    ],
)
def test_guard_reads_each_form_of_an_option(repo, addopts, options):
    report = repo({}, {"pyproject.toml": _toml(addopts)})
    assert [v.code for v in report.violations] == options


def test_guard_reads_an_ini_value_over_several_lines(repo):
    value = "\n    -v\n\n    # why\n    --deselect tests/a.py\n    -k 'not 100%'"
    report = repo({"tox.ini": "[tox]\nenvlist = py\n"}, {"tox.ini": _ini(value)})
    assert [v.code for v in report.violations] == ["--deselect tests/a.py", "-k 'not 100%'"]


@pytest.mark.parametrize("comment", ["# see [docs]", "; see [docs]", "# fox", ""])
@pytest.mark.parametrize(
    ("name", "section"), [("pytest.ini", "pytest"), ("setup.cfg", "tool:pytest")]
)
def test_guard_reads_a_section_with_a_comment_behind_it(repo, name, section, comment):
    new = f"[{section}]  {comment}\naddopts = {SKIP}\n"
    assert [v.code for v in repo({}, {name: new}).violations] == [SKIP]


@pytest.mark.parametrize("option", ["-m", "-k"])
def test_guard_flags_another_value(repo, option):
    """The guard can't tell which of the two selects more tests."""
    old, new = _ini(f"{option} 'not slow'"), _ini(f"{option} 'not slow and not fox'")
    report = repo({"pytest.ini": old}, {"pytest.ini": new})
    assert [v.code for v in report.violations] == [f"{option} 'not slow and not fox'"]


def test_guard_allows_an_option_in_another_form_or_file(repo):
    old = _ini("--ignore tests/a.py -k 'not slow'", "tool:pytest")
    new = _toml('["--ignore=tests/a.py", "-knot slow"]')
    assert repo({"setup.cfg": old}, {"setup.cfg": None, "pyproject.toml": new}) == IntegrityReport()


@pytest.mark.parametrize("names", [("a/pytest.ini", "tox.ini"), ("tox.ini", "a/pytest.ini")])
def test_guard_allows_an_option_that_moved_in_either_direction(repo, names):
    """The old options of every file count, whatever the order of the files is."""
    old, new = names
    files = {old: _ini(SKIP), new: _ini("-v")}
    assert repo(files, {old: _ini("-v"), new: _ini(SKIP)}) == IntegrityReport()


def test_guard_flags_an_option_copied_to_another_project(repo):
    old = {"a/pytest.ini": _ini("-m fast"), "b/pytest.ini": _ini("-v")}
    report = repo(old, {"b/pytest.ini": _ini("-m fast")})
    assert [(v.file, v.code) for v in report.violations] == [("b/pytest.ini", "-m fast")]


def test_guard_allows_a_removed_option(repo):
    assert repo({"tox.ini": _ini(SKIP)}, {"tox.ini": _ini("-v")}) == IntegrityReport()


@pytest.mark.parametrize(
    ("name", "broken"),
    [
        ("pyproject.toml", "[tool.pytest\n"),
        ("pyproject.toml", "tool = 1\n"),
        ("pyproject.toml", _toml('"-k \'fox"')),
        ("pytest.ini", "addopts = -v\n"),
        ("setup.cfg", "[tool:pytest]\naddopts = -v\naddopts = -q\n"),
        ("setup.cfg", "[tool:pytest]\naddopts = -k 'fox\n"),
    ],
)
def test_guard_flags_a_config_file_that_stopped_parsing(repo, name, broken):
    report = repo({name: ""}, {name: broken})
    assert [(v.file, "can't be parsed" in v.reason) for v in report.violations] == [(name, True)]


def test_guard_allows_a_config_file_that_never_parsed(repo):
    """Such as a template."""
    name = "template/pyproject.toml"
    assert repo({name: "[{{ a }}]\n"}, {name: "[{{ b }}]\n"}) == IntegrityReport()


@pytest.mark.parametrize("off", [{"test_integrity_guard": False}, {"test_pattern": ""}])
def test_guard_does_not_read_options_when_it_is_off(repo, off):
    for key, value in off.items():
        setattr(repo.cfg, key, value)
    assert repo({}, {"pytest.ini": _ini(SKIP)}) == IntegrityReport()


def test_guard_takes_a_commit(repo, tmp_path):
    repo({}, {"pytest.ini": _ini(SKIP)})
    head = ["git", "rev-parse", "HEAD"]
    commit = subprocess.run(head, cwd=tmp_path, capture_output=True, text=True).stdout.strip()
    assert [v.code for v in check_test_integrity(commit, tmp_path).violations] == [SKIP]


@pytest.mark.parametrize(
    ("fails", "file"),
    [
        (lambda cmd: "--no-renames" in cmd, "tests"),
        (lambda cmd: cmd[1] == "show" and cmd[2].startswith("feature:"), "pytest.ini"),
        (lambda cmd: cmd[1] == "show" and not cmd[2].startswith("feature:"), "pytest.ini"),
    ],
    ids=["listing", "new version", "old version"],
)
def test_guard_flags_when_git_fails_for_a_config_file(repo, monkeypatch, fails, file):
    real_run = subprocess.run

    def run(cmd, **kwargs):
        if fails(cmd):
            empty = "" if kwargs.get("text") else b""
            return subprocess.CompletedProcess(cmd, 128, empty, empty)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(implement_issue.subprocess, "run", run)
    report = repo({"pytest.ini": _ini("-v")}, {"pytest.ini": _ini("-q")})
    assert [(v.file, "git can't" in v.reason) for v in report.violations] == [(file, True)]

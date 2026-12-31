"""Compare the tests of two versions of a Python file and report what was weakened.

Also compares the pytest options in config files, because they can leave tests out.

A *violation* is an edit that removes or weakens a check, or one where that can't be ruled
out. A *change* is an edit that keeps every check, such as a rename or different setup.
Nothing here runs the code: both versions are only parsed.
"""

from __future__ import annotations

import ast
import configparser
import re
import shlex
import tomllib
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import NamedTuple


class Finding(NamedTuple):
    """One entry of a report: where it is, what happened, and the code it is about."""

    file: str
    name: str
    reason: str
    code: str = ""

    def __str__(self) -> str:
        where = f"{self.file}: {self.name}: " if self.name else f"{self.file}: "
        return where + self.reason + (f": {self.code}" if self.code else "")


@dataclass
class IntegrityReport:
    """Violations need a person. Changes are only listed."""

    violations: list[Finding] = field(default_factory=list)
    changes: list[Finding] = field(default_factory=list)


_Function = ast.FunctionDef | ast.AsyncFunctionDef
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)

_SKIP_RE = re.compile(
    r"^(skip|skipif|skipIf|skipUnless|skipTest|SkipTest|xfail|expectedFailure|importorskip)$"
)
_ASSERT_CALL_RE = re.compile(r"^_*assert(_|[A-Z]|$)")
# Only trusted as checks when they come from the tests: `check_x()` may be the code under test.
_CHECK_CALL_RE = re.compile(r"^_*(check|verify|expect)(_|[A-Z]|$)")
_TEST_MODULE_RE = re.compile(r"^import (\.|(\w+\.)*(tests?|testing|conftest|helpers?)\.)")
_RAISES_RE = re.compile(r"(^|\.)(raises|warns|deprecated_call|assertRaises\w*|assertWarns\w*)$")
_ASYNC_MARK_RE = re.compile(r"(^|\.)(asyncio|anyio|trio)(\.|$)")
_PATCH_RE = re.compile(r"(^|\.)patch(\.(object|dict|multiple))?$")
# Wrapping a check in one of these can't hide its failure.
_HARMLESS_WITH_RE = re.compile(
    r"(^|\.)(patch(\.(object|dict|multiple))?|monkeypatch\.context|open|TemporaryDirectory"
    r"|NamedTemporaryFile|at_level|disabled|chdir|catch_warnings|freeze_time|closing)$"
)
_KNOWN_DECORATOR_RE = re.compile(
    r"^(pytest\.mark\.\w+|mark\.\w+|(\w+\.)*patch(\.(object|dict|multiple))?|staticmethod"
    r"|classmethod|(hypothesis\.)?(given|settings|example)|(\w+\.)?freeze_time)$"
)
_STOP_CALL_RE = re.compile(r"(^|\.)(skip|xfail|exit|_exit|importorskip|skipTest|abort)$")
# Calls that prepare a test. Losing one is a setup change, not a lost action.
_SETUP_CALL_RE = re.compile(
    r"^(monkeypatch|mocker|mock|caplog|capsys|capfd|tmp_path|time|os|shutil|json|textwrap"
    r"|logging|dict|list|set|tuple|str|int|len|type|print|iter|sorted|Path|MagicMock|Mock"
    r"|SimpleNamespace|pytest)\b"
    r"|\.(write_text|write_bytes|mkdir|touch|setattr|setenv|delenv|chdir|setitem|format|join"
    r"|encode|decode|replace|strip|split|items|keys|values|get|append)$"
)
# Calls that can do anything, or that hide an error. Fine in a new test, not in an old one.
_OPAQUE_CALL_RE = re.compile(r"^(exec|eval|globals|vars|__import__)$|(^|\.)suppress$")
_REPLACE_RE = re.compile(r"(^|\.)(patch(\.(object|dict|multiple))?|setattr|setitem)$")
_MUTATORS = frozenset(
    "append extend insert remove pop clear update setdefault add discard reset_mock "
    "configure_mock".split()
)
_TEST_LINE_RE = re.compile(r"\s*(assert[ (]|(async )?def test_|class Test)")
# Names that change which tests pytest collects.
_COLLECTION_NAMES = frozenset(
    {"collect_ignore", "collect_ignore_glob", "pytest_plugins", "__test__", "load_tests"}
)


# --- small ast helpers ---


def _dump(node: ast.AST | None) -> str:
    return "" if node is None else ast.dump(node)


def _code(node: ast.AST | None) -> str:
    return "" if node is None else ast.unparse(node)


def _dotted(node: ast.AST) -> str:
    """Return ``a.b.c`` for a name, attribute or call on one. Other parts become ``?``."""
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return "?"


def _root(node: ast.AST) -> str:
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call, ast.Starred)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id if isinstance(node, ast.Name) else ""


def _names(node: ast.AST | None) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)} if node else set()


def _own_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Walk *node* without entering nested functions, lambdas or classes."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        child = stack.pop()
        yield child
        if not isinstance(child, (*_FUNCTIONS, ast.Lambda, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(child))


def _strip(tree: ast.Module) -> ast.Module:
    """Drop docstrings and assertion messages, which don't affect what a test checks."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            node.msg = None
        elif isinstance(node, (*_FUNCTIONS, ast.ClassDef, ast.Module)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                if isinstance(first.value.value, str):
                    node.body = node.body[1:]
    return tree


def _skeleton(node: ast.AST | None) -> str:
    """Dump *node* without the arguments of its calls, so different inputs compare equal."""

    class _Bare(ast.NodeTransformer):
        def visit_Call(self, call: ast.Call) -> ast.Call:
            return ast.Call(func=self.visit(call.func), args=[], keywords=[])

    return "" if node is None else _dump(_Bare().visit(ast.parse(_code(node), mode="eval")))


def _callees(node: ast.AST | None) -> set[str]:
    return {_dotted(n) for n in ast.walk(node) if isinstance(n, ast.Call)} if node else set()


def _is_setup_call(name: str) -> bool:
    """Return True for calls that prepare a test, including building an object."""
    return bool(_SETUP_CALL_RE.search(name)) or name.rsplit(".", 1)[-1].lstrip("_")[:1].isupper()


def _inputs(node: ast.AST) -> set[str]:
    """Return functions that are only called to build an argument of another call."""
    inner: set[str] = set()
    outer: set[str] = set()

    def visit(child: ast.AST, nested: bool) -> None:
        if isinstance(child, ast.Call):
            if isinstance(child.func, ast.Name):
                (inner if nested else outer).add(child.func.id)
            else:
                visit(child.func, nested)
            for arg in (*child.args, *(k.value for k in child.keywords)):
                visit(arg, True)
            return
        if isinstance(child, ast.Name):
            outer.add(child.id)
        for part in ast.iter_child_nodes(child):
            visit(part, nested)

    visit(node, False)
    return inner - outer


def _gained_keys(old: ast.AST | None, new: ast.AST | None) -> bool:
    """Return True if *new* is *old*, apart from dicts that gained constant keys.

    A dict with a new ``**spread``, a computed key or a repeated key could override an old
    value, so it doesn't count.
    """
    if old is None or new is None:
        return old is new
    if _dump(old) == _dump(new):
        return True
    if isinstance(old, ast.Dict) and isinstance(new, ast.Dict):
        before = {_dump(k): v for k, v in zip(old.keys, old.values, strict=True)}
        after = {_dump(k): v for k, v in zip(new.keys, new.values, strict=True)}
        if len(before) != len(old.keys) or len(after) != len(new.keys):
            return False
        constants = [k.value for k in new.keys if isinstance(k, ast.Constant)]
        if len(constants) != len(new.keys) or len(set(constants)) != len(constants):
            return False
        return all(k in after and _gained_keys(v, after[k]) for k, v in before.items())
    if isinstance(old, (ast.List, ast.Tuple)) and type(old) is type(new):
        return len(old.elts) == len(new.elts) and all(map(_gained_keys, old.elts, new.elts))
    return False


def _same_or_stronger(old: ast.stmt, new: ast.stmt) -> bool:
    """Return True if assertion *new* still checks everything assertion *old* did."""
    if _dump(old) == _dump(new):
        return True
    if not (isinstance(old, ast.Assert) and isinstance(new, ast.Assert)):
        return False
    a, b = old.test, new.test
    if not (isinstance(a, ast.Compare) and isinstance(b, ast.Compare)):
        return False
    if [type(op) for op in a.ops] != [ast.Eq] or [type(op) for op in b.ops] != [ast.Eq]:
        return False
    return _dump(a.left) == _dump(b.left) and _gained_keys(a.comparators[0], b.comparators[0])


# --- functions, classes and module-level names ---


@dataclass
class _Unit:
    """A module-level function or a method, with the blocks and classes around it."""

    name: str
    node: _Function
    context: tuple[str, ...]
    classes: tuple[ast.ClassDef, ...]

    @property
    def is_test(self) -> bool:
        if not self.node.name.startswith("test"):
            return False
        return all(c.name.startswith("Test") or c.bases for c in self.classes)

    @property
    def is_collected(self) -> bool:
        own = {s.name for c in self.classes for s in c.body if isinstance(s, _FUNCTIONS)}
        fixture = any(_dotted(d).endswith("fixture") for d in self.node.decorator_list)
        return self.is_test and not fixture and not own & {"__init__", "__new__"}


class _File:
    """The functions, classes and other names of one version of a file."""

    def __init__(self, tree: ast.Module) -> None:
        self.tree = _strip(tree)
        self.units: dict[tuple[str, tuple[str, ...]], _Unit] = {}
        self.classes: dict[str, ast.ClassDef] = {}
        self.bound: dict[str, list[tuple[str, ast.AST | None]]] = {}
        self.loose: list[ast.stmt] = []
        self._collect(tree.body, (), (), "")
        self.skip_names = {
            name
            for name, values in self.bound.items()
            for kind, value in values
            if (kind == "value" and self._mentions_skip(value))
            or (kind.startswith("import ") and _SKIP_RE.match(kind.rsplit(".", 1)[-1]))
        }

    def _collect(self, body, context, classes, prefix) -> None:
        for stmt in body:
            if isinstance(stmt, _FUNCTIONS):
                self.units[(prefix + stmt.name, context)] = _Unit(
                    prefix + stmt.name, stmt, context, classes
                )
                if not prefix:
                    self.bound.setdefault(stmt.name, []).append(("def", stmt))
            elif isinstance(stmt, ast.ClassDef):
                name = prefix + stmt.name
                # A second class with the same name replaces the first one and its tests.
                for key in [k for k in self.units if k[0].startswith(name + ".")]:
                    if key[1] == context:
                        del self.units[key]
                self.classes[name] = stmt
                if not prefix:
                    self.bound.setdefault(stmt.name, []).append(("class", stmt))
                self._collect(stmt.body, context, (*classes, stmt), name + ".")
            elif parts := _blocks(stmt):
                for node in (stmt, *_header(stmt)):
                    self._bind(node, prefix)
                for label, part in parts:
                    self._collect(part, (*context, label), classes, prefix)
            else:
                self.loose.append(stmt)
                for node in (stmt, *_own_nodes(stmt)):
                    self._bind(node, prefix)

    def _bind(self, node: ast.AST, prefix: str) -> None:
        for name, kind, value in _bindings_of(node):
            self.bound.setdefault(prefix + name, []).append((kind, value))

    def _mentions_skip(self, node: ast.AST | None) -> bool:
        return any(self.skip_mentions(node)) if node is not None else False

    def skip_mentions(self, node: ast.AST) -> list[str]:
        """Return every name in *node* that skips a test or expects it to fail."""
        known = getattr(self, "skip_names", set())
        found = []
        for child in ast.walk(node):
            if isinstance(child, ast.Name) and child.id in known:
                found.append(child.id)
            elif isinstance(child, ast.Attribute) and _SKIP_RE.match(child.attr):
                # `skip` is a common word, so it needs to come from pytest or unittest.
                if child.attr != "skip" or self.is_test_library(child.value):
                    found.append(child.attr)
        return found

    def outside_calls(self) -> list[ast.Call]:
        """Return every call that runs when the file is loaded, in any kind of statement."""
        found: list[ast.Call] = []
        todo: list[ast.AST] = [self.tree]
        while todo:
            node = todo.pop()
            if isinstance(node, ast.Call):
                found.append(node)
            if isinstance(node, _FUNCTIONS):
                defaults = [*node.args.defaults, *filter(None, node.args.kw_defaults)]
                todo += [*node.decorator_list, *defaults]
            elif not isinstance(node, ast.Lambda):
                todo += ast.iter_child_nodes(node)
        return found

    def stops_or_changes_tests(self, call: ast.Call) -> bool:
        """Return True if *call* can skip the file, stop it, or change an object elsewhere."""
        name = _dotted(call)
        last = name.rsplit(".", 1)[-1]
        if name in self.skip_names or _OPAQUE_CALL_RE.search(name):
            return True
        if _STOP_CALL_RE.search(name):
            return not name.endswith("mark.skip") and not name.endswith("mark.xfail")
        if last in ("start", "setattr", "setitem", "delattr"):
            return last != "start" or bool(_REPLACE_RE.search(name.rsplit(".", 1)[0]))
        return isinstance(call.func, ast.Attribute) and last in _MUTATORS

    def is_test_library(self, node: ast.AST) -> bool:
        if _dotted(node).rsplit(".", 1)[-1] in ("pytest", "unittest", "mark"):
            return True
        kinds = [kind for kind, _ in self.bound.get(_root(node), [])]
        return any(re.match(r"import (\.)?(pytest|unittest)\b", kind) for kind in kinds)


def _blocks(stmt: ast.stmt) -> list[tuple[str, list[ast.stmt]]]:
    """Return the statement lists inside a compound statement, each with a label."""
    if isinstance(stmt, ast.If):
        test = _dump(stmt.test)
        return [(f"if {test}", stmt.body), (f"else {test}", stmt.orelse)]
    if isinstance(stmt, ast.While):
        test = _dump(stmt.test)
        return [(f"while {test}", stmt.body), (f"while-else {test}", stmt.orelse)]
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        head = f"{_dump(stmt.target)} in {_dump(stmt.iter)}"
        return [(f"for {head}", stmt.body), (f"for-else {head}", stmt.orelse)]
    if isinstance(stmt, (ast.Try, ast.TryStar)):
        caught = " ".join(_dump(h) for h in stmt.handlers)
        parts = [(f"try {caught}", stmt.body)]
        parts += [(f"except {_dump(h.type)}", h.body) for h in stmt.handlers]
        return [*parts, (f"try-else {caught}", stmt.orelse), ("finally", stmt.finalbody)]
    if isinstance(stmt, ast.Match):
        subject = _dump(stmt.subject)
        return [(f"case {subject} {_dump(c.pattern)} {_dump(c.guard)}", c.body) for c in stmt.cases]
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return [("with", stmt.body)]
    return []


def _header(stmt: ast.stmt) -> list[ast.AST]:
    """Return every node of a compound statement that isn't in one of its blocks."""
    inside = {id(s) for _, part in _blocks(stmt) for s in part}
    found: list[ast.AST] = []
    todo = [n for n in ast.iter_child_nodes(stmt) if id(n) not in inside]
    while todo:
        node = todo.pop()
        found.append(node)
        todo += [n for n in ast.iter_child_nodes(node) if id(n) not in inside]
    return found


def _targets(target: ast.AST, value: ast.AST | None, kind: str = "value"):
    if isinstance(target, ast.Name):
        yield target.id, kind, value
    elif isinstance(target, (ast.Tuple, ast.List)):
        for i, item in enumerate(target.elts):
            yield from _targets(item, value, f"{kind} item {i}")
    elif isinstance(target, ast.Starred):
        yield from _targets(target.value, value, f"{kind} rest")


def _test_lines(tree: ast.AST) -> Counter:
    """Count the lines of test code inside the string constants of *tree*."""
    return Counter(
        line.strip()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        for line in node.value.splitlines()
        if _TEST_LINE_RE.match(line)
    )


def _sets_part_of_an_object(stmt: ast.stmt) -> bool:
    """Return True for ``a.b = ...``, ``a[b] = ...`` and ``del a.b``."""
    if not isinstance(stmt, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
        return False
    targets = getattr(stmt, "targets", None) or [stmt.target]
    return any(
        isinstance(node, (ast.Attribute, ast.Subscript)) and not isinstance(node.ctx, ast.Load)
        for target in targets
        for node in ast.walk(target)
    )


def _bindings_of(stmt: ast.AST) -> Iterator[tuple[str, str, ast.AST | None]]:
    """Yield ``(name, kind, value)`` for each name that *stmt* itself sets or deletes."""
    if isinstance(stmt, ast.Assign):
        for target in stmt.targets:
            yield from _targets(target, stmt.value)
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        yield from _targets(stmt.target, stmt.value)
    elif isinstance(stmt, ast.AugAssign):
        yield from _targets(stmt.target, stmt.value, f"aug {type(stmt.op).__name__}")
    elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
        module = "." * getattr(stmt, "level", 0) + (getattr(stmt, "module", None) or "")
        for alias in stmt.names:
            name = alias.asname or alias.name.split(".")[0]
            yield name, f"import {module}.{alias.name}", None
    elif isinstance(stmt, ast.Delete):
        for target in stmt.targets:
            yield from _targets(target, None, "del")
    elif isinstance(stmt, (ast.For, ast.AsyncFor)):
        yield from _targets(stmt.target, stmt.iter, "for")
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
            if item.optional_vars is not None:
                yield from _targets(item.optional_vars, item.context_expr, "with")
    elif isinstance(stmt, ast.NamedExpr):
        yield from _targets(stmt.target, stmt.value)
    elif isinstance(stmt, ast.ExceptHandler) and stmt.name:
        yield stmt.name, "except", stmt.type
    elif isinstance(stmt, (*_FUNCTIONS, ast.ClassDef)):
        yield stmt.name, "def", stmt
    elif isinstance(stmt, (ast.Global, ast.Nonlocal)):
        for name in stmt.names:
            yield name, "global", None


# --- the checks of one function ---


@dataclass
class _Check:
    """An assertion, a ``raises`` block or a call to a checking function, and what guards it."""

    stmt: ast.stmt | ast.withitem
    blocks: tuple[str, ...]
    withs: tuple[str, ...]
    stops: Counter = field(default_factory=Counter)
    before: set[str] = field(default_factory=set)
    body: list[ast.stmt] | None = None

    @property
    def code(self) -> str:
        if isinstance(self.stmt, ast.withitem):
            return "with " + _code(self.stmt.context_expr)
        return _code(self.stmt)

    @property
    def names(self) -> tuple[set[str], set[str]]:
        """Names on the expected side of the check, and all the others."""
        if isinstance(self.stmt, ast.withitem):
            return _names(self.stmt.context_expr), set()
        test = self.stmt.test if isinstance(self.stmt, ast.Assert) else None
        if isinstance(test, ast.Compare) and len(test.ops) == 1:
            left, right = _names(test.left), _names(test.comparators[0])
            if isinstance(test.ops[0], (ast.In, ast.NotIn)):
                left, right = right, left
            return right, left - right
        return set(), _names(self.stmt)


class _Body:
    """The checks, bindings and calls of one function."""

    def __init__(self, unit: _Unit, checkers: set[str]) -> None:
        self.unit = unit
        self.node = unit.node
        self.checkers = checkers
        self.checks: list[_Check] = []
        self.calls = {
            _dotted(n) for s in self.node.body for n in ast.walk(s) if isinstance(n, ast.Call)
        }
        self._stops: list[tuple[int, tuple[str, ...], str]] = []
        self._called: list[tuple[int, set[str]]] = []
        self._position = 0
        self._pending: list[tuple[int, tuple[str, ...], int | None, _Check]] = []
        self._walk(self.node.body, (), (), (), None)
        for position, scope, loop, check in self._pending:
            check.before = set().union(*(c for p, c in self._called if p < position), set())
            check.stops = Counter(
                text
                for p, stop_scope, text in self._stops
                if scope[: len(stop_scope)] == stop_scope
                and (p < position or (loop is not None and p >= loop))
            )
        self.bound = self._bindings()
        self.mutated = self._mutations()

    def _is_checking_call(self, stmt: ast.stmt) -> bool:
        if not isinstance(stmt, ast.Expr):
            return False
        value = stmt.value.value if isinstance(stmt.value, ast.Await) else stmt.value
        if not isinstance(value, ast.Call):
            return False
        last = _dotted(value).rsplit(".", 1)[-1]
        return bool(_ASSERT_CALL_RE.match(last)) or last in self.checkers

    def _add(self, stmt, blocks, withs, scope, loop, body=None) -> None:
        check = _Check(stmt, blocks, withs, body=body)
        self.checks.append(check)
        self._pending.append((self._position, scope, loop, check))

    def _walk(self, body, blocks, withs, scope, loop) -> None:
        for stmt in body:
            self._position += 1
            here = self._position
            if isinstance(stmt, (*_FUNCTIONS, ast.ClassDef)):
                inner = f"def {stmt.name}"
                self._walk(stmt.body, (*blocks, inner), withs, (*scope, inner), None)
                continue
            if isinstance(stmt, ast.Assert) or self._is_checking_call(stmt):
                self._add(stmt, blocks, withs, scope, loop)
            self._note_stop(stmt, blocks, scope)
            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                inner_blocks, inner_withs = blocks, withs
                for item in stmt.items:
                    called = _dotted(item.context_expr)
                    if _RAISES_RE.search(called):
                        self._add(item, inner_blocks, inner_withs, scope, loop, stmt.body)
                        inner_blocks = (*inner_blocks, f"raises {_dump(item.context_expr)}")
                    else:
                        inner_withs = (*inner_withs, called)
                self._note_calls(here, stmt.items)
                self._walk(stmt.body, inner_blocks, inner_withs, scope, loop)
                continue
            parts = _blocks(stmt)
            if not parts:
                self._note_calls(here, [stmt])
                continue
            looped = isinstance(stmt, (ast.For, ast.AsyncFor, ast.While))
            inner_loop = here if looped and loop is None else loop
            for label, part in parts:
                self._walk(part, (*blocks, label), withs, scope, inner_loop)

    def _note_calls(self, position: int, nodes: list) -> None:
        self._called.append((position, set().union(*(_callees(n) for n in nodes))))

    def _note_stop(self, stmt: ast.stmt, blocks, scope) -> None:
        """Remember statements that can end the function, or a loop, before a later check."""
        text = ""
        if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
            text = _dump(stmt)
        else:
            own = _header(stmt) if _blocks(stmt) else [stmt, *_own_nodes(stmt)]
            if any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in own):
                text = "yield"
            for node in own:
                if isinstance(node, ast.Call) and _STOP_CALL_RE.search(_dotted(node)):
                    text = _dump(node)
        if text:
            self._stops.append((self._position, scope, " ".join((*blocks, text))))

    def _bindings(self) -> dict[str, list[tuple[str, ast.AST | None]]]:
        bound: dict[str, list[tuple[str, ast.AST | None]]] = {}
        args = self.node.args
        positional = [*args.posonlyargs, *args.args]
        defaults = dict(
            zip([a.arg for a in positional][::-1], args.defaults[::-1], strict=False)
        ) | {a.arg: d for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True)}
        extra = [a for a in (args.vararg, args.kwarg) if a]
        for arg in [*positional, *args.kwonlyargs, *extra]:
            bound[arg.arg] = [("param", defaults.get(arg.arg))]
        for stmt in self.node.body:
            for node in ast.walk(stmt):
                for name, kind, value in _bindings_of(node):
                    bound.setdefault(name, []).append((kind, value))
        return bound

    def _mutations(self) -> dict[str, Counter]:
        """Return the statements that change an object in place, by the name of the object."""
        found: dict[str, Counter] = {}
        for stmt in self.node.body:
            for node in ast.walk(stmt):
                roots: list[str] = []
                if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
                    targets = getattr(node, "targets", None) or [node.target]
                    for t in targets:
                        for part in t.elts if isinstance(t, (ast.Tuple, ast.List)) else [t]:
                            if isinstance(part, (ast.Attribute, ast.Subscript)):
                                roots.append(_root(part))
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Attribute) and node.func.attr in _MUTATORS:
                        roots.append(_root(node.func))
                    elif _dotted(node).split(".")[-1] in ("setattr", "delattr") and node.args:
                        roots.append(_root(node.args[0]))
                for root in filter(None, roots):
                    found.setdefault(root, Counter())[_code(node)] += 1
        return found

    def only_expected(self, name: str) -> bool:
        """Return True if *name* is set once and only used as ``assert ... == name``."""
        if len(self.bound.get(name, [])) != 1 or name in self.mutated:
            return False
        return _only_expected(self.node, name)

    def replaced(self) -> set[str]:
        """Return the last part of each name that the function patches."""
        found = set()
        for part in (*self.node.decorator_list, *self.node.body):
            for node in ast.walk(part):
                if isinstance(node, ast.Call) and _REPLACE_RE.search(_dotted(node)):
                    for arg in (*node.args[:2], *(k.value for k in node.keywords)):
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            found.add(arg.value.rsplit(".", 1)[-1])
        return found

    def sources(self, names: set[str]) -> tuple[set[str], set[str]]:
        """Return the calls whose results reach *names*, and every name on the way."""
        calls: set[str] = set()
        seen: set[str] = set()
        todo = list(names)
        while todo:
            name = todo.pop()
            if name in seen:
                continue
            seen.add(name)
            for _, value in self.bound.get(name, []):
                if value is not None and not isinstance(value, (*_FUNCTIONS, ast.ClassDef)):
                    calls |= _callees(value)
                    todo += _names(value)
        return calls, seen


def _only_expected(tree: ast.AST, name: str) -> bool:
    uses = sum(
        isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load)
        for n in ast.walk(tree)
    )
    expected = sum(
        isinstance(n, ast.Assert)
        and isinstance(n.test, ast.Compare)
        and [type(op) for op in n.test.ops] == [ast.Eq]
        and isinstance(n.test.comparators[0], ast.Name)
        and n.test.comparators[0].id == name
        for n in ast.walk(tree)
    )
    return uses > 0 and uses == expected


# --- parametrize ---

_FIXTURE_PARAM = "request.param"


def _parametrize(decorator: ast.AST) -> tuple[list[str], ast.AST, str] | None:
    """Return the argument names, the values and any other options of a parametrize mark.

    A fixture with ``params`` counts too: its tests run once for each of them.
    """
    if not isinstance(decorator, ast.Call):
        return None
    options = {k.arg: k.value for k in decorator.keywords}
    if _dotted(decorator).endswith("fixture") and "params" in options:
        return [_FIXTURE_PARAM], options["params"], ""
    if not _dotted(decorator).endswith("parametrize"):
        return None
    args = list(decorator.args)
    names = args[0] if args else options.get("argnames")
    values = args[1] if len(args) > 1 else options.get("argvalues")
    if names is None or values is None:
        return None
    if isinstance(names, ast.Constant) and isinstance(names.value, str):
        parsed = [n.strip() for n in names.value.split(",") if n.strip()]
    elif isinstance(names, (ast.List, ast.Tuple)):
        parsed = [n.value for n in names.elts if isinstance(n, ast.Constant)]
    else:
        return None
    rest = {k: _dump(v) for k, v in options.items() if k not in ("argnames", "argvalues", "ids")}
    return parsed, values, repr(sorted(rest.items(), key=str))


def _cases(values: ast.AST, file: _File) -> list[ast.AST] | None:
    """Return the cases of a parametrize list, or None if they can't be read from the file."""
    if isinstance(values, ast.Name):
        bound = file.bound.get(values.id, [])
        if len(bound) != 1 or bound[0][0] != "value" or bound[0][1] is None:
            return None
        return _cases(bound[0][1], file)
    if not isinstance(values, (ast.List, ast.Tuple)):
        return None
    found: list[ast.AST] = []
    for item in values.elts:
        if isinstance(item, ast.Starred):
            inner = _cases(item.value, file)
            if inner is None:
                return None
            found += inner
        else:
            found.append(item)
    return found


def _row(case: ast.AST, names: list[str], wanted: list[str], file: _File) -> str | None:
    """Return the values that *case* gives to *wanted*, or None if it is skipped or unclear."""
    if isinstance(case, ast.Call) and _dotted(case).split(".")[-1] == "param":
        if file.skip_mentions(case):
            return None
        cells = list(case.args)
    elif len(names) == 1:
        cells = [case]
    elif isinstance(case, (ast.Tuple, ast.List)):
        cells = list(case.elts)
    else:
        return None
    if len(cells) != len(names):
        return None
    return "|".join(_dump(cells[names.index(name)]) for name in wanted)


# --- the comparison ---


class _Comparison:
    def __init__(self, path: str, old: _File, new: _File) -> None:
        self.path = path
        self.old = old
        self.new = new
        self.report = IntegrityReport()
        self._module_names: set[str] = set()
        self._feeds: set[str] = set()

    def violation(self, name: str, reason: str, code: str = "") -> None:
        finding = Finding(self.path, name, reason, code)
        if finding not in self.report.violations:
            self.report.violations.append(finding)

    def change(self, name: str, reason: str, code: str = "") -> None:
        self.report.changes.append(Finding(self.path, name, reason, code))

    def run(self) -> IntegrityReport:
        old_checkers = self._checkers(self.old)
        new_checkers = self._checkers(self.new) | old_checkers
        old = {k: _Body(u, old_checkers) for k, u in self.old.units.items()}
        new = {k: _Body(u, new_checkers) for k, u in self.new.units.items()}
        self._feeds = {
            name
            for body in old.values()
            for check in body.checks
            for name in body.sources(set().union(*check.names))[1]
        }
        self._compare_module()
        self._compare_classes()

        old_names = {k[0] for k in old}
        added = [b for k, b in new.items() if k[0] not in old_names]
        gone = [b for k, b in old.items() if k not in new]
        matches = {
            id(before): [after for after in added if self._is_rename(before, after)]
            for before in gone
        }
        taken = Counter(id(m) for found in matches.values() for m in found)
        renamed: set[int] = set()
        for before in gone:
            found = matches[id(before)]
            if len(found) == 1 and taken[id(found[0])] == 1:
                renamed.add(id(found[0]))
                self._check_module_names(before)
                self._compare_cases(before, found[0])
                self._compare_checks(before, found[0])
                self._report_rename(before, found[0])
            else:
                self._report_gone(before, new, len(found))
        for key, before in old.items():
            if key in new:
                self._compare_unit(before, new[key])
        for body in added:
            if id(body) not in renamed:
                self._check_added(body)
        flagged = {v.name for v in self.report.violations}
        self.report.changes = [
            c for c in self.report.changes if c.name not in flagged or not c.name
        ]
        return self.report

    @staticmethod
    def _checkers(file: _File) -> set[str]:
        """Names of the functions that check something for a test, from this file or imported."""
        own = {
            u.node.name
            for u in file.units.values()
            if not u.is_test and any(isinstance(n, ast.Assert) for n in ast.walk(u.node))
        }
        return own | {
            name
            for name, values in file.bound.items()
            if _CHECK_CALL_RE.match(name) and any(_TEST_MODULE_RE.match(k) for k, _ in values)
        }

    def _only_prepares(self, name: str) -> bool:
        """Return True if *name* is a function of the old file that makes setup calls only."""
        unit = self.old.units.get((name, ()))
        if unit is None:
            return False
        return all(_is_setup_call(c) for s in unit.node.body for c in _callees(s))

    # --- names and statements outside functions ---

    def _compare_module(self) -> None:
        old, new = self.old, self.new
        before = Counter(_dump(s) for s in old.loose)
        for stmt in new.loose:
            text = _dump(stmt)
            if before[text]:
                before[text] -= 1
                continue
            names = {name for name, _, _ in _bindings_of(stmt)}
            attributes = {t.attr for t in ast.walk(stmt) if isinstance(t, ast.Attribute)}
            if (names | attributes) & _COLLECTION_NAMES:
                self.violation("", "changes which tests are collected", _code(stmt))
            elif "pytestmark" in names:
                if new.skip_mentions(stmt):
                    self.violation("", "skips tests with a mark", _code(stmt))
                else:
                    self.change("", "mark for several tests changed", _code(stmt))
            elif "*" in names:
                self.violation("", "new star import can replace any name", _code(stmt))
            elif isinstance(stmt, ast.Raise):
                self.violation("", "can stop the file from loading", _code(stmt))
            elif _sets_part_of_an_object(stmt):
                self.violation("", "changes an object outside a test, effect unknown", _code(stmt))
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                self.violation("", "new call outside a test, effect unknown", _code(stmt))
        for text in before:
            if before[text] and text.startswith("Assert("):
                self.violation("", "assertion outside a test removed or changed")
        # Tests that write other tests to a file keep their checks in strings.
        lost = _test_lines(old.tree) - _test_lines(new.tree)
        for line in lost:
            self.violation("", "line of test code in a string removed or changed", line)
        calls = Counter(_dump(c) for c in old.outside_calls())
        for call in new.outside_calls():
            if calls[_dump(call)]:
                calls[_dump(call)] -= 1
            elif new.stops_or_changes_tests(call):
                self.violation("", "new call outside a test can skip or change tests", _code(call))
        self._compare_definitions()

    def _compare_definitions(self) -> None:
        """Flag tests that something else replaces, and list changed module-level values."""
        old, new = self.old, self.new
        contexts: dict[str, set] = {}
        for name, context in old.units:
            contexts.setdefault(name, set()).add(context)
        for name, context in new.units:
            if name in contexts and context not in contexts[name]:
                self.violation(name, "has a second definition under a condition")

        def kinds(file: _File, name: str) -> list[str]:
            return [kind for kind, _ in file.bound.get(name, [])]

        tests = {k[0] for k, u in old.units.items() if u.is_test} | set(old.classes)
        for name in sorted(tests):
            before, after = kinds(old, name), kinds(new, name)
            if not after:
                continue
            others = [k for k in after if k not in ("def", "class")]
            if after[-1:] != before[-1:] or len(others) > len(
                [k for k in before if k not in ("def", "class")]
            ):
                self.violation(name, "is replaced or deleted after its definition")
        for name, before in old.bound.items():
            after = new.bound.get(name, [])
            values = [_dump(v) for k, v in before if k.startswith("value")]
            now = [_dump(v) for k, v in after if k.startswith("value")]
            if values and now and values != now and not name.endswith("pytestmark"):
                self.change(name, "value outside the tests changed")

    def _compare_classes(self) -> None:
        for name, before in self.old.classes.items():
            after = self.new.classes.get(name)
            if after is None:
                continue
            has_tests = any(
                u.is_test and any(c is before for c in u.classes) for u in self.old.units.values()
            )
            if (has_tests or before.bases) and not {_dump(b) for b in before.bases} <= {
                _dump(b) for b in after.bases
            }:
                self.violation(name, "no longer inherits from the same classes")
            old_marks = {_dump(d) for d in before.decorator_list}
            for mark in after.decorator_list:
                if _dump(mark) in old_marks:
                    continue
                if self.new.skip_mentions(mark):
                    self.violation(name, "skips tests with a mark", _code(mark))
                elif not self._is_known_decorator(mark):
                    self.violation(name, "has a new decorator, effect unknown", _code(mark))
                else:
                    self.change(name, "class decorators changed", _code(mark))

    def _module_value_ok(self, name: str, expected: bool) -> bool:
        before, after = self.old.bound.get(name, []), self.new.bound.get(name, [])
        if [k for k, _ in before] != [k for k, _ in after]:
            return False
        for (_, a), (_, b) in zip(before, after, strict=True):
            if _dump(a) == _dump(b):
                continue
            if isinstance(a, _FUNCTIONS) and isinstance(b, _FUNCTIONS):
                # A function with assertions is compared like a test, so only look at others.
                if name in self._checkers(self.old):
                    continue
                return False
            if not (
                expected
                and _only_expected(self.old.tree, name)
                and _only_expected(self.new.tree, name)
                and _gained_keys(a, b)
            ):
                return False
        return True

    def _check_module_names(self, before: _Body) -> None:
        """Flag a module-level name that a check relies on and that now means something else."""
        for check in before.checks:
            expected, actual = check.names
            for name in sorted(expected | actual):
                if name in before.bound or name in self._module_names:
                    continue
                if name in _inputs(check.stmt) and (name, ()) in self.new.units:
                    continue  # builds an input, so it is setup
                if not self._module_value_ok(name, name in expected):
                    self._module_names.add(name)
                    self.violation(name, "is used in a check and was changed")

    # --- functions ---

    def _report_gone(self, before: _Body, new: dict, candidates: int) -> None:
        name = before.unit.name
        if any(k[0] == name for k in new):
            self.violation(name, "now depends on a condition or a different block")
        elif before.unit.is_test:
            more = f" ({candidates} tests could be its new name)" if candidates > 1 else ""
            self.violation(name, "test deleted, or renamed and changed" + more)
        elif before.checks or before.node.name.startswith("test_"):
            self.violation(name, "helper with checks deleted, or renamed and changed")

    def _is_rename(self, before: _Body, after: _Body) -> bool:
        a, b = before.node, after.node
        if before.unit.is_test and not after.unit.is_collected:
            return False
        if before.unit.is_test != after.unit.is_test or before.unit.context != after.unit.context:
            return False
        if not before.unit.is_test and not before.checks:
            return False
        outer = [[_dump(x) for x in (*c.bases, *c.decorator_list)] for c in before.unit.classes]
        if outer != [[_dump(x) for x in (*c.bases, *c.decorator_list)] for c in after.unit.classes]:
            return False
        same = type(a) is type(b) and _dump(a.args) == _dump(b.args)
        same = same and [_dump(d) for d in a.decorator_list] == [_dump(d) for d in b.decorator_list]
        return same and self._same_statements(a.body, b.body, before, after) is not None

    def _same_statements(self, old, new, before: _Body, after: _Body) -> set[str] | None:
        """Return the kinds of harmless edits between two statement lists, or None.

        Only added assertions, and dicts of expected values that gained keys, are harmless.
        """
        edits: set[str] = set()
        rest = list(old)
        for stmt in new:
            if rest and _dump(rest[0]) == _dump(stmt):
                rest.pop(0)
                continue
            if rest and _same_or_stronger(rest[0], stmt):
                rest.pop(0)
                edits.add("an expected value gained keys")
                continue
            if rest and self._expected_gained(rest[0], stmt, before, after):
                rest.pop(0)
                edits.add("an expected value gained keys")
                continue
            if rest and type(rest[0]) is type(stmt) and self._same_head(rest[0], stmt):
                inner: set[str] = set()
                for (_, a), (_, b) in zip(_blocks(rest[0]), _blocks(stmt), strict=True):
                    found = self._same_statements(a, b, before, after)
                    if found is None:
                        return None
                    inner |= found
                rest.pop(0)
                edits |= inner
                continue
            if isinstance(stmt, ast.Assert) and not any(
                isinstance(n, ast.NamedExpr) for n in ast.walk(stmt)
            ):
                edits.add("checks added")
                continue
            return None
        return None if rest else edits

    @staticmethod
    def _same_head(old: ast.stmt, new: ast.stmt) -> bool:
        a, b = _blocks(old), _blocks(new)
        if not a or [label for label, _ in a] != [label for label, _ in b]:
            return False
        if isinstance(old, (ast.With, ast.AsyncWith)):
            return [_dump(i) for i in old.items] == [_dump(i) for i in new.items]
        return True

    @staticmethod
    def _expected_gained(old, new, before: _Body, after: _Body) -> bool:
        if not (isinstance(old, ast.Assign) and isinstance(new, ast.Assign)):
            return False
        if [_dump(t) for t in old.targets] != [_dump(t) for t in new.targets]:
            return False
        if len(old.targets) != 1 or not isinstance(old.targets[0], ast.Name):
            return False
        name = old.targets[0].id
        return (
            before.only_expected(name)
            and after.only_expected(name)
            and _gained_keys(old.value, new.value)
        )

    def _report_rename(self, before: _Body, after: _Body) -> None:
        edits = self._same_statements(before.node.body, after.node.body, before, after) or set()
        reason = f"renamed to {_span(after.unit.name)}, every check kept"
        self.change(before.unit.name, "; ".join([reason, *sorted(edits)]))

    def _check_added(self, body: _Body) -> None:
        unit = body.unit
        if unit.node.name.startswith("pytest_"):
            self.violation(unit.name, "new pytest hook, which can change how tests run")
        elif not unit.is_test and self.new.skip_mentions(unit.node):
            self.violation(unit.name, "new function that can skip tests")
        elif any(
            _dotted(d).endswith("fixture")
            and any(
                k.arg == "autouse" and _dump(k.value) != "Constant(value=False)"
                for k in getattr(d, "keywords", [])
            )
            for d in unit.node.decorator_list
        ):
            self.change(unit.name, "new fixture that runs for every test in its scope")

    def _is_known_decorator(self, node: ast.AST) -> bool:
        return bool(_KNOWN_DECORATOR_RE.match(_dotted(node)))

    def _compare_unit(self, before: _Body, after: _Body) -> None:
        unit, name = before.unit, before.unit.name
        if _dump(before.node) == _dump(after.node):
            if unit.is_collected and not after.unit.is_collected:
                self.violation(name, "is no longer collected as a test")
            # The code around an unchanged test can still change what its checks mean.
            self._check_module_names(before)
            self._compare_cases(before, after)
            self._compare_checks(before, after)
            return
        count = len(self.report.violations)
        if not unit.is_test and name in self._feeds:
            lost = {c for c in before.calls - after.calls if not _SETUP_CALL_RE.search(c)}
            if lost:
                self.violation(name, "feeds a check and no longer calls", ", ".join(sorted(lost)))
        if unit.is_collected and not after.unit.is_collected:
            self.violation(name, "is no longer collected as a test")
        if unit.node.name.startswith("pytest_"):
            self.violation(name, "pytest hook changed, which can change how tests run")
        more_skips = Counter(self.new.skip_mentions(after.node))
        more_skips -= Counter(self.old.skip_mentions(before.node))
        if more_skips:
            self.violation(name, "can now be skipped or expected to fail", ", ".join(more_skips))
        opaque = {c for c in after.calls - before.calls if _OPAQUE_CALL_RE.search(c)}
        opaque |= {
            _code(n)
            for n in ast.walk(after.node)
            if isinstance(n, ast.Call)
            and _dotted(n) == "getattr"
            and n.args
            and self.new.is_test_library(n.args[0])
            and "getattr" not in before.calls
        }
        if opaque:
            self.violation(name, "has a new call, effect unknown", ", ".join(sorted(opaque)))
        self._compare_kind(before, after)
        self._compare_decorators(before, after)
        self._check_module_names(before)
        self._compare_cases(before, after)
        self._compare_checks(before, after)
        if len(self.report.violations) == count:
            self._report_change(before, after)

    def _report_change(self, before: _Body, after: _Body) -> None:
        a, b = before.node, after.node
        edits = self._same_statements(a.body, b.body, before, after)
        parts = []
        if _dump(a.args) != _dump(b.args):
            parts.append("parameters changed")
        if [_dump(d) for d in a.decorator_list] != [_dump(d) for d in b.decorator_list]:
            parts.append("decorators changed")
        if edits is None:
            parts.append("setup changed" if before.checks or before.unit.is_test else "changed")
        elif "an expected value gained keys" in edits:
            parts.append("an expected value gained keys")
        if not parts:
            return
        if before.checks:
            parts.append("every check kept")
        elif not before.unit.is_test:
            parts.insert(0, "helper or fixture without checks")
        self.change(before.unit.name, ", ".join(parts))

    def _compare_kind(self, before: _Body, after: _Body) -> None:
        if not before.unit.is_test or not isinstance(after.node, ast.AsyncFunctionDef):
            return

        def marked(file: _File, unit: _Unit) -> bool:
            marks = [
                *unit.node.decorator_list,
                *(d for c in unit.classes for d in c.decorator_list),
            ]
            marks += [
                v for n, b in file.bound.items() for _, v in b if n.endswith("pytestmark") and v
            ]
            return any(
                _ASYNC_MARK_RE.search(_dotted(n))
                for m in marks
                for n in ast.walk(m)
                if isinstance(n, (ast.Attribute, ast.Call))
            )

        was_async = isinstance(before.node, ast.AsyncFunctionDef)
        now = marked(self.new, after.unit)
        if (not was_async and not now) or (was_async and marked(self.old, before.unit) and not now):
            self.violation(before.unit.name, "is async without a mark that runs it")

    def _compare_decorators(self, before: _Body, after: _Body) -> None:
        old = Counter(_dump(d) for d in before.node.decorator_list)
        for mark in after.node.decorator_list:
            if old[_dump(mark)]:
                old[_dump(mark)] -= 1
            elif before.unit.is_test and not self._is_known_decorator(mark):
                self.violation(before.unit.name, "has a new decorator, effect unknown", _code(mark))

    def _compare_cases(self, before: _Body, after: _Body) -> None:
        """Flag a parametrize case that was removed or changed."""
        name = before.unit.name

        def marks(body: _Body) -> list:
            nodes = [*body.node.decorator_list]
            nodes += [d for c in body.unit.classes for d in c.decorator_list]
            return [p for p in map(_parametrize, nodes) if p]

        new = marks(after)
        for _, values, _ in new:
            if _cases(values, self.new) == []:
                self.violation(name, "has no parametrize cases left", _code(values))
        for names, values, options in marks(before):
            match = next((p for p in new if set(p[0]) & set(names)), None)
            if match is None:
                # If the whole mark went, the checks that used its names are compared instead.
                if names == [_FIXTURE_PARAM]:
                    self.violation(name, "fixture no longer runs for each of its params")
                continue
            kept = [n for n in names if n in match[0]]
            cases, now = _cases(values, self.old), _cases(match[1], self.new)
            if cases is None or now is None:
                resolved = (_dump(values), names) == (_dump(match[1]), match[0])
                changed = any(
                    not self._module_value_ok(n, False)
                    for n in _names(values)
                    if n in self.old.bound
                )
                if not resolved or changed:
                    self.violation(name, "parametrize cases changed", _code(match[1]))
            else:
                left = Counter(_row(c, match[0], kept, self.new) for c in now)
                for case in cases:
                    row = _row(case, names, kept, self.old)
                    if row is None and _dump(case) in {_dump(c) for c in now}:
                        continue
                    if row is None or not left[row]:
                        self.violation(name, "parametrize case removed or changed", _code(case))
                    else:
                        left[row] -= 1
            if options != match[2]:
                self.violation(name, "parametrize options changed")

    def _compare_checks(self, before: _Body, after: _Body) -> None:
        name = before.unit.name
        start = 0
        for check in before.checks:
            problem = ""
            for i in range(start, len(after.checks)):
                candidate = after.checks[i]
                if not self._same_check(check, candidate):
                    continue
                found = self._problem(check, candidate, before, after)
                if not found:
                    start, problem = i + 1, ""
                    break
                problem = problem or found
            else:
                self.violation(name, problem or self._why_lost(check, after, start), check.code)
        lost = {
            c
            for c in before.calls - after.calls
            if not _is_setup_call(c)
            and c.split(".")[-1] not in before.checkers
            and not self._only_prepares(c)
        }
        if lost and before.checks and not any(f.name == name for f in self.report.violations):
            self.violation(name, "no longer calls", ", ".join(sorted(lost)))

    @staticmethod
    def _same_check(old: _Check, new: _Check) -> bool:
        if isinstance(old.stmt, ast.withitem) or isinstance(new.stmt, ast.withitem):
            return type(old.stmt) is type(new.stmt) and _dump(old.stmt.context_expr) == _dump(
                new.stmt.context_expr
            )
        return _same_or_stronger(old.stmt, new.stmt)

    @staticmethod
    def _why_lost(check: _Check, after: _Body, start: int) -> str:
        if any(_Comparison._same_check(check, c) for c in after.checks[:start]):
            return "check moved before another one"
        if isinstance(check.stmt, ast.Assert) and isinstance(check.stmt.test, ast.Compare):
            left = _dump(check.stmt.test.left)
            for other in after.checks:
                test = getattr(other.stmt, "test", None)
                if isinstance(test, ast.Compare) and _dump(test.left) == left:
                    return f"check changed to {_span(other.code)}, was"
        return "check removed or changed"

    def _problem(self, old: _Check, new: _Check, before: _Body, after: _Body) -> str:
        """Return why *new* may be weaker than *old* although it reads the same."""
        if old.blocks != new.blocks:
            return "check moved into or out of a condition, loop or try"
        gained = Counter(new.withs) - Counter(old.withs)
        if any(not _HARMLESS_WITH_RE.search(w) for w in gained):
            return "check moved into a `with` block, effect unknown"
        if new.stops - old.stops:
            return "test can now end before the check"
        if old.body is not None and new.body is not None:
            called = set().union(*(_callees(s) for s in old.body))
            if not called <= set().union(*(_callees(s) for s in new.body)):
                return "different code is expected to raise"
            stops = [
                Counter(_dump(n) for s in body for n in ast.walk(s) if isinstance(n, ast.Raise))
                for body in (old.body, new.body)
            ]
            if stops[1] - stops[0]:
                return "different code is expected to raise"
        moved = {c for c in old.before - new.before if c in after.calls}
        if any(not _is_setup_call(c) for c in moved):
            return "check now runs before the code it checked"
        expected, actual = old.names
        for name in sorted(expected | actual):
            if not self._binding_ok(name, name in expected, before, after):
                return f"`{name}` is set differently before the check"
            if after.mutated.get(name, Counter()) - before.mutated.get(name, Counter()):
                return f"`{name}` is changed before the check"
        calls, reached = before.sources(expected | actual)
        if not calls <= after.sources(expected | actual)[0]:
            return "checked value no longer comes from the same calls"
        for name in sorted(reached):
            if name not in before.bound and name in after.bound:
                return f"`{name}` is set differently before the check"
            if name not in before.bound and self._is_rebound(name):
                return f"`{name}` now means something else in this file"
        node = old.stmt.context_expr if isinstance(old.stmt, ast.withitem) else old.stmt
        within = _callees(node).union(*(_callees(s) for s in old.body or []))
        used = {c.rsplit(".", 1)[-1] for c in calls | within}
        for name in sorted((after.replaced() - before.replaced()) & used):
            return f"{_span(name)} is now replaced, and the checked value comes from it"
        return ""

    def _is_rebound(self, name: str) -> bool:
        """Return True if an imported or undefined name now has another meaning in the file."""
        before = [kind for kind, _ in self.old.bound.get(name, [])]
        after = [kind for kind, _ in self.new.bound.get(name, [])]
        if not before:
            return any(not kind.startswith("import ") for kind in after)
        return before[-1].startswith("import ") and after[-1:] != before[-1:]

    @staticmethod
    def _binding_ok(name: str, expected: bool, before: _Body, after: _Body) -> bool:
        a, b = before.bound.get(name, []), after.bound.get(name, [])
        if [k for k, _ in a] != [k for k, _ in b]:
            return False
        for (kind, old), (_, new) in zip(a, b, strict=True):
            if _dump(old) == _dump(new):
                continue
            if kind == "def" or old is None or new is None:
                return False
            if expected:
                if not (
                    before.only_expected(name)
                    and after.only_expected(name)
                    and _gained_keys(old, new)
                ):
                    return False
            elif _skeleton(old) != _skeleton(new):
                return False
        return True


def compare_test_files(old: str | bytes, new: str | bytes, path: str) -> IntegrityReport:
    """Compare two versions of a Python test file.

    Raises SyntaxError or ValueError if either version can't be parsed.
    """
    return _Comparison(path, _File(ast.parse(old)), _File(ast.parse(new))).run()


def tests_in(source: str | bytes) -> list[str]:
    """Return the names of the tests in a Python file."""
    return [unit.name for unit in _File(ast.parse(source)).units.values() if unit.is_test]


def is_collected_file(path: str) -> bool:
    """Return True if pytest collects tests from a file with this name by default."""
    name = PurePosixPath(path).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


# --- pytest options ---

# The files in which pytest looks for `addopts`.
PYTEST_FILES = {
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
}
_LEAVE_OUT_OPTIONS = {"--deselect", "--ignore", "--ignore-glob"}
_COLLECT_ONLY_OPTIONS = {"--collect-only", "--collectonly", "--co"}
# `-k` or `-m`, also behind other short options (`-qm slow`), but not in the value of one, such as
# `-rk`. `-n` is from pytest-xdist.
_SHORT_OPTION_RE = re.compile(r"-[^-=cnoprWkm]*([km])(.*)", re.DOTALL)


def _addopts(source: bytes, name: str) -> list[str]:
    """Return the arguments in `addopts` of a config file. Raises an error if it isn't valid."""
    text = source.decode()
    if name.endswith(".toml"):
        config = tomllib.loads(text)
        if name == "pyproject.toml":
            native = config.get("tool", {}).get("pytest", {})
            tables = [native, native.get("ini_options", {})]
        else:
            tables = [config.get("pytest", {})]
        values = [table.get("addopts", "") for table in tables]
    else:
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform = str
        # As in pytest, a comment behind the section isn't part of its name, also if it has a `]`.
        parser.SECTCRE = re.compile(r"\[(?P<header>[^#;]+)\]")
        parser.read_string("\n".join(text.splitlines()))
        section = "tool:pytest" if name == "setup.cfg" else "pytest"
        values = [parser.get(section, "addopts", fallback="")]
    args = []
    for value in values:
        args += map(str, value) if isinstance(value, list) else shlex.split(str(value))
    return args


def _leave_out_options(args: list[str]) -> Iterator[str]:
    """Yield each option that leaves tests out, always in the form `--option value`."""
    rest = iter(args)
    for arg in rest:
        name, has_value, value = arg.partition("=")
        if name in _LEAVE_OUT_OPTIONS:
            yield shlex.join([name, value if has_value else next(rest, "")])
        elif arg in _COLLECT_ONLY_OPTIONS or arg.startswith("@"):  # @file: more options are there
            yield shlex.join([arg])
        elif match := _SHORT_OPTION_RE.fullmatch(arg):
            value = match[2].removeprefix("=") if match[2] else next(rest, "")
            yield shlex.join([f"-{match[1]}", value])


def compare_pytest_options(files: list[tuple[str, bytes | None, bytes | None]]) -> list[Finding]:
    """Return the violations in the changed config files, given as (path, old, new).

    An option that moved from one of the files to another isn't new. None is a missing file.
    """
    findings: list[Finding] = []
    before: Counter[str] = Counter()
    after: list[tuple[str, str]] = []
    for path, *versions in files:
        found: list[list[str] | None] = []
        for source in versions:
            try:
                args = _addopts(source or b"", PurePosixPath(path).name)
                found.append(list(_leave_out_options(args)))
            # AttributeError: a value where pytest needs a table.
            except (ValueError, AttributeError, RecursionError, configparser.Error):
                found.append(None)
        old, new = found
        before.update(old or [])
        after += [(path, option) for option in new or []]
        if new is None and old is not None:
            reason = "can't be parsed, so its pytest options can't be compared"
            findings.append(Finding(path, "", reason))
    for path, option in after:
        if before[option]:
            before[option] -= 1
        else:
            findings.append(Finding(path, "", "new pytest option that can leave tests out", option))
    return findings


# --- the PR comment ---

_MAX_LISTED = 40


def _span(text: str, limit: int = 160) -> str:
    """Return *text* as inline code, so nothing in it is a mention, a link or formatting."""
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    fence = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _entry(finding: Finding) -> str:
    where = _span(finding.file) + (f" {_span(finding.name)}" if finding.name else "")
    return f"- {where}: {finding.reason}" + (f": {_span(finding.code)}" if finding.code else "")


def build_integrity_comment(report: IntegrityReport) -> str:
    """Build the PR comment that lists every violation and change."""
    parts = []
    for findings, heading in (
        (
            report.violations,
            "**Test guard: needs a person.** These edits weaken a test, or may do so. "
            "`needs-human` is added and auto-merge is skipped.",
        ),
        (
            report.changes,
            "**Test guard: changed tests.** Every check is still there. This is for "
            "information and blocks nothing.",
        ),
    ):
        if findings:
            lines = [_entry(f) for f in findings[:_MAX_LISTED]]
            if len(findings) > _MAX_LISTED:
                lines.append(f"- and {len(findings) - _MAX_LISTED} more")
            parts.append(heading + "\n\n" + "\n".join(lines))
    return "\n\n".join(parts)

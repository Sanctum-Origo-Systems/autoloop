"""Every `gh` command in the code is answered for GitLab, or named as not available there.

So whoever adds a `gh` command, an option or a field for GitHub notices that GitLab needs an answer
too. This reads the source. The numbers, names and texts in the commands are made up.
"""

import ast
import functools
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from autoloop import gitlab, review_queue
from autoloop.shell import run_shell
from tests import gh_net

SOURCE = Path(gitlab.__file__).parent
NUMBER, TEXT, REPO = "1", "x", "acme/widget"
UNKNOWN = "\0"  # and the code, for a part of a list that the reader can't find out

# What comes from the caller, so that the reader can't know it.
FROM_THE_CALLER = {
    "attack.py:_change_label": "`--add-label` or `--remove-label`",
    "create_issue.py:create_issues_from_spec": "the number of the issue that was just created",
    "jev_log.py:_gh_pr_json": "fields for `jev-report`, which doesn't work with GitLab",
}


# --- Reading the source ---


class Module:
    """A file, and what the lists in it consist of."""

    def __init__(self, name: str, source: str):
        self.name, self.tree = name, ast.parse(source)
        self.parents = {c: p for p in ast.walk(self.tree) for c in ast.iter_child_nodes(p)}
        nodes = [n for n in ast.walk(self.tree) if isinstance(n, ast.FunctionDef)]
        self.functions = {node.name: node for node in nodes}
        self.constants: Module | None = None  # all files as one, for `other_module.CONSTANT`

    def scope(self, node: ast.AST) -> ast.AST:
        """Return the function that *node* is in, or the module."""
        while node in self.parents:
            node = self.parents[node]
            if isinstance(node, ast.FunctionDef):
                break
        return node

    @functools.cached_property
    def _changes(self) -> dict[tuple[ast.AST, str], list[tuple[ast.AST, ast.expr]]]:
        """Each `name = ...`, `name += ...` and `name.append(...)`, by function and name."""
        found = {}
        for node in ast.walk(self.tree):
            targets, value = [], getattr(node, "value", None)
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                targets = [node.target]
            elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "append":
                targets, value = [node.func.value], ast.List(node.args)
            for target in targets if value else []:
                if isinstance(target, ast.Name):
                    found.setdefault((self.scope(node), target.id), []).append((node, value))
        for changes in found.values():
            changes.sort(key=lambda change: change[0].lineno)
        return found

    def _look_up(self, name: ast.Name) -> list[ast.expr]:
        """Return what the variable is or gets, in the order of the code."""
        scope = self.scope(name)
        while (scope, name.id) not in self._changes:
            if scope is self.tree or name.id in _parameters(scope):
                return []
            scope = self.scope(scope)
        values = [value for _, value in self._changes[scope, name.id]]
        # As in `x = [*x, 1]`: only what x was before.
        own = [n for n, value in enumerate(values) if name in ast.walk(value)]
        return values[: own[0]] if own else values

    def text(self, node: ast.expr) -> str:
        """Return the text of an expression, with made-up parts where the code has variables."""
        code = ast.unparse(node)
        if isinstance(node, ast.Constant):
            return str(node.value)
        if isinstance(node, ast.FormattedValue):
            name = ast.unparse(node.value)
            is_text = name.isupper() or name.endswith("repo")
            return self.text(node.value) if is_text else NUMBER
        if isinstance(node, ast.JoinedStr):
            return "".join(map(self.text, node.values))
        if isinstance(node, ast.BinOp):
            return self.text(node.left) + self.text(node.right)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "str":
            return NUMBER
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "','.join":
            return ",".join(self.list(node.args[0]))
        if code.endswith("repo"):
            return REPO
        if isinstance(node, ast.Name) and (values := self._look_up(node)):
            return self.text(values[0])
        return TEXT

    def list(self, node: ast.expr) -> list[str]:
        """Return the texts in a list."""
        if isinstance(node, (ast.List, ast.Tuple)):
            parts = (
                self.list(e.value) if isinstance(e, ast.Starred) else [self.text(e)]
                for e in node.elts
            )
            return sum(parts, [])
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self.list(node.left) + self.list(node.right)
        if isinstance(node, ast.IfExp):  # both, because either can be asked
            return self.list(node.body) + self.list(node.orelse)
        if isinstance(node, ast.Call) and ast.unparse(node.func) in ("list", "tuple"):
            return self.list(node.args[0])
        if isinstance(node, ast.Call) and ast.unparse(node.func) in self.functions:
            function = self.functions[ast.unparse(node.func)]
            returned = [n.value for n in ast.walk(function) if isinstance(n, ast.Return)]
            return sum(map(self.list, returned), [])
        if isinstance(node, ast.Name) and (values := self._look_up(node)):
            return sum(map(self.list, values), [])
        if isinstance(node, ast.Attribute) and node.attr.isupper() and self.constants:
            name = ast.Name(node.attr)
            self.constants.parents[name] = self.constants.tree
            return self.constants.list(name)
        return [f"{UNKNOWN}{ast.unparse(node)}"]

    def commands(self) -> Iterator[tuple[ast.AST, list[str]]]:
        """Yield (node, words) for each list that starts with "gh"."""
        for node in ast.walk(self.tree):
            if not isinstance(node, (ast.List, ast.Tuple)) or not node.elts:
                continue
            if getattr(node.elts[0], "value", None) != "gh":
                continue
            whole = node
            while isinstance(self.parents[whole], ast.BinOp):
                whole = self.parents[whole]
            start = self.parents[whole]
            if isinstance(start, ast.Assign) and isinstance(start.targets[0], ast.Name):
                yield from ((node, words) for words in self._in_variable(start))
            else:
                yield node, self.list(whole)

    def _in_variable(self, start: ast.Assign) -> Iterator[list[str]]:
        """Yield the command that *start* puts in a variable, with what is added to it later."""
        scope, name = self.scope(start), start.targets[0].id
        changes = self._changes[scope, name]
        words = self.list(start.value)
        for node, value in changes[[node for node, _ in changes].index(start) + 1 :]:
            if isinstance(node, ast.Assign):
                break  # another command
            words += self.list(value)
        longer = [
            sum((self.list(ast.List([part])) for part in node.elts[1:]), [])
            for node in ast.walk(scope)
            if isinstance(node, (ast.List, ast.Tuple))
            and node.elts
            and ast.unparse(node.elts[0]) == f"*{name}"  # `[*command, "--body", text]`
        ]
        yield from ([*words, *rest] for rest in longer or [[]])


def _parameters(function: ast.FunctionDef) -> list[str]:
    return [node.arg for node in ast.walk(function.args) if isinstance(node, ast.arg)]


@dataclass(frozen=True)
class Call:
    place: str  # file:function
    args: tuple[str, ...]


def find_calls(sources: dict[str, str]) -> list[Call]:
    """Return every `gh` command. One that a function completes with `*args` is one per use."""
    modules = [Module(name, source) for name, source in sources.items()]
    everything = "\n".join(sources.values()).replace("from __future__", "from future")
    constants = Module("", everything)
    for module in modules:
        module.constants = constants
    todo = [(module, *command) for module in modules for command in module.commands()]
    calls = []
    while todo:
        module, node, words = todo.pop(0)
        scope = module.scope(node)
        name = getattr(scope, "name", "")
        rest = f"{UNKNOWN}{scope.args.vararg.arg}" if name and scope.args.vararg else None
        if rest in words:
            place, before = words.index(rest), len(scope.args.args)
            for user in modules:
                if user is not module and name in user.functions:
                    continue  # it has a function of its own with this name
                for use in ast.walk(user.tree):
                    if isinstance(use, ast.Call) and ast.unparse(use.func).split(".")[-1] == name:
                        given = sum((user.list(ast.List([a])) for a in use.args[before:]), [])
                        todo.append((user, use, [*words[:place], *given, *words[place + 1 :]]))
            continue
        # Some functions are for both kinds.
        kinds = ("issue", "pr") if words[1] == TEXT else (words[1],)
        calls += [Call(f"{module.name}:{name}", (kind, *words[2:])) for kind in kinds]
    return calls


@functools.cache
def _sources() -> dict[str, str]:
    paths = [path for path in sorted(SOURCE.glob("**/*.py")) if path.name != "gitlab.py"]
    return {path.name: path.read_text(encoding="utf-8") for path in paths}


@functools.cache
def _unknown() -> dict[str, set[str]]:
    """Return {part of a `gh` command that the layer doesn't know: where it is asked}."""
    found: dict[str, set[str]] = {}
    for call in find_calls(_sources()):
        parts = gitlab.find_unknown(list(call.args))
        parts += [word for word in call.args if word.startswith(UNKNOWN)]
        for part in parts if call.place not in FROM_THE_CALLER else []:
            found.setdefault(part, set()).add(call.place)
    return found


# --- The checks ---


def test_every_gh_command_is_answered_or_named_as_not_available():
    new = {part: places for part, places in _unknown().items() if part not in gitlab.NOT_ON_GITLAB}
    assert new == {}, (
        "GitLab has no answer for this. Add one to gitlab.py, or name it in NOT_ON_GITLAB if no "
        "command that works with GitLab asks for it."
    )


def test_what_is_named_as_not_available_is_still_asked():
    assert set(gitlab.NOT_ON_GITLAB) - set(_unknown()) == set()
    places = {call.place for call in find_calls(_sources())}
    assert set(FROM_THE_CALLER) - places == set()


def test_no_gh_command_is_overlooked():
    """Every "gh" in the code starts a list that was read, or is in one of these places."""
    others = {
        "repo_pr.py:_run",  # looks whether a command is one of gh
        "wait_for_git_lock",
    }
    found = set()
    for name, source in _sources().items():
        module = Module(name, source)
        read = {node.elts[0] for node, _ in module.commands() if hasattr(node, "elts")}
        for node in ast.walk(module.tree):
            if isinstance(node, ast.Constant) and node.value == "gh" and node not in read:
                found.add(f"{name}:{getattr(module.scope(node), 'name', '')}")
    assert found - others == set()


HELPER = """
def _gh(what, *args):
    return run(["gh", *args], timeout=5)
def ask(cfg, number):
    fields = ["number"]
    if number:
        fields.append("milestone")
    _gh("the list", "pr", "list", "--repo", cfg.repo, "--json", ",".join(fields))
"""


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('run(["gh", "issue", "lock", str(n), "--repo", repo])', "issue lock"),
        ('run(["gh", "pr", "view", str(n), "--repo", repo, "--json", "title,milestone"])', None),
        ('run(["gh", "pr", "list", "--repo", repo, "--search", q, "--json", "url"])', None),
        ('cmd = ["gh", "pr", "edit", "1", "--repo", repo]\ncmd += ["--milestone", m]', None),
        ('cmd = ["gh", "pr", "edit", "1", "--repo", repo]\nrun([*cmd, "--milestone", m])', None),
        ('run(["gh", "pr", "edit", "1", "--repo", repo] + ["--milestone", m])', None),
        ('run(["gh", "api", f"repos/{cfg.repo}/milestones"])', "api REPO/milestones"),
        ('run(["gh", "api", f"repos/{cfg.repo}/issues/{n}", "--jq", ".title"])', None),
        ('Q = "{ viewer { login } }"\nrun(["gh", "api", "graphql", "-f", f"query={Q}"])', None),
        (HELPER, "pr list --json milestone"),
    ],
)
def test_a_new_command_is_noticed(source, expected):
    [call] = find_calls({"new.py": source})
    [part] = gitlab.find_unknown(list(call.args))
    assert part not in gitlab.NOT_ON_GITLAB
    if expected:
        assert part == expected


# --- The commands that run in the tests ---


@pytest.mark.parametrize("is_replaced", [True, False])
@pytest.mark.parametrize(
    "source",
    [
        'cmd = ["gh"]\ncmd.extend(["issue", "lock", "1", "--repo", "a/b"])\nsubprocess.run(cmd)',
        'cmd = ["issue", "lock", "1", "--repo", "a/b"]\ncmd.insert(0, "gh")\nsubprocess.run(cmd)',
        'subprocess.run("gh issue lock 1 --repo a/b".split())',
        'subprocess.run("true; gh issue lock 1 --repo a/b", shell=True)',
        'run_shell("gh issue lock 1 --repo a/b", timeout=60)',
        'ask = run_gh\nask("issue", "lock", "1", "--repo", "a/b")',
        'subprocess.Popen(("gh", "issue", "lock", "1", "--repo", "a/b")).wait()',
        '(lambda c, **k: subprocess.run(c, **k))(["gh", "issue", "lock", "1", "--repo", "a/b"])',
    ],
)
def test_new_command_is_seen_when_it_runs(tmp_path, monkeypatch, source, is_replaced):
    """However it is put together, and with a stand-in for `gh` or for `subprocess.run`."""
    (tmp_path / "gh").symlink_to(shutil.which("true"))
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    if is_replaced:
        done = subprocess.CompletedProcess([], 0, "", "")
        monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: done)
    names = {"subprocess": subprocess, "run_gh": review_queue.run_gh, "run_shell": run_shell}

    exec(compile(source, str(SOURCE / "new.py"), "exec"), names)

    seen, gh_net.unknown = gh_net.unknown, set()
    assert {part.split(" (")[0] for part in seen} == {"gh issue lock"}


def test_known_commands_are_not_reported():
    source = 'run(["gh", "pr", "merge", "1"])\nrun(["gh", "issue", "edit", "1", "--repo", "a/b"])'
    exec(compile(source, str(SOURCE / "new.py"), "exec"), {"run": lambda command: None})
    assert gh_net.unknown == set()

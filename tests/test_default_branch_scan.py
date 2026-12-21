"""Regression scan: no hard-coded ``main`` in git/gh commands under src/autoloop."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from autoloop.config import FALLBACK_DEFAULT_BRANCH

SRC_DIR = Path(__file__).resolve().parent.parent / "src" / "autoloop"

# The only place "main" may be hard-coded: the fallback used when default_branch is empty
# and origin/HEAD detection fails. Keyed by (path relative to SRC_DIR, assigned name).
ALLOWLIST = frozenset({("config.py", "FALLBACK_DEFAULT_BRANCH")})

# Helpers that wrap git/gh, e.g. _git(cwd, *args), run_git(...), _gh_pr_json(...).
_GIT_HELPER = re.compile(r"_?(?:run_)?(?:git|gh)(?:_\w+)?")
_MAIN_ARGS = frozenset({"main", "--base=main"})


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _str_parts(node: ast.AST) -> list[ast.Constant]:
    """Return the literal string pieces of a str constant or f-string."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node]
    if isinstance(node, ast.JoinedStr):
        return [v for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
    return []


def _docstring_ids(tree: ast.Module) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def _allowed_ids(tree: ast.Module, rel_path: str) -> set[int]:
    """Return ids of every node inside an allowlisted fallback assignment in *rel_path*."""
    names = {name for path, name in ALLOWLIST if path == rel_path}
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in names for t in node.targets
        ):
            ids.update(id(n) for n in ast.walk(node.value))
    return ids


def _is_git_command(elts: list[ast.expr]) -> bool:
    first = elts[0] if elts else None
    return isinstance(first, ast.Constant) and first.value in ("git", "gh")


def _main_args(elts: list[ast.expr]) -> list[ast.Constant]:
    return [p for e in elts for p in _str_parts(e) if p.value in _MAIN_ARGS]


def scan_origin_main(source: str, rel_path: str) -> list[str]:
    """Return ``path:line`` for every 'origin/main' in a code string literal of *source*.

    Docstrings and comments are prose, not commands, and are not scanned.
    """
    tree = ast.parse(source)
    skip = _docstring_ids(tree) | _allowed_ids(tree, rel_path)
    hits = set()
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        for part in _str_parts(node):
            if id(part) not in skip and "origin/main" in part.value:
                hits.add(f"{rel_path}:{part.lineno}")
    return sorted(hits, key=lambda h: int(h.rsplit(":", 1)[1]))


def scan_main_args(source: str, rel_path: str) -> list[str]:
    """Return ``path:line`` for every "main" literal passed as a git/gh command argument.

    Covers ["git", ..., "main"] / ["gh", ..., "--base", "main"] lists and tuples, any list
    with "--base" followed by "main", and arguments to git/gh helper functions.
    """
    tree = ast.parse(source)
    skip = _allowed_ids(tree, rel_path)
    found: list[ast.Constant] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            if _is_git_command(node.elts):
                found.extend(_main_args(node.elts))
            for flag, value in zip(node.elts, node.elts[1:]):
                if isinstance(flag, ast.Constant) and flag.value == "--base":
                    found.extend(p for p in _str_parts(value) if p.value == "main")
        elif isinstance(node, ast.Call) and _GIT_HELPER.fullmatch(_call_name(node)):
            for arg in node.args:
                elts = arg.elts if isinstance(arg, (ast.List, ast.Tuple)) else [arg]
                found.extend(_main_args(elts))
    hits = {f"{rel_path}:{c.lineno}" for c in found if id(c) not in skip}
    return sorted(hits, key=lambda h: int(h.rsplit(":", 1)[1]))


def _scan_tree(scanner) -> list[str]:
    hits = []
    for path in sorted(SRC_DIR.rglob("*.py")):
        hits.extend(scanner(path.read_text(), path.relative_to(SRC_DIR).as_posix()))
    return hits


class TestSourceTree:
    def test_scans_some_files(self):
        assert len(list(SRC_DIR.rglob("*.py"))) > 5

    def test_no_origin_main(self):
        hits = _scan_tree(scan_origin_main)
        assert not hits, "hard-coded 'origin/main' (use default_branch_ref):\n" + "\n".join(hits)

    def test_no_main_in_git_or_gh_args(self):
        hits = _scan_tree(scan_main_args)
        assert not hits, 'hard-coded "main" in git/gh args (use default_branch_name):\n' + (
            "\n".join(hits)
        )


class TestScanner:
    @pytest.mark.parametrize(
        "snippet",
        [
            'subprocess.run(["git", "rebase", "origin/main"])',
            'x = f"{branch}..origin/main"',
            "REF = 'origin/main'",
        ],
    )
    def test_flags_origin_main(self, snippet):
        assert scan_origin_main(snippet, "prune.py") == ["prune.py:1"]

    def test_reports_file_and_line(self):
        source = 'import subprocess\n\n\nsubprocess.run(["git", "rebase", "origin/main"])\n'
        assert scan_origin_main(source, "fix_pr.py") == ["fix_pr.py:4"]
        source = 'import subprocess\n\nsubprocess.run(["git", "checkout", "main"])\n'
        assert scan_main_args(source, "fix_pr.py") == ["fix_pr.py:3"]

    def test_ignores_docstrings_and_comments(self):
        source = (
            'def f():\n    """Rebase on origin/main."""\n    # git checkout main\n    return 1\n'
        )
        assert scan_origin_main(source, "fix_pr.py") == []
        assert scan_main_args(source, "fix_pr.py") == []

    @pytest.mark.parametrize(
        "snippet",
        [
            "['git', 'checkout', 'main']",
            '("git", "fetch", "origin", "main")',
            '["gh", "pr", "create", "--base", "main"]',
            '["gh", "pr", "create", "--base=main"]',
            'args = ["pr", "create", "--base", "main"]',
            '_git(repo_dir, "checkout", "main")',
            '_git(["checkout", "main"], cwd)',
            'run_gh(["pr", "list", "--base", "main"])',
        ],
    )
    def test_flags_main_in_git_or_gh_args(self, snippet):
        assert scan_main_args(snippet, "prune.py") == ["prune.py:1"]

    @pytest.mark.parametrize(
        "snippet",
        [
            '["git", "checkout", default_branch_name(cfg)]',
            '["git", "rebase", default_branch_ref(cfg)]',
            'f"origin/{default_branch_name(cfg)}"',
            '["gh", "pr", "create", "--base", default_branch_name(cfg)]',
            '["git", "checkout", FALLBACK_DEFAULT_BRANCH]',
            'base = item.get("baseRefName") or FALLBACK_DEFAULT_BRANCH',
            "from autoloop.triage_issues import main as triage_main\ntriage_main(ctx)",
            '["git", "checkout", "maintenance"]',
        ],
    )
    def test_does_not_flag_helpers_or_fallback(self, snippet):
        assert scan_origin_main(snippet, "prune.py") == []
        assert scan_main_args(snippet, "prune.py") == []

    def test_fallback_definition_allowed_in_config(self):
        assert scan_origin_main('FALLBACK_DEFAULT_BRANCH = "origin/main"', "config.py") == []
        assert scan_main_args('FALLBACK_DEFAULT_BRANCH = ("git", "main")', "config.py") == []

    def test_other_lines_of_config_still_flagged(self):
        source = 'FALLBACK_DEFAULT_BRANCH = "main"\nREF = "origin/main"\n'
        assert scan_origin_main(source, "config.py") == ["config.py:2"]
        source = 'FALLBACK_DEFAULT_BRANCH = "main"\nrun(["git", "checkout", "main"])\n'
        assert scan_main_args(source, "config.py") == ["config.py:2"]


class TestAllowlist:
    def test_limited_to_single_fallback_definition(self):
        assert ALLOWLIST == {("config.py", "FALLBACK_DEFAULT_BRANCH")}

    def test_fallback_definition_exists(self):
        assert FALLBACK_DEFAULT_BRANCH == "main"
        tree = ast.parse((SRC_DIR / "config.py").read_text())
        assigned = {
            t.id
            for n in ast.walk(tree)
            if isinstance(n, ast.Assign)
            for t in n.targets
            if isinstance(t, ast.Name)
        }
        assert "FALLBACK_DEFAULT_BRANCH" in assigned

    @pytest.mark.parametrize(
        "rel_path", sorted(p.relative_to(SRC_DIR).as_posix() for p in SRC_DIR.rglob("*.py"))
    )
    def test_other_modules_not_allowlisted(self, rel_path):
        """Reintroducing a hard-coded reference anywhere (e.g. prune.py) must be caught."""
        source = (
            'FALLBACK_DEFAULT_BRANCH = "origin/main"\n'
            'subprocess.run(["git", "rebase", "origin/main"])\n'
            'subprocess.run(["git", "checkout", "main"])\n'
        )
        expected_origin = (
            [f"{rel_path}:2"]
            if rel_path == "config.py"
            else [
                f"{rel_path}:1",
                f"{rel_path}:2",
            ]
        )
        assert scan_origin_main(source, rel_path) == expected_origin
        assert scan_main_args(source, rel_path) == [f"{rel_path}:3"]

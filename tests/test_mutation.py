"""Tests for autoloop.mutation: diff hunk parsing, changed-line AST mutants, mutant runner."""

from __future__ import annotations

import ast
import os
import py_compile
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from autoloop import mutation, shell
from autoloop.config import AutoLoopConfig
from autoloop.mutation import (
    MODULE_PLACEHOLDER,
    Mutant,
    Survivor,
    collect_diff,
    generate_mutants,
    mutate_source,
    parse_diff_hunks,
    run_mutants,
)
from autoloop.shell import MemoryLimitExceeded, ShellResult


def _added_file_diff(path: str, source: str) -> str:
    """Build a unified diff that adds `source` as a new file at `path`."""
    lines = source.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    body = "".join(f"+{line}\n" for line in lines)
    return (
        f"diff --git a/{path} b/{path}\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n"
        f"{body}"
    )


def _write(repo: Path, path: str, source: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source)


def _changed_lines(original: str, mutated: str) -> list[int]:
    old = original.split("\n")
    new = mutated.split("\n")
    assert len(old) == len(new)
    return [i + 1 for i, (a, b) in enumerate(zip(old, new)) if a != b]


MULTI_FILE_DIFF = """\
diff --git a/src/app/core.py b/src/app/core.py
index 1234567..89abcde 100644
--- a/src/app/core.py
+++ b/src/app/core.py
@@ -1,4 +1,5 @@
 import os
+import sys

 def alpha():
     return 1
@@ -10,5 +11,6 @@ def beta():
     x = 1
-    y = 2
+    y = 3
+    z = 4
     return x


@@ -30,4 +32,2 @@ def gamma():
     a = 1
-    b = 2
-    c = 3
     return a
@@ -50,2 +50,4 @@ def delta():
     p = 1
+    q = 2
     return p
+# trailing
diff --git a/src/app/removed_only.py b/src/app/removed_only.py
index 1111111..2222222 100644
--- a/src/app/removed_only.py
+++ b/src/app/removed_only.py
@@ -5,2 +4,0 @@ def omega():
-    old = 1
-    older = 2
diff --git a/src/app/new.py b/src/app/new.py
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/src/app/new.py
@@ -0,0 +1,3 @@
+def fresh():
+    return 42
+
diff --git a/src/app/gone.py b/src/app/gone.py
deleted file mode 100644
index 4444444..0000000
--- a/src/app/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-def gone():
-    return 0
"""


class TestParseDiffHunks:
    def test_multi_file_multi_hunk(self):
        assert parse_diff_hunks(MULTI_FILE_DIFF) == {
            "src/app/core.py": [(2, 2), (12, 13), (51, 51), (53, 53)],
            "src/app/removed_only.py": [],
            "src/app/new.py": [(1, 3)],
        }

    def test_empty_diff(self):
        assert parse_diff_hunks("") == {}

    def test_added_line_resembling_header_is_hunk_content(self):
        diff = (
            "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1,2 @@\n a = 1\n+++ b = 2\n"
        )
        assert parse_diff_hunks(diff) == {"x.py": [(2, 2)]}

    def test_hunk_header_without_counts(self):
        diff = "--- a/x.py\n+++ b/x.py\n@@ -3 +3 @@\n-a = 1\n+a = 2\n"
        assert parse_diff_hunks(diff) == {"x.py": [(3, 3)]}

    def test_no_newline_marker_ignored(self):
        diff = (
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1 +1 @@\n"
            "-a = 1\n"
            "\\ No newline at end of file\n"
            "+a = 2\n"
            "\\ No newline at end of file\n"
        )
        assert parse_diff_hunks(diff) == {"x.py": [(1, 1)]}


def _fake_git(origin_head: str | None = None, diff_rc: int = 0):
    """Fake subprocess.run: answers origin/HEAD lookups, returns "diff text" for git diff."""

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "symbolic-ref"]:
            if origin_head is None:
                return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="not a symref")
            return subprocess.CompletedProcess(cmd, 0, stdout=f"origin/{origin_head}\n", stderr="")
        return subprocess.CompletedProcess(cmd, diff_rc, stdout="diff text", stderr="bad revision")

    return fake_run


class TestCollectDiff:
    def test_runs_git_diff_against_origin_main_merge_base(self, tmp_path):
        with patch.object(mutation.subprocess, "run", side_effect=_fake_git()) as run:
            assert collect_diff("feature", tmp_path) == "diff text"
        assert run.call_args.args[0] == ["git", "diff", "origin/main...feature"]
        assert run.call_args.kwargs["cwd"] == tmp_path

    def test_raises_on_git_failure(self):
        with patch.object(mutation.subprocess, "run", side_effect=_fake_git(diff_rc=128)):
            with pytest.raises(RuntimeError, match="bad revision"):
                collect_diff("missing")

    def test_diffs_against_configured_default_branch(self, tmp_path):
        cfg = AutoLoopConfig(default_branch="trunk")
        with patch.object(mutation.subprocess, "run", side_effect=_fake_git()) as run:
            collect_diff("feature", tmp_path, cfg)
        assert run.call_args.args[0] == ["git", "diff", "origin/trunk...feature"]

    def test_diffs_against_detected_origin_head(self, tmp_path):
        with patch.object(mutation.subprocess, "run", side_effect=_fake_git("trunk")) as run:
            collect_diff("feature", tmp_path)
        assert run.call_args.args[0] == ["git", "diff", "origin/trunk...feature"]

    def test_unset_config_without_origin_head_diffs_against_main(self, tmp_path):
        with patch.object(mutation.subprocess, "run", side_effect=_fake_git()) as run:
            collect_diff("feature", tmp_path, AutoLoopConfig(project_dir=str(tmp_path)))
        assert run.call_args.args[0] == ["git", "diff", "origin/main...feature"]

    def test_failure_message_names_resolved_base(self, tmp_path):
        cfg = AutoLoopConfig(default_branch="trunk")
        fake = _fake_git(diff_rc=128)
        with patch.object(mutation.subprocess, "run", side_effect=fake):
            with pytest.raises(RuntimeError, match=r"origin/trunk\.\.\.missing"):
                collect_diff("missing", tmp_path, cfg)

    def test_real_trunk_repo_returns_branch_diff(self, repo):
        """Regression (#604): a trunk-based repo diffs against origin/trunk, not origin/main."""
        _git(repo, "checkout", "-q", "-b", "trunk")
        _commit(repo)
        _git(repo, "update-ref", "refs/remotes/origin/trunk", "trunk")
        _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        _git(repo, "checkout", "-q", "-b", "feature")
        _write(repo, "calc.py", ADD_SRC.replace("a + b", "b + a"))
        _commit(repo)

        diff = collect_diff("feature", repo)

        assert list(parse_diff_hunks(diff)) == ["calc.py"]

    def test_no_hardcoded_origin_main_in_source(self):
        source = Path(mutation.__file__).read_text()
        assert "origin/main" not in source
        assert '"main"' not in source

    def test_ignores_commits_missing_from_stale_local_main(self, repo):
        """Regression (#585): commits on origin/main that local main lacks stay out of the diff."""
        _commit(repo)
        _git(repo, "checkout", "-q", "-b", "upstream")
        _write(repo, "autoloop/x.py", "X = 1\n")
        _write(repo, "tests/test_other.py", "def test_other():\n    assert True\n")
        _commit(repo)
        _git(repo, "update-ref", "refs/remotes/origin/main", "upstream")
        _git(repo, "checkout", "-q", "-B", "feature", "origin/main")
        _write(repo, "calc.py", ADD_SRC.replace("a + b", "b + a"))
        _commit(repo)

        diff = collect_diff("feature", repo)

        assert list(parse_diff_hunks(diff)) == ["calc.py"]
        assert "autoloop/x.py" not in diff
        assert "tests/test_other.py" not in diff


PARTIAL_SOURCE = """\
def checker(a, b):
    if a < b and a > 0:
        return 1
    return 0


def checker_changed(a, b):
    if a < b and a > 0:
        return 1
    return 0
"""


class TestChangedLinesOnly:
    def test_mutants_stay_within_changed_ranges(self):
        ranges = [(8, 9)]
        mutants = mutate_source("pkg/mod.py", PARTIAL_SOURCE, ranges)
        assert mutants
        for m in mutants:
            assert any(start <= m.line <= end for start, end in ranges)
        assert {m.function for m in mutants} == {"checker_changed"}

    def test_identical_constructs_on_unchanged_lines_not_mutated(self):
        mutants = mutate_source("pkg/mod.py", PARTIAL_SOURCE, [(8, 9)])
        assert not [m for m in mutants if m.line in (2, 3, 4)]
        assert not [m for m in mutants if m.function == "checker"]

    def test_generator_respects_diff_ranges(self, tmp_path):
        _write(tmp_path, "pkg/mod.py", PARTIAL_SOURCE)
        diff = (
            "diff --git a/pkg/mod.py b/pkg/mod.py\n"
            "--- a/pkg/mod.py\n"
            "+++ b/pkg/mod.py\n"
            "@@ -7,4 +7,4 @@\n"
            " def checker_changed(a, b):\n"
            "-    if a <= b:\n"
            "+    if a < b and a > 0:\n"
            "         return 1\n"
            "     return 0\n"
        )
        mutants, skipped = generate_mutants(diff, tmp_path)
        assert skipped == []
        assert mutants
        assert {m.line for m in mutants} == {8}


MUTATION_KINDS = [
    pytest.param("def f(a, b):\n    return a < b\n", 2, "`<` -> `>=`", id="comparison-flip"),
    pytest.param("def f(a, b):\n    return a == b\n", 2, "`==` -> `!=`", id="equality-flip"),
    pytest.param("def f(a, b):\n    return a and b\n", 2, "`and` -> `or`", id="bool-flip"),
    pytest.param("def f(a):\n    x = a + 5\n    return x\n", 2, "5 -> 6", id="const-plus-one"),
    pytest.param("def f(a):\n    x = a + 5\n    return x\n", 2, "5 -> 4", id="const-minus-one"),
    pytest.param("def f(a):\n    return a\n", 2, "return value -> None", id="return-swap"),
    pytest.param("def f():\n    return True\n", 2, "return value -> False", id="return-bool"),
    pytest.param(
        "def f(items):\n    items.append(1)\n    return items\n",
        2,
        "drop statement",
        id="statement-drop",
    ),
]


class TestMutationKinds:
    @pytest.mark.parametrize(("source", "line", "fragment"), MUTATION_KINDS)
    def test_kind_generated_on_changed_line(self, source, line, fragment):
        mutants = mutate_source("pkg/kinds.py", source, [(line, line)])
        matching = [m for m in mutants if fragment in m.description]
        assert matching, [m.description for m in mutants]
        for m in matching:
            assert m.line == line
            assert m.source != source
            ast.parse(m.source)
            assert _changed_lines(source, m.source) == [line]

    def test_all_mutants_parse_and_touch_only_their_line(self):
        source = (
            "def f(a, b, c):\n"
            "    if a <= b or not (b in c and c is not None):\n"
            "        total = a * 3 - 1\n"
            "        print(total)\n"
            "        return [total, -2]\n"
            "    return None\n"
        )
        mutants = mutate_source("pkg/kinds.py", source, [(1, 6)])
        assert len(mutants) > 5
        for m in mutants:
            assert m.source != source
            ast.parse(m.source)
            assert _changed_lines(source, m.source) == [m.line]

    def test_return_none_not_swapped(self):
        source = "def f():\n    return None\n"
        assert mutate_source("pkg/kinds.py", source, [(2, 2)]) == []

    def test_docstring_not_dropped(self):
        source = 'def f():\n    """Doc."""\n'
        assert mutate_source("pkg/kinds.py", source, [(2, 2)]) == []

    def test_bool_constant_not_nudged(self):
        source = "flag = True\n"
        mutants = mutate_source("pkg/kinds.py", source, [(1, 1)])
        assert [m.description for m in mutants] == ["drop statement `Assign`"]

    def test_multiline_node_not_mutated_as_whole(self):
        source = "def f(a, b):\n    return (\n        a < b\n    )\n"
        mutants = mutate_source("pkg/kinds.py", source, [(1, 4)])
        assert not [m for m in mutants if "return value" in m.description]
        assert [m.line for m in mutants if "comparison" in m.description] == [3]

    def test_non_ascii_line_offsets(self):
        source = 'def f(a):\n    return "é" if a > 1 else "ü"\n'
        mutants = mutate_source("pkg/kinds.py", source, [(2, 2)])
        flip = [m for m in mutants if "comparison" in m.description]
        assert flip
        assert '"é" if a <= 1 else "ü"' in flip[0].source


class TestMutantMetadata:
    def test_mutant_fields(self):
        source = "LIMIT = 3\n\nclass Box:\n    def check(self, n):\n        return n > LIMIT\n"
        mutants = mutate_source("pkg/box.py", source, [(1, 5)])
        assert mutants
        for m in mutants:
            assert m.file == "pkg/box.py"
            assert isinstance(m.function, str) and m.function
            assert isinstance(m.line, int)
            assert isinstance(m.description, str) and m.description
        by_line = {m.line: m.function for m in mutants}
        assert by_line[5] == "Box.check"
        assert by_line[1] == MODULE_PLACEHOLDER

    def test_module_level_placeholder(self):
        mutants = mutate_source("pkg/top.py", "x = 1 if 2 < 3 else 0\n", [(1, 1)])
        assert mutants
        assert {m.function for m in mutants} == {"<module>"}


class TestSkipped:
    def test_js_only_diff(self, tmp_path):
        _write(tmp_path, "web/app.js", "const a = 1 < 2;\n")
        diff = _added_file_diff("web/app.js", "const a = 1 < 2;\n")
        mutants, skipped = generate_mutants(diff, tmp_path)
        assert mutants == []
        assert skipped == ["web/app.js"]

    def test_syntax_error_skipped_other_files_mutated(self, tmp_path):
        broken = "def broken(:\n    return 1\n"
        valid = "def ok(a):\n    return a < 1\n"
        _write(tmp_path, "pkg/broken.py", broken)
        _write(tmp_path, "pkg/ok.py", valid)
        diff = _added_file_diff("pkg/broken.py", broken) + _added_file_diff("pkg/ok.py", valid)
        mutants, skipped = generate_mutants(diff, tmp_path)
        assert skipped == ["pkg/broken.py"]
        assert mutants
        assert {m.file for m in mutants} == {"pkg/ok.py"}

    def test_missing_file_skipped(self, tmp_path):
        diff = _added_file_diff("pkg/absent.py", "x = 1\n")
        assert generate_mutants(diff, tmp_path) == ([], ["pkg/absent.py"])

    def test_deletion_only_python_file_yields_nothing(self, tmp_path):
        _write(tmp_path, "src/app/removed_only.py", "def omega():\n    pass\n")
        diff = MULTI_FILE_DIFF.split("diff --git a/src/app/new.py")[0]
        diff = diff.split("diff --git a/src/app/removed_only.py")[1]
        diff = "diff --git a/src/app/removed_only.py" + diff
        assert generate_mutants(diff, tmp_path) == ([], [])


class TestTestPattern:
    def test_test_files_excluded(self, tmp_path):
        src = "def f(a):\n    return a < 1\n"
        test = "def test_f():\n    assert 1 < 2\n"
        _write(tmp_path, "pkg/f.py", src)
        _write(tmp_path, "tests/test_f.py", test)
        diff = _added_file_diff("pkg/f.py", src) + _added_file_diff("tests/test_f.py", test)
        mutants, skipped = generate_mutants(diff, tmp_path, test_pattern="tests/*")
        assert mutants
        assert {m.file for m in mutants} == {"pkg/f.py"}
        assert skipped == []

    def test_empty_test_pattern(self, tmp_path):
        src = "def f(a):\n    return a < 1\n"
        test = "def test_f():\n    assert 1 < 2\n"
        _write(tmp_path, "pkg/f.py", src)
        _write(tmp_path, "tests/test_f.py", test)
        diff = _added_file_diff("pkg/f.py", src) + _added_file_diff("tests/test_f.py", test)
        mutants, _ = generate_mutants(diff, tmp_path, test_pattern="")
        assert {m.file for m in mutants} == {"pkg/f.py", "tests/test_f.py"}


class TestMaxMutants:
    SOURCE = "def f(a, b):\n    if a < b and b > 2:\n        return a + 10\n    return b == 3\n"

    def test_limit_and_deterministic_order(self, tmp_path):
        _write(tmp_path, "pkg/f.py", self.SOURCE)
        _write(tmp_path, "pkg/g.py", self.SOURCE)
        diff = _added_file_diff("pkg/g.py", self.SOURCE) + _added_file_diff("pkg/f.py", self.SOURCE)
        all_mutants, _ = generate_mutants(diff, tmp_path)
        assert len(all_mutants) > 5
        first, _ = generate_mutants(diff, tmp_path, max_mutants=5)
        second, _ = generate_mutants(diff, tmp_path, max_mutants=5)
        assert len(first) == 5
        assert first == second
        assert first == all_mutants[:5]
        keys = [(m.file, m.line) for m in all_mutants]
        assert keys == sorted(keys)

    def test_zero_limit(self, tmp_path):
        _write(tmp_path, "pkg/f.py", self.SOURCE)
        diff = _added_file_diff("pkg/f.py", self.SOURCE)
        assert generate_mutants(diff, tmp_path, max_mutants=0)[0] == []


class TestReadOnly:
    def test_source_file_unchanged(self, tmp_path):
        src = "def f(a, b):\n    if a < b and a > 0:\n        return a + 1\n    return None\n"
        _write(tmp_path, "pkg/f.py", src)
        target = tmp_path / "pkg" / "f.py"
        before = target.read_bytes()
        before_mtime = target.stat().st_mtime_ns
        mutants, _ = generate_mutants(_added_file_diff("pkg/f.py", src), tmp_path)
        assert mutants
        assert target.read_bytes() == before
        assert target.stat().st_mtime_ns == before_mtime
        assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == ["f.py"]


# --- run_mutants ---

ADD_SRC = "def add(a, b):\n    return a + b\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


def _python(script: str) -> str:
    return f"{shlex.quote(sys.executable)} {script}"


def _snapshot(repo: Path) -> tuple[dict[str, bytes], str]:
    files = {
        str(p.relative_to(repo)): p.read_bytes()
        for p in sorted(repo.rglob("*"))
        if p.is_file() and ".git" not in p.relative_to(repo).parts
    }
    return files, _git(repo, "status", "--porcelain")


def _ok(*args, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args, 0)


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    """A git repo holding calc.py with an `add` function."""
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "Test Bot")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "bot@example.com")
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _write(root, ".gitignore", "__pycache__/\n")
    _write(root, "calc.py", ADD_SRC)
    return root


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fixture")


def _add_mutants() -> list[Mutant]:
    return mutate_source("calc.py", ADD_SRC, [(2, 2)])


def _fake_mutants(count: int) -> list[Mutant]:
    return [Mutant("calc.py", "add", 2, f"mutation {i}", ADD_SRC) for i in range(count)]


class TestRunMutantsSurvivor:
    def test_unasserted_call_survives(self, repo):
        _write(repo, "check.py", "import calc\ncalc.add(1, 2)\n")
        _commit(repo)
        mutants = _add_mutants()
        assert [m.description for m in mutants] == ["return value -> None"]
        cfg = AutoLoopConfig(mutation_test_cmd=_python("check.py"))
        result = run_mutants(mutants, repo, cfg)
        assert result.killed == 0
        assert result.survived == 1
        assert result.kill_rate == 0.0
        assert result.survivors == [Survivor("calc.py", "add", "return value -> None")]
        assert result.passed is True


class TestRunMutantsKilled:
    def test_asserting_check_kills(self, repo):
        _write(repo, "check.py", "import calc\nassert calc.add(1, 2) == 3\n")
        _commit(repo)
        cfg = AutoLoopConfig(mutation_test_cmd=_python("check.py"))
        result = run_mutants(_add_mutants(), repo, cfg)
        assert result.killed == 1
        assert result.survived == 0
        assert result.kill_rate == 1.0
        assert result.survivors == []
        assert result.passed is True


class TestStaleBytecode:
    SRC = "def is_positive(x):\n    return x > 0\n"
    MUTATED = "def is_positive(x):\n    return x <= 0\n"

    def test_mutant_judged_on_source_not_stale_pyc(self, repo):
        _write(repo, "calc.py", self.SRC)
        _write(repo, "check.py", "import calc\nassert calc.is_positive(1)\n")
        _commit(repo)
        # An unchecked-hash .pyc is loaded without consulting the source, so it stays
        # "fresh" however the source is rewritten.
        py_compile.compile(
            str(repo / "calc.py"),
            cfile=str(repo / "__pycache__" / f"calc.{sys.implementation.cache_tag}.pyc"),
            invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
        )

        # Control: without a fresh cache prefix the stale .pyc hides the mutation.
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPYCACHEPREFIX"}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        (repo / "calc.py").write_text(self.MUTATED)
        control = subprocess.run([sys.executable, "check.py"], cwd=repo, env=env)
        (repo / "calc.py").write_text(self.SRC)
        assert control.returncode == 0

        mutants = [
            Mutant("calc.py", "is_positive", 2, "comparison `>` -> `<=`", self.MUTATED),
            Mutant("calc.py", "is_positive", 2, "comparison `>` -> `<=` (copy)", self.MUTATED),
        ]
        envs: list[dict[str, str]] = []
        real_run = mutation.run_shell

        def recording_run(*args, **kwargs):
            envs.append(kwargs["env"])
            return real_run(*args, **kwargs)

        cfg = AutoLoopConfig(mutation_test_cmd=_python("check.py"))
        with patch("autoloop.mutation.run_shell", side_effect=recording_run):
            result = run_mutants(mutants, repo, cfg)

        assert result.killed == 2
        assert result.survivors == []
        # The unmutated run and each mutant get a cache of their own.
        assert len(envs) == 3
        assert all(e["PYTHONDONTWRITEBYTECODE"] == "1" for e in envs)
        prefixes = [e["PYTHONPYCACHEPREFIX"] for e in envs]
        assert len(set(prefixes)) == 3
        assert not any(Path(p).is_relative_to(repo) for p in prefixes)
        assert not any(Path(p).exists() for p in prefixes)


class TestCommandChoice:
    def test_test_cmd_overrides_verify_cmd(self, repo):
        cfg = AutoLoopConfig(verify_cmd="verify-all", mutation_test_cmd="mutant-tests")
        with patch("autoloop.mutation.run_shell", side_effect=_ok) as run:
            run_mutants(_fake_mutants(1), repo, cfg)
        assert run.call_args.args[0] == "mutant-tests"
        assert run.call_args.kwargs["cwd"] == repo

    def test_verify_cmd_used_when_test_cmd_empty(self, repo):
        cfg = AutoLoopConfig(verify_cmd="verify-all", mutation_test_cmd="")
        with patch("autoloop.mutation.run_shell", side_effect=_ok) as run:
            run_mutants(_fake_mutants(1), repo, cfg)
        assert run.call_args.args[0] == "verify-all"

    def test_timeout_passed_to_subprocess(self, repo):
        with patch("autoloop.mutation.run_shell", side_effect=_ok) as run:
            run_mutants(_fake_mutants(1), repo, AutoLoopConfig(mutation_timeout=7))
        assert run.call_args.kwargs["timeout"] == 7


class TestMaxMutantsBudget:
    def test_extra_mutants_skipped_not_survivors(self, repo):
        mutants = _fake_mutants(5)
        with patch("autoloop.mutation.run_shell", side_effect=_ok) as run:
            result = run_mutants(mutants, repo, AutoLoopConfig(mutation_max_mutants=2))
        assert run.call_count == 3  # the unmutated run and 2 mutants
        assert result.survived == 2
        assert [s.mutation for s in result.survivors] == ["mutation 0", "mutation 1"]
        assert result.skipped == mutants[2:]
        assert result.errored == []


# What run_shell returns or raises for each kind of test run.
PASS = subprocess.CompletedProcess("tests", 0)
FAIL = subprocess.CompletedProcess("tests", 1)
TIMEOUT = subprocess.TimeoutExpired("tests", 1)
OVER_MEMORY = MemoryLimitExceeded("over")


def _run_scripted(repo: Path, outcomes: list, **config) -> mutation.MutationResult:
    """Run one mutant per item of `outcomes` after an unmutated run that passes."""
    with patch("autoloop.mutation.run_shell", side_effect=[PASS, *outcomes]):
        return run_mutants(_fake_mutants(len(outcomes)), repo, AutoLoopConfig(**config))


class TestTimeout:
    def test_endless_loop_is_timed_out_and_next_mutant_runs(self, repo):
        """Regression (#709): a mutant whose tests time out counted as killed."""
        _write(repo, "mod.py", "VALUE = 1\n")
        _write(repo, "check.py", "import mod\n")
        _commit(repo)
        before = _snapshot(repo)
        mutants = [
            Mutant("mod.py", MODULE_PLACEHOLDER, 1, "hang", "while True:\n    pass\n"),
            Mutant("mod.py", MODULE_PLACEHOLDER, 1, "constant 1 -> 2", "VALUE = 2\n"),
        ]
        cfg = AutoLoopConfig(mutation_test_cmd=_python("check.py"), mutation_timeout=2)
        result = run_mutants(mutants, repo, cfg)
        assert result.killed == 0
        assert result.timed_out == mutants[:1]
        assert result.survivors == [Survivor("mod.py", MODULE_PLACEHOLDER, "constant 1 -> 2")]
        assert result.not_scored == ""
        assert _snapshot(repo) == before

    def test_kill_rate_ignores_timed_out_mutants(self, repo):
        outcomes = [FAIL, TIMEOUT, PASS, FAIL, FAIL]
        result = _run_scripted(repo, outcomes, mutation_threshold=75)
        assert (result.killed, result.survived, len(result.timed_out)) == (3, 1, 1)
        assert result.kill_rate == 0.75
        assert result.passed is True

    @pytest.mark.parametrize(
        ("timed_out", "ran", "scored"),
        [(1, 1, True), (1, 2, True), (2, 8, True), (2, 7, False), (2, 2, False)],
    )
    def test_too_many_timeouts_are_not_scored(self, repo, timed_out, ran, scored):
        outcomes = [TIMEOUT] * timed_out + [FAIL] * (ran - timed_out)
        result = _run_scripted(repo, outcomes, mutation_threshold=80)
        assert len(result.timed_out) == timed_out
        assert result.killed == ran - timed_out
        assert result.passed is scored
        if scored:
            assert result.not_scored == ""
        else:
            assert f"{timed_out} of {ran} mutants timed out" in result.not_scored
            assert result.kill_rate is None

    def test_only_mutant_timed_out_has_no_kill_rate(self, repo):
        assert _run_scripted(repo, [TIMEOUT]).kill_rate is None

    def test_mutants_that_did_not_run_are_not_in_the_quarter(self, repo):
        """2 of the 7 that ran timed out; an unappliable mutant must not make it 2 of 8."""
        missing = Mutant("missing.py", "f", 1, "return value -> None", "x = 1\n")
        outcomes = [PASS, TIMEOUT, TIMEOUT, *[FAIL] * 5]
        with patch("autoloop.mutation.run_shell", side_effect=outcomes):
            result = run_mutants([missing, *_fake_mutants(7)], repo, AutoLoopConfig())
        assert result.errored == [missing]
        assert "2 of 7 mutants timed out" in result.not_scored

    def test_not_scored_passes_with_zero_threshold(self, repo):
        result = _run_scripted(repo, [TIMEOUT, TIMEOUT], mutation_threshold=0)
        assert result.not_scored
        assert result.passed is True

    @pytest.mark.parametrize(
        "flags", [(), ("grandchild", "nosigterm")], ids=["child", "grandchild-ignores-sigterm"]
    )
    def test_timed_out_run_leaves_no_process(self, orphan_probe, tmp_path, flags):
        with pytest.raises(subprocess.TimeoutExpired):
            mutation._test_run_failed(orphan_probe.command(*flags), tmp_path, 2)
        assert orphan_probe.alive() == []

    def test_mutant_timeout_kills_test_process_and_restores_file(self, repo, orphan_probe):
        _commit(repo)
        before = _snapshot(repo)
        # Hangs only on the mutant, so the unmutated run passes.
        command = f"if grep -q 'return None' calc.py; then {orphan_probe.command()}; fi"
        cfg = AutoLoopConfig(mutation_test_cmd=command, mutation_timeout=2)
        mutants = _add_mutants()
        result = run_mutants(mutants, repo, cfg)
        assert result.killed == 0
        assert result.timed_out == mutants
        assert orphan_probe.alive() == []
        assert _snapshot(repo) == before


# Needs 3 seconds, so it never finishes within a 1-second timeout.
CHECK_FOX = 'import time\ntime.sleep(3)\nprint("The quick brown fox — über")\n'


class TestUnmutatedRun:
    @pytest.mark.parametrize(("threshold", "passed"), [(80, False), (0, True)])
    def test_slow_tests_score_nothing(self, repo, threshold, passed):
        """Regression (#709): with a timeout that is too short, every mutant was "killed"."""
        (repo / "check_fox.py").write_text(CHECK_FOX, encoding="utf-8")
        _commit(repo)
        before = _snapshot(repo)
        cfg = AutoLoopConfig(
            mutation_test_cmd=_python("check_fox.py"),
            mutation_timeout=1,
            mutation_threshold=threshold,
        )
        result = run_mutants(_fake_mutants(4), repo, cfg)
        assert "the unmutated tests don't finish within 1 second " in result.not_scored
        assert (result.killed, result.survived, result.timed_out) == (0, 0, [])
        assert result.kill_rate is None
        assert result.passed is passed
        assert _snapshot(repo) == before

    @pytest.mark.parametrize(
        ("outcomes", "message"),
        [
            ([FAIL, FAIL], "the unmutated tests fail"),
            ([TIMEOUT], "the unmutated tests don't finish within 7 seconds (`mutation.timeout`)"),
            ([OVER_MEMORY], "the unmutated tests use more than 512 MB (`mutation.memory_limit`)"),
            (
                [FAIL, TIMEOUT],
                "the unmutated tests don't finish within 7 seconds (`mutation.timeout`)",
            ),
        ],
        ids=["fails", "times-out", "over-memory", "fails-then-times-out"],
    )
    def test_no_mutant_runs_unless_unmutated_tests_pass(self, repo, capsys, outcomes, message):
        """Only tests that fail run once more (#758)."""
        cfg = AutoLoopConfig(mutation_timeout=7, mutation_memory_limit=512, mutation_threshold=80)
        with patch("autoloop.mutation.run_shell", side_effect=outcomes) as run:
            result = run_mutants(_fake_mutants(2), repo, cfg)
        assert run.call_count == len(outcomes)
        assert result.not_scored == message
        assert result.flaky_tests == []
        assert bool(result.advice) is (outcomes == [OVER_MEMORY])
        assert (result.killed, result.survived, result.timed_out) == (0, 0, [])
        assert result.kill_rate is None
        assert result.passed is False
        assert "Mutant stopped for memory" not in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("printed", "names"),
        [
            ("FAILED tests/a.py::test_fox - AssertionError: 1", ["tests/a.py::test_fox"]),
            ("1 test failed: jumps over the dog", [mutation.UNKNOWN_TESTS]),
        ],
        ids=["pytest", "other"],
    )
    def test_tests_that_fail_once_run_again(self, repo, tmp_path, capsys, printed, names):
        """#758: one flaky test threw away a finished build."""
        marker = tmp_path / "ran-before"
        command = f"[ -e {marker} ] || {{ touch {marker}; echo '{printed}'; exit 1; }}"
        cfg = AutoLoopConfig(mutation_test_cmd=command, mutation_threshold=80)
        result = run_mutants(_fake_mutants(2), repo, cfg)
        assert (result.not_scored, result.survived) == ("", 2)
        assert (result.test_output, result.hint) == ("", "")
        assert result.flaky_tests == names
        assert result.flaky_output == printed
        assert "Running them once more" in capsys.readouterr().out

    def test_second_run_has_the_same_limits(self, repo):
        cfg = AutoLoopConfig(mutation_timeout=7, mutation_memory_limit=512)
        with patch("autoloop.mutation.run_shell", side_effect=[FAIL, PASS, PASS]) as run:
            run_mutants(_fake_mutants(1), repo, cfg)
        limits = [(c.kwargs["timeout"], c.kwargs["memory_limit"]) for c in run.call_args_list]
        assert limits == [(7, 512)] * 3

    @pytest.mark.parametrize(
        ("peak", "message"),
        [
            (3686, ""),
            (3687, "The unmutated tests used 3687 of 4096 MB (`mutation.memory_limit`)\n"),
        ],
    )
    def test_says_when_the_memory_is_close_to_the_limit(self, repo, capsys, peak, message):
        def run(command, **kwargs):
            result = ShellResult(command, 0)
            result.peak_memory_mb = peak
            return result

        with patch("autoloop.mutation.run_shell", side_effect=run):
            run_mutants(_fake_mutants(1), repo, AutoLoopConfig(mutation_memory_limit=4096))
        assert capsys.readouterr().out == message

    def test_same_limits_as_a_mutant(self, repo):
        cfg = AutoLoopConfig(mutation_timeout=7, mutation_memory_limit=512)
        with patch("autoloop.mutation.run_shell", side_effect=_ok) as run:
            run_mutants(_fake_mutants(1), repo, cfg)
        unmutated, mutant = (
            (c.args, {k: v for k, v in c.kwargs.items() if k not in ("env", "stdout", "stderr")})
            for c in run.call_args_list
        )
        assert unmutated == mutant
        assert (mutant[1]["timeout"], mutant[1]["memory_limit"]) == (7, 512)

    @pytest.mark.parametrize("stream", ["stdout", "stderr"])
    def test_keeps_the_output_and_says_how_to_repeat_the_run(self, repo, stream):
        """Regression (#732): the output was thrown away, so nobody saw which test failed."""
        _write(repo, "check.py", f"import sys\nprint('test_fox fails', file=sys.{stream})\n1 / 0\n")
        command = _python("check.py")
        result = run_mutants(_fake_mutants(1), repo, AutoLoopConfig(mutation_test_cmd=command))
        assert result.not_scored == "the unmutated tests fail"
        assert "test_fox fails" in result.test_output
        assert "ZeroDivisionError" in result.test_output
        assert result.hint.endswith(
            f'\nPYTHONDONTWRITEBYTECODE=1 PYTHONPYCACHEPREFIX="$(mktemp -d)" {command}'
        )

    @pytest.mark.parametrize("command", ["cd sub && ./check", "true; ./check", "cat x | ./check"])
    def test_repeat_command_sets_the_variables_for_every_part(self, tmp_path, command):
        (tmp_path / "sub").mkdir()
        (tmp_path / "x").touch()
        for folder in (tmp_path, tmp_path / "sub"):
            _write(
                folder, "check", "#!/bin/sh\necho $PYTHONDONTWRITEBYTECODE $PYTHONPYCACHEPREFIX\n"
            )
            (folder / "check").chmod(0o755)
        repeat = mutation._repeat_hint(command).splitlines()[-1]
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
        out = subprocess.run(
            repeat, shell=True, cwd=tmp_path, env=env, capture_output=True, text=True, check=True
        ).stdout.split()
        assert out[0] == "1"
        assert Path(out[1]).is_dir()
        Path(out[1]).rmdir()

    def test_keeps_only_the_end_of_long_output(self, repo):
        script = "import sys\nprint('START', 'x\\n' * 2_500_000)\nsys.exit('test_fox fails')\n"
        _write(repo, "check.py", script)
        cfg = AutoLoopConfig(mutation_test_cmd=_python("check.py"))
        result = run_mutants(_fake_mutants(1), repo, cfg)
        assert result.test_output.endswith("test_fox fails")
        assert "START" not in result.test_output
        assert len(result.test_output) <= mutation._OUTPUT_TAIL_BYTES

    @pytest.mark.parametrize(
        ("rest", "config", "reason"),
        [
            ("import time; time.sleep(60)", {"mutation_timeout": 2}, "don't finish within 2"),
            (
                "x = b'x' * (300 << 20); import time; time.sleep(60)",
                {"mutation_memory_limit": 100},
                "use more than 100 MB",
            ),
        ],
        ids=["timeout", "memory"],
    )
    def test_a_stopped_run_keeps_the_output_so_far(self, repo, rest, config, reason):
        _write(repo, "check.py", f"print('test_fox runs', flush=True)\n{rest}\n")
        cfg = AutoLoopConfig(mutation_test_cmd=_python("check.py"), **config)
        result = run_mutants(_fake_mutants(1), repo, cfg)
        assert reason in result.not_scored
        assert result.test_output == "test_fox runs"
        assert result.hint == ""

    def test_output_of_a_run_that_passes_is_not_kept(self, repo):
        cfg = AutoLoopConfig(mutation_test_cmd="echo fine")
        result = run_mutants(_fake_mutants(1), repo, cfg)
        assert (result.test_output, result.hint) == ("", "")

    def test_output_that_is_not_text(self, repo):
        cfg = AutoLoopConfig(mutation_test_cmd=r"printf 'caf\351 fox'; exit 1")
        result = run_mutants(_fake_mutants(1), repo, cfg)
        assert result.test_output == "caf\ufffd fox"

    def test_skipped_when_budget_leaves_no_mutants(self, repo):
        with patch("autoloop.mutation.run_shell") as run:
            result = run_mutants(_fake_mutants(2), repo, AutoLoopConfig(mutation_max_mutants=0))
        run.assert_not_called()
        assert result.not_scored == ""
        assert len(result.skipped) == 2

    @pytest.mark.parametrize(
        ("elapsed", "suggested"),
        [(3.0, None), (60.0, None), (60.1, 190), (70.0, 210), (71.5, 220)],
    )
    def test_warns_when_over_half_the_timeout(self, repo, capsys, elapsed, suggested):
        clock = SimpleNamespace(now=100.0)

        def run(*args, **kwargs):
            clock.now += elapsed
            return PASS

        fake_time = SimpleNamespace(monotonic=lambda: clock.now)
        with (
            patch("autoloop.mutation.time", fake_time),
            patch("autoloop.mutation.run_shell", side_effect=run),
        ):
            result = run_mutants(_fake_mutants(1), repo, AutoLoopConfig(mutation_timeout=120))
        out = capsys.readouterr().out
        if suggested is None:
            assert (result.warning, out) == ("", "")
        else:
            assert f"took {elapsed:.1f} seconds" in result.warning
            assert f"Set `mutation.timeout` to {suggested}." in result.warning
            assert out == f"Warning: {result.warning}\n"
        assert result.survived == 1


class TestCheckUnmutatedTests:
    @pytest.mark.parametrize(
        ("test_timeout", "mutation_timeout", "expected"),
        [
            (300, 120, (300, "test_timeout")),
            (120, 300, (300, "mutation.timeout")),
            (120, 120, (120, "mutation.timeout")),
        ],
    )
    def test_larger_timeout_counts(self, repo, test_timeout, mutation_timeout, expected):
        cfg = AutoLoopConfig(
            test_timeout=test_timeout, mutation_timeout=mutation_timeout, mutation_memory_limit=512
        )
        assert mutation.new_folder_timeout(cfg) == expected
        with patch("autoloop.mutation.run_shell", side_effect=[TIMEOUT]) as run:
            result = mutation.check_unmutated_tests(repo, cfg)
        assert run.call_args.kwargs["timeout"] == expected[0]
        assert run.call_args.kwargs["memory_limit"] == 512
        assert f"within {expected[0]} seconds (`{expected[1]}`)" in result.reason

    @pytest.mark.parametrize(
        ("outcome", "failed", "stopped"),
        [
            (PASS, False, False),
            (FAIL, True, False),
            (TIMEOUT, False, True),
            (OVER_MEMORY, False, True),
        ],
        ids=["passes", "fails", "times-out", "over-memory"],
    )
    def test_tells_failing_tests_from_a_stopped_run(self, repo, outcome, failed, stopped):
        with patch("autoloop.mutation.run_shell", side_effect=[outcome]):
            result = mutation.check_unmutated_tests(repo, AutoLoopConfig())
        assert result.failed is failed
        assert bool(result.reason) is (failed or stopped)

    def test_sets_the_variables_of_the_mutation_check(self, repo):
        cfg = AutoLoopConfig(
            verify_cmd="exit 0",
            mutation_test_cmd="echo $PYTHONDONTWRITEBYTECODE $PYTHONPYCACHEPREFIX; exit 1",
        )
        flag, folder = mutation.check_unmutated_tests(repo, cfg).output.split()
        assert flag == "1"
        assert "autoloop-pycache-" in folder


class TestFindFailedTests:
    @pytest.mark.parametrize(
        ("output", "names"),
        [
            (
                "FAILED a.py::TestFox::test_jump - assert b::c\nERROR a.py::test_dog",
                ["a.py::TestFox::test_jump", "a.py::test_dog"],
            ),
            (
                "FAILED a.py::test_fox[quick - brown [fox]] - assert [1] == [2]",
                ["a.py::test_fox[quick - brown [fox]]"],
            ),
            (
                "\x1b[31mFAILED\x1b[0m a.py::\x1b[1mtest_fox\x1b[0m - no\n"
                "FAILED a.py::test_fox - no",
                ["a.py::test_fox"],
            ),
            ("FAILED a.py::test_fox[\u202eüber]", ["'a.py::test_fox[\\u202e\\xfcber]'"]),
            ("ERROR a.py - ImportError: b::c", [mutation.UNKNOWN_TESTS]),
            ("a.py::test_fox FAILED", [mutation.UNKNOWN_TESTS]),
            ("", [mutation.UNKNOWN_TESTS]),
        ],
        ids=["summary", "parameters", "colors", "unprintable", "module", "not-summary", "empty"],
    )
    def test_names(self, tmp_path, output, names):
        assert mutation.find_failed_tests(output, tmp_path) == names

    def test_long_name_is_cut(self, tmp_path):
        [name] = mutation.find_failed_tests(f"FAILED a.py::test_{'x' * 5000}", tmp_path)
        assert len(name) == mutation._MAX_TEST_NAME_CHARS + 3

    def test_name_shows_no_secret(self, tmp_path, monkeypatch):
        monkeypatch.setenv("EXAMPLE_API_KEY", "quick-brown-fox")
        output = f"FAILED {tmp_path}/a.py::test_login[quick-brown-fox]"
        assert mutation.find_failed_tests(output, tmp_path) == ["./a.py::test_login[***]"]


class TestTestRunFailed:
    @pytest.mark.parametrize(("command", "failed"), [("exit 0", False), ("exit 1", True)])
    def test_exit_code(self, tmp_path, command, failed):
        assert mutation._test_run_failed(command, tmp_path, 10) is failed

    def test_memory_stop_raises(self, tmp_path):
        _write(tmp_path, "hog.py", HOG_SRC)
        with pytest.raises(MemoryLimitExceeded):
            mutation._test_run_failed(_python("hog.py"), tmp_path, 60, 100)


# Dropping the statement that advances `start` makes the loop endless while `hits` grows.
FIND_ALL_SRC = '''\
def find_all(text, needle):
    """Return the start of every match — "ü" counts as one character."""
    hits = []
    start = 0
    while (index := text.find(needle, start)) != -1:
        hits.append(index)
        start = index + len(needle)  # "ü" advances by one — not by its two bytes
    return hits
'''

# Hard cap that needs no rlimit (macOS doesn't enforce one on memory): the text refuses more
# than MAX_FINDS searches. A hit costs about 40 bytes, so without a working limit the endless
# loop still ends with an error near 400 MB. The match is at 5000 because Python shares one copy
# of small integers (up to 1024 since 3.15): a hit at 1000 costs only 8 bytes there, and the loop
# ended before it reached the test's limit. Records its own PID and that of a helper process.
FIND_ALL_CHECK = r"""
import os, subprocess, sys
from finder import find_all

MAX_FINDS = 10_000_000

class BoundedText(str):
    finds = 0

    def find(self, *args):
        self.finds += 1
        if self.finds > MAX_FINDS:
            raise RuntimeError("find_all never ends")
        return super().find(*args)

helper = subprocess.Popen(["sleep", "30"])
try:
    with open(sys.argv[1], "a") as f:
        f.write(f"{os.getpid()} {helper.pid} ")
    text = BoundedText("." * 5000 + "\u00fc..\u00fc")
    assert find_all(text, "\u00fc") == [5000, 5003]
finally:
    helper.kill()
"""

# Allocates 10 MB at a time up to 300 MB, then ends without an error.
HOG_SRC = """\
import time
blocks = []
for _ in range(30):
    blocks.append(b"x" * (10 << 20))
    time.sleep(0.05)
time.sleep(5)
VALUE = 1
"""


class TestMemoryLimit:
    def test_endless_find_all_is_stopped_for_memory(self, repo, orphan_probe, capsys):
        """Regression (#650): a dropped loop advance grew a list until the timeout."""
        target = repo / "finder.py"
        original = FIND_ALL_SRC.encode("utf-8")
        target.write_bytes(original)
        _write(repo, "check.py", FIND_ALL_CHECK)
        command = f"{_python('check.py')} {shlex.quote(str(orphan_probe.pid_file))}"
        # Control: the check passes on the unmutated source.
        subprocess.run(command, shell=True, cwd=repo, check=True, timeout=60)
        orphan_probe.pid_file.unlink()

        lines = FIND_ALL_SRC.split("\n")
        line = next(n for n, text in enumerate(lines, 1) if "start = index" in text)
        mutants = [
            m
            for m in mutate_source("finder.py", FIND_ALL_SRC, [(line, line)])
            if m.description == "drop statement `Assign`"
        ]
        assert len(mutants) == 1
        cfg = AutoLoopConfig(
            mutation_test_cmd=command, mutation_timeout=120, mutation_memory_limit=150
        )
        started = time.monotonic()
        result = run_mutants(mutants, repo, cfg)

        assert time.monotonic() - started < 60
        assert (result.killed, result.survived, result.errored) == (1, 0, [])
        # Reaching MAX_FINDS also counts as killed, so check what stopped the mutant.
        assert capsys.readouterr().out == (
            f"Mutant stopped for memory (over 150 MB): finder.py:{line} in find_all: "
            "drop statement `Assign`\n"
        )
        assert target.read_bytes() == original
        assert len(orphan_probe.pids()) == 4  # 2 from the unmutated run, 2 from the mutant
        assert orphan_probe.alive() == []

    def test_next_mutants_run_and_are_scored(self, repo, capsys):
        _write(repo, "mod.py", "VALUE = 1\n")
        _write(repo, "check.py", "import mod\nassert mod.VALUE < 3\n")
        _commit(repo)
        before = _snapshot(repo)
        mutants = [
            Mutant("mod.py", MODULE_PLACEHOLDER, 1, "hog", HOG_SRC),
            Mutant("mod.py", MODULE_PLACEHOLDER, 1, "constant 1 -> 2", "VALUE = 2\n"),
            Mutant("mod.py", MODULE_PLACEHOLDER, 1, "constant 1 -> 3", "VALUE = 3\n"),
        ]
        cfg = AutoLoopConfig(mutation_test_cmd=_python("check.py"), mutation_memory_limit=100)
        result = run_mutants(mutants, repo, cfg)
        assert result.killed == 2
        assert result.survivors == [Survivor("mod.py", MODULE_PLACEHOLDER, "constant 1 -> 2")]
        assert capsys.readouterr().out == (
            "Mutant stopped for memory (over 100 MB): mod.py:1 in <module>: hog\n"
        )
        assert _snapshot(repo) == before

    def test_output_names_only_mutants_stopped_for_memory(self, repo, capsys):
        outcomes = [OVER_MEMORY, FAIL, TIMEOUT, PASS, OVER_MEMORY]
        result = _run_scripted(repo, outcomes, mutation_memory_limit=512)
        assert (result.killed, result.survived, len(result.timed_out)) == (3, 1, 1)
        assert capsys.readouterr().out.splitlines() == [
            "Mutant stopped for memory (over 512 MB): calc.py:2 in add: mutation 0",
            "Mutant stopped for memory (over 512 MB): calc.py:2 in add: mutation 4",
        ]

    @pytest.mark.parametrize("limit", [512, 0])
    def test_limit_passed_to_run_shell(self, repo, limit):
        with patch("autoloop.mutation.run_shell", side_effect=_ok) as run:
            run_mutants(_fake_mutants(1), repo, AutoLoopConfig(mutation_memory_limit=limit))
        assert run.call_args.kwargs["memory_limit"] == limit

    @pytest.mark.parametrize(("expected", "killed"), [((3,), 1), ((3, None), 0)])
    def test_result_under_limit_matches_unlimited_run(self, repo, capsys, expected, killed):
        """Memory is read only when a limit is set, and the score is the same either way."""
        check = f"import time, calc\ntime.sleep(0.5)\nassert calc.add(1, 2) in {expected}\n"
        _write(repo, "check.py", check)
        results = {}
        for limit in (1000, 0):
            cfg = AutoLoopConfig(mutation_test_cmd=_python("check.py"), mutation_memory_limit=limit)
            with patch.object(shell, "_group_rss_kb", wraps=shell._group_rss_kb) as read_memory:
                results[limit] = run_mutants(_add_mutants(), repo, cfg)
            assert read_memory.called is (limit > 0)
        assert results[1000] == results[0]
        assert (results[0].killed, results[0].survived) == (killed, 1 - killed)
        assert capsys.readouterr().out == ""


class TestKillRate:
    @pytest.mark.parametrize(("threshold", "passed"), [(80, False), (50, True), (0, True)])
    def test_threshold(self, repo, threshold, passed):
        result = _run_scripted(repo, [FAIL, PASS], mutation_threshold=threshold)
        assert result.killed == 1
        assert result.survived == 1
        assert result.kill_rate == 0.5
        assert result.passed is passed

    def test_no_mutants(self, repo):
        with patch("autoloop.mutation.run_shell") as run:
            result = run_mutants([], repo, AutoLoopConfig(mutation_threshold=80))
        run.assert_not_called()
        assert result.kill_rate == 1.0
        assert result.passed is True
        assert (result.killed, result.survived, result.survivors) == (0, 0, [])


class TestWorktreeRestored:
    def test_unchanged_after_run(self, repo):
        _write(repo, "check.py", "import calc\nassert calc.add(1, 2) == 3\n")
        _commit(repo)
        before = _snapshot(repo)
        run_mutants(_add_mutants(), repo, AutoLoopConfig(mutation_test_cmd=_python("check.py")))
        assert _snapshot(repo) == before

    def test_unchanged_when_test_run_raises(self, repo):
        _commit(repo)
        before = _snapshot(repo)
        with patch("autoloop.mutation.run_shell", side_effect=[PASS, RuntimeError("boom")]):
            with pytest.raises(RuntimeError, match="boom"):
                run_mutants(_add_mutants(), repo, AutoLoopConfig())
        assert _snapshot(repo) == before

    def test_unchanged_when_test_run_times_out(self, repo):
        _commit(repo)
        before = _snapshot(repo)
        mutants = _add_mutants()
        with patch("autoloop.mutation.run_shell", side_effect=[PASS, TIMEOUT]):
            result = run_mutants(mutants, repo, AutoLoopConfig())
        assert result.timed_out == mutants
        assert _snapshot(repo) == before

    def test_mutated_source_visible_during_run(self, repo):
        _commit(repo)
        seen: list[str] = []

        def run(*args, **kwargs):
            seen.append((repo / "calc.py").read_text())
            return subprocess.CompletedProcess(args, 0)

        mutants = _add_mutants()
        with patch("autoloop.mutation.run_shell", side_effect=run):
            run_mutants(mutants, repo, AutoLoopConfig())
        assert seen == [ADD_SRC, mutants[0].source]
        assert (repo / "calc.py").read_text() == ADD_SRC


class TestUnappliableMutant:
    def test_missing_or_outside_file_errored_not_killed(self, repo):
        _commit(repo)
        before = _snapshot(repo)
        (repo.parent / "outside.py").write_text("x = 0\n")
        missing = Mutant("missing.py", "f", 1, "return value -> None", "x = 1\n")
        outside = Mutant("../outside.py", "f", 1, "return value -> None", "x = 1\n")
        good = _fake_mutants(1)[0]
        with patch("autoloop.mutation.run_shell", side_effect=_ok) as run:
            result = run_mutants([missing, outside, good], repo, AutoLoopConfig())
        assert run.call_count == 2  # the unmutated run and `good`
        assert result.errored == [missing, outside]
        assert result.killed == 0
        assert result.survived == 1
        assert not (repo / "missing.py").exists()
        assert (repo.parent / "outside.py").read_text() == "x = 0\n"
        assert _snapshot(repo) == before


# --- Parallel mutants ---

# Fails for a VALUE of 3 or more.
VALUE_CHECK = "import mod\nassert mod.VALUE < 3\n"


def _value_mutant(source: str, file: str = "mod.py") -> Mutant:
    return Mutant(file, MODULE_PLACEHOLDER, 1, source.strip().replace("\n", "; "), source)


def _value_mutants(*values: int, file: str = "mod.py") -> list[Mutant]:
    return [_value_mutant(f"VALUE = {value}\n", file) for value in values]


def _mtimes(repo: Path) -> dict[str, int]:
    """Map the repo's files and directories, except git's own, to when they last changed."""
    paths = [repo, *(p for p in repo.rglob("*") if ".git" not in p.relative_to(repo).parts)]
    return {str(p): p.stat().st_mtime_ns for p in paths}


class ParallelRepo:
    """A repo whose mutants can run in parallel, and a record of where each one ran."""

    def __init__(self, path: Path, temp: Path):
        self.path = path
        self.temp = temp
        # The mutant, the directory it ran in, and when that run started and ended.
        self.runs: list[tuple[Mutant, Path, float, float]] = []

    def set_up(self, check: str, **files: str) -> None:
        """Commit check.py and one module per keyword argument (default: mod.py)."""
        _write(self.path, "check.py", check)
        for name, source in (files or {"mod": "VALUE = 1\n"}).items():
            _write(self.path, f"{name}.py", source)
        _commit(self.path)

    def run(
        self, mutants: list[Mutant], workers: int = 2, changed_tests: list[str] = (), **config
    ) -> mutation.MutationResult:
        """Run the mutants, then check that the repo is unchanged and no copy is left."""
        self.runs.clear()
        before = _snapshot(self.path)
        settings = {
            "mutation_test_cmd": _python("check.py"),
            "mutation_timeout": 30,
            "mutation_memory_limit": 1000,
            **config,
        }
        try:
            cfg = AutoLoopConfig(mutation_workers=workers, **settings)
            return run_mutants(mutants, self.path, cfg, list(changed_tests))
        finally:
            assert _snapshot(self.path) == before
            self.assert_no_copies()

    def assert_no_copies(self) -> None:
        assert list(self.temp.iterdir()) == []
        assert _git(self.path, "worktree", "list", "--porcelain").count("worktree ") == 1

    def directories(self, file: str | None = None) -> set[Path]:
        """The directories in which mutants (of `file`) ran."""
        return {path for mutant, path, *_ in self.runs if file in (None, mutant.file)}

    def assert_repo_runs_were_alone(self) -> None:
        for number, (_, path, start, end) in enumerate(self.runs):
            if path == self.path:
                others = self.runs[:number] + self.runs[number + 1 :]
                assert all(o_end <= start or o_start >= end for *_, o_start, o_end in others)


@pytest.fixture()
def parallel(repo, tmp_path, monkeypatch) -> ParallelRepo:
    """Enough memory for all workers, and a temporary directory that holds nothing but copies."""
    temp = tmp_path.resolve() / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setenv("TMPDIR", str(temp))
    # rmtree deletes by bare name, which conftest's WriteGuard takes as relative to the cwd.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutation, "_memory_budget_mb", lambda: 100_000)
    parallel = ParallelRepo(repo, temp)
    real_run = mutation._run_mutant

    def recording_run(mutant, repo_dir, *args):
        start = time.monotonic()
        try:
            return real_run(mutant, repo_dir, *args)
        finally:
            parallel.runs.append((mutant, repo_dir, start, time.monotonic()))

    monkeypatch.setattr(mutation, "_run_mutant", recording_run)
    return parallel


class TestParallelResult:
    def test_same_result_and_output_for_any_number_of_workers(self, parallel, capsys):
        # `other` hides `open` and has no final newline; neither may disturb the controls.
        check = "import mod, other\nassert mod.VALUE < 3 and other.VALUE < 3\n"
        parallel.set_up(check, mod="VALUE = 1\n", other="open = None\nVALUE = 1")
        slow = "import time\ntime.sleep(0.5)\n"
        mutants = [
            # The slow ones end after others that come later in the list.
            _value_mutant(f"{slow}VALUE = 2\n"),
            _value_mutant(slow + HOG_SRC),
            _value_mutant(f"{slow}VALUE = 3\n"),
            Mutant("missing.py", "f", 1, "return value -> None", "x = 1\n"),
            _value_mutant("while True:\n    pass\n"),
            _value_mutant(HOG_SRC, "other.py"),
            *_value_mutants(0, 5, file="other.py"),
            *_value_mutants(2),
            *_value_mutants(9),  # over max_mutants
        ]
        results, outputs = {}, {}
        for workers in (1, 2, 4):
            results[workers] = parallel.run(
                mutants,
                workers,
                mutation_max_mutants=9,
                mutation_timeout=3,
                mutation_memory_limit=100,
            )
            outputs[workers] = capsys.readouterr().out
            copies = parallel.directories() - {parallel.path}
            assert len(copies) == (workers if workers > 1 else 0)

        one = results[1]
        assert one.killed == 4
        assert [s.mutation for s in one.survivors] == [mutants[i].description for i in (0, 6, 8)]
        assert (one.errored, one.timed_out, one.skipped) == (
            [mutants[3]],
            [mutants[4]],
            mutants[9:],
        )
        assert [line.split(":")[1].strip() for line in outputs[1].splitlines()] == [
            "mod.py",
            "other.py",
        ]
        assert results[2] == results[4] == one
        assert outputs[2] == outputs[4] == outputs[1]

    def test_one_worker_makes_no_copy_and_no_thread(self, parallel, monkeypatch):
        parallel.set_up(VALUE_CHECK)
        git_calls: list[tuple] = []
        commands: list[str] = []
        real_run = mutation.run_shell

        def recording_run(command, **kwargs):
            commands.append(command)
            return real_run(command, **kwargs)

        def no_thread(self):
            raise AssertionError("a thread was started")

        monkeypatch.setattr(mutation, "run_shell", recording_run)
        monkeypatch.setattr("autoloop.mutation_copies._git", lambda *args: git_calls.append(args))
        monkeypatch.setattr(threading.Thread, "start", no_thread)
        result = parallel.run(_value_mutants(2, 3, 4, 0), workers=1)
        assert (result.killed, result.survived) == (2, 2)
        assert git_calls == []
        assert commands == [_python("check.py")] * 5  # the unmutated run and 4 mutants

    def test_repo_is_not_written_to(self, parallel):
        parallel.set_up(VALUE_CHECK)
        before = _mtimes(parallel.path)
        result = parallel.run(_value_mutants(2, 3, 4, 0))
        assert (result.killed, result.survived) == (2, 2)
        assert len(parallel.directories() - {parallel.path}) == 2
        assert _mtimes(parallel.path) == before

    def test_nothing_is_copied_unless_the_unmutated_tests_pass(self, parallel, monkeypatch):
        parallel.set_up("raise SystemExit(1)\n")
        monkeypatch.setattr(mutation, "mutation_copies", lambda *args: pytest.fail("copied"))
        result = parallel.run(_value_mutants(2, 3, 4, 5))
        assert result.not_scored == "the unmutated tests fail"
        assert parallel.runs == []

    def test_endless_find_all_is_stopped_with_two_workers(self, parallel, orphan_probe, capsys):
        """The case from #650, which a memory limit stops long before the timeout."""
        parallel.set_up(FIND_ALL_CHECK, finder=FIND_ALL_SRC)
        line = next(n for n, t in enumerate(FIND_ALL_SRC.split("\n"), 1) if "start = index" in t)
        endless = next(
            m
            for m in mutate_source("finder.py", FIND_ALL_SRC, [(line, line)])
            if m.description == "drop statement `Assign`"
        )
        harmless = [Mutant("finder.py", "find_all", 1, f"none {i}", FIND_ALL_SRC) for i in range(3)]
        started = time.monotonic()
        result = parallel.run(
            [endless, *harmless],
            mutation_test_cmd=f"{_python('check.py')} {shlex.quote(str(orphan_probe.pid_file))}",
            mutation_timeout=120,
            mutation_memory_limit=150,
        )
        assert time.monotonic() - started < 60
        assert (result.killed, result.survived, result.timed_out) == (1, 3, [])
        assert capsys.readouterr().out == (
            f"Mutant stopped for memory (over 150 MB): finder.py:{line} in find_all: "
            "drop statement `Assign`\n"
        )
        assert parallel.path not in parallel.directories()
        assert orphan_probe.alive() == []

    @pytest.mark.parametrize("alone", ["survived", "killed", "timed out"])
    def test_mutant_slow_only_next_to_others_is_run_again_alone(self, parallel, alone):
        in_repo = {"survived": "pass", "killed": "sys.exit(1)", "timed out": "time.sleep(60)"}
        parallel.set_up(
            "import os, sys, time, mod\n"
            "if mod.VALUE == 7:\n"
            f"    if os.getcwd() == {str(parallel.path.resolve())!r}:\n"
            f"        {in_repo[alone]}\n"
            "    else:\n"
            "        time.sleep(60)\n"
        )
        mutants = _value_mutants(2, 7, 3, 4)
        result = parallel.run(mutants, mutation_timeout=3)
        assert result.killed == (alone == "killed")
        assert result.timed_out == (mutants[1:2] if alone == "timed out" else [])
        survivors = mutants if alone == "survived" else [mutants[0], *mutants[2:]]
        assert [s.mutation for s in result.survivors] == [m.description for m in survivors]
        assert [m for m, path, *_ in parallel.runs if path == parallel.path] == [mutants[1]]
        assert parallel.runs[-1][:2] == (mutants[1], parallel.path)
        parallel.assert_repo_runs_were_alone()


class TestWorkerCount:
    @pytest.fixture(autouse=True)
    def memory_readable(self, monkeypatch):
        monkeypatch.setattr(mutation, "group_memory_readable", lambda: True)

    @pytest.fixture(params=["linux", "darwin"])
    def eight_gb_budget(self, request, monkeypatch):
        """A budget of 8192 MB, found in the way that each platform needs."""
        monkeypatch.setattr(mutation, "sys", SimpleNamespace(platform=request.param))
        if request.param == "linux":
            meminfo = f"MemTotal: 99999999 kB\nMemFree: 5 kB\nMemAvailable:   {32 * 1024**2 // 3 + 1} kB\n"
            monkeypatch.setattr(Path, "read_text", lambda path: meminfo)
            monkeypatch.setattr(os, "sysconf", lambda name: pytest.fail("used sysconf"))
        else:
            sizes = {"SC_PAGE_SIZE": 16384, "SC_PHYS_PAGES": 1024**2}
            monkeypatch.setattr(Path, "read_text", lambda path: pytest.fail("used /proc"))
            monkeypatch.setattr(os, "sysconf", sizes.__getitem__)

    @pytest.mark.parametrize(
        ("workers", "mutants", "memory_limit", "count", "reason"),
        [
            (3, 20, 1024, 3, ""),
            (8, 20, 1024, 8, ""),
            (4, 7, 1024, 3, "at least 2 mutants, and 7 will run"),
            (4, 1, 1024, 1, "at least 2 mutants, and 1 will run"),
            (9, 20, 1024, 8, "together may use 8192 MB"),
            (4, 20, 4096, 2, "each one may use 4096 MB"),
            (4, 20, 4097, 1, "each one may use 4097 MB"),
            (4, 20, 9000, 1, "each one may use 9000 MB"),
            (2, 20, 0, 1, "`mutation.memory_limit` is off"),
        ],
    )
    def test_smallest_cap_applies(
        self, eight_gb_budget, workers, mutants, memory_limit, count, reason
    ):
        config = AutoLoopConfig(mutation_workers=workers, mutation_memory_limit=memory_limit)
        actual, why = mutation._worker_count(mutants, config)
        assert actual == count
        assert reason in why
        assert bool(why) is (count < workers)

    @pytest.mark.parametrize("platform", ["linux", "darwin"])
    @pytest.mark.parametrize("problem", ["missing", "error"])
    def test_unknown_memory(self, monkeypatch, platform, problem):
        def read(result):
            def fake(*args):
                if problem == "error":
                    raise OSError("no")
                return result

            return fake

        monkeypatch.setattr(mutation, "sys", SimpleNamespace(platform=platform))
        monkeypatch.setattr(Path, "read_text", read("MemTotal: 5 kB\n"))
        monkeypatch.setattr(os, "sysconf", read(-1))
        assert mutation._memory_budget_mb() is None

    def test_real_memory_budget(self):
        assert mutation._memory_budget_mb() > 0

    @pytest.mark.parametrize(
        ("name", "value", "mutants", "reason"),
        [
            ("_memory_budget_mb", 1999, 4, "all workers together may use 1999 MB"),
            ("_memory_budget_mb", None, 4, "the available memory can't be found"),
            ("group_memory_readable", False, 4, "memory of a process group can't be read"),
            ("group_memory_readable", True, 3, "each worker needs at least 2 mutants, and 3"),
        ],
    )
    def test_one_worker_is_explained(
        self, parallel, monkeypatch, capsys, name, value, mutants, reason
    ):
        monkeypatch.setattr(mutation, name, lambda: value)
        monkeypatch.setattr(mutation, "mutation_copies", lambda *args: pytest.fail("copied"))
        parallel.set_up(VALUE_CHECK)
        result = parallel.run(_value_mutants(2, 3, 4, 0)[:mutants])
        assert result.killed == 2
        out = capsys.readouterr().out
        assert out.startswith("Using 1 mutation worker instead of 2: ")
        assert reason in out
        assert parallel.directories() == {parallel.path}

    def test_fewer_workers_are_explained(self, parallel, capsys):
        parallel.set_up(VALUE_CHECK)
        parallel.run([*_value_mutants(2, 3, 4, 0), *_value_mutants(9)], workers=4)
        assert capsys.readouterr().out == (
            "Using 2 mutation workers instead of 4: "
            "each worker needs at least 2 mutants, and 5 will run\n"
        )
        assert len(parallel.directories()) == 2

    def test_only_mutants_within_max_mutants_count(self, parallel, capsys):
        parallel.set_up(VALUE_CHECK)
        parallel.run(_value_mutants(2, 3, 4, 0, 5, 6), mutation_max_mutants=3)
        assert "and 3 will run" in capsys.readouterr().out


class TestControls:
    def test_files_loaded_from_the_original_repo(self, parallel, capsys):
        """An editable install makes the tests in every copy import the original."""
        parallel.set_up(f"import sys\nsys.path.insert(0, {str(parallel.path)!r})\n{VALUE_CHECK}")
        mutants = _value_mutants(2, 3, 4, 0)
        result = parallel.run(mutants)
        out = capsys.readouterr().out
        assert out.startswith("Using 1 mutation worker instead of 2: ")
        assert "don't load the mutated files from their own copy only: mod.py\n" in out
        assert parallel.directories() == {parallel.path}
        assert (result.killed, result.survived) == (2, 2)
        assert result == parallel.run(mutants, workers=1)

    def test_one_file_from_the_copy_and_one_from_the_original(self, parallel, capsys):
        parallel.set_up(
            "import runpy, mod\n"
            f"original = runpy.run_path({str(parallel.path / 'original.py')!r})\n"
            "assert mod.VALUE < 3 and original['VALUE'] < 3\n",
            mod="VALUE = 1\n",
            original="VALUE = 1\n",
        )
        # Alternate, to check that the order of the mutants is kept.
        pairs = zip(_value_mutants(2, 3, 0), _value_mutants(2, 3, 0, file="original.py"))
        mutants = [mutant for pair in pairs for mutant in pair]
        result = parallel.run(mutants)
        assert capsys.readouterr().out == (
            "Mutants in these files run one at a time, because the tests don't load the files "
            "from their own copy only: original.py\n"
        )
        assert parallel.path not in parallel.directories("mod.py")
        assert parallel.directories("original.py") == {parallel.path}
        parallel.assert_repo_runs_were_alone()
        assert (result.killed, result.survived) == (2, 4)
        assert result == parallel.run(mutants, workers=1)

    def test_file_loaded_from_the_copy_and_from_the_original(self, parallel, capsys):
        """Tests import the copy, and a command they start imports the installed original.

        The command would never see a mutant in a copy, so a mutant only it notices would survive.
        """
        command = f"import sys; sys.path.insert(0, {str(parallel.path)!r}); {VALUE_CHECK.strip()}"
        parallel.set_up(
            "import subprocess, sys, mod\n"
            f"sys.exit(subprocess.run([sys.executable, '-c', {command!r}]).returncode)\n"
        )
        mutants = _value_mutants(2, 3, 4, 0)
        result = parallel.run(mutants)
        assert "don't load the mutated files from their own copy only: mod.py" in (
            capsys.readouterr().out
        )
        assert (result.killed, result.survived) == (2, 2)
        assert result == parallel.run(mutants, workers=1)

    def test_tests_that_need_the_same_lock(self, parallel, capsys, tmp_path):
        """A lock file outlives a killed process, so no control run may be cut short either."""
        lock = str(tmp_path / "lock")
        parallel.set_up(
            "import os, time\n"
            f"os.close(os.open({lock!r}, os.O_CREAT | os.O_EXCL))\n"
            f"time.sleep(1)\nos.unlink({lock!r})\nimport mod\n"
        )
        result = parallel.run(_value_mutants(2, 3, 4, 0))
        out = capsys.readouterr().out
        assert out.startswith("Using 1 mutation worker instead of 2: ")
        assert "the unmutated tests don't pass side by side in separate copies: they fail" in out
        assert (result.killed, result.survived) == (0, 4)
        assert parallel.directories() == {parallel.path}

    @pytest.mark.parametrize(
        ("outcome", "reason"),
        [
            (FAIL, "they fail"),
            (TIMEOUT, "they don't finish within 14 seconds, twice `mutation.timeout`"),
            (OVER_MEMORY, "they use more than 512 MB (`mutation.memory_limit`)"),
        ],
        ids=["fails", "times-out", "over-memory"],
    )
    def test_failed_control_run(self, parallel, monkeypatch, capsys, outcome, reason):
        parallel.set_up(VALUE_CHECK)
        limits = []

        def fake_run(command, cwd, timeout, memory_limit, **kwargs):
            if cwd == parallel.path:
                return PASS
            limits.append((timeout, memory_limit))
            if len(limits) == 1:
                return PASS  # one failing copy is enough
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(mutation, "run_shell", fake_run)
        result = parallel.run(
            _value_mutants(2, 3, 4, 0), mutation_timeout=7, mutation_memory_limit=512
        )
        assert limits == [(14, 512)] * 2
        out = capsys.readouterr().out
        assert out.startswith("Using 1 mutation worker instead of 2: ")
        assert out.endswith(f"don't pass side by side in separate copies: {reason}\n")
        assert parallel.directories() == {parallel.path}
        assert result.survived == 4

    def test_tests_that_pass_with_broken_files(self, parallel, capsys):
        parallel.set_up("try:\n    import mod\nexcept Exception:\n    pass\n")
        result = parallel.run(_value_mutants(2, 3, 4, 0))
        assert capsys.readouterr().out == (
            "Using 1 mutation worker instead of 2: the tests still pass in a copy whose mutated "
            "files were broken on purpose\n"
        )
        assert parallel.directories() == {parallel.path}
        assert result.survived == 4

    def test_controls_leave_the_copies_unmutated(self, parallel, monkeypatch):
        parallel.set_up(VALUE_CHECK)
        seen = []
        recording_run = mutation._run_mutant

        def run(mutant, repo_dir, *args):
            seen.append((repo_dir / "mod.py").read_text())
            return recording_run(mutant, repo_dir, *args)

        monkeypatch.setattr(mutation, "_run_mutant", run)
        parallel.run(_value_mutants(2, 3, 4, 0))
        assert seen == ["VALUE = 1\n"] * 4

    def test_repo_that_cannot_be_copied(self, parallel, capsys):
        """A repo without a commit has nothing to base a worktree on."""
        _write(parallel.path, "check.py", VALUE_CHECK)
        _write(parallel.path, "mod.py", "VALUE = 1\n")
        result = parallel.run(_value_mutants(2, 3, 4, 0))
        assert "instead of 2: the repo can't be copied (git " in capsys.readouterr().out
        assert (result.killed, result.survived) == (2, 2)

    def test_no_mutant_can_be_applied(self, parallel, capsys):
        parallel.set_up(VALUE_CHECK)
        mutants = _value_mutants(2, 3, 4, 0, file="missing.py")
        assert parallel.run(mutants).errored == mutants
        assert "none of the mutants can be applied" in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("source", "before"),
        [
            ("x = 1\n", ""),
            ("# comment\n\nx = 1", "# comment\n\n"),
            ('"""Doc."""\nfrom __future__ import annotations\nx = 1\n', None),
            ("'''Doc\nstring'''\n\n@decorate\ndef f(): ...\n", "'''Doc\nstring'''\n\n"),
            ("'''Only a docstring'''", "'''Only a docstring'''"),
            ("# coding: latin-1\nx = 1\r\ny = 2\r\n", "# coding: latin-1\n"),
            ("", ""),
        ],
    )
    def test_break_source(self, source, before):
        if before is None:
            before = source.removesuffix("x = 1\n")
        broken = mutation._break_source(source.encode()).decode()
        statement = "\nraise RuntimeError('broken on purpose by autoloop')\n"
        assert broken == before + statement + source.removeprefix(before)
        with pytest.raises(RuntimeError, match="broken on purpose"):
            exec(compile(broken, "broken", "exec"), {})


LONG_WAIT = 60  # only a broken test waits this long


class TestParallelCleanup:
    @pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError])
    @pytest.mark.parametrize("stage", ["control", "mutants"])
    def test_interrupt_kills_the_tests_and_removes_the_copies(
        self, parallel, orphan_probe, error, stage
    ):
        condition = "True" if stage == "control" else "mod.VALUE == 7"
        parallel.set_up(
            "import os, time, mod\n"
            f"if os.getcwd() != {str(parallel.path.resolve())!r} and {condition}:\n"
            f"    with open({str(orphan_probe.pid_file)!r}, 'a') as f:\n"
            "        f.write(f'{os.getpid()} ')\n"
            f"    time.sleep({4 * LONG_WAIT})\n"
        )
        interrupted_at = []

        def interrupt_when_both_run():
            deadline = time.monotonic() + LONG_WAIT
            while len(orphan_probe.pids()) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            interrupted_at.append(time.monotonic())
            os.kill(os.getpid(), signal.SIGINT)

        def handler(signum, frame):
            raise error("stop")

        # Set even for KeyboardInterrupt: a shell's background job starts with SIGINT ignored.
        previous = signal.signal(signal.SIGINT, handler)
        thread = threading.Thread(target=interrupt_when_both_run)
        thread.start()
        try:
            with pytest.raises(error, match="stop"):
                parallel.run(_value_mutants(7, 7, 7, 7), mutation_timeout=3 * LONG_WAIT)
        finally:
            thread.join()
            signal.signal(signal.SIGINT, previous)
        # Ended by the interrupt, and not by the time limit of the mutants.
        assert time.monotonic() - interrupted_at[0] < LONG_WAIT
        assert len(orphan_probe.pids()) == 2
        assert orphan_probe.alive() == []

    def test_exception_in_a_worker_propagates(self, parallel, monkeypatch):
        parallel.set_up(VALUE_CHECK)

        def fail(*args):
            raise RuntimeError("boom")

        monkeypatch.setattr(mutation, "_run_mutant", fail)
        with pytest.raises(RuntimeError, match="boom"):
            parallel.run(_value_mutants(2, 3, 4, 0))

    def test_copy_of_a_dead_process_is_removed(self, parallel):
        parallel.set_up(VALUE_CHECK)
        script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from autoloop.mutation_copies import mutation_copies\n"
            "with mutation_copies(Path(sys.argv[1]), 1):\n"
            "    os._exit(0)\n"
        )
        subprocess.run([sys.executable, "-c", script, str(parallel.path)], check=True)
        assert len(list(parallel.temp.iterdir())) == 1
        parallel.run(_value_mutants(2, 3, 4, 0))  # checks that no copy is left

    def test_side_by_side_keeps_the_order(self):
        def task(item, stop):
            time.sleep(0.05 * (3 - item))
            return item * 10

        assert mutation._run_side_by_side(task, [0, 1, 2], 3) == [0, 10, 20]

    def test_side_by_side_stops_the_others_after_an_exception(self):
        stopped = []

        def task(item, stop):
            if item == 0:
                raise ValueError("boom")
            stopped.append(stop.wait(10))

        with pytest.raises(ValueError, match="boom"):
            mutation._run_side_by_side(task, [1, 0, *[2] * 20], 2)
        assert stopped and all(stopped)
        assert len(stopped) < 21  # items that had not started were dropped

    def test_side_by_side_notices_a_signal_that_does_not_wake_the_main_thread(self):
        """Regression: Ctrl-C right before the main thread began to wait only counted once a task
        had ended. The signal goes to another thread here, which has the same effect."""

        def interrupt(signum, frame):
            raise RuntimeError("stop")

        stopped = []

        def task(item, stop):
            if item == 0:
                time.sleep(0.5)  # the main thread waits by then
                signal.pthread_kill(threading.get_ident(), signal.SIGINT)
            stopped.append(stop.wait(LONG_WAIT))

        previous = signal.signal(signal.SIGINT, interrupt)
        try:
            with pytest.raises(RuntimeError, match="stop"):
                mutation._run_side_by_side(task, [0, 1], 2)
        finally:
            signal.signal(signal.SIGINT, previous)
        assert stopped == [True, True]

    def test_replaced_files_are_restored_after_an_exception(self, tmp_path):
        path = tmp_path / "f.py"
        path.write_bytes(b"old\r\n")
        with pytest.raises(ValueError):
            with mutation._replaced_files({path: b"new"}):
                assert path.read_bytes() == b"new"
                raise ValueError
        assert path.read_bytes() == b"old\r\n"


# --- The changed tests first ---

LIMITS_SRC = """\
def grade(points):
    if points > 10:
        return "high"
    if points < 0:
        return "wrong"
    return "low"


def last(items):
    index = 0
    while index < len(items) - 1:
        index += 1
    spare = index + 1
    return items[index]
"""
# Two changed tests, one of them with an awkward name, and one that the pull request didn't touch.
TEST_FILES = {
    "tests/test_high.py": "assert limits.grade(11) == 'high' and limits.grade(10) == 'low'",
    "tests/test_it's $(touch oops) last.py": "assert limits.last([1, 2, 3]) == 3",
    "tests/test_wrong.py": "assert limits.grade(-1) == 'wrong' and limits.grade(0) == 'low'",
}
CHANGED = list(TEST_FILES)[:2]


class TestChangedTestsFirst:
    @pytest.fixture()
    def limits(self, parallel):
        """A repo in which only a test outside of CHANGED catches some of the mutants."""
        for name, check in TEST_FILES.items():
            _write(
                parallel.path,
                name,
                f"import sys; sys.path.insert(0, '.')\nimport limits\n{check}\n",
            )
        parallel.set_up("", limits=LIMITS_SRC)
        self.each = f'do {shlex.quote(sys.executable)} "$file" || exit 1; done'
        self.settings = {
            "mutation_test_cmd": f"for file in tests/*.py; {self.each}",
            "mutation_timeout": 60,
            "mutation_max_mutants": 100,
        }
        return parallel

    def _run(self, limits, mutants, workers=1, changed=CHANGED, targeted=None):
        """Run the mutants with the changed tests first."""
        command = targeted or f"for file in {{files}}; {self.each}"
        return limits.run(
            mutants, workers, changed, **{**self.settings, "mutation_targeted_cmd": command}
        )

    @pytest.mark.parametrize("workers", [1, 2])
    def test_same_result_as_the_full_command(self, limits, capsys, workers):
        mutants = mutate_source("limits.py", LIMITS_SRC, [(1, 6), (13, 14)])
        full = limits.run(mutants, workers, **self.settings)
        assert "changed tests" not in capsys.readouterr().out

        result = self._run(limits, mutants, workers)

        assert result == full
        assert result.killed and result.survived
        out = capsys.readouterr().out
        caught, total, timed_out, needed = map(int, re.findall(r"\d+", out.splitlines()[-1]))
        assert total == len(mutants) == caught + timed_out + needed
        # Some of those that needed the full command were caught by it.
        assert caught and needed > result.survived

    @pytest.mark.parametrize(
        ("outcome", "killed", "timed_out"),
        [(FAIL, 1, 0), (OVER_MEMORY, 1, 0), (TIMEOUT, 0, 1)],
        ids=["fails", "over-memory", "times-out"],
    )
    def test_full_command_runs_only_if_the_changed_tests_pass(
        self, repo, capsys, outcome, killed, timed_out
    ):
        cfg = AutoLoopConfig(verify_cmd="all", mutation_targeted_cmd="some {files}")
        # Both commands on the unmutated code, one mutant for each case.
        outcomes = [PASS, PASS, outcome, PASS, PASS]
        with patch("autoloop.mutation.run_shell", side_effect=outcomes) as run:
            result = run_mutants(_fake_mutants(2), repo, cfg, ["a.py"])
        commands = [call.args[0] for call in run.call_args_list]
        assert commands == ["all", "some a.py", "some a.py", "some a.py", "all"]
        assert len({str(call.kwargs["timeout"]) for call in run.call_args_list}) == 1
        assert (result.killed, result.survived, len(result.timed_out)) == (killed, 1, timed_out)
        assert result.not_scored == ""
        assert capsys.readouterr().out.endswith(
            f"The changed tests caught {killed} of 2 mutants, {timed_out} timed out in them, "
            "and 1 needed the full test command\n"
        )

    @pytest.mark.parametrize(
        ("outcome", "reason"),
        [
            (FAIL, "the changed tests alone fail"),
            (TIMEOUT, "the changed tests alone don't finish within 7 seconds"),
            (OVER_MEMORY, "the changed tests alone use more than 512 MB"),
        ],
        ids=["fails", "times-out", "over-memory"],
    )
    def test_not_used_unless_they_pass_on_the_unmutated_code(self, repo, capsys, outcome, reason):
        cfg = AutoLoopConfig(
            verify_cmd="all",
            mutation_targeted_cmd="some {files}",
            mutation_timeout=7,
            mutation_memory_limit=512,
            mutation_threshold=80,
        )
        with patch("autoloop.mutation.run_shell", side_effect=[PASS, outcome, FAIL]) as run:
            result = run_mutants(_fake_mutants(1), repo, cfg, ["a.py"])
        assert [call.args[0] for call in run.call_args_list] == ["all", "some a.py", "all"]
        assert (result.killed, result.passed, result.not_scored) == (1, True, "")
        out = capsys.readouterr().out
        assert f"Using only the full test command, because {reason}" in out
        assert "The changed tests caught" not in out

    def test_shows_why_they_do_not_run(self, repo, capsys):
        cfg = AutoLoopConfig(verify_cmd="true", mutation_targeted_cmd="echo no {files}; exit 5")
        run_mutants(_fake_mutants(1), repo, cfg, ["a.py"])
        assert "The end of their output:\nno a.py\n" in capsys.readouterr().out

    @pytest.mark.parametrize("workers", [1, 2])
    def test_mutant_that_makes_them_skip_is_not_caught(self, parallel, workers):
        """Regression: pytest exits with 5 if it ran no tests, and that counted as caught."""
        changed = (
            "import mod, pytest\n"
            "if mod.VALUE != 1:\n"
            "    pytest.skip('off', allow_module_level=True)\n"
            "def test_value():\n"
            "    assert mod.VALUE == 1\n"
        )
        _write(parallel.path, "test_new.py", changed)
        _write(
            parallel.path, "test_old.py", "import mod\ndef test_old():\n    assert mod.VALUE < 3\n"
        )
        parallel.set_up("")
        pytest_command = f"{_python('-m')} pytest -q -x -p no:cacheprovider "

        result = parallel.run(
            _value_mutants(2, 3, 0, 4),
            workers,
            ["test_new.py"],
            mutation_test_cmd=f"{pytest_command} test_new.py test_old.py",
            mutation_targeted_cmd=f"{pytest_command} {{files}}",
            mutation_timeout=60,
        )

        assert (result.killed, result.survived) == (2, 2)

    def test_too_many_files_for_one_command(self, repo, capsys):
        files = [f"tests/test_{'x' * 200}_{n}.py" for n in range(20_000)]
        cfg = AutoLoopConfig(verify_cmd="true", mutation_targeted_cmd="true {files}")
        result = run_mutants(_fake_mutants(1), repo, cfg, files)
        assert result.survived == 1
        out = capsys.readouterr().out
        assert "Using only the full test command, because the changed tests alone can't be " in out
        assert "The changed tests caught" not in out

    def test_no_changed_tests(self, repo, capsys):
        cfg = AutoLoopConfig(verify_cmd="all", mutation_targeted_cmd="some {files}")
        with patch("autoloop.mutation.run_shell", side_effect=[PASS, FAIL]) as run:
            run_mutants(_fake_mutants(1), repo, cfg, [])
        assert [call.args[0] for call in run.call_args_list] == ["all", "all"]
        assert "because no test file was added or changed" in capsys.readouterr().out

    def test_not_used_in_copies_in_which_they_fail(self, limits, capsys):
        """A copy lacks ignored files. Every mutant would count as caught there."""
        _write(limits.path, ".gitignore", "tool\n")
        _commit(limits.path)
        _write(limits.path, "tool", "exit 0\n")
        mutants = [_value_mutant(f"{LIMITS_SRC}\n# {n}\n", "limits.py") for n in range(4)]

        result = self._run(limits, mutants, workers=2, targeted="sh ./tool {files}")

        assert (result.killed, result.survived) == (0, 4)
        assert len(limits.directories() - {limits.path}) == 2
        out = capsys.readouterr().out
        assert "because the changed tests in a copy of the repo fail" in out
        assert "caught 0 of 4 mutants" in out


@pytest.mark.parametrize(
    ("files", "command"),
    [
        (["tests/test_a.py"], "run tests/test_a.py -x"),
        (["a b.py", "it's.py", "$(x).py"], "run 'a b.py' 'it'\"'\"'s.py' '$(x).py' -x"),
        (["-k.py", "@a.py"], "run ./-k.py ./@a.py -x"),
        ([], ""),
    ],
    ids=["plain", "quoted", "option", "none"],
)
def test_targeted_command(files, command):
    cfg = AutoLoopConfig(mutation_targeted_cmd="run {files} -x")
    assert mutation.targeted_command(files, cfg) == command
    assert mutation.targeted_command(files, AutoLoopConfig()) == ""

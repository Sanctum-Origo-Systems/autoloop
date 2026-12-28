"""Tests for autoloop.mutation: diff hunk parsing, changed-line AST mutants, mutant runner."""

from __future__ import annotations

import ast
import os
import py_compile
import shlex
import subprocess
import sys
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
from autoloop.shell import MemoryLimitExceeded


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
        ("outcome", "message"),
        [
            (FAIL, "the unmutated tests fail"),
            (TIMEOUT, "the unmutated tests don't finish within 7 seconds (`mutation.timeout`)"),
            (OVER_MEMORY, "the unmutated tests use more than 512 MB (`mutation.memory_limit`)"),
        ],
        ids=["fails", "times-out", "over-memory"],
    )
    def test_no_mutant_runs_unless_unmutated_tests_pass(self, repo, capsys, outcome, message):
        cfg = AutoLoopConfig(mutation_timeout=7, mutation_memory_limit=512, mutation_threshold=80)
        with patch("autoloop.mutation.run_shell", side_effect=[outcome]) as run:
            result = run_mutants(_fake_mutants(2), repo, cfg)
        assert run.call_count == 1
        assert result.not_scored == message
        assert (result.killed, result.survived, result.timed_out) == (0, 0, [])
        assert result.kill_rate is None
        assert result.passed is False
        assert "Mutant stopped for memory" not in capsys.readouterr().out

    def test_same_limits_as_a_mutant(self, repo):
        cfg = AutoLoopConfig(mutation_timeout=7, mutation_memory_limit=512)
        with patch("autoloop.mutation.run_shell", side_effect=_ok) as run:
            run_mutants(_fake_mutants(1), repo, cfg)
        unmutated, mutant = (
            (c.args, {k: v for k, v in c.kwargs.items() if k != "env"}) for c in run.call_args_list
        )
        assert unmutated == mutant
        assert (mutant[1]["timeout"], mutant[1]["memory_limit"]) == (7, 512)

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

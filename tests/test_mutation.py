"""Tests for autoloop.mutation: diff hunk parsing and changed-line AST mutants."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from autoloop import mutation
from autoloop.mutation import (
    MODULE_PLACEHOLDER,
    collect_diff,
    generate_mutants,
    mutate_source,
    parse_diff_hunks,
)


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


class TestCollectDiff:
    def test_runs_git_diff_main_branch(self, tmp_path):
        fake = subprocess.CompletedProcess([], 0, stdout="diff text", stderr="")
        with patch.object(mutation.subprocess, "run", return_value=fake) as run:
            assert collect_diff("feature", tmp_path) == "diff text"
        assert run.call_args.args[0] == ["git", "diff", "main..feature"]
        assert run.call_args.kwargs["cwd"] == tmp_path

    def test_raises_on_git_failure(self):
        fake = subprocess.CompletedProcess([], 128, stdout="", stderr="bad revision")
        with patch.object(mutation.subprocess, "run", return_value=fake):
            with pytest.raises(RuntimeError, match="bad revision"):
                collect_diff("missing")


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

"""Changed-line AST mutator: parse diff hunks and generate mutants on changed Python lines.

Read-only: files and diffs are read, the working tree is never modified. Each mutant
carries the full mutated source text so a caller can apply it wherever it likes.
"""

from __future__ import annotations

import ast
import fnmatch
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

MODULE_PLACEHOLDER = "<module>"

_HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

_COMPARE_FLIPS: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.GtE,
    ast.LtE: ast.Gt,
    ast.Gt: ast.LtE,
    ast.GtE: ast.Lt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}

_COMPARE_SYMBOLS: dict[type[ast.cmpop], str] = {
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.Eq: "==",
    ast.NotEq: "!=",
    ast.Is: "is",
    ast.IsNot: "is not",
    ast.In: "in",
    ast.NotIn: "not in",
}

_DROPPABLE_STMTS = (
    ast.Expr,
    ast.Assign,
    ast.AugAssign,
    ast.AnnAssign,
    ast.Raise,
    ast.Assert,
    ast.Delete,
)


@dataclass(frozen=True)
class Mutant:
    """One mutation of a changed line in a Python file."""

    file: str
    function: str
    line: int
    description: str
    source: str


def collect_diff(branch: str, repo_dir: Path | None = None) -> str:
    """Return the unified diff of `main..branch`. Raises RuntimeError if git fails."""
    result = subprocess.run(
        ["git", "diff", f"main..{branch}"],
        capture_output=True,
        text=True,
        cwd=repo_dir,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git diff main..{branch} failed: {result.stderr.strip()}")
    return result.stdout


def _diff_path(header: str) -> str | None:
    """Extract the path from a `+++ ` header line, or None for /dev/null."""
    path = header[4:].split("\t", 1)[0].rstrip("\r")
    if path == "/dev/null":
        return None
    return path[2:] if path.startswith("b/") else path


def parse_diff_hunks(diff_text: str) -> dict[str, list[tuple[int, int]]]:
    """Map each file in a unified diff to inclusive (start, end) ranges of added lines.

    Line numbers refer to the new version of the file. Files whose hunks only delete
    lines map to an empty list; deleted files are omitted.
    """
    ranges: dict[str, list[tuple[int, int]]] = {}
    current: list[tuple[int, int]] | None = None
    old_left = new_left = 0
    new_line = 0

    for line in diff_text.split("\n"):
        if old_left > 0 or new_left > 0:
            if line.startswith("+"):
                if current is not None:
                    if current and current[-1][1] == new_line - 1:
                        current[-1] = (current[-1][0], new_line)
                    else:
                        current.append((new_line, new_line))
                new_line += 1
                new_left -= 1
            elif line.startswith("-"):
                old_left -= 1
            elif line.startswith("\\"):
                pass
            else:
                new_line += 1
                new_left -= 1
                old_left -= 1
            continue

        if line.startswith("diff --git "):
            current = None
        elif line.startswith("+++ "):
            path = _diff_path(line)
            current = None if path is None else ranges.setdefault(path, [])
        elif match := _HUNK_RE.match(line):
            old_left = int(match.group(1)) if match.group(1) is not None else 1
            new_line = int(match.group(2))
            new_left = int(match.group(3)) if match.group(3) is not None else 1

    return ranges


def _replace_segment(lines: list[str], node: ast.AST, text: str) -> str:
    """Return the source with a single-line node's span replaced by `text`."""
    index = node.lineno - 1
    raw = lines[index].encode()
    new_line = raw[: node.col_offset].decode() + text + raw[node.end_col_offset :].decode()
    return "\n".join(lines[:index] + [new_line] + lines[index + 1 :])


def _node_mutations(node: ast.AST) -> list[tuple[str, str]]:
    """Return (replacement text, description) pairs for a single-line node."""
    out: list[tuple[str, str]] = []
    if isinstance(node, ast.Compare):
        for i, op in enumerate(node.ops):
            flipped = _COMPARE_FLIPS.get(type(op))
            if flipped is None:
                continue
            ops = list(node.ops)
            ops[i] = flipped()
            new = ast.Compare(left=node.left, ops=ops, comparators=node.comparators)
            desc = f"comparison `{_COMPARE_SYMBOLS[type(op)]}` -> `{_COMPARE_SYMBOLS[flipped]}`"
            out.append((ast.unparse(new), desc))
    elif isinstance(node, ast.BoolOp):
        old, new_op = ("and", ast.Or()) if isinstance(node.op, ast.And) else ("or", ast.And())
        new_name = "or" if old == "and" else "and"
        out.append(
            (
                ast.unparse(ast.BoolOp(op=new_op, values=node.values)),
                f"boolean `{old}` -> `{new_name}`",
            )
        )
    elif (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
    ):
        for delta in (1, -1):
            value = node.value + delta
            text = f"({value})" if value < 0 else str(value)
            out.append((text, f"constant {node.value} -> {value}"))
    elif isinstance(node, ast.Return) and node.value is not None:
        value = node.value
        if isinstance(value, ast.Constant) and value.value is None:
            return out
        if isinstance(value, ast.Constant) and isinstance(value.value, bool):
            swapped = not value.value
            out.append((f"return {swapped}", f"return value -> {swapped}"))
        else:
            out.append(("return None", "return value -> None"))
    if isinstance(node, _DROPPABLE_STMTS):
        is_docstring = isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        is_bare_annotation = isinstance(node, ast.AnnAssign) and node.value is None
        if not is_docstring and not is_bare_annotation:
            out.append(("pass", f"drop statement `{type(node).__name__}`"))
    return out


def _walk(node: ast.AST, scope: list[str]):
    """Yield (node, enclosing qualified name) pairs in source order."""
    for child in ast.iter_child_nodes(node):
        yield child, ".".join(scope) or MODULE_PLACEHOLDER
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield from _walk(child, scope + [child.name])
        else:
            yield from _walk(child, scope)


def mutate_source(path: str, source: str, ranges: list[tuple[int, int]]) -> list[Mutant]:
    """Generate mutants for nodes that sit on a single changed line of `source`.

    Raises SyntaxError or ValueError if `source` cannot be parsed.
    """
    tree = ast.parse(source)
    changed = {n for start, end in ranges for n in range(start, end + 1)}
    lines = source.split("\n")
    found: list[tuple[int, int, int, Mutant]] = []
    for node, function in _walk(tree, []):
        lineno = getattr(node, "lineno", None)
        if lineno is None or lineno not in changed or node.end_lineno != lineno:
            continue
        for order, (text, description) in enumerate(_node_mutations(node)):
            mutated = _replace_segment(lines, node, text)
            if mutated == source:
                continue
            try:
                ast.parse(mutated)
            except SyntaxError:
                continue
            mutant = Mutant(path, function, lineno, description, mutated)
            found.append((lineno, node.col_offset, order, mutant))
    found.sort(key=lambda item: item[:3])
    return [item[3] for item in found]


def generate_mutants(
    diff_text: str,
    repo_dir: Path | None = None,
    test_pattern: str = "",
    max_mutants: int | None = None,
) -> tuple[list[Mutant], list[str]]:
    """Generate mutants on changed lines of the Python files in a unified diff.

    Returns (mutants, skipped). Non-Python files and Python files that cannot be read
    or parsed are listed in `skipped`. Files matching `test_pattern` are excluded.
    Ordering is deterministic; at most `max_mutants` are returned when it is set.
    """
    base = repo_dir or Path()
    mutants: list[Mutant] = []
    skipped: list[str] = []
    for path, ranges in sorted(parse_diff_hunks(diff_text).items()):
        if test_pattern and fnmatch.fnmatch(path, test_pattern):
            continue
        if not path.endswith(".py"):
            skipped.append(path)
            continue
        if not ranges:
            continue
        try:
            source = (base / path).read_text(encoding="utf-8")
            mutants.extend(mutate_source(path, source, ranges))
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
            skipped.append(path)
    if max_mutants is not None:
        mutants = mutants[: max(max_mutants, 0)]
    return mutants, skipped

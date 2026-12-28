"""Changed-line AST mutator: parse diff hunks, generate mutants, and run tests against them.

Mutant generation is read-only: files and diffs are read, the working tree is never
modified. Each mutant carries the full mutated source text. `run_mutants` applies each
mutant in place for its test run and restores the original bytes afterwards.
"""

from __future__ import annotations

import ast
import fnmatch
import math
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from autoloop.config import AutoLoopConfig, default_branch_ref
from autoloop.shell import MemoryLimitExceeded, run_shell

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


def collect_diff(
    branch: str, repo_dir: Path | None = None, cfg: AutoLoopConfig | None = None
) -> str:
    """Return the unified diff of `origin/<default branch>...branch`.

    The default branch comes from *cfg*, or is detected in *repo_dir* when no
    config is given. Raises RuntimeError if git fails.
    """
    base = default_branch_ref(cfg or AutoLoopConfig(project_dir=str(repo_dir or "")))
    result = subprocess.run(
        ["git", "diff", f"{base}...{branch}"],
        capture_output=True,
        text=True,
        cwd=repo_dir,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git diff {base}...{branch} failed: {result.stderr.strip()}")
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


@dataclass(frozen=True)
class Survivor:
    """A mutant the tests did not catch."""

    file: str
    function: str
    mutation: str


@dataclass(frozen=True)
class MutationResult:
    """Outcome of running the test command against a list of mutants.

    `skipped` holds mutants left untested because of `mutation.max_mutants`; `errored`
    holds mutants that could not be applied; `timed_out` holds mutants whose tests did not
    finish. None of them counts toward the kill rate.

    `not_scored` says why the result can't be trusted, or is "" when it can. `kill_rate` is
    None for such a result, and when the only mutants that ran timed out. `warning` says that
    the unmutated tests come close to the timeout.
    """

    killed: int
    survived: int
    kill_rate: float | None
    passed: bool
    survivors: list[Survivor] = field(default_factory=list)
    skipped: list[Mutant] = field(default_factory=list)
    errored: list[Mutant] = field(default_factory=list)
    timed_out: list[Mutant] = field(default_factory=list)
    not_scored: str = ""
    warning: str = ""


def _mutant_target(repo_dir: Path, path: str) -> Path | None:
    """Resolve a mutant's file under `repo_dir`, or None if it is missing or outside it."""
    root = repo_dir.resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return None
    return target


def _test_run_failed(command: str, repo_dir: Path, timeout: int, memory_limit: int = 0) -> bool:
    """Run `command` with a fresh bytecode cache. Return True on non-zero exit.

    Raises subprocess.TimeoutExpired if the run took longer than `timeout` seconds, and
    MemoryLimitExceeded if it used more than `memory_limit` MB (0 = no limit).
    """
    with tempfile.TemporaryDirectory(prefix="autoloop-pycache-") as pycache:
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": pycache}
        result = run_shell(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=repo_dir,
            env=env,
            timeout=timeout,
            memory_limit=memory_limit,
        )
    return result.returncode != 0


def _run_mutant(
    mutant: Mutant, repo_dir: Path, command: str, timeout: int, memory_limit: int
) -> bool | None:
    """Apply one mutant, run the tests, and restore the file.

    Returns True if killed, False if survived, None if the mutant could not be applied.
    Raises subprocess.TimeoutExpired or MemoryLimitExceeded, after restoring the file, if the
    run went over `timeout` or `memory_limit`.
    """
    target = _mutant_target(repo_dir, mutant.file)
    if target is None:
        return None
    try:
        original = target.read_bytes()
    except OSError:
        return None
    try:
        try:
            target.write_text(mutant.source, encoding="utf-8")
        except OSError:
            return None
        return _test_run_failed(command, repo_dir, timeout, memory_limit)
    finally:
        target.write_bytes(original)


def _check_unmutated_run(
    command: str, repo_dir: Path, timeout: int, memory_limit: int
) -> tuple[str, str]:
    """Run the tests once on the unmutated code, under the same limits as a mutant.

    Returns (reason, warning). `reason` says why no mutant can be scored, or is "" if the
    tests passed. `warning` is set if they passed but took more than half of `timeout`.
    """
    started = time.monotonic()
    try:
        failed = _test_run_failed(command, repo_dir, timeout, memory_limit)
    except subprocess.TimeoutExpired:
        unit = "second" if timeout == 1 else "seconds"
        return f"the unmutated tests don't finish within {timeout} {unit} (`mutation.timeout`)", ""
    except MemoryLimitExceeded:
        return f"the unmutated tests use more than {memory_limit} MB (`mutation.memory_limit`)", ""
    elapsed = time.monotonic() - started
    if failed:
        return "the unmutated tests fail", ""
    if elapsed <= timeout / 2:
        return "", ""
    suggested = math.ceil(elapsed * 3 / 10) * 10
    return "", (
        f"the unmutated tests took {elapsed:.1f} seconds, more than half of `mutation.timeout` "
        f"({timeout}). Set `mutation.timeout` to {suggested}."
    )


def run_mutants(mutants: list[Mutant], repo_dir: Path, config: AutoLoopConfig) -> MutationResult:
    """Run `mutation.test_cmd` (or `verify_cmd`) against each mutant and score the results.

    The command first runs once on the unmutated code; unless it passes, no mutant runs.
    A non-zero exit or a run using more than `mutation.memory_limit` MB kills the mutant.
    Mutants stopped for memory are printed. A run longer than `mutation.timeout` seconds
    puts the mutant in `timed_out`: it is neither killed nor survived.
    Only the first `mutation.max_mutants` mutants run; the rest are reported as skipped.

    The result is not scored if the unmutated run did not pass, or if at least 2 mutants
    and more than a quarter of those that ran timed out. `passed` is False only when
    `mutation.threshold` > 0 and the result is not scored or its kill rate, as a percent,
    is below the threshold.
    """
    command = config.mutation_test_cmd or config.verify_cmd
    timeout = config.mutation_timeout
    memory_limit = config.mutation_memory_limit
    budget = max(config.mutation_max_mutants, 0)
    to_run = mutants[:budget]
    not_scored = warning = ""
    if to_run:
        not_scored, warning = _check_unmutated_run(command, repo_dir, timeout, memory_limit)
    if not_scored:
        to_run = []
    if warning:
        print(f"Warning: {warning}")
    killed = 0
    survivors: list[Survivor] = []
    errored: list[Mutant] = []
    timed_out: list[Mutant] = []
    for mutant in to_run:
        try:
            outcome = _run_mutant(mutant, repo_dir, command, timeout, memory_limit)
        except subprocess.TimeoutExpired:
            timed_out.append(mutant)
            continue
        except MemoryLimitExceeded:
            outcome = True
            print(
                f"Mutant stopped for memory (over {memory_limit} MB): "
                f"{mutant.file}:{mutant.line} in {mutant.function}: {mutant.description}"
            )
        if outcome is None:
            errored.append(mutant)
        elif outcome:
            killed += 1
        else:
            survivors.append(Survivor(mutant.file, mutant.function, mutant.description))
    tested = killed + len(survivors)
    ran = tested + len(timed_out)
    if len(timed_out) >= 2 and len(timed_out) * 4 > ran:
        not_scored = (
            f"{len(timed_out)} of {ran} mutants timed out, which is more than a quarter. "
            "If the tests are slow, raise `mutation.timeout`"
        )
    if not_scored or (timed_out and not tested):
        kill_rate = None
    else:
        kill_rate = killed / tested if tested else 1.0
    threshold = config.mutation_threshold
    passed = threshold <= 0 or (not not_scored and killed * 100 >= threshold * tested)
    return MutationResult(
        killed=killed,
        survived=len(survivors),
        kill_rate=kill_rate,
        passed=passed,
        survivors=survivors,
        skipped=list(mutants[budget:]),
        errored=errored,
        timed_out=timed_out,
        not_scored=not_scored,
        warning=warning,
    )

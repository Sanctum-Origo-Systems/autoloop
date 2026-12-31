"""Changed-line AST mutator: parse diff hunks, generate mutants, and run tests against them.

Mutant generation is read-only: files and diffs are read, the working tree is never
modified. Each mutant carries the full mutated source text. `run_mutants` applies each
mutant in place for its test run and restores the original bytes afterwards.

With `mutation.workers` above 1, mutants run at the same time in temporary copies of the repo.
Control runs first check that this gives the same results as running them one at a time.
Mutants for which it might not are applied in the repo itself, one at a time.

With `mutation.targeted_cmd`, the changed test files run first. They can only prove that a mutant
is caught: without that, the full command decides, as it does without the setting.
"""

from __future__ import annotations

import ast
import errno
import fnmatch
import glob
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from queue import SimpleQueue
from typing import IO

from autoloop.config import AutoLoopConfig, default_branch_ref
from autoloop.mutation_copies import MutationCopyError, mutation_copies, remove_leftover_copies
from autoloop.redact import clean_output
from autoloop.shell import MemoryLimitExceeded, group_memory_readable, run_shell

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

    If the unmutated tests didn't pass, `test_output` is the end of their output, unchanged:
    use `redact.clean_output` before publishing it. If they failed, `hint` says how to repeat it.
    If the memory limit stopped them, `advice` says what helps.

    If they failed and then passed when run again, `flaky_tests` names the tests that failed, and
    `flaky_output` is the end of the output of the run that failed, unchanged.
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
    test_output: str = field(default="", repr=False)
    hint: str = ""
    advice: str = ""
    flaky_tests: list[str] = field(default_factory=list)
    flaky_output: str = field(default="", repr=False)


def _mutant_target(repo_dir: Path, path: str) -> Path | None:
    """Resolve a mutant's file under `repo_dir`, or None if it is missing or outside it."""
    root = repo_dir.resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return None
    return target


def mutation_test_command(config: AutoLoopConfig) -> str:
    """Return the command that tests a mutant."""
    return config.mutation_test_cmd or config.verify_cmd


def targeted_command(test_files: list[str], config: AutoLoopConfig) -> str:
    """Return `mutation.targeted_cmd` for *test_files*, or "" if either is empty."""
    if not test_files:
        return ""
    # A name that starts with - or @ would be read as an option.
    paths = [f"./{file}" if file[0] in "-@" else file for file in test_files]
    return config.mutation_targeted_cmd.replace("{files}", shlex.join(paths))


def _run_tests(
    command: str,
    repo_dir: Path,
    timeout: int,
    memory_limit: int = 0,
    stop: threading.Event | None = None,
    bytecode_dir: Path | None = None,
    output: IO[bytes] | None = None,
) -> subprocess.CompletedProcess:
    """Run `command` with a fresh bytecode cache.

    With `bytecode_dir`, an empty directory, the bytecode of all imported files is kept there.
    What the command prints goes to the file `output`, or is thrown away without it.
    Raises subprocess.TimeoutExpired if the run took longer than `timeout` seconds,
    MemoryLimitExceeded if it used more than `memory_limit` MB (0 = no limit), and
    CommandStopped if `stop` was set.
    """
    with tempfile.TemporaryDirectory(prefix="autoloop-pycache-") as pycache:
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": pycache}
        if bytecode_dir:
            env |= {"PYTHONDONTWRITEBYTECODE": "", "PYTHONPYCACHEPREFIX": str(bytecode_dir)}
        return run_shell(
            command,
            stdout=output or subprocess.DEVNULL,
            stderr=subprocess.STDOUT if output else subprocess.DEVNULL,
            cwd=repo_dir,
            env=env,
            timeout=timeout,
            memory_limit=memory_limit,
            stop=stop,
        )


def _test_run_failed(*args, **kwargs) -> bool:
    """Call `_run_tests`. Return True on non-zero exit."""
    return _run_tests(*args, **kwargs).returncode != 0


# pytest exits with this if it ran no tests, for example because a mutant made it skip them all.
_NO_TESTS_RAN = 5


class _Outcome(Enum):
    """What the test run of one mutant showed."""

    KILLED = auto()
    OVER_MEMORY = auto()  # counts as killed
    SURVIVED = auto()
    TIMED_OUT = auto()
    ERRORED = auto()  # the mutant could not be applied


def _run_mutant(
    mutant: Mutant,
    repo_dir: Path,
    config: AutoLoopConfig,
    stop: threading.Event | None = None,
    targeted: str = "",
) -> tuple[_Outcome, bool]:
    """Apply one mutant in `repo_dir`, run the tests, and restore the file.

    The command `targeted` runs first, if there is one. The full command runs only if that
    passes or runs no tests. Returns the outcome, and whether the full command ran.

    Raises CommandStopped, after restoring the file, if `stop` was set.
    """
    limits = (repo_dir, config.mutation_timeout, config.mutation_memory_limit, stop)
    ran_all = False
    target = _mutant_target(repo_dir, mutant.file)
    if target is None:
        return _Outcome.ERRORED, ran_all
    try:
        original = target.read_bytes()
    except OSError:
        return _Outcome.ERRORED, ran_all
    try:
        try:
            target.write_text(mutant.source, encoding="utf-8")
        except OSError:
            return _Outcome.ERRORED, ran_all
        # A run without tests proves nothing, so the full command decides then too.
        failed = bool(targeted) and (
            _run_tests(targeted, *limits).returncode not in (0, _NO_TESTS_RAN)
        )
        if not failed:
            ran_all = True
            failed = _test_run_failed(mutation_test_command(config), *limits)
    except subprocess.TimeoutExpired:
        return _Outcome.TIMED_OUT, ran_all
    except MemoryLimitExceeded:
        return _Outcome.OVER_MEMORY, ran_all
    finally:
        target.write_bytes(original)
    return (_Outcome.KILLED if failed else _Outcome.SURVIVED), ran_all


# How much of the unmutated run's output is kept.
_OUTPUT_TAIL_BYTES = 64 * 1024


@dataclass(frozen=True)
class UnmutatedRun:
    """What the tests did on the unmutated code.

    If the tests didn't pass, `reason` says why no mutant can be scored, and `output` is the
    end of what they printed. `hint` is set only if they failed, `advice` only if the memory limit
    stopped them. `warning` is set if they passed but took more than half of the timeout.
    """

    reason: str = ""
    warning: str = ""
    output: str = ""
    hint: str = ""
    advice: str = ""

    @property
    def failed(self) -> bool:
        """True if the tests themselves failed, not if a limit stopped them."""
        return bool(self.hint)


MEMORY_ADVICE = (
    "This is the memory that the whole test run uses, so the cause is not necessarily the code of "
    "this issue. Fewer parallel test processes or a higher `mutation.memory_limit` helps."
)


def _repeat_hint(command: str) -> str:
    """Say how the mutation test runs differ from the normal one, and how to repeat one."""
    if re.search(r"[;&|()<>\n]", command):
        # The variables must apply to every part of the command.
        command = f"sh -c {shlex.quote(command)}"
    return (
        "The mutation check sets two variables that the normal test run doesn't, so that no "
        "mutant is tested with old bytecode. To repeat this run:\n"
        f'PYTHONDONTWRITEBYTECODE=1 PYTHONPYCACHEPREFIX="$(mktemp -d)" {command}'
    )


def _read_tail(file: IO[bytes]) -> str:
    """Return the last `_OUTPUT_TAIL_BYTES` of `file` as text, starting with a whole line."""
    start = max(file.seek(0, os.SEEK_END) - _OUTPUT_TAIL_BYTES, 0)
    file.seek(start)
    tail = file.read(_OUTPUT_TAIL_BYTES)
    if start and b"\n" in tail:
        tail = tail.split(b"\n", 1)[1]
    return tail.decode(errors="replace").strip()


def _check_unmutated_run(
    command: str,
    repo_dir: Path,
    timeout: int,
    memory_limit: int,
    timeout_setting: str = "mutation.timeout",
    name: str = "the unmutated tests",
) -> UnmutatedRun:
    """Run the tests once on the unmutated code. `timeout_setting` says where `timeout` is set.

    `name` is what messages call the tests.
    """
    reason = hint = advice = ""
    started = time.monotonic()
    with tempfile.TemporaryFile(prefix="autoloop-output-") as output:
        try:
            result = _run_tests(command, repo_dir, timeout, memory_limit, output=output)
            if result.returncode != 0:
                reason, hint = f"{name} fail", _repeat_hint(command)
        except subprocess.TimeoutExpired:
            unit = "second" if timeout == 1 else "seconds"
            reason = f"{name} don't finish within {timeout} {unit} (`{timeout_setting}`)"
        except MemoryLimitExceeded:
            reason = f"{name} use more than {memory_limit} MB (`mutation.memory_limit`)"
            advice = MEMORY_ADVICE
        if reason:
            return UnmutatedRun(reason, output=_read_tail(output), hint=hint, advice=advice)
    peak = getattr(result, "peak_memory_mb", 0)
    if memory_limit > 0 and peak >= memory_limit * 0.9:
        print(f"{name.capitalize()} used {peak} of {memory_limit} MB (`mutation.memory_limit`)")
    elapsed = time.monotonic() - started
    if elapsed <= timeout / 2:
        return UnmutatedRun()
    suggested = math.ceil(elapsed * 3 / 10) * 10
    return UnmutatedRun(
        warning=f"{name} took {elapsed:.1f} seconds, more than half of "
        f"`{timeout_setting}` ({timeout}). Set `{timeout_setting}` to {suggested}."
    )


def _passes_alone(targeted: str, folder: Path, config: AutoLoopConfig, name: str) -> bool:
    """True if the command `targeted` passes on the unmutated code in `folder`. Prints why not.

    `name` is what the message calls the tests.
    """
    limits = (config.mutation_timeout, config.mutation_memory_limit)
    try:
        run = _check_unmutated_run(targeted, folder, *limits, name=name)
    except OSError as exc:
        if exc.errno != errno.E2BIG:
            raise
        print(f"Using only the full test command, because {name} can't be started: {exc.strerror}")
        return False
    if not run.reason:
        return True
    print(f"Using only the full test command, because {run.reason}. The end of their output:")
    print("\n".join(run.output.splitlines()[-5:]))
    return False


# A line of pytest's summary. Only the part in brackets of a test's name can contain spaces.
_FAILED_TEST = re.compile(r"^(?:FAILED|ERROR) (\S+?::[^\s\[]+(?:\[.*?\](?= - |$))?)", re.MULTILINE)
_MAX_TEST_NAME_CHARS = 200
UNKNOWN_TESTS = "(the output of the tests doesn't name them)"


def find_failed_tests(output: str, repo_dir: Path) -> list[str]:
    """Return the names of the failed tests in pytest's output, each safe to show on one line.

    Returns `[UNKNOWN_TESTS]` if there are none, for example because it isn't pytest.
    """
    names = dict.fromkeys(_FAILED_TEST.findall(clean_output(output, repo_dir)))
    shown = [name if name.isprintable() else ascii(name) for name in names]
    return [
        name if len(name) <= _MAX_TEST_NAME_CHARS else f"{name[:_MAX_TEST_NAME_CHARS]}..."
        for name in shown
    ] or [UNKNOWN_TESTS]


def new_folder_timeout(config: AutoLoopConfig) -> tuple[int, str]:
    """Return the timeout of a run that may first install packages, and the setting it is from."""
    if config.test_timeout > config.mutation_timeout:
        return config.test_timeout, "test_timeout"
    return config.mutation_timeout, "mutation.timeout"


def check_unmutated_tests(repo_dir: Path, config: AutoLoopConfig) -> UnmutatedRun:
    """Run the tests once, as before the first mutant, but allow `new_folder_timeout`."""
    timeout, setting = new_folder_timeout(config)
    return _check_unmutated_run(
        mutation_test_command(config), repo_dir, timeout, config.mutation_memory_limit, setting
    )


class _OneWorkerNeeded(Exception):
    """Mutants can't safely run at the same time. The message says why."""


def _memory_budget_mb() -> int | None:
    """Return how many MB all workers together may use, or None if that can't be found.

    This is 75% of the available memory on Linux. Elsewhere only the physical memory is
    known, and the budget is 50% of that.
    """
    try:
        if sys.platform == "linux":
            meminfo = Path("/proc/meminfo").read_text()
            match = re.search(r"^MemAvailable:\s+(\d+) kB$", meminfo, re.MULTILINE)
            return int(match[1]) * 3 // 4 // 1024 if match else None
        page_size, pages = os.sysconf("SC_PAGE_SIZE"), os.sysconf("SC_PHYS_PAGES")
    except (OSError, ValueError):
        return None
    # sysconf returns -1 for a value the system doesn't define.
    return page_size * pages // 2 // 1024**2 if page_size > 0 and pages > 0 else None


def _worker_count(mutant_count: int, config: AutoLoopConfig) -> tuple[int, str]:
    """Return how many workers to start, and why if that is fewer than `mutation.workers`."""
    memory_limit = config.mutation_memory_limit
    if memory_limit <= 0:
        return 1, "`mutation.memory_limit` is off"
    if not group_memory_readable():
        return 1, "the memory of a process group can't be read, so no limit can be enforced"
    budget = _memory_budget_mb()
    if budget is None:
        return 1, "the available memory can't be found"
    count, reason = min(
        (config.mutation_workers, ""),
        (mutant_count // 2, f"each worker needs at least 2 mutants, and {mutant_count} will run"),
        (
            budget // memory_limit,
            f"all workers together may use {budget} MB of memory, and each one may use "
            f"{memory_limit} MB (`mutation.memory_limit`)",
        ),
        key=lambda cap: cap[0],
    )
    return max(count, 1), reason


def _run_side_by_side[Item, Result](
    task: Callable[[Item, threading.Event], Result], items: list[Item], workers: int
) -> list[Result]:
    """Call `task(item, stop)` for each item in `workers` threads; return results in order.

    On an interrupt or the first exception from a task, `stop` is set and the remaining items
    are dropped. The exception propagates once every thread has ended.
    """
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        try:
            futures = [pool.submit(task, item, stop) for item in items]
            pending = set(futures)
            while pending:
                # In short steps: a signal that comes right before a wait doesn't end that wait,
                # and Python only handles it after it.
                done, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()
        except BaseException:
            stop.set()
            pool.shutdown(wait=False, cancel_futures=True)  # leaving the `with` block waits
            raise
    return [future.result() for future in futures]


@contextmanager
def _replaced_files(contents: dict[Path, bytes]) -> Iterator[None]:
    """Give each file its new content, and restore the original bytes on exit."""
    originals = {path: path.read_bytes() for path in contents}
    try:
        for path, content in contents.items():
            path.write_bytes(content)
        yield
    finally:
        for path, original in originals.items():
            path.write_bytes(original)


def _break_source(source: bytes) -> bytes:
    """Return Python source with a `raise` before its first executable line.

    A docstring and `from __future__` imports stay first, so the file still compiles.
    """
    lines = source.splitlines(keepends=True)
    index = len(lines)
    for position, node in enumerate(ast.parse(source).body):
        is_docstring = (
            position == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
        if is_docstring or (isinstance(node, ast.ImportFrom) and node.module == "__future__"):
            continue
        # The line number of a decorated function or class is that of its `def` or `class`.
        first = min([node, *getattr(node, "decorator_list", [])], key=lambda n: n.lineno)
        index = first.lineno - 1
        break
    # The leading newline ends a last line that has none.
    statement = b"\nraise RuntimeError('broken on purpose by autoloop')\n"
    return b"".join([*lines[:index], statement, *lines[index:]])


def _was_imported(path: Path, bytecode_dir: Path) -> bool:
    """True if a run that kept its bytecode in `bytecode_dir` imported the file `path`."""
    # Python repeats the source file's absolute path below the directory.
    for source in {path.absolute(), path.resolve()}:
        cache = bytecode_dir.joinpath(*source.parent.parts[1:])
        if any(cache.glob(f"{glob.escape(source.stem)}.*.pyc")):
            return True
    return False


def _find_proven_files(
    files: list[str], repo_dir: Path, copies: list[Path], config: AutoLoopConfig
) -> list[str]:
    """Run the unmutated tests in all copies at once; return the files they load only from there.

    A line added to each file creates a marker when the file is loaded. The marker belongs to
    one file in one copy. A file is proven only if its markers from all copies exist, and if no
    run also imported it from `repo_dir`: that part of the tests would never see a mutant.

    Raises _OneWorkerNeeded unless the tests pass in every copy.
    """
    timeout, memory_limit = config.mutation_timeout * 2, config.mutation_memory_limit

    def find_problem(copy_number: int, stop: threading.Event) -> str:
        # Returned, not raised, so that the other runs can finish. Killing one could leave a
        # lock file behind that makes all later runs fail.
        try:
            failed = _test_run_failed(
                mutation_test_command(config),
                copies[copy_number],
                timeout,
                memory_limit,
                stop,
                bytecode_dirs[copy_number],
            )
        except subprocess.TimeoutExpired:
            return f"they don't finish within {timeout} seconds, twice `mutation.timeout`"
        except MemoryLimitExceeded:
            return f"they use more than {memory_limit} MB (`mutation.memory_limit`)"
        return "they fail" if failed else ""

    with tempfile.TemporaryDirectory(prefix="autoloop-markers-") as directory:
        bytecode_dirs = [Path(directory, f"bytecode{number}") for number in range(len(copies))]
        markers: dict[str, list[Path]] = {file: [] for file in files}
        contents: dict[Path, bytes] = {}
        for file_number, file in enumerate(files):
            for copy_number, copy in enumerate(copies):
                marker = Path(directory, f"copy{copy_number}-file{file_number}")
                markers[file].append(marker)
                # A file that is missing from the copy, such as an ignored one, gets no marker.
                if target := _mutant_target(copy, file):
                    # Not plain `open`, which the file may have redefined.
                    line = f"\n__import__('io').open({ascii(str(marker))}, 'w').close()\n"
                    contents[target] = target.read_bytes() + line.encode()
        with _replaced_files(contents):
            problems = _run_side_by_side(find_problem, list(range(len(copies))), len(copies))
        if problem := next(filter(None, problems), ""):
            raise _OneWorkerNeeded(
                f"the unmutated tests don't pass side by side in separate copies: {problem}"
            )
        return [
            file
            for file in files
            if all(marker.exists() for marker in markers[file])
            and not any(_was_imported(repo_dir / file, found) for found in bytecode_dirs)
        ]


def _check_tests_notice_break(files: list[str], copy: Path, config: AutoLoopConfig) -> None:
    """Break `files` in `copy` and run the tests. Raise _OneWorkerNeeded if they still pass."""
    targets = [target for file in files if (target := _mutant_target(copy, file))]
    with _replaced_files({target: _break_source(target.read_bytes()) for target in targets}):
        try:
            failed = _test_run_failed(
                mutation_test_command(config),
                copy,
                config.mutation_timeout,
                config.mutation_memory_limit,
            )
        except (subprocess.TimeoutExpired, MemoryLimitExceeded):
            return  # They passed in this copy before, so they did notice.
    if not failed:
        raise _OneWorkerNeeded(
            "the tests still pass in a copy whose mutated files were broken on purpose"
        )


def _run_in_copies(
    mutants: list[Mutant], repo_dir: Path, config: AutoLoopConfig, workers: int, targeted: str
) -> list[tuple[_Outcome, bool] | None]:
    """Run mutants at the same time, each worker in a copy of the repo.

    Returns one result of `_run_mutant` per mutant, or None if it must run alone in `repo_dir`: the
    tests don't load its file only from the copies, or it timed out, perhaps only because other
    tests were running. Raises _OneWorkerNeeded, before any mutant runs, if a control fails.
    """
    files = list(dict.fromkeys(m.file for m in mutants if _mutant_target(repo_dir, m.file)))
    if not files:
        raise _OneWorkerNeeded("none of the mutants can be applied")
    with ExitStack() as stack:
        try:
            remove_leftover_copies(repo_dir)
            copies = stack.enter_context(mutation_copies(repo_dir, workers))
        except (MutationCopyError, OSError) as exc:
            raise _OneWorkerNeeded(f"the repo can't be copied ({exc})") from exc

        proven = _find_proven_files(files, repo_dir, copies, config)
        unproven = ", ".join(file for file in files if file not in proven)
        if not proven:
            raise _OneWorkerNeeded(
                f"the tests don't load the mutated files from their own copy only: {unproven}"
            )
        if unproven:
            print(
                "Mutants in these files run one at a time, because the tests don't load the "
                f"files from their own copy only: {unproven}"
            )
        _check_tests_notice_break(proven, copies[0], config)
        # They passed in the repo, but may need a file that the copies don't have.
        if targeted and not _passes_alone(
            targeted, copies[0], config, "the changed tests in a copy of the repo"
        ):
            targeted = ""

        idle_copies: SimpleQueue[Path] = SimpleQueue()
        for copy in copies:
            idle_copies.put(copy)

        def run(mutant: Mutant, stop: threading.Event) -> tuple[_Outcome, bool]:
            copy = idle_copies.get()  # never waits: there are as many copies as threads
            try:
                return _run_mutant(mutant, copy, config, stop, targeted)
            finally:
                idle_copies.put(copy)

        indexes = [index for index, mutant in enumerate(mutants) if mutant.file in proven]
        results = _run_side_by_side(run, [mutants[index] for index in indexes], workers)

    kept: list[tuple[_Outcome, bool] | None] = [None] * len(mutants)
    for index, result in zip(indexes, results, strict=True):
        if result[0] is not _Outcome.TIMED_OUT:
            kept[index] = result
    return kept


def _run_parallel_part(
    mutants: list[Mutant], repo_dir: Path, config: AutoLoopConfig, targeted: str
) -> list[tuple[_Outcome, bool] | None]:
    """Run the mutants that can safely run at the same time; print why if workers are left out.

    Returns one result of `_run_mutant` per mutant, or None if it must still run alone in
    `repo_dir`.
    """
    requested = config.mutation_workers
    if requested > 1 and mutants:
        workers, reason = _worker_count(len(mutants), config)
        if reason:
            unit = "worker" if workers == 1 else "workers"
            print(f"Using {workers} mutation {unit} instead of {requested}: {reason}")
        if workers > 1:
            try:
                return _run_in_copies(mutants, repo_dir, config, workers, targeted)
            except _OneWorkerNeeded as exc:
                print(f"Using 1 mutation worker instead of {requested}: {exc}")
    return [None] * len(mutants)


def run_mutants(
    mutants: list[Mutant],
    repo_dir: Path,
    config: AutoLoopConfig,
    changed_tests: list[str] | None = None,
) -> MutationResult:
    """Run `mutation.test_cmd` (or `verify_cmd`) against each mutant and score the results.

    The command first runs on the unmutated code, and once more if it fails there. Unless it
    passes, no mutant runs.
    A non-zero exit or a run using more than `mutation.memory_limit` MB kills the mutant.
    Mutants stopped for memory are printed. A run longer than `mutation.timeout` seconds
    puts the mutant in `timed_out`: it is neither killed nor survived.
    Only the first `mutation.max_mutants` mutants run; the rest are reported as skipped.

    With `mutation.targeted_cmd`, the test files `changed_tests` run first for each mutant. If
    they fail, the mutant is killed, and the full command doesn't run. They are not used if they
    don't pass on the unmutated code. The output says how many mutants they caught.

    With `mutation.workers` above 1, several mutants run at the same time in copies of the
    repo, if control runs show that this is safe. The result is the same as with one worker.

    The result is not scored if the unmutated run did not pass, or if at least 2 mutants
    and more than a quarter of those that ran timed out. `passed` is False only when
    `mutation.threshold` > 0 and the result is not scored or its kill rate, as a percent,
    is below the threshold.
    """
    memory_limit = config.mutation_memory_limit
    budget = max(config.mutation_max_mutants, 0)
    to_run = mutants[:budget]
    unmutated = first_run = UnmutatedRun()
    if to_run:
        check = (mutation_test_command(config), repo_dir, config.mutation_timeout, memory_limit)
        unmutated = first_run = _check_unmutated_run(*check)
        if first_run.failed:
            print("The unmutated tests fail. Running them once more, in case a test is flaky...")
            unmutated = _check_unmutated_run(*check)
    is_flaky = first_run.failed and not unmutated.reason
    not_scored = unmutated.reason
    if not_scored:
        to_run = []
    if unmutated.warning:
        print(f"Warning: {unmutated.warning}")
    targeted = ""
    if to_run and config.mutation_targeted_cmd:
        targeted = targeted_command(changed_tests or [], config)
        if not targeted:
            print("Using only the full test command, because no test file was added or changed")
        elif not _passes_alone(targeted, repo_dir, config, "the changed tests alone"):
            targeted = ""
    # What the changed tests stopped, without the full command.
    stopped_early = {_Outcome.KILLED: 0, _Outcome.OVER_MEMORY: 0, _Outcome.TIMED_OUT: 0}
    full_runs = 0
    killed = 0
    survivors: list[Survivor] = []
    errored: list[Mutant] = []
    timed_out: list[Mutant] = []
    parallel_results = _run_parallel_part(to_run, repo_dir, config, targeted)
    for mutant, parallel_result in zip(to_run, parallel_results, strict=True):
        outcome, ran_all = parallel_result or _run_mutant(mutant, repo_dir, config, None, targeted)
        if ran_all:
            full_runs += 1
        elif outcome in stopped_early:
            stopped_early[outcome] += 1
        if outcome is _Outcome.OVER_MEMORY:
            print(
                f"Mutant stopped for memory (over {memory_limit} MB): "
                f"{mutant.file}:{mutant.line} in {mutant.function}: {mutant.description}"
            )
        if outcome is _Outcome.ERRORED:
            errored.append(mutant)
        elif outcome is _Outcome.TIMED_OUT:
            timed_out.append(mutant)
        elif outcome is _Outcome.SURVIVED:
            survivors.append(Survivor(mutant.file, mutant.function, mutant.description))
        else:
            killed += 1
    if targeted:
        caught = stopped_early[_Outcome.KILLED] + stopped_early[_Outcome.OVER_MEMORY]
        print(
            f"The changed tests caught {caught} of {len(to_run)} mutants, "
            f"{stopped_early[_Outcome.TIMED_OUT]} timed out in them, "
            f"and {full_runs} needed the full test command"
        )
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
        warning=unmutated.warning,
        test_output=unmutated.output,
        hint=unmutated.hint,
        advice=unmutated.advice,
        flaky_tests=find_failed_tests(first_run.output, repo_dir) if is_flaky else [],
        flaky_output=first_run.output if is_flaky else "",
    )

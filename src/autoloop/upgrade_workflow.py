"""Read and edit autoloop's parts of the cleanup workflow for `autoloop upgrade`.

The standard library can't read YAML, so this works on lines of text. It only accepts the usual
block layout, and raises ValueError for anything else instead of guessing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from autoloop.init import WORKFLOW_TEMPLATE

WORKFLOW_PATH = ".github/workflows/autoloop-cleanup.yml"
REVIEW_QUEUE_JOB = "review-queue"
AUTOLOOP_REPO = "Sanctum-Origo-Systems/autoloop"

Version = tuple[int, int, int]

_KEY = re.compile(r"""(["']?)([\w-]+)\1[ \t]*:(?=\s|$)[ \t]*(.*)""")
_INSTALL = re.compile(
    rf"(git\+\S*?{re.escape(AUTOLOOP_REPO)}(?:\.git)?@)v(\d+)\.(\d+)\.(\d+)(?![\w.+-])",
    re.IGNORECASE,
)
# Another reference to a version of autoloop, such as the URL of a release archive.
_OTHER_VERSION = re.compile(
    rf"{re.escape(AUTOLOOP_REPO)}(?:\.git)?[@/#=]\S*?v?(\d+)\.(\d+)\.(\d+)(?=\.tar\.|\.zip|[\s\"']|$)",
    re.IGNORECASE,
)


def _strip_comment(line: str) -> str:
    """Return *line* without a trailing YAML comment. A `#` inside a word doesn't start one."""
    return re.split(r"(?:^|\s)#", line, maxsplit=1)[0].rstrip()


# --- Jobs ---


@dataclass(frozen=True)
class Job:
    """A job of the workflow: lines[start] is its key and lines[end] is the first one after it."""

    start: int
    end: int
    first_key: int
    condition: str | None


def _indent(line: str) -> int:
    """Return the number of spaces at the start of *line*."""
    return len(line) - len(line.lstrip(" "))


def _children(lines: list[str], start: int, end: int, parent: int) -> list[tuple[int, str, str]]:
    """Return (line number, key, value) for the keys directly inside a mapping.

    *parent* is the indentation of the mapping's own key. Deeper lines belong to the key above.
    """
    keys = []
    level = None
    for number in range(start, end):
        line = lines[number]
        if not _strip_comment(line):
            continue
        indent = _indent(line)
        if level is None and indent > parent:
            level = indent
        if level is None or indent < level:
            raise ValueError("has a layout that autoloop doesn't recognise")
        # A list may be indented as much as the key it belongs to.
        if indent > level or re.match(r"-(\s|$)", line.strip()):
            continue
        match = _KEY.fullmatch(_strip_comment(line).strip())
        if not match:
            raise ValueError("has a layout that autoloop doesn't recognise")
        keys.append((number, match[2], match[3]))
    return keys


def find_job(text: str, name: str) -> Job | None:
    """Return the job *name* of the workflow *text*, or None if there is no such job."""
    lines = text.split("\n")
    starts = [n for n, line in enumerate(lines) if _strip_comment(line) == "jobs:"]
    if len(starts) != 1:
        raise ValueError("has no `jobs:` section that autoloop recognises")
    start = starts[0] + 1
    end = next(
        (n for n in range(start, len(lines)) if _strip_comment(lines[n]) and not _indent(lines[n])),
        len(lines),
    )
    jobs = _children(lines, start, end, 0)
    if not jobs:
        raise ValueError("has no `jobs:` section that autoloop recognises")
    for index, (number, key, value) in enumerate(jobs):
        if key != name:
            continue
        job_end = jobs[index + 1][0] if index + 1 < len(jobs) else end
        keys = _children(lines, number + 1, job_end, _indent(lines[number]))
        if value or not keys:
            raise ValueError(f"has a `{name}` job in a layout that autoloop doesn't recognise")
        condition = None
        for position, (at, inner, _) in enumerate(keys):
            if inner == "if":
                until = keys[position + 1][0] if position + 1 < len(keys) else job_end
                condition = "\n".join(lines[at:until])
        return Job(number, job_end, keys[0][0], condition)
    return None


# --- The condition for pull requests from forks ---


def _template_job() -> str:
    """Return the review-queue job that `autoloop init` writes."""
    job = find_job(WORKFLOW_TEMPLATE, REVIEW_QUEUE_JOB)
    return "\n".join(WORKFLOW_TEMPLATE.split("\n")[job.start : job.end]).rstrip()


# `if: ...`, as `autoloop init` writes it.
FORK_CONDITION = next(
    line.strip() for line in _template_job().split("\n") if line.strip().startswith("if:")
)


def handles_forks(job: Job) -> bool:
    """Return True if the job's own `if:` already looks at where a pull request comes from."""
    return re.search(r"\bhead\.repo\.(?:full_name|fork)\b", job.condition or "") is not None


def add_fork_condition(text: str) -> str:
    """Return *text* with the condition added as the first key of the review-queue job."""
    job = find_job(text, REVIEW_QUEUE_JOB)
    if job is None or job.condition is not None:
        raise ValueError(f"has no `{REVIEW_QUEUE_JOB}` job without an `if:`")
    lines = text.split("\n")
    key_line = lines[job.first_key]
    ending = "\r" if key_line.endswith("\r") else ""
    lines.insert(job.first_key, " " * _indent(key_line) + FORK_CONDITION + ending)
    return "\n".join(lines)


def runs_review_queue(text: str) -> bool:
    """Return True if some line of *text* that isn't a comment names the job or its command."""
    return any(REVIEW_QUEUE_JOB in _strip_comment(line) for line in text.split("\n"))


def review_queue_paste(text: str, version: str) -> str:
    """Return the triggers and the job to add by hand to the workflow *text*.

    The job installs autoloop as the rest of the file does: pinned to *version*, or from main.
    """
    triggers = WORKFLOW_TEMPLATE[
        WORKFLOW_TEMPLATE.index("on:\n") : WORKFLOW_TEMPLATE.index("\npermissions:")
    ]
    triggers = "\n".join(line for line in triggers.split("\n") if _strip_comment(line))
    job = _template_job()
    if _INSTALL.search(text):
        job = job.replace("autoloop@main", f"autoloop@v{version}")
    return f"{triggers}\n\njobs:\n{job}"


# --- Version pins ---


def parse_version(version: str) -> Version | None:
    """Return the numbers of a release version such as 0.26.0, or None for anything else."""
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def _old_pins(line: str, target: Version) -> list[re.Match]:
    """Return the matches of install targets in *line* that are pinned below *target*."""
    code = _strip_comment(line)
    return [m for m in _INSTALL.finditer(code) if (int(m[2]), int(m[3]), int(m[4])) < target]


def old_pins(text: str, target: Version) -> list[str]:
    """Return the version of every install line pinned below *target*, in order of appearance."""
    return [f"v{m[2]}.{m[3]}.{m[4]}" for line in text.split("\n") for m in _old_pins(line, target)]


def has_other_old_version(text: str, target: Version) -> bool:
    """Return True if *text* uses a version below *target* in a way that raise_pins() can't edit."""
    return any(
        (int(m[1]), int(m[2]), int(m[3])) < target
        for line in text.split("\n")
        for m in _OTHER_VERSION.finditer(_INSTALL.sub("", _strip_comment(line)))
    )


def raise_pins(text: str, target: Version) -> str:
    """Return *text* with every install line that is pinned below *target* pinned to it."""
    new = "v" + ".".join(map(str, target))
    lines = text.split("\n")
    for number, line in enumerate(lines):
        for match in reversed(_old_pins(line, target)):
            line = line[: match.end(1)] + new + line[match.end() :]
        lines[number] = line
    return "\n".join(lines)


# --- Changes ---


def _edit(root: Path, edit) -> None:
    """Rewrite the workflow under *root* with *edit*, keeping its line endings."""
    file = root / WORKFLOW_PATH
    file.write_bytes(edit(file.read_bytes().decode()).encode())


@dataclass(frozen=True)
class ForkCondition:
    """Skip the review-queue job on pull requests from forks."""

    path: str = WORKFLOW_PATH

    @property
    def summary(self) -> tuple[str, ...]:
        return (f"skip {REVIEW_QUEUE_JOB} on pull requests from forks",)

    def apply(self, root: Path) -> None:
        """Add the `if:` line."""
        _edit(root, add_fork_condition)


@dataclass(frozen=True)
class NewPins:
    """Raise the version of the install lines that are pinned to *old* versions."""

    old: tuple[str, ...]
    new: Version
    path: str = WORKFLOW_PATH

    @property
    def summary(self) -> tuple[str, ...]:
        versions = ", ".join(dict.fromkeys(self.old))
        places = f"{len(self.old)} place{'s' if len(self.old) != 1 else ''}"
        return (f"pin {versions} -> v{'.'.join(map(str, self.new))} ({places})",)

    def apply(self, root: Path) -> None:
        """Raise the pins."""
        _edit(root, lambda text: raise_pins(text, self.new))

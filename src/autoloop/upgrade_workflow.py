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


def _spans(lines: list[str], start: int, end: int, parent: int) -> dict[str, tuple[int, int]]:
    """Return {key: (first line, line after the last)} for the keys directly inside a mapping.

    Comments and blank lines between two keys belong to neither. *parent* is as in _children().
    """
    keys = _children(lines, start, end, parent)
    spans = {}
    for (number, key, _), after in zip(keys, [*(n for n, _, _ in keys[1:]), end], strict=True):
        while not _strip_comment(lines[after - 1]):
            after -= 1
        spans[key] = (number, after)
    return spans


def _list_jobs(lines: list[str]) -> tuple[list[tuple[int, str, str]], int]:
    """Return the jobs as _children() does, and the number of the line after the last one."""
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
    return jobs, end


def find_job(text: str, name: str) -> Job | None:
    """Return the job *name* of the workflow *text*, or None if there is no such job."""
    lines = text.split("\n")
    jobs, end = _list_jobs(lines)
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


def _template_job(name: str) -> str:
    """Return the job *name* that `autoloop init` writes."""
    job = find_job(WORKFLOW_TEMPLATE, name)
    return "\n".join(WORKFLOW_TEMPLATE.split("\n")[job.start : job.end]).rstrip()


# `if: ...`, as `autoloop init` writes it.
FORK_CONDITION = next(
    line.strip()
    for line in _template_job(REVIEW_QUEUE_JOB).split("\n")
    if line.strip().startswith("if:")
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
    job = _installed_as_in(text, _template_job(REVIEW_QUEUE_JOB), version)
    return f"{triggers}\n\njobs:\n{job}"


def _installed_as_in(text: str, job: str, version: str) -> str:
    """Return *job* pinned to *version* if the workflow *text* pins autoloop, or else as it is."""
    if _INSTALL.search(text):
        return job.replace("autoloop@main", f"autoloop@v{version}")
    return job


# --- The event for merged pull requests ---

# v0.31.0 and v0.32.0 ran these jobs on pull_request_target, which GitHub blocks in public repos.
TARGET_EVENT = "pull_request_target"
MERGED_PR_JOBS = ("cleanup", "auto-close-parent")
NOT_ON_TARGET = f"if: github.event_name != '{TARGET_EVENT}'"

# What those versions wrote. Only a trigger or a job that is still exactly like this is replaced.
_TARGET_TRIGGER = """\
  pull_request_target:
    # Only for cleanup and auto-close-parent. GitHub gives pull_request runs from forks a
    # read-only token, but this event can write. That is safe only as long as no job here checks
    # out the pull request's code, or puts its title, body or branch name into a script.
    types: [closed]"""
_TARGET_CONDITION = (
    f"if: github.event_name == '{TARGET_EVENT}' && github.event.pull_request.merged == true"
)
_TARGET_FORK_CONDITION = f"{NOT_ON_TARGET} && ({FORK_CONDITION.removeprefix('if: ')})"

_CLOSED_TRIGGER = """\
  pull_request:
    types: [closed]"""
_INSTALLED_REF = re.compile(rf"(?<={re.escape(AUTOLOOP_REPO)}@)[\w./-]+")


def _triggers(lines: list[str]) -> dict[str, tuple[int, int]]:
    """Return the span of each event in the `on:` section."""
    sections = _spans(lines, 0, len(lines), -1)
    start, end = sections.get("on", (0, 0))
    if not _children(lines, start + 1, end, 0):
        raise ValueError("has no `on:` section that autoloop recognises")
    return _spans(lines, start + 1, end, 0)


def _names_target_event(text: str) -> bool:
    """Return True if some line of *text* that isn't a comment names pull_request_target."""
    return any(re.search(rf"\b{TARGET_EVENT}\b", _strip_comment(x)) for x in text.split("\n"))


def _skips_target_event(job: Job) -> bool:
    """Return True if the job's own `if:` clearly keeps it off pull_request_target."""
    code = re.sub(r"^\s*if:\s*(?:[>|]-?\s)?", "", _strip_comment(job.condition or ""))
    inner = None  # Without what is in brackets, only the top level is left.
    while code != inner:
        code, inner = re.sub(r"\([^()]*\)", "", code), code
    terms = [term.strip() for term in code.split("&&")]
    return "||" not in code and NOT_ON_TARGET.removeprefix("if: ") in terms


def runs_merged_pr_jobs(text: str) -> bool:
    """Return True if some line of *text* that isn't a comment does the work of these jobs."""
    work = re.compile(r"\bremoveLabel\b|\bauto-close-parent\b")
    return any(work.search(_strip_comment(line)) for line in text.split("\n"))


def _released_job(name: str) -> str:
    """Return the job *name* of v0.31.0 and v0.32.0. Only its condition was different."""
    lines = _template_job(name).split("\n")
    after = next(n for n, line in enumerate(lines) if line.startswith("    runs-on:"))
    return "\n".join([lines[0], f"    {_TARGET_CONDITION}", *lines[after:]])


# The lines from the first number up to the second, and the ones to put there.
_LineEdit = tuple[int, int, list[str]]


def _is_released_trigger(lines: list[str], span: tuple[int, int]) -> bool:
    """Return True if the trigger at *span* is the pull_request_target one of those versions."""
    indent = " " * _indent(lines[span[0]])
    new = [indent + line[2:] for line in _TARGET_TRIGGER.split("\n")]
    return [line.rstrip() for line in lines[slice(*span)]] == new


def _trigger_edit(lines: list[str], triggers: dict[str, tuple[int, int]]) -> _LineEdit | None:
    """Return the edit that removes the pull_request_target trigger, or None if there is none.

    The trigger becomes pull_request if the workflow doesn't have that yet.
    """
    target, span = triggers.get(TARGET_EVENT), triggers.get("pull_request")
    if target:
        if not _is_released_trigger(lines, target):
            raise ValueError(f"has a `{TARGET_EVENT}` trigger that was edited")
        if not span:
            indent = " " * _indent(lines[target[0]])
            return *target, [indent + line[2:] for line in _CLOSED_TRIGGER.split("\n")]
    # With a filter such as `branches`, the jobs wouldn't run after every merge.
    if (
        not span
        or list(_spans(lines, span[0] + 1, span[1], _indent(lines[span[0]]))) != ["types"]
        or not any(re.search(r"\bclosed\b", _strip_comment(x)) for x in lines[slice(*span)])
    ):
        raise ValueError("has a `pull_request` trigger that autoloop doesn't recognise")
    return (*target, []) if target else None


def _job_edit(lines: list[str], name: str, job: Job, has_target: bool) -> _LineEdit | None:
    """Return the edit that makes the job independent of pull_request_target, or None.

    *has_target* says whether the workflow has that trigger, so that any job could depend on it.
    """
    condition = _strip_comment(job.condition or "").strip()
    keys = _spans(lines, job.start + 1, job.end, _indent(lines[job.start]))
    if name in MERGED_PR_JOBS and (has_target or _names_target_event(condition)):
        end = max(end for _, end in keys.values())
        old = "\n".join(line.rstrip() for line in lines[job.start : end])
        unpinned = _INSTALLED_REF.sub("main", old)
        if unpinned == _template_job(name):
            return None
        if unpinned != _released_job(name):
            raise ValueError(f"has a `{name}` job that was edited")
        new = _template_job(name)
        if ref := _INSTALLED_REF.search(old):
            new = new.replace("autoloop@main", f"autoloop@{ref[0]}")
        return job.start, end, new.split("\n")
    if name == REVIEW_QUEUE_JOB:
        if condition in ("", FORK_CONDITION):
            return None
        at = keys["if"][0]
        if condition == _TARGET_FORK_CONDITION:
            line = lines[at].rstrip("\r").replace(_TARGET_FORK_CONDITION, FORK_CONDITION)
            return at, at + 1, [line]
        # `upgrade` added this if the step for forks was turned off.
        if lines[at].strip() == NOT_ON_TARGET:
            return at, at + 1, []
    if has_target and not _skips_target_event(job):
        raise ValueError(f"has a `{name}` job that could also run on `{TARGET_EVENT}`")
    return None


def move_merged_pr_jobs(text: str) -> str:
    """Return *text* with the jobs for merged pull requests on pull_request again.

    A workflow that doesn't use pull_request_target is returned as it is. Raises ValueError if it
    takes more than replacing what `autoloop init` or `autoloop upgrade` wrote.
    """
    if not _names_target_event(text):
        return text
    lines = text.split("\n")
    triggers = _triggers(lines)
    target = triggers.get(TARGET_EVENT)
    jobs = {name: find_job(text, name) for _, name, _ in _list_jobs(lines)[0]}
    if target and "pull_request" in triggers and not _is_released_trigger(lines, target):
        work = [j for j in jobs.values() if runs_merged_pr_jobs("\n".join(lines[j.start : j.end]))]
        if not any(_names_target_event(job.condition or "") for job in work):
            return text  # The trigger is for a job of the repo, and these jobs don't need it.
    edits = [_job_edit(lines, name, job, target is not None) for name, job in jobs.items()]
    if target or any(edits):
        edits.append(_trigger_edit(lines, triggers))
    ending = "\r" if "\r\n" in text else ""
    for start, end, new in sorted((edit for edit in edits if edit), reverse=True):
        lines[start:end] = [line + ending for line in new]
    return "\n".join(lines)


def merged_pr_jobs_paste(text: str, version: str) -> str:
    """Return the trigger and the jobs to add by hand to the workflow *text*."""
    jobs = "\n\n".join(_template_job(name) for name in MERGED_PR_JOBS)
    return f"on:\n{_CLOSED_TRIGGER}\n\njobs:\n{_installed_as_in(text, jobs, version)}"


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
class MergedPRJobs:
    """Run the jobs for merged pull requests on pull_request, not on pull_request_target."""

    path: str = WORKFLOW_PATH

    @property
    def summary(self) -> tuple[str, ...]:
        jobs = " and ".join(MERGED_PR_JOBS)
        return (f"run {jobs} without {TARGET_EVENT}, which GitHub blocks in public repos",)

    def apply(self, root: Path) -> None:
        """Move the jobs."""
        _edit(root, move_merged_pr_jobs)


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

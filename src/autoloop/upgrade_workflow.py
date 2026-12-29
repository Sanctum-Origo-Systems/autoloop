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
    # The job doesn't use this event, and old jobs in the file might react to it.
    triggers = triggers.replace("\n".join(_template_target_trigger()) + "\n", "")
    triggers = "\n".join(line for line in triggers.split("\n") if _strip_comment(line))
    job = _installed_as_in(text, _template_job(REVIEW_QUEUE_JOB), version)
    return f"{triggers}\n\njobs:\n{job}"


def _installed_as_in(text: str, job: str, version: str) -> str:
    """Return *job* pinned to *version* if the workflow *text* pins autoloop, or else as it is."""
    if _INSTALL.search(text):
        return job.replace("autoloop@main", f"autoloop@v{version}")
    return job


# --- The event for merged pull requests ---

TARGET_EVENT = "pull_request_target"
MERGED_PR_JOBS = ("cleanup", "auto-close-parent")
NOT_ON_TARGET = f"if: github.event_name != '{TARGET_EVENT}'"

# What `autoloop init` wrote before these jobs moved to pull_request_target. Only a job that is
# still exactly like this is replaced.
_OLD_FORK_CONDITION = (
    "if: github.event_name != 'pull_request'"
    " || github.event.pull_request.head.repo.full_name == github.repository"
)
_OLD_PERMISSIONS = """\
permissions:
  issues: write
  contents: write
  pull-requests: read"""
_OLD_CLEANUP = """\
  cleanup:
    if: github.event.pull_request.merged == true
    runs-on: ubuntu-latest
    steps:
      - name: Remove autoloop labels from linked issues
        uses: actions/github-script@v7
        with:
          script: |
            const labels = [
              'ready', 'rejected', 'needs-decomposition',
              'in-progress', 'in-review', 'needs-human',
              'p0', 'p1', 'p2'
            ];
            const body = context.payload.pull_request.body || '';
            const matches = body.match(/Closes #(\\d+)/g) || [];
            for (const match of matches) {
              const issueNumber = parseInt(match.replace('Closes #', ''));
              for (const label of labels) {
                try {
                  await github.rest.issues.removeLabel({
                    owner: context.repo.owner,
                    repo: context.repo.repo,
                    issue_number: issueNumber,
                    name: label
                  });
                } catch (e) {}
              }
            }"""
_OLD_CHECKOUT = """\
      - name: Check out repository
        uses: actions/checkout@v4
"""
_OLD_AUTO_CLOSE = f"""\
  auto-close-parent:
    if: github.event.pull_request.merged == true
    runs-on: ubuntu-latest
    steps:
{_OLD_CHECKOUT}\
      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.13"
      - name: Install autoloop
        run: pip install git+https://github.com/Sanctum-Origo-Systems/autoloop@main
      - name: Auto-close parent issue
        env:
          GH_TOKEN: ${{{{ secrets.GITHUB_TOKEN }}}}
        run: autoloop auto-close-parent "${{{{ github.event.pull_request.number }}}}\""""
_OLD_JOBS = {
    "cleanup": (_OLD_CLEANUP,),
    # The first releases had no checkout step.
    "auto-close-parent": (_OLD_AUTO_CLOSE, _OLD_AUTO_CLOSE.replace(_OLD_CHECKOUT, "")),
}
_INSTALLED_REF = re.compile(rf"(?<={re.escape(AUTOLOOP_REPO)}@)[\w./-]+")


def _triggers(lines: list[str]) -> dict[str, tuple[int, int]]:
    """Return the span of each event in the `on:` section."""
    sections = _spans(lines, 0, len(lines), -1)
    if "on" not in sections:
        raise ValueError("has no `on:` section that autoloop recognises")
    start, end = sections["on"]
    return _spans(lines, start + 1, end, 0)


def _template_target_trigger() -> list[str]:
    """Return the lines of the pull_request_target trigger that `autoloop init` writes."""
    lines = WORKFLOW_TEMPLATE.split("\n")
    start, end = _triggers(lines)[TARGET_EVENT]
    return lines[start:end]


def _runs_on_closed(lines: list[str], span: tuple[int, int]) -> bool:
    """Return True if the trigger at *span* names the type `closed`."""
    return any(re.search(r"\bclosed\b", _strip_comment(line)) for line in lines[slice(*span)])


def _has_target_trigger(lines: list[str]) -> bool:
    """Return True if the workflow runs when a pull request closes, on pull_request_target."""
    span = _triggers(lines).get(TARGET_EVENT)
    if span and not _runs_on_closed(lines, span):
        raise ValueError(f"uses `{TARGET_EVENT}`, but not when a pull request is closed")
    return span is not None


def _names_target_event(job: Job) -> bool:
    """Return True if the job's own `if:` already says what to do on pull_request_target."""
    lines = (job.condition or "").split("\n")
    return any(re.search(rf"\b{TARGET_EVENT}\b", _strip_comment(line)) for line in lines)


def runs_merged_pr_jobs(text: str) -> bool:
    """Return True if some line of *text* that isn't a comment does the work of these jobs."""
    work = re.compile(r"\bremoveLabel\b|\bauto-close-parent\b")
    return any(work.search(_strip_comment(line)) for line in text.split("\n"))


def handles_merged_prs(text: str) -> bool:
    """Return True if the workflow uses pull_request_target and every job's `if:` names it."""
    lines = text.split("\n")
    jobs = [find_job(text, name) for _, name, _ in _list_jobs(lines)[0]]
    return _has_target_trigger(lines) and all(_names_target_event(job) for job in jobs)


def _new_job(name: str, old: str) -> list[str]:
    """Return the lines of the job that replaces *old*, installing the same autoloop."""
    job = _template_job(name)
    if ref := _INSTALLED_REF.search(old):
        job = job.replace("autoloop@main", f"autoloop@{ref[0]}")
    return job.split("\n")


# The lines from the first number up to the second, and the ones to put there.
_LineEdit = tuple[int, int, list[str]]


def _trigger_edit(lines: list[str], names: list[str]) -> _LineEdit:
    """Return the edit that adds the pull_request_target trigger to a workflow with jobs *names*.

    It takes the place of pull_request if the workflow only has the jobs that move.
    """
    problem = "has a `pull_request` trigger that autoloop doesn't recognise"
    span = _triggers(lines).get("pull_request")
    if span is None:
        raise ValueError(problem)
    start, end = span
    indent = _indent(lines[start])
    # A filter such as `branches` would have to apply to the new event too.
    if list(_spans(lines, start + 1, end, indent)) != ["types"] or not _runs_on_closed(lines, span):
        raise ValueError(problem)
    new = [" " * indent + line[2:] for line in _template_target_trigger()]
    return start if set(names) <= set(MERGED_PR_JOBS) else end, end, new


def _job_edit(lines: list[str], name: str, job: Job, keys: dict[str, tuple[int, int]]) -> _LineEdit:
    """Return the edit that moves the job to pull_request_target, or keeps it off that event."""
    if name in MERGED_PR_JOBS:
        end = max(end for _, end in keys.values())
        old = "\n".join(line.rstrip() for line in lines[job.start : end])
        if _INSTALLED_REF.sub("main", old) not in _OLD_JOBS[name]:
            raise ValueError(f"has a `{name}` job that was edited")
        return job.start, end, _new_job(name, old)
    if name == REVIEW_QUEUE_JOB and job.condition is None:
        indent = " " * _indent(lines[job.first_key])
        return job.first_key, job.first_key, [indent + NOT_ON_TARGET]
    if name == REVIEW_QUEUE_JOB and _strip_comment(job.condition).strip() == _OLD_FORK_CONDITION:
        at = keys["if"][0]
        new = lines[at].rstrip("\r").replace(_OLD_FORK_CONDITION, FORK_CONDITION)
        return at, at + 1, [new]
    raise ValueError(f"has a `{name}` job that could also run on `{TARGET_EVENT}`")


def move_merged_pr_jobs(text: str) -> str:
    """Return *text* with the jobs for merged pull requests on pull_request_target.

    No other job may react to that event, because its token can write even for a pull request from
    a fork. Raises ValueError if that takes more than replacing what `autoloop init` wrote.
    """
    lines = text.split("\n")
    names = [name for _, name, _ in _list_jobs(lines)[0]]
    edits: list[_LineEdit] = []
    own_permissions = True
    for name in names:
        job = find_job(text, name)
        keys = _spans(lines, job.start + 1, job.end, _indent(lines[job.start]))
        moves = not _names_target_event(job)
        if moves:
            edits.append(_job_edit(lines, name, job, keys))
        own_permissions &= "permissions" in keys or (moves and name in MERGED_PR_JOBS)
    if not _has_target_trigger(lines):
        edits.append(_trigger_edit(lines, names))
    # A job without `permissions:` of its own depends on the ones at the top.
    span = _spans(lines, 0, len(lines), -1).get("permissions")
    if own_permissions and span:
        if "\n".join(line.rstrip() for line in lines[slice(*span)]) == _OLD_PERMISSIONS:
            new = next(x for x in WORKFLOW_TEMPLATE.split("\n") if x.startswith("permissions:"))
            edits.append((*span, [new]))
    ending = "\r" if "\r\n" in text else ""
    for start, end, new in sorted(edits, reverse=True):
        lines[start:end] = [line + ending for line in new]
    return "\n".join(lines)


def merged_pr_jobs_paste(text: str, version: str) -> str:
    """Return the trigger and the jobs to add by hand to the workflow *text*."""
    jobs = "\n\n".join(_template_job(name) for name in MERGED_PR_JOBS)
    trigger = "\n".join(_template_target_trigger())
    return f"on:\n{trigger}\n\njobs:\n{_installed_as_in(text, jobs, version)}"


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
    """Run the jobs for merged pull requests on pull_request_target."""

    path: str = WORKFLOW_PATH

    @property
    def summary(self) -> tuple[str, ...]:
        jobs = " and ".join(MERGED_PR_JOBS)
        return (f"run {jobs} on {TARGET_EVENT}, which can write for pull requests from forks",)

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

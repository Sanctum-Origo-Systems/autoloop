"""Cron 1: Triage untriaged GitHub issues via Claude."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from autoloop.config import AutoLoopConfig, RepoContext

from autoloop.claude_runner import ClaudeResult, extract_json_object, run_claude
from autoloop.config import QUESTION_LABEL, REVIEW_QUEUE_LABEL
from autoloop.create_issue import build_issue_body
from autoloop.implement_issue import detect_issue_type, parse_spec_references, read_conventions
from autoloop.integrity import _span
from autoloop.redact import publishable
from autoloop.review_queue import (
    _DEPENDS_ON_RE,
    _ZWSP,
    iter_markdown_segments,
    parse_dependency_numbers,
    strip_markdown_code,
)

PRIORITY_LABELS = ("p0", "p1", "p2", "p3")

# Largest sub-issue that validate_decomposition will build by merging, and the largest
# needs-decomposition verdict a sub-issue (depth >= 1) is approved at instead of re-split.
SUB_ISSUE_MAX_POINTS = 5


def size_limit(cfg: AutoLoopConfig, depth: int) -> int:
    """Return the most story points that triage accepts as one issue at this split depth."""
    if depth:
        return max(cfg.max_story_points, SUB_ISSUE_MAX_POINTS)
    return cfg.max_story_points


def build_triage_prompt(cfg: AutoLoopConfig, depth: int = 0) -> str:
    """Build the triage prompt with config-supplied thresholds and commands.

    *depth* is how many times the work was already split: 0 for a root issue.
    """
    limit = size_limit(cfg, depth)
    already_split = ""
    if depth:
        already_split = f"""
This issue is already one part of a larger issue that was split (depth {depth}). Splitting it
again costs another review and merge round, so do that only above {limit} points.
"""
    return f"""\
Evaluate this GitHub issue for implementation readiness.

The project source tree and CLAUDE.md are provided below the requirements. Use
them as ground truth about the codebase:
- Validate file references. If the issue names a module, path, or function that
  does not appear in the project tree, treat the reference as invalid: lower your
  confidence in the estimate and call out the invalid reference in "reason".
- Assess feasibility. Judge whether the acceptance criteria are realistic for the
  codebase's actual architecture.
- Detect duplication. If the issue requests functionality that already exists in
  the tree, note the duplication in "reason" and reduce the readiness accordingly.

TEMPLATE REQUIREMENTS — reject if missing:
- Summary (one clear sentence)
- Type (bug/feature/refactor/chore/docs)
- Expected Behavior (specific and testable)
- Acceptance Criteria (at least one checkbox item)

"Files to Modify" is optional — do NOT reject for missing files.

REJECTION GUIDANCE:
- When rejecting, explain what is missing or vague at the module or function level.
- Do NOT suggest specific line numbers, variable names, or exact assertion text.
- Good: "Expected Behavior should describe observable output, not internal state"
- Bad: "add assertion 'PROFILE.md content appears at index 3 of system_prompt'"
- The goal is to tell the submitter WHAT to fix, not HOW to implement it.

SIZE ESTIMATION:
Count only new or changed source lines. Tests, fixtures and docs do not add points:
a normal change has two to three times as many test lines as source lines.
- 1 point: one source file, under 50 source lines
- 2 points: up to 100 source lines
- 3 points: up to 200 source lines
- 5 points: up to 400 source lines that form one coherent change, including one new module
- 8 points: more than 400 source lines, or several changes that are each useful alone
The number of acceptance criteria or test cases is not a measure of size.
{already_split}
PROJECT COMMANDS:
- Test: {cfg.verify_cmd}
- Lint: {cfg.lint_command}

DECOMPOSITION CONSTRAINTS (for "needs-decomposition" verdict):
1. Decompose by LOGICAL UNIT OF CHANGE, not by individual acceptance criterion.
   Group related criteria that form a coherent PR.
2. Group acceptance criteria that modify the same file(s) into ONE sub-issue.
3. Test files, fixtures, and related test helpers belong in ONE sub-issue.
4. Never create a sub-issue smaller than 2 story points.
   Merge anything smaller with a related sub-issue.
5. Never produce more than 12 sub-issues from a single parent issue.
6. If multiple criteria are trivial (< 10 lines each), group them by module or theme.

Size sub-issues on the same scale. Aim for 3 to {SUB_ISSUE_MAX_POINTS} points each.

Before returning a decomposition, self-check:
- Any sub-issue < 2 points? → merge it with a related neighbor
- Any sub-issue > {SUB_ISSUE_MAX_POINTS} points? → divide it further in this decomposition
- Multiple sub-issues targeting the same file? → merge them
- More than 12 sub-issues? → re-decompose at a higher abstraction level

VERDICT:
- "ready" if template complete AND estimated ≤{limit} points
- "needs-decomposition" if template complete BUT >{limit} points
- "rejected" if template incomplete or vague

OPEN QUESTIONS:
Look for these three gaps, which an implementer would have to fill by guessing:
1. Does the issue contradict a line of a referenced spec section, if any are given at the end?
2. Does the issue list the files to change, but leave out a file that has to change too?
3. Does it delete, overwrite, publish or migrate something without saying what happens
   when a step fails?
Ask only about a gap that you can show with a line of the issue. Most issues have none.
Don't ask what the issue or a comment on it already asks or answers.
Questions never change the verdict, the points, the priority, the reason or files_missing.

Respond with JSON only:
{{{{
  "verdict": "ready" | "needs-decomposition" | "rejected",
  "points": 1 | 2 | 3 | 5 | 8,
  "priority": "p0" | "p1" | "p2",
  "reason": "one line",
  "files_missing": true | false,
  "decomposition": [...],
  "questions": [...]
}}}}

Include "decomposition" only if verdict is "needs-decomposition".
Each sub-issue: {{{{order, title, points, depends_on, files, why_first/why_after}}}}.

Include "questions" only if you found such a gap, and put it last.
Each question: {{{{question, issue_line, spec_line}}}}.
- question: one short question. For gap 2, name the file.
- issue_line: the line of the issue it is about, copied exactly.
- spec_line: only for gap 1: the line of the spec that says something else, copied exactly.
"""


FILE_DISCOVERY_PROMPT = """\
Given this issue and the project structure, identify files to modify and test.

Project structure:
{tree}

CLAUDE.md:
{claude_md}

Issue #{number}: {title}
{body}

Respond with JSON only:
{{
  "files_to_modify": [
    {{"path": "src/fox/example.py", "reason": "main"}},
    {{"path": "tests/test_example.py", "reason": "test coverage"}}
  ]
}}
"""

SUB_ISSUE_PROMPT = """\
Generate structured issue fields for this sub-issue of a decomposed parent.

Parent issue: #{parent_number}
Parent summary: {parent_summary}

Sub-issue: {step_title}
Files: {step_files}
Reason for ordering: {step_reason}

Project verification command: {verify_cmd}
Project lint command: {lint_cmd}

Respond with JSON only:
{{
  "expected_behavior": "specific, testable description",
  "acceptance_criteria": ["criterion 1", "criterion 2"]
}}

Rules:
- Expected behavior must describe observable outputs, not repeat the title.
- Acceptance criteria must be verifiable by running a test or command.
- Do not include generic criteria like "tests pass" or "lint clean".
- Reference function names and modules, not line numbers.
- Reference the project's verify command ("{verify_cmd}") in acceptance criteria, not hardcoded tool names.
- Reference the project's lint command ("{lint_cmd}") in acceptance criteria, or omit lint criteria if empty.
"""

REWRITE_PROMPT = """\
This GitHub issue was rejected by automated triage. Rewrite the issue body so it
addresses the rejection reason and passes triage on the next attempt.

REJECTION REASON:
{reason}

CURRENT ISSUE BODY:
{body}

The rewritten body MUST satisfy every template requirement:
- Summary (one clear sentence)
- Type (bug/feature/refactor/chore/docs)
- Expected Behavior (specific and testable — describe observable output)
- Acceptance Criteria (at least one checkbox item, each verifiable)

Rules:
- Fix only what the rejection flagged; preserve the original intent and scope.
- Keep the existing `## ` section headers.
- Reference function names and modules, not line numbers.
- Respond with the full rewritten issue body as markdown ONLY — no preamble,
  no surrounding code fences, no commentary.
"""

DUPLICATE_CONFIRM_PROMPT = """\
A cheap prefilter flagged these two GitHub issues as possible duplicates because
they overlap: {overlap}

Do these two issues describe the same change? Sharing a file or a command name is
not enough; answer true only if implementing one would make the other redundant.

Issue #{number_a}: {title_a}
{body_a}

---

Issue #{number_b}: {title_b}
{body_b}

Respond with JSON only:
{{"duplicate": true|false, "reason": "one sentence"}}
"""


# --- Pure functions (testable without mocking) ---


def _extract_dependency_notes(body: str) -> str:
    """Extract dependency content from a '## Dependencies' section in an issue body."""
    match = re.search(r"## Dependencies\n(.*?)(?:\n## |\Z)", body, re.DOTALL)
    if not match:
        return ""
    return match.group(1).strip()


def _extract_parent_dependency_numbers(body: str) -> list[int]:
    """Collect dependency numbers from bare ``Depends on:`` lines and a '## Dependencies' section.

    Fenced code blocks are ignored. Numbers are returned in order of appearance with
    duplicates removed.
    """
    numbers = parse_dependency_numbers(body)
    for n in re.findall(r"#(\d+)", _extract_dependency_notes(strip_markdown_code(body))):
        if int(n) not in numbers:
            numbers.append(int(n))
    return numbers


def inherited_labels(parent_labels: list[dict] | None, cfg: AutoLoopConfig) -> list[str]:
    """Return the parent's label names that a sub-issue should be created with.

    Labels describing the parent's own triage state (including priority) are left out.
    ``blocked`` is left out too: it is added in a separate step after creation. So is
    ``question``: each sub-issue is triaged itself.
    """
    skip = {*cfg.triage_labels, REVIEW_QUEUE_LABEL, *PRIORITY_LABELS, "blocked", QUESTION_LABEL}
    names = [lbl.get("name", "") for lbl in (parent_labels or [])]
    return [name for name in names if name and name not in skip]


def _label_args(labels: list[str]) -> list[str]:
    """Build ``--label`` arguments for gh, which parses each value as a CSV row."""
    args: list[str] = []
    for name in labels:
        if "," in name or '"' in name:
            name = '"' + name.replace('"', '""') + '"'
        args += ["--label", name]
    return args


def last_sub_issues(decomposition: list[dict], step_to_issue: dict[int, int]) -> list[int]:
    """Return created sub-issues that no other created sub-issue depends on.

    For a sequential chain this is only the final sub-issue; independent steps are all kept.
    """
    depended_on = {
        d
        for step in decomposition
        if step.get("order") in step_to_issue
        for d in step.get("depends_on", [])
    }
    return [num for order, num in step_to_issue.items() if order not in depended_on]


def replace_dependency(body: str, old: int, new: list[int]) -> str:
    """Replace ``#old`` in every ``Depends on:`` list in *body* with the ``new`` numbers."""

    def _rewrite(match: re.Match) -> str:
        nums = [int(n) for n in re.findall(r"#(\d+)", match.group(1))]
        if old not in nums:
            return match.group(0)
        refs: list[int] = []
        for n in nums:
            for m in new if n == old else [n]:
                if m not in refs:
                    refs.append(m)
        prefix = match.group(0)[: match.start(1) - match.start(0)]
        return prefix + ", ".join(f"#{n}" for n in refs)

    return "".join(
        text if is_code else _DEPENDS_ON_RE.sub(_rewrite, text)
        for text, is_code in iter_markdown_segments(body, inline=True)
    )


def build_dependency_rewrite_comment(parent: int, new: list[int]) -> str:
    """Comment posted on an issue whose ``Depends on: #parent`` was rewritten."""
    refs = ", ".join(f"#{n}" for n in new)
    return (
        f"**Auto-triage:** #{parent} was decomposed and closed as not planned. "
        f"Updated `Depends on: #{parent}` to `Depends on: {refs}`."
    )


def _filter_open_issues(numbers: list[int], cfg: AutoLoopConfig) -> list[int]:
    """Drop closed issues from *numbers*; keep any whose state can't be determined."""
    open_numbers = []
    for num in numbers:
        proc = subprocess.run(
            ["gh", "issue", "view", str(num), "--repo", cfg.repo, "--json", "state"],
            capture_output=True,
            text=True,
        )
        try:
            state = json.loads(proc.stdout).get("state", "") if proc.returncode == 0 else ""
        except (json.JSONDecodeError, AttributeError):
            state = ""
        if state == "CLOSED":
            continue
        if not state:
            logging.warning("Could not check state of dependency #%s; carrying it over", num)
        open_numbers.append(num)
    return open_numbers


def resolve_spec_sections(issue: dict, cfg: AutoLoopConfig, repo_dir: Path) -> list[str]:
    """Resolve the issue body's ``Spec:`` references to section texts.

    Returns nothing when ``context_paths`` is unset. A reference that cannot resolve is
    logged as a warning naming the reference and skipped. References are parsed and
    budgeted as in implement: ``context_truncation`` is shared across all of them.
    """
    if not cfg.context_paths:
        return []
    from autoloop.context import resolve_section

    remaining = cfg.context_truncation
    sections: list[str] = []
    for ref in parse_spec_references(issue.get("body") or ""):
        if remaining <= 0:
            break
        resolved = resolve_section(ref, cfg.context_paths, remaining, repo_dir)
        if resolved.warning:
            logging.warning(
                "Issue #%s: unresolved spec reference '%s': %s",
                issue["number"],
                ref,
                resolved.warning,
            )
        elif resolved.text:
            sections.append(f"--- {ref} ---\n{resolved.text}")
            remaining -= len(resolved.text)
    return sections


def flag_oversized_body(issue: dict, cfg: AutoLoopConfig) -> bool:
    """Warn and return True when the issue body is longer than ``spec_truncation`` characters."""
    length = len(issue.get("body") or "")
    # truncate_spec treats a non-positive limit as "no truncation".
    if cfg.spec_truncation <= 0 or length <= cfg.spec_truncation:
        return False
    logging.warning(
        "Issue #%s: body is %d characters, over spec_truncation (%d); "
        "implementation will see a truncated spec",
        issue["number"],
        length,
        cfg.spec_truncation,
    )
    return True


def _extract_files_from_body(body: str) -> list[str]:
    """Extract file paths from a '## Files to Modify' section in an issue body."""
    match = re.search(r"## Files to Modify\n(.*?)(?:\n## |\Z)", body, re.DOTALL)
    if not match:
        return []
    files = []
    for line in match.group(1).strip().split("\n"):
        path = line.strip().lstrip("- ").strip().strip("`")
        if path and path != "Unknown" and ("/" in path or "." in path):
            files.append(path)
    return files


def _extract_keywords(text: str) -> set[str]:
    """Extract meaningful keywords from text for similarity comparison."""
    stopwords = {
        "add",
        "all",
        "and",
        "are",
        "been",
        "bug",
        "but",
        "change",
        "chore",
        "could",
        "delete",
        "docs",
        "feat",
        "fix",
        "for",
        "from",
        "get",
        "have",
        "into",
        "make",
        "move",
        "new",
        "not",
        "refactor",
        "remove",
        "set",
        "should",
        "that",
        "the",
        "this",
        "update",
        "use",
        "was",
        "were",
        "will",
        "with",
        "would",
    }
    # Component and verb words that appear in many unrelated titles (#433).
    generic_words = {
        "autoloop",
        "check",
        "doctor",
        "eval",
        "implement",
        "run",
        "test",
        "triage",
    }
    words = re.findall(r"[a-z][a-z0-9_]+", text.lower())
    return {w for w in words if w not in stopwords and w not in generic_words and len(w) > 2}


def detect_duplicate_issues(
    candidate_title: str,
    candidate_files: list[str],
    existing_issues: list[dict],
) -> list[dict]:
    """Check if a candidate overlaps with existing ready/in-progress issues.

    Returns list of potential duplicates: [{"number": 89, "reason": "..."}].
    Flags overlap when files overlap AND at least 2 keywords overlap, or when
    keyword overlap is high.
    """
    candidate_keywords = _extract_keywords(candidate_title)
    candidate_file_set = set(candidate_files)
    duplicates = []

    for issue in existing_issues:
        body = issue.get("body") or ""
        existing_files = set(_extract_files_from_body(body))
        existing_keywords = _extract_keywords(issue.get("title", ""))

        file_overlap = candidate_file_set & existing_files
        keyword_overlap = candidate_keywords & existing_keywords

        if file_overlap and len(keyword_overlap) >= 2:
            file_list = ", ".join(f"`{f}`" for f in sorted(file_overlap))
            keyword_list = ", ".join(sorted(keyword_overlap))
            duplicates.append(
                {
                    "number": issue["number"],
                    "reason": f"both target {file_list} and describe {keyword_list}",
                }
            )
        elif (
            len(keyword_overlap) >= 2
            and candidate_keywords
            and len(keyword_overlap) / len(candidate_keywords) >= 0.5
        ):
            keyword_list = ", ".join(sorted(keyword_overlap))
            duplicates.append(
                {
                    "number": issue["number"],
                    "reason": f"similar scope — shared keywords: {keyword_list}",
                }
            )

    return duplicates


def parse_triage_response(stdout: str) -> dict:
    """Extract JSON verdict from Claude's triage output."""
    # A question can quote a verdict. The answer itself starts before its questions.
    questions = re.search(r',?\s*"questions"\s*:', stdout)
    start = questions.start() if questions else None
    data = extract_json_object(stdout, "verdict", before=start)
    if data is None and start is not None:
        data = _parse_without_questions(stdout[:start])
    if data is None:
        return {"verdict": "rejected", "reason": "Failed to parse triage response"}
    return data


def _parse_without_questions(head: str) -> dict | None:
    """Read an answer whose questions, which come last, broke the JSON. *head* is what comes before.

    They quote lines of the issue, and a backslash or a quote in one can do that.
    """
    data = extract_json_object(head + "}", "verdict")
    if data is None:
        return None
    needed = {"priority", "reason"}
    if data["verdict"] == "needs-decomposition":
        needed.add("decomposition")
    if not needed <= data.keys():
        return None
    logging.warning("The open questions in the triage response could not be parsed")
    return data


MAX_QUESTIONS = 5
MAX_QUESTION_CHARS = 300


def _clean_question_text(value: object) -> str:
    """Return *value* as one line without secrets, or "" if it isn't text."""
    if not isinstance(value, str):
        return ""
    # Half of a surrogate pair, which JSON can contain, can't be given to `gh`.
    text = value.encode(errors="replace").decode()
    return " ".join(publishable(text).split())


def format_questions(verdict: dict) -> str:
    """Return the usable questions of a triage answer as a Markdown list, or "" without any.

    The text is cleaned before it is cut, because half a secret is not recognized. Nothing in it
    mentions a person, refers to an issue or is HTML, which could hide the lines below.
    """
    questions = verdict.get("questions")
    items: list[str] = []
    for entry in questions if isinstance(questions, list) else []:
        if not isinstance(entry, dict):
            continue
        question, issue_line, spec_line = (
            _clean_question_text(entry.get(key)) for key in ("question", "issue_line", "spec_line")
        )
        if not question or not issue_line:
            continue
        if len(question) > MAX_QUESTION_CHARS:
            question = question[: MAX_QUESTION_CHARS - 1] + "…"
        item = f"{len(items) + 1}. " + re.sub(r"[@<]|#(?=\d)", rf"\g<0>{_ZWSP}", question)
        item += f"\n   - Issue: {_span(issue_line, MAX_QUESTION_CHARS)}"
        if spec_line:
            item += f"\n   - Spec: {_span(spec_line, MAX_QUESTION_CHARS)}"
        items.append(item)
    return "\n".join(items[:MAX_QUESTIONS])


def parse_duplicate_confirmation(stdout: str) -> dict | None:
    """Extract {"duplicate": bool, "reason": str} from Claude's output, or None."""
    data = extract_json_object(stdout, "duplicate")
    if data is None or not isinstance(data["duplicate"], bool):
        return None
    return {"duplicate": data["duplicate"], "reason": str(data.get("reason") or "")}


def parse_file_discovery_response(stdout: str) -> list[dict]:
    """Extract file list JSON from Claude's file discovery output."""
    data = extract_json_object(stdout, "files_to_modify")
    return data["files_to_modify"] if data else []


def validate_discovered_files(files: list[dict], repo_dir: Path) -> list[dict]:
    """Filter to files that exist or are new test files."""
    return [f for f in files if (repo_dir / f["path"]).exists() or f["path"].startswith("tests/")]


def parse_sub_issue_response(stdout: str) -> dict | None:
    """Extract sub-issue fields JSON from Claude's output."""
    return extract_json_object(stdout, "expected_behavior")


def parse_rewritten_body(stdout: str) -> str | None:
    """Extract a rewritten issue body from Claude's output."""
    text = stdout.strip()
    if text.startswith("```"):
        newline = text.find("\n")
        if newline != -1:
            text = text[newline + 1 :]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
        text = text.strip()
    if "## " not in text:
        return None
    return text


def _merge_steps(a: dict, b: dict) -> dict:
    """Merge two decomposition steps into one consolidated step."""
    files_a = a.get("files", [])
    files_b = b.get("files", [])
    merged_files = sorted(set(files_a) | set(files_b))
    points = a.get("points", 1) + b.get("points", 1)
    why_a = a.get("why_first") or a.get("why_after", "")
    why_b = b.get("why_first") or b.get("why_after", "")
    why = "; ".join(filter(None, [why_a, why_b]))
    merged_deps = list(set(a.get("depends_on", [])) | set(b.get("depends_on", [])))
    original_orders = a.get("_original_orders", set()) | b.get("_original_orders", set())
    return {
        "order": min(a.get("order", 1), b.get("order", 1)),
        "title": a["title"] + " + " + b["title"],
        "points": points,
        "depends_on": merged_deps,
        "files": merged_files,
        "why_after": why,
        "_original_orders": original_orders,
    }


def validate_decomposition(decomposition: list[dict], max_sub_issues: int = 12) -> list[dict]:
    """Consolidate over-decomposed sub-issues by merging shared-file and tiny steps."""
    if len(decomposition) <= 1:
        return list(decomposition)

    steps = [dict(s) for s in decomposition]

    # Tag each step with its original order(s) for dependency remapping
    for s in steps:
        s.setdefault("_original_orders", {s.get("order", 0)})

    def combined_points(a: dict, b: dict) -> int:
        return a.get("points", 1) + b.get("points", 1)

    # Pass 1: Merge steps that share any file, unless the result would exceed the
    # sub-issue ceiling. Unmerged steps that share a file are ordered instead.
    changed = True
    while changed:
        changed = False
        i = 0
        while i < len(steps):
            files_i = set(steps[i].get("files", []))
            if not files_i:
                i += 1
                continue
            j = i + 1
            while j < len(steps):
                files_j = set(steps[j].get("files", []))
                if not files_i & files_j:
                    j += 1
                elif combined_points(steps[i], steps[j]) <= SUB_ISSUE_MAX_POINTS:
                    steps[i] = _merge_steps(steps[i], steps[j])
                    files_i = set(steps[i].get("files", []))
                    del steps[j]
                    changed = True
                else:
                    deps_i = set(steps[i].get("depends_on", []))
                    if not deps_i & steps[j]["_original_orders"]:
                        dep = min(steps[i]["_original_orders"])
                        deps_j = list(steps[j].get("depends_on", []))
                        if dep not in deps_j:
                            steps[j]["depends_on"] = deps_j + [dep]
                    j += 1
            i += 1

    # Pass 2: Absorb steps with < 2 story points into nearest neighbor, preferring
    # one that stays within the sub-issue ceiling
    changed = True
    while changed and len(steps) > 1:
        changed = False
        for i, s in enumerate(steps):
            if s.get("points", 0) < 2:
                candidates = [n for n in (i + 1, i - 1) if 0 <= n < len(steps)]
                fitting = [
                    n for n in candidates if combined_points(steps[n], s) <= SUB_ISSUE_MAX_POINTS
                ]
                if fitting:
                    neighbor = fitting[0]
                else:
                    neighbor = min(candidates, key=lambda n: steps[n].get("points", 0))
                steps[neighbor] = _merge_steps(steps[neighbor], steps[i])
                del steps[i]
                changed = True
                break

    # Pass 3: Force-merge smallest pairs until at or below cap
    while len(steps) > max_sub_issues:
        min_idx = min(range(len(steps)), key=lambda i: steps[i].get("points", 0))
        neighbor = min_idx + 1 if min_idx + 1 < len(steps) else min_idx - 1
        steps[neighbor] = _merge_steps(steps[neighbor], steps[min_idx])
        del steps[min_idx]

    # Build mapping: original order -> new step index
    order_mapping: dict[int, int] = {}
    for i, step in enumerate(steps, 1):
        for orig in step.get("_original_orders", set()):
            order_mapping[orig] = i

    # Renumber and remap depends_on
    for i, step in enumerate(steps, 1):
        step["order"] = i
        remapped = set()
        for dep in step.get("depends_on", []):
            new_idx = order_mapping.get(dep)
            if new_idx and new_idx != i:
                remapped.add(new_idx)
        step["depends_on"] = sorted(remapped)
        step.pop("_original_orders", None)

    return steps


def build_decomposition_comment(result: dict) -> str:
    """Build markdown table from decomposition array."""
    rows = []
    for step in result.get("decomposition", []):
        deps = ", ".join(f"Step {d}" for d in step.get("depends_on", [])) or "—"
        files = ", ".join(f"`{f}`" for f in step.get("files", []))
        rows.append(f"| {step['order']} | {step['title']} | {step['points']} | {deps} | {files} |")
    table = (
        f"**Auto-triage:** Estimated at {result['points']} points"
        f" — needs decomposition.\n\n"
        f"| Order | Sub-issue | Pts | Depends on | Files |\n"
        f"|-------|-----------|-----|------------|-------|\n" + "\n".join(rows)
    )
    why_lines = []
    for step in result.get("decomposition", []):
        reason = step.get("why_first") or step.get("why_after", "")
        if reason:
            why_lines.append(f"- Step {step['order']}: {reason}")
    if why_lines:
        table += "\n\n**Why this order:**\n" + "\n".join(why_lines)
    table += (
        "\n\nCreate sub-issues using the issue template. Use `Depends on: #N`\n"
        "(real issue numbers) in the Dependencies field. The implementation bot\n"
        "skips issues whose dependencies aren't merged yet."
    )
    return table


def build_sub_issue_summary_comment(parent_number: int, sub_issues: list[int]) -> str:
    """Build the parent comment listing the created sub-issue numbers."""
    lines = "\n".join(f"- #{n}" for n in sub_issues)
    return (
        f"**Auto-triage — Sub-issues created:**\n\n"
        f"Decomposed #{parent_number} into {len(sub_issues)} sub-issue(s):\n{lines}"
    )


def log_run(
    issue_number: int,
    success: bool,
    attempts: int,
    duration: float,
    cost_usd: float,
    data_dir: Path,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    run_type: str = "implement",
    issues_triaged: int = 0,
    *,
    model: str,
):
    """Append a JSON entry to the run history log.

    model is the resolved model id that did the work, after autoloop.toml and env overrides.
    """
    entry = {
        "timestamp": datetime.now(UTC).isoformat(),
        "type": run_type,
        "issue": issue_number,
        "model": model,
        "success": success,
        "attempts": attempts,
        "duration_seconds": round(duration),
        "cost_usd": round(cost_usd, 2),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
    }
    if issues_triaged:
        entry["issues_triaged"] = issues_triaged
    log_file = data_dir / "run_history.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with open(log_file, "a") as f:
        f.write(json.dumps(entry) + "\n")


# --- Jev shadow-mode helpers ---


def jev_triage(issue: dict, cfg: AutoLoopConfig) -> dict:
    """Call the Jev triage helper via the jev module and return its response."""
    from autoloop.jev import triage

    issue_text = f"Title: {issue.get('title', '')}\n\nBody:\n{issue.get('body') or ''}"
    return triage(
        issue_text,
        api_key_env=cfg.jev_api_key_env,
        model=cfg.jev_model,
        timeout=cfg.jev_timeout_seconds,
        gate_low=cfg.jev_gate_low,
        gate_high=cfg.jev_gate_high,
        bands=cfg.jev_bands,
        mode=cfg.jev_mode,
    )


# --- Subprocess functions ---


TRUSTED_AUTHOR_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}


def fetch_issue_comments(issue_number: int, cfg: AutoLoopConfig) -> list[str]:
    """Fetch comment bodies for an issue, filtered to trusted author associations."""
    result = subprocess.run(
        [
            "gh",
            "issue",
            "view",
            str(issue_number),
            "--repo",
            cfg.repo,
            "--json",
            "comments",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return []
    try:
        data = json.loads(result.stdout)
        comments = data.get("comments", [])
        total = 0
        bodies: list[str] = []
        for c in comments:
            body = c.get("body", "")
            if not body:
                continue
            total += 1
            if c.get("authorAssociation", "") in TRUSTED_AUTHOR_ASSOCIATIONS:
                bodies.append(body)
        skipped = total - len(bodies)
        if skipped:
            logging.info(
                "Issue #%s: included %d comment(s), skipped %d non-collaborator comment(s)",
                issue_number,
                len(bodies),
                skipped,
            )
        return bodies
    except (json.JSONDecodeError, AttributeError):
        return []


def format_comments_for_prompt(comments: list[str], max_chars: int = 0) -> str:
    """Format issue comments for inclusion in a prompt.

    When max_chars > 0, truncates the result with a note.
    """
    if not comments:
        return ""
    parts = ["\n\n--- Issue Comments ---"]
    for i, body in enumerate(comments, 1):
        parts.append(f"\n\nComment {i}:\n{body}")
    text = "".join(parts)
    if max_chars > 0 and len(text) > max_chars:
        text = text[:max_chars] + "\n\n[Comments truncated.]"
    return text


def list_project_files(repo_dir: Path, tree_paths: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Return the repo's tracked files, sorted, limited to *tree_paths* when given.

    Uses ``git ls-files`` so ignored and untracked files are left out. Outside a git repo,
    falls back to the ``.py`` files under ``src/`` and ``tests/`` (``tree_paths`` is ignored).
    """
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z", "--", *tree_paths],
            capture_output=True,
            text=True,
            cwd=repo_dir,
        )
    except FileNotFoundError:
        result = None
    if result is not None and result.returncode == 0:
        return sorted(f for f in result.stdout.split("\0") if f)
    found = subprocess.run(
        ["find", "src/", "tests/", "-name", "*.py", "-not", "-path", "*__pycache__*"],
        capture_output=True,
        text=True,
        cwd=repo_dir,
    ).stdout
    return sorted(found.splitlines())


def truncate_tree(tree: str, limit: int) -> str:
    """Cut *tree* to *limit* chars on a line boundary and note how many files were left out."""
    if len(tree) <= limit:
        return tree
    cut = tree.rfind("\n", 0, limit) + 1 or max(limit, 0)
    omitted = len(tree[cut:].splitlines())
    shown = tree[:cut]
    if shown and not shown.endswith("\n"):
        shown += "\n"
    return shown + f"... {omitted} more files not shown\n"


def load_project_context(
    repo_dir: Path, tree_paths: list[str] | tuple[str, ...] = ()
) -> tuple[str, str]:
    """Return the project file tree and CLAUDE.md contents for prompt context."""
    files = list_project_files(repo_dir, tree_paths)
    tree = "".join(f + "\n" for f in files)
    claude_md = read_conventions(repo_dir)
    return tree, claude_md


def fetch_single_issue(issue_number: int, cfg: AutoLoopConfig) -> dict | None:
    """Fetch a single issue by number via gh issue view."""
    result = subprocess.run(
        [
            "gh",
            "issue",
            "view",
            str(issue_number),
            "--repo",
            cfg.repo,
            "--json",
            "number,title,body,labels",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except (json.JSONDecodeError, AttributeError):
        return None


def list_untriaged_issues(cfg: AutoLoopConfig) -> list[dict]:
    """Fetch open issues that have no triage labels yet.

    Always skips the Review Queue issue, even if ``cfg.triage_labels`` omits its label.
    """
    triage_labels = set(cfg.triage_labels) | {REVIEW_QUEUE_LABEL}
    result = subprocess.run(
        [
            "gh",
            "issue",
            "list",
            "--repo",
            cfg.repo,
            "--state",
            "open",
            "--json",
            "number,title,body,labels",
            "--limit",
            "50",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return []
    issues = json.loads(result.stdout)
    return [
        i for i in issues if not any(lbl["name"] in triage_labels for lbl in i.get("labels", []))
    ]


def build_evaluation_prompt(
    issue: dict,
    cfg: AutoLoopConfig,
    repo_dir: Path,
    tree: str,
    claude_md: str,
    comments_text: str,
    depth: int = 0,
) -> str:
    """Assemble the full triage prompt for one issue, with any referenced spec sections."""
    prompt = (
        build_triage_prompt(cfg, depth)
        + "\n\nPROJECT STRUCTURE:\n"
        + truncate_tree(tree, cfg.tree_truncation)
        + "\n\nCLAUDE.md:\n"
        + claude_md
        + f"\n\nIssue #{issue['number']}: {issue['title']}\n\n"
        + (issue.get("body") or "")
        + comments_text
    )
    sections = resolve_spec_sections(issue, cfg, repo_dir)
    if sections:
        prompt += "\n\nREFERENCED SPEC SECTIONS:\n\n" + "\n\n".join(sections)
    return prompt


def evaluate_issue(
    issue: dict, cfg: AutoLoopConfig, repo_dir: Path, depth: int = 0
) -> tuple[dict, ClaudeResult]:
    """Run Claude to evaluate an issue at split *depth* against the triage prompt."""
    flag_oversized_body(issue, cfg)
    tree, claude_md = load_project_context(repo_dir, cfg.tree_paths)
    comments = fetch_issue_comments(issue["number"], cfg)
    comments_text = format_comments_for_prompt(comments, max_chars=cfg.comment_truncation)
    prompt = build_evaluation_prompt(issue, cfg, repo_dir, tree, claude_md, comments_text, depth)
    result = run_claude(prompt, cfg.triage_model, cfg.triage_timeout, repo_dir=repo_dir)
    if not result.success:
        verdict = {
            "verdict": "rejected",
            "reason": "Triage timed out — issue body may be too large",
        }
        return verdict, result
    return parse_triage_response(result.text), result


def discover_files(
    issue: dict, cfg: AutoLoopConfig, repo_dir: Path
) -> tuple[list[dict], ClaudeResult]:
    """Ask Claude to identify relevant files for an issue."""
    tree, claude_md = load_project_context(repo_dir, cfg.tree_paths)
    prompt = FILE_DISCOVERY_PROMPT.format(
        tree=truncate_tree(tree, cfg.tree_truncation),
        claude_md=claude_md,
        number=issue["number"],
        title=issue["title"],
        body=issue["body"] or "",
    )

    result = run_claude(prompt, cfg.triage_model, cfg.triage_timeout, repo_dir=repo_dir)
    if not result.success:
        return [], result

    files = parse_file_discovery_response(result.text)
    return validate_discovered_files(files, repo_dir), result


def list_issues_with_labels(cfg: AutoLoopConfig, labels: list[str]) -> list[dict]:
    """Fetch open issues that have any of the specified labels."""
    seen: set[int] = set()
    results: list[dict] = []
    for label in labels:
        proc = subprocess.run(
            [
                "gh",
                "issue",
                "list",
                "--repo",
                cfg.repo,
                "--state",
                "open",
                "--label",
                label,
                "--json",
                "number,title,body,labels",
                "--limit",
                "50",
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            continue
        for issue in json.loads(proc.stdout):
            if issue["number"] not in seen:
                seen.add(issue["number"])
                results.append(issue)
    return results


def flag_duplicate(number: int, duplicates: list[dict], cfg: AutoLoopConfig, priority: str = ""):
    """Label issue needs-human and comment about potential duplicates."""
    dup_lines = "\n".join(
        f"- Potential duplicate of #{d['number']} — {d['reason']}" for d in duplicates
    )
    labels = "needs-human"
    if priority:
        labels += f",{priority}"
    subprocess.run(
        [
            "gh",
            "issue",
            "edit",
            str(number),
            "--repo",
            cfg.repo,
            "--add-label",
            labels,
        ],
    )
    subprocess.run(
        [
            "gh",
            "issue",
            "comment",
            str(number),
            "--repo",
            cfg.repo,
            "--body",
            publishable(f"**Auto-triage — needs-human (potential duplicate):**\n\n{dup_lines}"),
        ],
    )


def confirm_duplicate(
    issue: dict,
    existing: dict,
    overlap: str,
    cfg: AutoLoopConfig,
    *,
    repo_dir: Path | None = None,
) -> tuple[dict | None, ClaudeResult]:
    """Ask the triage model whether two prefilter-flagged issues are the same change.

    Returns (None, result) when the call fails or the answer can't be parsed.
    """
    prompt = DUPLICATE_CONFIRM_PROMPT.format(
        overlap=overlap,
        number_a=issue["number"],
        title_a=issue.get("title", ""),
        body_a=issue.get("body") or "",
        number_b=existing["number"],
        title_b=existing.get("title", ""),
        body_b=existing.get("body") or "",
    )
    result = run_claude(prompt, cfg.triage_model, cfg.triage_timeout, repo_dir=repo_dir)
    if not result.success:
        return None, result
    return parse_duplicate_confirmation(result.text), result


def enrich_issue_with_files(number: int, files: list[dict], cfg: AutoLoopConfig):
    """Comment with discovered files so the implementation agent sees them."""
    file_lines = "\n".join(f"- `{f['path']}` — {f['reason']}" for f in files)
    comment = f"**Auto-triage — File Discovery:**\n\nIdentified files to modify:\n{file_lines}"
    subprocess.run(
        ["gh", "issue", "comment", str(number), "--repo", cfg.repo, "--body", publishable(comment)],
    )


def reject_issue(number: int, reason: str, cfg: AutoLoopConfig):
    """Label issue as rejected and comment with the reason."""
    subprocess.run(
        [
            "gh",
            "issue",
            "edit",
            str(number),
            "--repo",
            cfg.repo,
            "--add-label",
            "rejected",
        ],
    )
    subprocess.run(
        [
            "gh",
            "issue",
            "comment",
            str(number),
            "--repo",
            cfg.repo,
            "--body",
            publishable(f"**Auto-triage — Rejected:** {reason}"),
        ],
    )


def rewrite_issue_body(
    issue: dict, reason: str, cfg: AutoLoopConfig, *, repo_dir: Path | None = None
) -> tuple[str | None, ClaudeResult]:
    """Ask Claude to rewrite a rejected issue body to address the reason."""
    prompt = REWRITE_PROMPT.format(reason=reason, body=issue.get("body") or "")
    result = run_claude(prompt, cfg.triage_model, cfg.triage_timeout, repo_dir=repo_dir)
    if not result.success:
        return None, result
    return parse_rewritten_body(result.text), result


def apply_rewrite(number: int, body: str, cfg: AutoLoopConfig):
    """Update the issue body, drop the 'rejected' label, and note the auto-fix."""
    subprocess.run(
        ["gh", "issue", "edit", str(number), "--repo", cfg.repo, "--body", publishable(body)],
    )
    subprocess.run(
        [
            "gh",
            "issue",
            "edit",
            str(number),
            "--repo",
            cfg.repo,
            "--remove-label",
            "rejected",
        ],
        capture_output=True,
    )
    subprocess.run(
        [
            "gh",
            "issue",
            "comment",
            str(number),
            "--repo",
            cfg.repo,
            "--body",
            "**Auto-triage — Auto-fix:** Rewrote the issue body to address the "
            "rejection reason and re-triaging once.",
        ],
    )


def approve_issue(number: int, priority: str, reason: str, cfg: AutoLoopConfig):
    """Label issue as ready with priority and comment."""
    subprocess.run(
        [
            "gh",
            "issue",
            "edit",
            str(number),
            "--repo",
            cfg.repo,
            "--add-label",
            f"ready,{priority}",
        ],
    )
    subprocess.run(
        [
            "gh",
            "issue",
            "comment",
            str(number),
            "--repo",
            cfg.repo,
            "--body",
            publishable(f"**Auto-triage — Ready ({priority}):** {reason}"),
        ],
    )


def _questions_marker(body: str) -> str:
    """Return the hidden line that says for which issue text the questions were asked."""
    # GitHub changes line ends and cuts spaces at the end.
    digest = hashlib.sha256(" ".join(body.split()).encode(errors="replace")).hexdigest()[:16]
    return f"<!-- autoloop:open-questions {digest} -->"


def _has_comment(number: int, marker: str, cfg: AutoLoopConfig) -> bool | None:
    """Return whether this account or a trusted one posted *marker*. None if that is unknown."""
    proc = subprocess.run(
        ["gh", "issue", "view", str(number), "--repo", cfg.repo, "--json", "comments"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    try:
        return any(
            marker in comment["body"]
            for comment in json.loads(proc.stdout)["comments"]
            if comment.get("viewerDidAuthor")
            or comment.get("authorAssociation") in TRUSTED_AUTHOR_ASSOCIATIONS
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def post_open_questions(number: int, body: str, verdict: dict, cfg: AutoLoopConfig):
    """Post the open questions of a ready issue in one comment, and add the label `question`.

    Each text of an issue gets this once, whatever Claude asks the next time: so a rephrased
    question isn't posted again, and the label doesn't come back after a person took it off.
    """
    questions = format_questions(verdict)
    if not questions:
        return
    marker = _questions_marker(body)
    has_comment = _has_comment(number, marker, cfg)
    if has_comment:
        return
    comment = (
        f"{marker}\n\n**Auto-triage — Open questions:**\n\n{questions}\n\n"
        "They don't stop the build: without an answer, the agent decides. To decide yourself, "
        f"edit the issue or answer in a comment. Then take the label `{QUESTION_LABEL}` off."
    )
    command = ["gh", "issue", "comment", str(number), "--repo", cfg.repo]
    # Without the comments, nobody knows whether these questions were already asked.
    if (
        has_comment is None
        or subprocess.run([*command, "--body", publishable(comment)]).returncode != 0
    ):
        print(f"  The open questions of #{number} couldn't be posted:\n{questions}")
        return
    labeled = subprocess.run(
        ["gh", "issue", "edit", str(number), "--repo", cfg.repo, "--add-label", QUESTION_LABEL],
    )
    if labeled.returncode != 0:
        print(
            f"  #{number} has open questions, but the label `{QUESTION_LABEL}` couldn't be set. "
            "If the repo doesn't have it, run `autoloop upgrade`."
        )


def suggest_sub_issue_fields(
    parent_number: int,
    parent_summary: str,
    step: dict,
    cfg: AutoLoopConfig,
    *,
    repo_dir: Path | None = None,
) -> dict | None:
    """Ask Claude for a specific Expected Behavior + Acceptance Criteria."""
    if not shutil.which("claude"):
        return None

    why = step.get("why_first") or step.get("why_after", "")
    prompt = SUB_ISSUE_PROMPT.format(
        parent_number=parent_number,
        parent_summary=parent_summary,
        step_title=step["title"],
        step_files=", ".join(step.get("files", [])),
        step_reason=why,
        verify_cmd=cfg.verify_cmd,
        lint_cmd=cfg.lint_command,
    )
    result = run_claude(prompt, cfg.triage_model, cfg.triage_timeout, repo_dir=repo_dir)
    if not result.success:
        return None
    return parse_sub_issue_response(result.text)


def create_sub_issues(
    parent_number: int,
    result: dict,
    cfg: AutoLoopConfig,
    parent_summary: str = "",
    parent_labels: list[dict] | None = None,
    *,
    repo_dir: Path | None = None,
) -> list[int]:
    """Create sub-issues from a decomposition and return their numbers."""
    step_to_issue = create_sub_issues_by_step(
        parent_number, result, cfg, parent_summary, parent_labels, repo_dir=repo_dir
    )
    return list(step_to_issue.values())


def create_sub_issues_by_step(
    parent_number: int,
    result: dict,
    cfg: AutoLoopConfig,
    parent_summary: str = "",
    parent_labels: list[dict] | None = None,
    *,
    repo_dir: Path | None = None,
) -> dict[int, int]:
    """Create sub-issues from a decomposition; map each created step's order to its issue."""
    parent_type = detect_issue_type(parent_summary)
    parent_deps = _filter_open_issues(_extract_parent_dependency_numbers(parent_summary), cfg)
    spec_lines = [f"Spec: {ref}" for ref in parse_spec_references(parent_summary)]
    label_args = _label_args(inherited_labels(parent_labels, cfg))
    parent_is_blocked = any(lbl.get("name") == "blocked" for lbl in (parent_labels or []))
    step_to_issue: dict[int, int] = {}
    for step in result.get("decomposition", []):
        dep_nums = list(parent_deps)
        for d in step.get("depends_on", []):
            if d in step_to_issue and step_to_issue[d] not in dep_nums:
                dep_nums.append(step_to_issue[d])
        deps = "Depends on: " + ", ".join(f"#{n}" for n in dep_nums) if dep_nums else ""

        fields = suggest_sub_issue_fields(
            parent_number, parent_summary, step, cfg, repo_dir=repo_dir
        )
        if fields:
            expected = fields.get("expected_behavior") or step["title"]
            extra_criteria = "\n".join(fields.get("acceptance_criteria", []))
        else:
            expected = step["title"]
            extra_criteria = ""

        issue_type_label = {
            "fix": "bug",
            "refactor": "refactor",
            "docs": "docs",
            "chore": "chore",
        }.get(parent_type, "feature")
        why = step.get("why_first") or step.get("why_after", "")
        body = build_issue_body(
            summary=step["title"],
            issue_type=issue_type_label,
            files="\n".join(step.get("files", [])),
            current_behavior="",
            expected=expected,
            extra_criteria=extra_criteria,
            hints=f"Sub-issue of #{parent_number}. {why}".strip(),
            deps=deps,
            context="\n".join([f"Parent issue: #{parent_number}", *spec_lines]),
        )

        proc = subprocess.run(
            [
                "gh",
                "issue",
                "create",
                "--repo",
                cfg.repo,
                "--title",
                publishable(step["title"]),
                "--body",
                publishable(body),
                *label_args,
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            issue_url = proc.stdout.strip()
            issue_num = int(issue_url.rstrip("/").split("/")[-1])
            step_to_issue[step["order"]] = issue_num
            if parent_is_blocked:
                subprocess.run(
                    [
                        "gh",
                        "issue",
                        "edit",
                        str(issue_num),
                        "--repo",
                        cfg.repo,
                        "--add-label",
                        "blocked",
                    ],
                )

    return step_to_issue


def list_open_dependents(number: int, cfg: AutoLoopConfig) -> list[dict]:
    """Fetch open issues whose ``Depends on:`` lists include *number*."""
    proc = subprocess.run(
        [
            "gh",
            "issue",
            "list",
            "--repo",
            cfg.repo,
            "--state",
            "open",
            "--json",
            "number,body",
            "--limit",
            "1000",
        ],
        capture_output=True,
        text=True,
    )
    try:
        issues = json.loads(proc.stdout) if proc.returncode == 0 else None
    except json.JSONDecodeError:
        issues = None
    if not isinstance(issues, list):
        logging.warning("Could not list open issues to rewrite dependencies on #%s", number)
        return []
    return [i for i in issues if number in parse_dependency_numbers(i.get("body") or "")]


def redirect_dependents(
    parent: int, sub_issues: list[int], cfg: AutoLoopConfig, exclude: list[int] | None = None
) -> list[int]:
    """Rewrite ``Depends on: #parent`` in open issues to point at *sub_issues*.

    Posts a comment on each issue changed and returns their numbers.
    """
    skip = {parent, *(exclude or [])}
    changed: list[int] = []
    for issue in list_open_dependents(parent, cfg):
        if issue["number"] in skip:
            continue
        body = issue.get("body") or ""
        new_body = replace_dependency(body, parent, sub_issues)
        if new_body == body:
            continue
        proc = subprocess.run(
            ["gh", "issue", "edit", str(issue["number"]), "--repo", cfg.repo, "--body", new_body],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            logging.warning("Could not rewrite dependency on #%s in #%s", parent, issue["number"])
            continue
        subprocess.run(
            [
                "gh",
                "issue",
                "comment",
                str(issue["number"]),
                "--repo",
                cfg.repo,
                "--body",
                publishable(build_dependency_rewrite_comment(parent, sub_issues)),
            ],
        )
        changed.append(issue["number"])
    return changed


def decompose_issue(
    number: int,
    result: dict,
    cfg: AutoLoopConfig,
    parent_summary: str = "",
    parent_labels: list[dict] | None = None,
    *,
    repo_dir: Path | None = None,
):
    """Label the parent needs-decomposition, create sub-issues, post summary."""
    validated = dict(result)
    validated["decomposition"] = validate_decomposition(result.get("decomposition", []))

    if len(validated["decomposition"]) <= 1:
        approve_issue(
            number,
            result.get("priority", "p2"),
            "decomposition collapsed to a single unit; implementing as-is",
            cfg,
        )
        post_open_questions(number, parent_summary, result, cfg)
        return

    subprocess.run(
        [
            "gh",
            "issue",
            "edit",
            str(number),
            "--repo",
            cfg.repo,
            "--add-label",
            "needs-decomposition",
        ],
    )
    comment = build_decomposition_comment(validated)
    subprocess.run(
        [
            "gh",
            "issue",
            "comment",
            str(number),
            "--repo",
            cfg.repo,
            "--body",
            publishable(comment),
        ],
    )
    step_to_issue = create_sub_issues_by_step(
        number, validated, cfg, parent_summary, parent_labels, repo_dir=repo_dir
    )
    sub_issues = list(step_to_issue.values())
    if sub_issues:
        redirect_dependents(
            number,
            last_sub_issues(validated["decomposition"], step_to_issue),
            cfg,
            exclude=sub_issues,
        )
        subprocess.run(
            [
                "gh",
                "issue",
                "comment",
                str(number),
                "--repo",
                cfg.repo,
                "--body",
                publishable(build_sub_issue_summary_comment(number, sub_issues)),
            ],
        )
        subprocess.run(
            [
                "gh",
                "issue",
                "close",
                str(number),
                "--repo",
                cfg.repo,
                "--reason",
                "not planned",
                "--comment",
                publishable(
                    f"Decomposed into {len(sub_issues)} sub-issues. "
                    "Closing parent — work continues in children."
                ),
            ],
        )


def fetch_issue_body(issue_number: int | str, cfg: AutoLoopConfig) -> str:
    """Fetch a single issue's body text via gh."""
    proc = subprocess.run(
        ["gh", "issue", "view", str(issue_number), "--repo", cfg.repo, "--json", "body"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return ""
    try:
        return json.loads(proc.stdout).get("body") or ""
    except (json.JSONDecodeError, AttributeError):
        return ""


def _extract_parent_number(body: str) -> str | None:
    """Extract the parent issue number from a body using Parent issue or Sub-issue markers."""
    for pattern in (r"Parent issue: #(\d+)", r"Sub-issue of #(\d+)"):
        match = re.search(pattern, body)
        if match:
            return match.group(1)
    return None


def get_decomposition_depth(issue: dict, cfg: AutoLoopConfig) -> int:
    """Determine how many levels of decomposition above this issue exist.

    Walks the full parent chain via Parent issue / Sub-issue references.
    Returns 0 for root issues, 1 for direct children, 2+ for deeper nesting.
    """
    body = issue.get("body") or ""
    depth = 0
    seen: set[str] = set()
    parent_num = _extract_parent_number(body)
    while parent_num and parent_num not in seen:
        depth += 1
        seen.add(parent_num)
        parent_body = fetch_issue_body(parent_num, cfg)
        parent_num = _extract_parent_number(parent_body)
    return depth


# --- Orchestration ---


def triage_issue(
    ctx: RepoContext,
    issue: dict,
    cfg: AutoLoopConfig,
    auto_fix: bool = True,
    _pass_stats: dict | None = None,
) -> list[ClaudeResult]:
    """Evaluate a single issue and apply the appropriate label."""
    results: list[ClaudeResult] = []
    depth = get_decomposition_depth(issue, cfg)
    verdict, eval_result = evaluate_issue(issue, cfg, ctx.repo_dir, depth)
    results.append(eval_result)

    if cfg.jev_mode == "shadow":
        from autoloop.jev_log import log_decision

        jev_result = None
        jev_error = None
        t0 = time.monotonic()
        try:
            jev_result = jev_triage(issue, cfg)
        except Exception as exc:
            jev_error = str(exc)
        latency = time.monotonic() - t0

        record = {
            "point": "triage",
            "issue": issue["number"],
            "jev_call": jev_result if jev_error is None else {"error": jev_error},
            "incumbent_call": verdict,
            "outcome": "incumbent",
            "ttft": round((jev_result or {}).get("latency", latency), 3),
            "cost": (jev_result or {}).get("cost", 0.0),
            "timestamp": datetime.now(UTC).isoformat(),
        }
        try:
            log_decision(record, ctx, cfg)
        except Exception:
            logging.exception("Failed to log Jev triage decision")

    if verdict["verdict"] == "rejected":
        if auto_fix:
            new_body, rewrite_result = rewrite_issue_body(
                issue, verdict["reason"], cfg, repo_dir=ctx.repo_dir
            )
            results.append(rewrite_result)
            if new_body:
                new_body = publishable(new_body)  # the text that is on GitHub from now on
                apply_rewrite(issue["number"], new_body, cfg)
                results.extend(triage_issue(ctx, {**issue, "body": new_body}, cfg, auto_fix=False))
                return results
        reject_issue(issue["number"], verdict["reason"], cfg)
        return results

    discovered_files: list[dict] = []
    if verdict.get("files_missing", False):
        discovered_files, disc_result = discover_files(issue, cfg, ctx.repo_dir)
        results.append(disc_result)
        if discovered_files:
            enrich_issue_with_files(issue["number"], discovered_files, cfg)

    if verdict["verdict"] == "ready":
        from autoloop.config import touches_protected_path
        from autoloop.create_issue import extract_files_from_spec

        body = issue.get("body") or ""
        mentioned_files = extract_files_from_spec(body)
        if touches_protected_path(mentioned_files, cfg.protected_paths):
            print(f"  #{issue['number']}: touches protected path, routing to needs-human")
            subprocess.run(
                [
                    "gh",
                    "issue",
                    "edit",
                    str(issue["number"]),
                    "--repo",
                    cfg.repo,
                    "--add-label",
                    "needs-human",
                ],
            )
            subprocess.run(
                [
                    "gh",
                    "issue",
                    "comment",
                    str(issue["number"]),
                    "--repo",
                    cfg.repo,
                    "--body",
                    publishable(
                        "**Auto-triage — needs-human:** issue targets protected paths"
                        f" ({', '.join(mentioned_files)}). Requires manual implementation."
                    ),
                ],
            )
            return results

        candidate_files = list(
            set(
                mentioned_files
                + _extract_files_from_body(body)
                + [f["path"] for f in discovered_files]
            )
        )
        existing = list_issues_with_labels(cfg, ["ready", "in-progress"])
        existing = [e for e in existing if e["number"] != issue["number"]]
        candidate_parent = _extract_parent_number(body)
        if candidate_parent:
            existing = [
                e
                for e in existing
                if _extract_parent_number(e.get("body") or "") != candidate_parent
            ]
        candidates = detect_duplicate_issues(issue["title"], candidate_files, existing)
        existing_by_number = {e["number"]: e for e in existing}
        duplicates: list[dict] = []
        overlap_notes: list[str] = []
        for cand in candidates:
            answer, confirm_result = confirm_duplicate(
                issue,
                existing_by_number[cand["number"]],
                cand["reason"],
                cfg,
                repo_dir=ctx.repo_dir,
            )
            results.append(confirm_result)
            # A failed or unparseable answer keeps the candidate (fail safe).
            if answer is None or answer["duplicate"]:
                duplicates.append(cand)
            else:
                overlap_notes.append(
                    f"Overlaps #{cand['number']} ({cand['reason']}); "
                    f"not a duplicate: {answer['reason']}"
                )
        if duplicates:
            print(f"  #{issue['number']}: potential duplicate detected, routing to needs-human")
            flag_duplicate(issue["number"], duplicates, cfg, verdict.get("priority", ""))
            return results

        reason = verdict["reason"]
        if overlap_notes:
            reason += "\n\n" + "\n".join(overlap_notes)
        approve_issue(issue["number"], verdict["priority"], reason, cfg)
        post_open_questions(issue["number"], body, verdict, cfg)
    elif verdict["verdict"] == "needs-decomposition":
        points = verdict.get("points") or 0
        limit = size_limit(cfg, depth)
        # Checked before the depth stop: a sub-issue this small doesn't need a person.
        if depth >= 1 and 0 < points <= limit:
            reason = (
                f"Approved at depth {depth}: sub-issue size limit is {limit}"
                f" points, so this {points}-point sub-issue is not split further despite a"
                f" needs-decomposition verdict. Model's note: {verdict['reason']}"
            )
            approve_issue(issue["number"], verdict["priority"], reason, cfg)
            post_open_questions(issue["number"], issue.get("body") or "", verdict, cfg)
        elif depth >= cfg.max_decomposition_depth:
            print(
                f"  #{issue['number']}: depth {depth} >= max {cfg.max_decomposition_depth},"
                " routing to needs-human"
            )
            subprocess.run(
                [
                    "gh",
                    "issue",
                    "edit",
                    str(issue["number"]),
                    "--repo",
                    cfg.repo,
                    "--add-label",
                    "needs-human",
                ],
            )
            subprocess.run(
                [
                    "gh",
                    "issue",
                    "comment",
                    str(issue["number"]),
                    "--repo",
                    cfg.repo,
                    "--body",
                    publishable(
                        f"**Auto-triage — needs-human:** decomposition depth {depth}"
                        f" >= max {cfg.max_decomposition_depth}. Requires manual decomposition."
                    ),
                ],
            )
        else:
            decompose_issue(
                issue["number"],
                verdict,
                cfg,
                issue.get("body") or "",
                issue.get("labels", []),
                repo_dir=ctx.repo_dir,
            )
            if _pass_stats is not None:
                _pass_stats["decomposed"] += 1

    return results


def main(ctx=None, issue=None, drain=False, max_rounds=None, cfg=None):
    from autoloop.config import RepoContext, load_config
    from autoloop.implement_issue import detect_active_claude_session

    cfg = cfg or load_config()
    if ctx is None:
        ctx = RepoContext(repo_dir=Path.cwd())

    session_detected = detect_active_claude_session(cfg.project_dir)
    if session_detected is True:
        print(
            "Active Claude Code session detected in this directory.\n"
            "Close it, or move the Claude Code session to a parent folder."
        )
        sys.exit(1)

    start_time = time.time()
    results: list[ClaudeResult] = []
    num_triaged = 0

    if issue is not None:
        fetched = fetch_single_issue(issue, cfg)
        if not fetched:
            print(f"Issue #{issue} not found.")
            return
        print(f"Triaging #{fetched['number']}: {fetched['title']}")
        results.extend(triage_issue(ctx, fetched, cfg))
        num_triaged = 1

    elif drain:
        if max_rounds is None:
            max_rounds = 5
        completed_passes = 0
        triaged_this_run: set[int] = set()
        for round_num in range(1, max_rounds + 1):
            untriaged = list_untriaged_issues(cfg)
            new_issues = [i for i in untriaged if i["number"] not in triaged_this_run]
            if not new_issues:
                if completed_passes == 0:
                    print("No untriaged issues found.")
                else:
                    print(f"No untriaged issues remaining. Done in {completed_passes} passes.")
                break
            pass_stats = {"decomposed": 0}
            for iss in new_issues:
                print(f"Triaging #{iss['number']}: {iss['title']}")
                results.extend(triage_issue(ctx, iss, cfg, _pass_stats=pass_stats))
                triaged_this_run.add(iss["number"])
            completed_passes += 1
            num_triaged += len(new_issues)
            n = len(new_issues)
            d = pass_stats["decomposed"]
            print(
                f"Pass {round_num}: triaged {n} {'issue' if n == 1 else 'issues'} ({d} decomposed)"
            )
        else:
            print(
                f"Warning: reached max rounds ({max_rounds}). Some issues may still be untriaged."
            )

    else:
        issues = list_untriaged_issues(cfg)
        if not issues:
            print("No untriaged issues found.")
            return
        for iss in issues:
            print(f"Triaging #{iss['number']}: {iss['title']}")
            results.extend(triage_issue(ctx, iss, cfg))
        num_triaged = len(issues)

    if results:
        elapsed = time.time() - start_time
        total_cost = sum(r.cost_usd for r in results)
        total_input = sum(r.input_tokens for r in results)
        total_output = sum(r.output_tokens for r in results)
        total_cache_read = sum(r.cache_read_tokens for r in results)
        total_cache_creation = sum(r.cache_creation_tokens for r in results)
        total_all = total_input + total_cache_creation + total_cache_read + total_output
        print("\n--- AutoLoop Triage Stats ---")
        print(f"  Duration: {elapsed:.0f}s")
        print(f"  Claude calls: {len(results)}")
        print(f"  Input tokens: {total_input:,}")
        print(f"  Cache creation tokens: {total_cache_creation:,}")
        print(f"  Cache read tokens: {total_cache_read:,}")
        print(f"  Output tokens: {total_output:,}")
        print(f"  Total tokens: {total_all:,}")
        print(f"  Cost: ${total_cost:.2f}")
        log_run(
            0,
            True,
            0,
            elapsed,
            total_cost,
            ctx.data_dir,
            total_input,
            total_output,
            total_cache_read,
            total_cache_creation,
            run_type="triage",
            issues_triaged=num_triaged,
            model=cfg.triage_model,
        )


if __name__ == "__main__":
    main()

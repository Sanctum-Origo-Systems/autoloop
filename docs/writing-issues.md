# Writing good issues

Write a GitHub issue with clear structure. Autoloop works best with specific, testable issues.

**Good issue:**
```
## Summary
Add a --verbose flag to the CLI that prints each processed file

## Type
feature

## Expected Behavior
When --verbose is passed, each file name is printed to stdout as it's processed.
Without --verbose, only the summary count is shown.

## Acceptance Criteria
- [ ] --verbose flag accepted by argument parser
- [ ] Each file printed on its own line when flag is set
- [ ] Default behavior unchanged without the flag
```

**Bad issue (will be rejected by triage):**
```
Make the CLI better. It should show more stuff.
```

## Which files?

You don't need to list which files to modify. Triage identifies the relevant files automatically from the issue description and codebase. Including file paths is helpful if you know them, but not required. Only [builds at the same time](how-it-works.md#build-several-issues-at-the-same-time) need a section `Files to Modify`, with one path per line.

## How big can an issue be?

Any size. Triage estimates the source lines a change needs, without its tests and docs, and gives it points: 1 (under 50 lines), 2 (up to 100), 3 (up to 200), 5 (up to 400 in one coherent change) or 8 (more than that, or several changes that are each useful alone). If an issue scores above `max_story_points`, triage automatically decomposes it into ordered sub-issues with dependency tracking. Each sub-issue keeps the parent's `Spec:` lines and its labels, except labels that describe triage state (`triage_labels`, `review-queue`, and `p0` to `p3`). A sub-issue of up to 5 points is never split again.

## Put issues in order

Add a `Depends on:` line to the issue body, e.g. `Depends on: #12, #15`. Write it as plain text: a line in a code block or inline code is treated as an example and ignored. Implement skips the issue until every listed issue is closed as completed. On GitLab, that means [closed by a merge](how-it-works.md#on-gitlab). [`autoloop run`](how-it-works.md#build-until-nothing-is-left) waits for that and then builds it. If a dependency's state can't be read, the issue counts as blocked. A hand-written PR can carry the same line in its body, and the [Review Queue](review-queue.md) lists it as `blocked` until the dependency closes.

## Point to a spec in the repo

If the details are in a file in your repo, link to the section instead of copying it:

```
Spec: docs/specs/01.md#admission
```

autoloop adds that section to what Claude reads. First list the files it may read in `context_paths`; see [What Claude gets to read](settings.md#what-claude-gets-to-read).

## Create issues from a spec

```bash
autoloop plan --from-spec path/to/spec.md
```

Parses a markdown spec or PRD file for `## Task N:` sections and creates a GitHub issue for each one. The legacy `## Enhancement` tag is also supported for backward compatibility.

Example spec format:

```markdown
## Task 1: Add user authentication

Add login and logout endpoints with session management.

**Problem:** No auth on API endpoints.

**File:** `src/api/auth.py`

## Task 2: Add rate limiting

**Problem:** API allows unlimited requests.

**File:** `src/api/middleware.py`

## Task 3: Add a Makefile

**Type:** chore

**Problem:** No shortcut for common dev commands.
```

The `**File:**` section is optional. Include it if you know which files need modification. The builder will determine the correct files from the description if omitted.

The `**Type:**` line is optional and sets the issue's `## Type` to `bug`, `feature`, `refactor`, `chore`, or `docs`. Without it, the issue is typed `feature`; an unknown value also falls back to `feature` with a printed note. Use `chore` or `docs` for tasks that don't need tests, so `test_gate_skip_types` exempts them from the test-file and mutation gates.

Each section becomes one issue. Triage then handles decomposition and dependency ordering if any issue is too large.

A task runs until the next `## ` heading of any kind; `###` and deeper headings stay part of the task. Text before the first task and under other `## ` headings (such as `## Notes`) is not copied into any issue, and `plan --from-spec` prints a note listing those sections. Have tasks link to shared context instead of relying on it.

`--skip 1,2` leaves out tasks by number, and `--dry-run` prints the issues without creating them.

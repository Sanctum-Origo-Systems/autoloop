# The Review Queue and labels

## The Review Queue issue

`autoloop setup` creates a pinned issue labeled `review-queue`. Its body is the list of what to review next. autoloop rebuilds it from GitHub's live state each time, so merging PRs out of order never leaves it stale.

**Open** lists every open PR in the repo, including hand-written ones, in review order. Each PR has one state:

| State | Meaning |
|---|---|
| `ready` | Can be reviewed and merged now. The first `ready` PR whose CI has finished is marked **next**. |
| `needs update` | Has a merge conflict or failing CI. Rebase it or run `autoloop fix-pr` before reviewing. |
| `blocked` | A `Depends on: #N` line in the PR body, or in the issue it closes (`Closes #N`), points at an issue or PR that is still open. |
| `draft` | A draft PR. |

Rows are ordered by state (in the order above), then by `p0`–`p2` label (the PR's own label first, then its issue's), then by PR number. Notes on a row explain its state:
- `blocked by #N`, `merge conflict`, `CI failing`
- `merge status pending`: GitHub hadn't computed mergeability yet. The PR is listed as `ready`, and the next refresh settles it.
- `overlaps #N`: the two PRs change at least one of the same files, so merging one may force a rebase or lock-file refresh on the other.

**Done** lists the 10 most recently closed PRs, newest first, as `merged <date>` or `closed, not merged`. It's read from GitHub on every refresh, never from the previous body, so it survives a failed run and stays visible after the last open PR merges.

The body is rebuilt:
- at the end of every `autoloop implement` run, batch or `--issue N`
- by the `review-queue` job in the cleanup workflow, whenever a PR is opened, updated, edited, marked ready or draft, or closed, and on CI completion if you enable the `workflow_run` trigger. Events on pull requests from forks skip the job, so those PRs are picked up by the next refresh
- on demand with `autoloop review-queue` (no Claude session; needs `gh` access)

Notes:
- **The body is overwritten on every refresh.** Don't edit it by hand. Comment on the issue instead.
- **Triage always skips the `review-queue` issue,** even if your `triage_labels` leaves the label out.
- **Write dependencies as `Depends on: #N`.** That's the only form the queue reads, in issue bodies and PR bodies.
- **A failed refresh never fails the implement run.** It's logged, and the next refresh catches up.

## Labels

Triage puts one of these on each issue:

| Label | Meaning |
|-------|---------|
| `ready` | Template complete, small enough to implement |
| `needs-decomposition` | Template complete but too large. Sub-issues are created automatically |
| `rejected` | Missing required fields (autoloop attempts to auto-fix and re-triage once) |
| `needs-human` | Touches protected paths or requires human judgment |

These come later, or from you:

| Label | Meaning |
|---|---|
| `in-progress` | autoloop is building it now |
| `in-review` | A PR is open |
| `question` | Triage has open questions about the issue. It blocks nothing. See [Open questions](how-it-works.md#open-questions) |
| `external` | Someone outside the project is working on it |
| `design-required` | Needs a written design first. See [Ask for a design first](how-it-works.md#ask-for-a-design-first) |
| `needs-design` | The design is written and waits for a person |
| `p0`, `p1`, `p2` | Priority, `p0` first |
| `review-queue` | Marks the Review Queue issue itself |

If someone outside the project is working on an issue, add the `external` label yourself. Triage and batch `implement` runs then leave the issue alone. `autoloop setup` creates the label and lists it in `triage_labels`. In a repo set up earlier, create the label and, if your `autoloop.toml` sets `triage_labels`, add `external` to that list.

`autoloop implement` skips ready issues that also carry `needs-human`, `needs-design` or `external`. Remove that label to put an issue back in the queue. `--issue N` ignores labels.

## GitHub's merge queue (optional)

GitHub can test each PR together with the others before it merges. Your CI workflow must run on `merge_group` events for that. Then:

1. Go to **Settings > Rules > Rulesets** (or **Settings > Branches** for classic branch protection)
2. Enable **Require merge queue** on your target branch
3. Under **Required status checks**, add your test job from the CI workflow
4. PRs will be queued, rebased, and CI-verified before merging

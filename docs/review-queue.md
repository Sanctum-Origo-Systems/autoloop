# The Review Queue and labels

## The Review Queue issue

`autoloop setup` creates a pinned issue labeled `review-queue`. Its body is the list of what to review next. autoloop rebuilds it from GitHub's live state each time, so merging PRs out of order never leaves it stale.

**Open** lists every open PR in the repo, including hand-written ones, in review order. Each PR has one state:

| State | Meaning |
|---|---|
| `ready` | Can be reviewed and merged now. The first `ready` PR whose CI has finished is marked **next**. |
| `needs update` | Has a merge conflict or failing CI: rebase it or run `autoloop fix-pr` before reviewing. Or its CI didn't run: start the job again on GitHub. |
| `blocked` | A `Depends on: #N` line in the PR body, or in the issue it closes (`Closes #N`), points at an issue or PR that is still open. |
| `draft` | A draft PR. |

Rows are ordered by state (in the order above), then by `p0`–`p2` label (the PR's own label first, then its issue's), then by PR number. Notes on a row explain its state:
- `blocked by #N`, `merge conflict`, `CI failing`, `CI not run`
- `merge status pending`: GitHub hadn't computed mergeability yet. The PR is listed as `ready`, and the next refresh settles it.
- `overlaps #N`: the two PRs change at least one of the same files, so merging one may force a rebase or lock-file refresh on the other.

With a `[merge]` section in `autoloop.toml`, there is one more column. It says whether the PR could be merged without you, and why. See [Which pull requests could be merged without you](auto-merge.md#which-pull-requests-could-be-merged-without-you).

The CI column has one of these:

| CI | Meaning |
|---|---|
| `pass`, `fail`, `pending` | All jobs passed, at least one failed, or some haven't finished. A skipped job counts as passed |
| `not run` | A job was cancelled, or failed before its first step because no machine was free. So the change wasn't tested in full. Auto-merge doesn't merge it |
| `no checks` | The PR has no checks |
| `unknown` | GitHub couldn't be asked. The next refresh settles it |

In a private repo, GitHub only tells a job that failed from one that never ran if the `review-queue` job in `autoloop-cleanup.yml` has the permission `actions: read`. `autoloop setup` and `autoloop init` write it. In a repo set up earlier, add it below `checks: read`. Without it, such a job is shown as `fail`, with a note that its steps couldn't be read.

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

## What needs you

`autoloop status` starts with everything that waits for a person, each with the reason and a link or a command:

```
Needs you: 3
  PR #12 Add a search box: can be reviewed
    https://github.com/acme-corp/widget/pull/12
  PR #14 Sort the list: merge conflict
    https://github.com/acme-corp/widget/pull/14
    autoloop fix-pr 14
  #9 Delete old accounts: needs-human
    https://github.com/acme-corp/widget/issues/9
Running: #15 Export as CSV, since 2026-01-31 09:00 UTC (12min)
  Last implement: issue #13 — success — $1.20 — 2026-01-31T08:41:07+00:00
Next: 1 ready issue, 2 more wait for another issue
  #16 Import from CSV
  Scheduled timers: none found
```

**Needs you** lists:
- the PRs that the Review Queue shows as `ready` or `needs update`
- open issues labeled `needs-human`, `needs-design` or `question`
- issues that are `in-progress` although nothing builds them. autoloop only knows about builds on the machine where you run the command, so ignore this if the build runs elsewhere
- each workflow whose last run for a push to the default branch failed

If nothing is running, **Running** says why the last [`autoloop run`](how-it-works.md#build-until-nothing-is-left) ended.

What couldn't be read is shown as `unknown`, with the reason. The rest is still shown, and the exit code is 1.

For scripts, `autoloop status --json` prints the same facts. `needs_you` is a list, and so is `unknown`. If the issues couldn't be read, `ready` and `waiting` under `next` are `null`.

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

**To put an issue off,** remove `ready` and `needs-human`, and give it a label of your choice, such as `later`. Create that label on GitHub, and add it to `triage_labels` in `autoloop.toml`. Then the issue isn't triaged, built or listed by `autoloop status`. To take it up again, remove the label, and triage reads it at its next run.

`autoloop implement` skips ready issues that also carry `needs-human`, `needs-design` or `external`. Remove that label to put an issue back in the queue. `--issue N` ignores labels.

## GitHub's merge queue (optional)

GitHub can test each PR together with the others before it merges. Your CI workflow must run on `merge_group` events for that. Then:

1. Go to **Settings > Rules > Rulesets** (or **Settings > Branches** for classic branch protection)
2. Enable **Require merge queue** on your target branch
3. Under **Required status checks**, add your test job from the CI workflow
4. PRs will be queued, rebased, and CI-verified before merging

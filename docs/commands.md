# Commands

Every command explains itself with `--help`, for example `autoloop implement --help`. `autoloop --help` lists the commands in the same groups. Not all of them [work with GitLab](gitlab.md).

## Every day

| Command | Description |
|---------|-------------|
| `autoloop setup` | Add autoloop to this repo: detect the test command and the rest, ask, and open a pull request |
| `autoloop triage` | Read new issues, label them and split the ones that are too big |
| `autoloop run` | [Build until nothing is left](how-it-works.md#build-until-nothing-is-left): one ready issue after another, waiting for merges in between. `--stop` lets the current build finish and then ends it. It takes `--max-parallel` too |
| `autoloop status` | Show [what needs you](review-queue.md#what-needs-you), what is running and what comes next. `--json` prints the same for scripts |
| `autoloop doctor` | Check your tools, logins and settings (`--live` adds a paid permission probe) |

## By hand

| Command | Description |
|---------|-------------|
| `autoloop implement` | Build the top ready issue and open a PR, unless an open PR already closes it (`--issue N --ignore-open-prs` skips that check). `--max-parallel N` builds up to N [independent issues at the same time](how-it-works.md#build-several-issues-at-the-same-time) |
| `autoloop review-pr` | Review a PR (mutation gate + semantic review, no merge). `--depth attack` also [tries to break it](pull-requests.md#attack-a-change-yourself), risky or not, and `--depth basic` leaves that out. Refuses [PRs from outside](pull-requests.md#pull-requests-from-outside) |
| `autoloop fix-pr` | Fix a PR (rebase, resolve conflicts, fix checks). `--findings-file PATH` also has Claude address review findings, even when checks pass. Refuses [PRs from outside](pull-requests.md#pull-requests-from-outside) |
| `autoloop plan` | Create issues from a spec file |
| `autoloop prune` | Remove worktrees and local `autoloop/*` branches whose PRs are merged or closed; keeps worktrees with [unsaved work](how-it-works.md#what-autoloop-never-deletes), open PRs, and unmerged commits (listed for human review, with file names). A merged PR counts only if the branch's last commit is one of the PR's commits: with a later local commit, or if GitHub can't be asked, the branch and its worktree stay. The code of a [failed build](how-it-works.md#if-a-build-fails) is deleted 30 days after its last commit, once its issue is closed. `autoloop implement` runs prune at the start of each run, and autoloop removes a worktree right after it auto-merges that PR. `--dry-run` reports what would be removed without removing anything |
| `autoloop upgrade` | Preview the changes this repo's files need for the installed autoloop version, then ask whether to open a pull request with them from `chore/autoloop-upgrade`. `--yes` doesn't ask; `--dry-run` only previews. See [Upgrading](upgrading.md) |

## Reports

| Command | Description |
|---------|-------------|
| `autoloop eval` | Performance tracking: snapshots, trends, per-module breakdown (zero LLM cost) |
| `autoloop jev-report` | Print the JEV report from the Jev shadow log: agreement, action zones, calibration, baseline (`--output PATH` writes it to a file; `--publish [--pr]` writes `JEV.md` and commits it or opens a PR) |

## Used by workflows

| Command | Description |
|---------|-------------|
| `autoloop auto-close-parent` | Close a parent issue when all its sub-issues are done. The cleanup workflow runs it |
| `autoloop review-queue` | Rebuild the Review Queue issue from live PR state. Needs only `gh` access, no Claude session. The cleanup workflow runs it when a PR or its CI changes |

## Other

| Command | Description |
|---------|-------------|
| `autoloop init` | Write autoloop's files into this folder, without opening a pull request. This is the way to start [on GitLab](gitlab.md) |
| `autoloop preflight` | Run your test and lint commands on the current branch, and list ready issues that are too long to be read in full |
| `autoloop version` | Print installed version |

## Track your results

```bash
autoloop eval                     # numbers from this repo's history
autoloop eval --compare           # compared with the last saved snapshot
autoloop eval --trend             # over all saved snapshots
autoloop eval --output json       # as JSON
autoloop eval --publish --pr      # write EVAL.md and open a PR with it
```

Daily eval snapshots are stored in `~/.autoloop/<id>/eval_snapshots/`. Only published snapshots are committed to `autoloop/eval_snapshots/` together with `EVAL.md` (via PRs with `--publish --pr`). `eval --publish` compares against the last published snapshot and publishes only on a material change, so a no-change run leaves the working tree clean. Add `--force` to publish anyway, e.g. to roll out a fix to how metrics are calculated or formatted. If `chore/eval-<date>` already has an open PR, `--pr` adds the new commit to that PR. If a branch with that name exists without an open PR, here or on GitHub, it stays as it is and the new one gets a suffix (`-2`, `-3`, …). Your local `pre-commit`, `commit-msg` and `pre-push` hooks don't run for report PRs, of `eval` and `jev-report` alike. If publishing fails, `EVAL.md` and the snapshot are restored on `main`.

autoloop's own report, [EVAL.md](../EVAL.md), is updated daily. It shows the first-attempt success rate, the cost over time and each module's numbers. Its Definitions section says how each one is counted. It also gives the number of open PRs still to be counted, and says so when the data is more than 48 hours old.

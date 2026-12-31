# Changelog

## v0.35.1

A fix for the attack review. In a test on a change with a proven fault, it found the fault and its exact cause, but let the change pass, because the fault is rare. It damages stored data, though, and that must never pass. Thanks to another team's testing.

### Review
- fix: a fault that damages stored data always fails the attack review, however rare it is; so does a secret or private data that stays although its deletion was asked for (#818, PR #821) (written by hand)
- fix: `autoloop review-pr N --depth attack` always attacks; before, it could end with exit code 0 without an attack, if it recognized no risk (#818, PR #821)

### CI
- chore: AutoLoop's own cleanup workflow uses v0.35.0 (PR #816) (made by `autoloop upgrade`)

### Docs
- docs: install examples and the `templates/autoloop-cleanup.yml` pin point at v0.35.1.

Total: 2 PRs, $0.00 (1 written by hand, 1 made by `autoloop upgrade`)

## v0.35.0

The attack review learned from its first real run. A fault that hardly anyone meets no longer fails the review: it is listed as a known limit, with the test that shows it. Lost work, published private data and a bypassed approval always fail it. You can now accept a fault, and it doesn't come back. Thanks to another team's testing.

### Review
- feat: the attack review tells rare faults from serious ones, lists the rare ones as known limits, and knows from the start which commands it may run (#805, PR #807) (written by hand)
- feat: a comment `autoloop accept <ID>: <reason>` accepts one fault, with the harm that it does now (#805, PR #807)

### Implement
- fix: Ctrl-C during the mutation check with several workers is never overlooked; before, it very rarely had no effect until a mutant ended (#806, PR #808) (written by hand)

### MCP server
- fix: without its package, `autoloop-mcp` names the full install command; the old hint would have installed another project called `autoloop` from PyPI (#806, PR #808)

### CI
- chore: AutoLoop's own tests take a sixth less time, and may take 20 minutes (#806, PR #808)
- chore: AutoLoop's own cleanup workflow uses v0.34.0 (PR #804) (made by `autoloop upgrade`)

### Docs
- docs: install examples and the `templates/autoloop-cleanup.yml` pin point at v0.35.0.

Total: 3 PRs, $0.00 (2 written by hand, 1 made by `autoloop upgrade`)

## v0.34.0

AutoLoop can work through a list by itself. The new `autoloop run` builds one ready issue after another, waits for your merges in between, and ends when nothing is left. `autoloop status` now starts with what waits for you. Triage asks about gaps in an issue before it is built, and a new, optional review tries to break risky changes instead of only reading them. The review, two builds at a time and the merge levels are off by default.

### Implement
- feat: `autoloop run` builds until nothing is left and waits for merges in between; `autoloop run --stop` or one Ctrl-C lets the current build finish (#769, PR #795, PR #797) (written by hand)
- feat: `--max-parallel 2` builds two independent issues at a time (#567, PR #801) (written by hand)
- fix: `implement` reads up to 1000 `ready` and 1000 `blocked` issues, instead of the newest 100 and 50 (#769, PR #797)

### Review and merge
- feat: `review.depth = "attack"` or `autoloop review-pr N --depth attack`: a second reviewer writes tests and tries to break a risky change; off by default (#760, PR #796) (written by hand)
- feat: the Review Queue and `status` say which pull requests could be merged without you, and why; it merges nothing (#773, PR #802) (written by hand)
- fix: auto-merge no longer merges when a CI job was cancelled (#770, PR #798)
- fix: the test guard also checks automatic fix rounds, and flags new pytest options that skip tests (#722, PR #800) (written by hand)

### Triage and status
- feat: `autoloop status` shows first what needs a person, then what is running and what comes next; `--json` prints the same (#770, PR #798) (written by hand)
- feat: triage posts the open questions of an issue and adds the label `question`; the issue stays `ready` (#771, PR #794) (written by hand)

### CI
- chore: AutoLoop's own cleanup workflow uses v0.33.0 (PR #792) (made by `autoloop upgrade`)

### Docs
- docs: `autoloop --help` and `docs/commands.md` show the everyday commands first (#772, PR #799) (written by hand)
- fix: the systemd timer examples load; systemd refused comments at the end of a line (#769, PR #797)
- docs: install examples and the `templates/autoloop-cleanup.yml` pin point at v0.34.0.

Total: 10 PRs, $0.00 (9 written by hand, 1 made by `autoloop upgrade`)

## v0.33.0

Builds cope better with trouble that isn't their fault. If you stop a build, its issue goes back to `ready`, and nothing keeps running. A flaky test no longer throws away a finished build. In public repos, labels and parent issues are cleaned up after a merge again, which v0.31.0 had broken. New: the mutation check can run the changed tests first, which saves time, and each build shows where its time went.

### Implement
- fix: Ctrl-C, SIGTERM and SIGHUP during a build end the agent and the tests, put the issue back to `ready`, remove the lock and say where the unfinished work is; a timeout of the agent also ends what it started (#768, PR #789) (written by hand)
- feat: if the tests fail on the unmutated code, they run once more; if they pass then, the build goes on, and the pull request names the tests that are probably flaky (#758, PR #787) (written by hand)
- feat: each build shows the time of its phases, in the log, in the pull request and in `run_history.jsonl` (#758, PR #787)
- feat: `mutation.targeted_cmd` runs the changed tests first for each mutant; only the full command decides that a mutant survived (#759, PR #790) (written by hand)
- fix: if the unmutated tests stop the mutation check, the comment on the issue starts with the reason, and explains a memory stop (#758, PR #787)

### Triage and pull requests
- fix: `triage`, `fix-pr` and `review-pr` also end their agent on Ctrl-C, SIGTERM and SIGHUP (#768, PR #789)

### CI
- fix: the cleanup jobs run on `pull_request` again, so that they start in public repos; `autoloop upgrade` repairs workflows from v0.31.0 and v0.32.0 (#786, PR #788) (written by hand)
- chore: AutoLoop's own cleanup workflow uses v0.32.0 (PR #784) (made by `autoloop upgrade`)

### Docs
- docs: interrupted builds, flaky tests, the changed tests first, and what to clean up after a merge from a fork
- docs: install examples and the `templates/autoloop-cleanup.yml` pin point at v0.33.0.

Total: 5 PRs, $0.00 (4 written by hand, 1 made by `autoloop upgrade`)

## v0.32.0

Your own files stay out of AutoLoop's way. Builds now run in a separate folder by default, so an agent can't put a private file that was lying in your checkout into a pull request. `review-pr` and `fix-pr` refuse pull requests from outside, because they would run a stranger's code on your machine. And if Claude or GitHub can't be reached, a run stops and says why, instead of marking one issue after another as `needs-human`.

### Implement
- fix: build in a separate folder by default; with `isolation = "off"`, nothing is pushed if the build's commits contain a file that git didn't track before; commits that exist only on your local default branch are never pushed (#757, PR #781) (written by hand)
- fix: stop the run with a reason and exit code 1 when a call of Claude or GitHub fails, put the issue back to `ready` and keep its work; tests that exceed `test_timeout` count as a failed attempt; a pull request that GitHub opened but reported as failed is left alone (#767, PR #782) (written by hand)

### Pull requests
- fix: `review-pr` and `fix-pr` refuse pull requests that don't come from a branch of the configured repo (PR #774) (written by hand)
- fix: `review-pr` stops if GitHub doesn't give it the diff; before, Claude could approve an empty one (#767, PR #782)

### Reports
- fix: `eval --publish` and `jev-report` publish only the report's own files, never what you have staged; report pull requests are made in a temporary folder, without your local commit hooks (#756, PR #778) (written by hand)

### CI
- chore: AutoLoop's own tests run side by side, which takes less than half the time; files of passed tests are deleted, and a forked test that hangs ends itself (PR #777, PR #779, PR #780) (written by hand)
- chore: issues with the label `reserved` are left out of triage in AutoLoop's own repo (PR #776) (written by hand)
- chore: AutoLoop's own cleanup workflow uses v0.31.0 (PR #775) (made by `autoloop upgrade`)

### Docs
- docs: builds in your own checkout, pull requests from outside, and what happens if Claude or GitHub can't be reached
- docs: install examples and the `templates/autoloop-cleanup.yml` pin point at v0.32.0.

Total: 9 PRs, $0.00 (8 written by hand, 1 made by `autoloop upgrade`)

## v0.31.0

AutoLoop no longer deletes, publishes or overwrites work that isn't its own. Before it removes or resets a folder, it looks for work that exists nowhere else, and keeps it. `fix-pr` pushes only what the run changed, and never over somebody's newer commits. New: before the first build, AutoLoop runs the tests on the default branch and warns if they already fail there. Labels and parent issues are now cleaned up after a pull request from a fork is merged, too. Thanks to another team's testing.

### Implement
- feat: with `mutation.threshold` above 0, run the tests once on the latest default branch before the first build, and warn if they fail; a pass is remembered until the branch, the command or the limits change (#734, PR #752) ($4.25), (#762, PR #763) (written by hand)
- fix: never delete unsaved work when a build starts or ends, in `prune`, or after an auto-merge: uncommitted and untracked files, repos and submodules inside, hidden edits, commits on no branch, and a merge or rebase in progress are kept; without worktree isolation, your edits go to the stash (#748, PR #751) (written by hand)
- fix: notice an edit that was staged and then undone only in the file; it could end up in the pull request, or be lost (#764, PR #765) (written by hand)

### fix-pr
- fix: push only what the run changed; files that git didn't track before, such as `.env`, never go in, and stay in the folder (#749, PR #750) (written by hand)
- fix: start from the newest commit, and never overwrite commits that somebody pushed during the run; the fix then stays on a local branch, and a comment says so (#755, PR #761) (written by hand)

### After a merge
- fix: clean up labels and parent issues after a pull request from a fork is merged; `autoloop upgrade` updates the workflow (#730, PR #753) ($4.25)

### Config
- fix: don't warn about `model` in `[jev]`; the setting always worked (#731, PR #754) ($0.65)

### CI
- chore: AutoLoop's own cleanup workflow uses v0.30.2 (#746) (made by `autoloop upgrade`)

### Docs
- docs: what autoloop never deletes, what `fix-pr` pushes and when it stops, and the check of the default branch
- docs: install examples and the `templates/autoloop-cleanup.yml` pin point at v0.31.0.

Total: 9 PRs, $9.15 (3 built by AutoLoop, 5 written by hand, 1 made by `autoloop upgrade`)

## v0.30.2

Local work and private details are safer. `autoloop prune` could delete a commit that existed only on your machine; now it keeps every commit that isn't in the merged pull request. Everything AutoLoop posts on GitHub is cleaned first, and the edits that a failed build hadn't committed are saved too. Thanks to another team's report.

### Prune
- fix: keep a branch, and its worktree, whose last commit is neither in a merged pull request nor on the default branch; the same rule applies after an auto-merge, where a worktree with uncommitted changes to tracked files stays too, and `review-pr` renames such a branch instead of deleting it (#739, PR #742) (written by hand)

### Privacy
- fix: clean every text that AutoLoop posts, not only test output: review findings, designs, denied commands, triage reasons and more; hide well-known tokens, logins in URLs and the user name in pytest's temporary folder, and recognize more names of secret variables; a test fails when a new `gh` call posts text that isn't cleaned (#740, PR #743) (written by hand)

### Implement
- fix: save the uncommitted edits of a failed or crashed build in an extra local commit, say so on the issue, and suggest a folder name that is free; edits that can't be committed stay in their folder, and the comment names it (#741, PR #744) (written by hand)

### CI
- chore: AutoLoop's own cleanup workflow uses v0.30.1 (#738) (made by `autoloop upgrade`)

### Docs
- docs: say what AutoLoop cleans before it posts, what it can't recognize, and what happens to uncommitted edits (PR #743, PR #744)
- docs: install examples and the `templates/autoloop-cleanup.yml` pin point at v0.30.2.

Total: 4 PRs, $0.00 (3 written by hand, 1 made by `autoloop upgrade`)

## v0.30.1

A failed build no longer loses its code. Until now, AutoLoop deleted the branch of every failed build, also when the agent had already committed its work. Now the branch stays, and a comment on the issue says where it is. When the tests fail before the mutation check, the log and the comment show what they printed. Thanks to another team's report.

### Implement
- fix: keep the local branch of a failed build that has commits, name it and its last commit on the issue, and rename it when the issue is built again; `autoloop prune` deletes it once the issue is closed and the newest commit is more than 30 days old (#733, PR #736) (written by hand)

### Mutation check
- fix: when the unmutated tests fail, time out or run out of memory, show the end of their output, and for a failure also how that run differs from the normal one and the command to repeat it (#732, PR #735) (written by hand)

### Privacy
- fix: test output in issue comments no longer shows the values of environment variables that look like secrets, or the work and home folders; backticks in it can't end the code block (#732, PR #735)

### CI
- chore: AutoLoop's own cleanup workflow uses v0.30.0 (#729) (made by `autoloop upgrade`)

### Docs
- docs: say where the code of a failed build is, and why tests can pass normally but fail before the mutation check (PR #735, PR #736)
- docs: install examples and the `templates/autoloop-cleanup.yml` pin point at v0.30.1.

Total: 3 PRs, $0.00 (2 written by hand, 1 made by `autoloop upgrade`)

## v0.30.0

Easier to start with. The README is now one page that leads from installing AutoLoop to merging a first pull request, and the details moved to short pages in `docs/`. Builds get 30 minutes instead of 15, because issues are split less since v0.28.0. A missing `autoloop.toml` or `repo` now gives a message that says what to do, and pull requests are no longer assigned to AutoLoop's maintainer when nobody is set.

### Config
- fix: refuse a config whose `repo` is missing, empty or not `owner/name`; it used to fall back to the maintainers' own repository; `autoloop doctor` shows it as a failed check, and the example paths in the prompts are neutral (#725, PR #726) ($4.67)
- fix: a folder without `autoloop.toml` gives one message instead of a traceback (#727) (written by hand)
- fix: `pr_reviewer` has no default, and pull requests have no assignee when it isn't set (#724) (written by hand)
- fix: the default `impl_timeout` is 1800 seconds instead of 900; `autoloop upgrade` lists a lower value under `Left alone` (#720) (written by hand)

### CI
- chore: AutoLoop's own repo takes the changes from `autoloop upgrade`: agents can't use `gh`, and the cleanup workflow uses v0.29.0 (#721) (made by `autoloop upgrade`)

### Docs
- docs: one-page README for new users and 14 pages in `docs/`; a test checks the links and that every setting, command and flag is documented; the Node.js and Claude account requirements are corrected (#723) (written by hand)
- docs: install examples and the `templates/autoloop-cleanup.yml` pin point at v0.30.0.

Total: 6 PRs, $4.67 (1 built by AutoLoop, 4 written by hand, 1 made by `autoloop upgrade`)

## v0.29.0

`autoloop setup` adds AutoLoop to a repo with one command. It reads the default branch, finds the repo, the test and lint commands and the test files, and asks only about what it can't work out. It shows what agents will be allowed to do before it asks, and after a yes it opens one pull request. Your checkout and the default branch stay as they are.

### Setup
- feat: add `autoloop setup`, with `--dry-run`, `--yes` for scripts and a flag for each value it detects; it keeps existing labels and settings, pins the cleanup workflow to the installed version, and ends with `autoloop doctor`'s checks (#672, PR #716) (written by hand, $2.05 review)
- fix: `autoloop init --dry-run` no longer writes files, and quotes in `--verify-cmd` or `--test-pattern` give a valid `autoloop.toml` (#672, PR #716)
- fix: `&&`, `||` and `;` inside quotes no longer split a command into broken permission rules, and a `.gitignore` with CRLF line endings keeps them (PR #716)

### Reports
- chore: update the eval report (#717) and the Jev report (#718)

### Docs
- docs: the README quick start uses `autoloop setup`, and says when to use `autoloop init` instead.
- docs: README install examples and the `templates/autoloop-cleanup.yml` pin point at v0.29.0.

Total: 1 PR, $2.05 (written by hand; the cost is its review), plus 2 automatic report updates

## v0.28.0

Fewer needless splits, and test checks that are faster and more honest. Triage now sizes an issue by its source lines and keeps issues whole that fit in one pull request. `mutation.workers` tests several mutants at once, each worker in its own copy of the repo. A mutant whose tests time out no longer counts as caught. The test guard compares the tests themselves instead of diff lines, and says on the pull request what it found and why.

### Triage
- fix: size issues by source lines, not tests or docs; the default `max_story_points` is 5 instead of 3; a sub-issue of up to 5 points is accepted at any depth; the prompt says when an issue is already part of a split; `autoloop upgrade` lists an old value under `Left alone` (#702) (written by hand, $0.41 review)

### Changed-lines mutation
- fix: timed-out mutants are listed separately and count neither as killed nor as survived; the tests run on the unmutated code first; a result with too many timeouts is not scored and fails a set threshold (#709) ($2.98)
- feat: test several mutants at once with `mutation.workers` (default 1); the memory limit covers all workers together, and one worker is used, with the reason, when the tests can't safely run side by side (#706, #707, #708, PRs #713 and #714) ($1.43, $1.77 and $4.11)

### Test guard
- fix: compare the tests at the merge base and on the branch with `ast`; allow renames and setup changes that keep every check; flag weakened checks, skips, patched functions and changes outside tests; comment on the pull request with the reasons (#681, #696, #697, #698, #699, PR #711) (written by hand, $3.11 review)

### CI
- chore: AutoLoop's own repo allows its test suite 600 seconds instead of 300 (#714) (written by hand)

### Docs
- docs: README sections on choosing `mutation.timeout` and `mutation.workers`, and on what the test guard flags.
- docs: README install examples and the `templates/autoloop-cleanup.yml` pin point at v0.28.0.

Total: 4 PRs, $13.81 (2 built by AutoLoop, 2 written by hand)

## v0.27.0

`autoloop upgrade` brings a repo that already uses AutoLoop in line with the installed version. Until now each release listed steps to do by hand, because `init` never rewrites an existing file. The new command finds what is missing, shows it, and after a yes opens one pull request with the changes. New permissions for agents are always shown first. It never edits the default branch or your checkout, only adds what is missing, and leaves your own choices alone.

### Upgrade
- feat: preview what a repo needs, read from the default branch on GitHub, starting with the `git rm` permission; `--dry-run` only shows it (#682) ($1.98)
- feat: apply the changes in a temporary worktree and open one pull request after a yes or with `--yes`; a second run finds nothing to do or prints the open pull request (#683, on the helper from #676) ($2.35 and $1.87)
- feat: add the `permissions.deny` rules that `init` writes, except one that would block something you allowed or want to be asked about (#685) ($1.39)
- feat: `[upgrade] skip` turns steps off for a repo, and `Left alone` lists models that differ from the defaults (#684, PR #688) ($1.49)
- feat: create the `external` label and add it to `triage_labels`; skip the `review-queue` job on pull requests from forks; raise old version pins in the cleanup workflow; print a missing `review-queue` job to paste (#690, #691, #692, #693, #694, PR #700) (written by hand, $1.31 review)

### Docs
- docs: README describes `autoloop upgrade` and its steps. The upgrade note is now: install, then run `autoloop upgrade` in each repo.
- docs: README install examples and the `templates/autoloop-cleanup.yml` pin point at v0.27.0.

### CI
- chore: AutoLoop's own repo allows its test suite 300 seconds instead of 120 (#701) (written by hand)

Total: 6 PRs, $10.39 (4 built by AutoLoop, 2 written by hand)

## v0.26.0

AutoLoop stays out of the way of other people's work, and two bugs that could waste a run or take down a machine are fixed. This release includes the first contribution from outside the project. `implement` no longer builds an issue that someone else's open pull request already closes, and the new `external` label keeps an issue out of triage and batch runs. Dependency, file and spec lines inside sample code are no longer read as real ones. A mutant that turns a loop endless is now stopped at a memory limit before it can use up the machine's memory. `fix-pr` resolves every conflicting commit in a rebase instead of only the first.

### Implement
- fix: skip an issue that someone else's open pull request already closes, or when GitHub can't say; `implement --issue N` stops unless `--ignore-open-prs` is given; batch runs also skip issues labelled `external`, and `init` creates the label (#653) ($2.53)
- feat: `run_shell()` can limit the combined memory of a command's process group (#661) ($1.19)
- fix: each mutant's test run has a memory limit, `mutation.memory_limit` (default 4096 MB); a mutant over it is stopped, counts as killed and is named in the output (#662) ($1.87)
- fix: the memory limit keeps working when `ps` is slow; a reading that takes up to 10 seconds is waited for, never past the command's own timeout (#674) (written by hand)
- test: the endless-loop memory test reaches its limit on Python 3.15 too (#670) (written by hand)

### Fix-pr
- fix: resolve each conflicting commit in a rebase, up to 10; refuse a resolution that leaves conflict markers or changes other files, put the branch back, and name the commit in the PR comment (#659) ($2.36)

### Triage
- fix: ignore `Depends on:`, `**Files:**` and `Spec:` lines inside code blocks, and `Depends on:` in inline code (#645, PR #647) ($0.00, external contribution)
- fix: the same for code blocks inside lists and a sample `## Dependencies` section (#645, PR #652) (written by hand)

### CI
- fix: the `review-queue` job skips pull requests from forks, whose read-only token made it fail (#654) ($0.75)
- ci: AutoLoop's own macOS tests run on release pull requests and by hand, not on every pull request (#664) (written by hand)
- chore: AutoLoop's own repo allows `git rm` for its agents (#646) and skips `external` issues in triage (#653) (written by hand)
- chore: AutoLoop's own repo raises `spec_truncation` to 10,000, so long issue bodies aren't cut off (#673) (written by hand)

### Docs
- docs: add `CONTRIBUTING.md` and welcome outside contributions (#651), and explain the `external` label (#660) (written by hand)
- docs: explain the `macos-check` label (#665) ($0.47)
- docs: README install examples and the `templates/autoloop-cleanup.yml` pin point at v0.26.0. The upgrade note covers the `external` label, the fork condition, the open pull request check and the memory limit.

Total: 15 PRs, $9.17 (6 built by AutoLoop, 8 written by hand, 1 external contribution)

## v0.25.0

Fixes for five problems found while running AutoLoop on another repo, and a new default model. With `auto_merge` on, a PR now merges only if its last review passed, nobody asked for a person, and its head is still the reviewed commit; before, a PR that failed every review could be merged. `max_pr_review_rounds` counts fixes, so 1 allows one fix instead of none. Fenced model replies are parsed without editing their text, so names like `settings.json` survive and a reply with an inner code fence no longer gets a good issue rejected. Sub-issues keep the parent's `Spec:` lines and handling labels. PR descriptions show denied commands in one short line each, without file contents. The default `impl_model` is `claude-opus-5-6`.

### Auto-merge and Review
- fix: auto-merge needs a passing review and no blocking label, reads labels just before merging, and pins the merge to the reviewed commit; new `auto_merge_block_labels` setting; new decisions `skipped-review` and `skipped-label` (#633) ($3.17)
- fix: `max_pr_review_rounds` counts fixes, with a closing review after the last one; values below 1 are refused (#636) ($1.87)

### Triage
- fix: one shared parser reads the JSON in model replies and never edits it, in triage and `create-issue` (#634) ($1.60)
- fix: sub-issues keep the parent's `Spec:` lines and its labels, except triage-state and priority labels (#635) ($1.28)

### Implement
- fix: denied commands in PR descriptions and run output are cut to one line, without heredoc contents (#632) ($0.80)
- chore: default `impl_model` to `claude-opus-5-6` ($0.00)

### CI
- fix: AutoLoop's own CI runs once per PR update and once per merge queue entry, instead of twice each (#642) ($0.54)
- chore: AutoLoop builds its own repo with Opus 5.6 (#631) ($0.00)

### Docs
- docs: README install examples and the `templates/autoloop-cleanup.yml` pin point at v0.25.0. The upgrade note covers the new default model, the round count and the auto-merge conditions.

Total: 6 PRs built by AutoLoop, $9.26

## v0.24.0

Fixes and features from running AutoLoop on a second repo. AutoLoop no longer assumes the default branch is `main`: a new `default_branch` setting, auto-detected from `origin/HEAD` when unset, is used for worktrees, branches, diffs, PR bases, fix-pr, prune, doctor, eval and the Jev report, and a regression test fails on any new hard-coded `main` in a git or gh command. The auto-fix loop now gives fix-pr the review's findings, so a PR whose checks are green but whose review failed gets a real fix round, and the loop stops early when a round adds no commit. A batch implement run tries each issue at most once, so a failing issue can no longer be picked again until the run times out. Implement agents can delete files with `git rm`. Triage and implement work in a repo without a `CLAUDE.md`, triage sees every tracked file, and the in-build review honours `review_model` and `diff_truncation`.

### Default Branch
- feat: `default_branch` config field and resolution helpers (#603) ($0.87)
- feat: settings lookup and mutation diffs use the resolved default branch (#604) ($1.12)
- feat: the implement pipeline uses it for worktrees, branches, diffs and the PR base (#605) ($2.59)
- feat: fix-pr and prune use it (#606) ($1.50)
- feat: doctor, eval and jev-report use it, and doctor reports which branch it resolved (#607) ($2.87)
- test: scan `src/autoloop` for hard-coded `main` in git and gh commands (#608) ($0.70)

### Review and Auto-fix
- feat: `parse_review_response()` accepts fenced, code-then-JSON and prose-then-JSON replies; review-pr failure comments carry a fixed marker; `review-pr --json` prints the findings (#609) ($1.61)
- feat: `fix-pr --findings-file` passes review findings to Claude, even when checks are green (#610) ($1.34)
- feat: the auto-fix loop passes each round's findings to fix-pr and stops when a round adds no commit (#611) ($1.06)
- fix: the in-build review uses `review_model` and `diff_truncation` (#598) ($0.77)

### Implement
- fix: a batch run tries each ready issue once, counts failures toward `--max-issues`, and skips issues labelled `needs-human` or `needs-design` (#597) (written by hand)
- fix: agents can delete files with `git rm`; `init` allows `Bash(git rm *)` and `doctor` warns when it is missing (#602) ($1.06)
- fix: triage and implement run when the repo has no `CLAUDE.md` (#599) ($1.54)

### Triage
- fix: the project tree lists tracked files from `git ls-files` instead of only `.py` files under `src/` and `tests/`; new `tree_paths` setting narrows it (#601) ($1.10)

### Docs
- docs: README install examples and the `templates/autoloop-cleanup.yml` pin point at v0.24.0. The upgrade note covers the `git rm` permission and the behaviour changes.

Total: 14 PRs, $18.13 (13 built by AutoLoop; #597 written by hand)

## v0.23.1

Two fixes. A test command that times out no longer leaves its test process running: the mutation runner and the `verify_cmd` runs in implement and fix-pr now start the command in its own process group and kill the whole group on timeout or interrupt. Before, only the shell was killed, so a mutant that made a loop endless could leave pytest running with no limit on time or memory. `review-pr` now gives the reviewer the linked issue, labelled as the issue, with the PR description in its own section. If the issue can't be loaded, the prompt and the PR comment say the acceptance criteria were not checked. A passing review's comment includes the reviewer's summary.

### Implement
- fix: kill the whole process group when a test command times out, in the mutation runner and the `verify_cmd` runs of implement and fix-pr (#590) ($2.22)

### Review
- fix: `review-pr` gives the reviewer the linked issue instead of the PR description, and the passing comment includes the reviewer's summary (#591) ($1.15)

### Docs
- docs: README install examples and the `templates/autoloop-cleanup.yml` pin point at v0.23.1.

Total: 2 PRs, $3.37

## v0.23.0

Two opt-in features from running AutoLoop on a consumer repo. The changed-lines mutation stage mutates only the lines a PR changed and reruns the tests, so it catches tests that call new code without checking what it does. It reports surviving mutants in the review comment, and with a non-zero `mutation.threshold` it fails the gate and asks the auto-fix round for a test that kills each survivor. Spec sections let an issue reference part of a committed spec with a `Spec: <path>#<section>` line, and triage and implement add that section to their prompts. Triage and `preflight` also flag issue bodies that implement would cut off at `spec_truncation`. Implement now compares branches with their merge base on `origin/main` instead of the local `main`. The dependency check works again on older `gh` releases.

### Mutation
- feat: `mutation.*` config fields: `mode`, `test_cmd`, `max_mutants`, `timeout`, `threshold` (#570) ($0.58)
- feat: changed-line AST mutator; non-Python and unparsable files are skipped and listed (#571) ($1.33)
- feat: per-mutant test runner with a fresh bytecode cache, a mutant cap and a percent kill-rate threshold (#572) ($1.29)
- feat: run the changed-lines stage after the revert check, report survivors in the review comment, and feed them to auto-fix when the threshold fails (#573) ($2.39)

### Spec Sections
- feat: `context_paths` and `context_truncation` config, and a `path#section` resolver (#576) ($1.04)
- feat: implement adds referenced spec sections to its prompt (#577) ($0.95)
- feat: triage adds referenced spec sections to its prompt and warns about issue bodies over `spec_truncation`; `preflight` lists ready issues over the limit (#578) ($1.29)

### Implement
- fix: compare branches with their merge base on `origin/main`, not the local `main`, in verify, review, the protected-paths, test-integrity and mutation checks (#585) ($1.69)
- fix: check dependency state through the REST API so `gh` 2.46 works (#564) ($0.56)

### Docs
- docs: README install examples and the `templates/autoloop-cleanup.yml` pin point at v0.23.0. The upgrade note covers the opt-in settings and the merge-base change.

Total: 9 PRs, $11.12

## v0.22.0

`[eval] module_prefixes` now takes effect, so repos without a `src/<app>/` layout get per-module eval stats. The settings that `init` writes deny the agent `git push`, `gh` and `git reset`, and AutoLoop checks the real diff against `protected_paths` after implement. Triage asks the triage model to confirm each duplicate candidate before it flags an issue as a duplicate. JEV.md counts one auto-merge sample per change instead of two. `jev-report` prints to stdout and leaves the working tree untouched unless you pass `--publish`.

### Init
- fix: `init` refuses to run outside a checkout of `--repo` (#520) ($1.02)
- fix: deny `git push`, `gh` and `git reset` in the settings `init` writes, and list missing deny entries in an existing file (#515) ($0.57)
- fix: warn when `init` can't infer `test_pattern`, and add `--test-pattern` (#516) ($1.12)

### Implement
- fix: check the real diff against `protected_paths` after implement (#519) ($0.86)
- fix: only count a dependency as done when it was closed as completed (#531) ($1.48)

### Triage
- fix: confirm duplicate candidates with the triage model (#545) ($0.83)

### Plan
- fix: a spec task ends at any `##` heading, and `plan --from-spec` notes the text it drops (#521) ($0.72)
- feat: honor a per-task `**Type:**` in `plan --from-spec`, and add `chore` and `docs` (#517) ($0.78)

### Eval Dashboard
- feat: `[eval] module_prefixes` config for repos without a `src/<app>/` layout (#518) ($1.37)

### Jev Report
- fix: count one auto-merge sample per change in JEV.md (#558) ($1.43)
- fix: `jev-report` prints to stdout unless `--publish` is given; `--output PATH` writes a file (#559) ($0.90)

### Docs
- docs: README install examples and the `templates/autoloop-cleanup.yml` pin point at v0.22.0. Upgrade notes cover the new `init` deny entries and `[eval] module_prefixes`.

Total: 11 PRs, $11.08

## v0.21.0

The Review Queue issue is now one list that AutoLoop keeps current, replacing the summary comment it used to post after batch runs only. Its body is rebuilt from live PR state. **Open** shows every open PR as next, ready, needs update (conflict or failing CI), blocked (an unmerged `Depends on:`) or draft, with notes on PRs that change the same files. **Done** shows the 10 most recently closed PRs. It's rebuilt after every implement run, including `--issue N`, by a new `review-queue` job in the cleanup workflow whenever a PR changes, and on demand with `autoloop review-queue`. Triage now always skips the Review Queue issue. Jev bands can be set per decision point and probability, and JEV.md uses them. It also adds a second auto-merge calibration yardstick from final outcomes and 7-day human edits.

### Review Queue
- fix: triage always skips the `review-queue` issue, and `review-queue` is in the default `triage_labels` (#522) ($0.69)
- feat: build the Open table from live PR state, with states, priority ordering and the next marker (#529) ($1.23)
- feat: file-overlap notes, and a Done table of the 10 most recently closed PRs, read from GitHub on every refresh (#530) ($0.88)
- refactor: refresh the review queue after batch and `--issue` runs, and remove the old batch summary comment (#528) ($1.89)
- feat: `autoloop review-queue` command, and a `review-queue` job in the cleanup workflow that `init` writes (#526) ($1.36)

### Triage
- fix: decomposition carries the parent's bare `Depends on: #N` lines into its sub-issues (#499) ($0.68)

### Jev
- feat: per-point, per-probability Jev band config and lookup (#493) ($1.38)
- feat: store the applied band in shadow records, and show differing bands in JEV.md (#494) ($2.82)
- fix: `backfill_jev.py` triage mode uses the data-dir log and the current repo, and skips issues it already backfilled (#506) ($1.04)

### Jev Report
- feat: auto-merge calibration against final outcome and the 7-day human-edit signal (#496) ($2.33)
- fix: JEV.md action zones and Band line use per-probability bands (#505) ($1.50)
- feat: `jev-report --pr` closes older open report PRs as superseded (#513) ($0.90)

### Docs
- docs: README install examples point at v0.21.0. A new "The Review Queue issue" section explains states, ordering, notes, Done and when the body is rebuilt. Upgrade notes cover adding the `review-queue` job to an existing cleanup workflow.

Total: 12 PRs, $16.70

## v0.20.0

Jev auto-merge shadow decisions are logged again. From 2026-10-03 on, decisions made in an implement worktree were written to a repo-local file and lost. They now go to the main data dir, and a new backfill mode rebuilds the missing records from GitHub. JEV.md puts its charts first and shows `n` on every rate. It uses the configured Jev band for its action zones, and a new Calibration section gives per-bin agreement, suggested band edges and an "always pick the usual verdict" baseline. EVAL.md also puts its charts first.

### Jev
- fix: log auto-merge shadow decisions to the main data dir, not the worktree (#480) ($1.67)
- feat: `backfill_jev.py --point auto-merge --dry-run` lists PRs with no recorded decision and why others are skipped (#483) ($1.45)
- feat: `backfill_jev.py --point auto-merge` calls Jev in shadow mode and appends tagged, idempotent backfill records (#484) ($1.29)

### Jev Report
- feat: JEV.md charts near the top, `n` on every rate, live and backfill kept apart, and no publish when nothing changed (#482) ($2.03)
- fix: compute JEV.md action zones from the configured Jev band, with one set of band defaults (#490) ($1.20)
- feat: Calibration section with per-bin agreement, suggested band edges and a baseline per decision point (#495) ($2.02)

### Eval Dashboard
- feat: show eval charts near the top of EVAL.md (#477) ($1.18)

### Docs
- docs: README install examples point at v0.20.0. The Jev section documents the log location, calibration, baseline and the auto-merge backfill, and `jev-report` is in the commands table

Total: 7 PRs, $10.84

## v0.19.0

Implement now respects every issue on a `Depends on:` line. Before, only the first number was read, so an issue could be built before its other dependencies were done. Human-edit detection uses a 7-day window and counts code files only. Avg cost/run stays implementation-only now that rows also log review cost. Every run_history row records the model that ran it.

### Implement
- fix: parse every #N in `Depends on:` lists; a failed `gh` lookup now counts as blocked (#470) ($0.71)
- feat: record the model on every run_history row (#462) ($1.53)

### Eval Dashboard
- fix: count human edits only within `eval.fixup_window_days` and in code files; a window change marks a baseline break (#455) ($2.07)
- fix: keep avg cost/run implementation-only (`impl_cost_usd`) and report review cost separately (#465) ($0.99)
- fix: render weekly EVAL.md charts horizontally so the labels don't overlap (#463) ($0.41)
- fix: don't plot lifetime stats as a weekly point across the eval baseline break (#472) ($0.97)

### Docs
- docs: README install examples point at v0.19.0, and the README now documents the `Depends on:` format

Total: 6 PRs, $6.68

## v0.18.0

Eval metrics are now defined and bounded. EVAL.md has a Definitions section and a "data as of" stamp with a 48 h stale flag. Period rates are capped at 100%, so any row that would exceed it shows as invalid instead of printing a number like 333%. The new `eval.fixup_window_days` and `eval.fixup_ignore` settings are loaded and documented, but human-edit detection doesn't use them until #455 lands.

### Eval Dashboard
- fix: define eval metrics, bound period rates, stamp data freshness (#452) ($2.95)
- fix: reuse or replace an existing `chore/eval-<date>` branch in `--publish --pr` (#446) ($1.49)
- feat: add `eval.fixup_window_days` and `eval.fixup_ignore` config (#454) ($0.34)

### Implement
- fix: log in-implement review cost and split implementation vs. review cost in the PR comment (#451) ($0.96)

### Triage
- fix: cap shared-file merges at 5 points in `validate_decomposition` (#453) ($0.53)

### Status
- fix: read the next timer run via `systemctl show`, not `list-timers` (#448) ($0.68)

### Docs
- docs: README install examples point at the current tag; prerequisites name Claude Code CLI v2.1.310+ (needed for the `claude-opus-5-5` default) and `--settings` support; upgrading notes the `mcp` extra

Total: 6 PRs, $6.95

## v0.17.0

Run history fix: implement and review runs had been logging to the legacy `<repo>/autoloop/run_history.jsonl` since the data-dir move, so eval, auto-merge gates and `status` missed them. They now log to `~/.autoloop/<hash>/run_history.jsonl`. Rows already in the legacy file are not migrated automatically.

### Run History
- fix: implement and review runs log to the data dir; test suite guarded against writes into the repo tree (#438) ($2.92)
- fix: `status` reads the data-dir run history (#439) ($1.01)

### Eval Dashboard
- fix: give EVAL.md metrics explicit populations and n (#418) ($1.63)
- fix: per-module stats only over PRs with implement runs; add `eval --publish --force` (#432) ($1.64)
- fix: keep unpublished eval snapshots out of the repo (#402) ($1.58)
- chore: update eval report (2026-10-26) ($0.00)

### Prune
- feat: add prune module and `autoloop prune` command (#423) ($1.28)
- feat: prune at the start of implement, and clean up the worktree after auto-merge (#424) ($1.12)
- feat: `autoloop prune --dry-run` with a would-remove summary (#434) ($0.55)

### Doctor
- feat: doctor checks that run_claude gets merged settings (origin/main settings, `--settings` support, `--live` probe) (#412) ($1.42)

### MCP Server
- fix: reap MCP-spawned runs and log their output under the data dir (#437) ($0.97)
- fix: parse the last JSON line in MCP review_pr output (#407) ($0.52)

### Triage
- fix: require 2 shared keywords for file-overlap duplicates and ignore generic words (#433) ($0.58)

### Implement
- fix: gitignore .autoloop.lock and harden acquire_lock (#403) ($0.90)
- fix: pass RepoContext to load_run_history in try_auto_merge (#406) ($0.89)

Total: 15 PRs, $17.01

## v0.16.1

### Tests
- fix: isolate the test suite from the real ~/.autoloop data dir (autouse HOME fixture + write guard), so tests no longer leak fixture rows or stray data dirs into production history (#401) ($0.98)

Total: 1 PR, $0.98

## v0.16.0

### Worktree Isolation
- fix: implement now runs in a per-branch worktree when `implement.isolation = "worktree"`, so the main checkout stays on `main` with its uncommitted work untouched; doctor checks the resolved path (#414) ($1.56)

Total: 1 PR, $1.56

## v0.15.0

Requires Claude Code with Opus 5.5 support (tested on 2.1.310).

### Claude Runner
- fix: run claude -p with the repo's merged settings via --settings, so allow/deny rules apply in untrusted worktrees (#408) ($1.11)

### Eval Dashboard
- fix: eval counts triage runs as implementations, skewing success and cost metrics (#400) ($1.99)

### Config
- chore: default impl_model to claude-opus-5-5 ($0.00)
- chore: gitignore .autoloop.lock and commit missing eval snapshots ($0.00)

Total: 4 PRs, $3.10

## v0.14.0

### Jev Report
- fix: JEV.md verdict line, legend, min-n guard, and per-zone agreement (#391) ($2.12)
- fix: escape angle brackets in JEV.md chart bucket labels ($0.00)
- fix: JEV.md charts answer "can we trust Jev to act?" (#386) ($2.28)

### Eval Dashboard
- fix: EVAL.md first-attempt charts don't separate no-data from 0% (#392) ($2.70)

### Docs
- docs: link JEV.md from README next to EVAL.md ($0.00)

Total: 5 PRs, $7.10

## v0.13.0

### Jev Report
- feat: jev-report CLI subcommand with --publish --pr flags (#380) ($1.58)
- feat: jev-report core — parse jev_decisions.jsonl, compute triage and auto-merge calibration stats, render JEV.md with Mermaid charts (#379) ($2.57)

### Bug Fixes
- fix: clamp period cost to zero when avg cost drops between snapshots (#377) ($0.35)

Total: 3 PRs, $4.50

## v0.12.1

### Eval Dashboard
- fix: resample eval charts to ISO weekly intervals with per-period values (#374)
- fix: shorten eval chart x-axis dates to M/D format (#371)

## v0.12.0

### Review Pipeline
- feat: wire review_queue into implement — batch PR summary posted after each run (#352)
- fix: post review comment on PR when initial review passes (#367)
- fix: fetch review findings from PR comments for exhaustion message (#359)
- chore: add review-queue to triage_labels exclusion list (#366)

## v0.11.0

### Review Queue & Issue Comments
- feat: include issue comments in triage and implement context (#348)
- feat: autoloop init creates and pins review-queue issue (#350)
- feat: review_queue module — batch PR summary with CI status, gate flags, and review order (#351)
- fix: filter issue comments by authorAssociation and cap context size (#355)

### Bug Fixes
- fix: auto-fix loop runs after implementation already passes review — false needs-human labels (#358)

## v0.10.0

### Session Isolation Architecture
- feat: add RepoContext dataclass with data_dir resolution and one-time migration (#301)
- feat: thread RepoContext through all modules (#305-#313)
- feat: wire cli.py to construct and dispatch RepoContext (#313)
- feat: add implement.isolation config field and worktree lifecycle helpers (#299)
- feat: route fix-pr and review-pr through worktree when isolation = worktree (#300)
- fix: correct RepoContext migration filenames and remove eager mkdir (#341)
- fix: remove remaining Path.cwd() from claude_runner.py and implement_issue.py (#332)
- fix: update Path.cwd() CI gate to whitelist entry points (#333)
- fix: review-pr worktree checks out PR branch and restore session detection (#334)
- chore: enable worktree isolation on autoloop repo (#346)
- chore: add worktree isolation smoke test to doctor output (#344)

### Pipeline Improvements
- feat: add session detection to triage, review-pr, fix-pr, and plan (#292)
- feat: add merge_group trigger to CI workflow (#296)
- fix: exclude sibling sub-issues from duplicate detection and assign priority on duplicate route (#319)
- fix: clean up stale branches in create_branch (#335)
- fix: eval trend always recomputes period stats at render time (#297)
- docs: update README with session isolation, external storage, worktree isolation (#343)

## v0.9.0

- feat: wire auto-merge step into implement pipeline (#245)
- feat: scaffold [jev] config block in autoloop init (#279)
- feat: validate Jev config in autoloop doctor (#280)
- fix: address auto-merge review issues — integrity guard, dead param, missing tests (#245)
- fix: capture gh pr comment/edit output to prevent --json stdout contamination (#287)
- fix: check_jev returns False when API key is missing in enabled mode
- fix: remove .claude/settings.json from default protected_paths (#285)
- fix: list all claude -p commands in session conflict warning
- docs: TLDR installs from tagged version and warns about session conflict (#286)

## v0.8.0

- feat: improve builder implementation prompt — test alignment with gate, ambiguity rule, commit types (#234)
- feat: per-period first-attempt rate and cost in trend table (#232)
- feat: test-integrity guard — flag diffs that weaken tests (#235)
- feat: auto_merge config field (#244)
- feat: wire Jev auto-merge shadow into standalone review-pr path (#259)
- feat: Jev migration from Vercel to OpenRouter Decisions API (#257)
- feat: bounded retry with backoff for Jev 429/5xx (#237)
- fix: MCP review-pr runs as subprocess with cwd instead of os.chdir (#267, #271)
- fix: parse JSON from review-pr multi-line stdout (#273)
- fix: stale local branch cleanup before review-pr checkout (#261)
- fix: detect issue type from PR title when body has no ## Type (#264)
- fix: Jev shadow mode logs raw probabilities, unified schema (#236)
- fix: gitignore jev_decisions.jsonl — operational data, not source code
- feat: macOS CI runner in test matrix (#242)
- fix: macOS _get_own_pid_chain fallback to ps (#241)
- fix: decomposition carries forward parent blocked label and dependencies (#239)
- fix: TOML [jev] section ordering (#238)
- fix: duplicate type prefix in PR titles (#228)
- fix: remove dead jev_endpoint and readiness_score code (#227, #240)

## v0.7.1

- feat: shadow-mode Jev wiring into auto-merge decision (#220)
- docs: experimental Jev decision model section in README (#221)
- fix: remove dead `jev_endpoint` config field (#227)
- fix: duplicate type prefix in PR titles (`fix: fix:`) (#228)

## v0.7.0

- feat: Jev decision model integration — experimental, off by default (#210-#214)
- `jev.py` client: stdlib HTTP POST to Vercel AI Gateway with full wire contract
- `triage()` and `should_auto_merge()` typed decision helpers with fallback semantics
- Shadow-mode triage wiring: Jev runs alongside incumbent, logs comparison, acts on nothing
- `log_decision()` shadow logger writing to `autoloop/jev_decisions.jsonl`
- `[jev]` config block in `autoloop.toml` with `mode`, `api_key_env`, `timeout_seconds`, `gate_low`, `gate_high`
- Fix: Jev question schemas require `instructions` and `criteria` fields (#222)

## v0.6.1

- Fix: `total_implementations` excludes closed-without-merge PRs (#206)

## v0.6.0

- feat: configurable auto-merge gate thresholds and promotion level (#202)
- `auto_merge_success_threshold`, `auto_merge_volume_floor`, `auto_merge_promotion_level` config fields
- Repo-level promotion for low-volume repos where per-module counts are too thin
- README: new "Graduated Autonomy" section with configuration guide

## v0.5.6

- Fix: trend table shows per-period implementation deltas instead of cumulative totals (#194)
- Fix: `total_implementations` derived from PR count, not run_history length (#198)
- Shared `_period_impl()` helper for consistent delta logic in CLI and EVAL.md output

## v0.5.5

- feat: continue to next issue on non-systemic failure instead of aborting the run (#187)
- Fix: session detection no longer false-positives on `.claude/shell-snapshots` in bash command lines (#186)

## v0.5.4

- Fix: gate volume floor uses `merged_clean_count` instead of total PRs for auto-merge eligibility (#180)
- Fix: edit_rate gate uses epsilon threshold (default 0.05) instead of brittle `== 0.0` check (#181)
- Fix: pie chart title renamed to "Attempt Distribution by Module" (#182)
- Fix: per-module column renamed from "PRs" to "Impl" to reflect actual data (#179)
- `auto_merge_edit_rate_threshold` config field for tunable edit rate gate
- CI workflow for independent test verification on every PR (#178)

## v0.5.3

- `eval --publish --pr`: create branch + PR for repos with branch protection
- Material change detection: skip EVAL.md commit when metrics don't move (5% threshold)
- Branch cleanup: delete orphaned eval branches on error, keep on successful PR
- Fix: per-module success rate for repos with nested module paths (e.g., src/patina/mcp/)
- Fix: each PR classified into exactly one module (no double-counting across nested paths)
- Fix: pie chart relabeled from "Success Distribution" to "PR Distribution by Module"

## v0.5.2

- `eval --publish`: generate EVAL.md dashboard with Mermaid charts, commit to repo
- `eval --output json`: raw JSON output for programmatic consumption
- EVAL.md: trend charts (success rate, cost), per-module pie chart with dark mode support
- Backfilled weekly snapshots from run history (Jul 19 - Sep 18)
- EVAL.md dashboard link added to README below Pipeline diagram
- Fix: eval trend shows all snapshots, not just last 4
- Fix: pie chart high-contrast colors for dark mode

## v0.5.1

- `autoloop eval`: deterministic performance tracking from run history + PR data (zero LLM cost)
- Eval snapshots: first-attempt success rate, cost, duration, retry hotspots per module
- `eval --compare latest` and `eval --trend` for tracking improvement over time
- Fix: mutation gate handles newly created files (git rm instead of checkout for added files)
- Fix: review-pr mutation gate respects test_gate_skip_types for docs/chore PRs

## v0.5.0

- `implement --auto-fix`: bounded review-fix loop until PR passes review (up to `max_pr_review_rounds`)
- `max_pr_review_rounds` config field for auto-fix cycle limit (default 3)
- MCP tools synced with CLI flags: triage `--drain`/`--issue`, implement `--auto-fix`/`--max-pr-review-rounds`
- Fix: `DEFAULT_CONFIG_PATH` and `REPO_DIR` resolved at call time, not import time (fixes embedded shell detection)
- Fix: session detection excludes own process tree (no longer self-blocks from embedded bash)
- Fix: review-pr mutation gate respects `test_gate_skip_types` for docs/chore/refactor PRs
- Fix: drain loop skips issues already processed in the current run
- Fix: decomposition depth check handles grandparent references correctly
- Fix: run stats surface cache-read/write and total tokens
- README: common workflows section, pipeline diagram, `--auto-fix` in TLDR

## v0.4.2

- `--issue N` flag for triage: target a specific issue instead of the full queue
- `--drain` flag for triage: loop until all decomposed sub-issues are triaged, with `--max-rounds` safety guard
- Fix: semantic review prompt no longer hallucinates findings not present in the diff
- Fix: review-pr uses `gh pr diff` instead of `git diff main` for accurate PR diffs
- Fix: implement restores working tree on review failure (dirty tree no longer blocks subsequent runs)

## v0.4.1

- `autoloop_review_pr` MCP tool: review PRs remotely via MCP
- Track and report cost for review-pr runs (tokens, cost in PR comment + run_history.jsonl)
- Review-pr removes `needs-human` label when review passes after prior failure

## v0.4.0

- Mutation gate: detect dead-but-green code before opening PRs, with test_gate_skip_types bypass
- `review-pr` CLI subcommand: PR checkout, mutation gate, semantic review, verdict comment, needs-human labeling
- Duplicate issue detection at triage: flag overlapping issues before labeling ready
- `review_model` and `test_gate_skip_types` config fields in autoloop.toml
- Fix-pr posts result comments on PRs (success or failure reason)

## v0.3.5

- Migrate from mcp SDK v1 to fastmcp v3 (removes `mcp<2` version pin workaround)

## v0.3.4

- Fix session detection blocking implement when Claude Code runs in a different directory

## v0.3.3

- `autoloop doctor` command: validates environment, config, CLI auth, verify_cmd, and session conflicts before first run
- Skip test-file gate for refactor/migration/docs issues instead of failing valid work
- Truncate oversized issue bodies to `spec_truncation` limit with link to full issue
- Actionable timeout error messages with fix suggestions posted to GitHub
- README: TLDR quickstart section, doctor documentation, em dash cleanup

## v0.3.2

- Pin `mcp<2` to fix broken MCP server import with mcp v2.0.0

## v0.3.1

- Skip decomposition when validation collapses to a single sub-issue; mark parent `ready` instead
- Raise `max_story_points` default from 2 to 3; include in generated `autoloop.toml`

## v0.3.0

- Multi-language support: triage and implementation prompts use project commands from config instead of hardcoded Python tools
- Default `lint_command` to empty string; no longer assumes ruff on unconfigured projects
- `autoloop preflight` command and MCP tool to validate build environment before implementation
- Fix cleanup workflow: add missing checkout step, install from `@main` instead of pinned tag

## v0.2.3

- Fix verification using hardcoded ruff commands instead of `lint_command` from config

## v0.2.2

- Configurable `test_pattern` replaces hardcoded `tests/*.py` check; supports any language
- `autoloop init` infers `test_pattern` from `--verify-cmd` (empty for build-only projects)
- Fix permission scaffold using invalid colon syntax (`Bash(git add:*)` → `Bash(git add *)`)

## v0.2.1

- MCP tools accept `repo_dir` parameter for multi-repo support from a single session
- Fix `validate_decomposition` clearing dependency chains; now remaps references after merging

## v0.2.0

- `autoloop init` scaffolds `.claude/settings.json` with minimal permissions for headless runs
- Detect active Claude Code session before implement; fail fast with actionable error
- Empty-branch diagnostic: report probable causes instead of misleading lint/test failures
- Cap decomposition depth at 2 levels; close parent issues after children are filed
- README restructured with platform support (macOS/Linux), mode framing, and local-mode notes

## v0.1.8

- Validate decomposition: merge shared-file steps, absorb tiny sub-issues, cap at 12 per parent
- Rename spec parser tag from `## Enhancement` to `## Task` with backward compatibility

## v0.1.7

- Recursive auto-close walks nested parent chains
- Expanded README with quickstart guide, config reference, and mobile workflow

## v0.1.6

- Complete fix-pr: handles merge conflicts, stale base, lint failures, and test failures
- MCP tool `autoloop_fix_pr` for remote PR fixing

## v0.1.5

- Fix conflict detection using rebase output and git status
- Fix infinite recursion in `continue_rebase`

## v0.1.4

- Add `fix-pr` command and `autoloop_fix_pr` MCP tool
- Fix PR by rebasing on main and resolving conflicts with Claude

## v0.1.3

- Configurable `timer_prefix` for systemd timer detection in status
- Status command and MCP tool detect timers by project-specific prefix

## v0.1.2

- Fully detach MCP subprocess calls to prevent connection blocking
- Dynamic version in generated workflow template
- Remove tracked `__pycache__` files

## v0.1.1

- Remove patina-specific `update_changelog.py` from generic package

## v0.1.0

- Initial extraction as standalone package
- CLI with subcommands: init, plan, triage, implement, status, auto-close-parent, version
- MCP server with tools: autoloop_implement, autoloop_triage, autoloop_status
- Config-driven via `autoloop.toml`
- Graceful `systemctl` handling on macOS

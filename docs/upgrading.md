# Upgrading

Two steps: install the new version, then run `autoloop upgrade` in each repo that uses autoloop.

## Install the new version

```bash
# uv for a specific version
uv tool install --force git+https://github.com/Sanctum-Origo-Systems/autoloop@v<new-version>

# uv for the latest version
uv tool install --force git+https://github.com/Sanctum-Origo-Systems/autoloop@main

# pip for a specific version
pip install --upgrade git+https://github.com/Sanctum-Origo-Systems/autoloop@v<new-version>

# pip for the latest version
pip install --upgrade git+https://github.com/Sanctum-Origo-Systems/autoloop@main
```

Verify: `autoloop version`

If you use the MCP server, include the `mcp` extra when you upgrade: `uv tool install --force "autoloop[mcp] @ git+https://github.com/Sanctum-Origo-Systems/autoloop@v<new-version>"`. `--force` rebuilds the tool environment with only the extras you name, so leaving it out removes `fastmcp` and `autoloop-mcp` stops starting.

If running on a VPS with systemd timers, reinstall there too and restart any Claude Code sessions in tmux to pick up the new MCP tools.

## Update each repo

Then run `autoloop upgrade` in each repo set up earlier. `autoloop init` never rewrites an existing file, so a new release can need changes in repos you already use. `autoloop upgrade` finds them, shows them, and offers to open one pull request. It doesn't install autoloop itself, so install the new version first.

```
$ autoloop upgrade
autoloop <version>
Repo: owner/repo
Default branch: main

Will change:
  .claude/settings.json
    add to permissions.allow: Bash(git rm *)  GIVES AGENTS MORE ACCESS
  autoloop.toml
    add "external" to triage_labels
  .github/workflows/autoloop-cleanup.yml
    skip review-queue on pull requests from forks
    pin v0.21.0 -> v<version> (2 places)
  GitHub
    create the label "external"

Left alone:
  autoloop.toml
    impl_model = "claude-opus-5-5" (the default is now claude-opus-5-6)

Create the label "external" on GitHub now, and open a pull request with the rest? [y/N]
```

- **Nothing changes without a yes.** Any answer but `y` or `yes` changes nothing. `--yes` shows the same preview but doesn't ask. `--dry-run` only shows it, even with `--yes`.
- **Your checkout is not touched.** The command reads the files from the default branch on GitHub, so local edits and unmerged branches don't count. It commits in a temporary worktree and pushes the branch `chore/autoloop-upgrade`. If a pull request from that branch is already open, it prints its URL and stops.
- **New permissions are shown first**, in the preview and in the pull request, whose description then starts with a `Permission changes` section. Merging it is what gives agents that access.
- **It only adds what is missing**, and keeps your comments and formatting. `Left alone` lists the models and the `max_story_points` you set that differ from the defaults, and an `impl_timeout` below the default. They are never changed.
- **`Needs a person`** lists what it won't edit by itself, with the text to paste: a file in a layout it doesn't recognise, a rule that would block something you allowed, a missing `review-queue` job, or a missing `repo` in `autoloop.toml`. Without a valid `repo` it can't check labels or open a pull request.
- **Missing labels are created right away**, because they aren't part of a pull request. An existing label keeps its colour and description.

### The steps

| Step | What it does |
|------|--------------|
| `git-rm-rule` | Lets agents delete files with `git rm`, unless a rule in `permissions` already covers it |
| `deny-rules` | Adds the `permissions.deny` rules that `autoloop init` writes, such as `Bash(git push*)`. One that would block something in your `permissions.allow` or `permissions.ask` is left out, and both rules are named |
| `external-label` | Creates the `external` label, and adds it to `triage_labels` if `autoloop.toml` sets that list |
| `fork-condition` | Adds the `if:` line that skips the `review-queue` job on pull requests from forks. A job with its own `if:` is left alone |
| `merged-pr-jobs` | Runs the `cleanup` and `auto-close-parent` jobs on `pull_request` again if v0.31.0 or v0.32.0 put them on `pull_request_target`, which GitHub blocks in public repos by default, and removes that trigger. The jobs are skipped [after a merge from a fork](pull-requests.md#after-a-merge-from-a-fork). A workflow from before v0.31.0 needs no change. If you edited one of these jobs, or have one of your own that could run on that event, it changes nothing and prints what to do |
| `workflow-pins` | Raises older `vX.Y.Z` pins of autoloop in the cleanup workflow to the installed version, once that is released. Pins on `main`, a branch or a commit stay. If an old version is used in another form, it prints the install target to use |
| `review-queue-job` | Prints the job to add by hand if the cleanup workflow has none |
| `question-label` | Creates the `question` label, which triage puts on an issue with [open questions](how-it-works.md#open-questions) |

To turn a step off for a repo, name it in `autoloop.toml` on the default branch. An unknown name is an error that lists the valid ones:

```toml
[upgrade]
skip = ["git-rm-rule"]
```

The command exits 0 whether or not there is anything to do. It exits non-zero if GitHub can't be reached, `autoloop.toml` is missing or invalid, or a change fails. If GitHub refuses the push because your token can't change workflow files, run `gh auth refresh -s workflow` and try again.

## What changed in each version

The notes below explain what changed in each release. `autoloop upgrade` does the manual steps from v0.21.0 to v0.26.0, except adding a missing `review-queue` job.

### v0.35.1

Install it, then run `autoloop upgrade` in each repo. It raises the version pins. There is no setting to change.

**If you used the attack review of v0.35.0,** look at its comments once more: a rare fault that damages stored data is listed there under "Known limits", and the review passed. From this version on, such a fault always fails it.

### v0.35.0

Install it, then run `autoloop upgrade` in each repo. It raises the version pins. There is no setting to change.

- **If you use the MCP server,** install it with the `mcp` extra and the address of this repo, as shown under [Install the new version](#install-the-new-version). Don't follow the hint of older versions, which leaves out the address: on PyPI, the name `autoloop` belongs to another project.
- **If you use the [attack review](pull-requests.md#attack-risky-changes),** rare faults are now listed as known limits and don't fail it. To accept any other fault as it is, comment `autoloop accept <ID>: <reason>`.

### v0.34.0

Install it, then run `autoloop upgrade` in each repo. It raises the version pins and creates the label `question`.

- **Check your timers if you copied them from the docs.** Until this version, the `.timer` examples had comments at the end of a line, and systemd refuses such a file. `systemd-analyze --user verify <file>` tells you.
- **`autoloop status` exits with 1 if it couldn't read something,** and says what. A script that only looks at the exit code may have to allow for that.
- **Give the `review-queue` job one more permission,** `actions: read`, so that it can tell a CI job that failed from one that never ran. `autoloop upgrade` doesn't add it. Without it, everything works as before.
- **Auto-merge waits for a person if a CI job was cancelled.** Before, a cancelled job counted as passed.
- **If you have more than 100 `ready` issues,** `implement` now sees all of them, up to 1000, so an older one with a high priority may be built first.
- **New and optional:** [`autoloop run`](how-it-works.md#build-until-nothing-is-left), and a [review that attacks risky changes](pull-requests.md#attack-risky-changes). The attack review hasn't run on a real pull request yet, so try it on one first: `autoloop review-pr 42 --depth attack`.
- **Off unless you turn them on:** [two builds at the same time](how-it-works.md#build-several-issues-at-the-same-time) with `--max-parallel 2`, for a machine with room for two test runs, and [which pull requests could be merged without you](auto-merge.md#which-pull-requests-could-be-merged-without-you) with a `[merge]` section. The second one only says it and merges nothing.
- **With `test_integrity_guard = true`, more pull requests may need you.** The guard now also looks at automatic fix rounds, and at new pytest options that skip tests. See [Test guard](auto-merge.md#test-guard).

### v0.33.0

Install it, then run `autoloop upgrade` in each repo. It raises the version pins, and repairs `autoloop-cleanup.yml` if v0.31.0 or v0.32.0 wrote it.

- **Labels and parent issues are cleaned up after a merge again, also in public repos.** v0.31.0 moved these jobs to `pull_request_target`, which GitHub blocks in public repos by default, so they never started there. They run on `pull_request` again. Don't allow the other event with an Actions policy for this. Issues closed in the meantime can still have labels such as `in-progress`: take them off by hand. After a merge from a fork, the jobs are skipped: see [After a merge from a fork](pull-requests.md#after-a-merge-from-a-fork).
- **You can stop a build at any time.** Its issue goes back to `ready`, and the agent and the tests end with it. An issue that an earlier version left `in-progress` stays so until you label it `ready`. Ctrl-Z no longer pauses the agent. See [If you stop a build](how-it-works.md#if-you-stop-a-build).
- **A flaky test no longer stops a finished build.** The tests run once more, and the pull request names the ones that failed the first time. A build whose tests really fail therefore takes one test run longer.
- **To make the mutation check faster,** set `mutation.targeted_cmd`. Without it, nothing changes. See [Running the changed tests first](mutation-tests.md#running-the-changed-tests-first).

### v0.32.0

Install it, then run `autoloop upgrade` in each repo. It raises the version pins.

Unless a repo sets `isolation`, builds, `review-pr` and `fix-pr` now run in a separate folder, so an agent's `git add -A` no longer picks up your private files. If your tests need ignored files such as `.env` in the folder, set `isolation = "off"` under `[implement]` in `autoloop.toml`, and read [what that doesn't protect](how-it-works.md#builds-in-your-own-checkout). In a Node project, add `"Bash(npm ci)"` and `"Bash(npm install)"` to `permissions.allow` in `.claude/settings.json`, so that agents can install the packages there. A build no longer updates your checkout, so a scheduled job has to run `git pull --ff-only` first: see [Running on a schedule](scheduling.md#with-systemd-timers-linux-vps).

If Claude or GitHub can't be reached, `autoloop implement` now stops with exit code 1, and the issue stays `ready`. Before, it gave one issue after another `needs-human`. If you have such issues, take the label off. See [If Claude or GitHub can't be reached](how-it-works.md#if-claude-or-github-cant-be-reached).

`review-pr` and `fix-pr` now refuse pull requests from another repo, such as a fork, because they would run its code on your machine. Review those by hand. See [Pull requests from outside](pull-requests.md#pull-requests-from-outside).

### v0.31.0

Install it, then run `autoloop upgrade` in each repo. It raises the version pins, and updates the two jobs in `autoloop-cleanup.yml` that run after a merge. There is no setting to change.

- **Work that isn't AutoLoop's own is kept.** Before it removes or resets a folder, it looks for work that exists nowhere else. Such worktrees and branches stay longer than before: `autoloop prune` lists them under "Needs human review". Without worktree isolation, a build puts your edits to tracked files in the stash and prints the command that brings them back. See [What autoloop never deletes](how-it-works.md#what-autoloop-never-deletes).
- **`autoloop fix-pr` pushes only what the run changed.** Files that git didn't track before never go in. It now stops if you have uncommitted edits, or commits on the branch that aren't on GitHub, so commit, stash or push them first. It never overwrites commits that somebody else pushed. See [Pull requests](pull-requests.md).
- **The two jobs that run after a merge moved to `pull_request_target`,** so that they also work for pull requests from forks. GitHub blocks that event in public repos by default, so they never start there. Later versions use `pull_request` again: install the newest one and run `autoloop upgrade`. See [After a merge from a fork](pull-requests.md#after-a-merge-from-a-fork).
- **With `mutation.threshold` above 0,** the first run after each new commit on the default branch runs the tests once more, before the first build. If they fail, it only warns. See [The default branch is checked first](mutation-tests.md#the-default-branch-is-checked-first).

### v0.30.2

Install it, then run `autoloop upgrade` in each repo. It raises the version pins. There is no setting to change.

- **`autoloop prune` no longer deletes local commits.** Before this version, it took a merged pull request as proof that the local branch was no longer needed. A commit that you added after the last push was deleted with the branch. `autoloop implement` runs prune by itself at the start of each run, so this could happen without a preview. Now prune keeps the branch and its worktree, and lists them for you to look at. If you miss such a commit, `git fsck --lost-found` can often still find it.
- **Everything AutoLoop posts on GitHub is cleaned,** not only test output. It hides more kinds of secrets, well-known tokens, logins in URLs, your home folder and the user name in pytest's temporary folder. This is a safety net, not a guarantee: an encoded secret, such as base64, is not recognized. See [What autoloop posts in public](how-it-works.md#what-autoloop-posts-in-public). Comments that are already on GitHub don't change.
- **A failed build also keeps the edits that the agent hadn't committed.** They are in one more local commit, `wip: uncommitted changes of a failed build`, and nothing is pushed. If they can't be committed, they stay in their folder, and the comment on the issue says where. With `implement.isolation = "worktree"`, the next build moves that folder aside. **Without worktree isolation, the next build resets your checkout, and such edits to tracked files are lost,** so copy them first. See [If a build fails](how-it-works.md#if-a-build-fails).

### v0.30.1

Install it, then run `autoloop upgrade` in each repo. It raises the version pins. There is no setting to change.

- **A failed build keeps its code.** If the agent had committed something, the branch stays on the machine that ran the build, and a comment on the issue names the branch and the commit. Nothing is pushed. A new build of the same issue renames the old branch first. See [If a build fails](how-it-works.md#if-a-build-fails). Code from builds that failed before v0.30.1 isn't brought back.
- **`autoloop prune` deletes such a branch** only when its issue is closed and its newest commit is more than 30 days old. If it can't check that, it keeps the branch.
- **When the tests fail before the mutation check,** the log and the issue comment show the end of the test output and the command to repeat the run. See [When the tests pass normally but fail here](mutation-tests.md#when-the-tests-pass-normally-but-fail-here).
- **Test output in comments is cleaned.** The values of environment variables that look like secrets, your home folder and the work folder are replaced. This is a safety net, not a guarantee: AutoLoop can't recognize every secret.

### v0.30.0

Install it, then run `autoloop upgrade` in each repo. It raises the version pins. One setting is worth changing by hand:

- **`impl_timeout`:** the default is now 1800 seconds instead of 900. `autoloop init` and `autoloop setup` used to write `impl_timeout = 900` in `autoloop.toml`, and a value there still wins. `autoloop upgrade` lists it under `Left alone` but doesn't change it. Change it to 1800 or remove the line, because issues are split less since v0.28.0 and a larger build can need more than 15 minutes. It is only a ceiling. The same limit applies to reviews and to each step of `fix-pr`.

Three things change without any setting:

- **A config without a valid `repo` is refused.** Commands stop with a message and exit code 1 before they contact GitHub or start Claude. Set `repo = "owner/name"` in `autoloop.toml`, or the `AUTOLOOP_REPO` environment variable. `autoloop init` and `autoloop setup` always write it.
- **A folder without `autoloop.toml`** gives a message that says what to do, instead of a traceback.
- **Pull requests have no assignee unless `pr_reviewer` is set.**

The README is now a single page. What it used to explain is in the other pages of this folder.

### v0.29.0

Install it, then run `autoloop upgrade` in each repo. It raises the version pins, and nothing else changes in a repo that already uses autoloop.

- **To add autoloop to a new repo, use `autoloop setup`** instead of `autoloop init`. It finds the repo and the test command, asks about anything unclear and opens a pull request. See [Setting up a repo](setup.md).
- **`autoloop init` stays**, for a folder that isn't on GitHub yet and for scripts. Four fixes change what it does: `--dry-run` no longer writes files; quotes in `--verify-cmd` and `--test-pattern` give a valid `autoloop.toml`; `&&`, `||` and `;` inside quotes no longer split a command into broken permission rules; and a `.gitignore` with Windows line endings keeps them. `init` doesn't rewrite existing files. If you ran it with quotes in a command, check the rules in `.claude/settings.json`.

### v0.28.0

Install it, then run `autoloop upgrade` in each repo. It raises the version pins. Two settings are worth changing by hand:

- **`max_story_points`:** the default is now 5 instead of 3. `autoloop init` used to write `max_story_points = 3` in `autoloop.toml`, and a value there still wins. `autoloop upgrade` lists it under `Left alone` but doesn't change it, because it can't tell init's value from your own choice. Change it to 5 or remove the line to get fewer splits.
- **`mutation.workers`:** if you use `[mutation] mode = "changed-lines"`, set this above 1 to test several mutants at once. Don't combine it with `pytest -n` in `mutation.test_cmd`, because the two multiply: 8 workers with `-n 8` start 64 test processes. See [Changed-Lines Mutation](mutation-tests.md).

Four things change without any setting:

- **Triage splits fewer issues.** It counts source lines only, not tests or docs, and accepts a sub-issue of up to 5 points at any depth. Expect fewer but larger pull requests.
- **Timed-out mutants no longer count as killed,** so kill rates can drop. They are listed separately. If at least 2 mutants, and more than a quarter of those that ran, time out, the result is not scored, and with `mutation.threshold` above 0 that fails the gate.
- **The tests run once on the unmutated code before any mutant.** If that run fails, times out or goes over the memory limit, nothing is scored. A warning says when it takes more than half of `mutation.timeout`.
- **With `test_integrity_guard = true`, the guard compares tests instead of diff lines,** and a PR comment says what it found and why. A renamed test that keeps every check no longer needs a person. Some edits that went unnoticed now do, such as patching the checked function or skipping a whole file. See [Test guard](auto-merge.md#test-guard).

Known limits: `mutation.workers` can't detect tests that clash only now and then, and in this version the test guard doesn't look at commits made by `--auto-fix` rounds or at pytest options in config files. Later versions do, see [Test guard](auto-merge.md#test-guard).

### v0.27.0

Install it, then run `autoloop upgrade` in each repo. This is the first release with that command, and v0.27.0 needs no other change by hand. It also does the manual steps of v0.21.0 to v0.26.0 below, so you can skip releases. Read the behaviour changes of each release you skip, because the command doesn't change settings for you, such as models or limits. It raises version pins only once the installed version is released, and it can't add a missing `review-queue` job: it prints the text to paste.

### v0.26.0

`autoloop upgrade` does these two steps for you. By hand, in each repo set up earlier:

- **`external` label:** use it for issues that someone outside the project is working on. Create it with `gh label create external --color 1D76DB --description "External contribution"`. If your `autoloop.toml` sets `triage_labels`, add `"external"` to that list, or triage will still pick those issues up. Batch `implement` runs skip the label without any setting.
- **Pull requests from forks:** if the cleanup workflow has a `review-queue` job, add the `if:` condition shown under [v0.21.0](#v0210). Without it, the job fails on every pull request from a fork.

Four things change without any setting:

- `implement` doesn't build an issue that someone else's open pull request already closes, or when GitHub can't say. A batch run moves on to the next issue; `--issue N` stops, and `--ignore-open-prs` overrides that.
- `Depends on:`, `**Files:**` and `Spec:` lines inside code blocks are treated as examples and ignored, and so is a `Depends on:` line in inline code. Write real ones as plain text.
- `fix-pr` resolves up to 10 conflicting commits in one rebase, with one Claude call for each, so a badly conflicted PR can cost more than before.
- If you use `[mutation] mode = "changed-lines"`, each mutant's test run may use at most 4096 MB. Raise `mutation.memory_limit` if your test suite needs more, because a mutant over the limit counts as killed. `0` turns the limit off.

### v0.25.0

Three things change without any setting:

- **Models:** the default `impl_model` is now `claude-opus-5-6`, and `review_model` follows it; a repo whose `autoloop.toml` or `AUTOLOOP_IMPL_MODEL` names a model keeps that one. Update the `claude` CLI first (tested on v2.1.358).
- **`max_pr_review_rounds`** now counts fixes, with a closing review after the last one, so the default of 3 allows 3 fixes and 4 reviews instead of 2 and 3; set it to 2 to keep the old limit. `0` or a negative number is refused.
- **`auto_merge`:** a PR now merges only when its last review passed and neither it nor its issue is labelled `needs-human`; list any other blocking labels in `auto_merge_block_labels`.

### v0.24.0

Add `"Bash(git rm *)"` to `permissions.allow` in each repo's `.claude/settings.json` and merge it to the default branch. Implement agents can now delete files that a change makes empty, and `autoloop init` adds the rule to new repos, but `init` never rewrites an existing settings file. Implement reads that file from `origin/<default branch>`, so a local edit has no effect, and `autoloop doctor` warns until the rule is there.

Behaviour changes:

- A batch `implement` run now tries each issue at most once and counts failures toward `--max-issues`, and it skips ready issues labelled `needs-human` or `needs-design`.
- The in-build review now uses `review_model` and `diff_truncation` instead of `impl_model` and a fixed 8,000-character diff, so set `review_model` if you want a cheaper reviewer.
- Triage now sees every tracked file (`git ls-files`); set `tree_paths` to narrow it.
- Repos whose default branch is not `main` work without setup when `origin/HEAD` is set; otherwise set `default_branch`. `autoloop doctor` shows which branch it resolved.

### v0.23.0

No manual steps. The new settings are opt-in: `[mutation] mode = "changed-lines"` turns on the changed-lines mutation stage (report-only while `threshold` is `0`), and `context_paths` lets issues pull in committed spec sections with `Spec: <path>#<section>` lines. Implement now compares branches with their merge base on `origin/main`, so a local `main` that is behind no longer leaks other merged changes into its checks.

### v0.22.0

`autoloop init` now denies `Bash(git push*)`, `Bash(gh *)` and `Bash(git reset*)` in `.claude/settings.json`, because AutoLoop pushes and opens PRs itself and the agent should never do either. `init` never rewrites an existing settings file, so in a repo set up earlier, add those three entries to `permissions.deny` by hand. If your code doesn't live under `src/<app>/`, set `[eval] module_prefixes` (for example `["lib/", "deploy/"]`) to get per-module stats in `EVAL.md`; v0.21.0 ignored this setting.

### v0.21.0

After reinstalling, update each repo's cleanup workflow. `autoloop init` never rewrites an existing `.github/workflows/autoloop-cleanup.yml`, so to keep the Review Queue issue current between `autoloop implement` runs, add the `review-queue` job by hand. Without it, the queue still refreshes at the end of every implement run. Copy the `on:` triggers and the `review-queue` job from `WORKFLOW_TEMPLATE` in `src/autoloop/init.py`.

- Add the `pull_request` types `opened`, `reopened`, `synchronize`, `edited`, `ready_for_review` and `converted_to_draft` next to `closed`, and add `workflow_dispatch`. The existing jobs keep their `merged == true` condition, so the extra types don't change what they do.
- To refresh when CI finishes, add a `workflow_run` trigger with your CI workflow's name and `types: [completed]`.
- Keep the job named `review-queue`. `autoloop review-queue` ignores the check run with that name when it computes CI state.
- If the repo accepts pull requests from forks, the job needs the `if:` condition below. A job copied from an earlier release doesn't have it, and `init` won't add it. GitHub gives fork pull requests a read-only token, so without the condition the job fails on every one of them. Don't run this job on `pull_request_target` or widen its `permissions:` instead: it runs for open pull requests too, which nobody has reviewed yet.

  ```yaml
  if: github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository
  ```

# autoloop

Config-driven AI pipeline that triages GitHub issues, implements them via Claude, and opens PRs. One config file. One command to start.

## Prerequisites

- **Python 3.13+**
- **uv** (recommended): [install](https://docs.astral.sh/uv/getting-started/installation/) or use pip instead
- **Node.js 22+**: required by Claude Code CLI
- **GitHub CLI (`gh`)**: [install](https://cli.github.com/) then run `gh auth login`
- **Claude Code CLI (`claude`) v2.1.358 or later**: `npm install -g @anthropic-ai/claude-code@latest`, then check with `claude --version` (requires a Claude Max or Pro subscription)
  - **Which Claude models you can use depends on the installed `claude` CLI version** (and your plan). autoloop passes `triage_model`, `impl_model` and `review_model` straight to `claude --model`, so a model newer than your CLI fails at run time. Upgrade the CLI before switching to a newer model.
  - The default `impl_model` (and `review_model`) is `claude-opus-5-6`, which is tested on CLI v2.1.358. Older CLIs such as 2.1.160 can't run it. Upgrade, or set `impl_model` in `autoloop.toml` to a model your CLI supports.
  - Implement runs pass permission rules with `--settings`, so the CLI must support that flag. `autoloop doctor` checks this.
- A GitHub repo with a test command (`pytest`, `npm test`, `make test`, etc.)

## TLDR: First PR in 5 Minutes

```bash
uv tool install git+https://github.com/Sanctum-Origo-Systems/autoloop@v0.29.0
cd your-repo
autoloop setup                            # finds what it needs, asks, opens a PR
# Merge that PR, then:
git pull && autoloop doctor               # verify environment
# Create a GitHub issue with a clear title and acceptance criteria
autoloop triage --drain                   # evaluates and labels issues
autoloop implement --auto-fix             # builds, reviews, fixes if needed
# Review and merge the PR
```

> **Session conflict detection:** All commands that launch `claude -p` (implement,
> triage, review-pr, fix-pr, plan) check for active Claude Code sessions and
> exit with a clear message if one is detected. To avoid conflicts, launch your
> interactive Claude Code session from the parent folder, or enable
> [worktree isolation](#worktree-isolation) to run autoloop in a separate working tree.

That's it. Read on for [common workflows](#common-workflows), [configuration](#configuration-reference), [scheduling](#running-unattended), and [issue writing tips](#4-create-an-issue).

---

## Common Workflows

```bash
# Triage
autoloop triage                            # single pass, all untriaged issues
autoloop triage --drain                    # loop until all sub-issues triaged
autoloop triage --issue 42                 # triage a specific issue

# Implement with automated review
autoloop implement --auto-fix              # implement + review + fix loop
autoloop implement --max-issues 5          # batch mode
autoloop implement --auto-fix --max-issues 5  # batch with auto-fix

# PR management
autoloop review-pr 42                      # review an existing PR
autoloop fix-pr 42                         # fix a broken PR

# Diagnostics
autoloop status                            # check pipeline state
autoloop doctor                            # verify environment
autoloop upgrade                           # open a PR with what this repo needs after an upgrade
```

## Pipeline

```
Issue --> Triage --> Implement --> Review PR
                                      |
                                 Pass? --> PR ready for human merge
                                 Fail? --> Fix PR --> Review again (up to 3 rounds)
                                              |
                                 Exhausted? --> needs-human label
```

**[View live performance dashboard (EVAL.md)](EVAL.md)** — first-attempt success rate, cost trends, and per-module breakdown, with a Definitions section (numerator, denominator, run types and window for each metric), pending counts for open PRs, and a "data as of" stamp that flags history more than 48 h old. Updated daily.

**[View the decision-model shadow report (JEV.md)](JEV.md)** — how often Jev agrees with triage and auto-merge decisions, how well calibrated it is against a baseline, and whether it's ready to act. Updated daily.

---

## Platform Support

- **macOS**: fully supported (local mode)
- **Linux**: fully supported (local + unattended/VPS mode)
- **Windows**: not supported

## How It Works

| | Local mode | Unattended mode |
|---|---|---|
| Where | Your machine | VPS / remote server |
| Trigger | You run the command | systemd timer / cron |
| Gate | You review + merge PRs | Same. You're still the human gate |
| Best for | Evaluating autoloop, small projects | Trusted repos, overnight batch runs |

Most users start local. Graduate to unattended when you trust it.

## Installation

### As a CLI tool (recommended)

Replace `<tag>` with the latest version from the [tags page](https://github.com/Sanctum-Origo-Systems/autoloop/tags) (e.g. `v0.29.0`). Pinning a tag is recommended; `@main` tracks unreleased changes:

```bash
uv tool install git+https://github.com/Sanctum-Origo-Systems/autoloop@<tag>
```

Verify it worked:

```bash
autoloop version
```

### Alternative: pip

```bash
pip install git+https://github.com/Sanctum-Origo-Systems/autoloop@<tag>
```

### Upgrading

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

**Then run `autoloop upgrade` in each repo set up earlier.** `autoloop init` never rewrites an existing file, so a new release can need changes in repos you already use. `autoloop upgrade` finds them, shows them, and offers to open one pull request. It doesn't install autoloop itself, so install the new version first.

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

| Step | What it does |
|------|--------------|
| `git-rm-rule` | Lets agents delete files with `git rm`, unless a rule in `permissions` already covers it |
| `deny-rules` | Adds the `permissions.deny` rules that `autoloop init` writes, such as `Bash(git push*)`. One that would block something in your `permissions.allow` or `permissions.ask` is left out, and both rules are named |
| `external-label` | Creates the `external` label, and adds it to `triage_labels` if `autoloop.toml` sets that list |
| `fork-condition` | Adds the `if:` line that skips the `review-queue` job on pull requests from forks. A job with its own `if:` is left alone |
| `workflow-pins` | Raises older `vX.Y.Z` pins of autoloop in the cleanup workflow to the installed version, once that is released. Pins on `main`, a branch or a commit stay. If an old version is used in another form, it prints the install target to use |
| `review-queue-job` | Prints the job to add by hand if the cleanup workflow has none |

To turn a step off for a repo, name it in `autoloop.toml` on the default branch. An unknown name is an error that lists the valid ones:

```toml
[upgrade]
skip = ["git-rm-rule"]
```

The command exits 0 whether or not there is anything to do. It exits non-zero if GitHub can't be reached, `autoloop.toml` is missing or invalid, or a change fails. If GitHub refuses the push because your token can't change workflow files, run `gh auth refresh -s workflow` and try again.

The notes below explain what changed in each release. `autoloop upgrade` does the manual steps from v0.21.0 to v0.26.0, except adding a missing `review-queue` job.

**Upgrading to v0.29.0 from an earlier release:** install it, then run `autoloop upgrade` in each repo. It raises the version pins, and nothing else changes in a repo that already uses autoloop.

- **To add autoloop to a new repo, use `autoloop setup`** instead of `autoloop init`. It finds the repo and the test command, asks about anything unclear and opens a pull request. See [Set up your repo](#1-set-up-your-repo).
- **`autoloop init` stays**, for a folder that isn't on GitHub yet and for scripts. Four fixes change what it does: `--dry-run` no longer writes files; quotes in `--verify-cmd` and `--test-pattern` give a valid `autoloop.toml`; `&&`, `||` and `;` inside quotes no longer split a command into broken permission rules; and a `.gitignore` with Windows line endings keeps them. `init` doesn't rewrite existing files. If you ran it with quotes in a command, check the rules in `.claude/settings.json`.

**Upgrading to v0.28.0 from an earlier release:** install it, then run `autoloop upgrade` in each repo. It raises the version pins. Two settings are worth changing by hand:

- **`max_story_points`:** the default is now 5 instead of 3. `autoloop init` used to write `max_story_points = 3` in `autoloop.toml`, and a value there still wins. `autoloop upgrade` lists it under `Left alone` but doesn't change it, because it can't tell init's value from your own choice. Change it to 5 or remove the line to get fewer splits.
- **`mutation.workers`:** if you use `[mutation] mode = "changed-lines"`, set this above 1 to test several mutants at once. Don't combine it with `pytest -n` in `mutation.test_cmd`, because the two multiply: 8 workers with `-n 8` start 64 test processes. See [Changed-Lines Mutation](#changed-lines-mutation).

Four things change without any setting:

- **Triage splits fewer issues.** It counts source lines only, not tests or docs, and accepts a sub-issue of up to 5 points at any depth. Expect fewer but larger pull requests.
- **Timed-out mutants no longer count as killed,** so kill rates can drop. They are listed separately. If at least 2 mutants, and more than a quarter of those that ran, time out, the result is not scored, and with `mutation.threshold` above 0 that fails the gate.
- **The tests run once on the unmutated code before any mutant.** If that run fails, times out or goes over the memory limit, nothing is scored. A warning says when it takes more than half of `mutation.timeout`.
- **With `test_integrity_guard = true`, the guard compares tests instead of diff lines,** and a PR comment says what it found and why. A renamed test that keeps every check no longer needs a person. Some edits that went unnoticed now do, such as patching the checked function or skipping a whole file. See [Test guard](#test-guard).

Known limits: `mutation.workers` can't detect tests that clash only now and then, and the test guard doesn't look at commits made by `--auto-fix` rounds or at pytest options in config files.

**Upgrading to v0.27.0 from an earlier release:** install it, then run `autoloop upgrade` in each repo. This is the first release with that command, and v0.27.0 needs no other change by hand. It also does the manual steps of v0.21.0 to v0.26.0 below, so you can skip releases. Read the behaviour changes of each release you skip, because the command doesn't change settings for you, such as models or limits. It raises version pins only once the installed version is released, and it can't add a missing `review-queue` job: it prints the text to paste.

**Upgrading to v0.26.0 from an earlier release:** `autoloop upgrade` does these two steps for you. By hand, in each repo set up earlier:

- **`external` label:** use it for issues that someone outside the project is working on. Create it with `gh label create external --color 1D76DB --description "External contribution"`. If your `autoloop.toml` sets `triage_labels`, add `"external"` to that list, or triage will still pick those issues up. Batch `implement` runs skip the label without any setting.
- **Pull requests from forks:** if the cleanup workflow has a `review-queue` job, add the `if:` condition shown under v0.21.0 below. Without it, the job fails on every pull request from a fork.

Four things change without any setting:

- `implement` doesn't build an issue that someone else's open pull request already closes, or when GitHub can't say. A batch run moves on to the next issue; `--issue N` stops, and `--ignore-open-prs` overrides that.
- `Depends on:`, `**Files:**` and `Spec:` lines inside code blocks are treated as examples and ignored, and so is a `Depends on:` line in inline code. Write real ones as plain text.
- `fix-pr` resolves up to 10 conflicting commits in one rebase, with one Claude call for each, so a badly conflicted PR can cost more than before.
- If you use `[mutation] mode = "changed-lines"`, each mutant's test run may use at most 4096 MB. Raise `mutation.memory_limit` if your test suite needs more, because a mutant over the limit counts as killed. `0` turns the limit off.

**Upgrading to v0.25.0 from an earlier release:** three things change without any setting. The default `impl_model` is now `claude-opus-5-6`, and `review_model` follows it; a repo whose `autoloop.toml` or `AUTOLOOP_IMPL_MODEL` names a model keeps that one. Update the `claude` CLI first (tested on v2.1.358). `max_pr_review_rounds` now counts fixes, with a closing review after the last one, so the default of 3 allows 3 fixes and 4 reviews instead of 2 and 3; set it to 2 to keep the old limit. `0` or a negative number is refused. If you use `auto_merge`, a PR now merges only when its last review passed and neither it nor its issue is labelled `needs-human`; list any other blocking labels in `auto_merge_block_labels`.

**Upgrading to v0.24.0 from an earlier release:** add `"Bash(git rm *)"` to `permissions.allow` in each repo's `.claude/settings.json` and merge it to the default branch. Implement agents can now delete files that a change makes empty, and `autoloop init` adds the rule to new repos, but `init` never rewrites an existing settings file. Implement reads that file from `origin/<default branch>`, so a local edit has no effect, and `autoloop doctor` warns until the rule is there. Three behaviour changes: a batch `implement` run now tries each issue at most once and counts failures toward `--max-issues`, and it skips ready issues labelled `needs-human` or `needs-design`. The in-build review now uses `review_model` and `diff_truncation` instead of `impl_model` and a fixed 8,000-character diff, so set `review_model` if you want a cheaper reviewer. Triage now sees every tracked file (`git ls-files`); set `tree_paths` to narrow it. Repos whose default branch is not `main` work without setup when `origin/HEAD` is set; otherwise set `default_branch`. `autoloop doctor` shows which branch it resolved.

**Upgrading to v0.23.0 from an earlier release:** no manual steps. The new settings are opt-in: `[mutation] mode = "changed-lines"` turns on the changed-lines mutation stage (report-only while `threshold` is `0`), and `context_paths` lets issues pull in committed spec sections with `Spec: <path>#<section>` lines. Implement now compares branches with their merge base on `origin/main`, so a local `main` that is behind no longer leaks other merged changes into its checks.

**Upgrading to v0.22.0 from an earlier release:** `autoloop init` now denies `Bash(git push*)`, `Bash(gh *)` and `Bash(git reset*)` in `.claude/settings.json`, because AutoLoop pushes and opens PRs itself and the agent should never do either. `init` never rewrites an existing settings file, so in a repo set up earlier, add those three entries to `permissions.deny` by hand. If your code doesn't live under `src/<app>/`, set `[eval] module_prefixes` (for example `["lib/", "deploy/"]`) to get per-module stats in `EVAL.md`; v0.21.0 ignored this setting.

**Upgrading to v0.21.0 from an earlier release:** after reinstalling, update each repo's cleanup workflow. `autoloop init` never rewrites an existing `.github/workflows/autoloop-cleanup.yml`, so to keep the Review Queue issue current between `autoloop implement` runs, add the `review-queue` job by hand. Without it, the queue still refreshes at the end of every implement run. Copy the `on:` triggers and the `review-queue` job from `WORKFLOW_TEMPLATE` in `src/autoloop/init.py`:

- Add the `pull_request` types `opened`, `reopened`, `synchronize`, `edited`, `ready_for_review` and `converted_to_draft` next to `closed`, and add `workflow_dispatch`. The existing jobs keep their `merged == true` condition, so the extra types don't change what they do.
- To refresh when CI finishes, add a `workflow_run` trigger with your CI workflow's name and `types: [completed]`.
- Keep the job named `review-queue`. `autoloop review-queue` ignores the check run with that name when it computes CI state.
- If the repo accepts pull requests from forks, the job needs the `if:` condition below. A job copied from an earlier release doesn't have it, and `init` won't add it. GitHub gives fork pull requests a read-only token, so without the condition the job fails on every one of them. Don't switch to `pull_request_target` or widen `permissions:` instead: either could give outside pull requests write access to the repo.

  ```yaml
  if: github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository
  ```

### For contributors

```bash
git clone https://github.com/Sanctum-Origo-Systems/autoloop.git
cd autoloop
uv sync
uv run autoloop version
```

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) first, and comment on an issue before you start work on it. For anything else, reach out to andywidjaja@gmail.com.

## Quick Start (Local Mode)

### 1. Set up your repo

```bash
cd ~/my-project
autoloop setup
```

Setup reads the repo's files on its default branch, shows what it found and what agents will be allowed to do, and asks before it changes anything:

```
Found
  repo            example/fox      from the origin remote
  default branch  main
  test command    npm test         from package.json
  lint command    npm run lint     from package.json
  test files      src/**/*.test.*  matches 12 now

Agents will be allowed to edit and delete files, commit, switch branches and run the two commands above.
They can't push, call GitHub, reset or force-delete.
...
Open a pull request with this setup? [Y/n]
```

After a yes, it creates the labels and the pinned Review Queue issue on GitHub and opens a pull request from `chore/autoloop-setup`. It then runs `autoloop doctor`'s checks and your test command once. Your checkout and the default branch stay as they are. **Merge the pull request and run `git pull`**, because autoloop reads its files from there.

| File | Purpose |
|------|---------|
| `autoloop.toml` | Pipeline configuration (models, timeouts, test and lint commands) |
| `.claude/settings.json` | What agents may and may not do. If you have one, setup only adds what is missing and leaves out anything you blocked |
| `.github/workflows/autoloop-cleanup.yml` | CI workflow that cleans labels and auto-closes parent issues on merge, and refreshes the Review Queue issue when a PR changes |
| `.gitignore` | Adds `autoloop/run_history.jsonl` and `.autoloop.lock` |

Setup asks if it finds no test command or more than one. It looks for a `test` script in `package.json`, pytest in `pyproject.toml`, a `test` target in a `Makefile`, `Cargo.toml` and `go.mod`. These flags answer for it:

| Flag | Meaning |
|------|---------|
| `--verify-cmd` | Command that runs your tests |
| `--lint-cmd` | Lint command (`""` for none) |
| `--test-pattern` | Glob that matches test files, e.g. `"*/tests/*"`. In it, `*` also matches `/`. Empty disables the test-file and mutation gates |
| `--repo` | GitHub `owner/repo`, if it can't be read from the `origin` remote |
| `--reviewer` | GitHub username to assign PRs to |
| `--dry-run` | Show the plan and stop |
| `--yes` | Never ask. If something is unclear, setup changes nothing and exits with code 2 |

If the push is refused because your GitHub token can't change workflows, run `gh auth refresh -s workflow` and then setup again.

**`autoloop init`** writes the same files into the current folder instead, without detecting anything, committing or opening a pull request. Use it before the repo is on GitHub, or in scripts: `autoloop init --repo owner/repo --verify-cmd "pytest"`. It must run in the root of a clone whose `origin` is `--repo`, unless you pass `--force`.

Operational data (`run_history.jsonl`, `jev_decisions.jsonl`) is stored outside the repo tree in `~/.autoloop/<id>/`, keyed by git remote URL. This keeps operational data out of your working tree and supports multiple repos on the same machine. Daily eval snapshots are stored in `~/.autoloop/<id>/eval_snapshots/`. Only published snapshots are committed to `autoloop/eval_snapshots/` together with `EVAL.md` (via PRs with `--publish --pr`). `eval --publish` compares against the last published snapshot and publishes only on a material change, so a no-change run leaves the working tree clean. Add `--force` to publish anyway, e.g. to roll out a fix to how metrics are calculated or formatted. If `chore/eval-<date>` already has an open PR, `--pr` adds the new commit to that PR. A stale local branch (merged, or with a merged or closed PR) is replaced. Any other existing branch gets a suffix (`-2`, `-3`, …). If publishing fails, `EVAL.md` and the snapshot are restored on `main`.

### Local Mode Notes

- `autoloop setup` adds the required `.claude/settings.json` permissions.
- Session detection guards all commands that launch `claude -p`. If a conflict
  is detected, autoloop exits with a message. Launch your Claude Code session
  from the parent folder, or enable [worktree isolation](#worktree-isolation).

### 2. Verify your environment

```bash
autoloop doctor
```

Checks that everything is set up correctly before your first run:

```
✓ autoloop.toml found and valid
✓ .claude/settings.json found
✓ claude CLI installed (v2.1.358)
✓ claude CLI authenticated
✓ gh CLI installed and authenticated
✓ No active Claude Code session conflict
✓ verify_cmd passes ("pytest" → exit 0)
✓ test_pattern = "tests/*.py"
✓ .autoloop.lock is ignored and untracked
✓ default branch main (origin/main found)
✓ origin/main:.claude/settings.json valid (12 allow rules)
✓ claude CLI supports --settings
✓ CLAUDE.md found
```

Doctor reports the default branch in use (`default_branch` from `autoloop.toml`, else `origin/HEAD`, else `main`) and fails if `origin/<branch>` does not exist. The examples here assume `main`.

Implement runs pass `origin/main:.claude/settings.json` to `claude -p` via `--settings`. Doctor fails if that file can't be read or the installed CLI lacks `--settings`, because implement runs would then have no permission rules. It warns if `permissions.allow` is empty, warns if `test_pattern` is empty (the test-file and mutation gates are then off), and warns if the repo has no `CLAUDE.md` (triage and implement prompts then say so in place of the project conventions).

`autoloop doctor --live` also runs a paid probe (off by default): it calls `claude -p` in a throwaway worktree of `origin/main` and passes if the agent can write and commit a file and its `git push` to a nonexistent remote is denied. The worktree and branch are removed afterwards, and the probe's cost is printed.

Each check reports pass or fail with a fix suggestion. Exit code 0 if all pass, 1 if any fail. Run this once after merging the setup pull request and again if implementations start failing unexpectedly.

### 3. Configure

Review `autoloop.toml` and adjust for your project. Key fields:

```toml
repo = "owner/repo"              # Your GitHub repo
verify_cmd = "pytest"             # Command that validates the implementation
lint_command = "ruff check && ruff format --check"
impl_model = "claude-opus-5-6"  # Model for implementation
triage_model = "sonnet"           # Model for triage (lighter, cheaper)
max_retries = 3                   # Retry attempts per issue
protected_paths = ["autoloop.toml"]  # Files the bot must never modify
```

### 4. Create an issue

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

You don't need to list which files to modify. Triage identifies the relevant files automatically from the issue description and codebase. Including file paths is helpful if you know them, but not required.

Issues can be any size. Triage estimates the source lines a change needs, without its tests and docs, and gives it points: 1 (under 50 lines), 2 (up to 100), 3 (up to 200), 5 (up to 400 in one coherent change) or 8 (more than that, or several changes that are each useful alone). If an issue scores above `max_story_points`, triage automatically decomposes it into ordered sub-issues with dependency tracking. Each sub-issue keeps the parent's `Spec:` lines and its labels, except labels that describe triage state (`triage_labels`, `review-queue`, and `p0` to `p3`). A sub-issue of up to 5 points is never split again.

To order issues yourself, add a `Depends on:` line to the issue body, e.g. `Depends on: #12, #15`. Write it as plain text: a line in a code block or inline code is treated as an example and ignored. Implement skips the issue until every listed issue is closed. If a dependency's state can't be read, the issue counts as blocked. A hand-written PR can carry the same line in its body, and the [Review Queue](#the-review-queue-issue) lists it as `blocked` until the dependency closes.

### 5. Triage

```bash
autoloop triage                         # triage all untriaged issues (single pass)
autoloop triage --drain                 # loop until all sub-issues are triaged
autoloop triage --drain --max-rounds 3  # custom safety limit (default: 5)
autoloop triage --issue 42              # triage a specific issue
```

By default, triage runs a single pass over untriaged issues. Use `--drain` to loop until no untriaged issues remain — this is useful when decomposition creates new sub-issues that themselves need triage. The `--max-rounds` flag sets a safety limit on drain iterations (default 5).

Triage evaluates each untriaged issue and applies a label:

| Label | Meaning |
|-------|---------|
| `ready` | Template complete, small enough to implement |
| `needs-decomposition` | Template complete but too large. Sub-issues are created automatically |
| `rejected` | Missing required fields (autoloop attempts to auto-fix and re-triage once) |
| `needs-human` | Touches protected paths or requires human judgment |

If someone outside the project is working on an issue, add the `external` label yourself. Triage and batch `implement` runs then leave the issue alone. `autoloop setup` creates the label and lists it in `triage_labels`. In a repo set up earlier, create the label and, if your `autoloop.toml` sets `triage_labels`, add `external` to that list.

### 6. Implement

```bash
autoloop implement              # implements the top ready issue
autoloop implement --issue 42   # implements a specific issue
autoloop implement --issue 42 --ignore-open-prs  # even if an open PR already closes it
autoloop implement --max-issues 5  # attempts up to 5 issues in sequence, each once
autoloop implement --auto-fix   # auto-fix PR review findings (up to max_pr_review_rounds fixes)
autoloop implement --auto-fix --max-pr-review-rounds 5  # allow up to 5 fixes
```

Batch runs skip ready issues that also carry `needs-human`, `needs-design` or `external`; remove that label to put an issue back in the queue. `--issue N` ignores labels.

Just before building an issue, implement asks GitHub whether an open PR already closes it, for example with `Fixes #42` in the PR description. Autoloop's own PR, from an `autoloop/42-…` branch in the same repo, doesn't count. Any other PR does, whether it comes from a fork or from a branch in the repo. If there is one, or if GitHub can't be asked:

- A batch run prints the reason and goes on to the next ready issue. The skipped issue keeps its labels and doesn't count toward `--max-issues` or as a failure.
- `--issue N` prints the reason and stops without changing anything on GitHub. Add `--ignore-open-prs` to skip the check and build anyway. The flag only works with `--issue`.

Each auto-fix round runs `autoloop review-pr --json` and, if the review fails, passes its findings to `autoloop fix-pr --findings-file`. Rounds count fixes: after `max_pr_review_rounds` fixes, a closing review checks the last one, so 3 rounds are at most 3 fixes and 4 reviews. If the closing review fails too, the loop labels `needs-human`. If a fix round adds no commit to the PR, the loop stops early, labels `needs-human`, and comments with the last findings.

For each issue, autoloop:
1. Creates a feature branch
2. Runs Claude to implement the changes
3. Runs your `verify_cmd` and lint checks
4. Reviews the implementation for quality
5. Retries on failure (up to `max_retries`)
6. Opens a PR with run stats (duration, cost, tokens)
7. Rebuilds the [Review Queue issue](#the-review-queue-issue), whether or not a PR was opened

### 7. Review and merge

Autoloop opens the PR but never merges it. You review and merge. That's the human gate. On merge, the CI workflow cleans up labels and auto-closes parent issues when all sub-issues are complete.

#### Merge queue (optional)

The CI workflow triggers on `merge_group` events, so it works with GitHub's merge queue. To enable it:

1. Go to **Settings > Rules > Rulesets** (or **Settings > Branches** for classic branch protection)
2. Enable **Require merge queue** on your target branch
3. Under **Required status checks**, add the `test` job from the CI workflow
4. PRs will be queued, rebased, and CI-verified before merging

#### The Review Queue issue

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

### 8. Fix broken PRs

```bash
autoloop fix-pr 42
```

Detects and fixes:
- **Stale base**: rebases on main
- **Merge conflicts**: rebases, Claude resolves each conflicting commit in turn (at most 10). If a resolution leaves conflict markers or changes a file that wasn't conflicted, the rebase is aborted and the PR comment names the commit and its files
- **Lint failures**: runs ruff fix/format, falls back to Claude
- **Test failures**: Claude fixes the code, re-verifies

Pass `--findings-file PATH` to hand Claude a file of review findings. Claude addresses them even when the PR is up to date and its checks pass. Without the flag, or with an empty file, an up-to-date PR with passing checks is left alone. A missing or unreadable file exits with an error.

```bash
autoloop fix-pr 42 --findings-file findings.md
```

### 9. Review a PR

```bash
autoloop review-pr 42
```

Runs the review stage on an existing PR without merging:
1. Checks out the PR branch
2. Runs the mutation gate (tests, lint, test-file check)
3. Runs a semantic review via Claude using the `review_model`. The prompt contains the linked issue (number, title and body), plus the PR description in its own section. If the PR has no linked issue, or the issue can't be fetched, the prompt and the PR comment both say that the acceptance criteria were not available.
4. Posts findings as a PR comment. A passing review's comment includes the reviewer's one-line summary. Every failure comment starts with the hidden marker `<!-- autoloop:review-pr-failed -->`; the auto-fix loop falls back to it for the latest review findings when `review-pr --json` returns none, and ignores Fix-PR comments.
5. Applies the `needs-human` label if either gate or review fails

The reviewer's verdict JSON is accepted bare, in a fenced code block, or after prose or code. `--json` prints the full result (success, cost, tokens and `findings`) to stdout. `--findings-json` prints only `{"success": ..., "findings": [...]}`, where `findings` is the reviewer's list of issues (`[]` when there are none). Without either flag, nothing is printed to stdout.

Use this to get automated review feedback on PRs that were opened manually or by external contributors. The command never merges — you always make the final call.

## Creating Issues from a Spec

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

## Running Unattended

Once you trust the pipeline, automate it with timers on a Linux VPS.

### With systemd timers (Linux VPS)

Create a service and timer for both triage and implement. Adjust `OnCalendar` to set the frequency:

```ini
# ~/.config/systemd/user/myapp-triage.service
[Service]
Type=oneshot
WorkingDirectory=/home/user/my-project
ExecStart=/home/user/.local/bin/autoloop triage

# ~/.config/systemd/user/myapp-triage.timer
[Timer]
OnCalendar=*-*-* 00:00:00 UTC    # once daily at midnight
Persistent=true

[Install]
WantedBy=timers.target
```

```ini
# ~/.config/systemd/user/myapp-implement.service
[Service]
Type=oneshot
WorkingDirectory=/home/user/my-project
ExecStart=/home/user/.local/bin/autoloop implement --max-issues 5
# Must outlast the whole run: up to impl_timeout per attempt, plus tests and review, for each issue
TimeoutStartSec=14400

# ~/.config/systemd/user/myapp-implement.timer
[Timer]
OnCalendar=*-*-* 02:00:00 UTC    # once daily at 2am
Persistent=true

[Install]
WantedBy=timers.target
```

Common frequencies:
- Daily: `OnCalendar=*-*-* 00:00:00 UTC`
- Every 6 hours: `OnCalendar=*-*-* 00/6:00:00 UTC`
- Every 2 hours: `OnCalendar=*-*-* 00/2:00:00 UTC`

```bash
systemctl --user daemon-reload
systemctl --user enable --now myapp-triage.timer
systemctl --user enable --now myapp-implement.timer

# Enable lingering so timers run when you're not logged in
loginctl enable-linger $USER

# Verify timers are active
systemctl --user list-timers | grep myapp
```

The `timer_prefix` in `autoloop.toml` controls which timers `autoloop status` looks for. Name your timers with your app's prefix. It doesn't have to be "autoloop":

```toml
# If your timers are named myapp-triage.timer / myapp-implement.timer:
timer_prefix = "myapp"

# Default matches autoloop-triage.timer / autoloop-implement.timer:
# timer_prefix = "autoloop"
```

This supports multiple repos on the same VPS. Each repo has its own `autoloop.toml` with a distinct prefix.

### Mobile workflow

Requires a Claude Code session running in tmux on your VPS. Start it once:

```bash
ssh your-vps
cd ~/your-project
tmux new -s claude
claude
# Detach: Ctrl+B then D
```

The session persists after you disconnect. Reconnect anytime with `tmux attach`.

Configure the autoloop MCP server by adding to your project's `.mcp.json`:

```json
{
  "mcpServers": {
    "autoloop-mcp": {
      "command": "autoloop-mcp",
      "autoApprove": ["autoloop_status", "autoloop_triage", "autoloop_implement", "autoloop_fix_pr", "autoloop_review_pr"]
    }
  }
}
```

Runs started through the MCP tools (`implement`, `triage`, `fix-pr`, `preflight`) write their stdout and stderr to `~/.autoloop/<repo-hash>/mcp-runs/<UTC timestamp>-<command>.log`; the tool's reply includes the path.

Install the MCP server on the VPS with `uv tool install "autoloop[mcp] @ git+https://github.com/Sanctum-Origo-Systems/autoloop@<tag>"`, then restart the Claude Code session.

**Enable remote control:** In the Claude Code session on the VPS, run `/login` to authenticate, then enable remote connections in settings. This allows the Claude mobile app to send messages to the VPS session.

Two mobile apps, two roles:

- **GitHub mobile app** ([iOS](https://apps.apple.com/app/github/id1477376905) / [Android](https://play.google.com/store/apps/details?id=com.github.android)): review diffs, approve, and merge PRs
- **Claude mobile app** ([iOS](https://apps.apple.com/app/claude/id6473753684) / [Android](https://play.google.com/store/apps/details?id=com.anthropic.claude)): tap **Code** at the bottom, select your VPS session from the list, and use the chat to invoke autoloop commands

Example workflow from your phone:

1. **GitHub app**: review and merge a PR
2. **Claude app**: "Implement the next ready issue". Autoloop picks the top issue and starts working
3. **Claude app**: "Check autoloop status". See progress, ready issue count, next timer
4. **Claude app**: "Fix PR 42". Rebases and resolves conflicts or failing checks

## Configuration Reference

| Field | Default | Description |
|-------|---------|-------------|
| `repo` | (required) | GitHub repo as `owner/name`. If it is missing, empty or in another form, commands stop with a message, unless `AUTOLOOP_REPO` sets it |
| `triage_model` | `sonnet` | Claude model for triage |
| `impl_model` | `claude-opus-5-6` | Claude model for implementation. Must be supported by the installed `claude` CLI (Opus 5.6 is tested on v2.1.358) |
| `review_model` | (defaults to `impl_model`) | Claude model for semantic review, both in `review-pr` and in the review during `implement`. Falls back to `impl_model` when omitted |
| `impl_timeout` | `1800` | Time limit in seconds for each run of Claude that writes, fixes or reviews code. It's a ceiling: a normal build doesn't take longer or cost more because of it |
| `triage_timeout` | `90` | Triage timeout (seconds) |
| `test_timeout` | `120` | Test command timeout (seconds) |
| `pr_reviewer` | (none) | GitHub username assigned to PRs. Without it, PRs have no assignee |
| `default_branch` | `""` (auto-detect) | Branch that PRs target and worktrees branch from (e.g. `"trunk"`). Empty (default) auto-detects it from `origin/HEAD` (`git symbolic-ref refs/remotes/origin/HEAD`), and falls back to `main` when that is unset or git fails. Run `git remote set-head origin --auto` if detection picks the wrong branch |
| `max_retries` | `3` | Retry attempts per issue |
| `max_story_points` | `5` | Issues above this are decomposed. Only source lines count towards the size, not tests or docs. Sub-issues of up to 5 points are accepted even if this is lower |
| `max_decomposition_depth` | `2` | Max nesting depth before decomposition is blocked. A sub-issue at this depth that is still too large gets `needs-human` |
| `verify_cmd` | `uv run pytest` | Command to validate implementation |
| `lint_command` | `uv run ruff check && uv run ruff format --check` | Lint check command |
| `timer_prefix` | `autoloop` | Systemd timer prefix for status detection (use your app name, e.g. `myapp`) |
| `protected_paths` | `["autoloop/"]` | Paths the bot must never modify |
| `context_paths` | `[]` (list of strings) | Repo-relative files, directories, or globs (e.g. `["docs/specs/*.md"]`) that `path#section` context references may read. Issue lines like `Spec: docs/specs/01.md#admission` add that section to the triage and implement prompts. Empty (default) allows none: implement warns on every reference, and triage ignores `Spec:` lines |
| `context_truncation` | `4000` (int) | Character budget for referenced spec sections in the triage and implement prompts, shared across all `Spec:` references and separate from `spec_truncation`. Longer sections are cut to fit |
| `diff_truncation` | `8000` (int) | Character limit for the diff in the semantic review prompt (`review-pr` and the review during `implement`). A longer diff is cut, and the prompt says so |
| `tree_paths` | `[]` (list of strings) | Repo-relative folders or files (e.g. `["app/", "lib/"]`) that limit the project tree shown to triage. The tree lists tracked files from `git ls-files`, sorted, and is cut at `tree_truncation` characters with a "N more files not shown" line. Empty (default) lists the whole repo. Outside a git repo, triage falls back to the `.py` files under `src/` and `tests/` and ignores this setting |
| `test_gate_skip_types` | `["refactor", "docs", "chore"]` | Issue types that skip the "must add test files" verification check |
| `test_integrity_guard` | `false` | Opt-in guard that flags pull requests that weaken tests. See [Test guard](#test-guard) |
| `test_integrity_patterns` | `["pytest.mark.skip", "pytest.mark.xfail"]` | Text in added test lines that the [test guard](#test-guard) flags |
| `auto_merge` | `false` | Opt-in unsupervised merging. When `true`, a PR is merged without human review if its last review passed, it passes the auto-merge gate and CI, and neither it nor its issue has a blocking label (`needs-human`, plus any in `auto_merge_block_labels`). See [Graduated Autonomy](#graduated-autonomy) |
| `auto_merge_block_labels` | `[]` (list of strings) | Extra labels that block auto-merge when they are on the issue or the PR (e.g. `["needs-owner-review"]`). `needs-human` always blocks, even if it isn't listed here |
| `auto_merge_edit_rate_threshold` | `0.05` | Maximum human edit rate for auto-merge eligibility (edit_rate must be strictly below this) |
| `auto_merge_success_threshold` | `0.90` | Minimum first-attempt success rate for auto-merge eligibility (success_rate must be strictly above this) |
| `auto_merge_volume_floor` | `10` | Minimum merged-clean PRs required before auto-merge can activate |
| `auto_merge_promotion_level` | `"module"` | `"repo"` evaluates aggregate repo metrics; `"module"` evaluates each module independently |
| `eval_min_n` | `20` | Minimum sample size for a headline rate in EVAL.md. Rates with fewer samples render as "insufficient data" instead of a percentage |
| `eval.fixup_window_days` | `7` | Days after an autoloop PR merges during which a later non-autoloop PR touching the same files counts as a fixup (release and eval-report PRs never count) |
| `eval.module_prefixes` | `[]` | Path prefixes that define modules for per-module metrics and module-level auto-merge promotion (e.g. `["api/", "worker/", "shared/"]`). The longest matching prefix wins and files matching none count as `other`. Empty auto-detects `src/<app>/` modules |
| `eval.fixup_ignore` | `[]` | Glob patterns for shared files (e.g. `["docs/**", "*.lock"]`) that never count as fixups, in addition to the built-in ignore list |
| `max_pr_review_rounds` | `3` | Max fixes when `--auto-fix` is used, each after a failed PR review. The last fix is reviewed too, so N allows up to N fixes and N + 1 reviews. Must be at least 1 |
| `implement.isolation` | `"off"` | `"off"` — run in project directory (default). `"worktree"` — run in a persistent git worktree. See [Worktree Isolation](#worktree-isolation) |
| `mutation.mode` | `""` | Empty (default) disables the changed-lines mutation stage. `"changed-lines"` (the only non-empty mode) mutates lines changed by the PR after the revert check passes. It needs a non-empty `test_pattern`. Surviving and timed-out mutants and skipped (non-Python or unparsable) files are posted in the PR review comment. With `--auto-fix`, a retry after a threshold failure is asked to add a test that kills each survivor. See [Changed-Lines Mutation](#changed-lines-mutation) |
| `mutation.test_cmd` | `""` | Test command run against each mutant. Empty falls back to `verify_cmd` |
| `mutation.max_mutants` | `20` | Maximum number of mutants generated per run |
| `mutation.timeout` | `120` | Timeout (seconds) for each mutant's test run, and for the run on the unmutated code before them. A mutant over the limit is reported as timed out, neither killed nor survived. Set it to about three times what the tests normally take. See [Changed-Lines Mutation](#changed-lines-mutation) |
| `mutation.memory_limit` | `4096` | Memory limit (MB) for each mutant's test run, applied to the combined memory of its process group. A mutant over the limit is stopped, counts as killed, and is named in the output. `0` turns the limit off; negative values are refused. Memory is polled about every 0.1 seconds, so it can overshoot the limit between polls, and by more on a busy machine, where each reading takes longer. A process that starts its own session is not counted |
| `mutation.workers` | `1` | Number of mutants to test at the same time. Must be an integer of 1 or more; anything else (e.g. `0`, `"4"`, `2.0`, `true`) is refused. Above 1, `mutation.memory_limit` must not be `0`. Fewer workers start if there are few mutants or too little memory, or if the tests can't safely run side by side; the output then says why. See [Changed-Lines Mutation](#changed-lines-mutation) |
| `mutation.threshold` | `0` | Minimum mutation score (percent of mutants killed, leaving out timed-out ones) required to pass. Above `0`, a result that is not scored fails too. `0` is report-only: the score is reported but never fails the run |
| `upgrade.skip` | `[]` (list of strings) | Steps that `autoloop upgrade` never runs in this repo (e.g. `["git-rm-rule"]`). Read from the default branch. An unknown name is an error that lists the valid ones. See [Upgrading](#upgrading) |
| `triage_labels` | `["ready", "rejected", ...]` | Labels that indicate an issue has been triaged |

All fields can be overridden by environment variables (e.g. `AUTOLOOP_IMPL_MODEL`, `AUTOLOOP_TIMEOUT`).

## Changed-Lines Mutation

With `[mutation] mode = "changed-lines"`, implement makes small changes (mutants) to the lines a PR changed and runs the tests against each one. A good test suite notices them. Each mutant has one of three outcomes:

- **Killed:** the tests failed, or the run was stopped for going over `mutation.memory_limit`.
- **Survived:** the tests passed, so nothing checks that line closely enough.
- **Timed out:** the tests didn't finish within `mutation.timeout`. This is neither killed nor survived, because a slow machine gives the same result as an endless loop.

The kill rate is `killed / (killed + survived)`. Timed-out mutants are listed separately and don't change it.

**When a result is not scored.** The tests first run once on the unmutated code, with the same timeout and memory limit. The result is not scored, and no kill rate is shown, when:

- that first run fails, times out or goes over the memory limit (no mutant runs then), or
- at least 2 mutants timed out and they are more than a quarter of the mutants that ran.

With `mutation.threshold` above `0`, a result that is not scored fails the gate. Implement then posts the reason on the issue and labels it `needs-human` without another attempt, because new code can't fix a timeout setting. With `threshold = 0` the build continues, and the PR comment says why the result was not scored. A single timed-out mutant never fails a build.

**Choosing `mutation.timeout`.** Use about three times what `mutation.test_cmd` (or `verify_cmd`) takes on the machine that runs AutoLoop. If the first run takes more than half of the timeout, a warning gives the measured time and a value to set. A much higher value only makes mutants with an endless loop take longer.

**Choosing `mutation.workers`.** With the default of `1`, mutants run one after the other. A higher value tests several at once, each worker in its own temporary copy of the repo. The results are meant to be the same, only faster. Start with `2`. Go up to the number of CPU cores divided by the number of cores one test run keeps busy: for tests that use a single core on an 8-core machine, that is at most `8`. If tests already use all cores (e.g. `pytest -n auto`), keep `1`. Before the first mutant, there are two extra rounds of test runs, so a few quick mutants gain little.

Copies hold tracked and untracked files, but no ignored ones such as `.venv/` or `.env`. The test command must work without those, or one worker is used.

*Memory.* All workers together stay within 75% of the available memory on Linux, or 50% of the physical memory elsewhere. AutoLoop starts at most that amount divided by `mutation.memory_limit` workers. With the default limit of 4096 MB, 2 workers need about 11 GB available on Linux. If fewer workers start than you asked for, set `mutation.memory_limit` closer to what your tests need. A container's own memory limit is not taken into account, so choose a lower value there. Each worker also needs at least 2 mutants.

*Checks.* Before any mutant runs in a copy, AutoLoop checks that:

- the unmutated tests pass in all copies at the same time, each within twice `mutation.timeout` and within `mutation.memory_limit`;
- the tests load each mutated file from their own copy, and only from there. With an editable install, for example, they may load it from the original repo, or a command they start may do so. Mutants in such files run one at a time in the repo itself, and the output names the files;
- the tests fail when the mutated files are broken on purpose.

If the first or last check fails, one worker is used and the output says why. A mutant that times out next to others is run again alone, and only that second result counts.

These checks can't notice a script that the tests run straight from the original repo by its full path. They also can't catch tests that clash only now and then, for example over a fixed port or a shared file or database. Such a clash can make a test fail and count a mutant as killed that should have survived. If kill rates differ between runs, or if your tests share anything outside the repo, use `mutation.workers = 1`.

**Upgrading from v0.27.0 or earlier:** kill rates can drop, because timeouts no longer count as kills. If a `mutation.threshold` that used to pass now fails, check the timed-out mutants and the timeout first.

## Worktree Isolation

By default, autoloop runs in your project directory. When worktree isolation is enabled, implement, review-pr, and fix-pr operate in a persistent git worktree at `~/.autoloop/<id>/worktrees/<branch>`, leaving your working tree untouched.

```toml
[implement]
isolation = "worktree"
```

Benefits:
- No session conflicts — autoloop and your interactive Claude Code session can run simultaneously
- Untracked local files (e.g. `CLAUDE.local.md`) don't leak into the builder's context
- Dependencies (`.venv`, `node_modules`) persist across runs — no reinstall per issue

The worktree is reset to a clean branch from `origin/main` before each issue. Session detection is skipped for commands that use the worktree since they never touch your tree.

With isolation on, implement's agent, verification, push and PR creation all run in the worktree, and the main checkout stays on `main` for the whole run. (It is still reset to a clean, up-to-date `main` at the start of each issue, so local `main` matches `origin/main` for branch comparisons.) `autoloop doctor` does a dry-run resolution of implement's working directory and fails if it is not under the worktree directory.

Start with `isolation = "off"` (default). Enable on one repo to validate, then default on once first-attempt rates hold.

## Graduated Autonomy

The auto-merge gate controls when autoloop earns the right to merge PRs without human review. It evaluates three metrics against configurable thresholds:

| Metric | Config Field | Default | Condition |
|--------|-------------|---------|-----------|
| First-attempt success rate | `auto_merge_success_threshold` | `0.90` | Must be strictly above |
| Human edit rate | `auto_merge_edit_rate_threshold` | `0.05` | Must be strictly below |
| Clean merge volume | `auto_merge_volume_floor` | `10` | Must be at or above |

Qualifying metrics are not enough on their own. Each PR must also meet these conditions:

- **Its last review passed.** With `--auto-fix`, a PR that fails review and passes after a fix can still merge. One that never passes is not merged (decision `skipped-review` in the run log).
- **No blocking label** is on the issue or the PR. `needs-human` always blocks, and `auto_merge_block_labels` adds more. Labels are read after CI finishes, just before merging, so one added while CI runs still counts. If they can't be read, the PR is not merged. Both cases are logged as `skipped-label`.
- **Its head is still the reviewed commit.** A commit pushed after the review stops the merge.

```toml
auto_merge = true
auto_merge_block_labels = ["needs-owner-review"]
```

**Promotion levels** (`auto_merge_promotion_level`):

- `"module"` (default): Each module is evaluated independently against the thresholds. A module must build its own track record before auto-merge activates for it. Best for repos with enough PR volume that per-module counts reach the volume floor.
- `"repo"`: All modules are evaluated together using aggregate repo-wide metrics. The gate shows a single repo-level verdict. Best for repos with low volume where per-module counts may never reach the volume floor.

**Example: high-volume repo (module-level, strict thresholds)**
```toml
auto_merge_success_threshold = 0.95
auto_merge_volume_floor = 20
auto_merge_edit_rate_threshold = 0.03
auto_merge_promotion_level = "module"
```

**Example: low-volume repo (repo-level, lower volume floor)**
```toml
auto_merge_success_threshold = 0.90
auto_merge_volume_floor = 5
auto_merge_edit_rate_threshold = 0.05
auto_merge_promotion_level = "repo"
```

### Test guard

With `test_integrity_guard = true`, `implement` checks that a pull request doesn't make the tests weaker to get them to pass. It looks at every changed file that matches `test_pattern`, and always at `conftest.py`. Functions in changed Python test files are compared between the merge base and the branch using `ast`; nothing is run.

**Violations** weaken a test, or may do so. The issue and the PR get `needs-human`, and auto-merge is skipped (`skipped-integrity` in the run log). **Changes** keep every check and block nothing. A PR comment lists up to 40 of each, with the test and the reason; the console log has all of them.

| Edit | Result |
|---|---|
| Test deleted, or no longer collected because of its name, class or file | violation |
| Assertion, `raises` block or `assert_…()` call removed, changed, or moved under a condition, loop, `try` or early `return` | violation |
| Expected value replaced by a name or any other expression (`== 0` becomes `== want.code`), because the guard can't tell whether it holds the right value | violation |
| `parametrize` case or fixture `params` value removed or changed | violation |
| Test skipped, marked `xfail`, or given a decorator the guard doesn't know | violation |
| The checked function patched, a name used in a check set differently, or code outside a test that changes an object or can stop the file | violation |
| Test renamed, with every check kept | change |
| Parameters, decorators or setup changed, with every check kept. This includes removing a whole `parametrize` mark whose values no check uses | change |
| Expected dict that gained keys, with every old value kept | change |

- **Same name:** every old assertion must still be there, in the same order and under the same conditions.
- **Name gone:** it counts as a rename only if exactly one new test in the same file has the same parameters, decorators and body, apart from added assertions and expected dicts that gained keys. Otherwise it is a deletion.
- **Helpers:** functions with assertions follow the same rules as tests.
- **From the diff:** text from `test_integrity_patterns` and broad `except` handlers in added lines are always violations. Test files that aren't Python, or don't parse, get a line-based scan of their diff, and one that no longer parses is also a violation.
- **In doubt, it flags.** Anything the guard can't decide is a violation.

It can't judge whether changed setup still tests the right thing, such as an easier input or a fake built in another file. That's why those edits are listed: read them in the comment.

## Experimental: Decision Model (Jev)

**[View the shadow report (JEV.md)](JEV.md)** — agreement rates, confidence distribution by action zone, calibration with suggested band edges and a baseline, and whether Jev is ready to act.

Jev is an off-by-default probabilistic decision model that can shadow autoloop's triage and auto-merge decisions. In shadow mode it evaluates every decision point alongside the existing pipeline, logs its observations to `~/.autoloop/<id>/jev_decisions.jsonl` (via the `jev_log` module, the same data dir as `run_history.jsonl`; auto-merge decisions made in a worktree are logged there too), and changes nothing — no behavior is affected unless you explicitly opt in. If you don't use Jev, skip this section entirely.

**Prerequisites:** An [OpenRouter](https://openrouter.ai/) API key with access to the Decisions API. Set the key in the environment variable named by `api_key_env` (default: `OPENROUTER_API_KEY`).

**Config** — add a `[jev]` block to `autoloop.toml`:

| Field | Default | Description |
|-------|---------|-------------|
| `mode` | `"off"` | `"off"` — disabled (default). `"shadow"` — evaluate and log, no behavior change. `"gate"` — reserved for future use, not yet implemented |
| `api_key_env` | `"OPENROUTER_API_KEY"` | Environment variable holding the OpenRouter API key |
| `model` | `"typesafe/jev-1.13"` | Model to use for Jev evaluation requests |
| `timeout_seconds` | `10` | HTTP timeout for Jev evaluation requests |
| `gate_low` | `0.15` | Lower bound of the uncertain-probability band (probabilities inside the band trigger fallback) |
| `gate_high` | `0.85` | Upper bound of the uncertain-probability band |

`mode` can also be set via the `JEV_MODE` environment variable.

**Per-probability bands** — `[jev.bands.<point>.<probability>]` overrides the band for one probability at one decision point. Both keys are optional: `low` and `high`. An edge you don't set falls back to `gate_low`/`gate_high`.

| Point | Probabilities |
|-------|---------------|
| `triage` | `well_formed`, `needs_decomposition` |
| `auto-merge` | `meets_acceptance_criteria` |

The built-in default sets one override, `triage.needs_decomposition.low = 0.35`. Every other probability uses the shared `gate_low`/`gate_high` band. If you set a probability's table in TOML, it replaces that default. An empty `[jev.bands.triage.needs_decomposition]` table restores the shared band. If a point or probability name is not in the table above, loading the config fails with an error that names the key.

```toml
[jev.bands.triage.needs_decomposition]
low = 0.35            # default; high falls back to gate_high

[jev.bands.auto-merge.meets_acceptance_criteria]
high = 0.90           # low falls back to gate_low
```

Each shadow record stores the band each probability was judged against, as `jev_call.band.<probability> = {low, high}`.

`autoloop jev-report` prints the report to stdout and leaves the working tree untouched; `--output PATH` writes it to `PATH` instead. Only `--publish` writes `JEV.md` into the repo. The report shows the verdict and charts first, then the tables, with every rate next to its `n` and live and backfilled decisions reported separately. Each row is counted as confident or uncertain, and placed in an action zone, using the band stored with it. Older rows without a stored band keep their logged fallback flag, and their action zone comes from the probability's configured band (`[jev.bands.<point>.<probability>]`, else `gate_low`/`gate_high`). Auto-merge stats and calibration count one row per change: `implement` logs a row before the PR exists and `review-pr` logs another for the same change, so the report keeps only the latest row per PR. A row without a PR counts toward the next PR logged for its issue; if no PR row follows it, it counts once for its issue. The log itself is unchanged. The **Band:** line at the top lists the shared band and each per-probability override, e.g. `0.15–0.85 (from config); triage.needs_decomposition: 0.35–0.85`. Zone labels and the legend show the edges used for each probability. `jev-report --publish [--pr]` skips the commit (no branch, no PR) when the new `JEV.md` matches the copy on `main` apart from the generated-at line. Once `--pr` opens a new report PR, it closes the other open `chore/jev-report-*` PRs with the comment `Superseded by #<new>.` and leaves their branches in place. A newer report already contains everything in an older one.

**Calibration** — for each decision point and probability (`triage.well_formed`, `triage.needs_decomposition`, `auto-merge.meets_acceptance_criteria`), `JEV.md` shows live decisions in bins (0–0.15, 0.15–0.35, 0.35–0.5, 0.5–0.65, 0.65–0.85, 0.85–1) with `n` and the share where the incumbent's verdict was the positive outcome. Below each table:

- **Band:** the probability's configured band. Shown only when the probabilities don't all use the same band.
- **Suggested band edges:** the widest low and high edge where Jev matched the incumbent on at least 95% of calls with at least 30 calls behind it, or "not enough data" / "no edge reaches 95%". Use these to set `gate_low`/`gate_high`, or a per-probability band, from your own data instead of guessing.
- **Baseline:** the agreement rate of always picking the incumbent's most common verdict (for example "always approve: 90%, n=61"), next to Jev's own. If Jev doesn't beat the baseline, it isn't adding information.

The bins, the 95% threshold and the 30-call minimum are constants in `jev_report.py`. The incumbent's verdict is the yardstick, not ground truth.

Because the incumbent's verdict isn't ground truth, `auto-merge.meets_acceptance_criteria` is also checked against two more yardsticks. Each one that has data adds a column to the table (share and `n` per bin), and each gets its own **Baseline (…)** line next to Jev's agreement with it:

- **final outcome:** the share of PRs that merged rather than closed unmerged, read from the row's `final_outcome` (`merged` / `closed_unmerged`). The baseline is "always merge" or "always close".
- **7-day human edit:** the share of PRs with no human edit within 7 days of merging, read from `run_history.jsonl` rows that carry `pr_number`, `merged_at` and `human_edits` (a list of edit timestamps, empty when nobody edited the PR). Edits after the 7 days don't count. The baseline is "always unedited" or "always edited".

Only live rows count. Rows with a missing or unknown outcome are left out of that yardstick's `n` rather than counted as negative. A yardstick with no data shows a "no data" note with the reason (for example "no run history") instead of a column.

**Backfill** — `scripts/backfill_jev.py` fills gaps in the decision log from GitHub history. Records are append-only, tagged `backfill: true`, and reported separately from live decisions:

```bash
# Triage (default): issues whose logged Jev triage call failed with HTTP 403/400
uv run python scripts/backfill_jev.py --dry-run   # list issues, no Jev calls
OPENROUTER_API_KEY=<key> uv run python scripts/backfill_jev.py

# Auto-merge: closed or merged autoloop/<issue>-… PRs with no recorded decision
uv run python scripts/backfill_jev.py --point auto-merge --dry-run   # list PRs and skip counts, no Jev calls
uv run python scripts/backfill_jev.py --point auto-merge             # call Jev in shadow mode, append records
```

The commands above backfill autoloop's own repo. For another repo, run the script with that repo's checkout as the working directory (config and data dir come from it, keyed by its git remote) and a Python that has autoloop installed, for example `~/.local/share/uv/tools/autoloop/bin/python /path/to/autoloop/scripts/backfill_jev.py --point auto-merge --dry-run`. Both modes read and append the same decision log in the data dir (`~/.autoloop/<id>/jev_decisions.jsonl`), never the old repo-local `autoloop/jev_decisions.jsonl`. Triage mode fetches each issue's current text from the working directory's repo and skips any issue that already has a triage record tagged `backfill: true`, even one that fell back, so reruns add nothing; `--dry-run` writes nothing. Each auto-merge record keeps the incumbent's review verdict, whether the PR was merged or closed (`final_outcome`), and `timestamp` set to the PR's creation time. Jev sees the current issue text and the PR's first-commit diff (`backfill_inputs`), which is less than it would have seen live, so backfilled confidence runs lower: judge Jev on live rows. Reruns skip PRs that are already recorded, and a PR whose Jev call fails is left unrecorded so the next run retries it.

## Commands

| Command | Description |
|---------|-------------|
| `autoloop setup` | Add autoloop to this repo: detect the test command and the rest, ask, and open a pull request |
| `autoloop init` | Write autoloop's files into this folder, without opening a pull request |
| `autoloop doctor` | Verify environment and configuration (`--live` adds a paid permission probe) |
| `autoloop plan` | Create issues from a spec file |
| `autoloop triage` | Triage untriaged issues |
| `autoloop implement` | Implement top ready issue, unless an open PR already closes it (`--issue N --ignore-open-prs` skips that check) |
| `autoloop fix-pr` | Fix a PR (rebase, resolve conflicts, fix checks). `--findings-file PATH` also has Claude address review findings, even when checks pass |
| `autoloop review-pr` | Review a PR (mutation gate + semantic review, no merge) |
| `autoloop status` | Show last run, ready issues, timers |
| `autoloop auto-close-parent` | Close parent when all sub-issues done |
| `autoloop review-queue` | Rebuild the Review Queue issue from live PR state. Needs only `gh` access, no Claude session. The cleanup workflow runs it when a PR or its CI changes |
| `autoloop prune` | Remove worktrees and local `autoloop/*` branches whose PRs are merged or closed; keeps dirty worktrees, open PRs, and unmerged commits (listed for human review). `autoloop implement` runs prune at the start of each run, and autoloop removes a worktree right after it auto-merges that PR. `--dry-run` reports what would be removed without removing anything |
| `autoloop upgrade` | Preview the changes this repo's files need for the installed autoloop version, then ask whether to open a pull request with them from `chore/autoloop-upgrade`. `--yes` doesn't ask; `--dry-run` only previews. See [Upgrading](#upgrading) |
| `autoloop eval` | Performance tracking: snapshots, trends, per-module breakdown (zero LLM cost) |
| `autoloop jev-report` | Print the JEV report from the Jev shadow log: agreement, action zones, calibration, baseline (`--output PATH` writes it to a file; `--publish [--pr]` writes `JEV.md` and commits it or opens a PR) |
| `autoloop version` | Print installed version |

## License

Apache 2.0

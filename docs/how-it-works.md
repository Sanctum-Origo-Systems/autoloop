# How it works

You write a GitHub issue. autoloop builds it and opens a pull request (PR). You review the PR and merge it.

```
Issue --> Triage --> Implement --> Review PR
                                      |
                                 Pass? --> PR ready for human merge
                                 Fail? --> Fix PR --> Review again (up to 3 rounds)
                                              |
                                 Exhausted? --> needs-human label
```

## Triage

Triage reads each new issue and decides whether it's clear enough and small enough to build. It puts a [label](review-queue.md#labels) on the issue, and splits one that's too big.

```bash
autoloop triage                         # triage all untriaged issues (single pass)
autoloop triage --drain                 # loop until all sub-issues are triaged
autoloop triage --drain --max-rounds 3  # custom safety limit (default: 5)
autoloop triage --issue 42              # triage a specific issue
```

By default, triage runs a single pass over untriaged issues. Use `--drain` to loop until no untriaged issues remain — this is useful when decomposition creates new sub-issues that themselves need triage. The `--max-rounds` flag sets a safety limit on drain iterations (default 5).

### Open questions

Before an issue becomes `ready`, triage also looks for three gaps in its text:

1. It contradicts a section of a spec it links to with a `Spec:` line. This needs [`context_paths`](settings.md).
2. It lists the files to change, but leaves out one that has to change too.
3. It deletes, overwrites, publishes or migrates something, and doesn't say what happens when a step fails.

If there is such a gap, the issue gets a comment "Open questions", which quotes the line each question is about, and the label `question`. Nothing waits for you: the issue is still `ready`, and without an answer the agent decides itself. To decide yourself, edit the issue or answer in a comment, then take the label off.

Triage asks once for each version of the issue's text. Running it again on the same text posts nothing new and doesn't put the label back. An issue that is rejected, split or handed to a person gets no questions, and one that you label `ready` yourself doesn't go through triage.

## Implement

```bash
autoloop implement              # implements the top ready issue
autoloop implement --issue 42   # implements a specific issue
autoloop implement --issue 42 --ignore-open-prs  # even if an open PR already closes it
autoloop implement --max-issues 5  # attempts up to 5 issues in sequence, each once
autoloop implement --max-issues 5 --max-parallel 2  # the same, with up to 2 at the same time
```

For each issue, autoloop:
1. Creates a feature branch
2. Runs Claude to implement the changes
3. Runs your `verify_cmd` and lint checks
4. Reviews the implementation for quality
5. Retries on failure (up to `max_retries`)
6. Opens a PR with run stats (duration, [time of each phase](#where-the-time-goes), cost, tokens)
7. Rebuilds the [Review Queue issue](review-queue.md), whether or not a PR was opened

To build more than that, and to wait for merges in between, use [`autoloop run`](#build-until-nothing-is-left).

### Where the time goes

At the end of a build, also of a failed one, the log shows how long each phase took. All attempts are added up:

- **agent:** Claude implements the changes
- **tests:** your `verify_cmd` and lint checks
- **mutation check:** the tests run without the implementation, and with [mutants](mutation-tests.md) if you turned them on
- **review:** Claude reviews the implementation, and [attacks it](pull-requests.md#attack-risky-changes) if you turned that on and the change is risky
- **push:** the branch is pushed
- **other:** everything else, such as comments on GitHub

Together they are the duration. What happens after the PR is opened, such as `--auto-fix` rounds or waiting for CI, isn't part of it, except for the attack. The PR shows the times up to the push, and `run_history.jsonl` keeps them under `phases`.

### If a build fails

The issue gets the label `needs-human`, and a comment says what went wrong. The agent's code is kept on a local branch. Edits it hadn't committed are added as one more commit, `wip: uncommitted changes of a failed build`, without files that git ignores and without running hooks. A second comment names the branch and the commit, and gives the commands to look at them. The branch exists only on the machine that ran the build, because unreviewed code isn't pushed.

The next build of the issue starts from the default branch again. Before that, it renames the kept branch to `autoloop/42-…-failed-<commit>`, so no attempt is lost. If a pull request from that branch was merged, or is still open, and doesn't have the last commit, or if GitHub can't be asked, the name is `…-local-<commit>` instead, and the branch is never deleted. If the edits can't be committed, the comment says in which folder they are. With worktree isolation, the next build moves that folder aside. Without it, the next build puts edits to tracked files in the stash, or stops if it can't.

[`autoloop prune`](commands.md) lists these branches under "Needs human review". It deletes one when the issue is closed and the newest commit is more than 30 days old. To keep the code longer, rename the branch so that its name doesn't start with `autoloop/`. Branches that you made yourself are not deleted by this rule.

### If Claude or GitHub can't be reached

This says nothing about the issue: maybe your usage limit is reached, a login has expired, or GitHub is down. So the whole run stops. No other issue is tried, the last line of the output starts with `Run stopped:` and gives the reason, and the exit code is 1. A call that only takes too long is still treated as a failed build.

- **While an issue is built,** also if the push or the creation of the pull request fails: the issue is `ready` again, without `needs-human`, and the next run builds it again. Unfinished work isn't reviewed or pushed. It is kept like [the code of a failed build](#if-a-build-fails). If the labels can't be changed because GitHub is down, the output has the command for later. On GitLab, that is also so if the login has run out: log in again, then run the command.
- **If GitHub doesn't say whether it opened the pull request:** nothing is deleted, and the issue gets `in-review`. Look on GitHub. If there is no pull request, open one from the branch, or label the issue `ready`.
- **When this stops the same issue three times in a row,** the issue gets `needs-human`, with the reason in a comment, because the issue itself may be the cause. Any other build of the issue in between starts the count again.
- **After the pull request was opened,** with `--auto-fix`: the pull request stays as it is, and the issue keeps `in-review`. Run `autoloop review-pr` on it later.
- **When the ready issues, or the state of an issue they depend on, can't be read,** nothing more is built.

### If you stop a build

You can stop `autoloop implement` at any time with Ctrl-C, with `kill` or `systemctl stop`, or by closing the terminal. Within about 10 seconds, autoloop then:

1. ends the agent, running tests, and everything they started
2. labels the issue `ready` again, without `needs-human`, so that a later run builds it. If the pull request is already open, the issue gets `in-review` instead
3. says where the unfinished work is. Commits and edits stay there, and the next build of the issue doesn't delete them

The exit code is 130 after Ctrl-C, 143 after `kill`, and 129 if the terminal was closed. Pressing Ctrl-C again doesn't make it faster. If GitHub can't be reached, the output has the command that changes the label. Started with `nohup`, a build goes on when you close the terminal. Ctrl-Z pauses only autoloop itself, not the agent or the tests.

A program that the agent put in the background can go on if the shell that started it had already ended. `kill -9` and a power cut leave the issue `in-progress`: label it `ready` yourself.

### If someone else is already on it

Just before building an issue, implement asks GitHub whether an open PR already closes it, for example with `Fixes #42` in the PR description. Autoloop's own PR, from an `autoloop/42-…` branch in the same repo, doesn't count. Any other PR does, whether it comes from a fork or from a branch in the repo. If there is one, or if GitHub can't be asked:

- A batch run prints the reason and goes on to the next ready issue. The skipped issue keeps its labels and doesn't count toward `--max-issues` or as a failure.
- `--issue N` prints the reason and stops without changing anything on GitHub. If GitHub can't be asked, the exit code is 1. Add `--ignore-open-prs` to skip the check and build anyway. The flag only works with `--issue`.

### Ask for a design first

Put the label `design-required` on an issue, or run `autoloop implement --require-design`. autoloop then writes a design as a comment on the issue, adds `needs-design` and stops. Read the design, remove `needs-design` if you agree, and the next run builds it.

### Build several issues at the same time

`--max-parallel N` for `implement` and `run` builds up to N issues at once. The default is 1. Without `--max-issues`, `implement --max-parallel N` attempts up to N issues. It needs [worktree isolation](#worktree-isolation). Without that, autoloop says so and builds one issue at a time.

Two issues are built at the same time only if all of this is true:

- Neither depends on the other, also not through a third issue.
- Both have a section `Files to Modify` with one path per line. A path has a slash or an extension, so write `./Makefile`. A remark goes behind it in brackets or after a dash. An issue without that section, or with a line that isn't clearly a path, such as `Unknown`, is built alone.
- No path is in both lists. A folder stands for everything in it.
- Neither list has `pyproject.toml` or a lock file such as `uv.lock` or `package-lock.json`.

The issues start in the usual order. If the next one can't be built beside a running one, it waits, and so do all after it.

- **An agent can change files that aren't in the list.** If two builds that ran at the same time changed the same file, a comment on the later pull request names the other one and the file.
- **Only one mutation check runs at a time** on your machine, also if the builds are in different repos. Normal test runs don't wait for each other. Waiting counts as "other" in the [times](#where-the-time-goes), and never towards a time limit.
- **[Attack reviews](pull-requests.md#attack-risky-changes) can run at the same time.** Each has its own copy of the repo and its own `attack_timeout`.
- **Stay at 1 on a small machine.** Two agents and two test runs need about twice the memory. If one run of your tests already uses all processor cores, two at once can be slow enough to reach `test_timeout`.
- **Output:** each line of a build starts with the number of its issue, for example `#42 | `. `autoloop status` shows all builds.
- **If Claude or GitHub can't be reached in one build,** no other one starts, and those that are running finish.
- **Ctrl-C and `kill`** end all builds in the same way as [a single one](#if-you-stop-a-build). A build can't ask you for a password, so `git push` has to work without one.
- **After `kill -9` of autoloop itself,** its builds go on and finish. Until then, `implement` and `run` start nothing in this checkout and name the builds. If only one build is killed, for example because the memory is full, autoloop ends its agent and tests, labels the issue `ready` again and counts the build as failed. The other builds go on.

#### Two pull requests that only fail together

Two pull requests can each pass their tests and still break the default branch once both are merged, even if they share no file. This isn't special to parallel builds: it can happen with any two open pull requests. GitHub can prevent it. In the rules for your default branch, require the status checks to pass, and require branches to be up to date before merging. If your plan has the merge queue, it does the updating for you. Your CI workflow then also needs the trigger `merge_group`. If GitHub refuses to merge a pull request because its branch is behind, [auto-merge](auto-merge.md) leaves it open for you.

## Build until nothing is left

```bash
autoloop run --auto-fix   # builds one issue after another, until nothing is left
autoloop run --stop       # from another terminal: finish the current build, then end
```

If issues [depend on each other](writing-issues.md#put-issues-in-order), `autoloop implement` stops after the first ones, because the rest waits until you merge their pull requests. `autoloop run` waits for the merge and goes on by itself. It takes the options `--auto-fix`, `--max-pr-review-rounds`, `--require-design` and `--max-parallel` of `implement`, and builds each issue in the same way, from the newest default branch on GitHub. After each build it decides:

| What it finds | What it does |
|---|---|
| An issue can be built | Builds it |
| Nothing can be built, but a pull request of autoloop is open, or an issue waits for another one that is open or for someone's pull request | Waits, and looks again every 5 minutes. It says once what it waits for. No agent runs meanwhile |
| Nothing is left | Ends with exit code 0 |
| The last two builds to end have no pull request | Ends with exit code 1 |
| Claude or GitHub can't be reached | Tries again after 5, 15 and 60 minutes, then ends with exit code 1. For the [three stops](#if-claude-or-github-cant-be-reached) after which an issue gets `needs-human`, these tries count as one |

- **It waits as long as it takes,** also for a pull request or an issue that needs you. The line then names it, with `needs-human`.
- **It doesn't wait for what can't happen:** an issue that depends on one that was closed as not planned or doesn't exist, or issues that depend on each other in a circle. It names them when it waits for something else or ends. Change their `Depends on:` line.
- **It doesn't merge or triage.** Run [triage on a timer](scheduling.md), or by hand while `run` is waiting.
- **With `--max-parallel N`,** it builds up to N issues, [as `implement` does](#build-several-issues-at-the-same-time), and waits for all of them before it decides again.
- **One run at a time.** While it runs, also while it waits, a second `run` in the same checkout ends with exit code 1, and an `implement` that a timer starts skips its run. Both name the process ID of the first one.
- **It puts an issue aside once.** If an issue needs you before a build, for example to approve [its design](#ask-for-a-design-first), this run doesn't look at it again. Start `run` again after you approved it.
- **It reads `autoloop.toml` once, at the start.** Start it again after you change it.
- **It can't ask you for a password.** `git push` has to work without one, for example with `gh auth setup-git` or an SSH agent.
- [Without worktree isolation](#builds-in-your-own-checkout), don't work in the checkout while it runs: each build switches branches there. While Claude Code is open in that folder, it waits.

### Stop it

- **After the current build:** `autoloop run --stop`, or Ctrl-C once in its own terminal. The build ends normally, or each of them with `--max-parallel`, with its review, its fixes and its pull request, and no other issue is started. If no build is running, it ends within a minute. The exit code is 0.
- **At once:** press Ctrl-C a second time, or `kill` the process ID that `--stop` shows. It then does the same as [a build that you stop](#if-you-stop-a-build), with the same exit codes.

In `autoloop run | tee log.txt`, Ctrl-C also ends `tee`. The build still finishes, but without output. How the run ended is then in `run_end.json`, see below.

There is no pause: stop it, and start it again later. If a timer starts it, [turn off the timer too](scheduling.md#let-a-timer-start-autoloop-run).

The last line of the output says why it ended, for example `stopped by you at 14:05` or `nothing left`. The same is in `~/.autoloop/<id>/run_end.json`, as `reason`, `time` (UTC) and `exit_code`. The file is missing while a run is going on, and after `kill -9` or a power cut.

### On GitLab

[How to start with GitLab](gitlab.md). For a project there, autoloop says "merge request" in its messages, its comments and its prompts, and writes the number as `!5`. `#5` is always an issue. Where these pages say "pull request" or "PR", they mean merge requests too.

`autoloop run` works in the same way there. Two things are different.

**What closes an issue.** A merge into the default branch closes each issue that the merge request's description or one of its commits names after a word such as `Closes`, `Fixes`, `Resolves` or `Implements`, for example `Closes #4, #6`. The merge requests of autoloop start with such a line. GitLab does this a moment after the merge. It doesn't if:

- the project has turned it off under Settings > Repository > Branch defaults. `autoloop doctor` says so. After a merge, close the issue by hand, because `run` waits for that
- the account that merges may not close the issue

**When a closed issue counts as done.** GitLab doesn't ask why somebody closes an issue, so nothing says whether it was done or dropped. autoloop takes the safe side: an issue that others depend on counts as done only if a merge or a commit closed it, or if a merge request that autoloop built for it was merged. If you closed it by hand, `implement` and `run` don't build what depends on it, and say so. If it is done, take its number out of the `Depends on:` line. What was before the issue was last reopened doesn't count, and neither does an issue that was moved or is a duplicate.

### Keep it running after you close the terminal

On Linux with systemd, in the repo's folder:

```bash
systemd-run --user -d -E PATH -p MemoryMax=8G autoloop run --auto-fix
```

`-d` keeps the current folder, and `-E PATH` lets it find `claude`, `gh` and your test tools. `MemoryMax` limits the memory of everything it starts together: the agent, the tests and what they start. If they need more, systemd ends the run, as `kill` does. The command prints the name of the unit. See its output with `journalctl --user -f -u <name>`. On a server, run `loginctl enable-linger $USER` once, or it ends when you log out.

Elsewhere, for example on a Mac, use `tmux`, or `nohup`:

```bash
nohup autoloop run --auto-fix > ~/autoloop-run.log 2>&1 &
```

In all three cases, `autoloop run --stop` in the repo ends it.

## On your machine, or on a server

| | Local mode | Unattended mode |
|---|---|---|
| Where | Your machine | VPS / remote server |
| Trigger | You run the command | systemd timer / cron |
| Gate | You review + merge PRs | Same. You're still the human gate |
| Best for | Evaluating autoloop, small projects | Trusted repos, overnight batch runs |

Most people start on their own machine. Move to a server when you trust it: see [Running on a schedule](scheduling.md).

## Other Claude Code sessions

`autoloop triage` and `autoloop plan` run Claude in your project directory. They check for
active Claude Code sessions there and exit with a clear message if one is detected. To avoid
conflicts, launch your interactive Claude Code session from the parent folder. `implement`,
`review-pr` and `fix-pr` only check this without [worktree isolation](#worktree-isolation).

## What autoloop never deletes

Before autoloop removes or resets a folder, it looks for work that exists nowhere else: edits to tracked files, files you never added to git, a repo inside the folder, work in submodules (also commits in one that isn't checked out any more, unless its remote has them), edits to files marked `skip-worktree` or `assume-unchanged`, commits on no branch, and a merge or rebase in progress. If git can't say, that counts as unsaved.

| When | What happens to it |
|---|---|
| `autoloop prune`, or the cleanup after an auto-merge | The worktree and its branch stay. Prune lists them under "Needs human review" with the first few file names. |
| The next build of an issue whose old worktree is still there | The edits are committed on the old branch, which is renamed to `autoloop/42-…-local-<commit>`, or to `…-failed-<commit>` after a failed build. A `-local-` branch is never deleted. If the edits can't be committed, the folder is moved aside as `…-unsaved-1`. |
| The same, but the worktree is locked, has submodules with unsaved work, or is in the middle of a rebase, or a git command fails while the work is saved | This issue isn't built and gets `needs-human`, with a comment that says why. Other issues go on. |
| A build [without worktree isolation](#builds-in-your-own-checkout) | Your edits to tracked files go to the stash. The output has the stash's commit ID and the command that brings them back, which also works after more stashes. Files you never added stay where they are. The run stops, and changes nothing, if you are in the middle of a merge or rebase, have commits on no branch, or have files that `git stash` or `git checkout` would delete without saving them, for example new files in a folder that replaced a tracked file. |
| The end of a build that opened a pull request | What the agent or the tests changed but nobody committed, such as a lock file, goes to a local branch `autoloop/42-…-leftover-<commit>`. Prune deletes it like the code of a failed build: when the issue is closed and 30 days have passed. If it can't be committed, it stays where it is. |
| The end of a build without worktree isolation | If switching back to the default branch would delete something that isn't committed, your checkout stays on the build's branch, and the output says why. |

Three things are not protected. Files that git ignores, such as `.venv` or `.env`, go with their folder, and so do a repo inside an ignored folder and Python bytecode in `__pycache__`. The next build deletes the old branch on the remote, also if someone pushed commits to it that you don't have. Commits that are only in a reflog can be lost, because every amend and rebase leaves some of those.

## Worktree isolation

Implement, review-pr and fix-pr work in a separate folder, a persistent git worktree at `~/.autoloop/<id>/worktrees/<branch>`. Your project directory stays as it is: your untracked files, your edits and your unpushed commits aren't in the build's folder, so `git add -A` can't publish them. The branches are shared, though: if the agent merges or rebases commits from your local default branch that aren't on GitHub, nothing is pushed, and the issue gets `needs-human`. This is the default (`isolation = "worktree"` under `[implement]`).

**The folder starts without the files that git ignores**, such as `node_modules`, `.venv` or `.env`:

- **Packages.** `uv run` installs them by itself. In a Node project, the agent runs `npm ci` or `npm install`, which `autoloop setup` allows in `.claude/settings.json`. If you set up the repo before v0.32.0, add `"Bash(npm ci)"` and `"Bash(npm install)"` (or the same for pnpm, yarn or bun) to `permissions.allow` yourself.
- **Your own files.** If your tests need such files, for example `.env`, build [in your own checkout](#builds-in-your-own-checkout). Do the same if they run in a virtual environment that you activated and that has the project installed from your project directory: they would test the code there, and not the build's.

- **Submodules.** Their folders are empty. If your tests need them, use the same setting.

If the tests fail because something is missing, the comment on the issue says so.

Benefits:
- No session conflicts — autoloop and your interactive Claude Code session can run simultaneously
- Untracked local files (e.g. `CLAUDE.local.md`) don't leak into the builder's context
- Dependencies (`.venv`, `node_modules`) persist across runs — no reinstall per issue

The worktree is reset to a clean branch from `origin/main` before each issue. What is still in it is [saved first](#what-autoloop-never-deletes). Session detection is skipped for commands that use the worktree since they never touch your tree.

With isolation on, implement's agent, verification, push and PR creation all run in the worktree, and the main checkout stays on `main` for the whole run. `autoloop doctor` does a dry-run resolution of implement's working directory and fails if it is not under the worktree directory.

Until autoloop pushes the build's branch, it follows no branch on GitHub. So a bare `git pull` in the build's folder fails. If your own instructions let an agent update its branch, let it name the source: `git pull origin main`.

Git allows a branch in one folder only. If you have a pull request's branch checked out in your project directory, switch to another branch there before you run review-pr or fix-pr on it.

## Builds in your own checkout

```toml
[implement]
isolation = "off"
```

With this setting, the agent works in your project directory, next to your private files. It can read them, and it can add them to a commit. autoloop doesn't clean that up. It checks each build before the push, and **if it finds something of yours, it pushes nothing**:

- **Files that git didn't track before the build**, also ignored ones such as `.env`. One such file in any commit of the build is enough, also if a later commit removes it.
- **Commits on your local default branch that aren't on GitHub.** The build starts from the branch on GitHub, and the output names your commits. They stay where they are. If the agent merges or rebases them in, nothing is pushed.

The build's branch then stays on your machine and the issue gets `needs-human`. The output of the run names the files, but the comment on GitHub doesn't, because a name can be private too. Git takes a committed file out of your folder when it switches back to the default branch. The output has the command that brings it back.

Not protected with `"off"`:

- Private text under another name: a file that the agent copies or renames, or text that it types into another file. Files are compared by name.
- What the agent takes from your other branches or your stash.
- Your files themselves. The agent can change or delete them, and there is no copy.
- New files that a killed build left behind count as yours. If a later build commits a file with the same name, it stops. Delete them first.

`fix-pr` has [its own protection](pull-requests.md#fix-one-pr).

## What autoloop posts in public

Issues, comments and pull requests can be public. autoloop cleans every text it posts there, such as test output, review findings, designs, denied commands and triage reasons. It replaces:

- the values of environment variables with `***`, if they have at least 8 characters and the name contains `KEY`, `TOKEN`, `SECRET`, `PASSW` or `CREDENTIAL`, or `AUTH` or `PAT` as a whole word between underscores;
- well-known tokens with `***`, wherever they come from: GitHub, GitLab, Anthropic, OpenRouter, OpenAI, Slack, AWS and Google keys, and what follows `Bearer`;
- the user and password in a URL such as `postgres://user:password@host` with `***`. If an environment variable holds such a URL, its password is also replaced where it is shown alone;
- your home folder with `~`, and your user name in pytest's temporary folder: `pytest-of-user`.

Text that you wrote stays as it is. When autoloop changes the `Depends on` line in an issue, for example, it doesn't touch the rest.

This is a safety net, not a guarantee. autoloop can't recognize:

- an encoded secret, such as base64;
- a password or an unusual token that your tests read from a file;
- names of people, companies or servers.

It also doesn't clean what an agent commits. Review that in the pull request, and don't give autoloop access to secrets it doesn't need.

## Where autoloop keeps its data

Operational data (`run_history.jsonl`, `jev_decisions.jsonl`, `run_end.json`, `merge_statements.jsonl`) is stored outside the repo tree in `~/.autoloop/<id>/`, keyed by git remote URL. This keeps operational data out of your working tree and supports multiple repos on the same machine.

Published reports are explained under [Track your results](commands.md#track-your-results).

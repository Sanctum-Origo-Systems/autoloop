# Reviewing and fixing pull requests

autoloop opens PRs. You review and merge them. When a PR is merged, the cleanup workflow removes the labels and closes a parent issue once all its parts are done. See [After a merge](#after-a-merge).

To see what to review next, open the pinned [Review Queue](review-queue.md) issue.

## Review while building

```bash
autoloop implement --auto-fix   # auto-fix PR review findings (up to max_pr_review_rounds fixes)
autoloop implement --auto-fix --max-pr-review-rounds 5  # allow up to 5 fixes
```

Each auto-fix round runs `autoloop review-pr --json` and, if the review fails, passes its findings to `autoloop fix-pr --findings-file`. Rounds count fixes: after `max_pr_review_rounds` fixes, a closing review checks the last one, so 3 rounds are at most 3 fixes and 4 reviews. If the closing review fails too, the loop labels `needs-human`. If a fix round adds no commit to the PR, the loop stops early, labels `needs-human`, and comments with the last findings. With `test_integrity_guard = true`, the [test guard](auto-merge.md#after-an-automatic-fix) looks at the result of the fixes too.

## Review one PR

Use this for any PR, also one written by hand. It has to come from a branch of your own repo, see [Pull requests from outside](#pull-requests-from-outside).

```bash
autoloop review-pr 42
```

Runs the review stage on an existing PR without merging:
1. Checks out the PR branch
2. Runs the mutation gate (tests, lint, test-file check)
3. Runs a semantic review via Claude using the `review_model`. The prompt contains the linked issue (number, title and body), plus the PR description in its own section. If the PR has no linked issue, or the issue can't be fetched, the prompt and the PR comment both say that the acceptance criteria were not available.
4. Posts findings as a PR comment. A passing review's comment includes the reviewer's one-line summary, and with [`[merge]` settings](auto-merge.md#which-pull-requests-could-be-merged-without-you) a hidden marker with the reviewed commit. Every failure comment starts with the hidden marker `<!-- autoloop:review-pr-failed -->`; the auto-fix loop falls back to it for the latest review findings when `review-pr --json` returns none, and ignores Fix-PR comments.
5. Applies the `needs-human` label if either gate or review fails

If Claude or GitHub can't be reached, there is no review: the PR gets no comment and no label, the reason is on stderr, and the exit code is 1. The same goes for `fix-pr` when its call of Claude fails.

The reviewer's verdict JSON is accepted bare, in a fenced code block, or after prose or code. `--json` prints the full result (success, cost, tokens and `findings`) to stdout. If the [attack](#attack-risky-changes) is turned on, `attack` is its result: `passed`, `faults`, `incomplete`, or `not-needed` if nothing was attacked. `--findings-json` prints only `{"success": ..., "findings": [...]}`, where `findings` is the reviewer's list of issues (`[]` when there are none). Without either flag, nothing is printed to stdout.

Use this to get automated review feedback on PRs that were opened manually. The command never merges — you always make the final call.

The review runs in [a separate folder](how-it-works.md#worktree-isolation) for the PR's branch, without the files that git ignores. In a Node project, the tests of a PR that autoloop didn't build fail there at first, because nobody has installed the packages yet. The comment names the folder: run `npm ci` in it, then review again.

The *mutation gate* asks two things: do your tests and lint pass, and do the tests that came with the change fail without it? A test that passes either way proves nothing. This is separate from the optional [mutation tests](mutation-tests.md).

## Attack risky changes

The normal review reads the change, and passes almost everything. An attack goes further: a second reviewer gets a copy of the repo, writes its own tests, runs the code and tries to break it. It is off by default:

```toml
[review]
depth = "attack"        # the default is "basic"
attack_timeout = 1200   # seconds
```

It runs after a passed review: in a build as soon as the pull request is open, and in `autoloop review-pr`. For one run, use `autoloop review-pr 42 --depth attack`: that attacks every change, [risky or not](#attack-a-change-yourself).

### Which changes are attacked

With `depth = "attack"`, only risky ones, because an attack takes about 10 minutes and costs more than a review. A change is risky if one of these is in a changed line, in the 10 lines above or below it, in the name of the function or in the name of the file:

| Risk | For example |
|---|---|
| Deleting or overwriting files | `rmtree(`, `unlink(`, `delete_notes(`, `open(path, "w")`, `rm -rf`, `git reset --hard`, `DELETE FROM` |
| Permissions and approvals | `chmod`, `approved =`, `has_permission(`, `src/auth/`, `.github/workflows/`, `.claude/settings.json` |
| Starting or stopping processes | `subprocess`, `os.kill`, `child_process`, `systemctl` |
| Secrets and private data | `password`, `api_key`, `access_token`, `redact` |
| Reading foreign input | `os.walk`, `glob(`, `tarfile`, `eval(`, `sys.stdin`, `request.body` |
| Data formats and migrations | `migrations/`, `.sql`, `ALTER TABLE`, `schema_version` |

Comment lines, imports, documentation, lock files and tests (`test_pattern`) don't count, and neither do edits that only change a version number, such as `@v1.2.0` to `@v1.3.0`. The full rule is in [attack_risks.toml](../src/autoloop/attack_risks.toml), together with what the reviewer is told about each risk.

It is a search for words, so it is wrong in both directions. A harmless edit next to a deletion is attacked. A risky change isn't recognized if it uses the project's own words for it, such as `clean_up(folder)`, or if the changed check is in another file than the deletion. The output then says "not attacked, because no risk was recognized in the change". The exit code is 0, because the normal review passed, and there is no comment about an attack.

To have such a change attacked in a build too, put the label `attack-review` on the pull request, or on its issue before the build. It does nothing with `depth = "basic"`. Create it once:

```bash
gh label create attack-review --description "AutoLoop tries to break this change"
```

On GitLab: `glab label create --name attack-review`.

### Attack a change yourself

`autoloop review-pr 42 --depth attack` always attacks, whatever `review.depth` says. If no risk is recognized, the reviewer gets a general brief. This also repeats an attack that the same change has passed, for example after an update of autoloop.

Two things aren't searched again: faults that are still open for exactly this change, and a change whose faults you have all [accepted](#accept-a-fault). The output then says that the result is from an earlier attack.

The exit code is 0 only if no fault was found that fails the review.

### What it reports

A comment on the pull request says what was found, what was tried, what couldn't be checked, and what it cost.

- **A fault** has a way to reproduce it, and names the line of the issue, the spec or the docs that it breaks. Lost work, damaged data, published private data, a bypassed approval or permission, and a crash need no such line. A fault fails the review, and the pull request gets `needs-human`. You can [accept it](#accept-a-fault).
- **A known limit** is a fault that hardly anyone meets, for example a crash with folders 126 levels deep. It doesn't fail the review and starts no fix. The comment's first lines say how many there are, and each is shown with its reproduction. Whether a normal user meets a fault is the reviewer's judgment, so read them. Lost work, damaged data, published private data and a bypassed approval or permission are never a known limit, however rare they are.
  - Damaged data is stored data that is damaged, contradicts itself or comes back after it was deleted, for example an index that misses rows. It counts also if it can be repaired.
  - A secret, a key or private data that stays although its deletion was asked for counts like published private data.
- **A question** is everything else. It never fails the review and never starts a fix.
- **Not finished** means that the reviewer took too long, crashed, couldn't run the tests, or gave an answer that isn't exactly one readable report. The same goes if it isn't clear whether something is a fault, or whether a normal user meets it; then the comment shows it. The change is not checked in these cases, and the pull request gets `needs-human`. Run `review-pr` again to repeat the attack.

If git or GitHub can't say what the pull request changes, the run stops with the reason, and there is no comment about an attack.

### Accept a fault

If a fault can stay as it is, comment on the pull request, on GitHub's website or with `gh`:

```bash
gh pr comment 42 --body "autoloop accept 3f9c0a71be24: nobody has that many folders"
```

On GitLab: `glab mr note create 42 --message "autoloop accept …"`.

The ID is next to the fault in the attack's comment. The reason is required. Then remove the label `needs-human`, or run `review-pr` again: that repeats the normal review, but not the attack.

- **Who can do it:** only the account that runs autoloop. Comments by others, and by `github-actions[bot]`, do nothing. Neither does this text in the pull request's description, or anywhere but at the start of a comment. If autoloop runs with an account of its own, comment with `gh` on that machine.
- **What is accepted:** the fault with exactly this harm and this reproduction, on this pull request. The ID is calculated from both, so the fault keeps it if its number changes. If the same reproduction does other harm later, for example loses work instead of only crashing, that is a new fault. The comment then says that a similar one was accepted before.
- **After a change of the pull request,** the fault isn't checked again, and the attack's comment lists it as accepted with your reason. The reviewer gets its reproduction, and is told not to report it again. If it still does, with another reproduction, that is a new fault, and you decide again.
- **What it doesn't do:** other faults still fail the review. If the attack didn't finish, or something in it was unclear, `review-pr` attacks again.
- **To take it back,** delete your comment.

This also works on another machine, because all of it is in the comments. The exception is a reproduction of more than 3,000 bytes: the comment has only its start, so the fault can be accepted only on the machine that found it. [`would merge`](auto-merge.md#which-pull-requests-could-be-merged-without-you) looks only at the comments, so it leaves such a pull request to you. Faults that v0.34.0 reported have no ID. They get one in the next comment, after a change of the pull request.

### One attack, one fix, one check

With `autoloop implement --auto-fix`, a fault starts one fix. Then a new reviewer checks it. It gets the issue, the new change and how to reproduce each fault, but not what the first reviewer thought or proposed. It repeats each reproduction, and looks for new faults around the fix. Known limits aren't repeated, only listed again. After that, a person decides: autoloop doesn't fix a second time, and [doesn't merge](auto-merge.md#when-autoloop-may-merge) the pull request.

Without `--auto-fix`, and with `review-pr`, nothing is fixed. After you have fixed the faults, run `review-pr` again: that is the check. For this, the faults are kept in `~/.autoloop/<id>/attack/`. On another machine, the attack starts from the beginning.

The same change isn't attacked twice, unless you [ask for it](#attack-a-change-yourself). The comment starts with a hidden marker with the result, the commit and an ID of the change (`git patch-id --verbatim`). Any edit to the change gives another ID, also one of whitespace. Merging the default branch doesn't, unless it changed lines next to the changed ones. If identical lines are moved to another place with identical lines around them, the ID stays the same too. A marker counts only at the start of a comment by the account that runs autoloop, or by `github-actions[bot]`.

Cost and time are part of the build's numbers, in the phase "review", and `run_history.jsonl` has them separately under `attack`. If an attack is stopped, Claude doesn't report what it cost. The comment and the build's output then say "not known", `cost_usd` under `attack` is `null`, and the totals leave it out. The numbers in the pull request's description are from before the attack.

It needs git 2.39 or newer.

### What the reviewer can and can't do

What stops it from pushing, merging, commenting or changing the pull request's branch:

- It works in a temporary copy that is a repo of its own, without a remote. It shares no branches with yours.
- git can't use the network there, neither https nor SSH (`GIT_ALLOW_PROTOCOL=file`), whatever login is in `~/.netrc`, `~/.ssh` or git's settings. So packages that are loaded from a git repo can't be installed, unless the package manager still has them.
- `gh` finds no login: the variables for GitHub tokens are removed, and it has an empty settings folder. git's saved logins are turned off too.
- It has the same permission rules as the agent that builds, from `.claude/settings.json` on the default branch. The ones that `autoloop setup` writes deny `git push` and `gh`. The prompt names the commands that these rules allow and deny, up to 40 of each.

What does **not** stop it: it is no sandbox. The tests that it writes run as your user, like those of the agent that builds. So these still work for a program, or a command, that does it on purpose:

- reading a login, for example from `~/.ssh`, `~/.netrc`, `~/.config/gh` or the keychain, and using it
- setting git's or `gh`'s variables back, and then pushing with your login
- changing files and branches outside the copy, also in your own clone
- sending data over the network without git

That's one more reason why pull requests [from outside](#pull-requests-from-outside) are refused.

## Fix one PR

```bash
autoloop fix-pr 42
```

Detects and fixes:
- **Stale base**: rebases on main
- **Merge conflicts**: rebases, Claude resolves each conflicting commit in turn (at most 10). If a resolution leaves conflict markers or changes a file that wasn't conflicted, the rebase is aborted and the PR comment names the commit and its files
- **Lint failures**: runs ruff fix/format, falls back to Claude
- **Test failures**: Claude fixes the code, re-verifies

Only changes made by the run are pushed. Files that git didn't track before the run are private, also ignored ones such as `.env`. They never go into the pull request, not even in a commit that a later one undoes. A new file with the content that a private one had before the run isn't added either, and neither is a git repo inside the folder. If nothing is left of the fix then, the run fails, and otherwise the comment says how many new files were left out.

Private files also stay in the folder. During the run, a second copy is in `.git/autoloop-fix-pr` of your main checkout. Whatever Claude or git removed is put back at the end, or at the start of the next run if this one was killed. In folders of tools, such as `.venv`, `node_modules` or `dist`, that is only what git took, and a folder that is gone as a whole.

If a private file was changed during the run, the change stays, and the version from before is kept in `.git/autoloop-kept` of your main checkout. The run prints the folder. A version is removed when its content is back in the file. Of an ignored file, at most 5 versions stay, and after 30 days only the first and the newest. Versions of files that aren't ignored stay until you delete them. Files of tools and files over 10 MB are not copied, so there is no earlier version of them.

If a fix fails, its unfinished changes stay in a local commit, and the next `fix-pr` goes on from there.

`fix-pr` stops before it changes anything, and prints the names, if:

- tracked files have uncommitted edits, or a rebase or merge is in progress
- the PR's branch has local commits that aren't on GitHub. They are your own, or were left by a run that was killed
- the pull request has a different file with the name of an untracked one, which would be overwritten
- the branch has newer commits on GitHub, and the unfinished fix of an earlier run here

In AutoLoop's [own worktree](how-it-works.md#worktree-isolation), where `fix-pr` works by default, a comment on the pull request says that it stopped, without the names.

Commits that somebody else pushes to the branch are never overwritten. `fix-pr` starts from the newest commit on GitHub. If the branch gets another one during the run, nothing is pushed: the fix stays checked out on a local branch `<branch>-unpushed-<commit>`, and a comment says so. Run `fix-pr` again to fix the newer state.

Not covered: files that you create or edit while `fix-pr` runs, and private text that Claude types or copies into another file that the pull request has. Look at the pull request before you merge it.

Pass `--findings-file PATH` to hand Claude a file of review findings. Claude addresses them even when the PR is up to date and its checks pass. Without the flag, or with an empty file, an up-to-date PR with passing checks is left alone. A missing or unreadable file exits with an error.

```bash
autoloop fix-pr 42 --findings-file findings.md
```

### Fix a merge request on GitLab

`fix-pr` and `--auto-fix` do the same there, with two differences:

- **A failed pipeline is shown to the agent,** with the end of the log of each failed job, up to three of them. GitHub's checks aren't: there, only the checks on your machine count. If those pass and the agent changes nothing, nothing is pushed, and a comment says to look at the pipeline. If GitLab doesn't say what is wrong, no agent is started. The login needs the permission Job: Read for this. Without it, the agent only gets the names of the jobs.
- **Only branches of autoloop, `autoloop/…`, are fixed.** After a rebase, the branch has to be replaced with a force push. As on GitHub, git does that only if the branch still has the commit that `fix-pr` started from.

## Pull requests from outside

`review-pr` and `fix-pr` run the pull request's code on your machine: your tests, your lint command, and Claude in that folder. So both refuse a pull request that comes from another repo, such as a fork, before they fetch anything. They also refuse if GitHub doesn't say where it comes from.

Review such a pull request by hand, for example on GitHub.

## After a merge

Two jobs in `.github/workflows/autoloop-cleanup.yml` run when a PR from a branch of your repo is merged:

- `cleanup` removes autoloop's labels from the issues that the PR closes. A label that an issue doesn't have is ignored. Any other error fails the job.
- `auto-close-parent` closes a parent issue once all its sub-issues are done.

GitHub says which issues a PR closes, so `Fixes #12` works as well as `Closes #12`. It only links issues for PRs into the default branch. Issues in other repos are left alone.

### After a merge from a fork

Both jobs are skipped, because GitHub gives `pull_request` runs from forks a read-only token, whatever `permissions:` says. Clean up by hand after such a merge: take autoloop's labels, such as `in-progress`, off the issues that the PR closed, and close a parent issue if that was its last open sub-issue.

GitHub has another event with a token that can write, `pull_request_target`, but blocks it in public repos by default. v0.31.0 and v0.32.0 used it, so the jobs never started there. Run `autoloop upgrade` to [change that](upgrading.md#the-steps).

## Did it work well?

[EVAL.md](../EVAL.md) tracks autoloop's own numbers. For yours, see [Track your results](commands.md#track-your-results).

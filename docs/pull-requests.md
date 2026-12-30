# Reviewing and fixing pull requests

autoloop opens PRs. You review and merge them. When a PR is merged, the cleanup workflow removes the labels and closes a parent issue once all its parts are done. See [After a merge](#after-a-merge).

To see what to review next, open the pinned [Review Queue](review-queue.md) issue.

## Review while building

```bash
autoloop implement --auto-fix   # auto-fix PR review findings (up to max_pr_review_rounds fixes)
autoloop implement --auto-fix --max-pr-review-rounds 5  # allow up to 5 fixes
```

Each auto-fix round runs `autoloop review-pr --json` and, if the review fails, passes its findings to `autoloop fix-pr --findings-file`. Rounds count fixes: after `max_pr_review_rounds` fixes, a closing review checks the last one, so 3 rounds are at most 3 fixes and 4 reviews. If the closing review fails too, the loop labels `needs-human`. If a fix round adds no commit to the PR, the loop stops early, labels `needs-human`, and comments with the last findings.

## Review one PR

Use this for any PR, also one written by hand. It has to come from a branch of your own repo, see [Pull requests from outside](#pull-requests-from-outside).

```bash
autoloop review-pr 42
```

Runs the review stage on an existing PR without merging:
1. Checks out the PR branch
2. Runs the mutation gate (tests, lint, test-file check)
3. Runs a semantic review via Claude using the `review_model`. The prompt contains the linked issue (number, title and body), plus the PR description in its own section. If the PR has no linked issue, or the issue can't be fetched, the prompt and the PR comment both say that the acceptance criteria were not available.
4. Posts findings as a PR comment. A passing review's comment includes the reviewer's one-line summary. Every failure comment starts with the hidden marker `<!-- autoloop:review-pr-failed -->`; the auto-fix loop falls back to it for the latest review findings when `review-pr --json` returns none, and ignores Fix-PR comments.
5. Applies the `needs-human` label if either gate or review fails

If Claude or GitHub can't be reached, there is no review: the PR gets no comment and no label, the reason is on stderr, and the exit code is 1. The same goes for `fix-pr` when its call of Claude fails.

The reviewer's verdict JSON is accepted bare, in a fenced code block, or after prose or code. `--json` prints the full result (success, cost, tokens and `findings`) to stdout. `--findings-json` prints only `{"success": ..., "findings": [...]}`, where `findings` is the reviewer's list of issues (`[]` when there are none). Without either flag, nothing is printed to stdout.

Use this to get automated review feedback on PRs that were opened manually. The command never merges — you always make the final call.

The review runs in [a separate folder](how-it-works.md#worktree-isolation) for the PR's branch, without the files that git ignores. In a Node project, the tests of a PR that autoloop didn't build fail there at first, because nobody has installed the packages yet. The comment names the folder: run `npm ci` in it, then review again.

The *mutation gate* asks two things: do your tests and lint pass, and do the tests that came with the change fail without it? A test that passes either way proves nothing. This is separate from the optional [mutation tests](mutation-tests.md).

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

## Pull requests from outside

`review-pr` and `fix-pr` run the pull request's code on your machine: your tests, your lint command, and Claude in that folder. So both refuse a pull request that comes from another repo, such as a fork, before they fetch anything. They also refuse if GitHub doesn't say where it comes from.

Review such a pull request by hand, for example on GitHub.

## After a merge

Two jobs in `.github/workflows/autoloop-cleanup.yml` run when a PR is merged, **also when it comes from a fork**:

- `cleanup` removes autoloop's labels from the issues that the PR closes. A label that an issue doesn't have is ignored. Any other error fails the job.
- `auto-close-parent` closes a parent issue once all its sub-issues are done.

GitHub says which issues a PR closes, so `Fixes #12` works as well as `Closes #12`. It only links issues for PRs into the default branch. Issues in other repos are left alone.

### Why the jobs use `pull_request_target`

GitHub gives `pull_request` runs from forks a read-only token, whatever `permissions:` says. On that event, the jobs couldn't change anything after a fork's PR was merged. `pull_request_target` runs the workflow file from your own repo, with a token that can write.

That is only safe while nothing from the PR runs. In this workflow:

- The jobs start only after someone with write access has merged the PR.
- No job checks out the PR's code. `auto-close-parent` reads `autoloop.toml` from the default branch.
- The PR's title, body and branch name are never put into a script. The jobs only use its number.
- Each job has only the permissions it needs, and `review-queue` doesn't run on this event.

**If you add a job to this file,** put `github.event_name != 'pull_request_target'` in its `if:`. Without it, the job also runs whenever a fork's PR is closed, merged or not, and its token may be able to write.

## Did it work well?

[EVAL.md](../EVAL.md) tracks autoloop's own numbers. For yours, see [Track your results](commands.md#track-your-results).

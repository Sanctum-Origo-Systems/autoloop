# Reviewing and fixing pull requests

autoloop opens PRs. You review and merge them. When a PR is merged, the cleanup workflow removes the labels and closes a parent issue once all its parts are done.

To see what to review next, open the pinned [Review Queue](review-queue.md) issue.

## Review while building

```bash
autoloop implement --auto-fix   # auto-fix PR review findings (up to max_pr_review_rounds fixes)
autoloop implement --auto-fix --max-pr-review-rounds 5  # allow up to 5 fixes
```

Each auto-fix round runs `autoloop review-pr --json` and, if the review fails, passes its findings to `autoloop fix-pr --findings-file`. Rounds count fixes: after `max_pr_review_rounds` fixes, a closing review checks the last one, so 3 rounds are at most 3 fixes and 4 reviews. If the closing review fails too, the loop labels `needs-human`. If a fix round adds no commit to the PR, the loop stops early, labels `needs-human`, and comments with the last findings.

## Review one PR

Use this for any PR, also one written by hand or by someone outside the project.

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

Only changes made by the run are pushed. Files that git didn't track before the run are private, also ignored ones such as `.env`. They never go into the pull request, not even in a commit that a later one undoes, and also not as a copy under another name. A git repo inside the folder isn't added either. What the pull request's branch tracks isn't private.

Private files also stay in the folder. During the run, a second copy is in the git directory (`autoloop-fix-pr`). Whatever Claude or git removed is put back at the end, or at the start of the next run if this one was killed. If a private file was changed during the run, the change stays, and the earlier version is kept in `autoloop-kept` in the git directory.

`fix-pr` stops before it changes anything, and prints the names, if:

- tracked files have uncommitted edits, or a rebase or merge is in progress
- the PR's branch has local commits that aren't on GitHub. They are your own, or were left by a run that was killed
- the pull request has a different file with the name of an untracked one, which would be overwritten

Not covered: files that you create or edit while `fix-pr` runs, and private text that Claude types or pastes into another file. Look at the pull request before you merge it.

Pass `--findings-file PATH` to hand Claude a file of review findings. Claude addresses them even when the PR is up to date and its checks pass. Without the flag, or with an empty file, an up-to-date PR with passing checks is left alone. A missing or unreadable file exits with an error.

```bash
autoloop fix-pr 42 --findings-file findings.md
```

## Did it work well?

[EVAL.md](../EVAL.md) tracks autoloop's own numbers. For yours, see [Track your results](commands.md#track-your-results).

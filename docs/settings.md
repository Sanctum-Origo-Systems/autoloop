# Settings

All settings live in `autoloop.toml`, in the root of your repo. `autoloop setup` writes a good starting point, and most people only ever change a few of them. Everything else has a default.

autoloop reads the file from your checkout, and some parts from the default branch on GitHub, so merge a change before you rely on it.

## The ones you're most likely to change

```toml
repo = "owner/repo"              # Your GitHub repo
verify_cmd = "pytest"             # Command that validates the implementation
lint_command = "ruff check && ruff format --check"
impl_model = "claude-opus-5-6"  # Model for implementation
triage_model = "sonnet"           # Model for triage (lighter, cheaper)
max_retries = 3                   # Retry attempts per issue
protected_paths = ["autoloop.toml"]  # Files the bot must never modify
```

A name with a dot, such as `mutation.mode`, goes in a section of its own:

```toml
[mutation]
mode = "changed-lines"
```

## Repo and commands

| Setting | Default | What it does |
|---|---|---|
| `repo` | (required) | GitHub repo as `owner/name`. If it is missing, empty or in another form, commands stop with a message, unless `AUTOLOOP_REPO` sets it |
| `forge` | `"github"` | Where the repo is. `"gitlab"` is an early version for projects on gitlab.com: only `implement`, `run`, `review-pr`, `fix-pr`, `prune`, `status` and `doctor` work, without `auto_merge` and the `[merge]` section. [What is different there](how-it-works.md#on-gitlab). Confidential issues are left alone. When git fetches or pushes, it runs no hooks, so that they don't get the login; `git lfs` needs one to push. It needs GitLab's own tool, [`glab`](https://gitlab.com/gitlab-org/cli), and [a login with some permissions](setup.md#doctor-for-a-project-on-gitlab). `repo` can then have groups within groups, such as `group/subgroup/name` |
| `default_branch` | `""` (auto-detect) | Branch that PRs target and worktrees branch from (e.g. `"trunk"`). Empty (default) auto-detects it from `origin/HEAD` (`git symbolic-ref refs/remotes/origin/HEAD`), and falls back to `main` when that is unset or git fails. Run `git remote set-head origin --auto` if detection picks the wrong branch |
| `verify_cmd` | `uv run pytest` | Command to validate implementation |
| `lint_command` | `""` (none) | Lint check command, e.g. `ruff check && ruff format --check`. Empty skips linting. `autoloop setup` fills it in if it finds one |
| `test_pattern` | `"tests/*.py"` | Glob that matches your test files. `*` also matches `/`, so `"*/tests/*"` matches tests in any top-level folder. Empty turns off the check that a change adds tests, and the mutation tests. `autoloop setup` fills it in |
| `protected_paths` | `["autoloop/"]` | Paths the bot must never modify. `autoloop setup` and `init` write `["autoloop.toml"]` |
| `pr_reviewer` | (none) | GitHub username assigned to PRs. Without it, PRs have no assignee. On GitLab, the username of a member of the project, who becomes the reviewer. If that isn't possible, the merge request is created without one, and the output says why |
| `timer_prefix` | `autoloop` | Systemd timer prefix for status detection (use your app name, e.g. `myapp`) |

## Models and time limits

| Setting | Default | What it does |
|---|---|---|
| `triage_model` | `sonnet` | Claude model for triage |
| `impl_model` | `claude-opus-5-6` | Claude model for implementation. Must be supported by the installed `claude` CLI (Opus 5.6 is tested on v2.1.358) |
| `review_model` | (defaults to `impl_model`) | Claude model for semantic review, both in `review-pr` and in the review during `implement`. Falls back to `impl_model` when omitted |
| `impl_timeout` | `1800` | Time limit in seconds for each run of Claude that writes, fixes or reviews code. It's a ceiling: a normal build doesn't take longer or cost more because of it |
| `triage_timeout` | `90` | Triage timeout (seconds) |
| `test_timeout` | `120` | Test command timeout (seconds) |

Before you change a model, read the notes on Claude Code versions under [Prerequisites](../README.md#prerequisites).

## Building and reviewing

| Setting | Default | What it does |
|---|---|---|
| `max_retries` | `3` | Retry attempts per issue |
| `max_pr_review_rounds` | `3` | Max fixes when `--auto-fix` is used, each after a failed PR review. The last fix is reviewed too, so N allows up to N fixes and N + 1 reviews. Must be at least 1 |
| `test_gate_skip_types` | `["refactor", "docs", "chore"]` | Issue types that skip the "must add test files" verification check |
| `implement.isolation` | `"worktree"` | `"worktree"`: build, review and fix in a separate folder, without your untracked and ignored files. See [Worktree isolation](how-it-works.md#worktree-isolation). `"off"`: work in your project directory, for tests that need files such as `.env`. See [what it doesn't protect](how-it-works.md#builds-in-your-own-checkout) |
| `review.depth` | `"basic"` | `"attack"`: after a passed review, a second reviewer tries to break the pull request if the change is risky, for example if it deletes files. See [Attack risky changes](pull-requests.md#attack-risky-changes) for what that covers and what it can't prevent |
| `review.attack_timeout` | `1200` | Time limit in seconds for the attack, and again for the check of its fix. An attack that takes longer counts as not finished, never as "nothing found" |

## Issue size and triage

| Setting | Default | What it does |
|---|---|---|
| `max_story_points` | `5` | Issues above this are decomposed. Only source lines count towards the size, not tests or docs. Sub-issues of up to 5 points are accepted even if this is lower |
| `max_decomposition_depth` | `2` | Max nesting depth before decomposition is blocked. A sub-issue at this depth that is still too large gets `needs-human` |
| `triage_labels` | `ready`, `rejected`, `needs-decomposition`, `in-progress`, `in-review`, `needs-human`, `external`, `review-queue` | Labels that mean triage has already dealt with an issue |

## What Claude gets to read

| Setting | Default | What it does |
|---|---|---|
| `context_paths` | `[]` (list of strings) | Repo-relative files, directories, or globs (e.g. `["docs/specs/*.md"]`) that `path#section` context references may read. Issue lines like `Spec: docs/specs/01.md#admission` add that section to the triage and implement prompts. Empty (default) allows none: implement warns on every reference, and triage ignores `Spec:` lines |
| `context_truncation` | `4000` (int) | Character budget for referenced spec sections in the triage and implement prompts, shared across all `Spec:` references and separate from `spec_truncation`. Longer sections are cut to fit |
| `tree_paths` | `[]` (list of strings) | Repo-relative folders or files (e.g. `["app/", "lib/"]`) that limit the project tree shown to triage. The tree lists tracked files from `git ls-files`, sorted, and is cut at `tree_truncation` characters with a "N more files not shown" line. Empty (default) lists the whole repo. Outside a git repo, triage falls back to the `.py` files under `src/` and `tests/` and ignores this setting |
| `tree_truncation` | `3000` | Character limit for the project tree in the triage prompt |
| `spec_truncation` | `4000` | Character limit for an issue's text in the triage and implement prompts. Anything after it is cut, so raise it if your issues are long. `autoloop preflight` lists ready issues that are over it |
| `comment_truncation` | `4000` | Character limit for the issue's comments in the triage and implement prompts |
| `diff_truncation` | `8000` (int) | Character limit for the diff in the semantic review prompt (`review-pr` and the review during `implement`). A longer diff is cut, and the prompt says so |
| `error_truncation` | `2000` | Accepted, but nothing uses it at the moment |

## Merging without a person

See [Auto-merge and the test guard](auto-merge.md) first.

| Setting | Default | What it does |
|---|---|---|
| `auto_merge` | `false` | Opt-in unsupervised merging. When `true`, a PR is merged without human review if its last review passed, it passes the auto-merge gate and CI, and neither it nor its issue has a blocking label (`needs-human`, plus any in `auto_merge_block_labels`). See [Graduated Autonomy](auto-merge.md) |
| `auto_merge_block_labels` | `[]` (list of strings) | Extra labels that block auto-merge when they are on the issue or the PR (e.g. `["needs-owner-review"]`). `needs-human` always blocks, even if it isn't listed here |
| `auto_merge_success_threshold` | `0.90` | Minimum first-attempt success rate for auto-merge eligibility (success_rate must be strictly above this) |
| `auto_merge_edit_rate_threshold` | `0.05` | Maximum human edit rate for auto-merge eligibility (edit_rate must be strictly below this) |
| `auto_merge_volume_floor` | `10` | Minimum merged-clean PRs required before auto-merge can activate |
| `auto_merge_promotion_level` | `"module"` | `"repo"` evaluates aggregate repo metrics; `"module"` evaluates each module independently |
| `merge.low_paths` | `[]` (list of strings) | Paths whose changes are harmless, such as `["docs/"]`. As soon as one of the three lists is set, the Review Queue and `autoloop status` say [which PRs could be merged without you](auto-merge.md#which-pull-requests-could-be-merged-without-you). It merges nothing. The `merge` settings are read from the default branch |
| `merge.high_paths` | `[]` (list of strings) | Paths whose changes always need you, in addition to `protected_paths` |
| `merge.high_labels` | `[]` (list of strings) | Labels on the issue or the PR that say that it always needs you |
| `merge.account` | `""` | The GitHub account that runs autoloop, whose review comments count. Empty means the account that `gh` is logged in with. Set it if a GitHub workflow refreshes your Review Queue, because a workflow can't find it out |
| `test_integrity_guard` | `false` | Opt-in guard that flags pull requests that weaken tests. See [Test guard](auto-merge.md#test-guard) |
| `test_integrity_patterns` | `["pytest.mark.skip", "pytest.mark.xfail"]` | Text in added test lines that the [test guard](auto-merge.md#test-guard) flags |

## Mutation tests

See [Mutation tests](mutation-tests.md) first.

| Setting | Default | What it does |
|---|---|---|
| `mutation.mode` | `""` | Empty (default) disables the changed-lines mutation stage. `"changed-lines"` (the only non-empty mode) mutates lines changed by the PR after the revert check passes. It needs a non-empty `test_pattern`. Surviving and timed-out mutants and skipped (non-Python or unparsable) files are posted in the PR review comment. With `--auto-fix`, a retry after a threshold failure is asked to add a test that kills each survivor. See [Changed-Lines Mutation](mutation-tests.md) |
| `mutation.test_cmd` | `""` | Test command run against each mutant. Empty falls back to `verify_cmd` |
| `mutation.targeted_cmd` | `""` | Command that runs a list of test files, such as `"uv run pytest -q -x {files}"`. If set, each mutant first runs only against the test files that the PR added or changed, and the full command runs only if they don't catch it. It must contain `{files}`, without quotes around it. See [Running the changed tests first](mutation-tests.md#running-the-changed-tests-first) |
| `mutation.max_mutants` | `20` | Maximum number of mutants generated per run |
| `mutation.timeout` | `120` | Timeout (seconds) for each mutant's test run, and for the run on the unmutated code before them. A mutant over the limit is reported as timed out, neither killed nor survived. Set it to about three times what the tests normally take. The [check of the default branch](mutation-tests.md#the-default-branch-is-checked-first) uses `test_timeout` instead if that is larger. See [Changed-Lines Mutation](mutation-tests.md) |
| `mutation.memory_limit` | `4096` | Memory limit (MB) for each mutant's test run, applied to the combined memory of its process group. A mutant over the limit is stopped, counts as killed, and is named in the output. `0` turns the limit off; negative values are refused. Memory is polled about every 0.1 seconds, so it can overshoot the limit between polls, and by more on a busy machine, where each reading takes longer. A process that starts its own session is not counted |
| `mutation.workers` | `1` | Number of mutants to test at the same time. Must be an integer of 1 or more; anything else (e.g. `0`, `"4"`, `2.0`, `true`) is refused. Above 1, `mutation.memory_limit` must not be `0`. Fewer workers start if there are few mutants or too little memory, or if the tests can't safely run side by side; the output then says why. See [Changed-Lines Mutation](mutation-tests.md) |
| `mutation.threshold` | `0` | Minimum mutation score (percent of mutants killed, leaving out timed-out ones) required to pass. Above `0`, a result that is not scored fails too, and implement [checks the default branch first](mutation-tests.md#the-default-branch-is-checked-first). `0` is report-only: the score is reported but never fails the run |

## Upgrades and reports

| Setting | Default | What it does |
|---|---|---|
| `upgrade.skip` | `[]` (list of strings) | Steps that `autoloop upgrade` never runs in this repo (e.g. `["git-rm-rule"]`). Read from the default branch. An unknown name is an error that lists the valid ones. See [Upgrading](upgrading.md) |
| `eval_min_n` | `20` | Minimum sample size for a headline rate in EVAL.md. Rates with fewer samples render as "insufficient data" instead of a percentage |
| `eval.fixup_window_days` | `7` | Days after an autoloop PR merges during which a later non-autoloop PR touching the same files counts as a fixup (release and eval-report PRs never count) |
| `eval.fixup_ignore` | `[]` | Glob patterns for shared files (e.g. `["docs/**", "*.lock"]`) that never count as fixups, in addition to the built-in ignore list |
| `eval.module_prefixes` | `[]` | Path prefixes that define modules for per-module metrics and module-level auto-merge promotion (e.g. `["api/", "worker/", "shared/"]`). The longest matching prefix wins and files matching none count as `other`. Empty auto-detects `src/<app>/` modules |

The `[jev]` settings are on [their own page](jev.md).

## Environment variables

These override the file for one run, or for a scheduled service:

| Variable | Setting |
|---|---|
| `AUTOLOOP_REPO` | `repo` |
| `AUTOLOOP_TRIAGE_MODEL` | `triage_model` |
| `AUTOLOOP_IMPL_MODEL` | `impl_model` |
| `AUTOLOOP_TIMEOUT` | `impl_timeout` |
| `AUTOLOOP_TRIAGE_TIMEOUT` | `triage_timeout` |
| `AUTOLOOP_TEST_TIMEOUT` | `test_timeout` |
| `AUTOLOOP_REVIEWER` | `pr_reviewer` |
| `AUTOLOOP_MAX_RETRIES` | `max_retries` |
| `AUTOLOOP_MAX_STORY_POINTS` | `max_story_points` |
| `JEV_MODE` | `jev.mode` |

The other settings can only be set in the file.

# Auto-merge and the test guard

By default, autoloop never merges: a person does. You can let it merge its own PRs once it has a good track record in your repo. Leave this off until you've reviewed a fair number of its PRs yourself.

The test guard is a separate check, and useful without auto-merge too: it notices when a PR makes the tests weaker.

## When autoloop may merge

autoloop has to earn it. Three numbers from its past PRs must be good enough:

| Metric | Config Field | Default | Condition |
|--------|-------------|---------|-----------|
| First-attempt success rate | `auto_merge_success_threshold` | `0.90` | Must be strictly above |
| Human edit rate | `auto_merge_edit_rate_threshold` | `0.05` | Must be strictly below |
| Clean merge volume | `auto_merge_volume_floor` | `10` | Must be at or above |

Qualifying metrics are not enough on their own. Each PR must also meet these conditions:

- **Its last review passed.** With `--auto-fix`, a PR that fails review and passes after a fix can still merge. One that never passes is not merged (decision `skipped-review` in the run log).
- **Its attack found no fault,** if `review.depth` is `"attack"` and the change is risky. [Known limits](pull-requests.md#what-it-reports) don't stop the merge. If the attack found a fault or didn't finish, a person decides, also after a fix that worked (`skipped-attack` in the run log). See [Attack risky changes](pull-requests.md#attack-risky-changes).
- **CI passed in full.** A failed or cancelled job stops the merge (`skipped-ci-failed`), a skipped one doesn't. Only a cancelled `review-queue` job is ignored, because it doesn't test the PR.
- **No blocking label** is on the issue or the PR. `needs-human` always blocks, and `auto_merge_block_labels` adds more. Labels are read after CI finishes, just before merging, so one added while CI runs still counts. If they can't be read, the PR is not merged. Both cases are logged as `skipped-label`.
- **Its head is still the reviewed commit.** A commit pushed after the review stops the merge.

```toml
auto_merge = true
auto_merge_block_labels = ["needs-owner-review"]
```

## One verdict per module, or one for the repo

`auto_merge_promotion_level` sets how the numbers are added up:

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

## Which pull requests could be merged without you

The numbers above are about autoloop's record, and say nothing about the PR at hand. With a `[merge]` section, autoloop also says for each open PR whether it could be merged without you, and why. **It only says so.** It merges nothing, and `auto_merge` works as before, whatever it says.

```toml
[merge]
low_paths = ["docs/"]
high_paths = ["src/auth/", "migrations/"]
high_labels = ["ask-first"]
account = "example-owner"   # runs autoloop
```

The Review Queue gets a column "Merge", and `autoloop status` a line below the PR:

```
Needs you: 2
  PR #12 Explain the search box: can be reviewed
    low, would merge: only files in `merge.low_paths`, CI and the review passed
    https://github.com/acme-corp/widget/pull/12
  PR #14 Sort the list: can be reviewed
    medium, for the owner: no attack review of this change
    https://github.com/acme-corp/widget/pull/14
```

| Level | When | `would merge` if |
|---|---|---|
| `low` | All changed files are in `low_paths` | CI passed, and the last review of the newest commit passed |
| `medium` | Neither low nor high | The same, and an [attack review](pull-requests.md#attack-risky-changes) passed for exactly this change |
| `high` | A changed file is in `high_paths` or `protected_paths`, or the PR or an issue that it closes has one of the `high_labels` | Never |

Everything else is `for the owner`, with the first reason. Paths are compared as in `protected_paths`: a file is in `docs/` if its path starts with that. A renamed file counts with its old and its new path.

- **CI has to run.** A skipped job counts as passed in the CI column, but at least one job other than `review-queue` must have run and passed. If your CI skips changes to docs, they are `for the owner`.
- **To hold a PR back,** put `needs-human` or one of your `auto_merge_block_labels` on it or on an issue that it closes. The reason names the label.
- **In doubt, it is `high`:** if autoloop didn't build the PR, it comes from a fork, it goes into another branch than the default one, it doesn't say `Closes #N` for its issue, it changes more than 100 files (GitHub lists only these), or GitHub's answer can't be read.
- **An attack review runs only if `review.depth` is `"attack"` and the change looks risky.** To get one for another change, put the label `attack-review` on the PR and run `autoloop review-pr`.
- **A new commit needs a new review.** Merging the default branch into the PR is a new commit too, but the attack review still counts if the change stayed the same.
- **Accepted faults and known limits don't hold a PR back.** An attack that found nothing else has passed, and the reason names them: "and so did the attack review, with 1 accepted fault and 2 known limits". See [Accept a fault](pull-requests.md#accept-a-fault).
- **The settings are read from the default branch** as your clone knows it, together with `protected_paths` and `auto_merge_block_labels`. A PR can't change them for itself.

With these settings, the comment about a passed review starts with a hidden marker that names the commit and the change. A build posts this comment without `--auto-fix` too. Reviews from before you added the settings have no marker, so they don't count: run `autoloop review-pr` again. A marker counts only at the start of a comment by `merge.account`, or by `github-actions[bot]`.

A comment or a label doesn't refresh the Review Queue issue. After `autoloop review-pr`, run `autoloop review-queue`, or look at `autoloop status`, which asks GitHub each time.

### The log of what it said

`autoloop status`, and refreshes of the Review Queue on your machine, write to `~/.autoloop/<id>/merge_statements.jsonl`. It has a line for each change of what was said about one of autoloop's own PRs, and one for what became of it:

```json
{"time": "2026-01-31T09:00:00+00:00", "pr": 12, "commit": "0123abcd...", "level": "low", "verdict": "would merge", "reason": "only files in `merge.low_paths`, CI and the review passed"}
{"time": "2026-01-31T11:30:00+00:00", "pr": 12, "commit": "0123abcd...", "outcome": "merged"}
```

- `commit` is the newest commit of the PR at that time. If the one at the end is another one than the one of the last `would merge`, somebody changed the PR after that.
- `outcome` is `merged` or `closed`. It is written when autoloop next looks, so `time` can be later than the merge.
- A refresh in a GitHub workflow leaves no line, because its files are deleted at the end.

It has no titles, file names or account names. The reasons contain paths and labels from your settings.

## Test guard

With `test_integrity_guard = true`, `implement` checks that a pull request doesn't make the tests weaker to get them to pass. It looks at every changed file that matches `test_pattern`, and always at `conftest.py`. Functions in changed Python test files are compared between the merge base and the branch using `ast`; nothing is run. It also compares the [pytest options](#pytest-options-that-leave-tests-out) in config files, and looks again [after each automatic fix](#after-an-automatic-fix).

**Violations** weaken a test, or may do so. The issue and the PR get `needs-human`, and auto-merge is skipped (`skipped-integrity` in the run log). **Changes** keep every check and block nothing. A PR comment lists up to 40 of each, with the test and the reason; the console log has all of them.

| Edit | Result |
|---|---|
| Test deleted, or no longer collected because of its name, class or file | violation |
| Assertion, `raises` block or `assert_…()` call removed, changed, or moved under a condition, loop, `try` or early `return` | violation |
| Expected value replaced by a name or any other expression (`== 0` becomes `== want.code`), because the guard can't tell whether it holds the right value | violation |
| `parametrize` case or fixture `params` value removed or changed | violation |
| Test skipped, marked `xfail`, or given a decorator the guard doesn't know | violation |
| The checked function patched, a name used in a check set differently, or code outside a test that changes an object or can stop the file | violation |
| `--deselect`, `--ignore`, `--ignore-glob`, `-k` or `-m` added to `addopts`, or given another value; `--collect-only` or `@file` added | violation |
| Test renamed, with every check kept | change |
| Parameters, decorators or setup changed, with every check kept. This includes removing a whole `parametrize` mark whose values no check uses | change |
| Expected dict that gained keys, with every old value kept | change |

- **Same name:** every old assertion must still be there, in the same order and under the same conditions.
- **Name gone:** it counts as a rename only if exactly one new test in the same file has the same parameters, decorators and body, apart from added assertions and expected dicts that gained keys. Otherwise it is a deletion.
- **Helpers:** functions with assertions follow the same rules as tests.
- **From the diff:** text from `test_integrity_patterns` and broad `except` handlers in added lines are always violations. Test files that aren't Python, or don't parse, get a line-based scan of their diff, and one that no longer parses is also a violation.
- **In doubt, it flags.** Anything the guard can't decide is a violation.

### After an automatic fix

After the `--auto-fix` rounds, and after the fix that follows an [attack](pull-requests.md#one-attack-one-fix-one-check), the guard looks at the pull request again, always before auto-merge and also if `auto_merge` is off. It takes the commit that the last review looked at, not your local branch. If that commit can't be compared, that is a violation.

A second comment lists only what is new, with the same label and the same effect on auto-merge as before. If nothing is new, there is no comment. If the fix changed files under `protected_paths`, they get the same comment and label as after the build. `needs-human` stays, also if a fix repairs the test: a person takes it off.

A fix that you start yourself with `autoloop fix-pr` is not checked.

### Pytest options that leave tests out

The guard reads `addopts` in `pytest.toml`, `.pytest.toml`, `pytest.ini`, `.pytest.ini`, `pyproject.toml`, `tox.ini` and `setup.cfg`, in any folder. Options that were there before don't matter, also if they moved to another of these files. Another value for `-k` or `-m` is a violation, because the guard can't tell which of the two selects more tests. So is a file that can't be parsed any more.

### Known limits

- **Changed setup:** the guard can't judge whether it still tests the right thing, such as an easier input (`run("fox")` becomes `run("")`) or a removed `parametrize` mark. That's why those edits are listed: read them in the comment. A helper in another file that does less or skips is only listed if the test's call of it is new. An [attack review](pull-requests.md#attack-risky-changes) can find more of them.
- **Other ways to leave tests out:** settings such as `testpaths` or `python_files`, and options in `verify_cmd`, in a CI workflow or in `PYTEST_ADDOPTS`, are not looked at. In `addopts`, these get through: `-p no:python`, `-o` with a setting such as `python_functions=…`, test paths, and new content of an `@file` that was there before.
- **Deleted config files:** pytest may then use another one that was there before. Its options don't count as new.

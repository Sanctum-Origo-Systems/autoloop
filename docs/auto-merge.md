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
- **Its attack found nothing,** if `review.depth` is `"attack"` and the change is risky. If the attack found a fault or didn't finish, a person decides, also after a fix that worked (`skipped-attack` in the run log). See [Attack risky changes](pull-requests.md#attack-risky-changes).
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

## Test guard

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

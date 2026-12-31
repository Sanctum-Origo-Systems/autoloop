# Mutation tests

A mutation test checks your tests: it plants a small bug and sees whether they notice. This is off by default. Turn it on in `autoloop.toml`:

```toml
[mutation]
mode = "changed-lines"
```

With `[mutation] mode = "changed-lines"`, implement makes small changes (mutants) to the lines a PR changed and runs the tests against each one. A good test suite notices them. Each mutant has one of three outcomes:

- **Killed:** the tests failed, or the run was stopped for going over `mutation.memory_limit`.
- **Survived:** the tests passed, so nothing checks that line closely enough.
- **Timed out:** the tests didn't finish within `mutation.timeout`. This is neither killed nor survived, because a slow machine gives the same result as an endless loop.

Only one build at a time runs its mutation check on a machine. Another one waits, because the check can use all processor cores, and slow tests time out.

The kill rate is `killed / (killed + survived)`. Timed-out mutants are listed separately and don't change it.

## When a result is not scored

The tests first run on the unmutated code, with the same timeout and memory limit. If they fail, they run once more, in case a test is flaky. If they pass then, the build goes on, and the log and the pull request name the tests that failed the first time as probably flaky. AutoLoop reads the names from the summary that pytest prints. With another test runner, the log and the pull request only say that the first run failed.

The result is not scored, and no kill rate is shown, when:

- the tests fail twice on the unmutated code, time out or go over the memory limit (no mutant runs then), or
- at least 2 mutants timed out and they are more than a quarter of the mutants that ran.

With `mutation.threshold` above `0`, a result that is not scored fails the gate. Implement then posts the reason on the issue and labels it `needs-human` without another attempt, because new code can't fix a timeout setting. With `threshold = 0` the build continues, and the PR comment says why the result was not scored. A single timed-out mutant never fails a build.

### When the tests pass normally but fail here

The first run differs from the normal test run (`verify_cmd`) in three ways:

- It sets `PYTHONDONTWRITEBYTECODE=1`, and `PYTHONPYCACHEPREFIX` to an empty temporary folder, so that no mutant is tested with old bytecode. A test that expects `__pycache__` next to the source then fails, for example.
- It uses `mutation.test_cmd`, if you set it.
- `mutation.timeout` and `mutation.memory_limit` apply instead of `test_timeout`.

The log shows the last 40 lines of the test output. The comment gives the reason first, and then up to 1,500 characters from the end of the output. If the tests failed, both also give the command that repeats the run with the two variables.

### When the tests need too much memory

`mutation.memory_limit` is for all processes of the test run together, so the cause is not necessarily the code of the issue. Run fewer test processes in parallel, or raise the limit. When the tests pass but use 90% of the limit or more, the log says how much they used.

### The default branch is checked first

If the default branch's own tests are broken, builds fail too, whatever the agent does. So with `mutation.threshold` above `0`, implement runs these tests once on the latest default branch before the first build of a run, and before it changes any label. If nothing is ready to build, it skips the check.

- **The tests fail:** they run once more, in case a test is flaky. If they fail again, the log shows a warning, the end of the test output and the command to repeat the run. The builds still run, because a failure here doesn't prove that they will fail: a new worktree may lack something that the agent sets up, such as `.venv`, or the project may have no tests yet.
- **The tests time out or go over the memory limit:** a warning, and the run goes on. The timeout is the larger of `test_timeout` and `mutation.timeout`, because a new folder may first have to install its packages.
- **The tests pass:** the run goes on. The pass is remembered, so the next run skips the check until the default branch has a new commit, or the test command, the timeout, the memory limit or `implement.isolation` changes.

With [worktree isolation](how-it-works.md#worktree-isolation), the check uses a temporary worktree and leaves your checkout alone. Without it, the check resets your checkout to the default branch, as each build does.

If the default branch passed and the tests then fail in a build, the comment on the issue says so: the cause is probably in the change.

### Private data in comments

Comments can be public. AutoLoop cleans the test output before it puts it in one, also when the normal tests fail. The work folder is shown as `.`, and [what AutoLoop cleans everywhere](how-it-works.md#what-autoloop-posts-in-public) applies too. The log on your machine shows the output of the first run unchanged.

## Choosing `mutation.timeout`

Use about three times what `mutation.test_cmd` (or `verify_cmd`) takes on the machine that runs AutoLoop. If the first run takes more than half of the timeout, a warning gives the measured time and a value to set. A much higher value only makes mutants with an endless loop take longer.

## Running the changed tests first

Without this, every mutant runs against all your tests. The tests that came with the change often catch it already, so AutoLoop can run those first. Say how to run a list of test files, here for pytest:

```toml
[mutation]
mode = "changed-lines"
targeted_cmd = "uv run pytest -q -x {files}"
```

For each mutant, the test files that the pull request added or changed run first. If they catch it, it is killed, and the next mutant follows. If they don't, or if the mutant makes pytest skip them all, the full command (`mutation.test_cmd` or `verify_cmd`) runs as usual. Only that decides that a mutant survived. The log says how many mutants the changed tests caught, and how many needed the full command.

- **`{files}`** is replaced with the paths, already quoted for the shell. Don't put quotes around it.
- **With a coverage minimum,** such as `--cov-fail-under` in pytest's `addopts`, add `--no-cov` to `targeted_cmd`. Otherwise the command can fail without a failing test, and the mutant counts as killed.
- **Which files:** those that match `test_pattern` and that pytest collects by default (`test_*.py` and `*_test.py`). If the pull request changes none, only the full command runs.
- **A check first:** the changed tests run once on the unmutated code. If they fail, find no tests, time out, go over the memory limit or are too many for one command, only the full command is used, and the log says why. With more than one worker, they also run once in a copy of the repo.
- **Limits:** `mutation.timeout` and `mutation.memory_limit` apply to each of the two commands. If the changed tests time out, the mutant counts as timed out, and the full command doesn't run for it. The result can then differ from that of the full command alone, in which another test might have failed before the one that hangs. It can also differ the other way: a changed test catches the mutant, but the full command alone would time out in a test that didn't change.
- **The full command has to run these test files too.** Otherwise a mutant could be killed that the full command alone would let survive.

What it saves depends on how many mutants the changed tests catch. An example, measured on one pull request of AutoLoop itself, with 13 mutants and a full command of 1,417 tests that takes 17 seconds: the changed tests caught 11 mutants, so only 2 needed the full command. The mutation check took 90 seconds instead of 147, and 120 instead of 197 when it was repeated on a busier machine. The killed and surviving mutants were the same. Both commands stopped at the first failure (`-x`).

## Choosing `mutation.workers`

With the default of `1`, mutants run one after the other. A higher value tests several at once, each worker in its own temporary copy of the repo. The results are meant to be the same, only faster. Start with `2`. Go up to the number of CPU cores divided by the number of cores one test run keeps busy: for tests that use a single core on an 8-core machine, that is at most `8`. If tests already use all cores (e.g. `pytest -n auto`), keep `1`. Before the first mutant, there are two extra rounds of test runs, so a few quick mutants gain little.

Copies hold tracked and untracked files, but no ignored ones such as `.venv/` or `.env`. The test command must work without those, or one worker is used.

### Memory

All workers together stay within 75% of the available memory on Linux, or 50% of the physical memory elsewhere. AutoLoop starts at most that amount divided by `mutation.memory_limit` workers. With the default limit of 4096 MB, 2 workers need about 11 GB available on Linux. If fewer workers start than you asked for, set `mutation.memory_limit` closer to what your tests need. A container's own memory limit is not taken into account, so choose a lower value there. Each worker also needs at least 2 mutants.

### Checks

Before any mutant runs in a copy, AutoLoop checks that:

- the unmutated tests pass in all copies at the same time, each within twice `mutation.timeout` and within `mutation.memory_limit`;
- the tests load each mutated file from their own copy, and only from there. With an editable install, for example, they may load it from the original repo, or a command they start may do so. Mutants in such files run one at a time in the repo itself, and the output names the files;
- the tests fail when the mutated files are broken on purpose.

If the first or last check fails, one worker is used and the output says why. A mutant that times out next to others is run again alone, and only that second result counts.

These checks can't notice a script that the tests run straight from the original repo by its full path. They also can't catch tests that clash only now and then, for example over a fixed port or a shared file or database. Such a clash can make a test fail and count a mutant as killed that should have survived. If kill rates differ between runs, or if your tests share anything outside the repo, use `mutation.workers = 1`.

## If you upgraded from v0.27.0 or earlier

Kill rates can drop, because timeouts no longer count as kills. If a `mutation.threshold` that used to pass now fails, check the timed-out mutants and the timeout first.

All the settings are listed under [Mutation tests](settings.md#mutation-tests) in the settings reference.

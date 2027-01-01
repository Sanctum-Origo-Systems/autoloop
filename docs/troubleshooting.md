# Troubleshooting

**Start with `autoloop doctor`.** It checks your tools, your logins and your settings, and says how to fix what's wrong. `autoloop status` shows [what needs you](review-queue.md#what-needs-you), what is running and what comes next.

| What you see | What to do |
|---|---|
| Triage says `rejected` | The issue is missing something, usually testable acceptance criteria. Read its comment, edit the issue, remove the label and run triage again. See [Writing good issues](writing-issues.md) |
| `No more ready issues` | Run `autoloop triage`. If an issue is `ready` but skipped, look for a second label, an open PR that closes it, or a `Depends on:` line. See [If someone else is already on it](how-it-works.md#if-someone-else-is-already-on-it) and [Put issues in order](writing-issues.md#put-issues-in-order) |
| `needs-human` on an issue or PR | autoloop stopped and needs you. The last comments say why, and [where the code of a failed build is](how-it-works.md#if-a-build-fails). Fix the cause, remove the label and run it again |
| `Run stopped:` and a reason | A call of Claude or GitHub failed, for example because your usage limit is reached. The issue is `ready` again. Fix the cause or wait for the limit to reset, then run it again. See [If Claude or GitHub can't be reached](how-it-works.md#if-claude-or-github-cant-be-reached) |
| An issue stays `in-progress`, but nothing is running | The build was ended by `kill -9` or a power cut, or GitHub couldn't be reached when you stopped it. Label the issue `ready`: `autoloop status` lists it with the command. See [If you stop a build](how-it-works.md#if-you-stop-a-build) |
| It says a Claude Code session is active | Close it, or open it from the parent folder. If `implement` says so, `isolation` is `"off"`, and removing that setting helps too. See [Worktree isolation](how-it-works.md#worktree-isolation) |
| The tests pass for you, but a build says that a package or a file is missing | Builds run in a separate folder without the files that git ignores. See [what to do about packages and `.env`](how-it-works.md#worktree-isolation) |
| `Nothing was pushed, because the build's commits contain what was only in your checkout` | The agent committed a private file or an unpushed commit of yours. Get missing files back with the command in the output, remove the label and build again, or [build in a separate folder](how-it-works.md#builds-in-your-own-checkout) |
| `review-pr` or `fix-pr` can't check out the branch | You probably have it checked out yourself. Switch to another branch in your folder, then try again |
| The build is stopped at the time limit | Raise `impl_timeout`, or `test_timeout` if your tests are the slow part. See [Models and time limits](settings.md#models-and-time-limits) |
| `Warning: the tests fail on main ... before any change` | The tests fail in a build's folder under the mutation settings, before an agent changes anything. The builds still run. Look at the test output in the log: if tests are broken, repeat the run with the command there and fix them on the default branch. If something is missing that the agent sets up, or the project has no tests yet, you can ignore the warning. See [The default branch is checked first](mutation-tests.md#the-default-branch-is-checked-first) |
| `Run stopped: GitLab: 401 Unauthorized`, or `The token lacks …` | Log in to GitLab again, or create a token with [the permissions that autoloop needs](setup.md#doctor-for-a-project-on-gitlab), then run `autoloop doctor` |
| `Run stopped:` with a model error | Your `claude` is probably too old for that model. See [Prerequisites](../README.md#prerequisites) |
| Agents can't edit files or run commands | The rules in `.claude/settings.json` must be on the default branch on GitHub. Merge them, then run `autoloop doctor` |
| GitHub refuses the push of a workflow file | Run `gh auth refresh -s workflow`, then try again |
| `autoloop-mcp` doesn't start after an update | Install again with the `mcp` extra. See [Using autoloop from Claude](mcp.md#set-it-up) |
| A PR says `CI not run` | A CI job was cancelled, or no machine was free for it. Start the job again on GitHub |
| A PR has conflicts or failing checks | Run `autoloop fix-pr <number>`. See [Fix one PR](pull-requests.md#fix-one-pr) |
| Something changed after an update | Read [what changed in each version](upgrading.md#what-changed-in-each-version) |

**Still stuck?** [Open an issue](https://github.com/Sanctum-Origo-Systems/autoloop/issues) with the output of `autoloop version` and `autoloop doctor`. Remove any keys or private text first.

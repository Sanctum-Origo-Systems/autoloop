# Setting up a repo

This page is for a repo on GitHub. For a project on GitLab, an early version, follow [GitLab](gitlab.md) instead: `autoloop setup` doesn't work there yet.

First install what's listed under [Prerequisites](../README.md#prerequisites).

- **macOS**: fully supported (local mode)
- **Linux**: fully supported (local + unattended/VPS mode)
- **Windows**: not supported

## Install autoloop

Replace `<tag>` with the latest version from the [tags page](https://github.com/Sanctum-Origo-Systems/autoloop/tags) (e.g. `v0.35.1`). Pinning a tag is recommended; `@main` tracks unreleased changes:

```bash
uv tool install git+https://github.com/Sanctum-Origo-Systems/autoloop@<tag>
```

Verify it worked:

```bash
autoloop version
```

With pip instead of uv:

```bash
pip install git+https://github.com/Sanctum-Origo-Systems/autoloop@<tag>
```

## Run setup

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

Agents will be allowed to edit and delete files, commit, switch branches and run the two commands above, and install the packages that package.json names.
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

## Flags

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

## Without a pull request: `autoloop init`

`autoloop init` writes the same files into the current folder instead, without detecting anything, committing or opening a pull request. Use it before the repo is on GitHub, or in scripts: `autoloop init --repo owner/repo --verify-cmd "pytest"`. It must run in the root of a clone whose `origin` is `--repo`, unless you pass `--force`.

For a project on GitLab, it finds the repo by itself and writes no workflow. See [GitLab](gitlab.md#4-add-autoloop-to-your-project).

Two more flags: `--dry-run` shows what it would write, and `--skip-labels` creates no labels on GitHub.

## Check it with `autoloop doctor`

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
✓ Worktree isolation: enabled (implement runs in ~/.autoloop/…, without ignored files such as .env or node_modules)
```

Doctor runs your test command in your own checkout, but builds run in [a separate folder](how-it-works.md#worktree-isolation) without the files that git ignores. If your tests need such files, for example `.env`, set `isolation = "off"` under `[implement]` in `autoloop.toml`.

Doctor reports the default branch in use (`default_branch` from `autoloop.toml`, else `origin/HEAD`, else `main`) and fails if `origin/<branch>` does not exist. The examples here assume `main`.

Implement runs pass `origin/main:.claude/settings.json` to `claude -p` via `--settings`. Doctor fails if that file can't be read or the installed CLI lacks `--settings`, because implement runs would then have no permission rules. It warns if `permissions.allow` is empty, warns if `test_pattern` is empty (the test-file and mutation gates are then off), and warns if the repo has no `CLAUDE.md` (triage and implement prompts then say so in place of the project conventions).

`autoloop doctor --live` also runs a paid probe (off by default): it calls `claude -p` in a throwaway worktree of `origin/main` and passes if the agent can write and commit a file and its `git push` to a nonexistent remote is denied. The worktree and branch are removed afterwards, and the probe's cost is printed.

Each check reports pass or fail with a fix suggestion. Exit code 0 if all pass, 1 if any fail. Run this once after merging the setup pull request and again if implementations start failing unexpectedly.

### Doctor for a project on GitLab

With [`forge = "gitlab"`](settings.md#repo-and-commands), doctor checks these things in place of `gh`:

- `glab`, GitLab's command line tool, is installed, in version 1.33 or newer
- the login works, and the project can be reached
- the login has the permissions it needs, with `review.depth = "attack"` also User: Read. To find out, doctor asks for issues and merge requests with the number 0, which never exist, so nothing is changed
- `git fetch` and `git push` work. Both are dry runs: no branch is created
- a merge closes the issue. A project [can turn that off](how-it-works.md#on-gitlab)
- the labels that builds use are there
- `autoloop.toml` has no setting that doesn't work with GitLab yet

The page about GitLab shows [which permissions a token needs](gitlab.md#2-create-a-token) and [how to log in](gitlab.md#3-log-in). Builds work without Job and Pipeline, but `status` and `fix-pr` need them. A token in the variable `GITLAB_TOKEN` comes before every other login. A personal token without single permissions needs the scope `api`, and `write_repository` for git over HTTPS.

Doctor says what it can't find out: when the login expires, whether rules of the project refuse a push to a branch named `autoloop/…`, and in a public project, whether the token may read what others can't see. No part of a token is shown.

`implement` checks the login, the permissions and the push once itself, before each run. `fix-pr` checks the login and the push, and `review-pr` the login and the permissions for its comments and labels. If something is wrong, the run stops with the reason and exit code 1. No agent is started, and no label is changed. `autoloop run` checks the same as `implement` before it starts a build, and [tries again later](how-it-works.md#build-until-nothing-is-left) if something is wrong.

Next: [write your first issue](writing-issues.md).

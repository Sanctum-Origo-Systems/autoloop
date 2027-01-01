# GitLab

autoloop turns an issue into a merge request: you write the issue, Claude builds it on your machine, tests it and reviews it, and you decide what gets merged. This page takes you from nothing to your first merge request on gitlab.com. The examples are for a Python project.

**This is an early version.** It is made for macOS and Linux. It has been tried much less than autoloop on GitHub, and on a Mac not at all yet.

| Works | Doesn't work yet |
|---|---|
| `init`, `doctor`, `implement`, `run`, `status`, `review-pr`, `fix-pr`, `prune` | `setup`, `triage`, `plan`, `upgrade`, `eval`, `jev-report`, and the commands for GitHub's workflows |
| Projects on gitlab.com, public or private, also in groups within groups, with any default branch, with or without a pipeline | [Your own GitLab server](#your-own-gitlab-server) |
| You merge | Merging by itself (`auto_merge`, the `[merge]` section) |

So you choose yourself which issues are ready, and split big ones by hand.

## 1. Install the tools

You need `git`, [uv](https://docs.astral.sh/uv/getting-started/installation/), [glab](https://gitlab.com/gitlab-org/cli#installation) (GitLab's own command line tool) and Claude Code 2.1.358 or newer. On a Mac with [Homebrew](https://brew.sh):

```bash
brew install uv glab
claude update
claude --version
```

On Linux, follow the two links. Then install autoloop. Replace `<tag>` with the newest version on the [releases page](https://github.com/Sanctum-Origo-Systems/autoloop/releases); v0.35.1 and older don't know GitLab:

```bash
uv tool install git+https://github.com/Sanctum-Origo-Systems/autoloop@<tag>
```

If your shell doesn't find `autoloop` afterwards, run `uv tool update-shell` and open a new terminal.

## 2. Create a token

autoloop needs a login to GitLab. Give it one that can do only what it needs, in this one project:

1. Open [the page for a new fine-grained token](https://gitlab.com/-/user_settings/personal_access_tokens/granular/new). To get there by hand: your avatar > **Edit profile** > **Access** > **Personal access tokens** > **Generate token** > **Fine-grained token**.
2. Enter a name, such as `autoloop`, and a description. The token works for a year if you don't choose another date.
3. Under **Group and project access**, choose **Only specific groups or projects I have access to**, and add your project.
4. Under **Add resource permissions**, in the tab **Group and project**, choose these:

   | Resource | Permissions |
   |---|---|
   | Project | Read |
   | Work Item | Read, Create, Update |
   | Merge Request | Read, Create, Update |
   | Branch | Read |
   | Label | Read, Create |
   | Pipeline | Read |
   | Job | Read |

5. Select **Generate token**. GitLab shows the token only once, so leave that page open until step 3 is done.

**Label: Create** is only for `autoloop init`. Without it, you create the labels yourself. Builds don't need **Pipeline** and **Job**, but `status`, `fix-pr` and `doctor` do. For [`review.depth = "attack"`](settings.md) or `review-pr --depth attack`, the token also needs **User: Read**, in the tab **User**.

autoloop doesn't hand this login to Claude or to your tests. But code that runs on your machine, such as your tests, could read it from where `glab` keeps it. That is one reason for a token that is only for this project.

## 3. Log in

First start this in a terminal. It prints nothing and waits:

```bash
glab auth login --hostname gitlab.com --stdin
```

Now copy the token from GitLab's page, paste it into the terminal, and press Enter and then Ctrl-D.

It warns that it couldn't look up your username. That is fine: the token may not read your account. But a wrong token gives the same warning, so check it in the folder of your project:

```bash
cd your-project
glab issue list
```

If you see your issues, or that there are none, the login works. If you see `401 Unauthorized`, log in again. Then you can close GitLab's page. From now on, `glab` can only do what this token may do.

For `git fetch` and `git push`, autoloop uses the access that git already has in your clone, such as an SSH key. If you can't push there yet, add **Code: Download, Push** to the token, and `--setup-git-credential-helper` to the end of the command. Git then uses this token for everything on gitlab.com over HTTPS.

## 4. Add autoloop to your project

**Find the command that runs your tests.** autoloop builds in a fresh copy of your project, without your virtual environment. So let `uv run` install what the tests need:

| Your project | Command |
|---|---|
| `pytest` is in the dependencies or the group `dev` of `pyproject.toml` | `uv run pytest` |
| `pytest` is in an extra, such as `dev` under `[project.optional-dependencies]` | `uv run --extra dev pytest` |
| It has a `requirements.txt` and no `pyproject.toml` | `uv run --with-requirements requirements.txt --with pytest python -m pytest` |

Run it. **All tests must pass**, because autoloop opens a merge request only if they do. If some fail, fix or skip them first.

If uv makes a file `uv.lock`, commit it, so that each build gets the same versions.

**Write autoloop's files,** in your clone and on its default branch, with your command:

```bash
autoloop init --verify-cmd "uv run --extra dev pytest"
```

It finds the project by itself and never overwrites a file. It writes two files, adds two lines to `.gitignore`, and creates the labels:

- `autoloop.toml`: the [settings](settings.md), such as the test command. If your tests aren't in a folder `tests` at the top, set `test_pattern` to what matches them, for example `"*test_*.py"`.
- `.claude/settings.json`: what Claude may do in this project. It may edit, commit and run your tests, but not push, reset or force-delete. This also goes for Claude when you use it here yourself.

**Commit them.** At the end, `init` prints the commands. The files must be in the default branch on GitLab, because builds read them from there. If you have a `CLAUDE.md`, commit it too: builds see only what is committed.

**Check everything:**

```bash
autoloop doctor
```

It names each thing that is missing, and how to fix it. Lines with `!` are only warnings.

## 5. Write the first issue

Take something small and clear. Say what you want and how you'll know that it works, for example:

```
## Type
feature

## Summary
Add a --verbose flag that prints each processed file

## Acceptance Criteria
- [ ] With --verbose, each file name is printed on its own line
- [ ] Without it, the output is the same as before
```

For a bug, write `bug` below `## Type`, so that the merge request's title starts with `fix:` and not with `feat:`.

Give it the label `ready`. Of several, those with the label `p0` come first, then `p1` and `p2`. More in [Writing good issues](writing-issues.md). Claude does what the issue says, so read one from somebody else carefully before you label it.

## 6. Build it

With the number of your issue:

```bash
autoloop implement --issue 12 --auto-fix
```

Claude writes the code and the tests, autoloop runs your tests, a second Claude reviews the change, and then there is a merge request. If the review found something, `--auto-fix` has Claude fix it. autoloop pushes a branch `autoloop/…` to the project, and comments on the issue, both under your name. A build takes a while, and counts towards the usage limits of your Claude plan. [What it costs](../README.md#what-it-costs)

Read the merge request as you would a colleague's. Merge it, and GitLab closes the issue. If it isn't right, close it, make the issue clearer, change its label back to `ready` and build again.

## Then

| Command | What it does |
|---|---|
| `autoloop status` | Show what needs you, what is running and what comes next |
| `autoloop run --auto-fix` | Build all `ready` issues one after another, and wait for your merges in between |
| `autoloop fix-pr 5` | Fix conflicts or a failed pipeline of merge request !5 |
| `autoloop review-pr 5` | Review merge request !5 once more |

The other pages are written for GitHub. Where they say "pull request" or "PR", they mean merge requests too. [What else is different on GitLab](how-it-works.md#on-gitlab)

- Confidential issues are left alone.
- Git runs no hooks when autoloop fetches or pushes, so that they don't get the login. `git lfs` needs one to push, so it doesn't work.
- To have a colleague as the reviewer of each merge request, set `pr_reviewer` to their username.

## If something doesn't work

Run `autoloop doctor` first, then look at [Troubleshooting](troubleshooting.md). If the token has expired or lacks a permission, create a new one as in step 2 and log in as in step 3.

If that doesn't help, [open an issue](https://github.com/Sanctum-Origo-Systems/autoloop/issues) with the output of `autoloop version` and `autoloop doctor`. Take out private names first.

## Your own GitLab server

This doesn't work yet: autoloop only asks gitlab.com, and nothing has been tried with another server. `autoloop init` says so and stops.

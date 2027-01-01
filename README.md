# autoloop

autoloop turns GitHub issues into pull requests. You write an issue, autoloop has Claude build it, test it and review it, and you decide what gets merged.

- **It does:** sort your issues, split big ones, write the code and the tests, check its own work and open a pull request (PR).
- **It doesn't:** merge anything or push to your main branch. That stays with you, unless you [turn on auto-merge](docs/auto-merge.md) later.

It works best on small, clear issues in a repo with good tests. It runs on macOS and Linux, not on Windows.

**Your project is on GitLab?** There is an early version for gitlab.com: follow [this page](docs/gitlab.md) instead of this one.

## Prerequisites

- **Python 3.13+**
- **uv** (recommended): [install](https://docs.astral.sh/uv/getting-started/installation/) or use pip instead
- **Node.js 18+**: only needed to install the Claude Code CLI with `npm`, as below
- **GitHub CLI (`gh`)**: [install](https://cli.github.com/) then run `gh auth login`
- **Claude Code CLI (`claude`) v2.1.358 or later**: `npm install -g @anthropic-ai/claude-code@latest`, then check with `claude --version` (requires a paid Claude plan or a Claude Console account; the free plan doesn't include Claude Code)
  - **Which Claude models you can use depends on the installed `claude` CLI version** (and your plan). autoloop passes `triage_model`, `impl_model` and `review_model` straight to `claude --model`, so a model newer than your CLI fails at run time. Upgrade the CLI before switching to a newer model.
  - The default `impl_model` (and `review_model`) is `claude-opus-5-6`, which is tested on CLI v2.1.358. Older CLIs such as 2.1.160 can't run it. Upgrade, or set `impl_model` in `autoloop.toml` to a model your CLI supports.
  - Implement runs pass permission rules with `--settings`, so the CLI must support that flag. `autoloop doctor` checks this.
- A GitHub repo with a test command (`pytest`, `npm test`, `make test`, etc.)

## Get your first pull request

**1. Install autoloop**

```bash
uv tool install git+https://github.com/Sanctum-Origo-Systems/autoloop@v0.35.1
```

**2. Add it to your repo**

```bash
cd your-repo
autoloop setup
```

It finds your test command, shows what it will add and what Claude will be allowed to do, and asks before it changes anything. Then it opens a PR. Merge that PR and check that all is well:

```bash
git pull
autoloop doctor
```

**3. Write an issue on GitHub**

Say what you want and how you'll know it works. For example:

```
## Summary
Add a --verbose flag that prints each processed file

## Type
feature

## Expected Behavior
With --verbose, each file name is printed as it's processed.
Without it, nothing changes.

## Acceptance Criteria
- [ ] --verbose prints each file on its own line
- [ ] The output without the flag is the same as before
```

"Make it better" is too vague, and autoloop will turn it down. More in [Writing good issues](docs/writing-issues.md).

**4. Let autoloop build it**

```bash
autoloop triage --drain          # reads new issues, marks the clear ones "ready", splits big ones
autoloop implement --auto-fix    # builds one, reviews it, fixes what it finds, opens a PR
```

If you have Claude Code open in the same folder, close it before you run triage. The build runs in a separate folder and leaves yours alone. If your tests need files that git ignores, such as `.env`, [change that](docs/how-it-works.md#builds-in-your-own-checkout).

**5. Review the PR and merge it**

Read it as you would a colleague's. If it isn't right, close it, make the issue clearer and try again.

## What it costs

In this repo, a build costs $1.70 on average, including its review, and 81% pass on the first try. That's what Claude Code reported for 289 builds up to December 28, 2026. On a Pro or Max plan, builds count towards your usage limits. Our [live report](EVAL.md) has the details.

## Everyday commands

| Command | What it does |
|---|---|
| `autoloop triage --drain` | Read new issues, mark the ones that are ready and split big ones |
| `autoloop implement --auto-fix` | Build the next ready issue |
| `autoloop run --auto-fix` | Build one issue after another until nothing is left, and wait for your merges in between |
| `autoloop fix-pr 42` | Fix conflicts or failing checks on a PR |
| `autoloop status` | Show what needs you, what is running and what comes next |

[All commands](docs/commands.md)

## Update

```bash
uv tool install --force git+https://github.com/Sanctum-Origo-Systems/autoloop@<new version>
autoloop upgrade      # in each repo: shows what it needs and opens a PR
```

The newest version is on the [releases page](https://github.com/Sanctum-Origo-Systems/autoloop/releases). [What changed in each version](docs/upgrading.md#what-changed-in-each-version)

## Learn more

| | |
|---|---|
| **Using it** | [Setting up a repo](docs/setup.md) · [GitLab](docs/gitlab.md) · [Writing good issues](docs/writing-issues.md) · [How it works](docs/how-it-works.md) · [Reviewing and fixing PRs](docs/pull-requests.md) · [The Review Queue and labels](docs/review-queue.md) |
| **Running it by itself** | [On a schedule](docs/scheduling.md) · [From Claude or your phone](docs/mcp.md) · [Auto-merge and the test guard](docs/auto-merge.md) |
| **Looking things up** | [Settings](docs/settings.md) · [Commands](docs/commands.md) · [Upgrading](docs/upgrading.md) · [Mutation tests](docs/mutation-tests.md) · [Jev, an experiment](docs/jev.md) |

## Get help

Start with `autoloop doctor`, then [Troubleshooting](docs/troubleshooting.md). Still stuck? [Open an issue](https://github.com/Sanctum-Origo-Systems/autoloop/issues).

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) first, and comment on an issue before you start work on it. For anything else, write to andywidjaja@gmail.com.

## License

[Apache 2.0](LICENSE)

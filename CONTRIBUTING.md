# Contributing to autoloop

Bug reports, ideas and pull requests are welcome.

## Before you start

**Comment on the issue first, and wait for a reply before you write code.** Autoloop builds many of its own issues, often within hours of filing. A short comment lets us hold the automated build so that two people don't fix the same thing.

- Once a maintainer agrees that you're taking an issue, it gets the `external` label and autoloop leaves it alone.
- An issue labelled `in-progress` or `in-review` is already being built.
- An issue labelled `needs-human` or `needs-design` needs a decision from a maintainer first.
- For something new, open an issue before a pull request. Small documentation fixes don't need one.

## Reporting a bug

Include the version (`autoloop version`), what you expected, what happened and the smallest example that shows it. Use made-up names and text, never real people, companies or messages. Remove API keys and other secrets from any output you paste.

## Set up

You need Python 3.13 or later and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/Sanctum-Origo-Systems/autoloop.git
cd autoloop
uv sync --all-extras
uv run pytest -n auto --maxprocesses 8
```

## Pull requests

- Branch from `main` and keep each pull request to one issue.
- Link the issue in the description, e.g. `Closes #123`.
- Every new function gets a test, and every fix gets a regression test that fails without it.
- Start the title with `fix:`, `feat:`, `docs:`, `test:`, `refactor:` or `chore:`, and end it with the issue number, e.g. `fix: read every dependency in a list (#123)`.
- The core package uses only the Python standard library. Please ask before adding a dependency.
- Documentation: the README is one page for new users. Details go in the page under `docs/` that they belong to, and a new setting goes in `docs/settings.md`.
- If a change means that repos already using autoloop need an edit, such as a new label, permission rule or workflow line, add a step for it to `autoloop upgrade` in `src/autoloop/upgrade.py`, with a test. `autoloop init` never rewrites existing files.

Run these before you push:

```bash
uv run pytest -n auto --maxprocesses 8
uv run ruff check
uv run ruff format --check
```

[CLAUDE.md](CLAUDE.md) has the project layout and the rest of the coding conventions.

### Using AI tools

AI-assisted pull requests are fine; autoloop is built that way too. Read and test the change yourself before you open it, and be ready to answer questions about it.

## What happens next

- For a first-time contributor, GitHub holds the automated checks until a maintainer approves them.
- The checks run on Ubuntu. If your change could behave differently on a Mac, see [macOS](#macos).
- A maintainer reviews every outside pull request and makes the final decision. We may ask for changes, or finish small gaps in a follow-up.
- Merges go through a queue, so an approved pull request can take a little while to land.

## macOS

The automatic checks include macOS only for releases, so a problem that only shows on a Mac can reach `main` unnoticed. The `macos-check` label marks the pull requests where that is most likely.

- **What it does:** it reminds maintainers to test on macOS after the merge. The label doesn't start a run, and it doesn't hold up the merge.
- **Which changes get it:** any that could behave differently on a Mac, such as starting or stopping processes, signals, sockets, file handling, scheduling, or code that checks the platform.
- **Who adds it:** a maintainer. Contributors can't add labels, so if your change is one of these, say so in the pull request.

After a labelled pull request is merged, a maintainer runs the tests on the merge commit:

```bash
gh workflow run ci.yml -f ref=<merge commit>
```

If that run fails, no release is cut until the problem is fixed.

## GitLab

AutoLoop asks GitHub through `gh`. For a repo on GitLab, `src/autoloop/gitlab.py` answers the same commands. If you add a `gh` command, an option or a field, `tests/test_gitlab_calls.py` fails until it has an answer there, or is named in `NOT_ON_GITLAB`.

Write texts for GitHub, and put them through `say` from `gitlab.py`: `say(f"PR #{number} is open")`. For a repo on GitHub, it changes nothing. Leave out what other people or programs wrote, such as the title of an issue.

The tests use recorded answers. Before a release, a maintainer runs a short real round against a private test project:

```bash
GITLAB_TEST_PROJECT=group/name GITLAB_TOKEN=... uv run python scripts/gitlab_round.py
```

## License

Autoloop is licensed under [Apache 2.0](LICENSE). Contributions are accepted under the same license.

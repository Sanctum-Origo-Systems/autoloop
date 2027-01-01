# Autoloop

Config-driven AI pipeline for triaging and implementing GitHub issues.

## Project Structure

- `src/autoloop/` — package source
  - `cli.py` — CLI entry point with subcommand dispatch
  - `config.py` — `AutoLoopConfig` dataclass + TOML loader
  - `claude_runner.py` — shared helper to invoke `claude -p` and parse JSON output
  - `shell.py` — run commands so that a timeout or a signal ends everything they started
  - `gitlab.py` — answers AutoLoop's `gh` commands for a repo on GitLab. A new `gh` command needs an answer there, or a line in `NOT_ON_GITLAB`
  - `interrupt.py` — turn Ctrl-C, SIGTERM and SIGHUP into an exception, so that a command can clean up
  - `implement_issue.py` — implementation pipeline (branch, implement, verify, review, PR)
  - `run_loop.py` — `autoloop run`: build until nothing is left, and wait for merges in between
  - `parallel.py` — `--max-parallel`: which issues go together, and a process for each build
  - `integrity.py` — test guard: compares two versions of a test file, or of the pytest options, and reports what was weakened
  - `triage_issues.py` — triage pipeline (evaluate, decompose, approve/reject)
  - `create_issue.py` — issue template builder and spec parser
  - `attack.py` — a second review that tries to break risky pull requests; `attack_risks.toml` says what is risky, and what the reviewer is told about it
  - `would_merge.py` — says which pull requests could be merged without the owner, and logs that; merges nothing
  - `auto_close_parent.py` — close parent issues when all sub-issues complete
  - `fix_pr.py` — fix broken PRs (rebase, resolve conflicts, fix lint/test failures)
  - `private_files.py` — keep files that git didn't track before a `fix-pr` run out of its commits, and in the folder
  - `kept_versions.py` — earlier versions of such files that were changed during a run
  - `init.py` — write autoloop's files for a new repo, on GitHub or GitLab; the only source of their content
  - `setup_repo.py`, `detect.py` — `autoloop setup`: detect a repo's commands, ask, and open a pull request with those files
  - `upgrade.py`, `upgrade_toml.py`, `upgrade_workflow.py` — bring a repo set up earlier up to the installed version
  - `mcp_server.py` — MCP server for remote control
- `tests/` — pytest test suite
- `templates/` — CI workflow template
- `README.md` — one page for someone new to autoloop; `docs/` — one page per task, with all the details

## Commands

```bash
uv run pytest -n auto --maxprocesses 8  # run tests, side by side
uv run ruff check          # lint
uv run ruff format --check # format check
uv run ruff format .       # auto-format
```

## Conventions

- Python 3.13+, stdlib only (no external dependencies for core)
- `ruff` for linting and formatting, line length 100
- Every new function gets a test. Every fix gets a regression test.
- Config fields are added to `AutoLoopConfig` dataclass, TOML loader, and the settings reference in `docs/settings.md`
- Module-level `REPO_DIR = Path.cwd()` — never use script-relative paths
- Functions that call `gh` or `git` take `cfg` as a parameter or use the module-level `cfg`
- MCP tools use `_spawn()` to fully detach subprocesses
- `subprocess.run` calls to system tools (`systemctl`, `pgrep`) must catch `FileNotFoundError`
- No real person or company names in test data
- Keep `README.md` short: it is only what a new user needs to get a first PR. Put everything else in the `docs/` page it belongs to, once. `tests/test_docs.py` checks the links, the settings and the commands
- Commit messages follow conventional commits: `feat:`, `fix:`, `chore:`, `docs:`
- Always create a feature branch from main before implementing. Never commit directly to main.
- CI runs on Ubuntu only, except for releases. Title a release PR `chore: release vX.Y.Z` to add the macOS run. It isn't a required check: don't tag until macOS has passed on the commit being released. To test any commit on both, run `gh workflow run ci.yml -f ref=<commit>`. The `macos-check` label starts nothing by itself: it reminds maintainers to run that command on the merge commit of a PR that could behave differently on a Mac (see `CONTRIBUTING.md`).

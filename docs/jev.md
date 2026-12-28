# Jev, an experimental decision model

**You don't need this to use autoloop.** It's an experiment, and it's off by default. The report is updated daily.

**[View the shadow report (JEV.md)](../JEV.md)** — agreement rates, confidence distribution by action zone, calibration with suggested band edges and a baseline, and whether Jev is ready to act.

Jev is an off-by-default probabilistic decision model that can shadow autoloop's triage and auto-merge decisions. In shadow mode it evaluates every decision point alongside the existing pipeline, logs its observations to `~/.autoloop/<id>/jev_decisions.jsonl` (via the `jev_log` module, the same data dir as `run_history.jsonl`; auto-merge decisions made in a worktree are logged there too), and changes nothing — no behavior is affected unless you explicitly opt in. If you don't use Jev, skip this section entirely.

## What you need

An [OpenRouter](https://openrouter.ai/) API key with access to the Decisions API. Set the key in the environment variable named by `api_key_env` (default: `OPENROUTER_API_KEY`).

## Settings

Add a `[jev]` block to `autoloop.toml`:

| Field | Default | Description |
|-------|---------|-------------|
| `mode` | `"off"` | `"off"` — disabled (default). `"shadow"` — evaluate and log, no behavior change. `"gate"` — reserved for future use, not yet implemented |
| `api_key_env` | `"OPENROUTER_API_KEY"` | Environment variable holding the OpenRouter API key |
| `model` | `"typesafe/jev-1.13"` | Model to use for Jev evaluation requests |
| `timeout_seconds` | `10` | HTTP timeout for Jev evaluation requests |
| `gate_low` | `0.15` | Lower bound of the uncertain-probability band (probabilities inside the band trigger fallback) |
| `gate_high` | `0.85` | Upper bound of the uncertain-probability band |

`mode` can also be set via the `JEV_MODE` environment variable.

## A band for each probability

`[jev.bands.<point>.<probability>]` overrides the band for one probability at one decision point. Both keys are optional: `low` and `high`. An edge you don't set falls back to `gate_low`/`gate_high`.

| Point | Probabilities |
|-------|---------------|
| `triage` | `well_formed`, `needs_decomposition` |
| `auto-merge` | `meets_acceptance_criteria` |

The built-in default sets one override, `triage.needs_decomposition.low = 0.35`. Every other probability uses the shared `gate_low`/`gate_high` band. If you set a probability's table in TOML, it replaces that default. An empty `[jev.bands.triage.needs_decomposition]` table restores the shared band. If a point or probability name is not in the table above, loading the config fails with an error that names the key.

```toml
[jev.bands.triage.needs_decomposition]
low = 0.35            # default; high falls back to gate_high

[jev.bands.auto-merge.meets_acceptance_criteria]
high = 0.90           # low falls back to gate_low
```

Each shadow record stores the band each probability was judged against, as `jev_call.band.<probability> = {low, high}`.

## The report

`autoloop jev-report` prints the report to stdout and leaves the working tree untouched; `--output PATH` writes it to `PATH` instead. Only `--publish` writes `JEV.md` into the repo. The report shows the verdict and charts first, then the tables, with every rate next to its `n` and live and backfilled decisions reported separately. Each row is counted as confident or uncertain, and placed in an action zone, using the band stored with it. Older rows without a stored band keep their logged fallback flag, and their action zone comes from the probability's configured band (`[jev.bands.<point>.<probability>]`, else `gate_low`/`gate_high`). Auto-merge stats and calibration count one row per change: `implement` logs a row before the PR exists and `review-pr` logs another for the same change, so the report keeps only the latest row per PR. A row without a PR counts toward the next PR logged for its issue; if no PR row follows it, it counts once for its issue. The log itself is unchanged. The **Band:** line at the top lists the shared band and each per-probability override, e.g. `0.15–0.85 (from config); triage.needs_decomposition: 0.35–0.85`. Zone labels and the legend show the edges used for each probability. `jev-report --publish [--pr]` skips the commit (no branch, no PR) when the new `JEV.md` matches the copy on `main` apart from the generated-at line. Once `--pr` opens a new report PR, it closes the other open `chore/jev-report-*` PRs with the comment `Superseded by #<new>.` and leaves their branches in place. A newer report already contains everything in an older one.

## Calibration

For each decision point and probability (`triage.well_formed`, `triage.needs_decomposition`, `auto-merge.meets_acceptance_criteria`), `JEV.md` shows live decisions in bins (0–0.15, 0.15–0.35, 0.35–0.5, 0.5–0.65, 0.65–0.85, 0.85–1) with `n` and the share where the incumbent's verdict was the positive outcome. Below each table:

- **Band:** the probability's configured band. Shown only when the probabilities don't all use the same band.
- **Suggested band edges:** the widest low and high edge where Jev matched the incumbent on at least 95% of calls with at least 30 calls behind it, or "not enough data" / "no edge reaches 95%". Use these to set `gate_low`/`gate_high`, or a per-probability band, from your own data instead of guessing.
- **Baseline:** the agreement rate of always picking the incumbent's most common verdict (for example "always approve: 90%, n=61"), next to Jev's own. If Jev doesn't beat the baseline, it isn't adding information.

The bins, the 95% threshold and the 30-call minimum are constants in `jev_report.py`. The incumbent's verdict is the yardstick, not ground truth.

Because the incumbent's verdict isn't ground truth, `auto-merge.meets_acceptance_criteria` is also checked against two more yardsticks. Each one that has data adds a column to the table (share and `n` per bin), and each gets its own **Baseline (…)** line next to Jev's agreement with it:

- **final outcome:** the share of PRs that merged rather than closed unmerged, read from the row's `final_outcome` (`merged` / `closed_unmerged`). The baseline is "always merge" or "always close".
- **7-day human edit:** the share of PRs with no human edit within 7 days of merging, read from `run_history.jsonl` rows that carry `pr_number`, `merged_at` and `human_edits` (a list of edit timestamps, empty when nobody edited the PR). Edits after the 7 days don't count. The baseline is "always unedited" or "always edited".

Only live rows count. Rows with a missing or unknown outcome are left out of that yardstick's `n` rather than counted as negative. A yardstick with no data shows a "no data" note with the reason (for example "no run history") instead of a column.

## Filling gaps from history

`scripts/backfill_jev.py` fills gaps in the decision log from GitHub history. Records are append-only, tagged `backfill: true`, and reported separately from live decisions:

```bash
# Triage (default): issues whose logged Jev triage call failed with HTTP 403/400
uv run python scripts/backfill_jev.py --dry-run   # list issues, no Jev calls
OPENROUTER_API_KEY=<key> uv run python scripts/backfill_jev.py

# Auto-merge: closed or merged autoloop/<issue>-… PRs with no recorded decision
uv run python scripts/backfill_jev.py --point auto-merge --dry-run   # list PRs and skip counts, no Jev calls
uv run python scripts/backfill_jev.py --point auto-merge             # call Jev in shadow mode, append records
```

The commands above backfill autoloop's own repo. For another repo, run the script with that repo's checkout as the working directory (config and data dir come from it, keyed by its git remote) and a Python that has autoloop installed, for example `~/.local/share/uv/tools/autoloop/bin/python /path/to/autoloop/scripts/backfill_jev.py --point auto-merge --dry-run`. Both modes read and append the same decision log in the data dir (`~/.autoloop/<id>/jev_decisions.jsonl`), never the old repo-local `autoloop/jev_decisions.jsonl`. Triage mode fetches each issue's current text from the working directory's repo and skips any issue that already has a triage record tagged `backfill: true`, even one that fell back, so reruns add nothing; `--dry-run` writes nothing. Each auto-merge record keeps the incumbent's review verdict, whether the PR was merged or closed (`final_outcome`), and `timestamp` set to the PR's creation time. Jev sees the current issue text and the PR's first-commit diff (`backfill_inputs`), which is less than it would have seen live, so backfilled confidence runs lower: judge Jev on live rows. Reruns skip PRs that are already recorded, and a PR whose Jev call fails is left unrecorded so the next run retries it.

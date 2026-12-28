# EVAL Report

Report date 2026-12-28: data as of 2026-12-28T03:59:36.173392+00:00, 549 history rows.

## Overall

| Metric | Value | Pending |
|--------|-------|---------|
| Total PRs | 248 | — |
| First-attempt success | 81% (n=289 implement runs) | pending: 0 |
| Avg cost/run | $1.70 (n=289 implement runs) | included |
| Avg review cost/run | $0.26 (n=82 implement runs) | included |
| Human edit rate | 23% (n=248 merged PRs; edited by a human PR within 7 days) | pending: 0 |

## Charts

```mermaid
xychart-beta horizontal
    title "Weekly First-Attempt Success Rate (2026)"
    x-axis ["7/19 (n=2)", "7/26 (n=9)", "8/2 (n=19)", "8/9 (n=3)", "9/6 (n=15)", "9/13 (n=14)", "9/20 (n=70)", "9/27 (n=32)", "10/4 (n=70)", "10/11 (n=2)", "11/8 (n=1)", "11/15 (n=12)", "11/29 (n=15)", "12/13 (n=13)", "12/27 (n=13)", "12/28 (n=22)"]
    y-axis "Success %" 0 --> 100
    bar [100, 78, 68, 100, 60, 86, 57, 78, 81, 50, 100, 100, 100, 100, 100, 100]
```

> bars before 10/26 count triage runs as implementations (#400)

```mermaid
xychart-beta horizontal
    title "Weekly Avg Cost/PR (2026)"
    x-axis ["7/19 (n=2)", "7/26 (n=9)", "8/2 (n=19)", "8/9 (n=3)", "9/6 (n=15)", "9/13 (n=14)", "9/20 (n=70)", "9/27 (n=32)", "10/4 (n=70)", "10/11 (n=2)", "11/8 (n=1)", "11/15 (n=12)", "11/29 (n=15)", "12/13 (n=13)", "12/27 (n=13)", "12/28 (n=22)"]
    y-axis "Cost ($)" 0 --> 3
    bar [0.61, 0.55, 0.81, 0.28, 0.97, 1.04, 2.00, 1.04, 1.60, 0.26, 1.88, 1.32, 0.73, 1.19, 1.13, 1.46]
```

> bars before 10/26 count triage runs as implementations (#400)

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'pie1': '#4CAF50', 'pie2': '#2196F3', 'pie3': '#FF9800', 'pie4': '#E91E63', 'pie5': '#9C27B0', 'pie6': '#00BCD4', 'pieTitleTextColor': '#aaa', 'pieLegendTextColor': '#aaa', 'pieSectionTextColor': '#fff'}}}%%
pie title Attempt Distribution by Module
    "other (80%, 16 impl)" : 16
    "src/autoloop/ (91%, 248 impl)" : 248
```

## Per-Module Breakdown

| Module | Success | Avg Cost | Impl | Auto-merge ready? |
|--------|---------|----------|------|--------------------|
| other | insufficient data (n=15 runs) | insufficient data (n=15 runs) | 16 | No |
| src/autoloop/ | 91% (n=237 runs) | $1.61 (n=237 runs) | 248 | No |

## Trend

| Date (UTC) | New PRs | First-attempt | Avg Cost | Human Edits |
|------|---------|---------------|----------|-------------|
| 2026-07-19 | 12 | 100% | $0.61 | 8% |
| 2026-07-26 | 6 | 78% | $0.55 | 0% |
| 2026-08-02 | 12 | 68% | $0.81 | 25% |
| 2026-08-09 | 2 | 100% | $0.28 | 50% |
| 2026-09-06 | 7 | 60% | $0.97 | 14% |
| 2026-09-13 | 7 | 86% | $1.04 | 14% |
| 2026-09-18 | 19 | 56% | $2.04 | 16% |
| 2026-09-19 | 3 | 71% | $1.63 | 0% |
| 2026-09-20 | 0 | — | — | — |
| 2026-09-21 | 4 | 88% | $0.75 | 0% |
| 2026-09-22 | 2 | 67% | $1.41 | 0% |
| 2026-09-23 | 0 | 100% | $1.41 | — |
| 2026-09-24 | 4 | 100% | $1.66 | 0% |
| 2026-09-25 | 0 | — | — | — |
| 2026-09-27 | 9 | 62% | $0.79 | 22% |
| 2026-09-29 | 23 | 77% | $1.26 | invalid |
| 2026-10-01 | 19 | 85% | $2.44 | 0% |
| 2026-10-02 | 2 | 100% | $0.34 | invalid |
| 2026-10-03 | 2 | 0% | $1.47 | — |
| 2026-10-04 | 6 | 100% | $0.07 | invalid |
| 2026-10-05 | 0 | — | — | — |
| 2026-10-06 | 3 | 50% | $0.26 | 0% |
| 2026-10-07 | 1 | — | — | — |
| 2026-10-08 | 0 | — | — | — |
| 2026-10-09 | 1 | — | — | — |
| 2026-10-10 | 2 | — | — | — |
| 2026-10-11 | 0 | — | — | — |
| 2026-10-12 | 0 | — | — | — |
| 2026-10-13 | 0 | — | — | — |
| 2026-10-14 | 0 | — | — | — |
| 2026-10-15 | 0 | — | — | — |
| 2026-10-16 | 0 | — | — | — |
| 2026-10-17 | 0 | — | — | — |
| 2026-10-18 | 0 | — | — | — |
| 2026-10-19 | 0 | — | — | — |
| 2026-10-20 | 0 | — | — | — |
| 2026-10-21 | 0 | — | — | — |
| 2026-10-22 | 0 | — | — | — |
| 2026-10-23 | 0 | — | — | — |
| 2026-10-24 | 0 | — | — | — |
| 2026-10-25 | 0 | — | — | — |
| 2026-10-26 (baseline break) | 18 | 73% | $1.93 | 51% |
| 2026-10-27 | 0 | — | — | — |
| 2026-10-28 (baseline break) | 12 | 100% | $1.04 | 16% |
| 2026-10-29 | 0 | — | — | — |
| 2026-10-30 | 0 | — | — | — |
| 2026-10-31 | 0 | — | — | — |
| 2026-11-01 | 0 | — | — | — |
| 2026-11-02 | 1 | 100% | $1.88 | 0% |
| 2026-11-03 | 0 | — | — | — |
| 2026-11-04 | 0 | — | — | — |
| 2026-11-05 | 0 | — | — | — |
| 2026-11-06 | 0 | — | — | — |
| 2026-11-07 | 0 | — | — | — |
| 2026-11-08 | 0 | — | — | — |
| 2026-11-09 | 4 | 100% | $1.34 | 0% |
| 2026-11-10 | 4 | 100% | $0.76 | 0% |
| 2026-11-11 | 2 | 100% | $1.85 | 0% |
| 2026-11-12 | 2 | 100% | $1.85 | 0% |
| 2026-11-13 | 0 | — | — | — |
| 2026-11-14 | 0 | — | — | — |
| 2026-11-15 | 0 | — | — | — |
| 2026-11-16 | 0 | — | — | — |
| 2026-11-17 | 0 | — | — | — |
| 2026-11-18 | 0 | — | — | — |
| 2026-11-19 | 0 | — | — | — |
| 2026-11-20 | 0 | — | — | — |
| 2026-11-21 | 0 | — | — | — |
| 2026-11-22 | 0 | — | — | — |
| 2026-11-23 | 0 | — | — | — |
| 2026-11-24 | 0 | — | — | — |
| 2026-11-25 | 0 | — | — | — |
| 2026-11-26 | 0 | — | — | — |
| 2026-11-27 | 0 | — | — | — |
| 2026-11-28 | 1 | 100% | $0.00 | 0% |
| 2026-11-29 | 14 | 100% | $0.81 | 0% |
| 2026-11-30 | 0 | — | — | — |
| 2026-12-01 | 0 | — | — | — |
| 2026-12-02 | 0 | — | — | — |
| 2026-12-03 | 0 | — | — | — |
| 2026-12-04 | 0 | — | — | — |
| 2026-12-05 | 0 | — | — | — |
| 2026-12-06 | 0 | — | — | — |
| 2026-12-07 | 0 | — | — | — |
| 2026-12-08 | 2 | — | $1.78 | — |
| 2026-12-09 | 1 | 100% | $0.00 | 0% |
| 2026-12-10 | 1 | — | $1.77 | — |
| 2026-12-11 | 7 | 100% | $1.05 | 0% |
| 2026-12-12 | 0 | — | — | — |
| 2026-12-13 | 2 | 100% | $1.75 | 0% |
| 2026-12-14 | 0 | — | — | — |
| 2026-12-15 | 0 | — | — | — |
| 2026-12-16 | 0 | — | — | — |
| 2026-12-17 | 0 | — | — | — |
| 2026-12-18 | 0 | — | — | — |
| 2026-12-19 | 0 | — | — | — |
| 2026-12-20 | 0 | — | — | — |
| 2026-12-21 | 8 | 100% | $1.09 | 0% |
| 2026-12-22 | 5 | 100% | $1.20 | invalid |
| 2026-12-23 | 0 | — | — | — |
| 2026-12-24 | 0 | — | — | — |
| 2026-12-25 | 0 | — | — | — |
| 2026-12-26 | 0 | — | — | — |
| 2026-12-27 | 0 | — | — | — |
| 2026-12-28 | 18 | 100% | $1.46 | 100% |

> Baseline break at 2026-10-26: earlier snapshots counted triage runs as implementations (#400), so their first-attempt and cost values are not comparable with later rows.

> Baseline break at 2026-10-28: human edits are counted under a 7-day window from this row on, so earlier human edit rates are not comparable with later rows.

## Definitions

| Metric | Numerator | Denominator | Counts | Window |
|--------|-----------|-------------|--------|--------|
| First-attempt success | implement runs that succeeded with attempts == 1 | implement runs with an outcome (pending runs excluded) | `run_history` rows with type "implement" and a non-zero issue (triage, review and issue-0 rows are excluded) | Overall: lifetime. Trend: change since the previous snapshot (snapshots without outcome counts use the attempt distribution) |
| Human edit rate | merged PRs with a non-autoloop PR merged within the fixup window that touches the same files (bookkeeping files, release and eval-report PRs are ignored) | merged PRs (open PRs are pending; closed unmerged PRs excluded) | PRs from `autoloop/` branches, up to the 500 most recent | Overall: lifetime. Trend: new edits / new merges since the previous snapshot; invalid when edits exceed merges (older PRs flagged late) |
| Avg cost/run | sum of implementation cost over implement runs: `impl_cost_usd` when logged, else `cost_usd` (rows before #451 never included review cost) | implement runs, pending included (cost is known when a run ends) | `run_history` rows with type "implement" and a non-zero issue (triage, review and issue-0 rows are excluded) | Overall: lifetime. Trend: change in total cost / change in implement runs |
| Avg review cost/run | sum of `review_cost_usd` over implement runs that logged it | implement runs with `review_cost_usd` (none is imputed for older rows) | `run_history` rows with type "implement" and a non-zero issue (triage, review and issue-0 rows are excluded); logged from #451 onward only | Overall: lifetime, shown only when n > 0 |

Pending: a successful implement run whose PR is still open, or an open PR. Pending items are left out of outcome-dependent denominators and shown as a separate pending count. Any rate whose numerator exceeds its denominator renders as invalid.

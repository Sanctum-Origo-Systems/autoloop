# JEV Report

**Verdict:** Jev agreed on 86% (n=22 live) of confident calls

**Band:** 0.15–0.85 (from config); triage.needs_decomposition: 0.35–0.85

## Charts

```mermaid
xychart-beta
    title "Triage: Jev vs Incumbent (n=140 live)"
    x-axis ["Agreed", "Disagreed", "Uncertain (fell back)"]
    y-axis "Decisions" 0 --> 119
    bar [19, 3, 118]
```

```mermaid
xychart-beta
    title "Auto-Merge Confidence by Action Zone (n=230 live)"
    x-axis ["Act: reject (below 0.15)", "Pipeline (0.15-0.85)", "Act: merge (0.85+)"]
    y-axis "Count" 0 --> 221
    bar [1, 220, 9]
```

```mermaid
xychart-beta
    title "Weekly Triage Agreement When Confident"
    x-axis ["9/21 (n=2 live)", "9/28 (n=6 live)", "10/5 (n=1 live)", "10/26 (n=2 live)", "11/23 (n=9 live)", "12/7 (n=2 live)"]
    y-axis "% agreed" 0 --> 100
    bar [50, 67, 100, 100, 100, 100]
```

## Counts

- **Total entries:** 498
- **Live entries:** 386
- **Backfilled entries:** 112
- **Date range:** 2026-07-17 to 2026-12-08

## Triage Agreement

- **Agreed:** 19 of 140
- **Disagreed:** 3 of 140
- **Uncertain (fell back):** 118 of 140
- **When confident, agreed:** 19 of 22 — 86% (n=22 live)
- **Disagreement breakdown:**
  - ready-vs-rejected: 3

### Weekly Trends

| Week | Agreed | Disagreed | Uncertain | n |
|------|--------|-----------|-----------|---|
| 9/21 | 1 | 1 | 19 | 21 |
| 9/28 | 4 | 2 | 31 | 37 |
| 10/5 | 1 | 0 | 5 | 6 |
| 10/26 | 2 | 0 | 38 | 40 |
| 11/2 | 0 | 0 | 5 | 5 |
| 11/9 | 0 | 0 | 12 | 12 |
| 11/23 | 9 | 0 | 8 | 17 |
| 12/7 | 2 | 0 | 0 | 2 |

## Auto-Merge Agreement

- **Mean confidence:** 0.594 (n=230 live)
- **Median confidence:** 0.600 (n=230 live)
- **Agreement with incumbent decision:** 73/94 — 78% (n=94 live)

### Per-Zone Agreement

| Zone | Agreed | Total | Agreement |
|------|--------|-------|-----------|
| Act: reject (below 0.15) | 1 | 1 | 100% (n=1 live) |
| Pipeline (0.15-0.85) | 72 | 93 | 77% (n=93 live) |
| Act: merge (0.85+) | — | 0 | no outcomes yet |

## Calibration

Live rows only; shadow and backfilled rows are excluded. A suggested band edge needs Jev to match the incumbent on at least 95% of the calls beyond it, with at least n=30 calls.

### triage.well_formed

| Bin | n | % not rejected |
|-----|---|---|
| 0–0.15 | n=1 | 0% |
| 0.15–0.35 | n=0 | — |
| 0.35–0.5 | n=0 | — |
| 0.5–0.65 | n=0 | — |
| 0.65–0.85 | n=5 | 100% |
| 0.85–1 | n=131 | 88% |

- **Band:** 0.15–0.85 (from config)
- **Suggested band edges:** no edge reaches 95% (n=137)
- **Baseline:** always accept: 88%, n=137 vs Jev: 88%, n=137

### triage.needs_decomposition

| Bin | n | % needs-decomposition |
|-----|---|---|
| 0–0.15 | n=10 | 0% |
| 0.15–0.35 | n=42 | 2% |
| 0.35–0.5 | n=26 | 23% |
| 0.5–0.65 | n=27 | 19% |
| 0.65–0.85 | n=30 | 57% |
| 0.85–1 | n=2 | 100% |

- **Band:** 0.35–0.85 (from config)
- **Suggested band edges:** low 0.35 (98%, n=52); high: no edge reaches 95%
- **Baseline:** never decompose: 77%, n=137 vs Jev: 69%, n=137

### auto-merge.meets_acceptance_criteria

| Bin | n | % approved (incumbent verdict) |
|-----|---|---|
| 0–0.15 | n=1 | 0% |
| 0.15–0.35 | n=3 | 67% |
| 0.35–0.5 | n=20 | 65% |
| 0.5–0.65 | n=34 | 94% |
| 0.65–0.85 | n=36 | 89% |
| 0.85–1 | n=0 | — |

- **Yardsticks:** **incumbent verdict** (approved), **final outcome** (merged), **7-day human edit** (no human edit). The incumbent's verdict is not ground truth.
- **Band:** 0.15–0.85 (from config)
- **Suggested band edges:** no edge reaches 95% (n=94)
- **Baseline:** always approve: 84%, n=94 vs Jev: 78%, n=94
- **Baseline (final outcome):** no data (no live rows with a merged or closed-unmerged final_outcome)
- **Baseline (7-day human edit):** no data (run history has no 7-day human-edit signal)

## Backfill

```mermaid
xychart-beta
    title "Triage: Jev vs Incumbent (n=28 backfill)"
    x-axis ["Agreed", "Disagreed", "Uncertain (fell back)"]
    y-axis "Decisions" 0 --> 23
    bar [22, 0, 6]
```

```mermaid
xychart-beta
    title "Auto-Merge Confidence by Action Zone (n=66 backfill)"
    x-axis ["Act: reject (below 0.15)", "Pipeline (0.15-0.85)", "Act: merge (0.85+)"]
    y-axis "Count" 0 --> 61
    bar [3, 60, 3]
```

```mermaid
xychart-beta
    title "Weekly Triage Agreement When Confident"
    x-axis ["9/21 (n=22 backfill)"]
    y-axis "% agreed" 0 --> 100
    bar [100]
```

### Backfill Triage Agreement

- **Agreed:** 22 of 28
- **Disagreed:** 0 of 28
- **Uncertain (fell back):** 6 of 28
- **When confident, agreed:** 22 of 22 — 100% (n=22 backfill)

### Weekly Trends

| Week | Agreed | Disagreed | Uncertain | n |
|------|--------|-----------|-----------|---|
| 9/21 | 22 | 0 | 6 | 28 |

### Backfill Auto-Merge Agreement

- **Mean confidence:** 0.412 (n=66 backfill)
- **Median confidence:** 0.310 (n=66 backfill)
- **Agreement with incumbent decision:** 9/33 — 27% (n=33 backfill)

### Per-Zone Agreement

| Zone | Agreed | Total | Agreement |
|------|--------|-------|-----------|
| Act: reject (below 0.15) | 0 | 2 | 0% (n=2 backfill) |
| Pipeline (0.15-0.85) | 9 | 31 | 29% (n=31 backfill) |
| Act: merge (0.85+) | — | 0 | no outcomes yet |

## Legend

- **Incumbent decision:** the human/pipeline decision that was actually used
- **Fell back:** Jev returned an uncertain result and deferred to the incumbent
- **Pipeline:** confidence too close to call; Jev defers to the incumbent
  - triage.well_formed: 0.15–0.85
  - triage.needs_decomposition: 0.35–0.85
  - auto-merge.meets_acceptance_criteria: 0.15–0.85
- **Backfilled:** a decision reconstructed from historical data, not made live
- **n=… live / n=… backfill:** the sample behind a number; live and backfilled decisions are never pooled

---

*Generated at 2026-12-08 05:40 UTC*
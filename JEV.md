# JEV Report

**Verdict:** Jev agreed on 88% (n=25 live) of confident calls

**Band:** 0.15–0.85 (from config); triage.needs_decomposition: 0.35–0.85

## Charts

```mermaid
xychart-beta
    title "Triage: Jev vs Incumbent (n=153 live)"
    x-axis ["Agreed", "Disagreed", "Uncertain (fell back)"]
    y-axis "Decisions" 0 --> 129
    bar [22, 3, 128]
```

```mermaid
xychart-beta
    title "Auto-Merge Confidence by Action Zone (n=192 live)"
    x-axis ["Act: reject (below 0.15)", "Pipeline (0.15-0.85)", "Act: merge (0.85+)"]
    y-axis "Count" 0 --> 184
    bar [0, 183, 9]
```

```mermaid
xychart-beta
    title "Weekly Triage Agreement When Confident"
    x-axis ["9/21 (n=2 live)", "9/28 (n=6 live)", "10/5 (n=1 live)", "10/26 (n=2 live)", "11/23 (n=9 live)", "12/7 (n=5 live)"]
    y-axis "% agreed" 0 --> 100
    bar [50, 67, 100, 100, 100, 100]
```

## Counts

- **Total entries:** 523
- **Live entries:** 411
- **Backfilled entries:** 112
- **Date range:** 2026-07-17 to 2026-12-13

## Triage Agreement

- **Agreed:** 22 of 153
- **Disagreed:** 3 of 153
- **Uncertain (fell back):** 128 of 153
- **When confident, agreed:** 22 of 25 — 88% (n=25 live)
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
| 12/7 | 5 | 0 | 10 | 15 |

## Auto-Merge Agreement

- **Mean confidence:** 0.603 (n=192 live)
- **Median confidence:** 0.600 (n=192 live)
- **Agreement with incumbent decision:** 48/56 — 86% (n=56 live)

### Per-Zone Agreement

| Zone | Agreed | Total | Agreement |
|------|--------|-------|-----------|
| Act: reject (below 0.15) | — | 0 | no outcomes yet |
| Pipeline (0.15-0.85) | 48 | 56 | 86% (n=56 live) |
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
| 0.85–1 | n=144 | 89% |

- **Band:** 0.15–0.85 (from config)
- **Suggested band edges:** no edge reaches 95% (n=150)
- **Baseline:** always accept: 89%, n=150 vs Jev: 89%, n=150

### triage.needs_decomposition

| Bin | n | % needs-decomposition |
|-----|---|---|
| 0–0.15 | n=10 | 0% |
| 0.15–0.35 | n=44 | 2% |
| 0.35–0.5 | n=29 | 21% |
| 0.5–0.65 | n=30 | 17% |
| 0.65–0.85 | n=34 | 56% |
| 0.85–1 | n=3 | 100% |

- **Band:** 0.35–0.85 (from config)
- **Suggested band edges:** low 0.35 (98%, n=54); high: no edge reaches 95%
- **Baseline:** never decompose: 77%, n=150 vs Jev: 69%, n=150

### auto-merge.meets_acceptance_criteria

| Bin | n | % approved (incumbent verdict) |
|-----|---|---|
| 0–0.15 | n=0 | — |
| 0.15–0.35 | n=0 | — |
| 0.35–0.5 | n=9 | 78% |
| 0.5–0.65 | n=24 | 96% |
| 0.65–0.85 | n=23 | 100% |
| 0.85–1 | n=0 | — |

- **Yardsticks:** **incumbent verdict** (approved), **final outcome** (merged), **7-day human edit** (no human edit). The incumbent's verdict is not ground truth.
- **Band:** 0.15–0.85 (from config)
- **Suggested band edges:** low: not enough data; high 0.5 (98%, n=47)
- **Baseline:** always approve: 95%, n=56 vs Jev: 86%, n=56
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
    title "Auto-Merge Confidence by Action Zone (n=56 backfill)"
    x-axis ["Act: reject (below 0.15)", "Pipeline (0.15-0.85)", "Act: merge (0.85+)"]
    y-axis "Count" 0 --> 52
    bar [3, 51, 2]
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

- **Mean confidence:** 0.398 (n=56 backfill)
- **Median confidence:** 0.310 (n=56 backfill)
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

*Generated at 2026-12-13 05:40 UTC*
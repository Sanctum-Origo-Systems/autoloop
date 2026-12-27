import itertools
import json
import re
import subprocess
from unittest.mock import patch

import pytest

import autoloop.jev_report as jev_report
from autoloop.config import AutoLoopConfig, RepoContext
from autoloop.jev import GATE_HIGH, GATE_LOW
from autoloop.jev_log import human_edited_within, load_run_history, log_decision
from autoloop.jev_report import (
    NOT_ENOUGH_DATA,
    JevEntry,
    ParsedDecisions,
    _rate_with_n,
    _without_footer,
    baseline_agreement,
    build_report,
    calibration_bins,
    compute_automerge_stats,
    compute_calibration,
    compute_triage_stats,
    dedupe_auto_merge,
    final_outcome_calibration,
    format_band_edges,
    human_edit_calibration,
    jev_agreement,
    parse_jev_decisions,
    render_jev_md,
    suggest_band_edges,
)
from tests.test_jev_log import (
    FIRST_SHA,
    HEAD_SHA,
    _auto_merge_record,
    _fake_pr_12,
    _load_backfill_script,
    _make_ctx,
    _pr,
    _skip_count,
)


# Distinct issue and PR numbers, so rows from separate helper calls aren't deduped (#558).
_next_number = itertools.count(1000).__next__


def _write_jsonl(path, records):
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return path


def _triage_record(
    issue=1,
    well_formed=0.92,
    needs_decomp=0.09,
    verdict="ready",
    timestamp="2026-09-28T07:00:00+00:00",
    backfill=False,
    bias_warning=False,
    fallback=False,
    would_fallback=False,
):
    jev = {"well_formed": well_formed, "needs_decomposition": needs_decomp}
    if fallback:
        jev = {"fallback": True, "reason": "test fallback"}
    elif would_fallback:
        jev["would_fallback"] = True
    entry = {
        "point": "triage",
        "issue": issue,
        "jev_call": jev,
        "incumbent_call": {
            "verdict": verdict,
            "points": 2,
            "priority": "p1",
            "reason": "test",
        },
        "outcome": "incumbent",
        "ttft": 0.2,
        "cost": 0.0,
        "timestamp": timestamp,
    }
    if backfill:
        entry["backfill"] = True
    if bias_warning:
        entry["triage_bias_warning"] = True
    return entry


def _automerge_record(
    issue=None,
    pr=None,
    prob=0.75,
    approved=True,
    timestamp="2026-09-28T09:00:00+00:00",
    backfill=False,
    fallback=False,
):
    if fallback:
        jev = {"fallback": True, "reason": "test"}
    else:
        jev = {"meets_acceptance_criteria": prob}
    entry = {
        "point": "auto-merge",
        "issue": issue if issue is not None else _next_number(),
        "pr": pr if pr is not None else _next_number(),
        "jev_call": jev,
        "incumbent_call": {"approved": approved, "feedback": "test"},
        "outcome": "incumbent",
        "ttft": 0.3,
        "cost": 0.0,
        "timestamp": timestamp,
    }
    if backfill:
        entry["backfill"] = True
    return entry


def _make_triage_entry(
    well_formed=0.92,
    needs_decomp=0.09,
    verdict="ready",
    timestamp="2026-09-28T07:00:00+00:00",
    fallback=False,
    would_fallback=False,
    bias_warning=False,
):
    jev = {
        "well_formed": well_formed,
        "needs_decomposition": needs_decomp,
    }
    if fallback:
        jev = {"fallback": True, "reason": "test"}
    elif would_fallback:
        jev["would_fallback"] = True
    return JevEntry(
        timestamp=timestamp,
        issue=1,
        point="triage",
        jev_call=jev,
        incumbent_call={"verdict": verdict},
        outcome="incumbent",
        is_backfill=False,
        triage_bias_warning=bias_warning,
    )


def _make_automerge_entry(
    prob=0.75,
    approved=True,
    timestamp="2026-09-28T09:00:00+00:00",
    fallback=False,
    issue=None,
    pr=None,
):
    if fallback:
        jev = {"fallback": True, "reason": "test"}
    else:
        jev = {"meets_acceptance_criteria": prob}
    return JevEntry(
        timestamp=timestamp,
        issue=issue if issue is not None else _next_number(),
        point="auto-merge",
        jev_call=jev,
        incumbent_call={"approved": approved, "feedback": "test"},
        outcome="incumbent",
        is_backfill=False,
        triage_bias_warning=False,
        pr=pr,
    )


def _empty_triage_stats():
    return {
        "n": 0,
        "agree_count": 0,
        "disagree_count": 0,
        "uncertain_count": 0,
        "agreement_rate": 0.0,
        "uncertainty_rate": 0.0,
        "disagreement_breakdown": {},
        "weekly_trends": [],
    }


def _empty_automerge_stats():
    return {
        "distribution": {
            f"Act: reject (below {GATE_LOW})": 0,
            f"Pipeline ({GATE_LOW}-{GATE_HIGH})": 0,
            f"Act: merge ({GATE_HIGH}+)": 0,
        },
        "mean": 0.0,
        "median": 0.0,
        "n_probabilities": 0,
        "n_with_outcome": 0,
        "agreement_with_outcome": 0.0,
        "zone_agreement": {
            f"Act: reject (below {GATE_LOW})": {"agreed": 0, "total": 0},
            f"Pipeline ({GATE_LOW}-{GATE_HIGH})": {"agreed": 0, "total": 0},
            f"Act: merge ({GATE_HIGH}+)": {"agreed": 0, "total": 0},
        },
    }


def _basic_counts():
    return {
        "total": 10,
        "live": 7,
        "backfilled": 3,
        "date_range": "2026-09-25 to 2026-10-05",
    }


# --- parse_jev_decisions ---


class TestParseJevDecisions:
    def test_empty_file(self, tmp_path):
        f = tmp_path / "jev_decisions.jsonl"
        f.write_text("")
        result = parse_jev_decisions(f)
        assert result.backfilled == []
        assert result.live == []

    def test_nonexistent_file(self, tmp_path):
        result = parse_jev_decisions(tmp_path / "nope.jsonl")
        assert result.backfilled == []
        assert result.live == []

    def test_separates_backfill_and_live(self, tmp_path):
        records = [
            _triage_record(issue=1, backfill=False),
            _triage_record(issue=2, backfill=True),
            _automerge_record(issue=3, backfill=False),
            _automerge_record(issue=4, backfill=True),
        ]
        f = _write_jsonl(tmp_path / "decisions.jsonl", records)
        result = parse_jev_decisions(f)
        assert len(result.live) == 2
        assert len(result.backfilled) == 2
        assert {e.issue for e in result.live} == {1, 3}
        assert {e.issue for e in result.backfilled} == {2, 4}

    def test_all_backfilled(self, tmp_path):
        records = [
            _triage_record(issue=1, backfill=True),
            _automerge_record(issue=2, backfill=True),
        ]
        f = _write_jsonl(tmp_path / "decisions.jsonl", records)
        result = parse_jev_decisions(f)
        assert len(result.live) == 0
        assert len(result.backfilled) == 2

    def test_forensic_backfill_treated_as_backfill(self, tmp_path):
        record = _automerge_record(issue=5)
        record["forensic_backfill"] = True
        f = _write_jsonl(tmp_path / "decisions.jsonl", [record])
        result = parse_jev_decisions(f)
        assert len(result.backfilled) == 1
        assert result.backfilled[0].is_backfill is True

    def test_is_backfill_field(self, tmp_path):
        record = _triage_record(issue=6)
        record["is_backfill"] = True
        f = _write_jsonl(tmp_path / "decisions.jsonl", [record])
        result = parse_jev_decisions(f)
        assert len(result.backfilled) == 1

    def test_old_format_triage_inferred(self, tmp_path):
        record = {
            "timestamp": "2026-09-25T16:54:06+00:00",
            "issue": 220,
            "incumbent": {"verdict": "rejected", "points": 2},
            "jev": {"fallback": True, "reason": "HTTP 400"},
            "error": None,
        }
        f = _write_jsonl(tmp_path / "decisions.jsonl", [record])
        result = parse_jev_decisions(f)
        assert len(result.live) == 1
        assert result.live[0].point == "triage"
        assert result.live[0].incumbent_call["verdict"] == "rejected"

    def test_preserves_entry_fields(self, tmp_path):
        record = _automerge_record(issue=42, pr=43, prob=0.85)
        f = _write_jsonl(tmp_path / "decisions.jsonl", [record])
        result = parse_jev_decisions(f)
        entry = result.live[0]
        assert entry.issue == 42
        assert entry.pr == 43
        assert entry.point == "auto-merge"
        assert entry.jev_call["meets_acceptance_criteria"] == 0.85

    def test_triage_bias_warning_preserved(self, tmp_path):
        record = _triage_record(issue=7, bias_warning=True)
        f = _write_jsonl(tmp_path / "decisions.jsonl", [record])
        result = parse_jev_decisions(f)
        assert result.live[0].triage_bias_warning is True

    def test_blank_lines_skipped(self, tmp_path):
        f = tmp_path / "decisions.jsonl"
        content = (
            json.dumps(_triage_record(issue=1))
            + "\n\n"
            + json.dumps(_triage_record(issue=2))
            + "\n"
        )
        f.write_text(content)
        result = parse_jev_decisions(f)
        assert len(result.live) == 2

    def test_reads_auto_merge_row_logged_by_implement_review(self, tmp_path, monkeypatch):
        """Regression (#480): a worktree implement review's row reaches the report's file."""
        import autoloop.implement_issue as impl
        from autoloop.config import AutoLoopConfig, RepoContext

        monkeypatch.setattr(impl, "cfg", AutoLoopConfig(repo="acme-corp/widget", jev_mode="shadow"))
        ctx = RepoContext.for_data_dir(tmp_path / "data", repo_dir=tmp_path / "checkout")
        wt_path = ctx.worktree_dir / "autoloop/3-add-widget"
        wt_path.mkdir(parents=True)
        review = json.dumps({"result": '{"approved": true, "issues": [], "summary": "ok"}'})

        def fake_run(cmd, **kwargs):
            stdout = "src/foo.py\n" if cmd[0] == "git" else review
            return type("R", (), {"returncode": 0, "stdout": stdout, "stderr": ""})()

        monkeypatch.setattr(impl.subprocess, "run", fake_run)
        jev = {"meets_acceptance_criteria": 0.9, "latency": 0.05, "cost": 0.0001}
        monkeypatch.setattr("autoloop.jev.should_auto_merge", lambda *a, **kw: jev)

        impl.review_implementation(
            {"number": 3, "title": "Add widget", "body": "spec"},
            "autoloop/3-add-widget",
            repo_dir=wt_path,
            ctx=ctx,
        )

        result = parse_jev_decisions(ctx.data_dir / "jev_decisions.jsonl")
        assert result.backfilled == []
        assert len(result.live) == 1
        entry = result.live[0]
        assert entry.point == "auto-merge"
        assert entry.issue == 3
        assert entry.jev_call == jev
        assert entry.incumbent_call["approved"] is True


# --- compute_triage_stats ---


class TestComputeTriageStats:
    def test_empty_entries(self):
        result = compute_triage_stats([])
        assert result["n"] == 0
        assert result["agree_count"] == 0
        assert result["disagree_count"] == 0
        assert result["uncertain_count"] == 0
        assert result["agreement_rate"] == 0.0
        assert result["disagreement_breakdown"] == {}
        assert result["uncertainty_rate"] == 0.0
        assert result["weekly_trends"] == []

    def test_all_agree(self):
        entries = [
            _make_triage_entry(well_formed=0.92, needs_decomp=0.09, verdict="ready"),
            _make_triage_entry(well_formed=0.93, needs_decomp=0.08, verdict="ready"),
        ]
        result = compute_triage_stats(entries)
        assert result["n"] == 2
        assert result["agree_count"] == 2
        assert result["disagree_count"] == 0
        assert result["uncertain_count"] == 0
        assert result["agreement_rate"] == 1.0
        assert result["disagreement_breakdown"] == {}
        assert result["uncertainty_rate"] == 0.0

    def test_disagreement_ready_vs_rejected(self):
        entries = [
            _make_triage_entry(
                well_formed=0.92,
                needs_decomp=0.09,
                verdict="rejected",
            ),
        ]
        result = compute_triage_stats(entries)
        assert result["n"] == 1
        assert result["agree_count"] == 0
        assert result["disagree_count"] == 1
        assert result["agreement_rate"] == 0.0
        assert result["disagreement_breakdown"] == {"ready-vs-rejected": 1}

    def test_needs_decomposition_agreement(self):
        entries = [
            _make_triage_entry(
                well_formed=0.88,
                needs_decomp=0.78,
                verdict="needs-decomposition",
            ),
        ]
        result = compute_triage_stats(entries)
        assert result["agree_count"] == 1
        assert result["agreement_rate"] == 1.0

    def test_low_well_formed_inferred_rejected(self):
        entries = [
            _make_triage_entry(
                well_formed=0.70,
                needs_decomp=0.10,
                verdict="rejected",
            ),
        ]
        result = compute_triage_stats(entries)
        assert result["agree_count"] == 1
        assert result["agreement_rate"] == 1.0

    def test_uncertainty_rate_with_would_fallback(self):
        entries = [
            _make_triage_entry(
                well_formed=0.92,
                needs_decomp=0.09,
                verdict="ready",
            ),
            _make_triage_entry(
                well_formed=0.88,
                needs_decomp=0.19,
                verdict="ready",
                would_fallback=True,
            ),
        ]
        result = compute_triage_stats(entries)
        assert result["n"] == 2
        assert result["agree_count"] == 1
        assert result["uncertain_count"] == 1
        assert result["uncertainty_rate"] == 0.5
        assert result["agreement_rate"] == 0.5

    def test_fallback_counts_as_uncertain(self):
        entries = [
            _make_triage_entry(verdict="ready", fallback=True),
        ]
        result = compute_triage_stats(entries)
        assert result["uncertain_count"] == 1
        assert result["uncertainty_rate"] == 1.0
        assert result["agreement_rate"] == 0.0

    def test_excludes_bias_warning_entries(self):
        entries = [
            _make_triage_entry(
                well_formed=0.92,
                needs_decomp=0.09,
                verdict="ready",
            ),
            _make_triage_entry(
                well_formed=0.50,
                needs_decomp=0.09,
                verdict="ready",
                bias_warning=True,
            ),
        ]
        result = compute_triage_stats(entries)
        assert result["n"] == 1
        assert result["agreement_rate"] == 1.0

    def test_all_bias_warning_returns_empty(self):
        entries = [
            _make_triage_entry(
                well_formed=0.92,
                needs_decomp=0.09,
                verdict="ready",
                bias_warning=True,
            ),
        ]
        result = compute_triage_stats(entries)
        assert result["n"] == 0
        assert result["agreement_rate"] == 0.0
        assert result["weekly_trends"] == []

    def test_excludes_automerge_entries(self):
        entries = [
            _make_automerge_entry(prob=0.75, approved=True),
        ]
        result = compute_triage_stats(entries)
        assert result["n"] == 0
        assert result["agreement_rate"] == 0.0
        assert result["weekly_trends"] == []

    def test_weekly_trends_grouped_by_week(self):
        entries = [
            _make_triage_entry(
                well_formed=0.92,
                needs_decomp=0.09,
                verdict="ready",
                timestamp="2026-09-28T07:00:00+00:00",
            ),
            _make_triage_entry(
                well_formed=0.91,
                needs_decomp=0.11,
                verdict="ready",
                timestamp="2026-10-05T07:00:00+00:00",
            ),
        ]
        result = compute_triage_stats(entries)
        trends = result["weekly_trends"]
        assert len(trends) == 2
        assert trends[0]["week"] == "2026-09-28"
        assert trends[1]["week"] == "2026-10-05"
        assert trends[0]["n"] == 1
        assert trends[0]["agree_count"] == 1
        assert trends[0]["agreement_rate"] == 1.0
        assert trends[1]["agreement_rate"] == 1.0

    def test_mixed_agreement_and_disagreement(self):
        entries = [
            _make_triage_entry(
                well_formed=0.92,
                needs_decomp=0.09,
                verdict="ready",
            ),
            _make_triage_entry(
                well_formed=0.92,
                needs_decomp=0.09,
                verdict="rejected",
            ),
            _make_triage_entry(
                well_formed=0.88,
                needs_decomp=0.78,
                verdict="needs-decomposition",
            ),
        ]
        result = compute_triage_stats(entries)
        assert result["n"] == 3
        assert result["agree_count"] == 2
        assert result["disagree_count"] == 1
        assert abs(result["agreement_rate"] - 2 / 3) < 0.001
        assert result["disagreement_breakdown"] == {"ready-vs-rejected": 1}


# --- compute_automerge_stats ---


class TestComputeAutomergeStats:
    def test_empty_entries(self):
        result = compute_automerge_stats([])
        assert result["mean"] == 0.0
        assert result["median"] == 0.0
        assert result["n_probabilities"] == 0
        assert result["n_with_outcome"] == 0
        assert result["agreement_with_outcome"] == 0.0
        assert all(v == 0 for v in result["distribution"].values())

    def test_exactly_three_gate_aligned_buckets(self):
        result = compute_automerge_stats([])
        keys = list(result["distribution"].keys())
        assert len(keys) == 3
        assert keys[0] == f"Act: reject (below {GATE_LOW})"
        assert keys[1] == f"Pipeline ({GATE_LOW}-{GATE_HIGH})"
        assert keys[2] == f"Act: merge ({GATE_HIGH}+)"

    def test_distribution_gate_buckets(self):
        entries = [
            _make_automerge_entry(prob=0.05),
            _make_automerge_entry(prob=0.1),
            _make_automerge_entry(prob=0.5),
            _make_automerge_entry(prob=0.9),
            _make_automerge_entry(prob=0.95),
        ]
        result = compute_automerge_stats(entries)
        dist = result["distribution"]
        assert dist[f"Act: reject (below {GATE_LOW})"] == 2
        assert dist[f"Pipeline ({GATE_LOW}-{GATE_HIGH})"] == 1
        assert dist[f"Act: merge ({GATE_HIGH}+)"] == 2

    def test_mean_and_median(self):
        entries = [
            _make_automerge_entry(prob=0.2),
            _make_automerge_entry(prob=0.4),
            _make_automerge_entry(prob=0.6),
        ]
        result = compute_automerge_stats(entries)
        assert abs(result["mean"] - 0.4) < 0.001
        assert abs(result["median"] - 0.4) < 0.001
        assert result["n_probabilities"] == 3

    def test_agreement_with_outcome(self):
        entries = [
            _make_automerge_entry(prob=0.8, approved=True),
            _make_automerge_entry(prob=0.3, approved=False),
            _make_automerge_entry(prob=0.8, approved=False),
        ]
        result = compute_automerge_stats(entries)
        assert abs(result["agreement_with_outcome"] - 2 / 3) < 0.001
        assert result["n_with_outcome"] == 3

    def test_excludes_triage_entries(self):
        entries = [
            _make_triage_entry(well_formed=0.92, needs_decomp=0.09, verdict="ready"),
            _make_automerge_entry(prob=0.75, approved=True),
        ]
        result = compute_automerge_stats(entries)
        assert abs(result["mean"] - 0.75) < 0.001
        assert result["n_probabilities"] == 1

    def test_fallback_excluded_from_probability(self):
        entries = [
            _make_automerge_entry(prob=0.5, approved=True),
            _make_automerge_entry(fallback=True),
        ]
        result = compute_automerge_stats(entries)
        assert abs(result["mean"] - 0.5) < 0.001
        assert result["n_probabilities"] == 1

    def test_boundary_0_goes_to_reject_bucket(self):
        entries = [_make_automerge_entry(prob=0.0)]
        result = compute_automerge_stats(entries)
        assert result["distribution"][f"Act: reject (below {GATE_LOW})"] == 1

    def test_boundary_at_gate_low_goes_to_fallback(self):
        entries = [_make_automerge_entry(prob=GATE_LOW)]
        result = compute_automerge_stats(entries)
        assert result["distribution"][f"Pipeline ({GATE_LOW}-{GATE_HIGH})"] == 1

    def test_boundary_at_gate_high_goes_to_merge(self):
        entries = [_make_automerge_entry(prob=GATE_HIGH)]
        result = compute_automerge_stats(entries)
        assert result["distribution"][f"Act: merge ({GATE_HIGH}+)"] == 1

    def test_boundary_1_goes_to_merge_bucket(self):
        entries = [_make_automerge_entry(prob=1.0)]
        result = compute_automerge_stats(entries)
        assert result["distribution"][f"Act: merge ({GATE_HIGH}+)"] == 1

    def test_single_entry(self):
        entries = [_make_automerge_entry(prob=0.55, approved=True)]
        result = compute_automerge_stats(entries)
        assert abs(result["mean"] - 0.55) < 0.001
        assert abs(result["median"] - 0.55) < 0.001
        assert result["agreement_with_outcome"] == 1.0
        assert result["n_probabilities"] == 1
        assert result["n_with_outcome"] == 1

    def test_configured_band_puts_0_7_in_deferred_zone(self):
        """Regression for #490: zones follow the configured band, not 0.35/0.65."""
        entries = [_make_automerge_entry(prob=0.7, approved=True)]
        result = compute_automerge_stats(entries, gate_low=0.15, gate_high=0.85)
        assert list(result["distribution"]) == [
            "Act: reject (below 0.15)",
            "Pipeline (0.15-0.85)",
            "Act: merge (0.85+)",
        ]
        assert result["distribution"]["Pipeline (0.15-0.85)"] == 1
        assert result["distribution"]["Act: merge (0.85+)"] == 0
        assert result["zone_agreement"]["Pipeline (0.15-0.85)"] == {"agreed": 1, "total": 1}
        assert result["zone_agreement"]["Act: merge (0.85+)"] == {"agreed": 0, "total": 0}

    def test_custom_band_moves_boundaries(self):
        entries = [_make_automerge_entry(prob=p) for p in (0.1, 0.2, 0.79, 0.8)]
        result = compute_automerge_stats(entries, gate_low=0.2, gate_high=0.8)
        assert result["distribution"] == {
            "Act: reject (below 0.2)": 1,
            "Pipeline (0.2-0.8)": 2,
            "Act: merge (0.8+)": 1,
        }


# --- One auto-merge sample per change (#558) ---


class TestDedupeAutoMerge:
    def test_implement_and_review_pr_rows_count_once(self):
        """Regression for #558: implement's row (no pr) and review-pr's row are one sample."""
        entries = [
            _make_automerge_entry(prob=0.62, issue=7, timestamp="2026-11-01T10:00:00+00:00"),
            _make_automerge_entry(prob=0.64, issue=7, pr=8, timestamp="2026-11-01T10:02:00+00:00"),
        ]
        result = compute_automerge_stats(entries)
        assert result["n_probabilities"] == 1
        assert result["n_with_outcome"] == 1
        assert abs(result["mean"] - 0.64) < 0.001

    def test_rows_for_different_issues_both_count(self):
        entries = [
            _make_automerge_entry(prob=0.62, issue=7),
            _make_automerge_entry(prob=0.64, issue=9, pr=10),
        ]
        assert compute_automerge_stats(entries)["n_probabilities"] == 2

    def test_keeps_latest_row_per_pr(self):
        entries = [
            _make_automerge_entry(prob=0.3, issue=7, pr=8),
            _make_automerge_entry(prob=0.9, issue=7, pr=8),
        ]
        assert dedupe_auto_merge(entries) == [entries[1]]

    def test_keeps_latest_row_per_issue_without_pr(self):
        entries = [
            _make_automerge_entry(prob=0.3, issue=7),
            _make_automerge_entry(prob=0.9, issue=7),
        ]
        assert dedupe_auto_merge(entries) == [entries[1]]

    def test_row_without_pr_after_last_pr_is_a_new_change(self):
        """A later implement run for the issue that hasn't reached review-pr counts on its own."""
        first = _make_automerge_entry(prob=0.3, issue=7)
        reviewed = _make_automerge_entry(prob=0.4, issue=7, pr=8)
        rerun = _make_automerge_entry(prob=0.9, issue=7)
        assert dedupe_auto_merge([first, reviewed, rerun]) == [reviewed, rerun]

    def test_row_without_pr_joins_the_next_pr_for_its_issue(self):
        rows = [
            _make_automerge_entry(prob=0.1, issue=7),
            _make_automerge_entry(prob=0.2, issue=7, pr=8),
            _make_automerge_entry(prob=0.3, issue=7),
            _make_automerge_entry(prob=0.4, issue=7, pr=12),
        ]
        assert dedupe_auto_merge(rows) == [rows[1], rows[3]]

    def test_pr_rows_without_issue_dedupe_by_pr(self):
        entries = [
            _make_automerge_entry(prob=0.3, issue=0, pr=8),
            _make_automerge_entry(prob=0.9, issue=0, pr=8),
            _make_automerge_entry(prob=0.5, issue=0, pr=9),
        ]
        assert dedupe_auto_merge(entries) == entries[1:]

    def test_rows_without_issue_or_pr_are_kept(self):
        entries = [_make_automerge_entry(issue=0), _make_automerge_entry(issue=0)]
        assert dedupe_auto_merge(entries) == entries

    def test_triage_rows_unaffected(self):
        triage = [_make_triage_entry(verdict="ready"), _make_triage_entry(verdict="rejected")]
        merge = [_make_automerge_entry(issue=1), _make_automerge_entry(issue=1, pr=2)]
        entries = [triage[0], merge[0], triage[1], merge[1]]
        assert dedupe_auto_merge(entries) == [triage[0], triage[1], merge[1]]
        assert compute_triage_stats(entries) == compute_triage_stats(triage)

    def test_calibration_counts_one_sample_per_change(self):
        entries = [
            _make_automerge_entry(prob=0.62, issue=7),
            _make_automerge_entry(prob=0.64, issue=7, pr=8),
        ]
        bins = compute_calibration(entries)["auto-merge.meets_acceptance_criteria"]["bins"]
        assert sum(b["n"] for b in bins) == 1

    def test_build_report_counts_one_sample_from_the_log(self, tmp_path):
        implement_row = _automerge_record(issue=7, prob=0.62)
        del implement_row["pr"]
        rows = [implement_row, _automerge_record(issue=7, pr=8, prob=0.64)]
        parsed = parse_jev_decisions(_write_jsonl(tmp_path / "jev_decisions.jsonl", rows))
        assert len(parsed.live) == 2
        report = build_report(parsed, generated_at="2026-12-01T00:00:00+00:00")
        assert "- **Mean confidence:** 0.640 (n=1 live)" in report.splitlines()


# --- render_jev_md ---


class TestRenderJevMd:
    def test_contains_counts_section(self):
        md = render_jev_md(
            _empty_triage_stats(),
            _empty_automerge_stats(),
            {
                "total": 100,
                "live": 60,
                "backfilled": 40,
                "date_range": "2026-09-25 to 2026-10-05",
            },
        )
        assert "## Counts" in md
        assert "**Total entries:** 100" in md
        assert "**Live entries:** 60" in md
        assert "**Backfilled entries:** 40" in md
        assert "2026-09-25 to 2026-10-05" in md

    def test_uses_agreement_not_calibration(self):
        md = render_jev_md(_empty_triage_stats(), _empty_automerge_stats(), _basic_counts())
        assert "Calibration" not in md
        assert "## Triage Agreement" in md
        assert "## Auto-Merge Agreement" in md

    def test_triage_shows_counts_and_confident_stat(self):
        stats = {
            "n": 20,
            "agree_count": 10,
            "disagree_count": 2,
            "uncertain_count": 8,
            "agreement_rate": 0.5,
            "uncertainty_rate": 0.4,
            "disagreement_breakdown": {"ready-vs-rejected": 2},
            "weekly_trends": [],
        }
        md = render_jev_md(stats, _empty_automerge_stats(), _basic_counts())
        assert "**Agreed:** 10 of 20" in md
        assert "**Disagreed:** 2 of 20" in md
        assert "**Uncertain (fell back):** 8 of 20" in md
        assert "**When confident, agreed:** 10 of 12 — 83% (n=12 live)" in md
        assert "ready-vs-rejected: 2" in md

    def test_automerge_shows_n_with_rates(self):
        stats = {
            "distribution": _empty_automerge_stats()["distribution"],
            "mean": 0.45,
            "median": 0.42,
            "n_probabilities": 15,
            "n_with_outcome": 12,
            "agreement_with_outcome": 0.667,
        }
        md = render_jev_md(_empty_triage_stats(), stats, _basic_counts())
        assert "(n=15 live)" in md
        assert "incumbent decision" in md
        assert "8/12" in md

    def test_contains_xychart_bar_block_with_gate_buckets(self):
        stats = _empty_automerge_stats()
        stats["distribution"][f"Act: reject (below {GATE_LOW})"] = 5
        stats["distribution"][f"Pipeline ({GATE_LOW}-{GATE_HIGH})"] = 3
        stats["distribution"][f"Act: merge ({GATE_HIGH}+)"] = 7
        stats["n_probabilities"] = 15
        md = render_jev_md(_empty_triage_stats(), stats, _basic_counts())
        assert "```mermaid" in md
        assert "xychart-beta" in md
        assert "bar [" in md
        assert "Action Zone" in md
        assert f'"Pipeline ({GATE_LOW}-{GATE_HIGH})"' in md

    def test_weekly_trends_rendered_as_table(self):
        triage = {
            "n": 10,
            "agree_count": 5,
            "disagree_count": 0,
            "uncertain_count": 5,
            "agreement_rate": 0.5,
            "uncertainty_rate": 0.5,
            "disagreement_breakdown": {},
            "weekly_trends": [
                {
                    "week": "2026-09-23",
                    "n": 6,
                    "agree_count": 3,
                    "disagree_count": 1,
                    "uncertain_count": 2,
                    "agreement_rate": 0.5,
                    "uncertainty_rate": 0.33,
                },
                {
                    "week": "2026-09-30",
                    "n": 4,
                    "agree_count": 2,
                    "disagree_count": 1,
                    "uncertain_count": 1,
                    "agreement_rate": 0.5,
                    "uncertainty_rate": 0.25,
                },
            ],
        }
        md = render_jev_md(triage, _empty_automerge_stats(), _basic_counts())
        assert "### Weekly Trends" in md
        assert "| Week | Agreed | Disagreed | Uncertain | n |" in md
        assert "| 9/23 | 3 | 1 | 2 | 6 |" in md
        assert "| 9/30 | 2 | 1 | 1 | 4 |" in md
        assert "line [" not in md

    def test_no_multiline_chart(self):
        triage = {
            "n": 2,
            "agree_count": 2,
            "disagree_count": 0,
            "uncertain_count": 0,
            "agreement_rate": 1.0,
            "uncertainty_rate": 0.0,
            "disagreement_breakdown": {},
            "weekly_trends": [
                {
                    "week": "2026-09-23",
                    "n": 1,
                    "agree_count": 1,
                    "uncertain_count": 0,
                    "agreement_rate": 1.0,
                    "uncertainty_rate": 0.0,
                },
            ],
        }
        md = render_jev_md(triage, _empty_automerge_stats(), _basic_counts())
        assert "line [" not in md

    def test_no_date_range_when_missing(self):
        md = render_jev_md(
            _empty_triage_stats(),
            _empty_automerge_stats(),
            {"total": 0, "live": 0, "backfilled": 0},
        )
        assert "Date range" not in md

    def test_no_weekly_table_when_no_trends(self):
        md = render_jev_md(
            _empty_triage_stats(),
            _empty_automerge_stats(),
            _basic_counts(),
        )
        assert "Weekly Trends" not in md

    def test_empty_disagreement_not_rendered(self):
        stats = _empty_triage_stats()
        stats["n"] = 1
        stats["agree_count"] = 1
        stats["agreement_rate"] = 1.0
        md = render_jev_md(stats, _empty_automerge_stats(), _basic_counts())
        assert "Disagreement breakdown" not in md

    def test_backfill_section_rendered_separately(self):
        backfill_triage = {
            "n": 5,
            "agree_count": 3,
            "disagree_count": 1,
            "uncertain_count": 1,
            "agreement_rate": 0.6,
            "uncertainty_rate": 0.2,
            "disagreement_breakdown": {},
            "weekly_trends": [],
        }
        md = render_jev_md(
            _empty_triage_stats(),
            _empty_automerge_stats(),
            _basic_counts(),
            backfill_triage_stats=backfill_triage,
        )
        assert "## Backfill" in md
        assert "### Backfill Triage Agreement" in md
        assert "3 of 5" in md

    def test_no_backfill_section_when_empty(self):
        md = render_jev_md(
            _empty_triage_stats(),
            _empty_automerge_stats(),
            _basic_counts(),
            backfill_triage_stats=_empty_triage_stats(),
            backfill_automerge_stats=_empty_automerge_stats(),
        )
        assert "## Backfill" not in md

    def test_verdict_line_appears_first(self):
        stats = {
            "n": 25,
            "agree_count": 20,
            "disagree_count": 3,
            "uncertain_count": 2,
            "agreement_rate": 0.8,
            "uncertainty_rate": 0.08,
            "disagreement_breakdown": {},
            "weekly_trends": [],
        }
        md = render_jev_md(stats, _empty_automerge_stats(), _basic_counts())
        lines = md.split("\n")
        assert lines[0] == "# JEV Report"
        assert "**Verdict:**" in lines[2]
        assert "87%" in lines[2]
        assert "n=23" in lines[2]

    def test_verdict_too_few_below_min_n(self):
        stats = {
            "n": 5,
            "agree_count": 4,
            "disagree_count": 1,
            "uncertain_count": 0,
            "agreement_rate": 0.8,
            "uncertainty_rate": 0.0,
            "disagreement_breakdown": {},
            "weekly_trends": [],
        }
        md = render_jev_md(stats, _empty_automerge_stats(), _basic_counts())
        assert "too few decisions to judge" in md
        assert "n=5" in md

    def test_legend_section(self):
        md = render_jev_md(_empty_triage_stats(), _empty_automerge_stats(), _basic_counts())
        assert "## Legend" in md
        assert "Incumbent decision" in md
        assert "Fell back" in md
        assert f"Pipeline ({GATE_LOW}" in md
        assert "Backfilled" in md

    def test_states_band_and_legend_uses_it(self):
        md = render_jev_md(
            _empty_triage_stats(),
            _empty_automerge_stats(),
            _basic_counts(),
            gate_low=0.2,
            gate_high=0.8,
        )
        assert "**Band:** 0.2–0.8 (from config)" in md
        assert "**Pipeline (0.2–0.8):**" in md

    def test_band_defaults_to_jev_constants(self):
        md = render_jev_md(_empty_triage_stats(), _empty_automerge_stats(), _basic_counts())
        assert f"**Band:** {GATE_LOW}–{GATE_HIGH} (from config)" in md

    def test_min_n_guard_triage_percent(self):
        stats = {
            "n": 10,
            "agree_count": 8,
            "disagree_count": 2,
            "uncertain_count": 0,
            "agreement_rate": 0.8,
            "uncertainty_rate": 0.0,
            "disagreement_breakdown": {},
            "weekly_trends": [],
        }
        md = render_jev_md(stats, _empty_automerge_stats(), _basic_counts())
        assert "8 of 10 (too few to judge, n=10 live)" in md

    def test_min_n_guard_automerge_percent(self):
        stats = {
            "distribution": _empty_automerge_stats()["distribution"],
            "mean": 0.6,
            "median": 0.6,
            "n_probabilities": 10,
            "n_with_outcome": 8,
            "agreement_with_outcome": 0.75,
        }
        md = render_jev_md(_empty_triage_stats(), stats, _basic_counts())
        assert "not enough live data yet; n=8 live (6/8 agreed, need 20 to judge)" in md

    def test_no_outcomes_yet_automerge(self):
        automerge = _empty_automerge_stats()
        automerge["n_probabilities"] = 5
        md = render_jev_md(_empty_triage_stats(), automerge, _basic_counts())
        assert "no outcomes yet" in md

    def test_zone_agreement_table(self):
        automerge = {
            "distribution": _empty_automerge_stats()["distribution"],
            "mean": 0.6,
            "median": 0.6,
            "n_probabilities": 25,
            "n_with_outcome": 20,
            "agreement_with_outcome": 0.8,
            "zone_agreement": {
                f"Act: reject (below {GATE_LOW})": {"agreed": 5, "total": 6},
                f"Pipeline ({GATE_LOW}-{GATE_HIGH})": {"agreed": 3, "total": 4},
                f"Act: merge ({GATE_HIGH}+)": {"agreed": 8, "total": 10},
            },
        }
        md = render_jev_md(_empty_triage_stats(), automerge, _basic_counts())
        assert "### Per-Zone Agreement" in md
        assert f"| Act: merge ({GATE_HIGH}+) | 8 | 10 | 80% (n=10 live) |" in md

    def test_generated_at_date(self):
        md = render_jev_md(
            _empty_triage_stats(),
            _empty_automerge_stats(),
            _basic_counts(),
            generated_at="2026-10-10 12:00 UTC",
        )
        assert "Generated at 2026-10-10 12:00 UTC" in md

    def test_weekly_rows_sum_to_n(self):
        triage = {
            "n": 25,
            "agree_count": 15,
            "disagree_count": 3,
            "uncertain_count": 7,
            "agreement_rate": 0.6,
            "uncertainty_rate": 0.28,
            "disagreement_breakdown": {},
            "weekly_trends": [
                {
                    "week": "2026-09-23",
                    "n": 10,
                    "agree_count": 6,
                    "disagree_count": 1,
                    "uncertain_count": 3,
                    "agreement_rate": 0.6,
                    "uncertainty_rate": 0.3,
                },
            ],
        }
        md = render_jev_md(triage, _empty_automerge_stats(), _basic_counts())
        for line in md.split("\n"):
            if line.startswith("| ") and not line.startswith("| Week") and "|--" not in line:
                cols = [c.strip() for c in line.strip("|").split("|")]
                if len(cols) == 5:
                    agreed, disagreed, uncertain, n = (
                        int(cols[1]),
                        int(cols[2]),
                        int(cols[3]),
                        int(cols[4]),
                    )
                    assert agreed + disagreed + uncertain == n


def _full_triage_stats(n=25, agree=15, disagree=3, uncertain=7):
    return {
        "n": n,
        "agree_count": agree,
        "disagree_count": disagree,
        "uncertain_count": uncertain,
        "agreement_rate": agree / n,
        "uncertainty_rate": uncertain / n,
        "disagreement_breakdown": {"ready-vs-rejected": disagree},
        "weekly_trends": [
            {
                "week": "2026-09-21",
                "n": 10,
                "agree_count": 6,
                "disagree_count": 2,
                "uncertain_count": 2,
                "agreement_rate": 0.6,
                "uncertainty_rate": 0.2,
            },
            {
                "week": "2026-09-28",
                "n": 15,
                "agree_count": 9,
                "disagree_count": 1,
                "uncertain_count": 5,
                "agreement_rate": 0.6,
                "uncertainty_rate": 0.33,
            },
        ],
    }


def _full_automerge_stats(n_prob=30, n_out=25, agreed=20):
    stats = _empty_automerge_stats()
    stats["distribution"][f"Act: reject (below {GATE_LOW})"] = 5
    stats["distribution"][f"Pipeline ({GATE_LOW}-{GATE_HIGH})"] = 10
    stats["distribution"][f"Act: merge ({GATE_HIGH}+)"] = n_prob - 15
    stats["mean"] = 0.6
    stats["median"] = 0.6
    stats["n_probabilities"] = n_prob
    stats["n_with_outcome"] = n_out
    stats["agreement_with_outcome"] = agreed / n_out if n_out else 0.0
    stats["zone_agreement"] = {
        f"Act: reject (below {GATE_LOW})": {"agreed": 4, "total": 5},
        f"Pipeline ({GATE_LOW}-{GATE_HIGH})": {"agreed": 6, "total": 8},
        f"Act: merge ({GATE_HIGH}+)": {"agreed": agreed - 10, "total": n_out - 13},
    }
    return stats


class TestRenderJevMdLayout:
    def test_first_mermaid_block_before_counts(self):
        md = render_jev_md(_full_triage_stats(), _full_automerge_stats(), _basic_counts())
        assert md.index("```mermaid") < md.index("## Counts")
        assert md.index("## Charts") < md.index("```mermaid")

    def test_section_order(self):
        md = render_jev_md(
            _full_triage_stats(),
            _full_automerge_stats(),
            _basic_counts(),
            backfill_triage_stats=_full_triage_stats(),
            backfill_automerge_stats=_full_automerge_stats(),
            generated_at="2026-11-08 07:00 UTC",
        )
        order = [
            "# JEV Report",
            "**Verdict:**",
            "## Charts",
            "## Counts",
            "## Triage Agreement",
            "### Weekly Trends",
            "## Auto-Merge Agreement",
            "### Per-Zone Agreement",
            "## Backfill",
            "## Legend",
            "*Generated at",
        ]
        positions = [md.index(heading) for heading in order]
        assert positions == sorted(positions)

    def test_charts_heading_omitted_when_nothing_to_chart(self):
        md = render_jev_md(_empty_triage_stats(), _empty_automerge_stats(), _basic_counts())
        assert "## Charts" not in md
        assert "```mermaid" not in md

    def test_triage_agreement_chart(self):
        md = render_jev_md(_full_triage_stats(), _empty_automerge_stats(), _basic_counts())
        assert 'title "Triage: Jev vs Incumbent (n=25 live)"' in md
        assert "bar [15, 3, 7]" in md

    def test_weekly_trends_chart_labels_carry_n(self):
        md = render_jev_md(_full_triage_stats(), _empty_automerge_stats(), _basic_counts())
        assert "Weekly Triage Agreement When Confident" in md
        assert '"9/21 (n=8 live)"' in md
        assert '"9/28 (n=10 live)"' in md
        assert "bar [75, 90]" in md
        assert "line [" not in md

    def test_weekly_chart_skips_weeks_without_confident_calls(self):
        triage = _full_triage_stats()
        triage["weekly_trends"][0].update(agree_count=0, disagree_count=0, uncertain_count=10)
        md = render_jev_md(triage, _empty_automerge_stats(), _basic_counts())
        assert "9/21 (n=" not in md
        assert '"9/28 (n=10 live)"' in md

    def test_automerge_chart_title_carries_n(self):
        md = render_jev_md(_empty_triage_stats(), _full_automerge_stats(), _basic_counts())
        assert 'title "Auto-Merge Confidence by Action Zone (n=30 live)"' in md

    def test_every_percentage_has_n_on_same_line(self):
        md = render_jev_md(
            _full_triage_stats(),
            _full_automerge_stats(),
            _basic_counts(),
            backfill_triage_stats=_full_triage_stats(n=30, agree=20, disagree=2, uncertain=8),
            backfill_automerge_stats=_full_automerge_stats(n_prob=40, n_out=30, agreed=24),
        )
        pct_lines = [line for line in md.split("\n") if re.search(r"\d%", line)]
        assert pct_lines
        for line in pct_lines:
            assert "n=" in line, line

    def test_live_and_backfill_automerge_rendered_separately(self):
        md = render_jev_md(
            _empty_triage_stats(),
            _full_automerge_stats(n_prob=30, n_out=25, agreed=20),
            _basic_counts(),
            backfill_automerge_stats=_full_automerge_stats(n_prob=40, n_out=30, agreed=24),
        )
        live = md[md.index("## Auto-Merge Agreement") : md.index("## Backfill")]
        backfill = md[md.index("## Backfill") : md.index("## Legend")]
        assert "20/25 — 80% (n=25 live)" in live
        assert "backfill" not in live
        assert "24/30 — 80% (n=30 backfill)" in backfill
        assert "n=30 backfill" in backfill
        assert " live)" not in backfill

    def test_not_enough_live_automerge_data_line(self):
        md = render_jev_md(
            _empty_triage_stats(),
            _full_automerge_stats(n_prob=30, n_out=11, agreed=9),
            _basic_counts(),
        )
        section = md[md.index("## Auto-Merge Agreement") :]
        assert "not enough live data yet; n=11 live" in section
        assert "too few to judge" in section
        assert not re.search(r"\d%", section)

    def test_not_enough_live_automerge_data_with_no_outcomes(self):
        md = render_jev_md(_empty_triage_stats(), _empty_automerge_stats(), _basic_counts())
        assert "not enough live data yet; n=0 live (no outcomes yet" in md

    def test_not_enough_backfill_automerge_data_says_backfill(self):
        md = render_jev_md(
            _empty_triage_stats(),
            _empty_automerge_stats(),
            _basic_counts(),
            backfill_automerge_stats=_full_automerge_stats(n_prob=30, n_out=5, agreed=4),
        )
        assert "not enough backfill data yet; n=5 backfill" in md

    def test_backfill_charts_inside_backfill_section(self):
        md = render_jev_md(
            _empty_triage_stats(),
            _empty_automerge_stats(),
            _basic_counts(),
            backfill_triage_stats=_full_triage_stats(),
        )
        assert "## Charts" not in md
        assert md.index("## Backfill") < md.index(
            'title "Triage: Jev vs Incumbent (n=25 backfill)"'
        )

    def test_verdict_carries_live_n(self):
        md = render_jev_md(_full_triage_stats(), _empty_automerge_stats(), _basic_counts())
        assert "**Verdict:** Jev agreed on 83% (n=18 live) of confident calls" in md


class TestRateWithN:
    def test_formats_rate_and_population(self):
        assert _rate_with_n(0.82, 11, "live") == "82% (n=11 live)"
        assert _rate_with_n(1.0, 3, "backfill") == "100% (n=3 backfill)"


class TestWithoutFooter:
    def test_strips_generated_at_footer(self):
        a = render_jev_md(
            _full_triage_stats(), _empty_automerge_stats(), _basic_counts(), generated_at="a"
        )
        b = render_jev_md(
            _full_triage_stats(), _empty_automerge_stats(), _basic_counts(), generated_at="b"
        )
        assert a != b
        assert _without_footer(a) == _without_footer(b)
        assert "Generated at" not in _without_footer(a)

    def test_no_footer_is_unchanged(self):
        md = render_jev_md(_full_triage_stats(), _empty_automerge_stats(), _basic_counts())
        assert _without_footer(md) == md.rstrip()

    def test_body_change_is_detected(self):
        a = render_jev_md(
            _full_triage_stats(), _empty_automerge_stats(), _basic_counts(), generated_at="a"
        )
        b = render_jev_md(
            _full_triage_stats(agree=14, uncertain=8),
            _empty_automerge_stats(),
            _basic_counts(),
            generated_at="a",
        )
        assert _without_footer(a) != _without_footer(b)


# --- compute tests: zone_agreement and disagree_count ---


class TestComputeAutomergeZoneAgreement:
    def test_zone_agreement_computed(self):
        entries = [
            _make_automerge_entry(prob=0.9, approved=True),
            _make_automerge_entry(prob=0.9, approved=False),
            _make_automerge_entry(prob=0.1, approved=False),
        ]
        result = compute_automerge_stats(entries)
        za = result["zone_agreement"]
        merge_zone = za[f"Act: merge ({GATE_HIGH}+)"]
        assert merge_zone["total"] == 2
        assert merge_zone["agreed"] == 1
        reject_zone = za[f"Act: reject (below {GATE_LOW})"]
        assert reject_zone["total"] == 1
        assert reject_zone["agreed"] == 1

    def test_zone_agreement_empty(self):
        result = compute_automerge_stats([])
        za = result["zone_agreement"]
        for zone_data in za.values():
            assert zone_data["agreed"] == 0
            assert zone_data["total"] == 0


class TestWeeklyTrendsDisagreeCount:
    def test_disagree_count_in_weekly_trends(self):
        entries = [
            _make_triage_entry(
                well_formed=0.92,
                needs_decomp=0.09,
                verdict="ready",
                timestamp="2026-09-28T07:00:00+00:00",
            ),
            _make_triage_entry(
                well_formed=0.92,
                needs_decomp=0.09,
                verdict="rejected",
                timestamp="2026-09-28T08:00:00+00:00",
            ),
        ]
        result = compute_triage_stats(entries)
        trends = result["weekly_trends"]
        assert len(trends) == 1
        assert trends[0]["agree_count"] == 1
        assert trends[0]["disagree_count"] == 1
        assert trends[0]["uncertain_count"] == 0
        assert trends[0]["n"] == 2


# --- Auto-merge backfill: live shadow call and tagged append ---

JEV_SHADOW_RESULT = {
    "meets_acceptance_criteria": 0.91,
    "latency": 0.42,
    "cost": 0.0012,
    "would_fallback": False,
}


def _backfill_cfg():
    return AutoLoopConfig(repo="acme-corp/widget", diff_truncation=50, jev_model="acme/jev-test")


def _run_backfill(fake, ctx, capsys, *, dry_run=False, jev_result=JEV_SHADOW_RESULT):
    script = _load_backfill_script()
    argv = ["--point", "auto-merge"] + (["--dry-run"] if dry_run else [])
    with (
        patch("autoloop.jev_log.subprocess.run", side_effect=fake),
        patch("autoloop.jev.should_auto_merge", return_value=dict(jev_result)) as jev_mock,
    ):
        code = script.main(argv, cfg=_backfill_cfg(), ctx=ctx)
    assert code == 0
    return jev_mock, capsys.readouterr().out


def _rows(log_file):
    if not log_file.exists():
        return []
    return [json.loads(line) for line in log_file.read_text().splitlines() if line.strip()]


class TestAutoMergeBackfill:
    def test_appends_one_tagged_record(self, tmp_path, capsys):
        fake = _fake_pr_12(prs=[_pr(12, "autoloop/12-foo", created_at="2026-10-03T09:30:00Z")])

        _run_backfill(fake, _make_ctx(tmp_path), capsys)

        (record,) = _rows(tmp_path / "jev_decisions.jsonl")
        assert record["backfill"] is True
        assert record["point"] == "auto-merge"
        assert record["issue"] == 12
        assert record["pr"] == 12
        assert record["incumbent_call"]["approved"] is True
        assert record["jev_call"] == JEV_SHADOW_RESULT
        assert record["outcome"] == "incumbent"
        assert record["ttft"] == 0.42
        assert record["cost"] == 0.0012
        assert record["timestamp"] == "2026-10-03T09:30:00Z"
        assert record["backfill_inputs"] == {"issue_text": "current", "diff": "first_commit"}
        assert record["backfilled_at"]
        assert record["final_outcome"] == "merged"

    def test_closed_pr_records_closed_unmerged(self, tmp_path, capsys):
        fake = _fake_pr_12(prs=[_pr(12, "autoloop/12-foo", state="CLOSED")])

        _run_backfill(fake, _make_ctx(tmp_path), capsys)

        (record,) = _rows(tmp_path / "jev_decisions.jsonl")
        assert record["final_outcome"] == "closed_unmerged"

    def test_calls_jev_with_first_commit_diff_issue_text_model_and_shadow(self, tmp_path, capsys):
        fake = _fake_pr_12()

        jev_mock, _ = _run_backfill(fake, _make_ctx(tmp_path), capsys)

        jev_mock.assert_called_once()
        issue_text, diff = jev_mock.call_args.args
        assert issue_text == "Title: Add foo\n\nBody: Do the foo."
        assert diff == fake.diffs[FIRST_SHA]
        assert diff != fake.diffs[HEAD_SHA]
        assert jev_mock.call_args.kwargs["model"] == "acme/jev-test"
        assert jev_mock.call_args.kwargs["mode"] == "shadow"

    def test_dry_run_lists_candidates_and_skips_without_calls_or_writes(self, tmp_path, capsys):
        ctx = _make_ctx(tmp_path)
        log_file = tmp_path / "jev_decisions.jsonl"
        log_file.write_text(json.dumps(_auto_merge_record(issue=30, pr=30)) + "\n")
        before = log_file.read_bytes()
        fake = _fake_pr_12(
            prs=[
                _pr(12, "autoloop/12-foo"),
                _pr(20, "autoloop/20-bar"),
                _pr(30, "autoloop/30-baz"),
            ],
            comments={12: [{"body": "**Review passed:** ok"}], 20: [{"body": "hi"}]},
        )

        jev_mock, out = _run_backfill(fake, ctx, capsys, dry_run=True)

        jev_mock.assert_not_called()
        assert log_file.read_bytes() == before
        assert "PRs to backfill: 1" in out
        assert "PR #12 (issue #12, autoloop/12-foo)" in out
        assert "would call Jev should_auto_merge (dry-run)" in out
        assert _skip_count(out, "no_incumbent") == 1
        assert _skip_count(out, "already_recorded") == 1

    @pytest.mark.parametrize("existing", [{"issue": 99, "pr": 12}, {"issue": 12}])
    def test_skips_pr_already_recorded(self, tmp_path, capsys, existing):
        ctx = _make_ctx(tmp_path)
        log_decision(_auto_merge_record(**existing), ctx)
        before = (tmp_path / "jev_decisions.jsonl").read_bytes()

        jev_mock, out = _run_backfill(_fake_pr_12(), ctx, capsys)

        jev_mock.assert_not_called()
        assert _skip_count(out, "already_recorded") == 1
        assert (tmp_path / "jev_decisions.jsonl").read_bytes() == before

    def test_skips_pr_without_review_comment_as_no_incumbent(self, tmp_path, capsys):
        fake = _fake_pr_12(comments={12: [{"body": "Looks interesting."}]})

        jev_mock, out = _run_backfill(fake, _make_ctx(tmp_path), capsys)

        jev_mock.assert_not_called()
        assert _skip_count(out, "no_incumbent") == 1
        assert not (tmp_path / "jev_decisions.jsonl").exists()

    @pytest.mark.parametrize(
        ("body", "approved"),
        [
            ("**Review passed:** mutation gate and semantic review both passed.", True),
            ("**Semantic review failed:**\nThe change is incomplete.", False),
            ("Review found issues:\n- missing tests", False),
        ],
    )
    def test_incumbent_verdict_parsing(self, tmp_path, capsys, body, approved):
        fake = _fake_pr_12(comments={12: [{"body": body}]})

        _run_backfill(fake, _make_ctx(tmp_path), capsys)

        (record,) = _rows(tmp_path / "jev_decisions.jsonl")
        assert record["incumbent_call"]["approved"] is approved
        assert record["incumbent_call"]["feedback"] == body

    def test_second_run_appends_nothing_and_keeps_rows_byte_identical(self, tmp_path, capsys):
        ctx = _make_ctx(tmp_path)
        log_file = tmp_path / "jev_decisions.jsonl"
        log_file.write_text(json.dumps(_triage_record(issue=5)) + "\n")
        original = log_file.read_bytes()

        _run_backfill(_fake_pr_12(), ctx, capsys)
        after_first = log_file.read_bytes()
        jev_mock, out = _run_backfill(_fake_pr_12(), ctx, capsys)

        jev_mock.assert_not_called()
        assert after_first.startswith(original)
        assert len(_rows(log_file)) == 2
        assert log_file.read_bytes() == after_first
        assert _skip_count(out, "already_recorded") == 1

    def test_jev_outage_writes_nothing_so_a_later_run_retries(self, tmp_path, capsys):
        outage = {"fallback": True, "reason": "missing API key", "fallback_cause": "outage"}

        _, out = _run_backfill(_fake_pr_12(), _make_ctx(tmp_path), capsys, jev_result=outage)

        assert _skip_count(out, "jev_error") == 1
        assert not (tmp_path / "jev_decisions.jsonl").exists()

    def test_backfilled_records_parse_as_backfilled_not_live(self, tmp_path, capsys):
        log_file = tmp_path / "jev_decisions.jsonl"
        _write_jsonl(log_file, [_automerge_record(issue=7)])

        _run_backfill(_fake_pr_12(), _make_ctx(tmp_path), capsys)
        result = parse_jev_decisions(log_file)

        assert [(e.issue, e.pr) for e in result.backfilled] == [(12, 12)]
        assert result.backfilled[0].point == "auto-merge"
        assert [e.issue for e in result.live] == [7]

    def test_uses_repo_context_data_dir_not_repo_local(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        repo_local = tmp_path / "autoloop" / "jev_decisions.jsonl"
        repo_local.parent.mkdir()
        repo_local.write_text(json.dumps(_auto_merge_record(issue=12, pr=12)) + "\n")
        before = repo_local.read_bytes()
        data_dir = tmp_path / "data"

        jev_mock, out = _run_backfill(_fake_pr_12(), _make_ctx(data_dir), capsys)

        jev_mock.assert_called_once()
        assert f"Decisions file: {data_dir / 'jev_decisions.jsonl'}" in out
        assert len(_rows(data_dir / "jev_decisions.jsonl")) == 1
        assert repo_local.read_bytes() == before


# --- calibration (#495) ---

WELL_FORMED = "triage.well_formed"
NEEDS_DECOMP = "triage.needs_decomposition"
MEETS_AC = "auto-merge.meets_acceptance_criteria"
BIN_LABELS = ["0–0.15", "0.15–0.35", "0.35–0.5", "0.5–0.65", "0.65–0.85", "0.85–1"]


def _merge_rows(pairs):
    """Auto-merge entries from (probability, approved, count) triples."""
    return [
        _make_automerge_entry(prob=prob, approved=approved)
        for prob, approved, count in pairs
        for _ in range(count)
    ]


def _bin_summary(bins):
    return [(b["label"], b["n"], b["share"]) for b in bins]


def _render_calibration(entries):
    return render_jev_md(
        _empty_triage_stats(),
        _empty_automerge_stats(),
        _basic_counts(),
        calibration=compute_calibration(entries),
    )


class TestCalibrationBins:
    def test_boundary_values_land_in_documented_bin_and_empty_bin_kept(self):
        entries = [
            _make_triage_entry(well_formed=0.15, verdict="rejected"),
            _make_triage_entry(well_formed=0.35, verdict="ready"),
            _make_triage_entry(well_formed=0.4, verdict="rejected"),
            _make_triage_entry(well_formed=0.5, verdict="ready"),
            _make_triage_entry(well_formed=0.65, verdict="needs-decomposition"),
            _make_triage_entry(well_formed=0.85, verdict="ready"),
            _make_triage_entry(well_formed=0.9, verdict="rejected"),
            _make_triage_entry(well_formed=1.0, verdict="ready"),
        ]

        bins = calibration_bins(entries, WELL_FORMED)

        assert _bin_summary(bins) == [
            ("0–0.15", 0, None),
            ("0.15–0.35", 1, 0.0),
            ("0.35–0.5", 2, 0.5),
            ("0.5–0.65", 1, 1.0),
            ("0.65–0.85", 1, 1.0),
            ("0.85–1", 3, 2 / 3),
        ]

    def test_needs_decomposition_positive_is_needs_decomposition_verdict(self):
        entries = [
            _make_triage_entry(needs_decomp=0.9, verdict="needs-decomposition"),
            _make_triage_entry(needs_decomp=0.95, verdict="ready"),
            _make_triage_entry(needs_decomp=0.05, verdict="rejected"),
        ]

        bins = calibration_bins(entries, NEEDS_DECOMP)

        assert (bins[0]["n"], bins[0]["share"]) == (1, 0.0)
        assert (bins[-1]["n"], bins[-1]["share"]) == (2, 0.5)

    def test_auto_merge_positive_is_approved(self):
        entries = _merge_rows([(0.1, False, 3), (0.1, True, 1), (0.9, True, 2)])

        bins = calibration_bins(entries, MEETS_AC)

        assert (bins[0]["n"], bins[0]["share"]) == (4, 0.25)
        assert (bins[-1]["n"], bins[-1]["share"]) == (2, 1.0)
        assert sum(b["n"] for b in bins) == 6

    def test_rows_without_probability_or_incumbent_are_skipped(self):
        entries = [
            _make_automerge_entry(fallback=True),
            JevEntry("", 1, "auto-merge", {"meets_acceptance_criteria": 0.9}, {}),
            _make_automerge_entry(prob=0.9),
        ]

        assert sum(b["n"] for b in calibration_bins(entries, MEETS_AC)) == 1

    def test_non_live_rows_excluded_from_bin_counts(self, tmp_path):
        shadow = _automerge_record(issue=3, prob=0.9)
        shadow["shadow"] = True
        other_source = _automerge_record(issue=4, prob=0.9)
        other_source["source"] = "replay"
        log_file = _write_jsonl(
            tmp_path / "jev_decisions.jsonl",
            [
                _automerge_record(issue=1, prob=0.9),
                _automerge_record(issue=2, prob=0.1, approved=False),
                _automerge_record(issue=5, prob=0.9, backfill=True),
                shadow,
                other_source,
            ],
        )
        parsed = parse_jev_decisions(log_file)

        bins = calibration_bins(parsed.live + parsed.backfilled, MEETS_AC)

        assert [b["n"] for b in bins] == [1, 0, 0, 0, 0, 1]
        md = build_report(parsed)
        section = md[md.index(f"### {MEETS_AC}") :]
        assert "| 0.85–1 | n=1 | 100% |" in section


class TestSuggestBandEdges:
    def test_returns_widest_edges_meeting_threshold_and_minimum(self):
        entries = _merge_rows(
            [
                (0.1, False, 20),
                (0.2, False, 15),
                (0.4, False, 5),
                (0.4, True, 5),
                (0.55, True, 3),
                (0.55, False, 3),
                (0.7, True, 9),
                (0.7, False, 1),
                (0.9, True, 25),
            ]
        )

        edges = suggest_band_edges(entries, MEETS_AC)

        # Low 0.5 covers 45 calls at 89%; 0.35 covers 35 at 100%; 0.15 is narrower.
        assert edges["low"] == {"edge": 0.35, "agreement": 1.0, "n": 35, "reason": None}
        # High 0.5 covers 41 calls at 90%; 0.65 covers 35 at 97%; 0.85 has only 25.
        assert edges["high"]["edge"] == 0.65
        assert edges["high"]["n"] == 35
        assert edges["high"]["agreement"] == pytest.approx(34 / 35)
        assert format_band_edges(edges) == "low 0.35 (100%, n=35); high 0.65 (97%, n=35)"

    def test_not_enough_data_below_minimum_calls(self):
        entries = _merge_rows([(0.1, False, 14), (0.9, True, 15)])

        edges = suggest_band_edges(entries, MEETS_AC)

        assert edges["low"]["reason"] == NOT_ENOUGH_DATA
        assert edges["high"]["reason"] == NOT_ENOUGH_DATA
        assert edges["low"]["edge"] is None and edges["high"]["edge"] is None
        assert format_band_edges(edges) == "not enough data"

    def test_no_edge_reaches_threshold(self):
        entries = _merge_rows(
            [(0.1, False, 20), (0.1, True, 20), (0.9, True, 20), (0.9, False, 20)]
        )

        edges = suggest_band_edges(entries, MEETS_AC)

        assert edges["low"]["reason"] == "no edge reaches 95%"
        assert edges["high"]["reason"] == "no edge reaches 95%"
        assert format_band_edges(edges) == "no edge reaches 95%"

    def test_one_side_found_other_side_reported(self):
        entries = _merge_rows([(0.1, False, 30), (0.9, True, 5)])

        edges = suggest_band_edges(entries, MEETS_AC)

        assert edges["low"]["edge"] == 0.5
        assert format_band_edges(edges) == "low 0.5 (100%, n=30); high: not enough data"


class TestBaselineAgreement:
    def _fixture(self):
        return _merge_rows([(0.9, True, 51), (0.2, False, 3), (0.8, False, 2)])

    def test_always_picks_most_common_incumbent_verdict(self):
        baseline = baseline_agreement(self._fixture(), MEETS_AC)

        assert baseline["label"] == "always approve"
        assert baseline["n"] == 56
        assert f"{baseline['agreement']:.0%}" == "91%"

    def test_negative_majority(self):
        entries = [_make_triage_entry(needs_decomp=0.1, verdict="ready")] * 3 + [
            _make_triage_entry(needs_decomp=0.9, verdict="needs-decomposition")
        ]

        baseline = baseline_agreement(entries, NEEDS_DECOMP)

        assert baseline == {"label": "never decompose", "agreement": 0.75, "n": 4}

    def test_jev_agreement(self):
        assert jev_agreement(self._fixture(), MEETS_AC) == {"agreement": 54 / 56, "n": 56}

    def test_rendered_alongside_jev_agreement(self):
        md = _render_calibration(self._fixture())

        section = md[md.index(f"### {MEETS_AC}") :]
        assert "- **Baseline:** always approve: 91%, n=56 vs Jev: 96%, n=56" in section

    def test_no_live_calls(self):
        md = _render_calibration([])

        assert "- **Baseline:** no live calls yet (n=0)" in md


class TestCalibrationSection:
    def _parsed(self, tmp_path):
        records = [
            _triage_record(issue=1, well_formed=0.92, needs_decomp=0.1, verdict="ready"),
            _triage_record(issue=2, well_formed=0.2, needs_decomp=0.3, verdict="rejected"),
            _triage_record(
                issue=3, well_formed=0.7, needs_decomp=0.8, verdict="needs-decomposition"
            ),
            _automerge_record(issue=4, prob=0.9, approved=True),
            _automerge_record(issue=5, prob=0.1, approved=False),
        ]
        return parse_jev_decisions(_write_jsonl(tmp_path / "jev_decisions.jsonl", records))

    def test_report_has_one_table_per_probability_with_six_bins_in_order(self, tmp_path):
        md = build_report(self._parsed(tmp_path))

        assert "## Calibration" in md
        section = md[md.index("## Calibration") : md.index("## Legend")]
        headings = [f"### {WELL_FORMED}", f"### {NEEDS_DECOMP}", f"### {MEETS_AC}"]
        positions = [section.index(h) for h in headings]
        assert positions == sorted(positions)
        for start, end in zip(positions, positions[1:] + [len(section)]):
            table = section[start:end]
            rows = [line for line in table.split("\n") if line.startswith("| ")]
            assert [row.split("|")[1].strip() for row in rows[1:]] == BIN_LABELS
            assert table.count("**Suggested band edges:**") == 1
            assert table.count("**Baseline:**") == 1

    def test_empty_bins_show_n_zero(self, tmp_path):
        md = build_report(self._parsed(tmp_path))

        section = md[md.index(f"### {MEETS_AC}") :]
        assert "| 0.35–0.5 | n=0 | — |" in section
        assert "| 0–0.15 | n=1 | 0% |" in section
        assert "- **Suggested band edges:** not enough data (n=2)" in section

    def test_section_between_automerge_and_backfill(self, tmp_path):
        md = render_jev_md(
            _full_triage_stats(),
            _full_automerge_stats(),
            _basic_counts(),
            backfill_triage_stats=_full_triage_stats(),
            calibration=compute_calibration(self._parsed(tmp_path).live),
        )

        assert md.index("### Per-Zone Agreement") < md.index("## Calibration")
        assert md.index("## Calibration") < md.index("## Backfill")

    def test_every_percentage_has_n_on_same_line(self):
        entries = _merge_rows(
            [(0.1, False, 20), (0.1, True, 20), (0.9, True, 20), (0.9, False, 20)]
        )
        md = _render_calibration(entries)

        section = md[md.index("## Calibration") : md.index("## Legend")]
        pct_lines = [line for line in section.split("\n") if re.search(r"\d%", line)]
        assert pct_lines
        for line in pct_lines:
            assert "n=" in line, line

    def test_omitted_without_calibration_data(self):
        md = render_jev_md(_empty_triage_stats(), _empty_automerge_stats(), _basic_counts())

        assert "## Calibration" not in md

    def test_main_writes_calibration_section(self, tmp_path, capsys):
        ctx = RepoContext.for_data_dir(tmp_path, repo_dir=tmp_path)
        _write_jsonl(tmp_path / "jev_decisions.jsonl", [_automerge_record(prob=0.9)])

        jev_report.main(ctx=ctx)

        assert "## Calibration" in capsys.readouterr().out

    def test_build_report_empty(self):
        md = build_report(ParsedDecisions(backfilled=[], live=[]))

        assert "## Calibration" in md


class TestCalibrationConstants:
    def test_module_level_constants(self):
        assert jev_report.CALIBRATION_BIN_EDGES == (0.0, 0.15, 0.35, 0.5, 0.65, 0.85, 1.0)
        assert jev_report.CALIBRATION_AGREEMENT_THRESHOLD == 0.95
        assert jev_report.CALIBRATION_MIN_CALLS == 30

    def test_changing_bin_edges_changes_output(self, monkeypatch):
        entries = _merge_rows([(0.3, True, 1)])
        before = _render_calibration(entries)
        monkeypatch.setattr(jev_report, "CALIBRATION_BIN_EDGES", (0.0, 0.5, 1.0))

        after = _render_calibration(entries)

        assert "| 0.15–0.35 | n=1 | 100% |" in before
        assert "| 0–0.5 | n=1 | 100% |" in after
        assert "0.15–0.35" not in after

    def test_changing_threshold_changes_output(self, monkeypatch):
        entries = _merge_rows([(0.1, False, 28), (0.1, True, 2), (0.9, True, 30)])
        before = _render_calibration(entries)
        monkeypatch.setattr(jev_report, "CALIBRATION_AGREEMENT_THRESHOLD", 0.9)

        after = _render_calibration(entries)

        assert "low: no edge reaches 95%" in before
        assert "low 0.5 (93%, n=30)" in after

    def test_changing_minimum_calls_changes_output(self, monkeypatch):
        entries = _merge_rows([(0.1, False, 10), (0.9, True, 10)])
        before = _render_calibration(entries)
        monkeypatch.setattr(jev_report, "CALIBRATION_MIN_CALLS", 10)

        after = _render_calibration(entries)

        assert "**Suggested band edges:** not enough data" in before
        assert "low 0.5 (100%, n=10); high 0.5 (100%, n=10)" in after


# --- Applied band (#494) ---


def _banded_triage_record(needs_decomp, nd_low, issue=1):
    record = _triage_record(issue=issue, well_formed=0.92, needs_decomp=needs_decomp)
    record["jev_call"]["band"] = {
        "well_formed": {"low": 0.15, "high": 0.85},
        "needs_decomposition": {"low": nd_low, "high": 0.85},
    }
    return record


def _parse_rows(tmp_path, records):
    return parse_jev_decisions(_write_jsonl(tmp_path / "jev_decisions.jsonl", records))


class TestStoredBand:
    def test_parse_moves_band_out_of_jev_call(self, tmp_path):
        parsed = _parse_rows(tmp_path, [_banded_triage_record(0.3, 0.35)])

        entry = parsed.live[0]
        assert entry.jev_call == {"well_formed": 0.92, "needs_decomposition": 0.3}
        assert entry.band["needs_decomposition"] == {"low": 0.35, "high": 0.85}
        assert "band" in entry.raw["jev_call"]

    def test_row_without_band_parses_with_empty_band(self, tmp_path):
        parsed = _parse_rows(tmp_path, [_triage_record()])

        assert parsed.live[0].band == {}

    def test_stored_band_decides_confident_or_uncertain(self, tmp_path):
        confident = _parse_rows(tmp_path, [_banded_triage_record(0.3, 0.35)]).live
        uncertain = _parse_rows(tmp_path, [_banded_triage_record(0.3, 0.15)]).live

        confident_stats = compute_triage_stats(confident)
        uncertain_stats = compute_triage_stats(uncertain)

        assert confident_stats["uncertain_count"] == 0
        assert confident_stats["agree_count"] == 1
        assert uncertain_stats["uncertain_count"] == 1
        assert uncertain_stats["agree_count"] == 0

    def test_stored_band_wins_over_current_config(self, tmp_path):
        entries = _parse_rows(tmp_path, [_banded_triage_record(0.3, 0.35)]).live

        # Current shared edges would call 0.3 uncertain; the row's stored band says confident.
        stats = compute_triage_stats(entries, gate_low=0.15, gate_high=0.85)

        assert stats["uncertain_count"] == 0

    def test_stored_band_rebuckets_weekly_trends(self, tmp_path):
        records = [
            _banded_triage_record(0.3, 0.35, issue=1),
            _banded_triage_record(0.3, 0.15, issue=2),
        ]
        entries = _parse_rows(tmp_path, records).live

        week = compute_triage_stats(entries)["weekly_trends"][0]

        assert week["uncertain_count"] == 1
        assert week["agree_count"] == 1

    def test_row_without_band_is_bucketed_with_shared_edges(self, tmp_path):
        rows = [
            _triage_record(issue=1, well_formed=0.92, needs_decomp=0.3),
            _automerge_record(issue=2, prob=0.2),
        ]
        entries = _parse_rows(tmp_path, rows).live

        triage = compute_triage_stats(entries, gate_low=0.25, gate_high=0.85)
        narrow = compute_automerge_stats(entries, gate_low=0.25, gate_high=0.85)
        default = compute_automerge_stats(entries)

        assert triage["n"] == 1
        assert triage["agree_count"] == 1
        assert narrow["distribution"]["Act: reject (below 0.25)"] == 1
        assert default["distribution"]["Pipeline (0.15-0.85)"] == 1

    def test_band_missing_a_probability_falls_back_to_shared_edges(self, tmp_path):
        record = _triage_record(well_formed=0.92, needs_decomp=0.3)
        record["jev_call"]["band"] = {"well_formed": {"low": 0.15, "high": 0.85}}
        entries = _parse_rows(tmp_path, [record]).live

        assert compute_triage_stats(entries)["uncertain_count"] == 1
        assert compute_triage_stats(entries, gate_low=0.35)["uncertain_count"] == 0

    def test_auto_merge_zone_uses_stored_band(self, tmp_path):
        record = _automerge_record(prob=0.82)
        record["jev_call"]["band"] = {"meets_acceptance_criteria": {"low": 0.2, "high": 0.8}}
        entries = _parse_rows(tmp_path, [record]).live

        stats = compute_automerge_stats(entries)

        assert stats["distribution"]["Act: merge (0.85+)"] == 1
        assert stats["zone_agreement"]["Act: merge (0.85+)"] == {"agreed": 1, "total": 1}

    def test_logged_record_round_trips_through_report(self, tmp_path):
        ctx = _make_ctx(tmp_path)
        record = _triage_record(well_formed=0.92, needs_decomp=0.3)
        log_decision(record, ctx, AutoLoopConfig())

        parsed = parse_jev_decisions(ctx.data_dir / "jev_decisions.jsonl")

        assert parsed.live[0].band["needs_decomposition"] == {"low": 0.35, "high": 0.85}
        assert compute_triage_stats(parsed.live)["uncertain_count"] == 0


class TestBandDisplay:
    DIFFERENT = {
        WELL_FORMED: (0.15, 0.85),
        NEEDS_DECOMP: (0.35, 0.85),
        MEETS_AC: (0.15, 0.85),
    }
    SAME = {WELL_FORMED: (0.2, 0.8), NEEDS_DECOMP: (0.2, 0.8), MEETS_AC: (0.2, 0.8)}

    def _render(self, bands):
        return render_jev_md(
            _empty_triage_stats(),
            _empty_automerge_stats(),
            _basic_counts(),
            calibration=compute_calibration([]),
            bands=bands,
        )

    def test_differing_bands_shown_per_probability(self):
        md = self._render(self.DIFFERENT)

        for key, (low, high) in self.DIFFERENT.items():
            start = md.index(f"### {key}")
            end = md.index("- **Baseline:**", start)
            assert f"- **Band:** {low}–{high} (from config)" in md[start:end]

    def test_identical_bands_add_no_band_text(self):
        md = self._render(self.SAME)

        assert md == self._render(None)
        section = md[md.index("## Calibration") : md.index("## Legend")]
        assert "**Band:**" not in section

    def test_probability_bands_resolves_config_table(self):
        bands = jev_report.probability_bands(
            {"auto-merge": {"meets_acceptance_criteria": {"high": 0.9}}}, 0.2, 0.8
        )

        assert bands == {
            WELL_FORMED: (0.2, 0.8),
            NEEDS_DECOMP: (0.2, 0.8),
            MEETS_AC: (0.2, 0.9),
        }

    def test_probability_bands_defaults_to_built_in_overrides(self):
        bands = jev_report.probability_bands()

        assert bands[NEEDS_DECOMP] == (0.35, 0.85)
        assert bands[WELL_FORMED] == (0.15, 0.85)

    def test_build_report_shows_default_differing_bands(self):
        md = build_report(ParsedDecisions(backfilled=[], live=[]))

        section = md[md.index(f"### {NEEDS_DECOMP}") :]
        assert "- **Band:** 0.35–0.85 (from config)" in section

    def test_build_report_hides_bands_when_config_makes_them_identical(self):
        md = build_report(ParsedDecisions(backfilled=[], live=[]), bands={"triage": {}})

        section = md[md.index("## Calibration") : md.index("## Legend")]
        assert "**Band:**" not in section

    def test_main_passes_bands_to_report(self, tmp_path, capsys):
        ctx = RepoContext.for_data_dir(tmp_path, repo_dir=tmp_path)
        _write_jsonl(tmp_path / "jev_decisions.jsonl", [_automerge_record(prob=0.9)])

        jev_report.main(ctx=ctx, bands={"triage": {"well_formed": {"low": 0.3}}})

        md = capsys.readouterr().out
        section = md[md.index(f"### {WELL_FORMED}") :]
        assert "- **Band:** 0.3–0.85 (from config)" in section


class TestPerProbabilityZones:
    """Zones, labels, legend and the Band line follow each probability's own band (#505)."""

    MERGE_HIGH = {"triage": {}, "auto-merge": {"meets_acceptance_criteria": {"high": 0.8}}}
    DECOMP_LOW = {"triage": {"needs_decomposition": {"low": 0.35}}}

    def _rows(self, tmp_path):
        # The triage row stores a band for well_formed only, so needs_decomposition (0.3)
        # is bucketed with the configured band. The auto-merge rows store no band.
        triage = _triage_record(issue=1, well_formed=0.92, needs_decomp=0.3)
        triage["jev_call"]["band"] = {"well_formed": {"low": 0.15, "high": 0.85}}
        return _parse_rows(
            tmp_path,
            [triage, _automerge_record(issue=2, prob=0.82), _automerge_record(issue=3, prob=0.1)],
        )

    def test_override_changes_only_its_own_zone_counts(self, tmp_path):
        live = self._rows(tmp_path).live
        merge = jev_report.probability_bands(self.MERGE_HIGH)
        decomp = jev_report.probability_bands(self.DECOMP_LOW)

        assert compute_automerge_stats(live)["distribution"] == {
            "Act: reject (below 0.15)": 1,
            "Pipeline (0.15-0.85)": 1,
            "Act: merge (0.85+)": 0,
        }
        assert compute_automerge_stats(live, bands=merge)["distribution"] == {
            "Act: reject (below 0.15)": 1,
            "Pipeline (0.15-0.8)": 0,
            "Act: merge (0.8+)": 1,
        }
        assert compute_automerge_stats(live, bands=decomp) == compute_automerge_stats(live)
        assert compute_triage_stats(live)["uncertain_count"] == 1
        assert compute_triage_stats(live, bands=merge)["uncertain_count"] == 1
        assert compute_triage_stats(live, bands=decomp)["uncertain_count"] == 0

    def test_build_report_buckets_with_configured_bands(self, tmp_path):
        parsed = self._rows(tmp_path)

        merge_md = build_report(parsed, bands=self.MERGE_HIGH)
        decomp_md = build_report(parsed, bands=self.DECOMP_LOW)

        assert '"Act: merge (0.8+)"' in merge_md
        assert "- **Uncertain (fell back):** 1 of 1" in merge_md
        assert '"Act: merge (0.85+)"' in decomp_md
        assert "- **Uncertain (fell back):** 0 of 1" in decomp_md

    def test_legend_lists_band_per_probability(self):
        md = build_report(ParsedDecisions(backfilled=[], live=[]), bands=self.MERGE_HIGH)

        legend = md[md.index("## Legend") :]
        assert "- **Pipeline:** confidence too close to call" in legend
        assert f"  - {WELL_FORMED}: 0.15–0.85" in legend
        assert f"  - {NEEDS_DECOMP}: 0.15–0.85" in legend
        assert f"  - {MEETS_AC}: 0.15–0.8" in legend
        assert "**Pipeline (" not in legend

    def test_band_line_lists_override(self):
        md = build_report(ParsedDecisions(backfilled=[], live=[]))

        assert f"**Band:** 0.15–0.85 (from config); {NEEDS_DECOMP}: 0.35–0.85\n" in md

    def test_band_line_lists_every_override(self):
        bands = {"triage": self.DECOMP_LOW["triage"], "auto-merge": self.MERGE_HIGH["auto-merge"]}

        md = build_report(ParsedDecisions(backfilled=[], live=[]), bands=bands)

        assert (
            f"**Band:** 0.15–0.85 (from config); {NEEDS_DECOMP}: 0.35–0.85; {MEETS_AC}: 0.15–0.8\n"
        ) in md

    def test_no_overrides_report_is_unchanged(self, tmp_path):
        parsed = self._rows(tmp_path)

        md = build_report(parsed, bands={"triage": {}})

        # The report as built before #505: shared-band stats and no per-probability bands.
        legacy = render_jev_md(
            compute_triage_stats(parsed.live),
            compute_automerge_stats(parsed.live),
            {"total": 3, "live": 3, "backfilled": 0, "date_range": "2026-09-28 to 2026-09-28"},
            backfill_triage_stats=compute_triage_stats([]),
            backfill_automerge_stats=compute_automerge_stats([]),
            calibration=compute_calibration(parsed.live),
        )
        assert md == legacy
        assert "**Band:** 0.15–0.85 (from config)\n" in md
        assert "- **Pipeline (0.15–0.85):** confidence too close to call" in md


# --- Auto-merge yardsticks: final outcome and 7-day human edit (#496) ---

_MISSING = object()
MERGED_AT = "2026-10-01T12:00:00+00:00"
FINAL_NO_DATA = (
    "- **Baseline (final outcome):** no data"
    " (no live rows with a merged or closed-unmerged final_outcome)"
)
EDIT_NO_RUNS = "- **Baseline (7-day human edit):** no data (no run history)"


def _outcome_entry(prob, final_outcome=_MISSING, pr=_MISSING, **raw_extra):
    """A live auto-merge entry; raw carries final_outcome unless it's left _MISSING."""
    raw = dict(raw_extra)
    if final_outcome is not _MISSING:
        raw["final_outcome"] = final_outcome
    return JevEntry(
        timestamp="2026-09-28T09:00:00+00:00",
        issue=_next_number(),
        point="auto-merge",
        jev_call={"meets_acceptance_criteria": prob},
        incumbent_call={"approved": True, "feedback": "test"},
        is_backfill=bool(raw.get("backfill")),
        pr=_next_number() if pr is _MISSING else pr,
        raw=raw,
    )


def _outcome_rows(triples):
    """Live auto-merge entries from (probability, final_outcome, count) triples."""
    return [_outcome_entry(prob, outcome) for prob, outcome, count in triples for _ in range(count)]


def _run(pr, edits, merged_at=MERGED_AT):
    return {"type": "implement", "pr_number": pr, "merged_at": merged_at, "human_edits": edits}


def _meets_ac_lines(md):
    return md[md.index(f"### {MEETS_AC}") : md.index("## Legend")].split("\n")


def _render_yardsticks(entries, runs=None):
    return render_jev_md(
        _empty_triage_stats(),
        _empty_automerge_stats(),
        _basic_counts(),
        calibration=compute_calibration(entries, runs),
    )


class TestFinalOutcomeCalibration:
    def test_bins_n_and_merged_share(self):
        entries = _outcome_rows(
            [
                (0.1, "closed_unmerged", 1),
                (0.1, "merged", 1),
                (0.2, "closed_unmerged", 1),
                (0.4, "merged", 1),
                (0.55, "merged", 1),
                (0.7, "closed_unmerged", 1),
                (0.9, "merged", 2),
            ]
        )

        result = final_outcome_calibration(entries)

        assert _bin_summary(result["bins"]) == [
            ("0–0.15", 2, 0.5),
            ("0.15–0.35", 1, 0.0),
            ("0.35–0.5", 1, 1.0),
            ("0.5–0.65", 1, 1.0),
            ("0.65–0.85", 1, 0.0),
            ("0.85–1", 2, 1.0),
        ]
        assert result["n"] == 8
        assert result["no_data"] is None

    def test_unknown_missing_and_non_live_rows_excluded(self):
        entries = [
            _outcome_entry(0.9, "merged"),
            _outcome_entry(0.1, "closed_unmerged"),
            _outcome_entry(0.9),
            _outcome_entry(0.9, None),
            _outcome_entry(0.9, "open"),
            _outcome_entry(0.9, ["merged"]),
            _outcome_entry(0.9, "merged", backfill=True),
            _outcome_entry(0.9, "merged", shadow=True),
            _outcome_entry(0.9, "merged", source="replay"),
        ]

        result = final_outcome_calibration(entries)

        assert [b["n"] for b in result["bins"]] == [1, 0, 0, 0, 0, 1]
        assert result["n"] == 2
        assert result["baseline"]["n"] == 2

    def test_backfill_records_from_file_excluded(self, tmp_path):
        backfilled = _automerge_record(issue=1, prob=0.9, backfill=True)
        backfilled["final_outcome"] = "merged"
        live = _automerge_record(issue=2, prob=0.1, approved=False)
        live["final_outcome"] = "closed_unmerged"
        parsed = parse_jev_decisions(
            _write_jsonl(tmp_path / "jev_decisions.jsonl", [backfilled, live])
        )

        result = final_outcome_calibration(parsed.live + parsed.backfilled)

        assert [b["n"] for b in result["bins"]] == [1, 0, 0, 0, 0, 0]

    def test_baseline_rendered_next_to_jev_agreement(self):
        entries = _outcome_rows(
            [(0.9, "merged", 3), (0.2, "closed_unmerged", 2), (0.3, "merged", 1)]
        )

        result = final_outcome_calibration(entries)

        assert result["baseline"] == {"label": "always merge", "agreement": 4 / 6, "n": 6}
        assert result["jev"] == {"agreement": 5 / 6, "n": 6}
        lines = _meets_ac_lines(_render_yardsticks(entries))
        assert "- **Baseline (final outcome):** always merge: 67%, n=6 vs Jev: 83%, n=6" in lines

    def test_closed_majority_baseline(self):
        entries = _outcome_rows([(0.2, "closed_unmerged", 3), (0.9, "merged", 1)])

        result = final_outcome_calibration(entries)

        assert result["baseline"] == {"label": "always close", "agreement": 0.75, "n": 4}


class TestHumanEditedWithin:
    def test_classifies_edited_within_window_unedited_and_late_edits(self):
        runs = [
            _run(1, ["2026-10-03T12:00:00+00:00"]),
            _run(2, []),
            _run(3, ["2026-10-08T12:00:01+00:00"]),
            _run(4, ["2026-10-08T12:00:00+00:00"]),
        ]

        assert human_edited_within(runs) == {1: True, 2: False, 3: False, 4: True}

    def test_edit_before_merge_not_counted(self):
        assert human_edited_within([_run(1, ["2026-09-30T12:00:00+00:00"])]) == {1: False}

    def test_naive_timestamps_read_as_utc(self):
        runs = [_run(1, ["2026-10-02T00:00:00"], merged_at="2026-10-01T12:00:00")]

        assert human_edited_within(runs) == {1: True}

    def test_rows_without_signal_or_with_bad_timestamps_skipped(self):
        runs = [
            {"type": "implement", "issue": 5, "pr_number": 1, "success": True},
            {"type": "implement", "pr_number": 2, "merged_at": MERGED_AT},
            _run(3, [], merged_at=None),
            _run(4, ["not a date"]),
            _run(5, "2026-10-02T00:00:00+00:00"),
            {"merged_at": MERGED_AT, "human_edits": []},
        ]

        assert human_edited_within(runs) == {}

    def test_any_row_marking_edited_wins(self):
        runs = [_run(1, []), _run(1, ["2026-10-02T12:00:00+00:00"]), _run(1, [])]

        assert human_edited_within(runs) == {1: True}

    def test_window_days_parameter(self):
        runs = [_run(1, ["2026-10-04T12:00:00+00:00"])]

        assert human_edited_within(runs, window_days=2) == {1: False}

    def test_load_run_history_skips_malformed_lines(self, tmp_path):
        ctx = RepoContext.for_data_dir(tmp_path, repo_dir=tmp_path)
        (tmp_path / "run_history.jsonl").write_text(
            json.dumps(_run(1, [])) + "\n\nnot json\n[1, 2]\n" + json.dumps(_run(2, [])) + "\n"
        )

        assert [r["pr_number"] for r in load_run_history(ctx)] == [1, 2]

    def test_load_run_history_missing_file(self, tmp_path):
        assert load_run_history(RepoContext.for_data_dir(tmp_path, repo_dir=tmp_path)) == []


class TestHumanEditCalibration:
    def test_bins_share_of_prs_without_human_edit(self):
        entries = [
            _outcome_entry(0.9, pr=1),
            _outcome_entry(0.9, pr=2),
            _outcome_entry(0.1, pr=3),
            _outcome_entry(0.9, pr=4),
            _outcome_entry(0.9, pr=None),
            _outcome_entry(0.9, pr=5, backfill=True),
        ]
        edited = {1: False, 2: True, 3: True, 5: False}

        result = human_edit_calibration(entries, edited)

        assert [b["n"] for b in result["bins"]] == [1, 0, 0, 0, 0, 2]
        assert result["bins"][0]["share"] == 0.0
        assert result["bins"][-1]["share"] == 0.5
        assert result["baseline"] == {"label": "always edited", "agreement": 2 / 3, "n": 3}
        assert result["jev"] == {"agreement": 2 / 3, "n": 3}

    def test_rendered_from_run_history(self):
        entries = [_outcome_entry(0.9, pr=1), _outcome_entry(0.9, pr=2)]
        runs = [_run(1, []), _run(2, ["2026-10-02T12:00:00+00:00"])]

        lines = _meets_ac_lines(_render_yardsticks(entries, runs))

        assert (
            "- **Baseline (7-day human edit):** always unedited: 50%, n=2 vs Jev: 50%, n=2"
        ) in lines
        assert "| 0.85–1 | n=2 | 100% | 50% (n=2) |" in lines


class TestYardstickNoData:
    def test_no_records_renders_both_no_data_notes(self):
        md = build_report(ParsedDecisions(backfilled=[], live=[]))

        lines = _meets_ac_lines(md)
        assert FINAL_NO_DATA in lines
        assert EDIT_NO_RUNS in lines

    def test_records_without_final_outcome(self, tmp_path):
        parsed = parse_jev_decisions(
            _write_jsonl(tmp_path / "jev_decisions.jsonl", [_automerge_record(prob=0.9)])
        )

        lines = _meets_ac_lines(build_report(parsed))

        assert FINAL_NO_DATA in lines
        assert "| 0.85–1 | n=1 | 100% |" in lines

    @pytest.mark.parametrize("runs", [None, []])
    def test_missing_or_empty_run_history(self, runs):
        lines = _meets_ac_lines(_render_yardsticks([_outcome_entry(0.9, "merged")], runs))

        assert EDIT_NO_RUNS in lines
        assert "- **Baseline (final outcome):** always merge: 100%, n=1 vs Jev: 100%, n=1" in lines

    def test_run_history_without_edit_signal(self):
        runs = [{"type": "implement", "issue": 10, "pr_number": 11, "success": True}]

        lines = _meets_ac_lines(_render_yardsticks([_outcome_entry(0.9)], runs))

        assert (
            "- **Baseline (7-day human edit):** no data"
            " (run history has no 7-day human-edit signal)"
        ) in lines

    def test_signal_for_other_prs_only(self):
        lines = _meets_ac_lines(_render_yardsticks([_outcome_entry(0.9, pr=11)], [_run(99, [])]))

        assert (
            "- **Baseline (7-day human edit):** no data"
            " (no live rows match a PR with the human-edit signal)"
        ) in lines

    def test_main_without_run_history_file(self, tmp_path, capsys):
        ctx = RepoContext.for_data_dir(tmp_path, repo_dir=tmp_path)
        _write_jsonl(tmp_path / "jev_decisions.jsonl", [_automerge_record(prob=0.9)])

        jev_report.main(ctx=ctx)

        lines = capsys.readouterr().out.split("\n")
        assert FINAL_NO_DATA in lines
        assert EDIT_NO_RUNS in lines

    def test_main_reads_run_history_from_data_dir(self, tmp_path, capsys):
        ctx = RepoContext.for_data_dir(tmp_path, repo_dir=tmp_path)
        _write_jsonl(tmp_path / "jev_decisions.jsonl", [_automerge_record(pr=11, prob=0.9)])
        _write_jsonl(tmp_path / "run_history.jsonl", [_run(11, [])])

        jev_report.main(ctx=ctx)

        md = capsys.readouterr().out
        assert "- **Baseline (7-day human edit):** always unedited: 100%, n=1" in md

    @pytest.mark.parametrize("decision", ["skipped-review", "skipped-label"])
    def test_main_accepts_auto_merge_skip_decisions(self, tmp_path, capsys, decision):
        """Run rows with the #633 auto-merge decisions don't disturb the report."""
        ctx = RepoContext.for_data_dir(tmp_path, repo_dir=tmp_path)
        _write_jsonl(tmp_path / "jev_decisions.jsonl", [_automerge_record(pr=11, prob=0.9)])
        run = {**_run(11, []), "auto_merge": {"decision": decision, "gates": {}}}
        _write_jsonl(tmp_path / "run_history.jsonl", [run])

        jev_report.main(ctx=ctx)

        md = capsys.readouterr().out
        assert "- **Baseline (7-day human edit):** always unedited: 100%, n=1" in md


class TestYardstickLabels:
    def _lines(self):
        entries = [
            _outcome_entry(0.9, "merged", pr=1),
            _outcome_entry(0.9, "merged", pr=2),
            _outcome_entry(0.1, "closed_unmerged", pr=3),
        ]
        runs = [_run(1, []), _run(2, ["2026-10-02T12:00:00+00:00"])]
        return _meets_ac_lines(_render_yardsticks(entries, runs))

    def test_states_incumbent_not_ground_truth_and_names_each_yardstick(self):
        assert (
            "- **Yardsticks:** **incumbent verdict** (approved),"
            " **final outcome** (merged), **7-day human edit** (no human edit)."
            " The incumbent's verdict is not ground truth."
        ) in self._lines()

    def test_table_has_a_labelled_column_per_yardstick_with_n_on_every_cell(self):
        lines = self._lines()

        assert (
            "| Bin | n | % approved (incumbent verdict) | % merged (final outcome)"
            " | % no human edit (7-day human edit) |"
        ) in lines
        assert "| 0.85–1 | n=2 | 100% | 100% (n=2) | 50% (n=2) |" in lines
        assert "| 0.35–0.5 | n=0 | — | — (n=0) | — (n=0) |" in lines
        rows = [line for line in lines if line.startswith("| 0")]
        assert len(rows) == 6
        for row in rows:
            assert row.count("n=") == 3, row

    def test_no_data_yardstick_gets_no_column(self):
        lines = _meets_ac_lines(_render_yardsticks([_outcome_entry(0.9)]))

        assert "| Bin | n | % approved (incumbent verdict) |" in lines
        assert "| 0.85–1 | n=1 | 100% |" in lines

    def test_triage_tables_unchanged(self):
        md = _render_yardsticks([])

        section = md[md.index(f"### {WELL_FORMED}") : md.index(f"### {MEETS_AC}")]
        assert "| Bin | n | % not rejected |" in section
        assert "Yardsticks" not in section
        assert "(final outcome)" not in section


NEW_PR_URL = "https://github.com/owner/repo/pull/120\n"
OLDER_REPORT_PRS = [
    {"number": 101, "headRefName": "chore/jev-report-2026-11-25"},
    {"number": 105, "headRefName": "chore/jev-report-2026-11-26"},
    {"number": 106, "headRefName": "chore/eval-2026-11-26"},
]


def _fake_publish_run(calls, open_prs, *, fail=()):
    """Fake subprocess.run for _publish_via_pr; fail holds command prefixes that exit 1."""

    def _fake(cmd, **kw):
        calls.append(cmd)
        if any(cmd[: len(prefix)] == list(prefix) for prefix in fail):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")
        stdout = ""
        if cmd[:3] == ["gh", "pr", "create"]:
            stdout = NEW_PR_URL
        elif cmd[:3] == ["gh", "pr", "list"]:
            stdout = json.dumps(open_prs)
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    return _fake


def _publish(tmp_path, open_prs, *, fail=()):
    ctx = _make_ctx(tmp_path, tmp_path)
    calls = []
    with patch("autoloop.jev_report.subprocess.run", _fake_publish_run(calls, open_prs, fail=fail)):
        result = jev_report._publish_via_pr(ctx, tmp_path / "JEV.md", "2026-11-27")
    return result, calls


def _close_calls(calls):
    return [c for c in calls if c[:3] == ["gh", "pr", "close"]]


class TestCloseSupersededReportPrs:
    def test_closes_only_older_report_prs(self, tmp_path):
        result, calls = _publish(tmp_path, OLDER_REPORT_PRS)

        assert ["gh", "pr", "list", "--state", "open", "--json", "number,headRefName"] in calls
        assert _close_calls(calls) == [
            ["gh", "pr", "close", "101", "--comment", "Superseded by #120."],
            ["gh", "pr", "close", "105", "--comment", "Superseded by #120."],
        ]
        assert result.startswith("PR created: https://github.com/owner/repo/pull/120")
        assert "Closed superseded report PRs: #101, #105" in result

    def test_unrelated_prs_untouched(self, tmp_path):
        _, calls = _publish(tmp_path, OLDER_REPORT_PRS)

        assert not any("106" in " ".join(c) for c in calls)

    def test_never_deletes_branches(self, tmp_path):
        _, calls = _publish(tmp_path, OLDER_REPORT_PRS)

        for cmd in _close_calls(calls):
            assert "--delete-branch" not in cmd and "-d" not in cmd
        assert not any(c[:2] == ["git", "push"] and "--delete" in c for c in calls)
        assert not any(c[:2] == ["git", "branch"] for c in calls)

    def test_no_close_when_pr_create_fails(self, tmp_path):
        result, calls = _publish(tmp_path, OLDER_REPORT_PRS, fail=[("gh", "pr", "create")])

        assert result.startswith("Error: PR creation failed")
        assert not any(c[:3] == ["gh", "pr", "list"] for c in calls)
        assert _close_calls(calls) == []

    def test_no_close_when_push_fails(self, tmp_path):
        result, calls = _publish(tmp_path, OLDER_REPORT_PRS, fail=[("git", "push")])

        assert result.startswith("Error: git push failed")
        assert _close_calls(calls) == []

    def test_list_failure_still_reports_pr_created(self, tmp_path):
        result, calls = _publish(tmp_path, OLDER_REPORT_PRS, fail=[("gh", "pr", "list")])

        assert result.startswith("PR created: https://github.com/owner/repo/pull/120")
        assert "Warning: could not list open report PRs" in result
        assert _close_calls(calls) == []

    def test_list_bad_json_still_reports_pr_created(self, tmp_path):
        ctx = _make_ctx(tmp_path, tmp_path)

        def fake_run(cmd, **kw):
            stdout = NEW_PR_URL if cmd[:3] == ["gh", "pr", "create"] else "not json"
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        with patch("autoloop.jev_report.subprocess.run", fake_run):
            result = jev_report._publish_via_pr(ctx, tmp_path / "JEV.md", "2026-11-27")

        assert result.startswith("PR created:")
        assert "Warning: could not list open report PRs" in result

    def test_close_failure_still_reports_pr_created(self, tmp_path):
        result, calls = _publish(tmp_path, OLDER_REPORT_PRS, fail=[("gh", "pr", "close", "101")])

        assert result.startswith("PR created: https://github.com/owner/repo/pull/120")
        assert "Warning: could not close superseded report PRs: #101" in result
        assert "Closed superseded report PRs: #105" in result
        assert len(_close_calls(calls)) == 2

    def test_gh_missing_on_list_still_reports_pr_created(self, tmp_path):
        ctx = _make_ctx(tmp_path, tmp_path)

        def fake_run(cmd, **kw):
            if cmd[:3] == ["gh", "pr", "list"]:
                raise FileNotFoundError("gh")
            stdout = NEW_PR_URL if cmd[:3] == ["gh", "pr", "create"] else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        with patch("autoloop.jev_report.subprocess.run", fake_run):
            result = jev_report._publish_via_pr(ctx, tmp_path / "JEV.md", "2026-11-27")

        assert result.startswith("PR created:")
        assert "gh not found" in result

    def test_new_pr_never_closed(self, tmp_path):
        open_prs = [
            {"number": 120, "headRefName": "chore/jev-report-2026-11-27"},
            {"number": 105, "headRefName": "chore/jev-report-2026-11-26"},
        ]
        _, calls = _publish(tmp_path, open_prs)

        assert _close_calls(calls) == [
            ["gh", "pr", "close", "105", "--comment", "Superseded by #120."]
        ]

    def test_new_branch_never_closed_even_with_other_number(self, tmp_path):
        open_prs = [{"number": 999, "headRefName": "chore/jev-report-2026-11-27"}]
        result, calls = _publish(tmp_path, open_prs)

        assert _close_calls(calls) == []
        assert result == "PR created: https://github.com/owner/repo/pull/120"

    def test_unparseable_pr_url_closes_nothing(self, tmp_path):
        ctx = _make_ctx(tmp_path, tmp_path)
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[:3] == ["gh", "pr", "list"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps(OLDER_REPORT_PRS), stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="created\n", stderr="")

        with patch("autoloop.jev_report.subprocess.run", fake_run):
            result = jev_report._publish_via_pr(ctx, tmp_path / "JEV.md", "2026-11-27")

        assert result.startswith("PR created: created")
        assert "could not parse new PR number" in result
        assert _close_calls(calls) == []

    def test_no_other_report_prs_adds_no_note(self, tmp_path):
        result, calls = _publish(tmp_path, [OLDER_REPORT_PRS[2]])

        assert result == "PR created: https://github.com/owner/repo/pull/120"
        assert _close_calls(calls) == []


class TestDefaultBranch:
    def _publish(self, tmp_path, head, cfg=None):
        ctx = _make_ctx(tmp_path, tmp_path)
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[:2] == ["git", "symbolic-ref"]:
                return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="not a symref")
            if cmd[:2] == ["git", "show"]:
                return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="no JEV.md")
            stdout = ""
            if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
                stdout = f"{head}\n"
            elif cmd[:3] == ["gh", "pr", "create"]:
                stdout = NEW_PR_URL
            elif cmd[:3] == ["gh", "pr", "list"]:
                stdout = "[]"
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        with patch("autoloop.jev_report.subprocess.run", fake_run):
            jev_report.main(ctx=ctx, publish=True, pr=True, cfg=cfg)
        return calls

    def _assert_uses_branch(self, calls, branch, other):
        assert ["git", "show", f"{branch}:JEV.md"] in calls
        assert ["git", "checkout", branch] in calls
        for cmd in calls:
            assert other not in cmd
            assert not any(arg.startswith((f"{other}:", f"origin/{other}")) for arg in cmd)

    def test_configured_default_branch_replaces_main(self, tmp_path, capsys):
        calls = self._publish(tmp_path, "trunk", AutoLoopConfig(default_branch="trunk"))

        assert "PR created:" in capsys.readouterr().out
        self._assert_uses_branch(calls, "trunk", "main")

    def test_no_default_branch_uses_main(self, tmp_path, capsys):
        calls = self._publish(tmp_path, "main")

        assert "PR created:" in capsys.readouterr().out
        self._assert_uses_branch(calls, "main", "trunk")

    def test_publish_rejects_main_when_default_branch_is_trunk(self, tmp_path, capsys):
        calls = self._publish(tmp_path, "main", AutoLoopConfig(default_branch="trunk"))

        assert "must be run from the trunk branch" in capsys.readouterr().out
        assert not [c for c in calls if c[:2] in (["git", "show"], ["git", "checkout"])]
        assert not (tmp_path / "JEV.md").exists()

    def test_unchanged_message_names_default_branch(self, tmp_path, capsys):
        ctx = _make_ctx(tmp_path, tmp_path)
        cfg = AutoLoopConfig(default_branch="trunk")
        preview = tmp_path / "preview.md"
        jev_report.main(ctx=ctx, output=preview)
        published = preview.read_text()

        def fake_run(cmd, **kw):
            stdout = published if cmd[:2] == ["git", "show"] else "trunk\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        with patch("autoloop.jev_report.subprocess.run", fake_run):
            jev_report.main(ctx=ctx, publish=True, pr=True, cfg=cfg)

        assert "JEV.md unchanged from trunk, skipping publish" in capsys.readouterr().out


class TestPrNumberFromUrl:
    def test_parses_number(self):
        assert jev_report._pr_number_from_url("https://github.com/owner/repo/pull/42") == 42

    def test_none_without_pull_path(self):
        assert jev_report._pr_number_from_url("") is None
        assert jev_report._pr_number_from_url("https://github.com/owner/repo") is None

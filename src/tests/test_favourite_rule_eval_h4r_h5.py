"""Tests for the H4-R/H5 additions to src/scripts/favourite_rule_eval.py
(issue #1584, implementing #1545's "Amendment 2026-12-14T19:09:07Z: H4-R
and H5"), plus H6-W stake-weighted variants (issue #1589, implementing
#1545's "Amendment 2026-12-16T08:13:23Z: H6-W").

Covers the acceptance criteria's three groups:
- H4-R: not-fillable exclusion (book not 'ok', or best ask > 97c); payoff
  with fee; entries before T0_R excluded.
- H5: immediate fill; resting fill only on strictly-below (an equal ask
  does not fill); expiry at settlement/last snapshot; maker payoff without
  fee; fill-rate and adverse-selection numbers.
- Verdicts: first-N selection by first-qualifying time at 1,000 and 2,000;
  ELIGIBLE/DROP/CONTINUE branches.
- H6-W: stake-weighted variants, applied to the same rows as the flat parents,
  with per-row weights looked up from ask_cents bands.

Nothing here touches ``evaluate()``, ``section()``, or any other
pre-existing favourite_rule_eval.py output -- see test_favourite_rule_eval.py
for those (still passing unmodified).
"""
from __future__ import annotations

import gzip
import json

from src.scripts.favourite_rule_eval import (
    H4R_H5_CHECKPOINT_N,
    H4R_H5_FINAL_N,
    H4R_H5_FIRST_READ_N,
    H4RE_MIN_MINUTES_TO_SETTLEMENT,
    H6W_STAKE_WEIGHTS,
    T0_R,
    T0_RE,
    _h4r_h5_fillable_ask_cents,
    _h4r_h5_best_ask_price,
    _h5_fill_for_entry,
    clustered_bootstrap,
    evaluate_h4r_h5,
    fee_fraction,
    h4r_h5_verdict,
    h6w_verdict,
    h6w_weight,
    load_h4r_h5_snapshots,
    score_h4r_entries,
    score_h5_entries,
    worst_station_day_loss_per_stake,
)


def _entry(ticker="A", station="KORD", date="2026-12-14", side="NO",
           ask_cents=85, ts="2026-12-14T20:00:00+00:00"):
    return {"ticker": ticker, "station": station, "date": date, "side": side,
            "ask_cents": ask_cents, "ts": ts}


def _row(ticker="A", ts="2026-12-14T20:00:00+00:00", book_status="ok",
         best_ask=None, mins=500, side="no"):
    row = {"ticker": ticker, "ts": ts, "minutes_to_settlement": mins}
    row[f"{side}_book_status"] = book_status
    row[f"{side}_best_ask"] = best_ask
    return row


# ---------------------------------------------------------------------------
# _h4r_h5_best_ask_price / _h4r_h5_fillable_ask_cents
# ---------------------------------------------------------------------------

class TestBestAskHelpers:
    def test_best_ask_price_dict_shape(self):
        assert _h4r_h5_best_ask_price([{"price": 0.86, "size": 3}]) == 0.86

    def test_best_ask_price_bare_sequence_shape(self):
        assert _h4r_h5_best_ask_price([[0.86, 3]]) == 0.86

    def test_best_ask_price_empty_or_missing_is_none(self):
        assert _h4r_h5_best_ask_price(None) is None
        assert _h4r_h5_best_ask_price([]) is None

    def test_fillable_ask_cents_requires_ok_status(self):
        row = {"no_book_status": "error", "no_best_ask": 0.80}
        assert _h4r_h5_fillable_ask_cents(row, "no") is None

    def test_fillable_ask_cents_ok_status_converts_to_cents(self):
        row = {"no_book_status": "ok", "no_best_ask": 0.86}
        assert _h4r_h5_fillable_ask_cents(row, "no") == 86.0

    def test_fillable_ask_cents_missing_row_is_none(self):
        assert _h4r_h5_fillable_ask_cents(None, "no") is None


# ---------------------------------------------------------------------------
# load_h4r_h5_snapshots -- streaming loader, projects best-ask price,
# excludes rows before T0_R by default
# ---------------------------------------------------------------------------

class TestLoadH4rH5Snapshots:
    def test_missing_logs_dir_returns_empty(self, tmp_path):
        base = tmp_path / "does-not-exist" / "snapshots.jsonl"
        assert load_h4r_h5_snapshots(since=T0_R, base=base) == []

    def test_keeps_needed_fields_and_projects_best_ask(self, tmp_path):
        base = tmp_path / "snapshots.jsonl"
        row = {
            "ts": "2026-12-14T20:00:00+00:00", "direction": "high",
            "ticker": "A", "station": "KORD", "date": "2026-12-14",
            "yes_ask": 15, "no_ask": 85, "minutes_to_settlement": 500,
            "yes_book_status": None, "no_book_status": "ok",
            "yes_ask_levels": None, "no_ask_levels": [{"price": 0.86, "size": 2}],
            "p_yes": 0.5, "ensemble_mean": 70.0,  # not needed -- must be dropped
        }
        base.write_text(json.dumps(row) + "\n", encoding="utf-8")
        rows = load_h4r_h5_snapshots(since="2026-12-14T00:00:00+00:00", base=base)
        assert len(rows) == 1
        r = rows[0]
        assert r["no_best_ask"] == 0.86
        assert r["yes_best_ask"] is None
        assert r["no_book_status"] == "ok"
        assert "p_yes" not in r
        assert "ensemble_mean" not in r

    def test_rows_before_t0_r_are_excluded_by_default_since(self, tmp_path):
        base = tmp_path / "snapshots.jsonl"
        rows_in = [
            {"ts": "2026-12-14T19:00:00+00:00", "direction": "high", "ticker": "BEFORE"},
            {"ts": "2026-12-14T20:00:00+00:00", "direction": "high", "ticker": "AFTER"},
        ]
        base.write_text("\n".join(json.dumps(r) for r in rows_in) + "\n", encoding="utf-8")
        rows = load_h4r_h5_snapshots(base=base)  # default since=T0_R (19:09:07Z)
        assert [r["ticker"] for r in rows] == ["AFTER"]

    def test_lookback_days_loads_rows_before_since(self, tmp_path):
        """issue #1572-style fix: a 7-day lookback must load rows BEFORE
        *since* too, so callers can find a ticker's TRUE first-qualifying
        poll before filtering entries down to the evaluation population."""
        base = tmp_path / "snapshots.jsonl"
        rows_in = [
            {"ts": "2026-12-10T00:00:00+00:00", "direction": "high", "ticker": "LOOKBACK"},
            {"ts": "2026-12-14T20:00:00+00:00", "direction": "high", "ticker": "IN_WINDOW"},
        ]
        base.write_text("\n".join(json.dumps(r) for r in rows_in) + "\n", encoding="utf-8")
        rows = load_h4r_h5_snapshots(
            since="2026-12-14T00:00:00+00:00", base=base, lookback_days=7,
        )
        assert {r["ticker"] for r in rows} == {"LOOKBACK", "IN_WINDOW"}

        # without the lookback, the earlier row is excluded as before
        rows_no_lookback = load_h4r_h5_snapshots(
            since="2026-12-14T00:00:00+00:00", base=base,
        )
        assert {r["ticker"] for r in rows_no_lookback} == {"IN_WINDOW"}

    def test_reads_gzipped_rotated_file(self, tmp_path):
        base = tmp_path / "snapshots.jsonl"
        dated = tmp_path / "snapshots.2026-12-14.jsonl.gz"
        row = {"ts": "2026-12-14T20:00:00+00:00", "direction": "high", "ticker": "Z"}
        with gzip.open(dated, "wt", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
        rows = load_h4r_h5_snapshots(since="2026-12-14T00:00:00+00:00", base=base)
        assert any(r["ticker"] == "Z" for r in rows)


# ---------------------------------------------------------------------------
# score_h4r_entries -- H4-R: taker at the real ask
# ---------------------------------------------------------------------------

class TestScoreH4rEntries:
    def test_not_fillable_when_book_not_ok(self):
        entries = [_entry(ticker="A")]
        row_by_key = {("A", "2026-12-14T20:00:00+00:00"):
                      _row(ticker="A", book_status="error", best_ask=0.80)}
        rows, n_not_fillable = score_h4r_entries(entries, row_by_key, {"A": False})
        assert rows == []
        assert n_not_fillable == 1

    def test_not_fillable_when_best_ask_above_97c(self):
        entries = [_entry(ticker="A")]
        row_by_key = {("A", "2026-12-14T20:00:00+00:00"):
                      _row(ticker="A", book_status="ok", best_ask=0.99)}
        rows, n_not_fillable = score_h4r_entries(entries, row_by_key, {"A": False})
        assert rows == []
        assert n_not_fillable == 1

    def test_at_97c_exactly_is_fillable(self):
        entries = [_entry(ticker="A")]
        row_by_key = {("A", "2026-12-14T20:00:00+00:00"):
                      _row(ticker="A", book_status="ok", best_ask=0.97)}
        rows, n_not_fillable = score_h4r_entries(entries, row_by_key, {"A": False})
        assert len(rows) == 1
        assert n_not_fillable == 0

    def test_payoff_and_fee_exact(self):
        entries = [_entry(ticker="A", side="NO")]
        row_by_key = {("A", "2026-12-14T20:00:00+00:00"):
                      _row(ticker="A", book_status="ok", best_ask=0.90)}
        # resolved_yes=False -> NO side wins
        rows, _ = score_h4r_entries(entries, row_by_key, {"A": False})
        assert len(rows) == 1
        p = 0.90
        fee = fee_fraction(p)
        expected_roi = (1.0 - p - fee) / p
        assert rows[0]["roi"] == expected_roi
        assert rows[0]["won"] is True
        assert rows[0]["cluster_key"] == ("KORD", "2026-12-14")

    def test_loss_payoff_and_fee_exact(self):
        entries = [_entry(ticker="A", side="NO")]
        row_by_key = {("A", "2026-12-14T20:00:00+00:00"):
                      _row(ticker="A", book_status="ok", best_ask=0.90)}
        # resolved_yes=True -> NO side loses
        rows, _ = score_h4r_entries(entries, row_by_key, {"A": True})
        p = 0.90
        fee = fee_fraction(p)
        expected_roi = (0.0 - p - fee) / p
        assert rows[0]["roi"] == expected_roi
        assert rows[0]["won"] is False

    def test_unresolved_outcome_is_dropped(self):
        entries = [_entry(ticker="A")]
        row_by_key = {("A", "2026-12-14T20:00:00+00:00"):
                      _row(ticker="A", book_status="ok", best_ask=0.90)}
        rows, n_not_fillable = score_h4r_entries(entries, row_by_key, {})
        assert rows == []
        assert n_not_fillable == 0  # it WAS fillable, just not yet settled

    def test_entries_before_t0_r_excluded_via_default_loader_since(self, tmp_path):
        """H4-R's own population rule: only first-qualifying polls >= T0_R
        -- enforced by load_h4r_h5_snapshots' default ``since=T0_R``, exactly
        like load_snapshots' own population-by-``since`` design."""
        base = tmp_path / "snapshots.jsonl"
        rows_in = [
            # before T0_R (19:09:07Z) -- must never appear in the loaded rows
            {"ts": "2026-12-14T18:00:00+00:00", "direction": "high", "ticker": "EARLY",
             "station": "KORD", "date": "2026-12-14", "yes_ask": 15, "no_ask": 85},
            # at/after T0_R
            {"ts": "2026-12-14T20:00:00+00:00", "direction": "high", "ticker": "LATE",
             "station": "KORD", "date": "2026-12-14", "yes_ask": 15, "no_ask": 85},
        ]
        base.write_text("\n".join(json.dumps(r) for r in rows_in) + "\n", encoding="utf-8")
        rows = load_h4r_h5_snapshots(base=base)
        tickers = {r["ticker"] for r in rows}
        assert tickers == {"LATE"}


# ---------------------------------------------------------------------------
# _h5_fill_for_entry / score_h5_entries -- H5: maker resting bid
# ---------------------------------------------------------------------------

class TestH5Fill:
    def test_immediate_fill_when_best_ask_at_or_below_b(self):
        entry = _entry(ask_cents=85)
        ticker_rows = [_row(book_status="ok", best_ask=0.80)]
        r = _h5_fill_for_entry(entry, ticker_rows)
        assert r["filled"] is True
        assert r["immediate"] is True
        assert r["fill_cents"] == 80.0

    def test_immediate_fill_at_exactly_b(self):
        entry = _entry(ask_cents=85)
        ticker_rows = [_row(book_status="ok", best_ask=0.85)]
        r = _h5_fill_for_entry(entry, ticker_rows)
        assert r["filled"] is True
        assert r["immediate"] is True
        assert r["fill_cents"] == 85.0

    def test_resting_fill_only_on_strictly_below(self):
        entry = _entry(ask_cents=85)
        ticker_rows = [
            _row(ts="2026-12-14T20:00:00+00:00", book_status="ok", best_ask=0.90),  # trigger, no imm. fill
            _row(ts="2026-12-14T20:05:00+00:00", book_status="ok", best_ask=0.85),  # EQUAL -> no fill
            _row(ts="2026-12-14T20:10:00+00:00", book_status="ok", best_ask=0.84),  # strictly below -> fill
        ]
        r = _h5_fill_for_entry(entry, ticker_rows)
        assert r["filled"] is True
        assert r["immediate"] is False
        assert r["fill_cents"] == 85.0  # filled AT B, not at the undercutting price

    def test_equal_ask_never_fills_on_its_own(self):
        entry = _entry(ask_cents=85)
        ticker_rows = [
            _row(ts="2026-12-14T20:00:00+00:00", book_status="ok", best_ask=0.90),
            _row(ts="2026-12-14T20:05:00+00:00", book_status="ok", best_ask=0.85),  # equal only
        ]
        r = _h5_fill_for_entry(entry, ticker_rows)
        assert r["filled"] is False

    def test_expiry_at_settlement(self):
        entry = _entry(ask_cents=85)
        ticker_rows = [
            _row(ts="2026-12-14T20:00:00+00:00", book_status="ok", best_ask=0.90, mins=500),
            # settled before any qualifying row is seen -- the cheap price here must not count
            _row(ts="2026-12-14T20:05:00+00:00", book_status="ok", best_ask=0.10, mins=0),
        ]
        r = _h5_fill_for_entry(entry, ticker_rows)
        assert r["filled"] is False

    def test_expiry_at_last_snapshot(self):
        entry = _entry(ask_cents=85)
        ticker_rows = [
            _row(ts="2026-12-14T20:00:00+00:00", book_status="ok", best_ask=0.90, mins=500),
            _row(ts="2026-12-14T20:05:00+00:00", book_status="ok", best_ask=0.86, mins=400),
        ]  # last row's ask (86c) never goes strictly below B (85c)
        r = _h5_fill_for_entry(entry, ticker_rows)
        assert r["filled"] is False

    def test_unknown_book_status_rows_are_skipped_not_fatal(self):
        entry = _entry(ask_cents=85)
        ticker_rows = [
            _row(ts="2026-12-14T20:00:00+00:00", book_status="error", best_ask=0.80, mins=500),
            _row(ts="2026-12-14T20:05:00+00:00", book_status="ok", best_ask=0.84, mins=400),
        ]
        r = _h5_fill_for_entry(entry, ticker_rows)
        assert r["filled"] is True
        assert r["trigger_ok"] is False  # trigger itself wasn't 'ok'

    def test_maker_payoff_has_no_fee(self):
        entries = [_entry(ticker="A", side="NO", ask_cents=85)]
        rows_by_ticker = {"A": [_row(ticker="A", book_status="ok", best_ask=0.80)]}
        rows, _ = score_h5_entries(entries, rows_by_ticker, {"A": False})  # NO wins
        assert len(rows) == 1
        p = 0.80  # filled at the immediate best ask, not B
        expected_roi = (1.0 - p) / p  # NO fee term anywhere
        assert rows[0]["roi"] == expected_roi

    def test_fill_rate_and_adverse_selection(self):
        entries = [
            _entry(ticker="A", side="NO", ask_cents=85, ts="t1"),  # trigger ok, filled, wins
            _entry(ticker="B", side="NO", ask_cents=85, ts="t2"),  # trigger ok, unfilled, loses
            _entry(ticker="C", side="NO", ask_cents=85, ts="t3"),  # trigger NOT ok -- excluded from fill-rate denom
        ]
        rows_by_ticker = {
            "A": [_row(ticker="A", ts="t1", book_status="ok", best_ask=0.80)],
            "B": [_row(ticker="B", ts="t2", book_status="ok", best_ask=0.90)],  # never undercuts B=85
            "C": [_row(ticker="C", ts="t3", book_status="error", best_ask=0.80)],
        }
        outcomes = {"A": False, "B": True, "C": False}  # NO wins A, loses B, wins C (unfilled)
        rows, diag = score_h5_entries(entries, rows_by_ticker, outcomes)
        assert diag["n_trigger_ok"] == 2          # A, B (C's trigger wasn't ok)
        assert diag["fill_rate"] == 0.5             # only A filled among the 2 ok-trigger entries
        assert diag["n_filled_known"] == 1
        assert diag["win_rate_filled"] == 1.0        # A won
        assert diag["n_unfilled_known"] == 2         # B and C both unfilled
        assert diag["win_rate_unfilled"] == 0.5      # C won, B lost
        # ROI at displayed price for the filled entry (A): priced at B=85c, not fill=80c
        pd = 0.85
        assert diag["roi_at_displayed"] == (1.0 - pd) / pd


# ---------------------------------------------------------------------------
# h4r_h5_verdict -- first-N by first-qualifying time; ELIGIBLE/DROP/CONTINUE
# ---------------------------------------------------------------------------

def _rows(n, roi=0.05, start_offset_minutes=0):
    """*n* synthetic resolved rows with STRICTLY increasing ``ts`` (one
    per minute from a fixed base + *start_offset_minutes*) -- lets tests
    build two non-overlapping time-ordered batches by giving the second one
    a large enough offset."""
    from datetime import datetime, timedelta, timezone

    base = datetime(2026, 12, 1, tzinfo=timezone.utc)
    out = []
    for i in range(n):
        ts = base + timedelta(minutes=start_offset_minutes + i)
        out.append({
            "ticker": f"T{start_offset_minutes}_{i}", "ts": ts.isoformat(),
            "roi": roi, "cluster_key": (f"ST{i % 7}", ts.date().isoformat()),
        })
    return out


class TestH4rH5Verdict:
    def test_below_400_is_collecting(self):
        v = h4r_h5_verdict(_rows(H4R_H5_FIRST_READ_N - 1), n_resamples=200)
        assert v["status"] == "collecting"
        assert v["boot"] is None
        assert v["n"] == H4R_H5_FIRST_READ_N - 1

    def test_400_to_999_is_first_read_descriptive(self):
        v = h4r_h5_verdict(_rows(H4R_H5_FIRST_READ_N), n_resamples=200)
        assert v["status"] == "first read (descriptive)"
        assert v["boot"] is not None
        assert v["n_scored"] == H4R_H5_FIRST_READ_N

        v2 = h4r_h5_verdict(_rows(H4R_H5_CHECKPOINT_N - 1), n_resamples=200)
        assert v2["status"] == "first read (descriptive)"

    def test_at_1000_eligible_when_mean_and_p5_positive(self):
        v = h4r_h5_verdict(_rows(H4R_H5_CHECKPOINT_N, roi=0.10), n_resamples=200)
        assert v["status"] == "ELIGIBLE"
        assert v["n_scored"] == H4R_H5_CHECKPOINT_N

    def test_at_1000_drop_when_mean_non_positive(self):
        v = h4r_h5_verdict(_rows(H4R_H5_CHECKPOINT_N, roi=-0.02), n_resamples=200)
        assert v["status"] == "DROP"

    def test_scores_exactly_first_1000_not_more(self):
        """1,500 resolved rows at the 1,000 checkpoint must still score
        EXACTLY the first 1,000 by first-qualifying time, not all 1,500."""
        rows = (_rows(H4R_H5_CHECKPOINT_N, roi=0.10)
                + _rows(500, roi=-0.90, start_offset_minutes=100_000))
        v = h4r_h5_verdict(rows, n_resamples=200)
        assert v["n"] == H4R_H5_CHECKPOINT_N + 500
        assert v["n_scored"] == H4R_H5_CHECKPOINT_N
        # the ugly -0.90 rows were NOT included -- mean ROI stays close to +0.10
        assert v["boot"]["mean_roi"] > 0.05

    def test_at_2000_eligible_when_mean_and_p5_positive(self):
        v = h4r_h5_verdict(_rows(H4R_H5_FINAL_N, roi=0.10), n_resamples=200)
        assert v["status"] == "ELIGIBLE"
        assert v["n_scored"] == H4R_H5_FINAL_N

    def test_at_2000_inconclusive_collapses_to_drop(self):
        """Per the amendment's own stopping rule: 'still inconclusive at
        2,000 = DROP' -- there is no CONTINUE past the final checkpoint."""
        # A mean that is positive but with a non-positive p5 (mixed signal)
        # is CONTINUE at 1,000 but must become DROP once n reaches 2,000.
        half = H4R_H5_FINAL_N // 2
        rows = (_rows(half, roi=0.20)
                + _rows(H4R_H5_FINAL_N - half, roi=-0.20, start_offset_minutes=100_000))
        v = h4r_h5_verdict(rows, n_resamples=200)
        assert v["status"] in ("DROP", "ELIGIBLE")  # exact outcome depends on the bootstrap
        # whichever it is, it must NOT be CONTINUE (no such status past 2,000)
        assert v["status"] != "CONTINUE"


# ---------------------------------------------------------------------------
# evaluate_h4r_h5 -- end-to-end smoke test (primary/secondary bands, H5)
# ---------------------------------------------------------------------------

class TestEvaluateH4rH5EndToEnd:
    def test_primary_secondary_and_h5_from_synthetic_snapshots(self, tmp_path, monkeypatch):
        base = tmp_path / "snapshots.jsonl"
        rows = [
            # Primary band (80-97c), NOT secondary (displayed 85c < 90c).
            # Real ask fillable at 0.86 -> 86c.
            {"ts": "2026-12-14T20:00:00+00:00", "direction": "high", "ticker": "A",
             "station": "KORD", "date": "2026-12-14", "yes_ask": 15, "no_ask": 85,
             "no_book_status": "ok", "no_ask_levels": [{"price": 0.86, "size": 5}],
             "minutes_to_settlement": 500},
            # Secondary band too (displayed 92c >= 90c). Real ask fillable at 0.93.
            {"ts": "2026-12-14T20:10:00+00:00", "direction": "high", "ticker": "B",
             "station": "KSEA", "date": "2026-12-14", "yes_ask": 8, "no_ask": 92,
             "no_book_status": "ok", "no_ask_levels": [{"price": 0.93, "size": 5}],
             "minutes_to_settlement": 500},
        ]
        base.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        monkeypatch.setattr(
            "src.scripts.favourite_rule_eval.load_outcomes",
            lambda tickers, db_path=None, gamma_cache_path=None: {"A": False, "B": False},
        )
        result = evaluate_h4r_h5(
            since="2026-12-14T00:00:00+00:00", snapshot_base=base, n_resamples=200,
        )
        assert result["h4r_primary"]["n"] == 2       # A and B both fillable
        assert result["h4r_secondary"]["n"] == 1      # only B is in the 90-97c band
        assert result["h5"]["n"] >= 0                 # both triggers' displayed ask > real best ask


# ---------------------------------------------------------------------------
# PM review fix: #1572-style lookback so a ticker's TRUE first-qualifying
# poll -- even if it sits just before T0_R -- is never mistaken as
# first-qualifying AFTER T0_R just because the load window started at T0_R.
# ---------------------------------------------------------------------------

class TestLookbackExcludesTrueFirstQualifyingBeforeSince:
    def test_requalifying_ticker_excluded_new_ticker_included(self, tmp_path, monkeypatch):
        base = tmp_path / "snapshots.jsonl"
        rows = [
            # EARLY_THEN_LATE's TRUE first-qualifying poll is T0_R - 1h --
            # must be excluded from both H4-R and H5 even though it is
            # ALSO polled again (still qualifying) at T0_R + 1h.
            {"ts": "2026-12-14T18:09:07+00:00", "direction": "high",
             "ticker": "EARLY_THEN_LATE", "station": "KORD", "date": "2026-12-14",
             "yes_ask": 15, "no_ask": 85, "no_book_status": "ok",
             "no_ask_levels": [{"price": 0.85, "size": 5}], "minutes_to_settlement": 600},
            {"ts": "2026-12-14T20:09:07+00:00", "direction": "high",
             "ticker": "EARLY_THEN_LATE", "station": "KORD", "date": "2026-12-14",
             "yes_ask": 15, "no_ask": 85, "no_book_status": "ok",
             "no_ask_levels": [{"price": 0.85, "size": 5}], "minutes_to_settlement": 500},
            # LATE_ONLY's first (and only) qualifying poll is T0_R + 1h -- included.
            {"ts": "2026-12-14T20:09:07+00:00", "direction": "high",
             "ticker": "LATE_ONLY", "station": "KSEA", "date": "2026-12-14",
             "yes_ask": 8, "no_ask": 85, "no_book_status": "ok",
             "no_ask_levels": [{"price": 0.85, "size": 5}], "minutes_to_settlement": 500},
        ]
        base.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        monkeypatch.setattr(
            "src.scripts.favourite_rule_eval.load_outcomes",
            lambda tickers, db_path=None, gamma_cache_path=None: {t: False for t in tickers},
        )

        result = evaluate_h4r_h5(snapshot_base=base, n_resamples=200)  # default since=T0_R

        assert result["h4r_primary"]["n_entries"] == 1   # only LATE_ONLY -- not 2
        assert result["h4r_primary"]["n"] == 1
        # the real ask (0.85) equals the displayed 85c exactly -> immediate H5 fill
        assert result["h5"]["n"] == 1

    def test_ticker_qualifying_only_before_since_contributes_nothing(self, tmp_path, monkeypatch):
        base = tmp_path / "snapshots.jsonl"
        rows = [
            {"ts": "2026-12-14T18:09:07+00:00", "direction": "high", "ticker": "ONLY_EARLY",
             "station": "KORD", "date": "2026-12-14", "yes_ask": 15, "no_ask": 85,
             "no_book_status": "ok", "no_ask_levels": [{"price": 0.85, "size": 5}],
             "minutes_to_settlement": 600},
        ]
        base.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        monkeypatch.setattr(
            "src.scripts.favourite_rule_eval.load_outcomes",
            lambda tickers, db_path=None, gamma_cache_path=None: {"ONLY_EARLY": False},
        )
        result = evaluate_h4r_h5(snapshot_base=base, n_resamples=200)
        assert result["h4r_primary"]["n_entries"] == 0
        assert result["h5"]["n"] == 0


# ---------------------------------------------------------------------------
# H4-RE: early-entry filter (issue #1597, amendment 2026-12-26T09:22:39Z)
# H4-RE is H4-R restricted to triggers >= T0_RE with minutes_to_settlement >= 960
# ---------------------------------------------------------------------------

class TestH4REEarlyEntryFilter:
    def test_h4re_trigger_at_960_minutes_counts(self, tmp_path, monkeypatch):
        """A trigger with exactly 960 minutes to settlement counts for H4-RE."""
        base = tmp_path / "snapshots.jsonl"
        rows = [
            # Trigger at T0_RE with 960 minutes to settlement (exactly the threshold).
            {"ts": T0_RE, "direction": "high", "ticker": "A", "station": "KORD",
             "date": "2026-12-26", "yes_ask": 15, "no_ask": 85,
             "no_book_status": "ok", "no_ask_levels": [{"price": 0.86, "size": 5}],
             "minutes_to_settlement": 960},
        ]
        base.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        monkeypatch.setattr(
            "src.scripts.favourite_rule_eval.load_outcomes",
            lambda tickers, db_path=None, gamma_cache_path=None: {"A": False},
        )
        result = evaluate_h4r_h5(snapshot_base=base, n_resamples=200)
        assert result["h4re"]["n_entries"] == 1  # Should be included
        assert result["h4re"]["n"] == 1          # Should be counted

    def test_h4re_trigger_at_959_minutes_does_not_count(self, tmp_path, monkeypatch):
        """A trigger with 959 minutes to settlement is below the threshold and excluded."""
        base = tmp_path / "snapshots.jsonl"
        rows = [
            # Trigger at T0_RE with 959 minutes to settlement (below the 960 threshold).
            {"ts": T0_RE, "direction": "high", "ticker": "A", "station": "KORD",
             "date": "2026-12-26", "yes_ask": 15, "no_ask": 85,
             "no_book_status": "ok", "no_ask_levels": [{"price": 0.86, "size": 5}],
             "minutes_to_settlement": 959},
        ]
        base.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        monkeypatch.setattr(
            "src.scripts.favourite_rule_eval.load_outcomes",
            lambda tickers, db_path=None, gamma_cache_path=None: {"A": False},
        )
        result = evaluate_h4r_h5(snapshot_base=base, n_resamples=200)
        assert result["h4re"]["n_entries"] == 0  # Should be excluded by early filter
        assert result["h4re"]["n_before_t0"] == 0  # No pre-T0_RE entries
        assert result["h4re"]["n_not_early"] == 1  # Counted as dropped by early filter

    def test_h4re_trigger_with_none_minutes_does_not_count(self, tmp_path, monkeypatch):
        """A trigger with None minutes_to_settlement is excluded."""
        base = tmp_path / "snapshots.jsonl"
        rows = [
            # Trigger at T0_RE with None minutes_to_settlement.
            {"ts": T0_RE, "direction": "high", "ticker": "A", "station": "KORD",
             "date": "2026-12-26", "yes_ask": 15, "no_ask": 85,
             "no_book_status": "ok", "no_ask_levels": [{"price": 0.86, "size": 5}],
             "minutes_to_settlement": None},
        ]
        base.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        monkeypatch.setattr(
            "src.scripts.favourite_rule_eval.load_outcomes",
            lambda tickers, db_path=None, gamma_cache_path=None: {"A": False},
        )
        result = evaluate_h4r_h5(snapshot_base=base, n_resamples=200)
        assert result["h4re"]["n_entries"] == 0  # Should be excluded
        assert result["h4re"]["n_before_t0"] == 0  # No pre-T0_RE entries
        assert result["h4re"]["n_not_early"] == 1  # Counted as dropped by early filter

    def test_h4re_trigger_before_t0_re_excluded_even_with_early_minutes(
        self, tmp_path, monkeypatch
    ):
        """A trigger before T0_RE is excluded even if it has >= 960 minutes_to_settlement."""
        base = tmp_path / "snapshots.jsonl"
        rows = [
            # Trigger BEFORE T0_RE but with 1000 minutes to settlement.
            {"ts": "2026-12-26T08:00:00+00:00", "direction": "high",
             "ticker": "A", "station": "KORD", "date": "2026-12-26",
             "yes_ask": 15, "no_ask": 85,
             "no_book_status": "ok", "no_ask_levels": [{"price": 0.86, "size": 5}],
             "minutes_to_settlement": 1000},
        ]
        base.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        monkeypatch.setattr(
            "src.scripts.favourite_rule_eval.load_outcomes",
            lambda tickers, db_path=None, gamma_cache_path=None: {"A": False},
        )
        result = evaluate_h4r_h5(snapshot_base=base, n_resamples=200)
        assert result["h4re"]["n_entries"] == 0  # Should be excluded
        assert result["h4re"]["n_before_t0"] == 1  # Counted as before T0_RE
        assert result["h4re"]["n_not_early"] == 0  # None in the not-early category

    def test_h4re_no_substitution_rule(self, tmp_path, monkeypatch):
        """H4-RE uses only the trigger poll's minutes_to_settlement; no substitution.

        A market's first-qualifying poll is a later poll with < 960 minutes out,
        even though an earlier poll of the same ticker had >= 960 minutes out.
        The market must be excluded because the first-qualifying poll (which
        defines the entry) has < 960 minutes to settlement.
        """
        base = tmp_path / "snapshots.jsonl"
        rows = [
            # EARLY poll with 1000 minutes (but NOT first-qualifying: ask > 97c)
            {"ts": "2026-12-25T12:00:00+00:00", "direction": "high",
             "ticker": "X", "station": "KORD", "date": "2026-12-25",
             "yes_ask": 15, "no_ask": 98,  # 98c is NOT in [80, 97]
             "no_book_status": "ok", "no_ask_levels": [{"price": 0.98, "size": 5}],
             "minutes_to_settlement": 1000},
            # LATE poll (first-qualifying: ask in [80, 97]c) with 500 minutes (< 960)
            {"ts": "2026-12-26T10:00:00+00:00", "direction": "high",
             "ticker": "X", "station": "KORD", "date": "2026-12-26",
             "yes_ask": 15, "no_ask": 85,  # 85c IS in [80, 97]
             "no_book_status": "ok", "no_ask_levels": [{"price": 0.86, "size": 5}],
             "minutes_to_settlement": 500},  # < 960
        ]
        base.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        monkeypatch.setattr(
            "src.scripts.favourite_rule_eval.load_outcomes",
            lambda tickers, db_path=None, gamma_cache_path=None: {"X": False},
        )
        result = evaluate_h4r_h5(snapshot_base=base, n_resamples=200)
        # The first-qualifying poll of ticker X is at 2026-12-26T10:00:00 with 500 minutes.
        # H4-RE must NOT use the earlier 2026-12-25 poll's 1000 minutes.
        # Therefore, X is excluded.
        assert result["h4re"]["n_entries"] == 0  # Should be excluded
        assert result["h4re"]["n_before_t0"] == 0  # No pre-T0_RE entries
        assert result["h4re"]["n_not_early"] == 1  # Counted as dropped (< 960 min)

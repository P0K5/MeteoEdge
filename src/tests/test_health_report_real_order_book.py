"""Tests for the "Real order book (H4 zone)" section (issue #1581).

No real ``logs/`` directory or DB is touched: ``_load_h4_book_snapshots``
reads from a per-test ``tmp_path`` file (its own ``base=`` parameter), and
higher-level section tests patch the loader / outcome resolver directly.
"""
from __future__ import annotations

from datetime import datetime, timezone

from src.scripts import daily_health_report as dhr


def _snap(ticker, station="KORD", date="2026-12-13", ts="2026-12-13T10:00:00+00:00",
          yes_ask=None, no_ask=None, is_next_day=0, bracket_low=80.0, bracket_high=82.0,
          yes_book_status=None, no_book_status=None,
          yes_ask_levels=None, no_ask_levels=None,
          yes_bid_levels=None, no_bid_levels=None):
    return {
        "ticker": ticker, "station": station, "date": date, "ts": ts,
        "yes_ask": yes_ask, "no_ask": no_ask, "is_next_day": is_next_day,
        "bracket_low": bracket_low, "bracket_high": bracket_high,
        "yes_book_status": yes_book_status, "no_book_status": no_book_status,
        "yes_ask_levels": yes_ask_levels, "no_ask_levels": no_ask_levels,
        "yes_bid_levels": yes_bid_levels, "no_bid_levels": no_bid_levels,
    }


def _levels(price, size=10.0):
    return [{"price": price, "size": size}]


# ---------------------------------------------------------------------------
# _level_price / _best_ask_price -- defensive level-shape handling
# ---------------------------------------------------------------------------

class TestLevelPriceShapes:
    def test_dict_shape(self):
        assert dhr._level_price({"price": 0.85, "size": 3}) == 0.85

    def test_bare_sequence_shape_handled_defensively(self):
        assert dhr._level_price([0.85, 3]) == 0.85

    def test_missing_or_unparseable_is_none(self):
        assert dhr._level_price(None) is None
        assert dhr._level_price({"price": "nope"}) is None
        assert dhr._level_price([]) is None

    def test_best_ask_price_is_first_level_ascending(self):
        assert dhr._best_ask_price([{"price": 0.90, "size": 1}, {"price": 0.95, "size": 1}]) == 0.90

    def test_best_ask_price_none_when_empty_or_missing(self):
        assert dhr._best_ask_price(None) is None
        assert dhr._best_ask_price([]) is None


# ---------------------------------------------------------------------------
# _h4_zone_capture_health -- A.1
# ---------------------------------------------------------------------------

class TestCaptureHealth:
    def test_counts_per_side_and_healthy_ratio(self):
        rows = [
            _snap("A", yes_ask=80, no_ask=20, yes_book_status="ok", no_book_status="ok"),
            _snap("B", yes_ask=85, no_ask=15, yes_book_status="ok", no_book_status="empty"),
            _snap("C", yes_ask=90, no_ask=10, yes_book_status="ok", no_book_status="ok"),
            _snap("D", yes_ask=95, no_ask=5, yes_book_status="ok", no_book_status="ok"),
        ]
        health = dhr._h4_zone_capture_health(rows)
        assert health["n_in_zone"] == 4
        assert health["counts"]["yes"]["ok"] == 4
        assert health["counts"]["no"]["ok"] == 3
        assert health["counts"]["no"]["empty"] == 1
        # 7 ok / 8 observations = 87.5% >= 80% -> no WARN
        assert health["warn"] is False
        assert health["ok_ratio"] == 7 / 8

    def test_out_of_zone_rows_are_not_counted(self):
        rows = [_snap("A", yes_ask=50, no_ask=50, yes_book_status="ok", no_book_status="ok")]
        health = dhr._h4_zone_capture_health(rows)
        assert health["n_in_zone"] == 0
        assert health["warn"] is False

    def test_low_ok_ratio_warns(self):
        rows = [
            _snap(f"T{i}", yes_ask=80, no_ask=20, yes_book_status="error", no_book_status="error")
            for i in range(10)
        ]
        health = dhr._h4_zone_capture_health(rows)
        assert health["ok_ratio"] == 0.0
        assert health["warn"] is True
        assert health["any_status_at_all"] is True

    def test_zero_book_status_rows_at_all_warns_even_if_ratio_would_be_undefined(self):
        """The silent-capture-outage case: every in-zone row's book_status
        is simply missing (never attempted) -- must WARN even though there
        is no 'ok'/'empty'/'error' to compute a ratio from."""
        rows = [_snap("A", yes_ask=80, no_ask=20)]  # no book_status set at all
        health = dhr._h4_zone_capture_health(rows)
        assert health["counts"]["yes"]["missing"] == 1
        assert health["counts"]["no"]["missing"] == 1
        assert health["any_status_at_all"] is False
        assert health["warn"] is True

    def test_no_in_zone_rows_at_all_does_not_warn(self):
        health = dhr._h4_zone_capture_health([])
        assert health["n_in_zone"] == 0
        assert health["warn"] is False


# ---------------------------------------------------------------------------
# _h4_zone_spread_stats -- A.2
# ---------------------------------------------------------------------------

class TestSpreadStats:
    def test_spread_computed_only_for_ok_status_in_zone_sides(self):
        rows = [
            # yes side in-zone, ok, displayed 80c, real ask 0.82 -> spread +2c
            _snap("A", yes_ask=80, no_ask=20, yes_book_status="ok",
                  yes_ask_levels=_levels(0.82)),
            # no side out of zone (20c) -- never counted even though yes_book_status ok
            # error status -- excluded
            _snap("B", yes_ask=85, no_ask=15, yes_book_status="error",
                  yes_ask_levels=_levels(0.99)),
        ]
        stats = dhr._h4_zone_spread_stats(rows)
        assert stats["n"] == 1
        band = stats["by_band"]["75-84"]
        assert band["n"] == 1
        assert band["median"] == 2.0
        assert band["mean"] == 2.0
        assert band["p75"] == 2.0

    def test_fillable_share_best_ask_le_displayed(self):
        rows = [
            # real ask 0.79 <= displayed 80c -> fillable
            _snap("A", yes_ask=80, no_ask=20, yes_book_status="ok", yes_ask_levels=_levels(0.79)),
            # real ask 0.83 > displayed 80c -> not fillable
            _snap("B", yes_ask=80, no_ask=20, yes_book_status="ok", yes_ask_levels=_levels(0.83)),
        ]
        stats = dhr._h4_zone_spread_stats(rows)
        assert stats["n"] == 2
        assert stats["fillable_share"] == 0.5

    def test_bands_split_correctly(self):
        rows = [
            _snap("A", yes_ask=76, no_ask=24, yes_book_status="ok", yes_ask_levels=_levels(0.76)),
            _snap("B", yes_ask=87, no_ask=13, yes_book_status="ok", yes_ask_levels=_levels(0.87)),
            _snap("C", yes_ask=93, no_ask=7, yes_book_status="ok", yes_ask_levels=_levels(0.93)),
            _snap("D", yes_ask=99, no_ask=1, yes_book_status="ok", yes_ask_levels=_levels(0.99)),
        ]
        stats = dhr._h4_zone_spread_stats(rows)
        assert stats["by_band"]["75-84"]["n"] == 1
        assert stats["by_band"]["85-89"]["n"] == 1
        assert stats["by_band"]["90-97"]["n"] == 1
        assert stats["by_band"]["98-99"]["n"] == 1

    def test_empty_input_reports_zero_everywhere(self):
        stats = dhr._h4_zone_spread_stats([])
        assert stats["n"] == 0
        assert stats["fillable_share"] is None
        assert all(v is None for v in stats["by_band"].values())


# ---------------------------------------------------------------------------
# _h4_real_ask_comparison -- A.3
# ---------------------------------------------------------------------------

class TestRealAskComparison:
    def test_no_entries_returns_none(self):
        rows = [_snap("A", yes_ask=50, no_ask=50)]  # out of Rule A's [80,97] band
        assert dhr._h4_real_ask_comparison(rows) is None

    def test_real_ask_roi_recomputed_on_same_subset_as_displayed(self, monkeypatch):
        rows = [
            # Rule A qualifies on NO at 85c; book ok, real ask worse (0.90 vs displayed 0.85)
            _snap("A", yes_ask=15, no_ask=85, no_book_status="ok",
                  no_ask_levels=_levels(0.90)),
            # Rule A qualifies on NO at 85c; book empty -- not fillable, excluded from ROI
            _snap("B", yes_ask=15, no_ask=85, no_book_status="empty"),
        ]
        monkeypatch.setattr(dhr, "_h4_load_outcomes",
                            lambda tickers: {"A": False, "B": False})
        result = dhr._h4_real_ask_comparison(rows, n_resamples=200)
        assert result["n_entries"] == 2
        assert result["n_known_status"] == 2       # A (ok) + B (empty)
        assert result["n_not_fillable"] == 1        # B (empty book)
        assert result["n_covered"] == 1             # only A has a usable real ask
        assert result["displayed"]["n"] == 1
        assert result["real_ask"]["n"] == 1
        # Real ask (90c) costs more than displayed (85c) for the same NO win,
        # so real-ask ROI must be strictly worse (lower) than displayed ROI.
        assert result["real_ask"]["mean_roi"] < result["displayed"]["mean_roi"]

    def test_ask_above_entry_hi_cents_counts_as_not_fillable(self, monkeypatch):
        rows = [_snap("A", yes_ask=15, no_ask=85, no_book_status="ok",
                      no_ask_levels=_levels(0.99))]  # 99c > ENTRY_HI_CENTS (97)
        monkeypatch.setattr(dhr, "_h4_load_outcomes", lambda tickers: {"A": False})
        result = dhr._h4_real_ask_comparison(rows, n_resamples=200)
        assert result["n_not_fillable"] == 1
        assert result["n_known_status"] == 1
        # still "covered" -- it has a real price, just not a fillable one
        assert result["n_covered"] == 1

    def test_unknown_status_entries_excluded_entirely(self, monkeypatch):
        rows = [_snap("A", yes_ask=15, no_ask=85)]  # no_book_status is None ("missing")
        monkeypatch.setattr(dhr, "_h4_load_outcomes", lambda tickers: {"A": False})
        result = dhr._h4_real_ask_comparison(rows, n_resamples=200)
        assert result["n_known_status"] == 0
        assert result["n_covered"] == 0
        assert result["real_ask"]["n"] == 0


# ---------------------------------------------------------------------------
# _load_h4_book_snapshots -- streaming, date-pruned reader (keeps book fields
# favourite_rule_eval.load_snapshots drops)
# ---------------------------------------------------------------------------

class TestLoadH4BookSnapshots:
    def test_missing_logs_dir_returns_empty(self, tmp_path):
        base = tmp_path / "does-not-exist" / "snapshots.jsonl"
        assert dhr._load_h4_book_snapshots(since="2026-12-01T00:00:00+00:00", base=base) == []

    def test_reads_rows_and_keeps_book_fields(self, tmp_path):
        import json
        base = tmp_path / "snapshots.jsonl"
        row = {
            "ts": "2026-12-13T10:00:00+00:00", "direction": "high",
            "ticker": "A", "station": "KORD", "date": "2026-12-13",
            "yes_ask": 80, "no_ask": 20, "is_next_day": 0,
            "bracket_low": 80.0, "bracket_high": 82.0,
            "yes_book_status": "ok", "no_book_status": "empty",
            "yes_ask_levels": [{"price": 0.81, "size": 1}],
            "no_ask_levels": None, "yes_bid_levels": None, "no_bid_levels": None,
            "p_yes": 0.5,  # a field the H4 loader does NOT need -- must be dropped
        }
        base.write_text(json.dumps(row) + "\n", encoding="utf-8")
        rows = dhr._load_h4_book_snapshots(since="2026-12-01T00:00:00+00:00", base=base)
        assert len(rows) == 1
        assert rows[0]["yes_book_status"] == "ok"
        assert rows[0]["yes_ask_levels"] == [{"price": 0.81, "size": 1}]
        assert "p_yes" not in rows[0]

    def test_since_filter_drops_earlier_rows(self, tmp_path):
        import json
        base = tmp_path / "snapshots.jsonl"
        rows_in = [
            {"ts": "2026-12-01T00:00:00+00:00", "direction": "high", "ticker": "OLD"},
            {"ts": "2026-12-13T00:00:00+00:00", "direction": "high", "ticker": "NEW"},
        ]
        base.write_text("\n".join(json.dumps(r) for r in rows_in) + "\n", encoding="utf-8")
        rows = dhr._load_h4_book_snapshots(since="2026-12-10T00:00:00+00:00", base=base)
        assert [r["ticker"] for r in rows] == ["NEW"]


# ---------------------------------------------------------------------------
# _build_real_order_book -- full section, loader/outcomes patched
# ---------------------------------------------------------------------------

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


class TestBuildRealOrderBook:
    def test_no_snapshot_data_degrades_cleanly(self, monkeypatch):
        monkeypatch.setattr(dhr, "_load_h4_book_snapshots", lambda since, **kw: [])
        lines, flags = dhr._build_real_order_book(None, NOW)
        text = "\n".join(lines)
        assert "Real order book (H4 zone)" in text
        assert "No snapshot data available" in text
        assert flags["status"] == "OK"

    def test_placed_section_reports_capture_spread_and_real_ask(self, monkeypatch):
        rows = [
            _snap("A", ts="2026-12-14T11:00:00+00:00", yes_ask=15, no_ask=85,
                  no_book_status="ok", no_ask_levels=_levels(0.86)),
            _snap("B", ts="2026-12-14T11:05:00+00:00", yes_ask=15, no_ask=85,
                  no_book_status="empty"),
        ]
        monkeypatch.setattr(dhr, "_load_h4_book_snapshots", lambda since, **kw: rows)
        monkeypatch.setattr(dhr, "_h4_load_outcomes",
                            lambda tickers: {"A": False, "B": False})
        lines, flags = dhr._build_real_order_book(None, NOW)
        text = "\n".join(lines)
        assert "Capture health (24h): 2 rows displayed" in text
        assert "Spread (best ask vs displayed" in text
        assert "H4 at real ask: n=1" in text
        # Issue #1581 specifies 400 as the first-read threshold for THIS
        # section -- a smaller, separate number from the H4 forward test's
        # own final checkpoint (ISSUE_1545_FINAL_N = 4000).
        assert dhr.REAL_ASK_FIRST_READ_N == 400
        assert "(needs >= 400 for a read)" in text
        assert "Displayed price: mean ROI" in text
        assert "Real ask:        mean ROI" in text
        assert "Not fillable (ask >97c or empty book): 1/2 (50%)" in text
        # yes_book_status is never set on either row here (only the no side
        # qualifies/gets a status in this fixture), so the ok-ratio (1/4) is
        # genuinely below the WARN threshold -- this is the same WARN path
        # TestCaptureHealth exercises directly, just observed through the
        # full section's flags this time.
        assert flags["status"] == "WARN"

    def test_silent_capture_outage_warns_in_flags(self, monkeypatch):
        rows = [_snap("A", ts="2026-12-14T11:00:00+00:00", yes_ask=80, no_ask=20)]
        monkeypatch.setattr(dhr, "_load_h4_book_snapshots", lambda since, **kw: rows)
        lines, flags = dhr._build_real_order_book(None, NOW)
        text = "\n".join(lines)
        assert flags["status"] == "WARN"
        assert flags["details"]
        assert "[WARN]" in text

    def test_verdict_surfaces_real_order_book_warning(self):
        out = dhr._build_verdict([
            ("real_order_book", ["Real order book (H4 zone)"],
             {"status": "WARN", "details": ["H4-zone book capture: zero rows have a book status"]}),
        ])
        text = "\n".join(out)
        assert "[WARN]" in text
        assert "zero rows have a book status" in text

    def test_section_failure_degrades_to_unavailable(self, monkeypatch):
        def _boom(since, **kw):
            raise RuntimeError("boom")
        monkeypatch.setattr(dhr, "_load_h4_book_snapshots", _boom)
        lines, flags = dhr._build_real_order_book(None, NOW)
        assert any("unavailable" in ln for ln in lines)
        assert flags["status"] == "UNKNOWN"


class TestFavouriteRuleSectionGetsDisplayedPriceNote:
    def test_build_report_appends_note_after_h4_section(self):
        from unittest.mock import MagicMock
        db = MagicMock()
        db._conn.execute.side_effect = RuntimeError("no db needed for this check")
        result = dhr.build_report(db)
        assert "H4 Favourite Rule Forward Test" in result
        assert "(priced at displayed/mid price -- see Real order book section)" in result
        h4_idx = result.index("H4 Favourite Rule Forward Test")
        note_idx = result.index("(priced at displayed/mid price")
        pilot_idx = result.index("Favourite pilot (H4)")
        assert h4_idx < note_idx < pilot_idx

    def test_real_order_book_placed_before_h4_section(self):
        from unittest.mock import MagicMock
        db = MagicMock()
        db._conn.execute.side_effect = RuntimeError("no db needed for this check")
        result = dhr.build_report(db)
        assert result.index("Real order book (H4 zone)") < result.index(
            "H4 Favourite Rule Forward Test")

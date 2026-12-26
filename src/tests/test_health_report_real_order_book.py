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
# _fmt_h4r_h5_verdict -- A.3 (issue #1584, replaces the old
# ``_h4_real_ask_comparison``/"H4 at real ask" sub-block tested above #1582)
# ---------------------------------------------------------------------------

class TestFmtH4rH5Verdict:
    def test_no_resolved_trades_yet(self):
        lines = dhr._fmt_h4r_h5_verdict(
            "H4-R 80-97c (primary)",
            {"n": 5, "status": "collecting", "n_scored": 0, "boot": None},
        )
        text = "\n".join(lines)
        assert "n resolved: 5" in text
        assert "status: collecting" in text
        assert "no resolved trades yet" in text

    def test_renders_boot_stats_when_present(self):
        lines = dhr._fmt_h4r_h5_verdict(
            "H5",
            {"n": 1200, "status": "ELIGIBLE", "n_scored": 1000, "boot": {
                "n": 1000, "mean_roi": 0.02, "ci_lo": 0.005, "ci_hi": 0.035, "p5": 0.008,
            }},
        )
        text = "\n".join(lines)
        assert "n resolved: 1200" in text
        assert "status: ELIGIBLE" in text
        assert "mean ROI +2.00%" in text
        assert "p5 +0.80%" in text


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

    def test_placed_section_reports_capture_spread_and_h4r_h5(self, monkeypatch):
        rows = [
            _snap("A", ts="2026-12-14T11:00:00+00:00", yes_ask=15, no_ask=85,
                  no_book_status="ok", no_ask_levels=_levels(0.86)),
            _snap("B", ts="2026-12-14T11:05:00+00:00", yes_ask=15, no_ask=85,
                  no_book_status="empty"),
        ]
        monkeypatch.setattr(dhr, "_load_h4_book_snapshots", lambda since, **kw: rows)
        monkeypatch.setattr(dhr, "_evaluate_h4r_h5", lambda n_resamples=2000: {
            "since": dhr.T0_R, "until": None,
            "h4r_primary": {"n": 5, "status": "collecting", "n_scored": 0, "boot": None,
                             "n_not_fillable": 1, "n_entries": 6},
            "h4r_secondary": {"n": 2, "status": "collecting", "n_scored": 0, "boot": None,
                               "n_not_fillable": 0, "n_entries": 2},
            "h5": {"n": 3, "status": "collecting", "n_scored": 0, "boot": None,
                   "fill_rate": 0.5, "n_trigger_ok": 4, "win_rate_filled": 0.6,
                   "n_filled_known": 3, "win_rate_unfilled": 0.2, "n_unfilled_known": 1,
                   "roi_at_displayed": -0.05},
            "h6w_h4r": {"n": 5, "status": "collecting", "n_scored": 0, "boot": None,
                        "worst_loss_per_stake": None, "worst_loss_per_stake_flat": None},
            "h6w_h5": {"n": 3, "status": "collecting", "n_scored": 0, "boot": None,
                       "worst_loss_per_stake": None, "worst_loss_per_stake_flat": None},
        })
        lines, flags = dhr._build_real_order_book(None, NOW)
        text = "\n".join(lines)
        assert "Capture health (24h): 2 rows displayed" in text
        assert "Spread (best ask vs displayed" in text
        assert f"H4-R / H5 (pre-registered #1545, since {dhr.T0_R}):" in text
        assert "[H4-R 80-97c (primary)] n resolved: 5" in text
        assert "[H4-R 90-97c (secondary)] n resolved: 2" in text
        assert "[H5] n resolved: 3" in text
        assert "[H5] fill rate: 50% (n=4 triggered with ok book)" in text
        assert "[H5] win rate filled vs unfilled (adverse selection): 60% (n=3) vs 20% (n=1)" in text
        assert "[H5] ROI of filled entries at displayed price: -5.00%" in text
        # yes_book_status is never set on either row here (only the no side
        # qualifies/gets a status in this fixture), so the ok-ratio (1/4) is
        # genuinely below the WARN threshold -- this is the same WARN path
        # TestCaptureHealth exercises directly, just observed through the
        # full section's flags this time.
        assert flags["status"] == "WARN"

    def test_h4re_line_rendered_when_present(self, monkeypatch):
        """H4-RE line is rendered when present (issue #1597)."""
        rows = [
            _snap("A", ts="2026-12-14T11:00:00+00:00", yes_ask=15, no_ask=85,
                  no_book_status="ok", no_ask_levels=_levels(0.86)),
        ]
        monkeypatch.setattr(dhr, "_load_h4_book_snapshots", lambda since, **kw: rows)
        monkeypatch.setattr(dhr, "_evaluate_h4r_h5", lambda n_resamples=2000: {
            "since": dhr.T0_R, "until": None,
            "h4r_primary": {"n": 1, "status": "collecting", "n_scored": 0, "boot": None,
                             "n_not_fillable": 0, "n_entries": 1},
            "h4r_secondary": {"n": 0, "status": "collecting", "n_scored": 0, "boot": None,
                               "n_not_fillable": 0, "n_entries": 0},
            "h4re": {"n": 1, "status": "collecting", "n_scored": 0, "boot": None,
                     "n_not_fillable": 0, "n_entries": 1, "n_not_early": 0},
            "h5": {"n": 1, "status": "collecting", "n_scored": 0, "boot": None,
                   "fill_rate": None, "n_trigger_ok": 1},
            "h6w_h4r": None, "h6w_h5": None,
        })
        lines, flags = dhr._build_real_order_book(None, NOW)
        text = "\n".join(lines)
        assert "[H4-RE (early entries >= 960 min)]" in text
        assert "n resolved: 1" in text

    def test_h4re_line_absent_does_not_break_report(self, monkeypatch):
        """Daily health report tolerates missing h4re key (issue #1597 #1590 lesson)."""
        rows = [
            _snap("A", ts="2026-12-14T11:00:00+00:00", yes_ask=15, no_ask=85,
                  no_book_status="ok", no_ask_levels=_levels(0.86)),
        ]
        monkeypatch.setattr(dhr, "_load_h4_book_snapshots", lambda since, **kw: rows)
        # Simulate an older _evaluate_h4r_h5 result that doesn't have h4re key
        # (e.g., before issue #1597 was implemented)
        monkeypatch.setattr(dhr, "_evaluate_h4r_h5", lambda n_resamples=2000: {
            "since": dhr.T0_R, "until": None,
            "h4r_primary": {"n": 1, "status": "collecting", "n_scored": 0, "boot": None,
                             "n_not_fillable": 0, "n_entries": 1},
            "h4r_secondary": {"n": 0, "status": "collecting", "n_scored": 0, "boot": None,
                               "n_not_fillable": 0, "n_entries": 0},
            # h4re key is intentionally missing
            "h5": {"n": 1, "status": "collecting", "n_scored": 0, "boot": None,
                   "fill_rate": None, "n_trigger_ok": 1},
            "h6w_h4r": None, "h6w_h5": None,
        })
        lines, flags = dhr._build_real_order_book(None, NOW)
        text = "\n".join(lines)
        # The report should not crash and should contain the section header
        assert f"H4-R / H5 (pre-registered #1545, since {dhr.T0_R}):" in text
        assert "[H4-R 80-97c (primary)]" in text
        # H4-RE line should simply be absent when h4re key is missing
        assert "[H4-RE" not in text

    def test_real_ask_level_removed(self):
        """issue #1584 removes ``REAL_ASK_FIRST_READ_N`` -- nothing else
        uses it (the sub-block it gated is replaced by H4-R/H5)."""
        assert not hasattr(dhr, "REAL_ASK_FIRST_READ_N")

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

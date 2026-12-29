"""Unit tests for cryptoedge/favourite_eval.py (issues #1598 CF1, #1609 CF2).

Placed in ``src/tests`` -- NOT ``cryptoedge/tests`` -- because
``.github/workflows/ci.yml`` runs only ``pytest src/tests`` and
``pytest tests/integration``; a test under ``cryptoedge/tests`` or ``tests/``
never executes in CI (team profile, "Test conventions").

All fixtures here are SYNTHETIC, built in this file. None of these tests opens
or inspects the real cryptoedge database or any favourite-side outcome in real
collected data (task brief: develop and verify against synthetic fixtures only).
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from cryptoedge import db as cdb  # noqa: E402
from cryptoedge import favourite_eval as fe  # noqa: E402


# ---------------------------------------------------------------------------
# classify_window -- entry selection, floor, Down-ask, insane book, both-sides
# ---------------------------------------------------------------------------

def _row(poll_ts, sts, bid, ask, resolved_up=1):
    """A minimal dict standing in for a sqlite3.Row with the columns
    classify_window reads."""
    return {"poll_ts": poll_ts, "seconds_to_settlement": sts,
            "best_bid": bid, "best_ask": ask, "resolved_up": resolved_up}


def test_entry_is_earliest_qualifying_poll():
    rows = [
        _row("t0", 250, 0.50, 0.55),   # ask 0.55 -- not in band yet
        _row("t1", 150, 0.70, 0.82),   # ask 0.82 IS in [0.80, 0.97] -- entry
        _row("t2", 100, 0.90, 0.96),   # later poll, must NOT be used
    ]
    c = fe.classify_window(rows)
    assert c["status"] == "entered"
    assert c["side"] == "up"
    assert c["ask"] == pytest.approx(0.82)
    assert c["sts"] == 150


def test_seconds_floor_excludes_poll_below_60s():
    rows = [
        _row("t0", 59.9, 0.78, 0.85),   # sts just under the floor -- skip
        _row("t1", 60.0, 0.78, 0.85),   # sts == 60 qualifies (>= 60)
    ]
    c = fe.classify_window(rows)
    assert c["status"] == "entered"
    assert c["sts"] == 60.0


def test_down_ask_is_one_minus_best_bid():
    # bid 0.10 -> Down ask = 0.90, in band; Up ask (0.20) is NOT in band.
    rows = [_row("t0", 200, 0.10, 0.20, resolved_up=0)]
    c = fe.classify_window(rows)
    assert c["status"] == "entered"
    assert c["side"] == "down"
    assert c["ask"] == pytest.approx(0.90)
    # bought Down, and it resolved Down (resolved_up=0) -> this is a win
    win = not bool(c["resolved_up"])
    assert win is True


def test_insane_book_is_skipped_not_fatal():
    rows = [
        _row("t0", 200, 0.90, 0.80),    # bid > ask -- insane, must be skipped
        _row("t1", 150, None, 0.85),    # missing bid -- insane, skipped
        _row("t2", 100, 0.75, 0.85),    # sane, ask in band -- entry
    ]
    c = fe.classify_window(rows)
    assert c["status"] == "entered"
    assert c["sts"] == 100


def test_both_sides_qualifying_skips_the_window():
    # bid 0.10 -> Down ask 0.90 (in band); ask 0.90 -> Up ask 0.90 (in band)
    rows = [_row("t0", 200, 0.10, 0.90)]
    c = fe.classify_window(rows)
    assert c["status"] == "skipped_both"


def test_both_sides_skip_is_not_replaced_by_a_later_poll():
    rows = [
        _row("t0", 200, 0.10, 0.90),    # both sides qualify -> skip window
        _row("t1", 150, 0.70, 0.85),    # would otherwise be a clean Up entry
    ]
    c = fe.classify_window(rows)
    assert c["status"] == "skipped_both"


def test_no_qualifying_poll_at_all():
    rows = [
        _row("t0", 200, 0.50, 0.55),    # never reaches the band
        _row("t1", 100, 0.52, 0.58),
    ]
    c = fe.classify_window(rows)
    assert c["status"] == "no_poll"


# ---------------------------------------------------------------------------
# Fee / payoff arithmetic -- hand-computed
# ---------------------------------------------------------------------------

def test_fee_hand_computed():
    # fee = 0.07 * p * (1 - p); at p=0.85: 0.07 * 0.85 * 0.15 = 0.0089250
    assert fe.fee(0.85) == pytest.approx(0.008925)


def test_payoff_hand_computed_win():
    # payoff = (win - p - fee(p)) / p
    # p=0.85, fee=0.008925, win=1 -> (1 - 0.85 - 0.008925) / 0.85
    expected = (1.0 - 0.85 - 0.008925) / 0.85
    assert expected == pytest.approx(0.1659706, rel=1e-6)
    assert fe.payoff(0.85, True) == pytest.approx(expected)


def test_payoff_hand_computed_loss():
    # p=0.85, fee=0.008925, win=0 -> (0 - 0.85 - 0.008925) / 0.85
    expected = (0.0 - 0.85 - 0.008925) / 0.85
    assert expected == pytest.approx(-1.0105, rel=1e-4)
    assert fe.payoff(0.85, False) == pytest.approx(expected)


# ---------------------------------------------------------------------------
# DB-level: T0_CF exclusion and the below-threshold guard
# ---------------------------------------------------------------------------

def test_windows_ending_before_t0_cf_are_excluded(tmp_path):
    con = cdb.connect(tmp_path / "ce.db")
    # ends well BEFORE T0_CF -- must be excluded
    _seed_window(con, "btc-before", "btc", fe.T0_CF_MS - 10_000_000, 1,
                 [("t0", 200, 0.70, 0.85)])
    # ends well AFTER T0_CF -- must be included
    _seed_window(con, "btc-after", "btc", fe.T0_CF_MS + 10_000_000, 1,
                 [("t0", 200, 0.70, 0.85)])
    con.close()

    ro = fe.connect_ro(tmp_path / "ce.db")
    try:
        pop = fe.evaluate_population(ro, "btc")
    finally:
        ro.close()
    assert pop["considered"] == 1
    assert pop["traded"][0]["side"] == "up"


def test_below_threshold_guard_prints_no_verdict(tmp_path, capsys):
    con = cdb.connect(tmp_path / "ce.db")
    # Only a handful of traded BTC windows -- far below the 1,000 power bar.
    for i in range(5):
        _seed_window(con, f"btc-{i}", "btc", fe.T0_CF_MS + 10_000_000 + i, 1,
                     [("t0", 200, 0.70, 0.85)])
    con.close()

    rc = fe.run(str(tmp_path / "ce.db"))
    out = capsys.readouterr().out
    assert rc == 0
    assert "UNDERPOWERED" in out
    assert "ELIGIBLE" not in out
    assert "DROP" not in out
    assert "=== CF1 VERDICT ===" not in out


def test_at_or_above_threshold_prints_a_verdict(tmp_path, capsys, monkeypatch):
    # Lower the bar for a fast, still-synthetic test rather than inserting
    # 1,000+ real rows; the gate LOGIC (the comparison itself) is exercised,
    # not the production constant.
    monkeypatch.setattr(fe, "MIN_PRIMARY_TRADED_WINDOWS", 10)

    con = cdb.connect(tmp_path / "ce.db")
    for i in range(10):
        # favourite always wins -> clearly positive payoff, ELIGIBLE-shaped
        _seed_window(con, f"btc-{i}", "btc", fe.T0_CF_MS + 10_000_000 + i, 1,
                     [("t0", 200, 0.70, 0.85)])
    for i in range(10):
        _seed_window(con, f"eth-{i}", "eth", fe.T0_CF_MS + 10_000_000 + i, 1,
                     [("t0", 200, 0.70, 0.85)])
    con.close()

    rc = fe.run(str(tmp_path / "ce.db"))
    out = capsys.readouterr().out
    assert rc == 0
    assert "=== CF1 VERDICT ===" in out
    assert "VERDICT: ELIGIBLE" in out


def test_connect_ro_refuses_to_write(tmp_path):
    con = cdb.connect(tmp_path / "ce.db")
    con.close()
    ro = fe.connect_ro(tmp_path / "ce.db")
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO poll_runs VALUES ('x', 0, 0, '')")
    finally:
        ro.close()


# ---------------------------------------------------------------------------
# CF2 Variant -- 15-minute windows with CF2-specific parameters
# ---------------------------------------------------------------------------

def test_get_variant_config_cf1():
    cfg = fe.get_variant_config("cf1")
    assert cfg["t0_ms"] == fe.T0_CF1_MS
    assert cfg["window_min"] == 5
    assert cfg["bootstrap_seed"] == 1090
    assert len(cfg["sts_buckets"]) == 3


def test_get_variant_config_cf2():
    cfg = fe.get_variant_config("cf2")
    assert cfg["t0_ms"] == fe.T0_CF2_MS
    assert cfg["window_min"] == 15
    assert cfg["bootstrap_seed"] == 1091
    assert len(cfg["sts_buckets"]) == 3
    # Verify CF2 buckets are different from CF1
    assert cfg["sts_buckets"] != fe.STS_BUCKETS_CF1


def test_get_variant_config_invalid():
    with pytest.raises(ValueError, match="Unknown variant"):
        fe.get_variant_config("cf3")


def test_cf2_filters_to_15minute_windows(tmp_path):
    con = cdb.connect(tmp_path / "ce.db")
    # Seed 5-minute windows well before CF1 (should NOT be in CF1 results)
    _seed_window(con, "btc-5m-before", "btc", fe.T0_CF1_MS - 10_000_000, 1,
                 [("t0", 200, 0.70, 0.85)], window_min=5)
    # Seed 15-minute windows after CF2 (should be in CF2 results)
    _seed_window(con, "btc-15m-after", "btc", fe.T0_CF2_MS + 10_000_000, 1,
                 [("t0", 200, 0.70, 0.85)], window_min=15)
    con.close()

    ro = fe.connect_ro(tmp_path / "ce.db")
    try:
        # CF1 should NOT find any window (5m one is before T0_CF1)
        pop_cf1 = fe.evaluate_population(ro, "btc", window_min=5, t0_cf_ms=fe.T0_CF1_MS)
        assert pop_cf1["considered"] == 0

        # CF2 should find only the 15-minute window
        pop_cf2 = fe.evaluate_population(ro, "btc", window_min=15, t0_cf_ms=fe.T0_CF2_MS)
        assert pop_cf2["considered"] == 1
        assert pop_cf2["traded"][0]["side"] == "up"
    finally:
        ro.close()


def test_cf2_buckets_are_different_from_cf1():
    # CF1: <120s, 120-180s, >=180s
    # CF2: <180s, 180-480s, >=480s
    cfg_cf1 = fe.get_variant_config("cf1")
    cfg_cf2 = fe.get_variant_config("cf2")

    # Create a sample trade with 300 seconds
    sample = [{"payoff": 0.1, "sts": 300}]

    # In CF1, 300s would be in the >=180s bucket
    report_cf1 = fe.sts_bucket_report(sample, sts_buckets=cfg_cf1["sts_buckets"])
    # In CF2, 300s would be in the 180-480s bucket
    report_cf2 = fe.sts_bucket_report(sample, sts_buckets=cfg_cf2["sts_buckets"])

    # Both should have only 1 trade, but in different buckets
    assert sum(n for _, n, _ in report_cf1) == 1
    assert sum(n for _, n, _ in report_cf2) == 1
    # Bucket labels should be different
    cf1_labels = tuple(label for label, _, _ in report_cf1)
    cf2_labels = tuple(label for label, _, _ in report_cf2)
    assert cf1_labels != cf2_labels


def test_cf2_uses_seed_1091():
    """Verify CF2 uses seed 1091 (while CF1 uses 1090)."""
    cfg_cf1 = fe.get_variant_config("cf1")
    cfg_cf2 = fe.get_variant_config("cf2")

    # CF1 should use seed 1090
    assert cfg_cf1["bootstrap_seed"] == 1090
    # CF2 should use seed 1091
    assert cfg_cf2["bootstrap_seed"] == 1091


def test_cf2_run_does_not_print_verdict_below_threshold(tmp_path, capsys, monkeypatch):
    # Same as CF1 -- below the power bar, no verdict
    monkeypatch.setattr(fe, "MIN_PRIMARY_TRADED_WINDOWS", 10)

    con = cdb.connect(tmp_path / "ce.db")
    for i in range(5):
        _seed_window(con, f"btc-{i}", "btc", fe.T0_CF2_MS + 10_000_000 + i, 1,
                     [("t0", 200, 0.70, 0.85)], window_min=15)
    con.close()

    rc = fe.run(str(tmp_path / "ce.db"), variant="cf2")
    out = capsys.readouterr().out
    assert rc == 0
    assert "UNDERPOWERED" in out
    assert "=== CF2 VERDICT ===" not in out


def test_cf2_run_prints_verdict_above_threshold(tmp_path, capsys, monkeypatch):
    # Above the power bar, should print CF2 VERDICT
    monkeypatch.setattr(fe, "MIN_PRIMARY_TRADED_WINDOWS", 10)

    con = cdb.connect(tmp_path / "ce.db")
    for i in range(10):
        _seed_window(con, f"btc-{i}", "btc", fe.T0_CF2_MS + 10_000_000 + i, 1,
                     [("t0", 200, 0.70, 0.85)], window_min=15)
    for i in range(10):
        _seed_window(con, f"eth-{i}", "eth", fe.T0_CF2_MS + 10_000_000 + i, 1,
                     [("t0", 200, 0.70, 0.85)], window_min=15)
    con.close()

    rc = fe.run(str(tmp_path / "ce.db"), variant="cf2")
    out = capsys.readouterr().out
    assert rc == 0
    assert "=== CF2 VERDICT ===" in out
    assert "VERDICT: ELIGIBLE" in out


def test_cf1_default_behavior_unchanged(tmp_path, capsys, monkeypatch):
    # Calling run() without variant should use CF1 and produce "CF1 VERDICT"
    monkeypatch.setattr(fe, "MIN_PRIMARY_TRADED_WINDOWS", 10)

    con = cdb.connect(tmp_path / "ce.db")
    for i in range(10):
        _seed_window(con, f"btc-{i}", "btc", fe.T0_CF1_MS + 10_000_000 + i, 1,
                     [("t0", 200, 0.70, 0.85)], window_min=5)
    for i in range(10):
        _seed_window(con, f"eth-{i}", "eth", fe.T0_CF1_MS + 10_000_000 + i, 1,
                     [("t0", 200, 0.70, 0.85)], window_min=5)
    con.close()

    rc = fe.run(str(tmp_path / "ce.db"))  # No variant specified
    out = capsys.readouterr().out
    assert rc == 0
    assert "=== CF1 VERDICT ===" in out


# ---------------------------------------------------------------------------
# Helper: extend _seed_window to support variable window_min
# ---------------------------------------------------------------------------

def _seed_window(con, slug, asset, window_end_ms, resolved_up, quote_rows, window_min=5):
    """quote_rows: list of (poll_ts, sts, bid, ask)."""
    con.execute(
        "INSERT OR REPLACE INTO resolutions"
        " (slug, asset, window_min, window_start_ms, window_end_ms,"
        "  resolved_up, source, resolved_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (slug, asset, window_min, window_end_ms - window_min * 60 * 1000, window_end_ms,
         resolved_up, "gamma", "2026-12-26T00:00:00+00:00"))
    for i, (poll_ts, sts, bid, ask) in enumerate(quote_rows):
        con.execute(
            "INSERT OR IGNORE INTO quotes"
            " (poll_ts, slug, asset, window_min, market_id, window_start_ms,"
            "  window_end_ms, seconds_to_settlement, best_bid, best_ask,"
            "  spread, price_up, price_down, liquidity, volume, token_up,"
            "  token_down)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (poll_ts, slug, asset, window_min, f"mkt-{slug}",
             window_end_ms - window_min * 60 * 1000, window_end_ms, sts, bid, ask,
             (ask - bid) if (ask and bid) else None, None, None, 10000.0,
             100.0, "tok-up", "tok-down"))
    con.commit()

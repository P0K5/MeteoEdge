"""Unit tests for cryptoedge/favourite_eval.py (issue #1598, CF1).

Placed in ``src/tests`` -- NOT ``cryptoedge/tests`` -- because
``.github/workflows/ci.yml`` runs only ``pytest src/tests`` and
``pytest tests/integration``; a test under ``cryptoedge/tests`` or ``tests/``
never executes in CI (team profile, "Test conventions").

All fixtures here are SYNTHETIC, built in this file. None of these tests opens
or inspects the real cryptoedge database or any favourite-side outcome in real
collected data (task brief for #1598: develop and verify against synthetic
fixtures only).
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

def _seed_window(con, slug, asset, window_end_ms, resolved_up, quote_rows):
    """quote_rows: list of (poll_ts, sts, bid, ask)."""
    con.execute(
        "INSERT OR REPLACE INTO resolutions"
        " (slug, asset, window_min, window_start_ms, window_end_ms,"
        "  resolved_up, source, resolved_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (slug, asset, 5, window_end_ms - 5 * 60 * 1000, window_end_ms,
         resolved_up, "gamma", "2026-12-26T00:00:00+00:00"))
    for i, (poll_ts, sts, bid, ask) in enumerate(quote_rows):
        con.execute(
            "INSERT OR IGNORE INTO quotes"
            " (poll_ts, slug, asset, window_min, market_id, window_start_ms,"
            "  window_end_ms, seconds_to_settlement, best_bid, best_ask,"
            "  spread, price_up, price_down, liquidity, volume, token_up,"
            "  token_down)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (poll_ts, slug, asset, 5, f"mkt-{slug}",
             window_end_ms - 5 * 60 * 1000, window_end_ms, sts, bid, ask,
             (ask - bid) if (ask and bid) else None, None, None, 10000.0,
             100.0, "tok-up", "tok-down"))
    con.commit()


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

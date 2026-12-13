"""Tests for the H4 favourite-rule pilot's LIVE execution path (issue #1554,
epic #1558): IOC order placement, fill recording, the two live-only safety
checks (insufficient_balance / below_min_order_size), and the daily
realized-loss kill switch.

Paper-mode and "no live_trader available" coverage lives in
test_favourite_pilot.py (issue #1553 + the #1554 degrade-to-off case).
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.config import seed_config
from src.data.db import Database
import src.strategy.favourite_pilot as favourite_pilot
from src.strategy.favourite_pilot import run_favourite_pilot, settle_pilot_orders


# ---------------------------------------------------------------------------
# Helpers (mirrors test_favourite_pilot.py's conventions)
# ---------------------------------------------------------------------------

def _db() -> Database:
    db = Database(":memory:")
    seed_config(db)
    return db


def _set(db: Database, **overrides) -> None:
    for key, value in overrides.items():
        db.set_config(key, str(value))


def _row(
    ticker: str,
    station: str = "KORD",
    market_date: str = "2026-12-05",
    yes_ask=None,
    no_ask=None,
    ts: str = "2026-12-05T12:00:00+00:00",
    bracket_low: float = 80.0,
    bracket_high: float = 82.0,
) -> dict:
    return {
        "ticker": ticker, "station": station, "date": market_date,
        "yes_ask": yes_ask, "no_ask": no_ask, "ts": ts, "poll_ts": ts,
        "bracket_low": bracket_low, "bracket_high": bracket_high,
        "direction": "high", "is_next_day": 0,
        "yes_token_id": f"{ticker}-yes-tok", "no_token_id": f"{ticker}-no-tok",
    }


def _all_fav_pilot_rows(db: Database) -> "dict[str, dict]":
    cur = db._conn.execute("SELECT * FROM fav_pilot_orders")
    cols = [d[0] for d in cur.description]
    out: "dict[str, dict]" = {}
    for raw in cur.fetchall():
        row = dict(zip(cols, raw))
        out[row["ticker"]] = row
    return out


def _live_trader(balance=1000.0, fill=None):
    """A LiveTrader-shaped mock. *fill* is the dict returned by
    place_ioc_buy(); defaults to a full fill at the quoted price."""
    lt = MagicMock()
    lt.get_usdc_balance.return_value = balance
    lt.place_ioc_buy.return_value = fill or {
        "order_id": "0xorder1", "status": "filled",
        "filled_contracts": 5.0 / 0.85, "avg_fill_price_cents": 85.0, "error": None,
    }
    return lt


@pytest.fixture(autouse=True)
def _reset_warning_latch():
    favourite_pilot._warned_live_no_trader = False
    yield
    favourite_pilot._warned_live_no_trader = False


@pytest.fixture(autouse=True)
def _reset_unknown_stale_warned_ids():
    """_unknown_stale_warned_ids is keyed by fav_pilot_orders.id, which
    restarts at 1 in every test's fresh :memory: DB -- without a reset,
    one test's stale-row id=1 warning leaks into the next test's
    unrelated id=1 row and silently suppresses its own ERROR log."""
    favourite_pilot._unknown_stale_warned_ids.clear()
    yield
    favourite_pilot._unknown_stale_warned_ids.clear()


@pytest.fixture(autouse=True)
def _mock_orderbook_min_size():
    """Default: every token's min_order_size is tiny (never blocks)."""
    with patch("src.strategy.favourite_pilot.get_orderbook", return_value={"min_order_size": 0.01}) as m:
        yield m


# ---------------------------------------------------------------------------
# Order type / fill recording
# ---------------------------------------------------------------------------

class TestLiveFillRecording:
    def test_full_fill_recorded(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader(fill={
            "order_id": "0xabc", "status": "filled",
            "filled_contracts": 5.0 / 0.85, "avg_fill_price_cents": 85.0, "error": None,
        })
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "entered"
        assert row["mode"] == "live"
        assert row["status"] == "filled"
        assert row["order_id"] == "0xabc"
        assert row["filled_contracts"] == pytest.approx(5.0 / 0.85)
        assert row["avg_fill_price_cents"] == pytest.approx(85.0)
        assert row["fee_usd"] > 0

    def test_partial_fill_recorded(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader(fill={
            "order_id": "0xpartial", "status": "partial",
            "filled_contracts": 2.0, "avg_fill_price_cents": 85.0, "error": None,
        })
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "entered"
        assert row["status"] == "partial"
        assert row["filled_contracts"] == pytest.approx(2.0)

    def test_unfilled_recorded(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader(fill={
            "order_id": "0xunfilled", "status": "unfilled",
            "filled_contracts": 0.0, "avg_fill_price_cents": None, "error": None,
        })
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "entered"
        assert row["status"] == "unfilled"
        assert row["filled_contracts"] == 0.0
        assert row["avg_fill_price_cents"] is None

    def test_rejected_recorded(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader(fill={
            "order_id": None, "status": "rejected",
            "filled_contracts": 0.0, "avg_fill_price_cents": None, "error": "boom",
        })
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "entered"
        assert row["status"] == "rejected"
        assert row["order_id"] is None

    def test_exception_from_place_ioc_buy_records_error_and_does_not_crash(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader()
        lt.place_ioc_buy.side_effect = RuntimeError("exchange down")
        # Must not raise.
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "entered"
        assert row["status"] == "error"
        assert row["order_id"] is None

    def test_limit_price_includes_slippage_cap(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0, FAV_PILOT_MAX_SLIPPAGE_CENTS=2)
        lt = _live_trader()
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )
        lt.place_ioc_buy.assert_called_once()
        args = lt.place_ioc_buy.call_args.args
        assert args[0] == "TICK-A-yes-tok"
        assert args[1] == 87  # 85 + 2 slippage cents
        assert args[2] == pytest.approx(5.0)

    def test_mode_stored_as_live_not_paper(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader()
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )
        assert _all_fav_pilot_rows(db)["TICK-A"]["mode"] == "live"


# ---------------------------------------------------------------------------
# Live-only pre-order safety checks
# ---------------------------------------------------------------------------

class TestSafetyChecks:
    def test_insufficient_balance_skips_without_placing_order(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader(balance=1.0)  # less than stake_usd=5.0
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "skipped"
        assert row["skip_reason"] == "insufficient_balance"
        lt.place_ioc_buy.assert_not_called()

    def test_balance_check_exception_skips_as_insufficient_balance(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader()
        lt.get_usdc_balance.side_effect = RuntimeError("balance API down")
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "skipped"
        assert row["skip_reason"] == "insufficient_balance"
        lt.place_ioc_buy.assert_not_called()

    def test_below_min_order_size_skips_without_placing_order(self, _mock_orderbook_min_size):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        _mock_orderbook_min_size.return_value = {"min_order_size": 1000.0}  # far above requested_contracts
        lt = _live_trader()
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "skipped"
        assert row["skip_reason"] == "below_min_order_size"
        lt.place_ioc_buy.assert_not_called()

    def test_orderbook_fetch_failure_skips_as_below_min_order_size(self, _mock_orderbook_min_size):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        _mock_orderbook_min_size.side_effect = RuntimeError("book fetch failed")
        lt = _live_trader()
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "skipped"
        assert row["skip_reason"] == "below_min_order_size"
        lt.place_ioc_buy.assert_not_called()

    def test_caps_checked_before_safety_checks_no_network_calls(self, _mock_orderbook_min_size):
        """A cap-skipped ticker never reaches the balance/min-order-size
        checks at all (no unnecessary network calls)."""
        db = _db()
        _set(
            db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0,
            FAV_PILOT_MAX_PER_CITY_DAY=0,  # always over cap
        )
        lt = _live_trader()
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "skipped"
        assert row["skip_reason"] == "cap_city_day"
        lt.get_usdc_balance.assert_not_called()
        _mock_orderbook_min_size.assert_not_called()
        lt.place_ioc_buy.assert_not_called()


# ---------------------------------------------------------------------------
# Daily realized-loss kill switch (issue #1554, amended by #1559)
# ---------------------------------------------------------------------------

class TestKillSwitch:
    def _seed_settled_live_loss(self, db, pnl_usd: float, settled_at: str, ticker="TICK-LOSS"):
        db.insert_fav_pilot_order(
            decided_at="2026-12-04T12:00:00+00:00", station="KORD", ticker=ticker,
            token_id=f"{ticker}-tok", market_date="2026-12-04", side="YES",
            quoted_ask_cents=85, mode="live", decision="entered", stake_usd=5.0,
            requested_contracts=5.0 / 0.85, status="filled",
            filled_contracts=5.0 / 0.85, avg_fill_price_cents=85, fee_usd=0.05,
        )
        row_id = db._conn.execute(
            "SELECT id FROM fav_pilot_orders WHERE ticker=?", (ticker,)
        ).fetchone()[0]
        db.fav_pilot_settle_order(
            row_id, resolved_yes=False, won=False, pnl_usd=pnl_usd, settled_at=settled_at,
        )

    def test_trips_before_placing_an_order_when_realized_loss_at_limit(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0, FAV_PILOT_DAILY_LOSS_LIMIT_USD=10.0)
        self._seed_settled_live_loss(db, pnl_usd=-10.0, settled_at="2026-12-05T08:00:00+00:00")

        lt = _live_trader()
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )

        # TICK-A is left UNDECIDED (not a permanent skip) -- see module docstring.
        assert "TICK-A" not in _all_fav_pilot_rows(db)
        lt.place_ioc_buy.assert_not_called()
        assert db.get_config("FAV_PILOT_MODE") == "off"
        assert db.get_config("FAV_PILOT_KILL_SWITCH_TRIPPED_AT") is not None
        assert "daily_loss_limit" in db.get_config("FAV_PILOT_KILL_SWITCH_REASON")

    def test_writes_guardrail_event_on_trip(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0, FAV_PILOT_DAILY_LOSS_LIMIT_USD=10.0)
        self._seed_settled_live_loss(db, pnl_usd=-12.0, settled_at="2026-12-05T08:00:00+00:00")

        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=_live_trader(),
        )

        events = db._conn.execute(
            "SELECT event_type FROM guardrail_events WHERE event_type='fav_pilot_kill_switch'"
        ).fetchall()
        assert len(events) == 1

    def test_not_tripped_when_loss_is_below_limit_in_magnitude(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0, FAV_PILOT_DAILY_LOSS_LIMIT_USD=10.0)
        self._seed_settled_live_loss(db, pnl_usd=-5.0, settled_at="2026-12-05T08:00:00+00:00")

        lt = _live_trader()
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )

        assert db.get_config("FAV_PILOT_MODE") == "live"
        lt.place_ioc_buy.assert_called_once()

    def test_loss_on_a_different_day_does_not_trip(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0, FAV_PILOT_DAILY_LOSS_LIMIT_USD=10.0)
        self._seed_settled_live_loss(db, pnl_usd=-50.0, settled_at="2026-12-04T08:00:00+00:00")

        lt = _live_trader()
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )

        assert db.get_config("FAV_PILOT_MODE") == "live"
        lt.place_ioc_buy.assert_called_once()

    def test_paper_mode_losses_never_trip_the_live_kill_switch(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0, FAV_PILOT_DAILY_LOSS_LIMIT_USD=10.0)
        db.insert_fav_pilot_order(
            decided_at="2026-12-05T06:00:00+00:00", station="KMIA", ticker="TICK-PAPER-LOSS",
            token_id="tok-paper-loss", market_date="2026-12-05", side="YES",
            quoted_ask_cents=85, mode="paper", decision="entered", stake_usd=5.0,
            requested_contracts=5.0 / 0.85, status="paper",
            filled_contracts=5.0 / 0.85, avg_fill_price_cents=85, fee_usd=0.05,
        )
        row_id = db._conn.execute(
            "SELECT id FROM fav_pilot_orders WHERE ticker='TICK-PAPER-LOSS'"
        ).fetchone()[0]
        db.fav_pilot_settle_order(
            row_id, resolved_yes=False, won=False, pnl_usd=-50.0, settled_at="2026-12-05T08:00:00+00:00",
        )

        lt = _live_trader()
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )

        assert db.get_config("FAV_PILOT_MODE") == "live"
        lt.place_ioc_buy.assert_called_once()

    def test_settle_pilot_orders_trips_the_kill_switch(self):
        """Checked at settle time too, not just before a live order."""
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_DAILY_LOSS_LIMIT_USD=10.0)
        db.insert_fav_pilot_order(
            decided_at="2026-12-04T12:00:00+00:00", station="KORD", ticker="TICK-SETTLE",
            token_id="tok-settle", market_date="2026-12-04", side="YES",
            quoted_ask_cents=85, mode="live", decision="entered", stake_usd=15.0,
            requested_contracts=15.0 / 0.85, status="filled",
            filled_contracts=15.0 / 0.85, avg_fill_price_cents=85, fee_usd=0.15,
        )
        now = datetime.now(timezone.utc).isoformat()
        with patch("src.strategy.favourite_pilot.load_outcomes", return_value={"TICK-SETTLE": False}):
            settle_pilot_orders(db)

        assert db.get_config("FAV_PILOT_MODE") == "off"
        assert db.get_config("FAV_PILOT_KILL_SWITCH_REASON") is not None

    def test_tripped_at_and_reason_are_not_cleared_on_re_enable(self):
        """Per design spec #1559: re-enabling the pilot never clears the
        historical TRIPPED_AT/_REASON keys."""
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0, FAV_PILOT_DAILY_LOSS_LIMIT_USD=10.0)
        self._seed_settled_live_loss(db, pnl_usd=-10.0, settled_at="2026-12-05T08:00:00+00:00")

        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=_live_trader(),
        )
        tripped_at = db.get_config("FAV_PILOT_KILL_SWITCH_TRIPPED_AT")
        assert tripped_at is not None

        # Operator re-enables -- the same-day loss is still at the limit,
        # so it is immediately re-tripped (protects capital); the keys are
        # overwritten with a fresh trip, never cleared to None.
        _set(db, FAV_PILOT_MODE="live")
        run_favourite_pilot(
            [_row("TICK-B", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T13:00:00+00:00", live_trader=_live_trader(),
        )
        assert db.get_config("FAV_PILOT_MODE") == "off"
        assert db.get_config("FAV_PILOT_KILL_SWITCH_TRIPPED_AT") is not None
        assert db.get_config("FAV_PILOT_KILL_SWITCH_REASON") is not None

    def test_kill_switch_keys_not_in_config_defaults_or_dashboard_meta(self):
        """Per #1559's amendment: _CONFIG_META has no readonly support yet,
        so these two keys are deliberately left out of CONFIG_DEFAULTS /
        the dashboard Config tab -- plain bot_config keys only."""
        from src.config import CONFIG_DEFAULTS
        from src.dashboard.api import _CONFIG_META

        assert "FAV_PILOT_KILL_SWITCH_TRIPPED_AT" not in CONFIG_DEFAULTS
        assert "FAV_PILOT_KILL_SWITCH_REASON" not in CONFIG_DEFAULTS
        assert "FAV_PILOT_KILL_SWITCH_TRIPPED_AT" not in _CONFIG_META
        assert "FAV_PILOT_KILL_SWITCH_REASON" not in _CONFIG_META


# ---------------------------------------------------------------------------
# Consecutive order-rejection kill switch (issue #1576) -- independent of
# the daily realized-loss switch above: a rejected order costs zero
# realized PnL (no funds move), so only this switch catches a string of
# rejections like the 2026-12-12 incident (13 straight HTTP-400 signature
# rejections, zero PnL impact, zero trip of the loss-based switch).
# ---------------------------------------------------------------------------

_REJECTED_FILL = {
    "order_id": None, "status": "rejected",
    "filled_contracts": 0.0, "avg_fill_price_cents": None,
    "error": "invalid POLY_1271 signature: signature does not match order hash",
}
_ERROR_FILL = {
    "order_id": None, "status": "error",
    "filled_contracts": 0.0, "avg_fill_price_cents": None,
    "error": "pre-flight failure",
}
_FULL_FILL = {
    "order_id": "0xorderX", "status": "filled",
    "filled_contracts": 5.0 / 0.85, "avg_fill_price_cents": 85.0, "error": None,
}


class TestConsecutiveRejectionKillSwitch:
    def _rows(self, n: int) -> list:
        stations = ["KORD", "KMIA", "KLAX", "KSEA", "KBOS"]
        return [
            _row(f"TICK-{i}", station=stations[i], yes_ask=85, no_ask=15)
            for i in range(n)
        ]

    def test_trips_after_three_consecutive_rejections(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader()
        lt.place_ioc_buy.side_effect = [_REJECTED_FILL, _REJECTED_FILL, _REJECTED_FILL, _FULL_FILL]

        run_favourite_pilot(
            self._rows(4), db, poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )

        # Only the 3 rejected attempts were made -- the kill switch trips
        # on the 3rd and the loop stops before the 4th row is even decided.
        assert lt.place_ioc_buy.call_count == 3
        rows = _all_fav_pilot_rows(db)
        assert {"TICK-0", "TICK-1", "TICK-2"} <= rows.keys()
        assert "TICK-3" not in rows, "the 4th ticker must be left undecided, not skipped"
        for i in range(3):
            assert rows[f"TICK-{i}"]["status"] == "rejected"
        assert db.get_config("FAV_PILOT_MODE") == "off"
        assert "consecutive_order_rejections" in db.get_config("FAV_PILOT_KILL_SWITCH_REASON")

    def test_mix_of_rejected_and_error_both_count(self):
        """'rejected' and 'error' both count toward the same consecutive
        streak -- the issue says 'rejected/error' together."""
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader()
        lt.place_ioc_buy.side_effect = [_REJECTED_FILL, _ERROR_FILL, _REJECTED_FILL, _FULL_FILL]

        run_favourite_pilot(
            self._rows(4), db, poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )

        assert lt.place_ioc_buy.call_count == 3
        assert db.get_config("FAV_PILOT_MODE") == "off"

    def test_two_rejections_then_a_fill_does_not_trip(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader()
        lt.place_ioc_buy.side_effect = [_REJECTED_FILL, _REJECTED_FILL, _FULL_FILL]

        run_favourite_pilot(
            self._rows(3), db, poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )

        assert lt.place_ioc_buy.call_count == 3
        rows = _all_fav_pilot_rows(db)
        assert rows["TICK-0"]["status"] == "rejected"
        assert rows["TICK-1"]["status"] == "rejected"
        assert rows["TICK-2"]["status"] == "filled"
        assert db.get_config("FAV_PILOT_MODE") == "live"

    def test_a_fill_in_between_resets_the_streak(self):
        """rejected, rejected, filled, rejected, rejected -- never 3 IN A
        ROW, so the switch must not trip."""
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader()
        lt.place_ioc_buy.side_effect = [
            _REJECTED_FILL, _REJECTED_FILL, _FULL_FILL, _REJECTED_FILL, _REJECTED_FILL,
        ]

        run_favourite_pilot(
            self._rows(5), db, poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )

        assert lt.place_ioc_buy.call_count == 5
        assert db.get_config("FAV_PILOT_MODE") == "live"

    def test_writes_guardrail_event_with_consecutive_rejections_reason(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader()
        lt.place_ioc_buy.side_effect = [_REJECTED_FILL, _REJECTED_FILL, _REJECTED_FILL]

        run_favourite_pilot(
            self._rows(3), db, poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )

        events = db._conn.execute(
            "SELECT ticker FROM guardrail_events WHERE event_type='fav_pilot_kill_switch'"
        ).fetchall()
        assert len(events) == 1
        assert "consecutive_order_rejections" in events[0][0]

    def test_unfilled_and_unknown_do_not_count_as_rejections(self):
        """'unfilled' (confirmed zero match) and 'unknown' (ambiguous
        submit-raise) are distinct outcomes from a real exchange rejection
        -- neither should feed the consecutive-rejection counter."""
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader()
        unfilled = {
            "order_id": "0xunfilled", "status": "unfilled",
            "filled_contracts": 0.0, "avg_fill_price_cents": None, "error": None,
        }
        unknown = {
            "order_id": None, "status": "unknown",
            "filled_contracts": 0.0, "avg_fill_price_cents": None, "error": "timeout",
        }
        lt.place_ioc_buy.side_effect = [unfilled, unknown, unfilled, unknown]

        run_favourite_pilot(
            self._rows(4), db, poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )

        assert lt.place_ioc_buy.call_count == 4
        assert db.get_config("FAV_PILOT_MODE") == "live"


class TestConsecutiveRejectionPersistsAcrossPolls:
    """Issue #1576 (amended per PM review of the first version of this
    guardrail): the real 2026-12-12 incident's orders arrived 1-2 per
    poll, HOURS apart -- an in-process counter reset every poll (or every
    process restart) would never reach the trip threshold. The counter
    must be a persisted, cross-poll count
    (``db.fav_pilot_live_trailing_rejections()``), queried fresh after
    every live order result is recorded."""

    def test_three_rejections_across_three_separate_calls_trips(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader(fill=_REJECTED_FILL)

        run_favourite_pilot(
            [_row("TICK-A", station="KORD", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T20:06:00+00:00", live_trader=lt,
        )
        assert db.get_config("FAV_PILOT_MODE") == "live"

        run_favourite_pilot(
            [_row("TICK-B", station="KMIA", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T21:11:00+00:00", live_trader=lt,
        )
        assert db.get_config("FAV_PILOT_MODE") == "live"

        run_favourite_pilot(
            [_row("TICK-C", station="KLAX", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T22:16:00+00:00", live_trader=lt,
        )
        assert db.get_config("FAV_PILOT_MODE") == "off"
        assert "consecutive_order_rejections" in db.get_config("FAV_PILOT_KILL_SWITCH_REASON")

    def test_rejected_rejected_filled_does_not_trip_and_resets_the_streak(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader(fill=_REJECTED_FILL)

        run_favourite_pilot(
            [_row("TICK-A", station="KORD", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T20:06:00+00:00", live_trader=lt,
        )
        run_favourite_pilot(
            [_row("TICK-B", station="KMIA", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T21:11:00+00:00", live_trader=lt,
        )
        assert db.fav_pilot_live_trailing_rejections() == 2
        assert db.get_config("FAV_PILOT_MODE") == "live"

        lt.place_ioc_buy.return_value = _FULL_FILL
        run_favourite_pilot(
            [_row("TICK-C", station="KLAX", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T22:16:00+00:00", live_trader=lt,
        )
        assert db.get_config("FAV_PILOT_MODE") == "live"
        assert db.fav_pilot_live_trailing_rejections() == 0

        # The streak reset to zero -- the NEXT rejection's count is 1, not 3.
        lt.place_ioc_buy.return_value = _REJECTED_FILL
        run_favourite_pilot(
            [_row("TICK-D", station="KSEA", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T23:21:00+00:00", live_trader=lt,
        )
        assert db.fav_pilot_live_trailing_rejections() == 1
        assert db.get_config("FAV_PILOT_MODE") == "live"

    def test_unknown_breaks_the_run(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader(fill=_REJECTED_FILL)
        unknown = {
            "order_id": None, "status": "unknown",
            "filled_contracts": 0.0, "avg_fill_price_cents": None, "error": "timeout",
        }

        run_favourite_pilot(
            [_row("TICK-A", station="KORD", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T20:06:00+00:00", live_trader=lt,
        )
        run_favourite_pilot(
            [_row("TICK-B", station="KMIA", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T21:11:00+00:00", live_trader=lt,
        )
        assert db.fav_pilot_live_trailing_rejections() == 2

        lt.place_ioc_buy.return_value = unknown
        run_favourite_pilot(
            [_row("TICK-C", station="KLAX", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T22:16:00+00:00", live_trader=lt,
        )
        assert db.fav_pilot_live_trailing_rejections() == 0

        lt.place_ioc_buy.return_value = _REJECTED_FILL
        run_favourite_pilot(
            [_row("TICK-D", station="KSEA", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T23:21:00+00:00", live_trader=lt,
        )
        assert db.fav_pilot_live_trailing_rejections() == 1
        assert db.get_config("FAV_PILOT_MODE") == "live"

    def test_unfilled_breaks_the_run(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader(fill=_REJECTED_FILL)
        unfilled = {
            "order_id": "0xunfilled", "status": "unfilled",
            "filled_contracts": 0.0, "avg_fill_price_cents": None, "error": None,
        }

        run_favourite_pilot(
            [_row("TICK-A", station="KORD", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T20:06:00+00:00", live_trader=lt,
        )
        run_favourite_pilot(
            [_row("TICK-B", station="KMIA", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T21:11:00+00:00", live_trader=lt,
        )
        assert db.fav_pilot_live_trailing_rejections() == 2

        lt.place_ioc_buy.return_value = unfilled
        run_favourite_pilot(
            [_row("TICK-C", station="KLAX", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T22:16:00+00:00", live_trader=lt,
        )
        assert db.fav_pilot_live_trailing_rejections() == 0

        lt.place_ioc_buy.return_value = _REJECTED_FILL
        run_favourite_pilot(
            [_row("TICK-D", station="KSEA", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T23:21:00+00:00", live_trader=lt,
        )
        assert db.fav_pilot_live_trailing_rejections() == 1
        assert db.get_config("FAV_PILOT_MODE") == "live"

    def test_paper_rows_are_ignored(self):
        """A paper-mode row can never naturally have status='rejected'/
        'error' (paper fills are always recorded as status='paper'), but
        the DB query's own mode='live' filter is tested directly here so a
        future paper-mode change can't silently start counting paper rows
        toward the live kill switch."""
        db = _db()
        db.insert_fav_pilot_order(
            decided_at="2026-12-12T19:00:00+00:00", station="KBOS", ticker="TICK-PAPER-1",
            token_id="tok-paper-1", market_date="2026-12-12", side="YES",
            quoted_ask_cents=85, mode="paper", decision="entered", stake_usd=5.0,
            requested_contracts=5.0 / 0.85, status="rejected",
            filled_contracts=0.0, avg_fill_price_cents=None, fee_usd=0.0,
        )
        db.insert_fav_pilot_order(
            decided_at="2026-12-12T19:05:00+00:00", station="KDFW", ticker="TICK-PAPER-2",
            token_id="tok-paper-2", market_date="2026-12-12", side="YES",
            quoted_ask_cents=85, mode="paper", decision="entered", stake_usd=5.0,
            requested_contracts=5.0 / 0.85, status="error",
            filled_contracts=0.0, avg_fill_price_cents=None, fee_usd=0.0,
        )
        assert db.fav_pilot_live_trailing_rejections() == 0

        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader(fill=_REJECTED_FILL)
        run_favourite_pilot(
            [_row("TICK-A", station="KORD", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-12T20:06:00+00:00", live_trader=lt,
        )
        # Only the one live rejection counts -- the two paper rows above
        # (despite being in the table, decided earlier, and status
        # rejected/error) must never be counted.
        assert db.fav_pilot_live_trailing_rejections() == 1
        assert db.get_config("FAV_PILOT_MODE") == "live"

    def test_skipped_decisions_are_ignored(self):
        """A 'skipped' decision (cap/no-token-id/etc.) never reached the
        exchange and must never count toward the streak, even if someone
        writes a non-null status on it."""
        db = _db()
        db.insert_fav_pilot_order(
            decided_at="2026-12-12T19:00:00+00:00", station="KBOS", ticker="TICK-SKIP-1",
            token_id="tok-skip-1", market_date="2026-12-12", side="YES",
            quoted_ask_cents=85, mode="live", decision="skipped", stake_usd=5.0,
            requested_contracts=5.0 / 0.85, status="rejected", skip_reason="cap_daily",
            filled_contracts=0.0, avg_fill_price_cents=None, fee_usd=0.0,
        )
        assert db.fav_pilot_live_trailing_rejections() == 0


# ---------------------------------------------------------------------------
# FAK no-match is not a rejection (issue #1579, 2026-12-13 incident): a FAK
# order with no liquidity at the limit raises RequestRejectedError with the
# "no orders found to match with FAK order" HTTP 400 -- LiveTrader maps this
# to status='unfilled' (see test_live_trader_ioc.py), which must therefore
# behave exactly like any other non-rejected status here: it stops the
# trailing-rejection streak instead of extending it.
# ---------------------------------------------------------------------------

_FAK_NO_MATCH_UNFILLED = {
    "order_id": None, "status": "unfilled",
    "filled_contracts": 0.0, "avg_fill_price_cents": None, "error": None,
}


class TestFakNoMatchDoesNotAdvanceRejectionStreak:
    def test_three_consecutive_no_match_polls_never_trip_the_kill_switch(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader(fill=_FAK_NO_MATCH_UNFILLED)

        for i, (ticker, station) in enumerate(
            [("TICK-A", "KORD"), ("TICK-B", "KMIA"), ("TICK-C", "KLAX")]
        ):
            run_favourite_pilot(
                [_row(ticker, station=station, yes_ask=85, no_ask=15)],
                db, poll_ts=f"2026-12-13T2{i}:06:00+00:00", live_trader=lt,
            )
            assert db.fav_pilot_live_trailing_rejections() == 0
            assert db.get_config("FAV_PILOT_MODE") == "live"

    def test_no_match_in_the_middle_of_a_rejection_streak_resets_the_count(self):
        """rejected, rejected, no-match(unfilled), rejected -- the no-match
        row is neither 'rejected' nor 'error', so it stops the trailing
        count the same way a fill would: the next rejection's count is 1,
        not 3, and the kill switch never trips."""
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader(fill=_REJECTED_FILL)

        run_favourite_pilot(
            [_row("TICK-A", station="KORD", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-13T20:06:00+00:00", live_trader=lt,
        )
        run_favourite_pilot(
            [_row("TICK-B", station="KMIA", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-13T21:06:00+00:00", live_trader=lt,
        )
        assert db.fav_pilot_live_trailing_rejections() == 2

        lt.place_ioc_buy.return_value = _FAK_NO_MATCH_UNFILLED
        run_favourite_pilot(
            [_row("TICK-C", station="KLAX", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-13T22:06:00+00:00", live_trader=lt,
        )
        assert db.fav_pilot_live_trailing_rejections() == 0
        assert db.get_config("FAV_PILOT_MODE") == "live"

        lt.place_ioc_buy.return_value = _REJECTED_FILL
        run_favourite_pilot(
            [_row("TICK-D", station="KSEA", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-13T23:06:00+00:00", live_trader=lt,
        )
        assert db.fav_pilot_live_trailing_rejections() == 1
        assert db.get_config("FAV_PILOT_MODE") == "live"


# ---------------------------------------------------------------------------
# No overlap with the main live book (issue #1554, amended 2026-12-06, pt 3)
# ---------------------------------------------------------------------------

class TestMainBookOverlapSkip:
    def test_skips_when_main_book_has_open_position_for_token(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader()
        with patch.object(db, "get_open_position_by_token", return_value=[{"token_id": "TICK-A-yes-tok"}]):
            run_favourite_pilot(
                [_row("TICK-A", yes_ask=85, no_ask=15)], db,
                poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
            )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "skipped"
        assert row["skip_reason"] == "main_book_position"
        lt.place_ioc_buy.assert_not_called()

    def test_skips_when_main_book_has_live_trade_today(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader()
        with patch.object(db, "has_live_trade_today", return_value=True):
            run_favourite_pilot(
                [_row("TICK-A", yes_ask=85, no_ask=15)], db,
                poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
            )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "skipped"
        assert row["skip_reason"] == "main_book_position"
        lt.place_ioc_buy.assert_not_called()

    def test_no_overlap_allows_entry(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader()
        run_favourite_pilot(
            [_row("TICK-A", yes_ask=85, no_ask=15)], db,
            poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
        )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "entered"

    def test_overlap_check_not_applied_in_paper_mode(self):
        """Paper mode has no real money at stake -- the overlap check is
        live-only; a hypothetical overlap must not block a paper entry."""
        db = _db()
        _set(db, FAV_PILOT_MODE="paper", FAV_PILOT_STAKE_USD=5.0)
        with patch.object(db, "get_open_position_by_token", return_value=[{"token_id": "x"}]):
            run_favourite_pilot(
                [_row("TICK-A", yes_ask=85, no_ask=15)], db,
                poll_ts="2026-12-05T12:00:00+00:00",
            )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "entered"

    def test_lookup_failure_fails_closed_as_overlap(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0)
        lt = _live_trader()
        with patch.object(db, "get_open_position_by_token", side_effect=RuntimeError("db error")):
            run_favourite_pilot(
                [_row("TICK-A", yes_ask=85, no_ask=15)], db,
                poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
            )
        row = _all_fav_pilot_rows(db)["TICK-A"]
        assert row["decision"] == "skipped"
        assert row["skip_reason"] == "main_book_position"
        lt.place_ioc_buy.assert_not_called()


# ---------------------------------------------------------------------------
# Per-poll reconciliation of status='unknown' rows (issue #1554, amended
# 2026-12-06, pt 1)
# ---------------------------------------------------------------------------

class TestUnknownOrderReconciliation:
    def _insert_unknown(self, db, ticker="TICK-UNK", order_id="0xorder-unk", token_id="tok-unk",
                         station="KORD", market_date="2026-12-04", quoted_ask_cents=85, stake_usd=5.0):
        db.insert_fav_pilot_order(
            decided_at="2026-12-04T12:00:00+00:00", station=station, ticker=ticker,
            token_id=token_id, market_date=market_date, side="YES",
            quoted_ask_cents=quoted_ask_cents, mode="live", decision="entered",
            stake_usd=stake_usd, requested_contracts=stake_usd / (quoted_ask_cents / 100.0),
            order_id=order_id, status="unknown", filled_contracts=None, avg_fill_price_cents=None,
        )
        return db._conn.execute("SELECT id FROM fav_pilot_orders WHERE ticker=?", (ticker,)).fetchone()[0]

    def test_resolved_to_filled_via_order_id_retry(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live")
        self._insert_unknown(db, order_id="0xretry-full")
        lt = _live_trader()
        lt.get_order_fill_size.return_value = 5.0 / 0.85
        lt.get_order_fill_cost_usd.return_value = 5.0

        run_favourite_pilot([], db, poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt)

        row = _all_fav_pilot_rows(db)["TICK-UNK"]
        assert row["status"] == "filled"
        assert row["filled_contracts"] == pytest.approx(5.0 / 0.85)
        assert row["avg_fill_price_cents"] == pytest.approx(85.0)

    def test_resolved_to_partial_via_order_id_retry(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live")
        self._insert_unknown(db, order_id="0xretry-partial", stake_usd=5.0, quoted_ask_cents=85)
        lt = _live_trader()
        lt.get_order_fill_size.return_value = 2.0  # less than requested ~5.88
        lt.get_order_fill_cost_usd.return_value = 1.7

        run_favourite_pilot([], db, poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt)

        row = _all_fav_pilot_rows(db)["TICK-UNK"]
        assert row["status"] == "partial"
        assert row["filled_contracts"] == pytest.approx(2.0)

    def test_still_unresolved_via_order_id_retry_stays_unknown(self):
        """A retry that still returns 0 (whether a genuine zero or a
        still-failing lookup -- both wrappers degrade to 0.0) leaves the
        row 'unknown', never silently downgraded to 'unfilled'."""
        db = _db()
        _set(db, FAV_PILOT_MODE="live")
        self._insert_unknown(db, order_id="0xretry-stuck")
        lt = _live_trader()
        lt.get_order_fill_size.return_value = 0.0
        lt.get_order_fill_cost_usd.return_value = 0.0

        run_favourite_pilot([], db, poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt)

        row = _all_fav_pilot_rows(db)["TICK-UNK"]
        assert row["status"] == "unknown"

    def test_resolved_from_wallet_size_when_no_order_id(self):
        """The submit-exception case: no order_id to retry -- resolved via
        the shared cached wallet-position fetch instead."""
        db = _db()
        _set(db, FAV_PILOT_MODE="live", FAV_PILOT_MAX_SLIPPAGE_CENTS=2)
        self._insert_unknown(db, order_id=None, token_id="tok-no-orderid", quoted_ask_cents=85)
        lt = _live_trader()

        with patch(
            "src.strategy.favourite_pilot._wallet_token_sizes",
            return_value={"tok-no-orderid": 5.0 / 0.85},
        ):
            run_favourite_pilot([], db, poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt)

        row = _all_fav_pilot_rows(db)["TICK-UNK"]
        assert row["status"] == "filled"
        assert row["filled_contracts"] == pytest.approx(5.0 / 0.85)
        # avg_fill_price_cents approximated as the limit price (ask + slippage).
        assert row["avg_fill_price_cents"] == pytest.approx(87.0)

    def test_resolved_to_unfilled_when_wallet_shows_zero(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live")
        self._insert_unknown(db, order_id=None, token_id="tok-zero-wallet")
        lt = _live_trader()

        with patch("src.strategy.favourite_pilot._wallet_token_sizes", return_value={}):
            run_favourite_pilot([], db, poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt)

        row = _all_fav_pilot_rows(db)["TICK-UNK"]
        assert row["status"] == "unfilled"
        assert row["filled_contracts"] == 0.0

    def test_reconciliation_runs_before_new_decisions_same_poll(self):
        """The unknown row's exposure is released (resolved to unfilled)
        before this same poll's cap_exposure check runs for a new entry."""
        db = _db()
        _set(
            db, FAV_PILOT_MODE="live", FAV_PILOT_STAKE_USD=5.0,
            FAV_PILOT_MAX_OPEN_EXPOSURE_USD=5.0,  # exactly one stake's worth
        )
        self._insert_unknown(db, ticker="TICK-UNK", order_id=None, token_id="tok-old-unk", stake_usd=5.0)
        lt = _live_trader()

        with patch("src.strategy.favourite_pilot._wallet_token_sizes", return_value={}):
            run_favourite_pilot(
                [_row("TICK-NEW", station="KMIA", yes_ask=85, no_ask=15)], db,
                poll_ts="2026-12-05T12:00:00+00:00", live_trader=lt,
            )

        rows = _all_fav_pilot_rows(db)
        assert rows["TICK-UNK"]["status"] == "unfilled"  # resolved -- exposure released
        assert rows["TICK-NEW"]["decision"] == "entered"  # cap_exposure no longer blocked

    def test_stale_unknown_row_logged_at_error_once(self, caplog):
        import logging
        db = _db()
        _set(db, FAV_PILOT_MODE="live")
        self._insert_unknown(db, order_id="0xstuck-stale")
        lt = _live_trader()
        lt.get_order_fill_size.return_value = 0.0
        lt.get_order_fill_cost_usd.return_value = 0.0
        stale_ts = "2026-12-06T13:00:00+00:00"  # > 24h after decided_at 2026-12-04T12:00

        with caplog.at_level(logging.ERROR, logger="src.strategy.favourite_pilot"):
            run_favourite_pilot([], db, poll_ts=stale_ts, live_trader=lt)
            run_favourite_pilot([], db, poll_ts=stale_ts, live_trader=lt)

        errors = [r for r in caplog.records if r.levelno == logging.ERROR and "manual review" in r.getMessage()]
        assert len(errors) == 1  # logged once, not every poll

    def test_fresh_unknown_row_not_logged_as_stale(self, caplog):
        import logging
        db = _db()
        _set(db, FAV_PILOT_MODE="live")
        self._insert_unknown(db, order_id="0xfresh")
        lt = _live_trader()
        lt.get_order_fill_size.return_value = 0.0
        lt.get_order_fill_cost_usd.return_value = 0.0

        with caplog.at_level(logging.ERROR, logger="src.strategy.favourite_pilot"):
            run_favourite_pilot([], db, poll_ts="2026-12-04T13:00:00+00:00", live_trader=lt)

        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert errors == []

    def test_settle_pilot_orders_skips_unknown_rows(self):
        db = _db()
        self._insert_unknown(db, ticker="TICK-UNK-SETTLE", order_id="0xunk-settle")
        with patch("src.strategy.favourite_pilot.load_outcomes", return_value={"TICK-UNK-SETTLE": True}):
            summary = settle_pilot_orders(db)
        assert summary == {"settled": 0, "pending": 0}
        row = _all_fav_pilot_rows(db)["TICK-UNK-SETTLE"]
        assert row["settled_at"] is None
        assert row["status"] == "unknown"


# ---------------------------------------------------------------------------
# settle_pilot_orders: filled rows with a NULL price never settle at $0
# (issue #1554, amended 2026-12-06, second review of PR #1562, point 5)
# ---------------------------------------------------------------------------

class TestSettleFallsBackToLimitPriceWhenFilledButPriceNull:
    def _insert_filled_null_price(self, db, ticker="TICK-NULLPRICE", side="YES",
                                   quoted_ask_cents=85, filled_contracts=5.0, fee_usd=0.0):
        db.insert_fav_pilot_order(
            decided_at="2026-12-04T12:00:00+00:00", station="KORD", ticker=ticker,
            token_id=f"{ticker}-tok", market_date="2026-12-04", side=side,
            quoted_ask_cents=quoted_ask_cents, mode="live", decision="entered",
            stake_usd=5.0, requested_contracts=filled_contracts,
            order_id="0xfilled-nullprice", status="filled",
            filled_contracts=filled_contracts, avg_fill_price_cents=None, fee_usd=fee_usd,
        )

    def test_loss_priced_at_limit_not_zero(self):
        """A losing fill priced at $0 would read as PnL=0 (hidden from the
        kill switch) instead of the real loss -- must price at the limit
        (quoted_ask + slippage) instead."""
        db = _db()
        _set(db, FAV_PILOT_MAX_SLIPPAGE_CENTS=2)
        self._insert_filled_null_price(db, side="YES", quoted_ask_cents=85, filled_contracts=5.0, fee_usd=0.1)

        with patch("src.strategy.favourite_pilot.load_outcomes", return_value={"TICK-NULLPRICE": False}):
            summary = settle_pilot_orders(db)

        assert summary == {"settled": 1, "pending": 0}
        row = _all_fav_pilot_rows(db)["TICK-NULLPRICE"]
        # won=False (side YES, market resolved NO) -> pnl = 0 - 5.0*0.87 - 0.1 = -4.45
        assert row["pnl_usd"] == pytest.approx(-4.45)
        assert row["pnl_usd"] != 0.0

    def test_win_priced_correctly_not_overstated(self):
        db = _db()
        _set(db, FAV_PILOT_MAX_SLIPPAGE_CENTS=0)
        self._insert_filled_null_price(db, side="YES", quoted_ask_cents=90, filled_contracts=5.0, fee_usd=0.05)

        with patch("src.strategy.favourite_pilot.load_outcomes", return_value={"TICK-NULLPRICE": True}):
            settle_pilot_orders(db)

        row = _all_fav_pilot_rows(db)["TICK-NULLPRICE"]
        # won=True -> pnl = 5.0*1.0 - 5.0*0.90 - 0.05 = 0.45 (NOT 5.0 - 0 - 0.05, which
        # is what a $0 fill price would wrongly produce).
        assert row["pnl_usd"] == pytest.approx(0.45)

    def test_exposure_also_uses_fallback_before_settlement(self):
        """Same row, before settling: fav_pilot_open_exposure_usd must not
        read it as $0 exposure either."""
        db = _db()
        self._insert_filled_null_price(db, quoted_ask_cents=85, filled_contracts=5.0)
        assert db.fav_pilot_open_exposure_usd(max_slippage_cents=2) == pytest.approx(5.0 * 0.87)

"""Tests for the H4 favourite-rule pilot engine (issues #1553 + #1554, epic
#1558).

Covers the acceptance criteria verbatim:
- FAV_PILOT_MODE=off (default) -> zero rows, zero behaviour change.
- paper mode selection matches favourite_rule_eval.select_first_qualifying_
  entries when every cap is effectively unlimited.
- caps enforced in order (cap_city_day -> cap_daily -> cap_exposure), with
  correct skip reasons; a skipped market is never entered later.
- live mode with no live_trader available behaves like off (zero orders).
- live mode with a mocked LiveTrader: safety checks, fill recording
  (filled/partial/unfilled/rejected/error), the daily-loss kill switch.
- settle_pilot_orders: win / loss / still-unresolved / idempotent.
- maybe_settle_pilot_orders_hourly / direct Gamma outcome fetch (issue
  #1567): at-most-once-per-hour guard with a patched clock; strict
  resolution (list and JSON-string outcomePrices forms); a closed-but-
  fractional market stays unsettled; an HTTP error skips without raising
  or touching rows; batching splits more than 40 ids into multiple
  requests.

Live-mode order-placement/fill/kill-switch tests live in
test_favourite_pilot_live.py (issue #1554) -- this file keeps #1553's
paper-mode coverage plus the "no live_trader" degrade-to-off case.
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.config import seed_config
from src.data.db import Database
from src.scripts.favourite_rule_eval import fee_fraction, select_first_qualifying_entries
import src.strategy.favourite_pilot as favourite_pilot
from src.strategy.favourite_pilot import (
    _fetch_gamma_outcomes_batch,
    _parse_strict_gamma_outcome,
    maybe_settle_pilot_orders_hourly,
    run_favourite_pilot,
    settle_pilot_orders,
)


# ---------------------------------------------------------------------------
# Helpers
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
    """A minimal scan_markets() snapshot row -- the fields run_favourite_pilot
    and select_first_qualifying_entries actually read."""
    return {
        "ticker": ticker, "station": station, "date": market_date,
        "yes_ask": yes_ask, "no_ask": no_ask, "ts": ts, "poll_ts": ts,
        "bracket_low": bracket_low, "bracket_high": bracket_high,
        "direction": "high", "is_next_day": 0,
        "yes_token_id": f"{ticker}-yes-tok", "no_token_id": f"{ticker}-no-tok",
    }


def _all_fav_pilot_rows(db: Database) -> "dict[str, dict]":
    """Every fav_pilot_orders row, keyed by ticker."""
    cur = db._conn.execute("SELECT * FROM fav_pilot_orders")
    cols = [d[0] for d in cur.description]
    out: "dict[str, dict]" = {}
    for raw in cur.fetchall():
        row = dict(zip(cols, raw))
        out[row["ticker"]] = row
    return out


@pytest.fixture(autouse=True)
def _reset_live_mode_warning_latch():
    """FAV_PILOT_MODE=live's "no live_trader available" one-warning-per-
    process latch (issue #1554) must not leak its logged-once state
    across tests."""
    favourite_pilot._warned_live_no_trader = False
    yield
    favourite_pilot._warned_live_no_trader = False


# ---------------------------------------------------------------------------
# FAV_PILOT_MODE=off -- zero rows, zero behaviour change
# ---------------------------------------------------------------------------

class TestOffMode:
    def test_default_mode_is_off(self):
        db = _db()
        assert db.get_config("FAV_PILOT_MODE") == "off"

    def test_off_mode_writes_zero_rows(self):
        db = _db()
        snapshots = [_row("TICK-A", yes_ask=85, no_ask=15)]
        run_favourite_pilot(snapshots, db, poll_ts="2026-12-05T12:00:00+00:00")
        assert db.fav_pilot_decided_tickers() == set()

    def test_none_db_is_a_noop(self):
        # Must not raise even with no DB (isolation guarantee).
        run_favourite_pilot([_row("TICK-A", yes_ask=85, no_ask=15)], None)

    def test_empty_snapshots_is_a_noop(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="paper")
        run_favourite_pilot([], db, poll_ts="2026-12-05T12:00:00+00:00")
        assert db.fav_pilot_decided_tickers() == set()


# ---------------------------------------------------------------------------
# Paper-mode selection must match H4 Rule A when caps are unlimited
# ---------------------------------------------------------------------------

class TestPaperModeMatchesRuleA:
    def test_matches_select_first_qualifying_entries_across_polls(self):
        db = _db()
        _set(
            db,
            FAV_PILOT_MODE="paper",
            FAV_PILOT_MAX_PER_CITY_DAY=1000,
            FAV_PILOT_MAX_TRADES_PER_DAY=1000,
            FAV_PILOT_MAX_OPEN_EXPOSURE_USD=1_000_000,
        )

        # Three "polls" over time. Ticker B qualifies immediately; ticker A
        # only qualifies on poll 2 (poll 1's ask is outside the band);
        # ticker C qualifies on poll 3; ticker D never qualifies.
        polls = [
            [
                _row("TICK-A", station="KORD", yes_ask=50, no_ask=50, ts="2026-12-05T10:00:00+00:00"),
                _row("TICK-B", station="KMIA", yes_ask=88, no_ask=12, ts="2026-12-05T10:00:00+00:00"),
                _row("TICK-C", station="KATL", yes_ask=50, no_ask=50, ts="2026-12-05T10:00:00+00:00"),
                _row("TICK-D", station="KHOU", yes_ask=50, no_ask=50, ts="2026-12-05T10:00:00+00:00"),
            ],
            [
                _row("TICK-A", station="KORD", yes_ask=20, no_ask=81, ts="2026-12-05T11:00:00+00:00"),
                _row("TICK-B", station="KMIA", yes_ask=10, no_ask=90, ts="2026-12-05T11:00:00+00:00"),
                _row("TICK-C", station="KATL", yes_ask=50, no_ask=50, ts="2026-12-05T11:00:00+00:00"),
                _row("TICK-D", station="KHOU", yes_ask=50, no_ask=50, ts="2026-12-05T11:00:00+00:00"),
            ],
            [
                _row("TICK-A", station="KORD", yes_ask=15, no_ask=85, ts="2026-12-05T12:00:00+00:00"),
                _row("TICK-B", station="KMIA", yes_ask=10, no_ask=90, ts="2026-12-05T12:00:00+00:00"),
                _row("TICK-C", station="KATL", yes_ask=95, no_ask=5, ts="2026-12-05T12:00:00+00:00"),
                _row("TICK-D", station="KHOU", yes_ask=50, no_ask=50, ts="2026-12-05T12:00:00+00:00"),
            ],
        ]

        for poll in polls:
            run_favourite_pilot(poll, db, poll_ts=poll[0]["ts"])

        expected = {
            e["ticker"]: e
            for e in select_first_qualifying_entries(
                [row for poll in polls for row in poll], lo_cents=80, hi_cents=97,
            )
        }
        assert set(expected) == {"TICK-A", "TICK-B", "TICK-C"}
        assert "TICK-D" not in expected

        # TICK-D never qualifies on any poll, so it must never get a row at
        # all (see TestPaperModeNonQualifyingTickerNeverWritten).
        decided = db.fav_pilot_decided_tickers()
        assert decided == {"TICK-A", "TICK-B", "TICK-C"}

        all_rows = _all_fav_pilot_rows(db)
        assert all_rows["TICK-A"]["side"] == expected["TICK-A"]["side"]
        assert all_rows["TICK-A"]["quoted_ask_cents"] == expected["TICK-A"]["ask_cents"]
        assert all_rows["TICK-B"]["side"] == expected["TICK-B"]["side"]
        assert all_rows["TICK-B"]["quoted_ask_cents"] == expected["TICK-B"]["ask_cents"]
        assert all_rows["TICK-C"]["side"] == expected["TICK-C"]["side"]
        assert all_rows["TICK-C"]["quoted_ask_cents"] == expected["TICK-C"]["ask_cents"]


class TestPaperModeNonQualifyingTickerNeverWritten:
    def test_ticker_with_no_qualifying_poll_gets_no_row_at_all(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="paper")
        run_favourite_pilot([_row("TICK-D", yes_ask=50, no_ask=50)], db, poll_ts="2026-12-05T12:00:00+00:00")
        assert db.fav_pilot_decided_tickers() == set()


class TestPaperModeEnteredRowFields:
    def test_entered_row_has_correct_paper_fill_fields(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="paper", FAV_PILOT_STAKE_USD=5.0)
        run_favourite_pilot(
            [_row("TICK-A", station="KORD", market_date="2026-12-05", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-05T12:00:00+00:00",
        )
        rows = db.fav_pilot_unsettled_entered()
        assert len(rows) == 1
        row = rows[0]
        assert row["decision"] == "entered"
        assert row["side"] == "YES"
        assert row["quoted_ask_cents"] == 85
        assert row["status"] == "paper"
        assert row["mode"] == "paper"
        assert row["token_id"] == "TICK-A-yes-tok"
        assert row["market_date"] == "2026-12-05"
        assert row["stake_usd"] == pytest.approx(5.0)
        p = 0.85
        expected_contracts = 5.0 / p
        assert row["requested_contracts"] == pytest.approx(expected_contracts)
        assert row["filled_contracts"] == pytest.approx(expected_contracts)
        assert row["avg_fill_price_cents"] == 85
        expected_fee = expected_contracts * fee_fraction(p)
        assert row["fee_usd"] == pytest.approx(expected_fee)

    def test_both_sides_qualify_takes_higher_ask(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="paper")
        # Geometrically unusual (yes_ask+no_ask should sum to ~100) but the
        # rule handles it defensively, same as select_first_qualifying_entries.
        run_favourite_pilot([_row("TICK-X", yes_ask=81, no_ask=90)], db, poll_ts="2026-12-05T12:00:00+00:00")
        rows = db.fav_pilot_unsettled_entered()
        assert rows[0]["side"] == "NO"
        assert rows[0]["quoted_ask_cents"] == 90


# ---------------------------------------------------------------------------
# Caps, checked in order: cap_city_day -> cap_daily -> cap_exposure
# ---------------------------------------------------------------------------

class TestCapCityDay:
    def test_second_entry_same_city_day_is_skipped(self):
        db = _db()
        _set(
            db, FAV_PILOT_MODE="paper", FAV_PILOT_MAX_PER_CITY_DAY=1,
            FAV_PILOT_MAX_TRADES_PER_DAY=1000, FAV_PILOT_MAX_OPEN_EXPOSURE_USD=1_000_000,
        )
        rows = [
            _row("TICK-1", station="KORD", market_date="2026-12-05", yes_ask=85, no_ask=15),
            _row("TICK-2", station="KORD", market_date="2026-12-05", yes_ask=86, no_ask=14),
        ]
        run_favourite_pilot(rows, db, poll_ts="2026-12-05T12:00:00+00:00")

        all_rows = _all_fav_pilot_rows(db)
        assert all_rows["TICK-1"]["decision"] == "entered"
        assert all_rows["TICK-2"]["decision"] == "skipped"
        assert all_rows["TICK-2"]["skip_reason"] == "cap_city_day"

    def test_skipped_market_is_never_entered_later(self):
        db = _db()
        _set(
            db, FAV_PILOT_MODE="paper", FAV_PILOT_MAX_PER_CITY_DAY=1,
            FAV_PILOT_MAX_TRADES_PER_DAY=1000, FAV_PILOT_MAX_OPEN_EXPOSURE_USD=1_000_000,
        )
        run_favourite_pilot(
            [_row("TICK-1", station="KORD", market_date="2026-12-05", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-05T12:00:00+00:00",
        )
        run_favourite_pilot(
            [_row("TICK-2", station="KORD", market_date="2026-12-05", yes_ask=86, no_ask=14)],
            db, poll_ts="2026-12-05T12:05:00+00:00",
        )
        # A later poll that re-presents TICK-2 (still qualifying) must not
        # re-decide it -- it was already decided (skipped) above.
        run_favourite_pilot(
            [_row("TICK-2", station="KORD", market_date="2026-12-05", yes_ask=87, no_ask=13)],
            db, poll_ts="2026-12-05T12:10:00+00:00",
        )
        all_rows = _all_fav_pilot_rows(db)
        assert all_rows["TICK-2"]["decision"] == "skipped"
        assert all_rows["TICK-2"]["quoted_ask_cents"] == 86  # from the FIRST qualifying poll, not the third


class TestCapDaily:
    def test_second_entry_same_day_different_city_is_skipped(self):
        db = _db()
        _set(
            db, FAV_PILOT_MODE="paper", FAV_PILOT_MAX_PER_CITY_DAY=1000,
            FAV_PILOT_MAX_TRADES_PER_DAY=1, FAV_PILOT_MAX_OPEN_EXPOSURE_USD=1_000_000,
        )
        rows = [
            _row("TICK-1", station="KORD", market_date="2026-12-05", yes_ask=85, no_ask=15),
            _row("TICK-2", station="KMIA", market_date="2026-12-05", yes_ask=86, no_ask=14),
        ]
        run_favourite_pilot(rows, db, poll_ts="2026-12-05T12:00:00+00:00")
        all_rows = _all_fav_pilot_rows(db)
        assert all_rows["TICK-1"]["decision"] == "entered"
        assert all_rows["TICK-2"]["decision"] == "skipped"
        assert all_rows["TICK-2"]["skip_reason"] == "cap_daily"


class TestCapExposure:
    def test_second_entry_over_exposure_cap_is_skipped(self):
        db = _db()
        _set(
            db, FAV_PILOT_MODE="paper", FAV_PILOT_STAKE_USD=5.0,
            FAV_PILOT_MAX_PER_CITY_DAY=1000, FAV_PILOT_MAX_TRADES_PER_DAY=1000,
            FAV_PILOT_MAX_OPEN_EXPOSURE_USD=8.0,
        )
        rows = [
            _row("TICK-1", station="KORD", market_date="2026-12-05", yes_ask=85, no_ask=15),
            _row("TICK-2", station="KMIA", market_date="2026-12-05", yes_ask=86, no_ask=14),
        ]
        run_favourite_pilot(rows, db, poll_ts="2026-12-05T12:00:00+00:00")
        all_rows = _all_fav_pilot_rows(db)
        assert all_rows["TICK-1"]["decision"] == "entered"  # 0 + 5 <= 8
        assert all_rows["TICK-2"]["decision"] == "skipped"  # 5 + 5 > 8
        assert all_rows["TICK-2"]["skip_reason"] == "cap_exposure"

    def test_settled_entries_free_up_exposure(self):
        db = _db()
        _set(
            db, FAV_PILOT_MODE="paper", FAV_PILOT_STAKE_USD=5.0,
            FAV_PILOT_MAX_PER_CITY_DAY=1000, FAV_PILOT_MAX_TRADES_PER_DAY=1000,
            FAV_PILOT_MAX_OPEN_EXPOSURE_USD=8.0,
        )
        run_favourite_pilot(
            [_row("TICK-1", station="KORD", market_date="2026-12-05", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-05T12:00:00+00:00",
        )
        row = db.fav_pilot_unsettled_entered()[0]
        db.fav_pilot_settle_order(
            row["id"], resolved_yes=True, won=True, pnl_usd=1.0,
            settled_at=datetime.now(timezone.utc).isoformat(),
        )
        # Exposure is now freed -- a second entry should succeed.
        run_favourite_pilot(
            [_row("TICK-2", station="KMIA", market_date="2026-12-05", yes_ask=86, no_ask=14)],
            db, poll_ts="2026-12-05T12:05:00+00:00",
        )
        all_rows = _all_fav_pilot_rows(db)
        assert all_rows["TICK-2"]["decision"] == "entered"


# ---------------------------------------------------------------------------
# FAV_PILOT_MODE=live with NO live_trader available -- behaves like off
# (issue #1554: live mode only actually places orders when the bot process
# itself is running with --live; see test_favourite_pilot_live.py for the
# "a live_trader IS available" behaviour).
# ---------------------------------------------------------------------------

class TestLiveMode:
    def test_live_mode_writes_zero_rows(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live")
        run_favourite_pilot([_row("TICK-A", yes_ask=85, no_ask=15)], db, poll_ts="2026-12-05T12:00:00+00:00")
        assert db.fav_pilot_decided_tickers() == set()

    def test_live_mode_never_calls_a_live_trader_when_none_is_passed(self):
        """No live_trader argument (the default) -- FAV_PILOT_MODE=live must
        still behave exactly like off: zero rows, and a mocked
        LiveTrader-shaped object that was never even passed in is (trivially)
        never touched."""
        db = _db()
        _set(db, FAV_PILOT_MODE="live")
        mock_live_trader = MagicMock()
        mock_live_trader.place_order = MagicMock()

        run_favourite_pilot([_row("TICK-A", yes_ask=85, no_ask=15)], db, poll_ts="2026-12-05T12:00:00+00:00")

        mock_live_trader.place_order.assert_not_called()
        assert db.fav_pilot_decided_tickers() == set()

    def test_live_mode_logs_warning_once(self, caplog):
        import logging
        db = _db()
        _set(db, FAV_PILOT_MODE="live")
        with caplog.at_level(logging.WARNING, logger="src.strategy.favourite_pilot"):
            run_favourite_pilot([_row("TICK-A", yes_ask=85, no_ask=15)], db, poll_ts="t1")
            run_favourite_pilot([_row("TICK-B", yes_ask=85, no_ask=15)], db, poll_ts="t2")
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1


# ---------------------------------------------------------------------------
# Isolation: run_favourite_pilot never raises
# ---------------------------------------------------------------------------

class TestIsolation:
    def test_exception_in_get_live_config_is_swallowed(self):
        db = _db()
        with patch("src.strategy.favourite_pilot.get_live_config", side_effect=RuntimeError("boom")):
            run_favourite_pilot([_row("TICK-A", yes_ask=85, no_ask=15)], db, poll_ts="t1")
        # Must not raise, and must not have written anything.
        assert db.fav_pilot_decided_tickers() == set()

    def test_exception_mid_loop_is_swallowed(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="paper")
        with patch.object(db, "fav_pilot_entries_count_city_day", side_effect=RuntimeError("boom")):
            run_favourite_pilot([_row("TICK-A", yes_ask=85, no_ask=15)], db, poll_ts="t1")


# ---------------------------------------------------------------------------
# settle_pilot_orders: win / loss / still-unresolved / idempotent
# ---------------------------------------------------------------------------

class TestSettlePilotOrders:
    def _insert_entered(self, db, ticker, side, ask_cents=85, stake_usd=5.0):
        p = ask_cents / 100.0
        contracts = stake_usd / p
        fee_usd = contracts * fee_fraction(p)
        db.insert_fav_pilot_order(
            decided_at="2026-12-04T12:00:00+00:00",
            station="KORD",
            ticker=ticker,
            market_date="2026-12-04",
            side=side,
            quoted_ask_cents=ask_cents,
            mode="paper",
            decision="entered",
            stake_usd=stake_usd,
            requested_contracts=contracts,
            status="paper",
            filled_contracts=contracts,
            avg_fill_price_cents=ask_cents,
            fee_usd=fee_usd,
        )
        return contracts, fee_usd

    def test_settle_win_loss_and_pending(self):
        db = _db()
        win_contracts, win_fee = self._insert_entered(db, "TICK-WIN", "YES", ask_cents=85)
        loss_contracts, loss_fee = self._insert_entered(db, "TICK-LOSS", "YES", ask_cents=85)
        no_win_contracts, no_win_fee = self._insert_entered(db, "TICK-NO-WIN", "NO", ask_cents=90)
        self._insert_entered(db, "TICK-PENDING", "YES", ask_cents=85)

        with patch(
            "src.strategy.favourite_pilot.load_outcomes",
            return_value={"TICK-WIN": True, "TICK-LOSS": False, "TICK-NO-WIN": False},
        ):
            summary = settle_pilot_orders(db)

        assert summary == {"settled": 3, "pending": 1}

        rows = {
            r["ticker"]: r
            for r in (
                dict(zip(
                    [d[0] for d in db._conn.execute("SELECT * FROM fav_pilot_orders").description],
                    raw,
                ))
                for raw in db._conn.execute("SELECT * FROM fav_pilot_orders")
            )
        }

        win = rows["TICK-WIN"]
        assert win["won"] == 1
        assert win["resolved_yes"] == 1
        assert win["settled_at"] is not None
        expected_win_pnl = win_contracts * 1.0 - win_contracts * 0.85 - win_fee
        assert win["pnl_usd"] == pytest.approx(expected_win_pnl)

        loss = rows["TICK-LOSS"]
        assert loss["won"] == 0
        assert loss["resolved_yes"] == 0
        expected_loss_pnl = -loss_contracts * 0.85 - loss_fee
        assert loss["pnl_usd"] == pytest.approx(expected_loss_pnl)

        no_win = rows["TICK-NO-WIN"]
        assert no_win["won"] == 1  # NO side, market resolved NO (resolved_yes=False)
        expected_no_pnl = no_win_contracts * 1.0 - no_win_contracts * 0.90 - no_win_fee
        assert no_win["pnl_usd"] == pytest.approx(expected_no_pnl)

        pending = rows["TICK-PENDING"]
        assert pending["settled_at"] is None
        assert pending["won"] is None

    def test_settle_is_idempotent(self):
        db = _db()
        self._insert_entered(db, "TICK-WIN", "YES", ask_cents=85)

        with patch(
            "src.strategy.favourite_pilot.load_outcomes",
            return_value={"TICK-WIN": True},
        ):
            first = settle_pilot_orders(db)
            second = settle_pilot_orders(db)

        assert first == {"settled": 1, "pending": 0}
        assert second == {"settled": 0, "pending": 0}  # already settled -- no longer "unsettled entered"

    def test_settle_with_no_db_is_a_noop(self):
        assert settle_pilot_orders(None) == {"settled": 0, "pending": 0}

    def test_settle_with_no_unsettled_rows_is_a_noop(self):
        db = _db()
        with patch("src.strategy.favourite_pilot.load_outcomes") as mock_load:
            summary = settle_pilot_orders(db)
        assert summary == {"settled": 0, "pending": 0}
        mock_load.assert_not_called()


# ---------------------------------------------------------------------------
# Hourly settle + direct Gamma outcome fetch (issue #1567)
# ---------------------------------------------------------------------------

def _insert_entered_order(db, ticker, side="YES", ask_cents=85, stake_usd=5.0, market_date="2026-12-04"):
    """Standalone counterpart of TestSettlePilotOrders._insert_entered, for
    the hourly-settle/Gamma-fetch test classes below."""
    p = ask_cents / 100.0
    contracts = stake_usd / p
    fee_usd = contracts * fee_fraction(p)
    db.insert_fav_pilot_order(
        decided_at="2026-12-04T12:00:00+00:00",
        station="KORD",
        ticker=ticker,
        market_date=market_date,
        side=side,
        quoted_ask_cents=ask_cents,
        mode="paper",
        decision="entered",
        stake_usd=stake_usd,
        requested_contracts=contracts,
        status="paper",
        filled_contracts=contracts,
        avg_fill_price_cents=ask_cents,
        fee_usd=fee_usd,
    )
    return contracts, fee_usd


def _mock_gamma_response(markets):
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = markets
    return resp


class TestParseStrictGammaOutcome:
    def test_list_form_yes(self):
        assert _parse_strict_gamma_outcome(["1", "0"]) is True

    def test_list_form_no(self):
        assert _parse_strict_gamma_outcome(["0", "1"]) is False

    def test_string_form_yes(self):
        # Required test (PM amendment, point 8): outcomePrices arrives from
        # Gamma as a JSON-encoded STRING, not a list.
        assert _parse_strict_gamma_outcome('["1", "0"]') is True

    def test_string_form_no(self):
        assert _parse_strict_gamma_outcome('["0", "1"]') is False

    def test_fractional_prices_are_unresolved(self):
        assert _parse_strict_gamma_outcome(["0.97", "0.03"]) is None

    def test_missing_field_is_unresolved(self):
        assert _parse_strict_gamma_outcome(None) is None

    def test_malformed_string_is_unresolved(self):
        assert _parse_strict_gamma_outcome("not json") is None

    def test_wrong_length_is_unresolved(self):
        assert _parse_strict_gamma_outcome(["1"]) is None


class TestFetchGammaOutcomesBatch:
    def test_final_yes_list_form_settles_as_yes(self):
        markets = [{"conditionId": "TICK-A", "closed": True, "outcomePrices": ["1", "0"]}]
        with patch("src.strategy.favourite_pilot.fetch", return_value=_mock_gamma_response(markets)):
            out = _fetch_gamma_outcomes_batch({"TICK-A"})
        assert out == {"TICK-A": True}

    def test_final_no_settles_as_no(self):
        markets = [{"conditionId": "TICK-B", "closed": True, "outcomePrices": ["0", "1"]}]
        with patch("src.strategy.favourite_pilot.fetch", return_value=_mock_gamma_response(markets)):
            out = _fetch_gamma_outcomes_batch({"TICK-B"})
        assert out == {"TICK-B": False}

    def test_string_outcome_prices_settles_as_yes(self):
        # Required test (PM amendment, point 8): outcomePrices as the
        # literal JSON string '["1", "0"]', not a list.
        markets = [{"conditionId": "TICK-STR", "closed": True, "outcomePrices": '["1", "0"]'}]
        with patch("src.strategy.favourite_pilot.fetch", return_value=_mock_gamma_response(markets)):
            out = _fetch_gamma_outcomes_batch({"TICK-STR"})
        assert out == {"TICK-STR": True}

    def test_closed_market_with_fractional_prices_stays_unsettled(self):
        markets = [{"conditionId": "TICK-C", "closed": True, "outcomePrices": ["0.62", "0.38"]}]
        with patch("src.strategy.favourite_pilot.fetch", return_value=_mock_gamma_response(markets)):
            out = _fetch_gamma_outcomes_batch({"TICK-C"})
        assert out == {}

    def test_market_present_but_not_closed_stays_unsettled(self):
        markets = [{"conditionId": "TICK-D", "closed": False, "outcomePrices": ["1", "0"]}]
        with patch("src.strategy.favourite_pilot.fetch", return_value=_mock_gamma_response(markets)):
            out = _fetch_gamma_outcomes_batch({"TICK-D"})
        assert out == {}

    def test_http_error_skips_without_raising(self):
        with patch("src.strategy.favourite_pilot.fetch", side_effect=RuntimeError("network down")):
            out = _fetch_gamma_outcomes_batch({"TICK-E"})  # must not raise
        assert out == {}

    def test_batching_splits_more_than_40_ids_into_multiple_requests(self):
        tickers = {f"TICK-{i}" for i in range(45)}
        with patch(
            "src.strategy.favourite_pilot.fetch", return_value=_mock_gamma_response([]),
        ) as mock_fetch:
            _fetch_gamma_outcomes_batch(tickers)
        assert mock_fetch.call_count == 2
        first_url = mock_fetch.call_args_list[0].args[0]
        second_url = mock_fetch.call_args_list[1].args[0]
        assert first_url.count("condition_ids=") == 40
        assert second_url.count("condition_ids=") == 5


class TestSettlePilotOrdersFetchGammaLive:
    def test_gamma_resolves_and_load_outcomes_fills_the_rest(self):
        db = _db()
        _insert_entered_order(db, "TICK-GAMMA", "YES", ask_cents=85)
        _insert_entered_order(db, "TICK-DB", "YES", ask_cents=85)

        markets = [{"conditionId": "TICK-GAMMA", "closed": True, "outcomePrices": ["1", "0"]}]
        with (
            patch("src.strategy.favourite_pilot.fetch", return_value=_mock_gamma_response(markets)),
            patch(
                "src.strategy.favourite_pilot.load_outcomes",
                return_value={"TICK-DB": False},
            ) as mock_load,
        ):
            summary = settle_pilot_orders(db, fetch_gamma_live=True)

        assert summary == {"settled": 2, "pending": 0}
        # load_outcomes is only consulted for the ticker Gamma did NOT settle.
        mock_load.assert_called_once()
        (missing_arg,), _ = mock_load.call_args
        assert missing_arg == {"TICK-DB"}

    def test_default_never_calls_gamma(self):
        """fetch_gamma_live defaults to False -- the daily settle job's
        behaviour (and network footprint) is unchanged."""
        db = _db()
        _insert_entered_order(db, "TICK-WIN", "YES", ask_cents=85)
        with (
            patch("src.strategy.favourite_pilot.fetch") as mock_fetch,
            patch("src.strategy.favourite_pilot.load_outcomes", return_value={"TICK-WIN": True}),
        ):
            settle_pilot_orders(db)
        mock_fetch.assert_not_called()


class TestMaybeSettlePilotOrdersHourly:
    def test_at_most_one_settle_run_per_hour(self):
        db = _db()
        clock = iter([0.0, 1800.0, 3599.9, 5000.0, 5500.0])

        def fake_now():
            return next(clock)

        with patch(
            "src.strategy.favourite_pilot.settle_pilot_orders",
            return_value={"settled": 0, "pending": 0},
        ) as mock_settle:
            maybe_settle_pilot_orders_hourly(db, now_fn=fake_now)  # t=0 -> first run, no prior guard
            maybe_settle_pilot_orders_hourly(db, now_fn=fake_now)  # t=1800 -> within the hour, guarded
            maybe_settle_pilot_orders_hourly(db, now_fn=fake_now)  # t=3599.9 -> still within the hour, guarded
            maybe_settle_pilot_orders_hourly(db, now_fn=fake_now)  # t=5000 -> >1h since the first run, runs again
            maybe_settle_pilot_orders_hourly(db, now_fn=fake_now)  # t=5500 -> within the hour since t=5000, guarded

        assert mock_settle.call_count == 2

    def test_calls_settle_pilot_orders_with_fetch_gamma_live_true(self):
        db = _db()
        with patch(
            "src.strategy.favourite_pilot.settle_pilot_orders",
            return_value={"settled": 1, "pending": 0},
        ) as mock_settle:
            result = maybe_settle_pilot_orders_hourly(db, now_fn=lambda: 0.0)
        assert result == {"settled": 1, "pending": 0}
        _, kwargs = mock_settle.call_args
        assert kwargs["fetch_gamma_live"] is True

    def test_no_db_is_a_noop(self):
        assert maybe_settle_pilot_orders_hourly(None, now_fn=lambda: 0.0) is None

    def test_never_raises_when_settle_pilot_orders_fails(self):
        db = _db()
        with patch(
            "src.strategy.favourite_pilot.settle_pilot_orders",
            side_effect=RuntimeError("boom"),
        ):
            result = maybe_settle_pilot_orders_hourly(db, now_fn=lambda: 123456.0)
        assert result is None

    @pytest.fixture(autouse=True)
    def _reset_guard_state(self):
        """The guard is a module-level timestamp -- reset it around every
        test in this class so test order never matters."""
        favourite_pilot._last_hourly_settle_monotonic = None
        yield
        favourite_pilot._last_hourly_settle_monotonic = None


# ---------------------------------------------------------------------------
# No change to trades/open_positions/scan_decisions
# ---------------------------------------------------------------------------

class TestNoOtherTableTouched:
    def test_paper_mode_never_writes_trades_or_open_positions(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="paper")
        run_favourite_pilot(
            [_row("TICK-A", station="KORD", market_date="2026-12-05", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-05T12:00:00+00:00",
        )
        assert db._conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
        assert db._conn.execute("SELECT COUNT(*) FROM open_positions").fetchone()[0] == 0
        assert db._conn.execute("SELECT COUNT(*) FROM scan_decisions").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Health report (issue #1555, epic #1558)
# ---------------------------------------------------------------------------

def _snap(ticker, station="KORD", market_date="2026-12-01", ts="2026-12-01T01:00:00+00:00",
          yes_ask=90, no_ask=10):
    return {
        "ticker": ticker, "station": station, "date": market_date,
        "yes_ask": yes_ask, "no_ask": no_ask, "ts": ts, "direction": "high",
        "bracket_low": 80.0, "bracket_high": 82.0, "is_next_day": 0,
    }


class TestReplayH4WithCaps:
    def test_cap_city_day_skips_second_entry_same_station_date(self):
        from src.strategy.favourite_pilot import _replay_h4_with_caps
        snaps = [
            _snap("A", station="KORD", ts="2026-12-01T01:00:00+00:00"),
            _snap("B", station="KORD", ts="2026-12-01T02:00:00+00:00"),
        ]
        entered = _replay_h4_with_caps(
            snaps, lo_cents=80, hi_cents=97, stake_usd=5.0,
            max_per_city_day=1, max_per_day=1000, max_open_exposure=1_000_000,
        )
        assert [e["ticker"] for e in entered] == ["A"]

    def test_cap_daily_skips_third_entry_same_day_different_station(self):
        from src.strategy.favourite_pilot import _replay_h4_with_caps
        snaps = [
            _snap("A", station="KORD", ts="2026-12-01T01:00:00+00:00"),
            _snap("B", station="KMIA", ts="2026-12-01T02:00:00+00:00"),
            _snap("C", station="KHOU", ts="2026-12-01T03:00:00+00:00"),
        ]
        entered = _replay_h4_with_caps(
            snaps, lo_cents=80, hi_cents=97, stake_usd=5.0,
            max_per_city_day=1000, max_per_day=2, max_open_exposure=1_000_000,
        )
        assert [e["ticker"] for e in entered] == ["A", "B"]

    def test_cap_exposure_skips_over_cap_entry(self):
        from src.strategy.favourite_pilot import _replay_h4_with_caps
        snaps = [
            _snap("A", station="KORD", ts="2026-12-01T01:00:00+00:00"),
            _snap("B", station="KMIA", ts="2026-12-01T02:00:00+00:00"),
        ]
        entered = _replay_h4_with_caps(
            snaps, lo_cents=80, hi_cents=97, stake_usd=5.0,
            max_per_city_day=1000, max_per_day=1000, max_open_exposure=8.0,
        )
        assert [e["ticker"] for e in entered] == ["A"]  # 0+5<=8, then 5+5>8

    def test_exposure_clears_the_day_after_market_date(self):
        """A position settling on market_date clears the day after -- a
        later entry on a subsequent day must see it as closed, not open."""
        from src.strategy.favourite_pilot import _replay_h4_with_caps
        snaps = [
            _snap("A", station="KORD", market_date="2026-12-01", ts="2026-12-01T01:00:00+00:00"),
            _snap("B", station="KMIA", market_date="2026-12-02", ts="2026-12-02T01:00:00+00:00"),
        ]
        entered = _replay_h4_with_caps(
            snaps, lo_cents=80, hi_cents=97, stake_usd=5.0,
            max_per_city_day=1000, max_per_day=1000, max_open_exposure=8.0,
        )
        # A's exposure cleared before B's decision date (2026-12-02 > clears_on
        # 2026-12-02) -- so B is NOT blocked, unlike the same-day case above.
        assert [e["ticker"] for e in entered] == ["A", "B"]

    def test_chronological_order_not_input_order_decides_caps(self):
        from src.strategy.favourite_pilot import _replay_h4_with_caps
        # B's snapshot row comes first in the list but has a LATER ts --
        # the earlier-ts entry (A) must be the one that claims the
        # city-day slot, regardless of list order.
        snaps = [
            _snap("B", station="KORD", ts="2026-12-01T05:00:00+00:00"),
            _snap("A", station="KORD", ts="2026-12-01T01:00:00+00:00"),
        ]
        entered = _replay_h4_with_caps(
            snaps, lo_cents=80, hi_cents=97, stake_usd=5.0,
            max_per_city_day=1, max_per_day=1000, max_open_exposure=1_000_000,
        )
        assert [e["ticker"] for e in entered] == ["A"]

    def test_non_qualifying_row_is_never_entered(self):
        from src.strategy.favourite_pilot import _replay_h4_with_caps
        snaps = [_snap("A", yes_ask=50, no_ask=50)]
        entered = _replay_h4_with_caps(
            snaps, lo_cents=80, hi_cents=97, stake_usd=5.0,
            max_per_city_day=1000, max_per_day=1000, max_open_exposure=1_000_000,
        )
        assert entered == []


class TestComputeH4Benchmark:
    def test_benchmark_scores_capped_entries_against_known_outcomes(self, tmp_path):
        from src.strategy.favourite_pilot import compute_h4_benchmark

        base = tmp_path / "snapshots.jsonl"
        with open(base, "w") as f:
            for row in [
                _snap("A", station="KORD", market_date="2026-12-01", ts="2026-12-01T01:00:00+00:00"),
                _snap("B", station="KORD", market_date="2026-12-01", ts="2026-12-01T02:00:00+00:00"),  # capped
                _snap("C", station="KMIA", market_date="2026-12-01", ts="2026-12-01T03:00:00+00:00"),
            ]:
                f.write(f"{__import__('json').dumps(row)}\n")

        db = _db()
        _set(
            db, FAV_PILOT_MODE="paper", FAV_PILOT_STAKE_USD=5.0,
            FAV_PILOT_MAX_PER_CITY_DAY=1, FAV_PILOT_MAX_TRADES_PER_DAY=1000,
            FAV_PILOT_MAX_OPEN_EXPOSURE_USD=1_000_000,
        )

        with patch(
            "src.strategy.favourite_pilot.load_outcomes",
            return_value={"A": True, "C": False},
        ):
            result = compute_h4_benchmark(
                db, window_start="2026-12-01T00:00:00+00:00", snapshot_base=base,
            )

        # B was capped out (same city-day as A) and never reaches outcome
        # resolution at all -- only A and C are scored.
        assert result["n_entered"] == 2
        assert result["n"] == 2
        assert result["mean_roi"] is not None
        assert result["cum_pnl_per_stake"] is not None

    def test_benchmark_with_no_qualifying_entries_is_graceful(self, tmp_path):
        from src.strategy.favourite_pilot import compute_h4_benchmark
        base = tmp_path / "snapshots.jsonl"
        base.write_text("")
        db = _db()
        _set(db, FAV_PILOT_MODE="paper")
        result = compute_h4_benchmark(db, window_start="2026-12-01T00:00:00+00:00", snapshot_base=base)
        assert result == {
            "n_entered": 0, "n": 0, "mean_roi": None,
            "ci_lo": None, "ci_hi": None, "p5": None, "cum_pnl_per_stake": 0,
        }


class TestFavPilotBenchmarkTable:
    def test_upsert_is_idempotent_per_date_mode(self):
        db = _db()
        db.upsert_fav_pilot_benchmark(date="2026-12-01", mode="paper", n=5, mean_roi=0.01, cum_pnl_per_stake=0.25)
        db.upsert_fav_pilot_benchmark(date="2026-12-01", mode="paper", n=9, mean_roi=0.02, cum_pnl_per_stake=0.9)
        rows = db.fav_pilot_benchmark_rows(mode="paper")
        assert len(rows) == 1
        assert rows[0]["n"] == 9
        assert rows[0]["mean_roi"] == pytest.approx(0.02)

    def test_paper_and_live_rows_for_same_date_coexist(self):
        db = _db()
        db.upsert_fav_pilot_benchmark(date="2026-12-01", mode="paper", n=1, mean_roi=0.0, cum_pnl_per_stake=0.0)
        db.upsert_fav_pilot_benchmark(date="2026-12-01", mode="live", n=2, mean_roi=0.1, cum_pnl_per_stake=1.0)
        assert len(db.fav_pilot_benchmark_rows()) == 2

    def test_invalid_mode_rejected(self):
        db = _db()
        with pytest.raises(ValueError):
            db.upsert_fav_pilot_benchmark(date="2026-12-01", mode="bogus", n=1, mean_roi=None, cum_pnl_per_stake=None)


class TestConfigUpdatedAt:
    def test_returns_updated_at_for_existing_key(self):
        db = _db()
        db.set_config("FAV_PILOT_MODE", "paper")
        assert db.get_config_updated_at("FAV_PILOT_MODE") is not None

    def test_returns_none_for_missing_key(self):
        db = Database(":memory:")  # no seed_config -- bot_config is empty
        assert db.get_config_updated_at("NOPE") is None


# ---------------------------------------------------------------------------
# section() -- daily_health_report.py adapter
# ---------------------------------------------------------------------------

class TestSectionAdapter:
    def test_empty_table_renders_without_error(self):
        from src.strategy.favourite_pilot import section
        db = _db()
        lines, flags = section(db, datetime.now(timezone.utc))
        assert flags == {}
        text = "\n".join(lines)
        assert "Favourite pilot (H4)" in text
        assert "decided=0 entered=0 skipped=0" in text
        assert "n/a -- pilot is off" in text

    def test_paper_only_data_renders_money_and_benchmark(self, monkeypatch):
        from src.strategy.favourite_pilot import section
        db = _db()
        _set(db, FAV_PILOT_MODE="paper", FAV_PILOT_STAKE_USD=5.0)
        run_favourite_pilot(
            [_row("TICK-A", station="KORD", market_date="2026-12-05", yes_ask=85, no_ask=15)],
            db, poll_ts="2026-12-05T12:00:00+00:00",
        )
        row = db.fav_pilot_unsettled_entered()[0]
        db.fav_pilot_settle_order(
            row["id"], resolved_yes=True, won=True, pnl_usd=0.5,
            settled_at=datetime.now(timezone.utc).isoformat(),
        )
        monkeypatch.setattr(
            "src.strategy.favourite_pilot.compute_h4_benchmark",
            lambda *a, **kw: {
                "n_entered": 1, "n": 1, "mean_roi": 0.01,
                "ci_lo": None, "ci_hi": None, "p5": None, "cum_pnl_per_stake": 0.05,
            },
        )
        lines, flags = section(db, datetime.now(timezone.utc))
        text = "\n".join(lines)
        assert "paper: realized +$0.50" in text
        assert "live: no settled entries yet" in text
        assert "n/a -- live execution ships in #1554" in text
        assert "Benchmark (paper window" in text
        # The mocked benchmark must have been persisted.
        rows = db.fav_pilot_benchmark_rows(mode="paper")
        assert len(rows) == 1
        assert rows[0]["n"] == 1

    def test_mixed_paper_and_live_data_renders_both(self):
        from src.strategy.favourite_pilot import section
        db = _db()
        _set(db, FAV_PILOT_MODE="paper")
        # paper, settled
        db.insert_fav_pilot_order(
            decided_at="2026-12-04T12:00:00+00:00", station="KORD", ticker="P1",
            market_date="2026-12-04", side="YES", quoted_ask_cents=85, mode="paper",
            decision="entered", stake_usd=5.0, requested_contracts=5.88,
            status="paper", filled_contracts=5.88, avg_fill_price_cents=85, fee_usd=0.05,
        )
        p1 = db.fav_pilot_unsettled_entered()[0]
        db.fav_pilot_settle_order(
            p1["id"], resolved_yes=True, won=True, pnl_usd=0.8,
            settled_at=datetime.now(timezone.utc).isoformat(),
        )
        # live, filled -- written directly (the engine itself never writes
        # mode='live' rows yet -- #1554), to exercise the live fill-quality
        # rendering path ahead of that issue landing.
        db.insert_fav_pilot_order(
            decided_at="2026-12-04T13:00:00+00:00", station="KMIA", ticker="L1",
            market_date="2026-12-04", side="YES", quoted_ask_cents=90, mode="live",
            decision="entered", stake_usd=5.0, requested_contracts=5.55,
            status="filled", filled_contracts=5.55, avg_fill_price_cents=91, fee_usd=0.05,
        )
        l1 = db.fav_pilot_unsettled_entered()
        l1_row = [r for r in l1 if r["ticker"] == "L1"][0]
        db.fav_pilot_settle_order(
            l1_row["id"], resolved_yes=False, won=False, pnl_usd=-0.5,
            settled_at=datetime.now(timezone.utc).isoformat(),
        )

        lines, flags = section(db, datetime.now(timezone.utc))
        text = "\n".join(lines)
        assert "paper: realized +$0.80" in text
        assert "live: realized -$0.50" in text
        assert "Fill rate: +100.00% (1 live entries)" in text
        assert "Slippage: mean +1.00c" in text

    def test_section_degrades_gracefully_on_error(self, monkeypatch):
        from src.strategy.favourite_pilot import section
        db = _db()

        def _boom(*a, **kw):
            raise RuntimeError("boom")

        monkeypatch.setattr("src.strategy.favourite_pilot.get_live_config", _boom)
        lines, flags = section(db, datetime.now(timezone.utc))
        assert flags == {}
        assert any("unavailable" in line for line in lines)

    def test_section_never_raises_with_none_db(self):
        from src.strategy.favourite_pilot import section
        # Not a supported call pattern (db=None breaks almost every query),
        # but the outer try/except must still degrade gracefully rather
        # than propagate.
        lines, flags = section(None, datetime.now(timezone.utc))
        assert flags == {}
        assert any("unavailable" in line for line in lines)


class TestDailyHealthReportWiring:
    def test_adapter_is_imported_and_callable(self, monkeypatch):
        from src.scripts import daily_health_report

        called = {}

        def _fake_section(db, today):
            called["ok"] = True
            return (["Favourite pilot (H4)", "-" * 50, ""], {})

        monkeypatch.setattr(daily_health_report, "_build_favourite_pilot_status", _fake_section)
        db = _db()
        body = daily_health_report.build_report(db)
        assert called.get("ok") is True
        assert "Favourite pilot (H4)" in body

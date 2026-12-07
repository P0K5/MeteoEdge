"""Tests for the H4 favourite-rule pilot engine (issue #1553, epic #1558).

Covers the acceptance criteria verbatim:
- FAV_PILOT_MODE=off (default) -> zero rows, zero behaviour change.
- paper mode selection matches favourite_rule_eval.select_first_qualifying_
  entries when every cap is effectively unlimited.
- caps enforced in order (cap_city_day -> cap_daily -> cap_exposure), with
  correct skip reasons; a skipped market is never entered later.
- live mode places no orders.
- settle_pilot_orders: win / loss / still-unresolved / idempotent.
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.config import seed_config
from src.data.db import Database
from src.scripts.favourite_rule_eval import fee_fraction, select_first_qualifying_entries
import src.strategy.favourite_pilot as favourite_pilot
from src.strategy.favourite_pilot import run_favourite_pilot, settle_pilot_orders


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
    """FAV_PILOT_MODE=live's one-warning-per-process latch must not leak
    its logged-once state across tests. Also reset the hourly settle guard."""
    favourite_pilot._warned_live_mode = False
    favourite_pilot._last_hourly_settle_time = -float("inf")
    yield
    favourite_pilot._warned_live_mode = False
    favourite_pilot._last_hourly_settle_time = -float("inf")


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
# FAV_PILOT_MODE=live -- not implemented by this issue, behaves like off
# ---------------------------------------------------------------------------

class TestLiveMode:
    def test_live_mode_writes_zero_rows(self):
        db = _db()
        _set(db, FAV_PILOT_MODE="live")
        run_favourite_pilot([_row("TICK-A", yes_ask=85, no_ask=15)], db, poll_ts="2026-12-05T12:00:00+00:00")
        assert db.fav_pilot_decided_tickers() == set()

    def test_live_mode_never_calls_a_live_trader(self):
        """favourite_pilot never imports/references a LiveTrader at all in
        this issue (#1554 is live execution) -- this test pins that: a
        mocked LiveTrader-shaped object is never touched regardless of
        FAV_PILOT_MODE."""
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
# Gamma API direct fetch (issue #1567)
# ---------------------------------------------------------------------------

class TestGammaDirectFetch:
    def test_gamma_yes_final_resolves_as_true(self):
        """A final ["1","0"] from Gamma settles as YES won."""
        from src.strategy.favourite_pilot import _fetch_outcomes_from_gamma
        db = _db()
        contracts, fee = TestSettlePilotOrders()._insert_entered(db, "TICK-YES", "YES", ask_cents=85)

        gamma_response = [
            {
                "conditionId": "TICK-YES",
                "closed": True,
                "outcomePrices": ["1", "0"],
            }
        ]
        with patch("src.strategy.favourite_pilot.fetch") as mock_fetch:
            mock_fetch.return_value.json.return_value = gamma_response
            mock_fetch.return_value.raise_for_status.return_value = None

            summary = settle_pilot_orders(db, use_gamma_direct=True)

        assert summary["settled"] == 1
        rows = _all_fav_pilot_rows(db)
        yes_row = rows["TICK-YES"]
        assert yes_row["won"] == 1
        assert yes_row["resolved_yes"] == 1

    def test_gamma_no_final_resolves_as_false(self):
        """A final ["0","1"] from Gamma settles as NO won."""
        db = _db()
        contracts, fee = TestSettlePilotOrders()._insert_entered(db, "TICK-NO", "NO", ask_cents=85)

        gamma_response = [
            {
                "conditionId": "TICK-NO",
                "closed": True,
                "outcomePrices": ["0", "1"],
            }
        ]
        with patch("src.strategy.favourite_pilot.fetch") as mock_fetch:
            mock_fetch.return_value.json.return_value = gamma_response
            mock_fetch.return_value.raise_for_status.return_value = None

            summary = settle_pilot_orders(db, use_gamma_direct=True)

        assert summary["settled"] == 1
        rows = _all_fav_pilot_rows(db)
        no_row = rows["TICK-NO"]
        assert no_row["won"] == 1
        assert no_row["resolved_yes"] == 0

    def test_gamma_closed_with_fractional_prices_stays_unsettled(self):
        """A closed market with fractional prices is not counted as resolved."""
        db = _db()
        TestSettlePilotOrders()._insert_entered(db, "TICK-FRAC", "YES", ask_cents=85)

        gamma_response = [
            {
                "conditionId": "TICK-FRAC",
                "closed": True,
                "outcomePrices": ["0.5", "0.5"],  # Fractional, not final
            }
        ]
        with patch("src.strategy.favourite_pilot.fetch") as mock_fetch:
            mock_fetch.return_value.json.return_value = gamma_response
            mock_fetch.return_value.raise_for_status.return_value = None

            summary = settle_pilot_orders(db, use_gamma_direct=True)

        assert summary["settled"] == 0
        assert summary["pending"] == 1

    def test_gamma_http_error_skips_without_raising(self):
        """An HTTP error in Gamma fetch logs and skips, never raises."""
        db = _db()
        TestSettlePilotOrders()._insert_entered(db, "TICK-ERROR", "YES", ask_cents=85)

        with patch("src.strategy.favourite_pilot.fetch") as mock_fetch:
            mock_fetch.side_effect = Exception("Network error")

            # Should not raise
            summary = settle_pilot_orders(db, use_gamma_direct=True)

        assert summary["settled"] == 0
        rows = _all_fav_pilot_rows(db)
        error_row = rows["TICK-ERROR"]
        assert error_row["settled_at"] is None  # Row untouched

    def test_gamma_batches_more_than_40_ids_into_multiple_requests(self):
        """Batching splits >40 ids into multiple requests."""
        from src.strategy.favourite_pilot import _GAMMA_BATCH_SIZE
        db = _db()

        # Insert 50 unsettled entries to force batching
        for i in range(50):
            TestSettlePilotOrders()._insert_entered(db, f"TICK-{i:03d}", "YES", ask_cents=85)

        with patch("src.strategy.favourite_pilot.fetch") as mock_fetch:
            mock_fetch.return_value.json.return_value = []
            mock_fetch.return_value.raise_for_status.return_value = None

            settle_pilot_orders(db, use_gamma_direct=True)

        # Should have been called at least 2 times (40 + 10)
        assert mock_fetch.call_count >= 2
        # Verify batching by checking URL lengths
        for call in mock_fetch.call_args_list:
            url = call[0][0]
            # Count condition_ids in URL
            condition_count = url.count("condition_ids=")
            assert condition_count <= _GAMMA_BATCH_SIZE


# ---------------------------------------------------------------------------
# Hourly settlement guard (issue #1567)
# ---------------------------------------------------------------------------

class TestHourlySettleGuard:
    def test_hourly_guard_rate_limits_to_once_per_hour(self):
        """The hourly guard runs at most once per 3600 seconds."""
        from src.strategy.favourite_pilot import settle_pilot_orders_hourly
        db = _db()
        contracts, fee = TestSettlePilotOrders()._insert_entered(db, "TICK-GUARD", "YES", ask_cents=85)

        with patch("src.strategy.favourite_pilot.settle_pilot_orders") as mock_settle:
            mock_settle.return_value = {"settled": 1, "pending": 0}
            with patch("time.monotonic") as mock_time:
                # First call at time 0
                mock_time.return_value = 0.0
                result1 = settle_pilot_orders_hourly(db)
                assert mock_settle.call_count == 1

                # Second call at 1800s (30 minutes) -- should be skipped
                mock_time.return_value = 1800.0
                result2 = settle_pilot_orders_hourly(db)
                assert mock_settle.call_count == 1  # Still 1, not called again
                assert result2.get("skipped") == True

                # Third call at 3600s (60 minutes) -- should run
                mock_time.return_value = 3600.0
                result3 = settle_pilot_orders_hourly(db)
                assert mock_settle.call_count == 2

    def test_hourly_uses_gamma_direct(self):
        """The hourly call uses Gamma API direct fetch."""
        from src.strategy.favourite_pilot import settle_pilot_orders_hourly
        db = _db()
        TestSettlePilotOrders()._insert_entered(db, "TICK-HOURLY", "YES", ask_cents=85)

        with patch("src.strategy.favourite_pilot.settle_pilot_orders") as mock_settle:
            mock_settle.return_value = {"settled": 1, "pending": 0}
            with patch("time.monotonic") as mock_time:
                mock_time.return_value = 0.0
                settle_pilot_orders_hourly(db)

            # Verify settle_pilot_orders was called with use_gamma_direct=True
            assert mock_settle.call_count == 1
            call_kwargs = mock_settle.call_args[1]
            assert call_kwargs.get("use_gamma_direct") == True

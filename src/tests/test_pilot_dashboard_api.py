"""Tests for the favourite-rule-pilot (H4) dashboard endpoints (issue #1557).

Covers the acceptance criterion "endpoint tests cover payload shape with
empty, paper and live fixture data" for all three endpoints:
    GET /api/pilot/summary
    GET /api/pilot/decisions
    GET /api/pilot/equity
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from src.config import seed_config
from src.data.db import Database


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_counter = {"n": 0}


def _insert_order(db: Database, *, mode="paper", decision="entered", **overrides) -> int:
    """Insert one fav_pilot_orders row with sensible defaults; returns the
    row id. *overrides* may set any insert_fav_pilot_order() kwarg."""
    _counter["n"] += 1
    kwargs = dict(
        decided_at=f"2026-12-0{1 + (_counter['n'] % 4)}T12:00:00+00:00",
        station="KORD",
        ticker=f"ticker-{_counter['n']}",
        market_date="2026-12-05",
        side="NO",
        quoted_ask_cents=90,
        mode=mode,
        decision=decision,
        stake_usd=5.0,
    )
    if decision == "entered":
        kwargs.update(
            requested_contracts=5.0 / 0.9,
            status="paper" if mode == "paper" else "filled",
            filled_contracts=5.0 / 0.9,
            avg_fill_price_cents=90,
            fee_usd=0.02,
        )
    else:
        kwargs["skip_reason"] = "cap_daily"
    kwargs.update(overrides)
    row_id = db.insert_fav_pilot_order(**kwargs)
    assert row_id is not None, "duplicate ticker in test fixture"
    return row_id


def _settle(db: Database, row_id: int, *, won: bool, pnl_usd: float, settled_at="2026-12-05T20:00:00+00:00"):
    db.fav_pilot_settle_order(row_id, resolved_yes=not won, won=won, pnl_usd=pnl_usd, settled_at=settled_at)


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------

@pytest.fixture()
def api_client():
    """FastAPI TestClient with a seeded in-memory Database injected.

    Same pattern as test_config_api.py's api_client fixture -- restores the
    original _db on teardown so module-level state doesn't leak.
    """
    from src.dashboard import api as api_module

    original_db = api_module._db
    db = Database(":memory:")
    seed_config(db)
    api_module.set_db(db)

    client = TestClient(api_module.app, raise_server_exceptions=True)
    yield client, db

    api_module.set_db(original_db)


# ---------------------------------------------------------------------------
# GET /api/pilot/summary
# ---------------------------------------------------------------------------

class TestPilotSummaryEmpty:
    """The pilot has never run (zero fav_pilot_orders rows ever)."""

    def test_returns_200(self, api_client):
        client, _ = api_client
        resp = client.get("/api/pilot/summary")
        assert resp.status_code == 200

    def test_mode_is_off_by_default(self, api_client):
        client, _ = api_client
        data = client.get("/api/pilot/summary").json()
        assert data["mode"] == "off"

    def test_both_modes_have_run_false(self, api_client):
        client, _ = api_client
        data = client.get("/api/pilot/summary").json()
        assert data["paper"]["has_run"] is False
        assert data["live"]["has_run"] is False

    def test_has_run_false_fields_are_null_except_caps(self, api_client):
        client, _ = api_client
        data = client.get("/api/pilot/summary").json()
        for block in (data["paper"], data["live"]):
            assert block["realized_pnl_usd"] is None
            assert block["roi_per_entry"] is None
            assert block["fill_rate"] is None
            assert block["mean_slippage_cents"] is None
            assert block["open_exposure_usd"] is None
            assert block["entries_today"] is None
            assert block["pnl_today_usd"] is None
            # Caps are always present, even when the mode has never run.
            assert block["open_exposure_cap_usd"] == 100.0
            assert block["entries_today_cap"] == 20
            assert block["pnl_today_loss_limit_usd"] == 25.0

    def test_kill_switch_absent_degrades_gracefully(self, api_client):
        client, _ = api_client
        data = client.get("/api/pilot/summary").json()
        assert data["kill_switch"] == {"tripped": False, "tripped_at": None, "reason": None}
        assert data["mode_source"] == "user"

    def test_caps_reflect_config_defaults(self, api_client):
        client, _ = api_client
        data = client.get("/api/pilot/summary").json()
        assert data["caps"]["stake_usd"] == 5.0
        assert data["caps"]["ask_min_cents"] == 80
        assert data["caps"]["ask_max_cents"] == 97
        assert data["caps"]["max_per_city_day"] == 1
        assert data["caps"]["max_trades_per_day"] == 20
        assert data["caps"]["max_open_exposure_usd"] == 100.0
        assert data["caps"]["daily_loss_limit_usd"] == 25.0
        assert data["caps"]["max_slippage_cents"] == 0


class TestPilotSummaryPaper:
    """Paper has run: settled + unsettled + skipped rows."""

    def test_has_run_true_with_realized_pnl_and_roi(self, api_client):
        client, db = api_client
        r1 = _insert_order(db, mode="paper")
        r2 = _insert_order(db, mode="paper")
        _insert_order(db, mode="paper", decision="skipped")
        _settle(db, r1, won=True, pnl_usd=4.44)
        _settle(db, r2, won=False, pnl_usd=-5.0)

        data = client.get("/api/pilot/summary").json()
        paper = data["paper"]
        assert paper["has_run"] is True
        assert paper["realized_pnl_usd"] == pytest.approx(-0.56)
        assert paper["roi_per_entry"]["n"] == 2
        assert paper["roi_per_entry"]["value"] is not None
        # n < 30 -> no CI shown
        assert paper["roi_per_entry"]["ci_low"] is None
        assert paper["roi_per_entry"]["ci_high"] is None

    def test_fill_rate_and_slippage_stay_null_for_paper(self, api_client):
        client, db = api_client
        r1 = _insert_order(db, mode="paper")
        _settle(db, r1, won=True, pnl_usd=1.0)
        data = client.get("/api/pilot/summary").json()
        assert data["paper"]["fill_rate"] is None
        assert data["paper"]["mean_slippage_cents"] is None

    def test_open_exposure_counts_unsettled_only(self, api_client):
        client, db = api_client
        _insert_order(db, mode="paper", stake_usd=5.0)  # unsettled
        r2 = _insert_order(db, mode="paper", stake_usd=5.0)
        _settle(db, r2, won=True, pnl_usd=1.0)  # settled, excluded
        data = client.get("/api/pilot/summary").json()
        assert data["paper"]["open_exposure_usd"] == pytest.approx(5.0)

    def test_live_block_stays_not_run_when_only_paper_has_rows(self, api_client):
        client, db = api_client
        _insert_order(db, mode="paper")
        data = client.get("/api/pilot/summary").json()
        assert data["live"]["has_run"] is False


class TestPilotSummaryLive:
    """Live fill quality (fill_rate / mean_slippage_cents)."""

    def test_fill_rate_and_mean_slippage_computed(self, api_client):
        client, db = api_client
        _insert_order(db, mode="live", status="filled", avg_fill_price_cents=92, quoted_ask_cents=90)
        _insert_order(db, mode="live", status="unfilled", avg_fill_price_cents=None)
        data = client.get("/api/pilot/summary").json()
        live = data["live"]
        assert live["has_run"] is True
        assert live["fill_rate"] == pytest.approx(0.5)
        assert live["mean_slippage_cents"] == pytest.approx(2.0)

    def test_kill_switch_tripped_reported(self, api_client):
        client, db = api_client
        db.set_config("FAV_PILOT_KILL_SWITCH_TRIPPED_AT", "2026-12-05T10:00:00+00:00")
        db.set_config("FAV_PILOT_KILL_SWITCH_REASON", "daily loss limit reached")
        data = client.get("/api/pilot/summary").json()
        assert data["kill_switch"]["tripped"] is True
        assert data["kill_switch"]["tripped_at"] == "2026-12-05T10:00:00+00:00"
        assert data["kill_switch"]["reason"] == "daily loss limit reached"
        assert data["mode_source"] == "kill_switch"


# ---------------------------------------------------------------------------
# GET /api/pilot/decisions
# ---------------------------------------------------------------------------

class TestPilotDecisionsEndpoint:

    def test_empty_returns_empty_list(self, api_client):
        client, _ = api_client
        resp = client.get("/api/pilot/decisions")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_returns_newest_first(self, api_client):
        client, db = api_client
        _insert_order(db, decided_at="2026-12-01T00:00:00+00:00", ticker="t-old")
        _insert_order(db, decided_at="2026-12-05T00:00:00+00:00", ticker="t-new")
        rows = client.get("/api/pilot/decisions").json()
        assert [r["ticker"] for r in rows] == ["t-new", "t-old"]

    def test_mode_filter(self, api_client):
        client, db = api_client
        _insert_order(db, mode="paper", ticker="t-paper")
        _insert_order(db, mode="live", ticker="t-live", status="filled")
        rows = client.get("/api/pilot/decisions", params={"mode": "live"}).json()
        assert len(rows) == 1
        assert rows[0]["ticker"] == "t-live"

    def test_decision_and_settled_filters(self, api_client):
        client, db = api_client
        entered_open = _insert_order(db, decision="entered", ticker="t-open")
        entered_settled = _insert_order(db, decision="entered", ticker="t-settled")
        _settle(db, entered_settled, won=True, pnl_usd=1.0)
        _insert_order(db, decision="skipped", ticker="t-skipped")

        open_rows = client.get(
            "/api/pilot/decisions", params={"decision": "entered", "settled": "false"}
        ).json()
        assert [r["ticker"] for r in open_rows] == ["t-open"]

        settled_rows = client.get(
            "/api/pilot/decisions", params={"decision": "entered", "settled": "true"}
        ).json()
        assert [r["ticker"] for r in settled_rows] == ["t-settled"]

    def test_invalid_mode_400(self, api_client):
        client, _ = api_client
        resp = client.get("/api/pilot/decisions", params={"mode": "bogus"})
        assert resp.status_code == 400

    def test_invalid_decision_400(self, api_client):
        client, _ = api_client
        resp = client.get("/api/pilot/decisions", params={"decision": "bogus"})
        assert resp.status_code == 400

    def test_slippage_only_for_live_filled_or_partial(self, api_client):
        client, db = api_client
        _insert_order(
            db, mode="live", ticker="t-live-filled", status="filled",
            quoted_ask_cents=90, avg_fill_price_cents=93,
        )
        _insert_order(db, mode="paper", ticker="t-paper", quoted_ask_cents=90, avg_fill_price_cents=90)
        rows = {r["ticker"]: r for r in client.get("/api/pilot/decisions").json()}
        assert rows["t-live-filled"]["slippage_cents"] == 3
        assert rows["t-paper"]["slippage_cents"] is None

    def test_skipped_row_has_no_slippage_and_skip_reason_present(self, api_client):
        client, db = api_client
        _insert_order(db, decision="skipped", ticker="t-skip", skip_reason="cap_exposure")
        rows = client.get("/api/pilot/decisions").json()
        assert rows[0]["skip_reason"] == "cap_exposure"
        assert rows[0]["slippage_cents"] is None

    def test_limit_param_respected(self, api_client):
        client, db = api_client
        for i in range(5):
            _insert_order(db, ticker=f"t-{i}", decided_at=f"2026-12-0{i+1}T00:00:00+00:00")
        rows = client.get("/api/pilot/decisions", params={"limit": 2}).json()
        assert len(rows) == 2


# ---------------------------------------------------------------------------
# GET /api/pilot/equity
# ---------------------------------------------------------------------------

class TestPilotEquityEndpoint:

    def test_empty_mode_defaults_to_paper_with_empty_series(self, api_client):
        client, _ = api_client
        data = client.get("/api/pilot/equity").json()
        assert data["mode"] == "paper"
        assert data["series"]["pilot"] == []
        assert data["series"]["h4_benchmark"] == []
        assert data["benchmark_methodology"] == "h4_rule_a_roi_per_trade"

    def test_cumulative_pnl_accumulates_across_settlement_days(self, api_client):
        client, db = api_client
        r1 = _insert_order(db, mode="paper", ticker="t1")
        r2 = _insert_order(db, mode="paper", ticker="t2")
        _settle(db, r1, won=True, pnl_usd=2.0, settled_at="2026-12-01T20:00:00+00:00")
        _settle(db, r2, won=False, pnl_usd=-1.0, settled_at="2026-12-02T20:00:00+00:00")

        data = client.get("/api/pilot/equity", params={"mode": "paper"}).json()
        series = data["series"]["pilot"]
        assert series == [
            {"date": "2026-12-01", "cumulative_pnl_usd": 2.0},
            {"date": "2026-12-02", "cumulative_pnl_usd": 1.0},
        ]

    def test_benchmark_series_reads_persisted_table(self, api_client):
        client, db = api_client
        db.upsert_fav_pilot_benchmark(
            date="2026-12-01", mode="paper", n=5, mean_roi=0.02, cum_pnl_per_stake=1.5
        )
        db.upsert_fav_pilot_benchmark(
            date="2026-12-02", mode="paper", n=6, mean_roi=0.018, cum_pnl_per_stake=1.8
        )
        data = client.get("/api/pilot/equity", params={"mode": "paper"}).json()
        assert data["series"]["h4_benchmark"] == [
            {"date": "2026-12-01", "cumulative_pnl_usd": 1.5},
            {"date": "2026-12-02", "cumulative_pnl_usd": 1.8},
        ]

    def test_mode_scoping_excludes_other_mode(self, api_client):
        client, db = api_client
        r1 = _insert_order(db, mode="live", ticker="t-live", status="filled")
        _settle(db, r1, won=True, pnl_usd=3.0, settled_at="2026-12-01T20:00:00+00:00")
        db.upsert_fav_pilot_benchmark(date="2026-12-01", mode="live", n=1, mean_roi=0.1, cum_pnl_per_stake=0.5)

        paper_data = client.get("/api/pilot/equity", params={"mode": "paper"}).json()
        assert paper_data["series"]["pilot"] == []
        assert paper_data["series"]["h4_benchmark"] == []

        live_data = client.get("/api/pilot/equity", params={"mode": "live"}).json()
        assert live_data["series"]["pilot"] == [{"date": "2026-12-01", "cumulative_pnl_usd": 3.0}]
        assert live_data["series"]["h4_benchmark"] == [{"date": "2026-12-01", "cumulative_pnl_usd": 0.5}]

    def test_invalid_mode_400(self, api_client):
        client, _ = api_client
        resp = client.get("/api/pilot/equity", params={"mode": "bogus"})
        assert resp.status_code == 400

    def test_days_param_filters_returned_points_not_cumulative_total(self, api_client):
        client, db = api_client
        old_day = (datetime.now(timezone.utc) - timedelta(days=100)).strftime("%Y-%m-%d") + "T20:00:00+00:00"
        recent_day = datetime.now(timezone.utc).strftime("%Y-%m-%d") + "T20:00:00+00:00"
        r1 = _insert_order(db, mode="paper", ticker="t-old")
        r2 = _insert_order(db, mode="paper", ticker="t-recent")
        _settle(db, r1, won=True, pnl_usd=2.0, settled_at=old_day)
        _settle(db, r2, won=True, pnl_usd=1.0, settled_at=recent_day)

        data = client.get("/api/pilot/equity", params={"mode": "paper", "days": 7}).json()
        series = data["series"]["pilot"]
        # Only the recent point is returned, but its cumulative total still
        # includes the older settlement (never re-based to zero).
        assert len(series) == 1
        assert series[0]["cumulative_pnl_usd"] == 3.0

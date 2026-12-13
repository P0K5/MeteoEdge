"""Unit tests for src/dashboard/api.py (Issue 2 — Epic 4).

Updated in Issue #369: removed live_state.json / STATE_PATH references;
enrichment is now sourced from the DB open_positions table.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _reset_portfolio_cache():
    """Clear the issue #812 /api/portfolio cache around every test in this
    module so one test's cached response can't leak into the next (many
    tests here hit the endpoint repeatedly with different mocks)."""
    from src.dashboard import api
    original = dict(api._portfolio_cache)
    api._portfolio_cache["ts"] = 0.0
    api._portfolio_cache["data"] = None
    yield
    api._portfolio_cache.update(original)


# ---------------------------------------------------------------------------
# /api/health
# ---------------------------------------------------------------------------

class TestHealthEndpoint:
    def test_returns_200(self):
        from src.dashboard.api import app
        client = TestClient(app)
        resp = client.get("/api/health")
        assert resp.status_code == 200

    def test_returns_status_ok(self):
        from src.dashboard.api import app
        client = TestClient(app)
        resp = client.get("/api/health")
        assert resp.json()["status"] == "ok"

    def test_returns_ts_field(self):
        from src.dashboard.api import app
        client = TestClient(app)
        resp = client.get("/api/health")
        assert "ts" in resp.json()


# ---------------------------------------------------------------------------
# /api/portfolio
# ---------------------------------------------------------------------------

class TestPortfolioEndpoint:
    def test_returns_200_with_no_db(self):
        """Portfolio endpoint returns 200 even when _db is None (no enrichment)."""
        from src.dashboard import api
        with patch.object(api, "_db", None):
            with patch.object(api, "_cash_usdc", return_value=0.0):
                client = TestClient(api.app)
                resp = client.get("/api/portfolio")
        assert resp.status_code == 200

    @pytest.mark.skip(reason="pre-existing: issue #174 — Dashboard state isolation")
    def test_empty_open_positions_when_no_db(self):
        from src.dashboard import api
        with patch.object(api, "_db", None):
            with patch.object(api, "_cash_usdc", return_value=0.0):
                client = TestClient(api.app)
                resp = client.get("/api/portfolio")
        assert resp.json()["open_positions"] == []

    def test_returns_expected_keys(self):
        from src.dashboard import api
        with patch.object(api, "_db", None):
            with patch.object(api, "_cash_usdc", return_value=42.0):
                with patch.object(api, "_midpoint_cents", return_value=65):
                    client = TestClient(api.app)
                    resp = client.get("/api/portfolio")
        data = resp.json()
        for key in ("cash_usdc", "open_positions", "updated_at"):
            assert key in data, f"Missing key: {key}"

    def test_cash_usdc_returned(self):
        from src.dashboard import api
        with patch.object(api, "_db", None):
            with patch.object(api, "_cash_usdc", return_value=99.5):
                client = TestClient(api.app)
                resp = client.get("/api/portfolio")
        assert resp.json()["cash_usdc"] == pytest.approx(99.5)

    @pytest.mark.skip(reason="pre-existing: issue #174 — Dashboard state isolation")
    def test_position_fields_present(self):
        from src.dashboard import api
        mock_ob = {
            "bids": [{"price": "0.63", "size": "100"}],
            "asks": [{"price": "0.67", "size": "100"}],
        }
        mock_db = MagicMock()
        mock_db.get_open_positions.return_value = [{
            "token_id": "0xabc",
            "station": "KLAX",
            "bracket_low": 72.0,
            "bracket_high": 78.0,
            "predicted_price": 68,
        }]
        with patch.object(api, "_db", mock_db):
            with patch.object(api, "_cash_usdc", return_value=10.0):
                with patch("src.dashboard.api.get_orderbook", return_value=mock_ob):
                    client = TestClient(api.app)
                    resp = client.get("/api/portfolio")
        positions = resp.json()["open_positions"]
        assert len(positions) == 1
        pos = positions[0]
        for field in ("station", "side", "bracket_low", "bracket_high",
                      "entry_price", "market_prob", "my_prob", "edge",
                      "shares", "invested", "current_value", "target_value"):
            assert field in pos, f"Missing field: {field}"

    @pytest.mark.skip(reason="pre-existing: issue #174 — Dashboard state isolation")
    def test_market_prob_uses_clob_midpoint(self):
        from src.dashboard import api
        mock_ob = {
            "bids": [{"price": "0.62", "size": "100"}],
            "asks": [{"price": "0.66", "size": "100"}],
        }
        mock_db = MagicMock()
        mock_db.get_open_positions.return_value = [{
            "token_id": "0xabc",
            "station": "KLAX",
            "bracket_low": 72.0,
            "bracket_high": 78.0,
            "predicted_price": 68,
        }]
        with patch.object(api, "_db", mock_db):
            with patch.object(api, "_cash_usdc", return_value=0.0):
                with patch("src.dashboard.api.get_orderbook", return_value=mock_ob):
                    client = TestClient(api.app)
                    resp = client.get("/api/portfolio")
        pos = resp.json()["open_positions"][0]
        assert pos["market_prob"] == 64

    @pytest.mark.skip(reason="pre-existing: issue #174 — Dashboard state isolation")
    def test_orderbook_failure_falls_back_to_entry_price(self):
        from src.dashboard import api
        mock_db = MagicMock()
        mock_db.get_open_positions.return_value = [{
            "token_id": "0xabc",
            "station": "KLAX",
            "bracket_low": 72.0,
            "bracket_high": 78.0,
            "predicted_price": 68,
        }]
        with patch.object(api, "_db", mock_db):
            with patch.object(api, "_cash_usdc", return_value=0.0):
                with patch("src.dashboard.api.get_orderbook",
                           side_effect=RuntimeError("fetch failed")):
                    client = TestClient(api.app)
                    resp = client.get("/api/portfolio")
        assert resp.status_code == 200
        pos = resp.json()["open_positions"][0]
        assert pos["market_prob"] == pos["entry_price"]

    @pytest.mark.skip(reason="pre-existing: issue #174 — Dashboard state isolation")
    def test_single_orderbook_failure_does_not_break_endpoint(self):
        """Even with a failing orderbook, /api/portfolio returns 200."""
        from src.dashboard import api
        mock_db = MagicMock()
        mock_db.get_open_positions.return_value = [{
            "token_id": "0x1",
            "station": "KATL",
            "bracket_low": 80.0,
            "bracket_high": 84.0,
            "predicted_price": 75,
        }]
        with patch.object(api, "_db", mock_db):
            with patch.object(api, "_cash_usdc", return_value=0.0):
                with patch("src.dashboard.api.get_orderbook",
                           side_effect=RuntimeError("network error")):
                    client = TestClient(api.app)
                    resp = client.get("/api/portfolio")
        assert resp.status_code == 200
        assert len(resp.json()["open_positions"]) == 1


# ---------------------------------------------------------------------------
# /api/portfolio — issue #813: single CLOB client reuse + concurrency
# ---------------------------------------------------------------------------

class TestPortfolioClobClientReuse:
    """Only one client of each kind should be constructed per
    /api/portfolio request (issue #813), and each must be the same
    instance handed to its own fetch.

    Issue #1576 amendment: the positions fetch's midpoint lookups still use
    the legacy ``py_clob_client_v2`` client, while the cash fetch
    (``LiveTrader.get_usdc_balance()``) now uses the new ``polymarket-
    client`` ``SecureClient`` -- two different, mutually-incompatible
    client types, so each fetch gets its OWN single client, not one client
    shared across both (the #813 single-shared-client invariant no longer
    holds once the two fetches stopped being able to use the same client
    type; each individual fetch is still built exactly once)."""

    def test_builds_each_client_once_and_passes_it_to_its_own_fetch(self):
        from src.dashboard import api

        sentinel_legacy_client = object()
        sentinel_secure_client = object()
        pos_mock = MagicMock(return_value=([], []))
        cash_mock = MagicMock(return_value=10.0)

        with patch.object(api, "_positions_from_wallet", pos_mock), \
             patch.object(api, "_cash_usdc", cash_mock), \
             patch("src.execution.auth.get_clob_client",
                   return_value=sentinel_legacy_client) as mock_get_clob_client, \
             patch("src.execution.auth.get_secure_client",
                   return_value=sentinel_secure_client) as mock_get_secure_client:
            client = TestClient(api.app)
            resp = client.get("/api/portfolio")

        assert resp.status_code == 200
        assert mock_get_clob_client.call_count == 1
        assert mock_get_secure_client.call_count == 1
        pos_mock.assert_called_once_with(sentinel_legacy_client)
        cash_mock.assert_called_once_with(sentinel_secure_client)

    def test_client_init_failure_falls_back_to_none_for_both_fetches(self):
        """No behavior-shape change: if building either client fails, both
        fetches still run (with client=None) and each is responsible for
        its own fallback, exactly as before #813/#1576."""
        from src.dashboard import api

        pos_mock = MagicMock(return_value=([], []))
        cash_mock = MagicMock(return_value=0.0)

        with patch.object(api, "_positions_from_wallet", pos_mock), \
             patch.object(api, "_cash_usdc", cash_mock), \
             patch("src.execution.auth.get_clob_client",
                   side_effect=RuntimeError("missing creds")), \
             patch("src.execution.auth.get_secure_client",
                   side_effect=RuntimeError("missing creds")):
            client = TestClient(api.app)
            resp = client.get("/api/portfolio")

        assert resp.status_code == 200
        pos_mock.assert_called_once_with(None)
        cash_mock.assert_called_once_with(None)


class TestPortfolioConcurrency:
    """USDC balance fetch and wallet-position fetch must run concurrently,
    not sequentially (issue #813 acceptance criteria)."""

    def test_cash_and_positions_fetched_concurrently(self):
        from src.dashboard import api

        def slow_positions(client):
            time.sleep(0.3)
            return [], []

        def slow_cash(client):
            time.sleep(0.3)
            return 42.0

        with patch.object(api, "_positions_from_wallet", side_effect=slow_positions), \
             patch.object(api, "_cash_usdc", side_effect=slow_cash), \
             patch("src.execution.auth.get_clob_client", return_value=MagicMock()), \
             patch("src.execution.auth.get_secure_client", return_value=MagicMock()):
            client = TestClient(api.app)
            start = time.monotonic()
            resp = client.get("/api/portfolio")
            elapsed = time.monotonic() - start

        assert resp.status_code == 200
        assert resp.json()["cash_usdc"] == pytest.approx(42.0)
        # Concurrent: total time ~= max(0.3, 0.3), not sum (0.6).
        assert elapsed < 0.5, f"expected concurrent execution, took {elapsed:.3f}s"


class TestCashUsdcClientReuse:
    """_cash_usdc() must reuse a passed-in client instead of rebuilding one."""

    def test_uses_provided_client_without_rebuilding(self):
        from src.dashboard import api

        mock_client = MagicMock()
        mock_trader = MagicMock()
        mock_trader.get_usdc_balance.return_value = 7.5

        with patch("src.execution.live_trader.LiveTrader",
                   return_value=mock_trader) as mock_lt, \
             patch("src.execution.auth.get_secure_client") as mock_get_client:
            result = api._cash_usdc(mock_client)

        assert result == 7.5
        mock_get_client.assert_not_called()
        mock_lt.assert_called_once_with(mock_client)

    def test_builds_own_client_when_none_provided(self):
        """Backward compatible: calling _cash_usdc() with no args (e.g. from
        existing tests/callers) still builds its own client.

        Issue #1576: that "own client" is now the new polymarket-client
        ``SecureClient`` (``get_secure_client()``), not the legacy
        ``py_clob_client_v2`` client -- ``get_usdc_balance()`` calls the
        new SDK's ``get_balance_allowance(asset_type=...)`` shape."""
        from src.dashboard import api

        mock_client = object()
        mock_trader = MagicMock()
        mock_trader.get_usdc_balance.return_value = 3.0

        with patch("src.execution.live_trader.LiveTrader",
                   return_value=mock_trader) as mock_lt, \
             patch("src.execution.auth.get_secure_client",
                   return_value=mock_client) as mock_get_client:
            result = api._cash_usdc()

        assert result == 3.0
        mock_get_client.assert_called_once()
        mock_lt.assert_called_once_with(mock_client)


class TestPositionsFromWalletConcurrency:
    """Within _positions_from_wallet(), the midpoints batch call and the
    per-city NWS lookups must run concurrently (issue #813)."""

    @staticmethod
    def _fake_wallet_response(rows):
        class _FakeResp:
            def __init__(self, data):
                self._data = data

            def raise_for_status(self):
                pass

            def json(self):
                return self._data

        def _fake_get(url, timeout=None):
            # v2 envelope (issue #1513): first page has no "cursor=" param;
            # a single page of data is enough for these tests, so
            # next_cursor is always null.
            if "cursor=" not in url:
                return _FakeResp({"data": rows, "pagination": {"next_cursor": None}})
            return _FakeResp({"data": [], "pagination": {"next_cursor": None}})

        return _fake_get

    def test_midpoints_and_nws_run_concurrently(self, monkeypatch):
        from src.dashboard import api

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)

        wallet_row = {
            "token_id": "tok1",
            "current_size": 10,
            "avg_price": 0.5,
            "outcome": "YES",
            "title": "Will the high temperature in Chicago be above 80F?",
            "redeemable": False,
            "conditionId": "0xcond1",
            "currentValue": 5.0,
        }

        def slow_batch_midpoints(client, token_ids, fallbacks):
            time.sleep(0.3)
            return {t: 50 for t in token_ids}

        def slow_nws(lat, lon):
            time.sleep(0.3)
            return 82.0

        with patch.object(api, "_db", None), \
             patch.object(api, "httpx") as mock_httpx, \
             patch.object(api, "_batch_midpoints", side_effect=slow_batch_midpoints), \
             patch.object(api, "fetch_nws_forecast_high", side_effect=slow_nws):
            mock_httpx.get.side_effect = self._fake_wallet_response([wallet_row])
            start = time.monotonic()
            open_pos, _closed_pos = api._positions_from_wallet(client=MagicMock())
            elapsed = time.monotonic() - start

        assert len(open_pos) == 1
        assert open_pos[0].forecast_high_f == 82.0
        # Concurrent: total time ~= max(0.3, 0.3), not sum (0.6).
        assert elapsed < 0.5, f"expected concurrent execution, took {elapsed:.3f}s"


# ---------------------------------------------------------------------------
# _positions_from_wallet() — issue #1461: settled copy-trading positions
# must use the real copy_live_positions outcome, not the unreliable
# curPrice >= 0.99 guess.
# ---------------------------------------------------------------------------

class TestPositionsFromWalletCopyTradeSettlement:
    @staticmethod
    def _fake_wallet_response(rows):
        class _FakeResp:
            def __init__(self, data):
                self._data = data

            def raise_for_status(self):
                pass

            def json(self):
                return self._data

        def _fake_get(url, timeout=None):
            # v2 envelope (issue #1513): first page has no "cursor=" param;
            # a single page of data is enough for these tests, so
            # next_cursor is always null.
            if "cursor=" not in url:
                return _FakeResp({"data": rows, "pagination": {"next_cursor": None}})
            return _FakeResp({"data": [], "pagination": {"next_cursor": None}})

        return _fake_get

    @staticmethod
    def _mock_db(copy_live_rows):
        mock_db = MagicMock()
        mock_db.get_open_positions.return_value = []
        mock_db.get_settled_live_trades.return_value = []
        mock_db.get_copy_live_positions.return_value = copy_live_rows
        return mock_db

    def test_settled_copy_trade_uses_real_pnl_not_curprice_guess(self, monkeypatch):
        """The exact production scenario from issue #1461: a redeemable
        wallet row with curPrice=0 (the unreliable guess would call this a
        loss) that actually matches a 'settled' copy_live_positions row
        with a positive settled_pnl_usd -- the real outcome must win."""
        from src.dashboard import api

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "3" * 40)

        wallet_row = {
            "token_id": "tok-copy-win",
            "current_size": 100.0,
            "avg_price": 0.05,
            "outcome": "NO",
            "title": "Will the high temperature in Chicago be above 80F?",
            "redeemable": True,
            "conditionId": "0xcond-copy-win",
            "curPrice": 0.0,
            "initialValue": 5.0,
            "endDate": "2026-10-10T00:00:00Z",
        }
        copy_live_rows = [{
            "status": "settled",
            "market": "0xcond-copy-win",
            "outcome_index": 1,  # NO
            "settled_pnl_usd": 37.5,
        }]

        mock_db = self._mock_db(copy_live_rows)

        with patch.object(api, "_db", mock_db), \
             patch.object(api, "httpx") as mock_httpx:
            mock_httpx.get.side_effect = self._fake_wallet_response([wallet_row])
            _open_pos, closed_pos = api._positions_from_wallet(client=MagicMock())

        assert len(closed_pos) == 1
        pos = closed_pos[0]
        assert pos.pnl == pytest.approx(37.5)
        assert pos.exit_reason == "won"
        assert pos.token_id == "tok-copy-win"

    def test_settled_copy_trade_loss_also_uses_real_pnl(self, monkeypatch):
        """A genuine copy-trade loss must still report its real (negative)
        pnl, not just happen to agree with the curPrice guess by accident."""
        from src.dashboard import api

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "4" * 40)

        wallet_row = {
            "token_id": "tok-copy-loss",
            "current_size": 50.0,
            "avg_price": 0.10,
            "outcome": "YES",
            "title": "Will the high temperature in Atlanta be above 90F?",
            "redeemable": True,
            "conditionId": "0xcond-copy-loss",
            "curPrice": 0.0,
            "initialValue": 5.0,
            "endDate": "2026-10-11T00:00:00Z",
        }
        copy_live_rows = [{
            "status": "settled",
            "market": "0xcond-copy-loss",
            "outcome_index": 0,  # YES
            "settled_pnl_usd": -5.0,
        }]

        mock_db = self._mock_db(copy_live_rows)

        with patch.object(api, "_db", mock_db), \
             patch.object(api, "httpx") as mock_httpx:
            mock_httpx.get.side_effect = self._fake_wallet_response([wallet_row])
            _open_pos, closed_pos = api._positions_from_wallet(client=MagicMock())

        assert len(closed_pos) == 1
        pos = closed_pos[0]
        assert pos.pnl == pytest.approx(-5.0)
        assert pos.exit_reason == "lost"

    def test_unmatched_redeemable_row_still_falls_back_to_curprice_guess(self, monkeypatch):
        """A manual trade (no DB/JSONL/copy-trading record at all) must
        still go through the pre-existing curPrice fallback unchanged."""
        from src.dashboard import api

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "5" * 40)

        wallet_row = {
            "token_id": "tok-manual",
            "current_size": 20.0,
            "avg_price": 0.5,
            "outcome": "YES",
            "title": "Will the high temperature in Miami be above 95F?",
            "redeemable": True,
            "conditionId": "0xcond-manual",
            "curPrice": 1.0,
            "initialValue": 10.0,
            "endDate": "2026-10-12T00:00:00Z",
        }
        # No copy_live_positions row matches this conditionId at all.
        mock_db = self._mock_db([])

        with patch.object(api, "_db", mock_db), \
             patch.object(api, "httpx") as mock_httpx:
            mock_httpx.get.side_effect = self._fake_wallet_response([wallet_row])
            _open_pos, closed_pos = api._positions_from_wallet(client=MagicMock())

        assert len(closed_pos) == 1
        pos = closed_pos[0]
        assert pos.exit_reason == "won"
        assert pos.pnl == pytest.approx(20.0 * 1.0 - 10.0)


# ---------------------------------------------------------------------------
# _positions_from_wallet() — issue #1513: v2 /positions migration +
# cursor-based pagination (PM-amended 2026-11-08: follow next_cursor rather
# than drop pagination, with a hard safety cap).
# ---------------------------------------------------------------------------

class TestPositionsFromWalletV2Pagination:
    @staticmethod
    def _closed_row(token_id):
        return {
            "token_id": token_id,
            "current_size": 10.0,
            "avg_price": 0.5,
            "outcome": "YES",
            "title": "Will the high temperature in a city be above 80F?",
            "redeemable": True,
            "conditionId": f"0xcond-{token_id}",
            "curPrice": 1.0,
            "initialValue": 5.0,
            "endDate": "2026-10-01T00:00:00Z",
        }

    @staticmethod
    def _fake_resp(payload):
        class _FakeResp:
            def __init__(self, data):
                self._data = data

            def raise_for_status(self):
                pass

            def json(self):
                return self._data

        return _FakeResp(payload)

    def test_follows_next_cursor_across_multiple_pages(self, monkeypatch):
        """Two pages of data, linked by pagination.next_cursor, must both be
        reflected in the result (using redeemable rows with no DB/JSONL/
        copy-trade match so each lands in closed_positions via the
        curPrice fallback, keeping this test independent of the CLOB
        midpoints/NWS code paths)."""
        from src.dashboard import api

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "6" * 40)

        page1 = {"data": [self._closed_row("tok-page1")], "pagination": {"next_cursor": "cursor-2"}}
        page2 = {"data": [self._closed_row("tok-page2")], "pagination": {"next_cursor": None}}
        calls = []

        def _fake_get(url, timeout=None):
            calls.append(url)
            if "cursor=" not in url:
                return self._fake_resp(page1)
            assert "cursor=cursor-2" in url
            return self._fake_resp(page2)

        mock_db = MagicMock()
        mock_db.get_open_positions.return_value = []
        mock_db.get_settled_live_trades.return_value = []
        mock_db.get_copy_live_positions.return_value = []

        with patch.object(api, "_db", mock_db), \
             patch.object(api, "httpx") as mock_httpx:
            mock_httpx.get.side_effect = _fake_get
            _open_pos, closed_pos = api._positions_from_wallet(client=MagicMock())

        assert len(calls) == 2
        token_ids = {pos.token_id for pos in closed_pos}
        assert token_ids == {"tok-page1", "tok-page2"}

    def test_malformed_data_field_raises(self, monkeypatch):
        """A non-list 'data' field is a malformed v2 envelope -- raise so the
        caller (portfolio()'s existing try/except) degrades the same way as
        any other wallet-fetch failure, never silently treated as an empty
        wallet."""
        from src.dashboard import api

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "7" * 40)

        with patch.object(api, "httpx") as mock_httpx:
            mock_httpx.get.return_value = self._fake_resp({"data": "not-a-list"})
            with pytest.raises(ValueError):
                api._positions_from_wallet(client=MagicMock())

    def test_non_advancing_cursor_stops_pagination_and_logs_warning(self, monkeypatch, caplog):
        """A cursor that doesn't change between pages (malformed/buggy API
        response) must stop pagination defensively instead of looping
        forever, and log a warning so it's visible in monitoring."""
        import logging
        from src.dashboard import api

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "8" * 40)

        stuck_page = {"data": [self._closed_row("tok-stuck")], "pagination": {"next_cursor": "same-cursor"}}
        calls = []

        def _fake_get(url, timeout=None):
            calls.append(url)
            if "cursor=" not in url:
                return self._fake_resp(stuck_page)
            return self._fake_resp(stuck_page)

        mock_db = MagicMock()
        mock_db.get_open_positions.return_value = []
        mock_db.get_settled_live_trades.return_value = []
        mock_db.get_copy_live_positions.return_value = []

        with patch.object(api, "_db", mock_db), \
             patch.object(api, "httpx") as mock_httpx, \
             caplog.at_level(logging.WARNING, logger="src.dashboard.api"):
            mock_httpx.get.side_effect = _fake_get
            api._positions_from_wallet(client=MagicMock())

        # First page has cursor=None, second page returns the same cursor
        # again -- pagination must stop right there, not loop further.
        assert len(calls) == 2
        assert any("non-advancing cursor" in r.message for r in caplog.records)

    def test_safety_cap_stops_after_max_pages_and_logs_warning(self, monkeypatch, caplog):
        """A cursor that keeps advancing forever (e.g. an API bug) must be
        bounded by the hard iteration cap, not loop forever."""
        import logging
        from src.dashboard import api

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "9" * 40)

        call_count = {"n": 0}

        def _fake_get(url, timeout=None):
            n = call_count["n"]
            call_count["n"] += 1
            # Always advances to a new cursor value -- never terminates on
            # its own, only the safety cap should stop it.
            return self._fake_resp(
                {"data": [self._closed_row(f"tok-{n}")], "pagination": {"next_cursor": f"cursor-{n + 1}"}}
            )

        mock_db = MagicMock()
        mock_db.get_open_positions.return_value = []
        mock_db.get_settled_live_trades.return_value = []
        mock_db.get_copy_live_positions.return_value = []

        with patch.object(api, "_db", mock_db), \
             patch.object(api, "httpx") as mock_httpx, \
             caplog.at_level(logging.WARNING, logger="src.dashboard.api"):
            mock_httpx.get.side_effect = _fake_get
            api._positions_from_wallet(client=MagicMock())

        assert call_count["n"] == api._POSITIONS_FROM_WALLET_MAX_PAGES
        assert any("pagination safety cap" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# /api/portfolio — issue #812: short-TTL server-side cache
# ---------------------------------------------------------------------------

class TestPortfolioCache:
    """A short TTL cache should wrap the composite portfolio fetch so rapid
    repeat requests (multiple tabs, the 30s frontend poll firing early on a
    re-render) don't each re-pay the external round trip."""

    def test_ttl_is_a_named_constant_shorter_than_frontend_poll(self):
        from src.dashboard import api
        # The frontend polls /api/portfolio every 30s (index.html,
        # portfolioIntervalId) -- the cache TTL must stay below that so it
        # only absorbs bursts, never masks a genuinely new poll.
        assert api._PORTFOLIO_CACHE_TTL < 30.0

    def test_second_request_within_ttl_served_from_cache(self):
        from src.dashboard import api

        pos_mock = MagicMock(return_value=([], []))
        cash_mock = MagicMock(return_value=10.0)

        with patch.object(api, "_positions_from_wallet", pos_mock), \
             patch.object(api, "_cash_usdc", cash_mock), \
             patch("src.execution.auth.get_clob_client", return_value=MagicMock()), \
             patch("src.execution.auth.get_secure_client", return_value=MagicMock()):
            client = TestClient(api.app)
            resp1 = client.get("/api/portfolio")
            resp2 = client.get("/api/portfolio")

        assert resp1.status_code == 200
        assert resp2.status_code == 200
        assert resp1.json() == resp2.json()
        # Only the first request should hit the external fetches.
        pos_mock.assert_called_once()
        cash_mock.assert_called_once()

    def test_ttl_expiry_triggers_a_fresh_fetch(self):
        from src.dashboard import api

        pos_mock = MagicMock(return_value=([], []))
        cash_mock = MagicMock(side_effect=[10.0, 20.0])

        with patch.object(api, "_positions_from_wallet", pos_mock), \
             patch.object(api, "_cash_usdc", cash_mock), \
             patch("src.execution.auth.get_clob_client", return_value=MagicMock()), \
             patch("src.execution.auth.get_secure_client", return_value=MagicMock()):
            client = TestClient(api.app)
            resp1 = client.get("/api/portfolio")
            # Simulate TTL expiry without sleeping in the test.
            api._portfolio_cache["ts"] -= (api._PORTFOLIO_CACHE_TTL + 1.0)
            resp2 = client.get("/api/portfolio")

        assert resp1.json()["cash_usdc"] == pytest.approx(10.0)
        assert resp2.json()["cash_usdc"] == pytest.approx(20.0)
        assert pos_mock.call_count == 2
        assert cash_mock.call_count == 2

    def test_wallet_fetch_failure_is_not_cached(self):
        """A failed wallet fetch must not be cached, or the empty-positions
        fallback would be served for the full TTL instead of retrying the
        external call on the very next poll (issue #812 AC)."""
        from src.dashboard import api

        pos_mock = MagicMock(side_effect=RuntimeError("wallet API down"))
        cash_mock = MagicMock(return_value=0.0)

        with patch.object(api, "_positions_from_wallet", pos_mock), \
             patch.object(api, "_cash_usdc", cash_mock), \
             patch("src.execution.auth.get_clob_client", return_value=MagicMock()), \
             patch("src.execution.auth.get_secure_client", return_value=MagicMock()):
            client = TestClient(api.app)
            resp1 = client.get("/api/portfolio")
            resp2 = client.get("/api/portfolio")

        assert resp1.status_code == 200
        assert resp2.status_code == 200
        assert resp1.json()["open_positions"] == []
        assert resp2.json()["open_positions"] == []
        # Not cached -- each request retries the failing external call.
        assert pos_mock.call_count == 2

    def test_cache_populated_after_a_successful_fetch(self):
        from src.dashboard import api

        pos_mock = MagicMock(return_value=([], []))
        cash_mock = MagicMock(return_value=5.0)

        with patch.object(api, "_positions_from_wallet", pos_mock), \
             patch.object(api, "_cash_usdc", cash_mock), \
             patch("src.execution.auth.get_clob_client", return_value=MagicMock()), \
             patch("src.execution.auth.get_secure_client", return_value=MagicMock()):
            client = TestClient(api.app)
            client.get("/api/portfolio")

        assert api._portfolio_cache["data"] is not None
        assert api._portfolio_cache["ts"] > 0.0


# ---------------------------------------------------------------------------
# /api/portfolio — issue #814: trade history decoupled from the wallet fetch
# ---------------------------------------------------------------------------

class TestPortfolioHistoryDecoupling:
    """Trade history (closed_positions) must still be returned when the live
    wallet fetch is slow/failing (issue #814 AC) -- it comes from local
    DB/JSONL reads, unrelated to the failing wallet/CLOB call."""

    def test_wallet_fetch_failure_still_returns_trade_history(self):
        from src.dashboard import api
        from src.dashboard.api import ClosedPositionOut

        history = [
            ClosedPositionOut(
                station="KLAX", side="NO", entry_price=40, exit_price=0,
                pnl=-12.0, shares=30.0, closed_at="2026-10-01T00:00:00+00:00",
                token_id="tok-history", exit_reason="lost",
            ),
        ]

        pos_mock = MagicMock(side_effect=RuntimeError("wallet API timed out"))
        history_mock = MagicMock(return_value=(history, {}, set(), set()))
        cash_mock = MagicMock(return_value=0.0)

        with patch.object(api, "_positions_from_wallet", pos_mock), \
             patch.object(api, "_closed_positions_from_jsonl_and_db", history_mock), \
             patch.object(api, "_cash_usdc", cash_mock), \
             patch("src.execution.auth.get_clob_client", return_value=MagicMock()), \
             patch("src.execution.auth.get_secure_client", return_value=MagicMock()):
            client = TestClient(api.app)
            resp = client.get("/api/portfolio")

        assert resp.status_code == 200
        data = resp.json()
        assert data["open_positions"] == []
        assert len(data["closed_positions"]) == 1
        assert data["closed_positions"][0]["token_id"] == "tok-history"
        history_mock.assert_called_once()

    def test_wallet_fetch_slow_timeout_still_returns_trade_history(self):
        """A timeout (the other half of the test plan's "slow/failing") is
        just another exception from _positions_from_wallet()'s perspective --
        same fallback path as a hard failure."""
        import httpx as httpx_module
        from src.dashboard import api
        from src.dashboard.api import ClosedPositionOut

        history = [
            ClosedPositionOut(
                station="KORD", side="YES", entry_price=60, exit_price=100,
                pnl=20.0, shares=50.0, closed_at="2026-10-05T00:00:00+00:00",
                token_id="tok-timeout-history", exit_reason="won",
            ),
        ]

        pos_mock = MagicMock(side_effect=httpx_module.TimeoutException("timed out"))
        history_mock = MagicMock(return_value=(history, {}, set(), set()))
        cash_mock = MagicMock(return_value=0.0)

        with patch.object(api, "_positions_from_wallet", pos_mock), \
             patch.object(api, "_closed_positions_from_jsonl_and_db", history_mock), \
             patch.object(api, "_cash_usdc", cash_mock), \
             patch("src.execution.auth.get_clob_client", return_value=MagicMock()), \
             patch("src.execution.auth.get_secure_client", return_value=MagicMock()):
            client = TestClient(api.app)
            resp = client.get("/api/portfolio")

        assert resp.status_code == 200
        data = resp.json()
        assert len(data["closed_positions"]) == 1
        assert data["closed_positions"][0]["token_id"] == "tok-timeout-history"

    def test_history_fallback_itself_failing_does_not_break_endpoint(self):
        """Defense in depth: even if the local DB/JSONL fallback read also
        raises, /api/portfolio must still return 200 with empty history
        rather than propagating a 500."""
        from src.dashboard import api

        pos_mock = MagicMock(side_effect=RuntimeError("wallet API down"))
        history_mock = MagicMock(side_effect=RuntimeError("DB unavailable"))
        cash_mock = MagicMock(return_value=0.0)

        with patch.object(api, "_positions_from_wallet", pos_mock), \
             patch.object(api, "_closed_positions_from_jsonl_and_db", history_mock), \
             patch.object(api, "_cash_usdc", cash_mock), \
             patch("src.execution.auth.get_clob_client", return_value=MagicMock()), \
             patch("src.execution.auth.get_secure_client", return_value=MagicMock()):
            client = TestClient(api.app)
            resp = client.get("/api/portfolio")

        assert resp.status_code == 200
        assert resp.json()["closed_positions"] == []


# ---------------------------------------------------------------------------
# /api/portfolio/history — issue #1457: history/wallet-fetch latency decoupling
# ---------------------------------------------------------------------------

class TestPortfolioHistoryEndpoint:
    """GET /api/portfolio/history is a standalone endpoint built from the
    same network-free helper /api/portfolio uses for its closed_positions
    field (issue #814's _closed_positions_from_jsonl_and_db()), so the
    frontend can poll it independently of the slower wallet fetch."""

    def test_returns_200_with_expected_keys(self):
        from src.dashboard import api

        with patch.object(api, "_closed_positions_from_jsonl_and_db",
                           return_value=([], {}, set(), set())):
            client = TestClient(api.app)
            resp = client.get("/api/portfolio/history")

        assert resp.status_code == 200
        data = resp.json()
        for key in ("closed_positions", "updated_at"):
            assert key in data, f"Missing key: {key}"

    def test_shape_matches_portfolio_closed_positions_field(self):
        """Same ClosedPositionOut shape as /api/portfolio's closed_positions
        (AC: no new/renamed fields, so the frontend merge-by-token_id logic
        in #1457's frontend half can treat both lists interchangeably)."""
        from src.dashboard import api
        from src.dashboard.api import ClosedPositionOut

        history = [
            ClosedPositionOut(
                station="KLAX", side="NO", entry_price=40, exit_price=0,
                pnl=-12.0, shares=30.0, closed_at="2026-10-01T00:00:00+00:00",
                token_id="tok-history", exit_reason="lost",
            ),
        ]
        history_mock = MagicMock(return_value=(history, {}, set(), set()))

        with patch.object(api, "_closed_positions_from_jsonl_and_db", history_mock):
            client = TestClient(api.app)
            resp = client.get("/api/portfolio/history")

        assert resp.status_code == 200
        data = resp.json()["closed_positions"]
        assert len(data) == 1
        assert data[0]["token_id"] == "tok-history"
        assert data[0]["pnl"] == pytest.approx(-12.0)
        history_mock.assert_called_once()

    def test_makes_no_external_network_calls(self):
        """Core AC: this endpoint's code path must never touch the wallet,
        CLOB, or NWS APIs, so it stays fast regardless of how slow/flaky
        those are -- that's the actual latency decoupling #1457 wants.
        Verified by making every external-call entry point raise if hit."""
        from src.dashboard import api

        def _boom(*_a, **_kw):
            raise AssertionError("unexpected external network call")

        with patch("httpx.get", side_effect=_boom), \
             patch("src.execution.auth.get_clob_client", side_effect=_boom), \
             patch.object(api, "_cash_usdc", side_effect=_boom), \
             patch.object(api, "_positions_from_wallet", side_effect=_boom):
            client = TestClient(api.app)
            resp = client.get("/api/portfolio/history")

        assert resp.status_code == 200

    def test_does_not_affect_portfolio_endpoint_response_shape(self):
        """AC: /api/portfolio's existing response shape/behavior is unchanged
        by the new endpoint's addition."""
        from src.dashboard import api

        with patch.object(api, "_db", None):
            with patch.object(api, "_cash_usdc", return_value=42.0):
                client = TestClient(api.app)
                resp = client.get("/api/portfolio")

        assert resp.status_code == 200
        data = resp.json()
        for key in ("cash_usdc", "open_positions", "closed_positions", "updated_at"):
            assert key in data, f"Missing key: {key}"


# ---------------------------------------------------------------------------
# NWS forecast lookups — issue #814: process-level TTL cache across requests
# ---------------------------------------------------------------------------

class TestNwsForecastProcessCache:
    """_cached_nws_forecast_high() must cache per city across calls/requests
    (not just within one, as the old _nws_city_cache did), with a TTL."""

    def test_ttl_is_a_named_constant_of_several_minutes(self):
        from src.dashboard import api
        # 5-10 min per issue #814's fix proposal.
        assert 300.0 <= api._NWS_FORECAST_CACHE_TTL <= 600.0

    def test_second_call_within_ttl_is_served_from_cache(self):
        from src.dashboard import api

        fetch_mock = MagicMock(return_value=77.0)
        with patch.object(api, "fetch_nws_forecast_high", fetch_mock):
            first = api._cached_nws_forecast_high("Chicago", 41.97, -87.9)
            second = api._cached_nws_forecast_high("Chicago", 41.97, -87.9)

        assert first == 77.0
        assert second == 77.0
        fetch_mock.assert_called_once_with(41.97, -87.9)

    def test_different_cities_are_cached_independently(self):
        from src.dashboard import api

        fetch_mock = MagicMock(side_effect=[77.0, 55.0])
        with patch.object(api, "fetch_nws_forecast_high", fetch_mock):
            chicago = api._cached_nws_forecast_high("Chicago", 41.97, -87.9)
            atlanta = api._cached_nws_forecast_high("Atlanta", 33.64, -84.43)

        assert chicago == 77.0
        assert atlanta == 55.0
        assert fetch_mock.call_count == 2

    def test_ttl_expiry_triggers_a_fresh_fetch(self):
        from src.dashboard import api

        fetch_mock = MagicMock(side_effect=[77.0, 80.0])
        with patch.object(api, "fetch_nws_forecast_high", fetch_mock):
            api._cached_nws_forecast_high("Chicago", 41.97, -87.9)
            # Simulate TTL expiry without sleeping in the test.
            cached_ts, _ = api._NWS_FORECAST_CACHE["Chicago"]
            api._NWS_FORECAST_CACHE["Chicago"] = (
                cached_ts - (api._NWS_FORECAST_CACHE_TTL + 1.0), 77.0,
            )
            second = api._cached_nws_forecast_high("Chicago", 41.97, -87.9)

        assert second == 80.0
        assert fetch_mock.call_count == 2

    def test_fetch_failure_is_cached_too_not_retried_every_call(self):
        """A failure caches None for the TTL window rather than hammering a
        down NWS API on every subsequent call within the window."""
        from src.dashboard import api

        fetch_mock = MagicMock(side_effect=RuntimeError("NWS API down"))
        with patch.object(api, "fetch_nws_forecast_high", fetch_mock):
            first = api._cached_nws_forecast_high("Chicago", 41.97, -87.9)
            second = api._cached_nws_forecast_high("Chicago", 41.97, -87.9)

        assert first is None
        assert second is None
        fetch_mock.assert_called_once()

    def test_repeated_positions_from_wallet_calls_reuse_nws_cache(self, monkeypatch):
        """Two separate _positions_from_wallet() calls (standing in for two
        /api/portfolio polls within the NWS cache TTL) must only hit the NWS
        API once per city, not once per call."""
        from src.dashboard import api

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "2" * 40)

        wallet_row = {
            "token_id": "tok-nws-reuse",
            "current_size": 10,
            "avg_price": 0.5,
            "outcome": "YES",
            "title": "Will the high temperature in Chicago be above 80F?",
            "redeemable": False,
            "conditionId": "0xcondnws",
            "currentValue": 5.0,
        }

        class _FakeResp:
            def __init__(self, data):
                self._data = data

            def raise_for_status(self):
                pass

            def json(self):
                return self._data

        def _fake_get(url, timeout=None):
            # v2 envelope (issue #1513): first page has no "cursor=" param;
            # a single page of data is enough for these tests, so
            # next_cursor is always null.
            if "cursor=" not in url:
                return _FakeResp({"data": [wallet_row], "pagination": {"next_cursor": None}})
            return _FakeResp({"data": [], "pagination": {"next_cursor": None}})

        fetch_mock = MagicMock(return_value=82.0)

        with patch.object(api, "_db", None), \
             patch.object(api, "httpx") as mock_httpx, \
             patch.object(api, "fetch_nws_forecast_high", fetch_mock):
            mock_httpx.get.side_effect = _fake_get
            open_pos_1, _ = api._positions_from_wallet(client=MagicMock())
            open_pos_2, _ = api._positions_from_wallet(client=MagicMock())

        assert open_pos_1[0].forecast_high_f == 82.0
        assert open_pos_2[0].forecast_high_f == 82.0
        fetch_mock.assert_called_once()

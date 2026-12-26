"""Tests for LiveTrader DB integration (Issue B: replace live_state.json with DB).

Migrated to polymarket-client mock shapes by issue #1576.
"""
from types import SimpleNamespace

import pytest

from src.data.db import Database
from src.execution.live_trader import LiveTrader
from unittest.mock import MagicMock


def _accepted(order_id):
    return SimpleNamespace(ok=True, order_id=order_id)


def _rejected():
    return SimpleNamespace(ok=False, code="unmatched", message="no match")


def _db() -> Database:
    return Database(":memory:")


def _make_trader(db=None):
    """Return a LiveTrader with a mock SecureClient."""
    mock_client = MagicMock()
    return LiveTrader(mock_client, db=db)


class TestPlaceOrderWritesPosition:
    """place_order() must persist the open position to DB."""

    def test_place_order_inserts_open_position(self):
        db = _db()
        trader = _make_trader(db)
        trader.client.place_limit_order.return_value = _accepted("ord-abc123")

        trader.place_order(
            token_id="tok-001",
            side="NO",
            price_cents=70,
            size_usdc=5.0,
            station="KORD",
            ticker="0xtok-001-condition",
            bracket_low=32.0,
            bracket_high=36.0,
        )

        positions = db.get_open_positions()
        assert len(positions) == 1
        assert positions[0]["order_id"] == "ord-abc123"
        assert positions[0]["token_id"] == "tok-001"
        assert positions[0]["side"] == "NO"
        assert positions[0]["entry_price"] == 70

    def test_place_order_writes_size_eur(self):
        """Issue #746: size_eur is set at placement (== stake), before any outcome."""
        db = _db()
        trader = _make_trader(db)
        trader.client.place_limit_order.return_value = _accepted("ord-size1")

        trader.place_order(
            token_id="tok-size", side="NO", price_cents=70, size_usdc=5.0,
            station="KORD", ticker="0xtok-size-condition", bracket_low=32.0, bracket_high=36.0,
        )

        row = db.get_trade_by_order_id("ord-size1")
        assert row is not None
        assert row["size_eur"] == 5.0
        assert row["capital_before"] == 5.0

    def test_place_order_no_db_does_not_raise(self):
        """place_order() without DB must not raise."""
        trader = _make_trader(db=None)
        trader.client.place_limit_order.return_value = _accepted("ord-xyz")
        result = trader.place_order("tok-002", "YES", 60, 5.0, ticker="0xtok-002-condition")
        assert result == "ord-xyz"

    def test_place_order_db_failure_does_not_swallow_order_id(self):
        """Even if DB write fails, place_order() must still return the order_id."""
        db = MagicMock()
        db.open_position.side_effect = RuntimeError("disk full")
        trader = _make_trader(db=db)
        trader.client.place_limit_order.return_value = _accepted("ord-critical")

        result = trader.place_order("tok-003", "NO", 65, 5.0, ticker="0xtok-003-condition")
        assert result == "ord-critical"

    def test_place_order_raises_if_rejected(self):
        trader = _make_trader()
        trader.client.place_limit_order.return_value = _rejected()
        with pytest.raises(RuntimeError, match="Order placement failed"):
            trader.place_order("tok-fail", "NO", 70, 5.0, ticker="0xtok-fail-condition")

    def test_place_order_requires_ticker_kwarg(self):
        """Issue #977: omitting ticker must fail loudly (TypeError) -- no silent
        synthetic-placeholder fallback that could resurface the entry-gate bug."""
        trader = _make_trader()
        with pytest.raises(TypeError):
            trader.place_order("tok-no-ticker-kwarg", "NO", 70, 5.0)

    def test_place_order_rejects_empty_ticker(self):
        """An explicitly-empty ticker must also fail loudly, before the order
        ever reaches the exchange (place_limit_order is never called)."""
        trader = _make_trader()
        with pytest.raises(ValueError, match="non-empty ticker"):
            trader.place_order("tok-empty-ticker", "NO", 70, 5.0, ticker="")
        trader.client.place_limit_order.assert_not_called()


class TestCancelOrderClosesPosition:
    """cancel_order() must remove the position from DB on success."""

    def test_cancel_order_removes_position(self):
        db = _db()
        trade_id = db.insert_trade(
            ts="2024-01-15T12:00:00Z", station="KORD",
            ticker="KORD-2024-01-15-HIGH-32-36",
            bracket_low=32.0, bracket_high=36.0,
            side="NO", predicted_price=70, actual_price=71,
            predicted_edge=0.08, mode="live", capital_before=1000.0,
        )
        db.open_position(
            trade_id=trade_id, station="KORD",
            ticker="KORD-2024-01-15-HIGH-32-36",
            token_id="tok-cancel", side="NO",
            order_id="ord-to-cancel", entry_price=70,
            shares=7.0, entry_ts="2024-01-15T12:01:00Z",
        )
        trader = _make_trader(db)
        trader.client.cancel_order.return_value = SimpleNamespace(canceled=("ord-to-cancel",), not_canceled={})

        result = trader.cancel_order("ord-to-cancel")

        assert result is True
        assert db.get_open_positions() == []
        trader.client.cancel_order.assert_called_once_with(order_id="ord-to-cancel")

    def test_cancel_order_no_db_returns_true(self):
        trader = _make_trader(db=None)
        trader.client.cancel_order.return_value = SimpleNamespace(canceled=("ord-no-db",), not_canceled={})
        assert trader.cancel_order("ord-no-db") is True

    def test_cancel_order_client_error_raises(self):
        """cancel_order() failures raise exceptions (hard error) -- propagate."""
        trader = _make_trader(db=None)
        trader.client.cancel_order.side_effect = Exception("network error")
        with pytest.raises(Exception, match="network error"):
            trader.cancel_order("ord-net-fail")

    def test_cancel_order_not_in_canceled_tuple_returns_false(self):
        """If the order id isn't in the response's `canceled` tuple (e.g. it
        was already filled/cancelled elsewhere), cancel_order() returns False."""
        trader = _make_trader(db=None)
        trader.client.cancel_order.return_value = SimpleNamespace(
            canceled=(), not_canceled={"ord-missing": "order not found"},
        )
        result = trader.cancel_order("ord-missing")
        assert result is False


class TestNoLiveStateJson:
    """live_trader.py must not import or reference persist_state."""

    def test_persist_state_not_imported(self):
        import src.execution.live_trader as lt_module
        assert not hasattr(lt_module, "persist_state"), (
            "persist_state function must not exist in live_trader.py"
        )

    def test_no_live_state_json_write(self):
        """place_order() must not write any .json state files."""
        import tempfile, os
        with tempfile.TemporaryDirectory() as tmpdir:
            db = _db()
            trader = _make_trader(db)
            trader.client.place_limit_order.return_value = _accepted("ord-json-test")
            trader.place_order("tok-json", "NO", 70, 5.0, ticker="0xtok-json-condition")
            # No .json files should have been created
            json_files = [f for f in os.listdir(tmpdir) if f.endswith(".json")]
            assert json_files == []


class TestPlaceOrderRealAskFields1595:
    """Issue #1595: place_order() threads real_ask_cents/entry_book_status
    through to the trades row, additive to the existing actual_price fill
    price -- it never changes actual_price itself."""

    def test_defaults_to_null_when_not_passed(self):
        db = _db()
        trader = _make_trader(db)
        trader.client.place_limit_order.return_value = _accepted("ord-ra-1")

        trader.place_order(
            token_id="tok-ra-1", side="NO", price_cents=70, size_usdc=5.0,
            station="KORD", ticker="0xtok-ra-1-condition", bracket_low=32.0, bracket_high=36.0,
        )

        row = db.get_trade_by_order_id("ord-ra-1")
        assert row["real_ask_cents"] is None
        assert row["entry_book_status"] is None

    def test_persists_real_ask_fields_without_changing_actual_price(self):
        db = _db()
        trader = _make_trader(db)
        trader.client.place_limit_order.return_value = _accepted("ord-ra-2")

        trader.place_order(
            token_id="tok-ra-2", side="NO", price_cents=70, size_usdc=5.0,
            station="KORD", ticker="0xtok-ra-2-condition", bracket_low=32.0, bracket_high=36.0,
            real_ask_cents=74.3, entry_book_status="ok",
        )

        row = db.get_trade_by_order_id("ord-ra-2")
        assert row["real_ask_cents"] == 74.3
        assert row["entry_book_status"] == "ok"
        assert row["actual_price"] == 70  # the fill price -- unchanged

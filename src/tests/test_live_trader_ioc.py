"""Tests for LiveTrader.place_ioc_buy (issue #1554).

Covers the acceptance criteria verbatim:
- full, partial, unfilled, and rejected responses are each recorded
  correctly;
- an exception never raises -- it is recorded as status='error';
- the order is placed with OrderType.FAK (fill-and-kill), never FOK, and
  never rests on the book (no post_only).
"""
from unittest.mock import MagicMock

from py_clob_client_v2.clob_types import OrderType

from src.execution.live_trader import LiveTrader


def _trader(create_and_post_order_return=None, create_and_post_order_side_effect=None):
    client = MagicMock()
    client.get_tick_size.return_value = "0.01"
    client.get_neg_risk.return_value = False
    if create_and_post_order_side_effect is not None:
        client.create_and_post_order.side_effect = create_and_post_order_side_effect
    else:
        client.create_and_post_order.return_value = create_and_post_order_return or {"orderID": "0xabc"}
    return LiveTrader(client)


class TestOrderType:
    def test_uses_fak_not_fok(self):
        trader = _trader()
        trader.get_order_fill_size = MagicMock(return_value=5.0)
        trader.get_order_fill_cost_usd = MagicMock(return_value=4.25)
        trader.place_ioc_buy("tok-1", 85, 5.0)
        _, kwargs = trader.client.create_and_post_order.call_args
        assert kwargs.get("order_type") == OrderType.FAK
        assert kwargs.get("order_type") != OrderType.FOK

    def test_builds_a_buy_limit_order(self):
        trader = _trader()
        trader.get_order_fill_size = MagicMock(return_value=5.0)
        trader.get_order_fill_cost_usd = MagicMock(return_value=4.25)
        trader.place_ioc_buy("tok-1", 85, 5.0)
        args, _ = trader.client.create_and_post_order.call_args
        order_args = args[0]
        assert order_args.side == "BUY"
        assert order_args.token_id == "tok-1"
        assert order_args.price == 0.85


class TestFullFill:
    def test_filled_status_and_fields(self):
        trader = _trader()
        trader.get_order_fill_size = MagicMock(return_value=5.882352941176471)
        trader.get_order_fill_cost_usd = MagicMock(return_value=5.0)
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] == "0xabc"
        assert result["status"] == "filled"
        assert result["filled_contracts"] == 5.882352941176471
        assert result["avg_fill_price_cents"] == 85.0
        assert result["error"] is None


class TestPartialFill:
    def test_partial_status_when_less_than_requested(self):
        trader = _trader()
        # Requested size ~5.88 contracts @ 85c for $5; only 2.0 filled.
        trader.get_order_fill_size = MagicMock(return_value=2.0)
        trader.get_order_fill_cost_usd = MagicMock(return_value=1.7)
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "partial"
        assert result["filled_contracts"] == 2.0
        assert result["avg_fill_price_cents"] == 85.0


class TestUnfilled:
    def test_zero_fill_is_unfilled_not_error(self):
        trader = _trader()
        trader.get_order_fill_size = MagicMock(return_value=0.0)
        trader.get_order_fill_cost_usd = MagicMock(return_value=0.0)
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] == "0xabc"
        assert result["status"] == "unfilled"
        assert result["filled_contracts"] == 0.0
        assert result["avg_fill_price_cents"] is None
        assert result["error"] is None


class TestRejected:
    def test_no_order_id_in_response_is_rejected(self):
        trader = _trader(create_and_post_order_return={"success": False, "errorMsg": "boom"})
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] is None
        assert result["status"] == "rejected"
        assert result["filled_contracts"] == 0.0
        assert result["error"] is not None

    def test_non_positive_size_rejected_without_calling_exchange(self):
        trader = _trader()
        # price_cents=0 -> price=0 -> size computed as 0.0 (guarded, never
        # divides by zero) -- rejected before any exchange call.
        result = trader.place_ioc_buy("tok-1", 0, 5.0)
        assert result["status"] == "rejected"
        trader.client.create_and_post_order.assert_not_called()


class TestError:
    def test_exception_during_placement_is_recorded_as_error_not_raised(self):
        trader = _trader(create_and_post_order_side_effect=RuntimeError("network blip"))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] is None
        assert result["status"] == "error"
        assert result["filled_contracts"] == 0.0
        assert "network blip" in result["error"]

    def test_order_options_failure_is_recorded_as_error_not_raised(self):
        trader = _trader()
        trader.client.get_tick_size.side_effect = RuntimeError("exchange down")
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "error"
        assert result["order_id"] is None

    def test_fill_lookup_failure_degrades_to_unfilled_not_raised(self):
        """get_order_fill_size/get_order_fill_cost_usd already never raise
        (they catch internally and return 0.0) -- this pins that a
        (hypothetical) raise from either is still never propagated."""
        trader = _trader()
        trader.get_order_fill_size = MagicMock(side_effect=RuntimeError("lookup failed"))
        trader.get_order_fill_cost_usd = MagicMock(return_value=0.0)
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "unfilled"
        assert result["filled_contracts"] == 0.0


class TestNeverWritesDbOrOpenPositions:
    def test_place_ioc_buy_never_touches_db(self):
        """issue #1554 scope item 1: do not reuse place_order() -- it must
        never write trades/open_positions rows."""
        client = MagicMock()
        client.get_tick_size.return_value = "0.01"
        client.get_neg_risk.return_value = False
        client.create_and_post_order.return_value = {"orderID": "0xabc"}
        db = MagicMock()
        trader = LiveTrader(client, db=db)
        trader.get_order_fill_size = MagicMock(return_value=5.0)
        trader.get_order_fill_cost_usd = MagicMock(return_value=4.25)
        trader.place_ioc_buy("tok-1", 85, 5.0)
        db.insert_trade.assert_not_called()
        db.open_position.assert_not_called()

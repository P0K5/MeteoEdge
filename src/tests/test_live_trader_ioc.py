"""Tests for LiveTrader.place_ioc_buy (issue #1554, amended 2026-12-06).

Covers the acceptance criteria verbatim:
- full, partial, unfilled, and rejected responses are each recorded
  correctly;
- a PRE-FLIGHT exception (order never sent) is recorded as status='error';
- a SUBMIT exception (exchange may have received the order) and a fill-
  status LOOKUP FAILURE (as distinct from a confirmed zero) are both
  recorded as status='unknown', never 'error' or 'unfilled';
- the order is placed with OrderType.FAK (fill-and-kill), never FOK, and
  never rests on the book (no post_only).
"""
from unittest.mock import MagicMock

import pytest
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


def _set_order_lookup(trader, size_matched=None, side_effect=None):
    """Configure trader.client.get_order(order_id) -- place_ioc_buy queries
    the raw client directly (not get_order_fill_size) so it can tell a
    genuine zero fill apart from a lookup failure."""
    if side_effect is not None:
        trader.client.get_order.side_effect = side_effect
    else:
        trader.client.get_order.return_value = {"size_matched": size_matched}


class TestOrderType:
    def test_uses_fak_not_fok(self):
        trader = _trader()
        _set_order_lookup(trader, size_matched=5.882352941176471)
        trader.get_order_fill_cost_usd = MagicMock(return_value=5.0)
        trader.place_ioc_buy("tok-1", 85, 5.0)
        _, kwargs = trader.client.create_and_post_order.call_args
        assert kwargs.get("order_type") == OrderType.FAK
        assert kwargs.get("order_type") != OrderType.FOK

    def test_builds_a_buy_limit_order(self):
        trader = _trader()
        _set_order_lookup(trader, size_matched=5.882352941176471)
        trader.get_order_fill_cost_usd = MagicMock(return_value=5.0)
        trader.place_ioc_buy("tok-1", 85, 5.0)
        args, _ = trader.client.create_and_post_order.call_args
        order_args = args[0]
        assert order_args.side == "BUY"
        assert order_args.token_id == "tok-1"
        assert order_args.price == 0.85


class TestFullFill:
    def test_filled_status_and_fields(self):
        trader = _trader()
        _set_order_lookup(trader, size_matched=5.882352941176471)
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
        _set_order_lookup(trader, size_matched=2.0)
        trader.get_order_fill_cost_usd = MagicMock(return_value=1.7)
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "partial"
        assert result["filled_contracts"] == 2.0
        assert result["avg_fill_price_cents"] == 85.0


class TestUnfilled:
    def test_zero_fill_is_unfilled_not_unknown(self):
        """A lookup that SUCCEEDS and confirms zero matched is a genuine
        'unfilled' -- distinct from a lookup FAILURE, which is 'unknown'."""
        trader = _trader()
        _set_order_lookup(trader, size_matched=0.0)
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] == "0xabc"
        assert result["status"] == "unfilled"
        assert result["filled_contracts"] == 0.0
        assert result["avg_fill_price_cents"] is None
        assert result["error"] is None

    def test_missing_size_matched_field_is_unfilled(self):
        trader = _trader()
        trader.client.get_order.return_value = {}
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "unfilled"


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


class TestPreFlightErrorNeverUnknown:
    """A failure BEFORE the order is ever sent (tick_size/neg_risk lookup)
    is unambiguous: 'error', never 'unknown' -- the exchange definitely
    never saw this order."""

    def test_order_options_failure_is_recorded_as_error_not_raised(self):
        trader = _trader()
        trader.client.get_tick_size.side_effect = RuntimeError("exchange down")
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "error"
        assert result["order_id"] is None
        trader.client.create_and_post_order.assert_not_called()


class TestUnknownOnSubmitException:
    """The SUBMIT call itself (create_and_post_order) raising means the
    exchange may have received the order anyway (e.g. a timeout after
    send) -- recorded as 'unknown', never 'error' (which would wrongly
    imply zero risk) and never silently dropped."""

    def test_submit_exception_is_unknown_not_error(self):
        trader = _trader(create_and_post_order_side_effect=RuntimeError("network blip"))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] is None
        assert result["status"] == "unknown"
        assert result["filled_contracts"] == 0.0
        assert "network blip" in result["error"]


class TestUnknownOnFillLookupFailure:
    """An order_id exists (the order was accepted) but the fill-status
    lookup itself raised -- 'unknown', distinct from a lookup that
    succeeds and reports a genuine zero ('unfilled', see TestUnfilled)."""

    def test_lookup_exception_is_unknown_not_unfilled(self):
        trader = _trader()
        _set_order_lookup(trader, side_effect=RuntimeError("lookup failed"))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] == "0xabc"
        assert result["status"] == "unknown"
        assert result["filled_contracts"] == 0.0
        assert "lookup failed" in result["error"]


class TestFillPriceNeverNoneWhenFilled:
    """Amended 2026-12-06 (second review of PR #1562, point 5): when
    filled_contracts > 0 but the cost lookup returns 0/fails,
    avg_fill_price_cents must fall back to the limit price (a BUY never
    fills above its limit), never None/0 -- None/0 downstream reads as $0
    exposure and $0 settle PnL, hiding real losses from the kill switch."""

    def test_full_fill_with_failed_cost_lookup_uses_limit_price(self, caplog):
        import logging
        trader = _trader()
        _set_order_lookup(trader, size_matched=5.882352941176471)
        trader.get_order_fill_cost_usd = MagicMock(return_value=0.0)  # lookup failed/returned 0
        with caplog.at_level(logging.WARNING, logger="src.execution.live_trader"):
            result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "filled"
        assert result["filled_contracts"] == pytest.approx(5.882352941176471)
        assert result["avg_fill_price_cents"] == 85.0  # the limit price, never None
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("cost lookup" in r.getMessage() for r in warnings)

    def test_partial_fill_with_failed_cost_lookup_uses_limit_price(self):
        trader = _trader()
        _set_order_lookup(trader, size_matched=2.0)
        trader.get_order_fill_cost_usd = MagicMock(return_value=0.0)
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "partial"
        assert result["filled_contracts"] == 2.0
        assert result["avg_fill_price_cents"] == 85.0

    def test_limit_price_fallback_uses_the_actual_limit_passed_in(self):
        """The fallback is limit_price_cents, not the quoted ask -- e.g.
        with slippage, the limit used for this specific order."""
        trader = _trader()
        _set_order_lookup(trader, size_matched=5.0)
        trader.get_order_fill_cost_usd = MagicMock(return_value=0.0)
        result = trader.place_ioc_buy("tok-1", 87, 5.0)  # ask 85 + 2c slippage
        assert result["avg_fill_price_cents"] == 87.0


class TestNeverWritesDbOrOpenPositions:
    def test_place_ioc_buy_never_touches_db(self):
        """issue #1554 scope item 1: do not reuse place_order() -- it must
        never write trades/open_positions rows."""
        client = MagicMock()
        client.get_tick_size.return_value = "0.01"
        client.get_neg_risk.return_value = False
        client.create_and_post_order.return_value = {"orderID": "0xabc"}
        client.get_order.return_value = {"size_matched": 5.0}
        db = MagicMock()
        trader = LiveTrader(client, db=db)
        trader.get_order_fill_cost_usd = MagicMock(return_value=4.25)
        trader.place_ioc_buy("tok-1", 85, 5.0)
        db.insert_trade.assert_not_called()
        db.open_position.assert_not_called()

"""Tests for LiveTrader.place_ioc_buy (issue #1554, migrated to
polymarket-client by issue #1576).

Covers the acceptance criteria verbatim:
- an AcceptedOrder with taking_amount covering the full request is 'filled';
  less than the full request is 'partial'; taking_amount<=0 is 'unfilled';
- a RejectedOrder with code='fak_not_filled' is 'unfilled'; any other code
  is 'rejected';
- a pre-flight failure (non-positive size/price, or UserInputError/
  SigningError raised by the SDK -- never sent) is 'error';
- RequestRejectedError (a non-success HTTP status -- what the real
  2026-12-12 signature-rejection incident raises) is 'rejected';
- any OTHER exception from the submit call is 'unknown' (the exchange may
  have received the order -- must never be 'error' or silently dropped);
- avg_fill_price_cents is NEVER None when filled_contracts > 0.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from polymarket import RequestRejectedError, SigningError, UserInputError

from src.execution.live_trader import LiveTrader


def _accepted(order_id="0xabc", making_amount=5.0, taking_amount=5.882352941176471):
    return SimpleNamespace(ok=True, order_id=order_id, making_amount=making_amount, taking_amount=taking_amount)


def _rejected(code="unmatched", message="boom"):
    return SimpleNamespace(ok=False, code=code, message=message)


def _trader(place_market_order_return=None, place_market_order_side_effect=None):
    client = MagicMock()
    if place_market_order_side_effect is not None:
        client.place_market_order.side_effect = place_market_order_side_effect
    else:
        client.place_market_order.return_value = place_market_order_return or _accepted()
    return LiveTrader(client)


class TestOrderShape:
    def test_builds_a_fak_market_buy(self):
        trader = _trader()
        trader.place_ioc_buy("tok-1", 85, 5.0)
        _, kwargs = trader.client.place_market_order.call_args
        assert kwargs["token_id"] == "tok-1"
        assert kwargs["side"] == "BUY"
        assert kwargs["order_type"] == "FAK"
        assert kwargs["amount"] == "5.0"
        assert kwargs["max_price"] == "0.85"


class TestFullFill:
    def test_filled_status_and_fields(self):
        trader = _trader(place_market_order_return=_accepted(making_amount=5.0, taking_amount=5.882352941176471))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] == "0xabc"
        assert result["status"] == "filled"
        assert result["filled_contracts"] == pytest.approx(5.882352941176471)
        assert result["avg_fill_price_cents"] == pytest.approx(85.0)
        assert result["error"] is None


class TestPartialFill:
    def test_partial_status_when_less_than_requested(self):
        # Requested size ~5.88 contracts @ 85c for $5; only 2.0 filled.
        trader = _trader(place_market_order_return=_accepted(making_amount=1.7, taking_amount=2.0))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "partial"
        assert result["filled_contracts"] == 2.0
        assert result["avg_fill_price_cents"] == pytest.approx(85.0)


class TestUnfilled:
    def test_accepted_with_zero_taking_amount_is_unfilled(self):
        trader = _trader(place_market_order_return=_accepted(making_amount=0.0, taking_amount=0.0))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] == "0xabc"
        assert result["status"] == "unfilled"
        assert result["filled_contracts"] == 0.0
        assert result["avg_fill_price_cents"] is None
        assert result["error"] is None

    def test_rejected_order_with_fak_not_filled_code_is_unfilled(self):
        trader = _trader(place_market_order_return=_rejected(code="fak_not_filled", message="no match"))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] is None
        assert result["status"] == "unfilled"
        assert result["filled_contracts"] == 0.0
        assert result["error"] is None


class TestRejected:
    def test_rejected_order_with_other_code_is_rejected(self):
        trader = _trader(place_market_order_return=_rejected(code="not_enough_balance", message="insufficient"))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] is None
        assert result["status"] == "rejected"
        assert result["filled_contracts"] == 0.0
        assert "insufficient" in result["error"]

    def test_request_rejected_error_is_rejected_not_unknown(self):
        """The real 2026-12-12 incident: a non-success HTTP status (bad
        POLY_1271 signature) raises RequestRejectedError -- a confirmed,
        definitive refusal, never 'unknown'. This is what lets the
        consecutive-rejection kill switch (issue #1576) actually trip."""
        trader = _trader(place_market_order_side_effect=RequestRejectedError("invalid signature", status=400))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] is None
        assert result["status"] == "rejected"
        assert "invalid signature" in result["error"]


class TestFakNoMatchIsUnfilledNotRejected:
    """Issue #1579, 2026-12-13 incident: a FAK order with no liquidity at
    the limit price raises RequestRejectedError with HTTP 400 "no orders
    found to match with FAK order. FAK orders are partially filled or
    killed if no match is found." -- a genuine zero fill, not a
    rejection, and must not count toward the #1576 consecutive-rejection
    kill switch. Every OTHER RequestRejectedError message is still
    'rejected' (see TestRejected.test_request_rejected_error_is_rejected_
    not_unknown above, whose "invalid signature" message does not match)."""

    def test_no_match_message_is_unfilled(self):
        trader = _trader(place_market_order_side_effect=RequestRejectedError(
            "no orders found to match with FAK order. FAK orders are partially "
            "filled or killed if no match is found.",
            status=400,
        ))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] is None
        assert result["status"] == "unfilled"
        assert result["filled_contracts"] == 0.0
        assert result["avg_fill_price_cents"] is None
        assert result["error"] is None

    def test_other_request_rejected_messages_still_rejected(self):
        """Sanity check alongside the no-match case above: a different
        RequestRejectedError message (not the FAK no-match text) is
        unaffected by this change."""
        trader = _trader(place_market_order_side_effect=RequestRejectedError(
            "market is paused", status=400,
        ))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "rejected"
        assert "market is paused" in result["error"]


class TestNonPositiveSize:
    def test_non_positive_size_rejected_without_calling_exchange(self):
        """price_cents=0 -> price=0 -> requested_contracts computed as 0.0
        (guarded, never divides by zero) -- recorded as a pre-flight 'error'
        before any exchange call."""
        trader = _trader()
        result = trader.place_ioc_buy("tok-1", 0, 5.0)
        assert result["status"] == "error"
        trader.client.place_market_order.assert_not_called()


class TestPreFlightErrorNeverUnknown:
    """A raised exception that means the SDK never sent a request is
    unambiguous: 'error', never 'unknown' -- the exchange definitely never
    saw this order."""

    def test_user_input_error_is_error(self):
        trader = _trader(place_market_order_side_effect=UserInputError("bad price"))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "error"
        assert result["order_id"] is None
        assert "bad price" in result["error"]

    def test_signing_error_is_error(self):
        trader = _trader(place_market_order_side_effect=SigningError("could not sign"))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "error"
        assert result["order_id"] is None


class TestUnknownOnSubmitException:
    """Any other exception from the submit call (timeout, connection loss,
    rate limit, ...) means the exchange may have received the order anyway
    -- recorded as 'unknown', never 'error' (which would wrongly imply zero
    risk) and never silently dropped."""

    def test_generic_submit_exception_is_unknown_not_error(self):
        trader = _trader(place_market_order_side_effect=RuntimeError("network blip"))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["order_id"] is None
        assert result["status"] == "unknown"
        assert result["filled_contracts"] == 0.0
        assert "network blip" in result["error"]


class TestFillPriceNeverNoneWhenFilled:
    """When filled_contracts > 0 but making_amount is 0/missing,
    avg_fill_price_cents must fall back to the limit price (a BUY never
    fills above its max_price), never None/0 -- None/0 downstream reads as
    $0 exposure and $0 settle PnL, hiding real losses from the kill
    switch."""

    def test_full_fill_with_zero_making_amount_uses_limit_price(self, caplog):
        import logging
        trader = _trader(place_market_order_return=_accepted(making_amount=0.0, taking_amount=5.882352941176471))
        with caplog.at_level(logging.WARNING, logger="src.execution.live_trader"):
            result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "filled"
        assert result["filled_contracts"] == pytest.approx(5.882352941176471)
        assert result["avg_fill_price_cents"] == 85.0  # the limit price, never None
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("making_amount" in r.getMessage() for r in warnings)

    def test_partial_fill_with_zero_making_amount_uses_limit_price(self):
        trader = _trader(place_market_order_return=_accepted(making_amount=0.0, taking_amount=2.0))
        result = trader.place_ioc_buy("tok-1", 85, 5.0)
        assert result["status"] == "partial"
        assert result["filled_contracts"] == 2.0
        assert result["avg_fill_price_cents"] == 85.0

    def test_limit_price_fallback_uses_the_actual_limit_passed_in(self):
        """The fallback is limit_price_cents, not the quoted ask -- e.g.
        with slippage, the limit used for this specific order."""
        trader = _trader(place_market_order_return=_accepted(making_amount=0.0, taking_amount=5.0))
        result = trader.place_ioc_buy("tok-1", 87, 5.0)  # ask 85 + 2c slippage
        assert result["avg_fill_price_cents"] == 87.0


class TestNeverWritesDbOrOpenPositions:
    def test_place_ioc_buy_never_touches_db(self):
        """issue #1554 scope item 1: do not reuse place_order() -- it must
        never write trades/open_positions rows."""
        client = MagicMock()
        client.place_market_order.return_value = _accepted()
        db = MagicMock()
        trader = LiveTrader(client, db=db)
        trader.place_ioc_buy("tok-1", 85, 5.0)
        db.insert_trade.assert_not_called()
        db.open_position.assert_not_called()

"""Live order execution via Polymarket.

Issue #1576: migrated off ``py_clob_client_v2``'s V2 (POLY_1271) order
signing -- Polymarket stopped accepting those signatures (every order in the
2026-12-12 pilot incident was rejected with HTTP 400 "invalid POLY_1271
signature"). ``self.client`` is now the sync ``polymarket.SecureClient``
from the official ``polymarket-client`` SDK (``src.execution.auth.
get_secure_client()``), for ALL order placement/cancellation/status and
balance reads. The SDK resolves tick size / neg-risk / market metadata
itself, so there is no more local ``_order_options()`` pre-flight step.

Response shapes this module relies on (verified against the installed
``polymarket-client`` 0.23.0):
  - ``place_limit_order`` / ``place_market_order`` return either an
    ``AcceptedOrder`` (``ok=True``, ``order_id``, ``status`` in
    ``{"live", "matched", "delayed"}``, ``making_amount`` = USDC spent,
    ``taking_amount`` = shares received) or a ``RejectedOrder``
    (``ok=False``, ``code``, ``message``) -- never raise for an ordinary
    exchange-level rejection with a known machine-readable code. A request
    that fails at the HTTP/protocol level (e.g. the 2026-12-12 signature
    rejection) raises ``RequestRejectedError`` instead.
  - ``get_order`` returns an ``OpenOrder`` with ``.status`` (str) and
    ``.size_matched`` (Decimal).
  - ``cancel_order`` returns a ``CancelOrdersResponse`` with ``.canceled``
    (tuple of order ids) and ``.not_canceled`` (dict of id -> reason).
  - ``get_balance_allowance`` returns a ``BalanceAllowance`` with
    ``.balance`` (int, base units).
  - ``list_account_trades(id=trade_id)`` returns a ``Paginator`` of
    ``ClobTrade`` (``.trader_side`` in ``{"TAKER", "MAKER"}``,
    ``.taker_order_id``, ``.maker_orders`` (tuple of ``MakerOrder``),
    ``.status`` in ``{...,"FAILED"}``).
"""
import logging
import math
from datetime import datetime

log = logging.getLogger(__name__)
from typing import Literal

from polymarket import RequestRejectedError, SigningError, UserInputError

from src.data.polymarket import get_orderbook

#: ``RejectedOrder.code`` value the SDK uses for a FAK/FOK order that matched
#: nothing at all -- a genuine zero fill, not a rejection (issue #1576).
_FAK_NOT_FILLED_CODE = "fak_not_filled"

#: Substring of the ``RequestRejectedError`` message raised when a FAK
#: order finds no match at all (HTTP 400) -- issue #1579, 2026-12-13
#: incident. A genuine zero fill, not a rejection; mapped to 'unfilled'
#: in place_ioc_buy below, same as the RejectedOrder._FAK_NOT_FILLED_CODE
#: case.
_FAK_NO_MATCH_MESSAGE = "no orders found to match with FAK order"


class LiveTrader:
    def __init__(self, client, db=None):
        self.client = client
        self._db = db

    def get_usdc_balance(self) -> float:
        """Return available USDC in the CLOB (internal balance, not on-chain)."""
        bal = self.client.get_balance_allowance(asset_type="COLLATERAL")
        return int(bal.balance) / 1e6

    def place_order(
        self,
        token_id: str,
        side: str,          # "YES" or "NO" -- we always BUY the token
        price_cents: int,   # e.g. 72 -> 0.72 USDC per contract
        size_usdc: float,   # e.g. 5.0 -> spend up to 5 (denominated in USDC)
        *,
        ticker: str,
        station: str = "",
        bracket_low: float = 0.0,
        bracket_high: float = 0.0,
        predicted_price: int = 0,
        predicted_edge: float = 0.0,
        p_yes_raw: "float | None" = None,
        end_date: str = "",
        real_ask_cents: "float | None" = None,
        entry_book_status: "str | None" = None,
    ) -> str:
        """Place a GTC limit order. Returns order_id string.

        ``ticker`` must be the market's real condition id (candidate.bracket.ticker)
        -- required, no synthetic fallback. Issue #977: a prior
        ``f"{station}-order-{order_id[:8]}"`` placeholder, written when the
        caller didn't pass a real ticker, broke Database.has_live_trade_today()'s
        ticker-matched entry-gate query -- it could never match a live order's
        trades row, so a same-day re-entry on a bracket whose open_positions row
        had already been cleaned up (e.g. after a timed-out order was cancelled)
        sailed through unblocked. Making ``ticker`` required (raising before the
        order ever reaches the exchange) means a future caller that forgets it
        fails loudly and immediately instead of silently reintroducing that bug.
        """
        if not ticker:
            raise ValueError("place_order() requires a non-empty ticker (the market's real condition id)")
        price = round(price_cents / 100, 4)
        size = round(size_usdc / price, 2)  # contracts = USDC / price_per_contract
        resp = self.client.place_limit_order(token_id=token_id, price=price, size=size, side="BUY")
        order_id = getattr(resp, "order_id", None) if getattr(resp, "ok", False) else None
        if not order_id:
            raise RuntimeError(f"Order placement failed: {resp}")

        if self._db is not None:
            try:
                now_utc = datetime.utcnow().isoformat() + "Z"
                trade_id = self._db.insert_trade(
                    ts=now_utc,
                    station=station,
                    ticker=ticker,
                    bracket_low=bracket_low,
                    bracket_high=bracket_high,
                    side=side,
                    predicted_price=predicted_price,
                    actual_price=price_cents,
                    predicted_edge=predicted_edge,
                    mode="live",
                    order_id=order_id,
                    capital_before=size_usdc,
                    size_eur=size_usdc,  # issue #746: stake at placement, before any outcome
                    p_yes_raw=p_yes_raw,
                    end_date=end_date or None,
                    real_ask_cents=real_ask_cents,
                    entry_book_status=entry_book_status,
                )
                self._db.open_position(
                    trade_id=trade_id,
                    station=station,
                    ticker=ticker,
                    token_id=token_id,
                    side=side,
                    order_id=order_id,
                    entry_price=price_cents,
                    shares=size,
                    entry_ts=now_utc,
                )
            except Exception as db_err:
                logging.critical(
                    "[live] CRITICAL: order %s placed but DB write failed: %s. "
                    "Position details: token_id=%s side=%s price=%sc size=%s",
                    order_id, db_err, token_id, side, price_cents, size,
                )

        return order_id

    def place_ioc_buy(self, token_id: str, limit_price_cents: int, size_usdc: float) -> dict:
        """Place an immediate-or-cancel BUY order for the H4 favourite-rule
        pilot (issue #1554), migrated to ``polymarket-client`` (issue #1576).
        Returns a fill-result dict; never writes to ``trades``/
        ``open_positions`` and never raises.

        **Order type: FAK, not FOK.** Issue #1554's acceptance criteria
        require a partial fill to count toward exposure/PnL -- FOK can
        never partially fill, so it would silently convert every
        partial-liquidity fill into a full cancel ("unfilled"). Either way
        the order never rests on the book.

        Args:
            token_id: the chosen side's CLOB token id.
            limit_price_cents: integer cents, e.g. quoted ask + slippage cap --
                passed as ``max_price`` (a BUY never fills worse than this).
            size_usdc: stake in USD -- passed directly as the market order's
                ``amount`` (spend target); the SDK determines the share count.

        Returns:
            dict with keys ``order_id`` (str or None), ``status``
            (``"filled"``/``"partial"``/``"unfilled"``/``"rejected"``/
            ``"error"``/``"unknown"``), ``filled_contracts`` (float),
            ``avg_fill_price_cents`` (float or None -- None only when
            ``filled_contracts`` is 0; when ``filled_contracts > 0`` this is
            NEVER None, even if ``making_amount`` is somehow 0 -- it falls
            back to ``limit_price_cents``, logged at WARNING, so exposure/
            settle PnL downstream never silently reads a real fill as $0),
            and ``error`` (str or None, set only on ``"error"``/
            ``"rejected"``/``"unknown"``).

        **Status mapping (issue #1576).**
          - A pre-flight guard in THIS function (non-positive size/price --
            the order is never sent) is ``"error"``.
          - ``place_market_order`` raising ``UserInputError`` (SDK-side
            validation failure, never sent) or ``SigningError`` (could not
            sign, never sent) is also ``"error"`` -- the exchange definitely
            never saw this order.
          - ``place_market_order`` raising ``RequestRejectedError`` (a
            non-success HTTP status -- this is what the 2026-12-12
            signature-rejection incident actually raises) is ``"rejected"``:
            a confirmed, definitive refusal, no funds moved -- UNLESS its
            message contains ``_FAK_NO_MATCH_MESSAGE`` (the 2026-12-13 "no
            orders found to match with FAK order" 400, issue #1579), which
            is a genuine zero fill -- ``"unfilled"``, same as the
            ``code="fak_not_filled"`` case below, and does not count
            toward the consecutive-rejection kill switch.
          - Any OTHER exception from the submit call (timeout, connection
            loss, rate limit, or anything unexpected) is ``"unknown"`` --
            the exchange may have received the order anyway, so this must
            NOT be recorded as ``"error"`` (would wrongly imply zero risk)
            nor silently dropped. Reconciled on a later poll.
          - A returned ``RejectedOrder`` with ``code="fak_not_filled"`` is a
            genuine, confirmed zero fill -- ``"unfilled"``. Any other
            ``RejectedOrder`` code is a genuine rejection -- ``"rejected"``
            (counts toward ``favourite_pilot``'s consecutive-rejection kill
            switch, issue #1576).
          - A returned ``AcceptedOrder`` with ``taking_amount <= 0`` is
            ``"unfilled"``; otherwise ``"filled"`` when
            ``taking_amount`` covers the full requested size, else
            ``"partial"``.

        ``src.strategy.favourite_pilot`` counts ``unknown`` rows at full
        stake toward exposure (never assumed zero-risk) and reconciles them
        on a later poll.
        """
        price = round(limit_price_cents / 100, 4)
        requested_contracts = round(size_usdc / price, 2) if price > 0 else 0.0
        if size_usdc <= 0 or requested_contracts <= 0:
            return {
                "order_id": None, "status": "error",
                "filled_contracts": 0.0, "avg_fill_price_cents": None,
                "error": f"non-positive order size/price (size_usdc={size_usdc}, price={price})",
            }

        try:
            resp = self.client.place_market_order(
                token_id=token_id, side="BUY", amount=str(size_usdc),
                max_price=str(price), order_type="FAK",
            )
        except (UserInputError, SigningError) as e:
            # Validation/signing failure -- the SDK never sent a request.
            log.exception("[pilot-live] pre-flight failed for token %s... -- order never sent", token_id[:14])
            return {
                "order_id": None, "status": "error",
                "filled_contracts": 0.0, "avg_fill_price_cents": None,
                "error": str(e),
            }
        except RequestRejectedError as e:
            # A non-success HTTP status -- usually a confirmed, definitive
            # refusal (this is what the real 2026-12-12 signature rejection
            # raises). Issue #1579 (2026-12-13 incident): a FAK order with
            # no liquidity at the limit price ALSO raises this as HTTP 400
            # "no orders found to match with FAK order. FAK orders are
            # partially filled or killed if no match is found." -- that is
            # a genuine zero fill, not a rejection (same semantics as the
            # RejectedOrder code=_FAK_NOT_FILLED_CODE case below), and must
            # not count toward the #1576 consecutive-rejection kill switch.
            # Every other RequestRejectedError is still 'rejected'.
            if _FAK_NO_MATCH_MESSAGE in str(e):
                log.info("[pilot-live] FAK order unmatched for token %s...: %s", token_id[:14], e)
                return {
                    "order_id": None, "status": "unfilled",
                    "filled_contracts": 0.0, "avg_fill_price_cents": None,
                    "error": None,
                }
            log.warning("[pilot-live] order rejected for token %s...: %s", token_id[:14], e)
            return {
                "order_id": None, "status": "rejected",
                "filled_contracts": 0.0, "avg_fill_price_cents": None,
                "error": str(e),
            }
        except Exception as e:
            # Any other submit-time exception (timeout, connection loss,
            # rate limit, ...) -- the exchange may have received the order
            # anyway, so this must NOT be 'error' nor silently dropped.
            log.exception(
                "[pilot-live] submit failed for token %s... -- exchange may have received it", token_id[:14]
            )
            return {
                "order_id": None, "status": "unknown",
                "filled_contracts": 0.0, "avg_fill_price_cents": None,
                "error": str(e),
            }

        if not getattr(resp, "ok", False):
            code = getattr(resp, "code", None)
            message = getattr(resp, "message", None) or str(resp)
            if code == _FAK_NOT_FILLED_CODE:
                return {
                    "order_id": None, "status": "unfilled",
                    "filled_contracts": 0.0, "avg_fill_price_cents": None,
                    "error": None,
                }
            log.warning("[pilot-live] order rejected for token %s...: %s", token_id[:14], message)
            return {
                "order_id": None, "status": "rejected",
                "filled_contracts": 0.0, "avg_fill_price_cents": None,
                "error": message,
            }

        order_id = getattr(resp, "order_id", None)
        taking_amount = float(getattr(resp, "taking_amount", 0) or 0)
        making_amount = float(getattr(resp, "making_amount", 0) or 0)

        if taking_amount <= 0:
            return {
                "order_id": order_id, "status": "unfilled",
                "filled_contracts": 0.0, "avg_fill_price_cents": None,
                "error": None,
            }

        if making_amount > 0:
            avg_fill_price_cents = round((making_amount / taking_amount) * 100, 4)
        else:
            # Filled but making_amount is somehow 0/missing -- NEVER None
            # (None/0 downstream reads as $0 exposure and $0 settle PnL,
            # hiding real losses from the kill switch). A BUY never fills
            # above its own max_price, so the limit is a safe, conservative
            # (never understates cost) upper bound.
            avg_fill_price_cents = float(limit_price_cents)
            log.warning(
                "[pilot-live] order %s... filled %.4f contracts but making_amount "
                "was 0/missing -- using limit price %sc as the conservative fill price",
                str(order_id)[:12], taking_amount, limit_price_cents,
            )
        status = "filled" if taking_amount >= requested_contracts - 1e-6 else "partial"
        return {
            "order_id": order_id, "status": status,
            "filled_contracts": taking_amount,
            "avg_fill_price_cents": avg_fill_price_cents,
            "error": None,
        }

    def sell_position(self, token_id: str, shares: float) -> tuple[str, int]:
        """Sell NO tokens at the current best bid price.

        Used for METAR-triggered stop-loss exits when the running daily high
        has moved inside the bracket. Raises RuntimeError if no bids exist.
        Returns (order_id, sell_price_cents).
        """
        ob = get_orderbook(token_id)
        bids = ob.get("bids") or []
        if not bids:
            raise RuntimeError(f"No bids for token {token_id[:14]}... -- cannot sell")
        best_bid = max(float(b["price"]) for b in bids)
        sell_price_cents = max(1, min(99, round(best_bid * 100)))
        # Floor (don't round) so submitted size never exceeds available balance.
        # round(6.325713, 2) == 6.33 > wallet 6.325713 -> "invalid maker amount".
        # Floor to 6.32 stays safely under wallet balance.
        size_floored = math.floor(shares * 100) / 100
        resp = self.client.place_limit_order(
            token_id=token_id, price=round(sell_price_cents / 100, 4), size=size_floored, side="SELL",
        )
        order_id = getattr(resp, "order_id", None) if getattr(resp, "ok", False) else None
        if not order_id:
            raise RuntimeError(f"Sell order failed: {resp}")
        return order_id, sell_price_cents

    def get_order_fill_size(self, order_id: str) -> float:
        """Return the shares matched/filled for *order_id* so far (0.0 on error).

        Used after a cancelled IOC sell to detect partial fills before the
        cancel completed.  Never raises.
        """
        try:
            order = self.client.get_order(order_id=order_id)
            size_matched = getattr(order, "size_matched", None)
            return float(size_matched) if size_matched is not None else 0.0
        except Exception as e:
            log.warning("[live] get_order_fill_size %s... error: %s", order_id[:12], e)
            return 0.0

    def get_order_fill_cost_usd(self, order_id: str) -> float:
        """Return the actual USD spent on *order_id*'s own confirmed trades
        (0.0 on error, no trades, or no confirmed trade -- never raises).

        Issue #1341: ``get_order_fill_size()``'s ``size_matched`` tells us
        *how many shares* the CLOB's matching engine matched off-chain, but
        not at what price, nor whether that match actually settled on-chain.
        Two distinct failure modes both make ``filled_shares * placed_price``
        wrong, sometimes by 50%+ of the stake: (1) a GTC BUY limit order
        that crosses the spread matches at a *better* price than its limit;
        (2) Polymarket's CLOB is a hybrid off-chain-match/on-chain-
        settlement exchange, and a trade that matched off-chain can still
        fail to settle on-chain (``ClobTrade.status == "FAILED"``) --
        counting it would overstate real spend.

        Issue #1576: migrated off ``get_order``'s ``associate_trades`` +
        ``client.get_trades(TradeParams(id=...))`` to ``OpenOrder``'s own
        (deprecated but still populated) ``associate_trades`` field plus
        ``client.list_account_trades(id=trade_id)`` -- same shape, same
        maker/taker distinction (issue #1347 below).

        Issue #1347: a trade record's top-level ``size``/``price`` describe
        the *taker's* own order and outcome -- correct to use directly only
        when ``order_id`` IS the taker (``trade.taker_order_id ==
        order_id``). When our order instead filled as a **maker** leg
        (resting liquidity matched by someone else's taker order --
        ``trade.trader_side == "MAKER"``), the top-level fields belong to
        the taker's complementary outcome and must not be used for our own
        cost -- use our own ``trade.maker_orders[]`` leg instead.
        """
        try:
            order = self.client.get_order(order_id=order_id)
        except Exception as e:
            log.warning("[live] get_order_fill_cost_usd %s... order lookup error: %s", order_id[:12], e)
            return 0.0
        trade_ids = getattr(order, "associate_trades", None) or []
        if not trade_ids:
            return 0.0
        total = 0.0
        for trade_id in trade_ids:
            try:
                trades = self.client.list_account_trades(id=trade_id).first_page().items
            except Exception as e:
                log.warning(
                    "[live] get_order_fill_cost_usd %s... trade %s... lookup error: %s",
                    order_id[:12], str(trade_id)[:12], e,
                )
                continue
            for trade in trades or []:
                if getattr(trade, "id", None) != trade_id:
                    continue
                if str(getattr(trade, "status", "") or "").upper() == "FAILED":
                    continue
                if getattr(trade, "taker_order_id", None) == order_id:
                    # We were the taker: the top-level fields are our own fill.
                    legs = [{"matched_amount": getattr(trade, "size", None), "price": getattr(trade, "price", None)}]
                else:
                    # We were a maker leg (possibly alongside other makers
                    # in the same multi-maker match) -- use only our own
                    # entry in maker_orders, never the taker-side totals.
                    legs = [
                        {"matched_amount": getattr(m, "matched_amount", None), "price": getattr(m, "price", None)}
                        for m in (getattr(trade, "maker_orders", None) or [])
                        if getattr(m, "order_id", None) == order_id
                    ]
                if not legs:
                    log.warning(
                        "[live] get_order_fill_cost_usd %s... trade %s... order is neither "
                        "taker nor a maker leg of this trade, skipping",
                        order_id[:12], str(trade_id)[:12],
                    )
                    continue
                for leg in legs:
                    try:
                        total += float(leg.get("matched_amount") or 0) * float(leg.get("price") or 0)
                    except (TypeError, ValueError):
                        continue
        return round(total, 6)

    def sell_position_immediate(
        self, token_id: str, shares: float, aggression_cents: int = 2,
    ) -> "tuple[str, int] | tuple[None, str | None]":
        """Sell NO tokens immediately or not at all — never leaves a resting order.

        Prices the limit *through* the best bid by `aggression_cents` so the
        order still crosses if the top of book ticks down between the orderbook
        fetch and the post (it fills at the resting bids' prices, the limit is
        only a floor). If the order does not match, it is cancelled so a
        falling market can't strand us behind an unfillable resting sell.

        Returns:
          (order_id, limit_price_cents) on fill — actual proceeds are at least
          the limit price.
          (None, order_id) when the order was cancelled (may have partially
          filled) — caller should query get_order_fill_size(order_id) for
          partial fill tracking, then retry on a later poll.
          (None, None) when no order_id is available.
        """
        ob = get_orderbook(token_id)
        bids = ob.get("bids") or []
        if not bids:
            raise RuntimeError(f"No bids for token {token_id[:14]}... -- cannot sell")
        best_bid = max(float(b["price"]) for b in bids)
        best_bid_cents = max(1, min(99, round(best_bid * 100)))
        limit_cents = max(1, best_bid_cents - aggression_cents)
        # See sell_position note: floor to never exceed available balance.
        size_floored = math.floor(shares * 100) / 100
        resp = self.client.place_limit_order(
            token_id=token_id, price=round(limit_cents / 100, 4), size=size_floored, side="SELL",
        )
        order_id = getattr(resp, "order_id", None) if getattr(resp, "ok", False) else None
        if not order_id:
            raise RuntimeError(f"Sell order failed: {resp}")
        status = str(getattr(resp, "status", "") or "").lower()
        if status in ("matched", "filled") or self.check_fill(order_id) == "filled":
            return order_id, limit_cents
        if self.cancel_order(order_id):
            log.info("[live] sell %s... not matched at %sc -- cancelled, will retry",
                     order_id[:12], limit_cents)
            return None, order_id
        # cancel_order() returned False — ambiguous: either the cancel API errored
        # (network blip, order still resting) or the order matched in-flight and the
        # exchange refused the cancel.  Verify via check_fill() before recording sold.
        fill_status = self.check_fill(order_id)
        if fill_status == "filled":
            return order_id, limit_cents
        log.warning(
            "[live] sell %s... cancel returned False but order not confirmed filled "
            "(status=%s) -- leaving position intact for next poll",
            order_id[:12], fill_status,
        )
        return None, order_id

    def cancel_order(self, order_id: str) -> bool:
        """Cancel an open order. Returns True if cancelled.

        Issue #1576: ``polymarket-client``'s ``cancel_order`` raises
        exceptions on failure (network errors, unauthorized, etc.) and
        returns a ``CancelOrdersResponse`` on success, whose ``.canceled``
        tuple lists the order ids that were actually cancelled.
        """
        resp = self.client.cancel_order(order_id=order_id)
        cancelled = order_id in (getattr(resp, "canceled", None) or ())
        if cancelled and self._db is not None:
            self._db.close_position(order_id)
        return cancelled

    def check_fill(self, order_id: str) -> Literal["open", "filled", "cancelled"]:
        """Return current status of an order. Never raises."""
        try:
            order = self.client.get_order(order_id=order_id)
            status = str(getattr(order, "status", "") or "").lower()
            if status in ("matched", "filled"):
                return "filled"
            if status in ("cancelled", "canceled"):
                return "cancelled"
            return "open"
        except Exception as e:
            log.warning("[live] check_fill %s... error: %s", order_id[:12], e)
            return "open"  # Assume still open on error -- will retry

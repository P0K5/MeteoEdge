"""Live order execution via Polymarket CLOB."""
import logging
import math
from datetime import datetime

log = logging.getLogger(__name__)
from typing import Literal

from py_clob_client_v2 import ClobClient
from py_clob_client_v2.clob_types import (
    AssetType,
    BalanceAllowanceParams,
    CreateOrderOptions,
    OrderArgs,
    OrderPayload,
    OrderType,
    TradeParams,
)

from src.data.polymarket import get_orderbook


class LiveTrader:
    def __init__(self, client: ClobClient, db=None):
        self.client = client
        self._db = db

    def _order_options(self, token_id: str) -> CreateOrderOptions:
        try:
            tick_size = self.client.get_tick_size(token_id)
            neg_risk = self.client.get_neg_risk(token_id)
        except Exception:
            log.exception("[live] could not read tick size / neg_risk for token %s -- order not placed", token_id)
            raise
        if tick_size is None or neg_risk is None:
            raise RuntimeError(f"exchange returned no tick size or neg_risk for token {token_id} -- order not placed")
        return CreateOrderOptions(tick_size=tick_size, neg_risk=neg_risk)

    def get_usdc_balance(self) -> float:
        """Return available USDC in the CLOB (internal balance, not on-chain)."""
        bal = self.client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
        return int(bal["balance"]) / 1e6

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
    ) -> str:
        """Place a GTC limit order. Returns order_id string.

        ``ticker`` must be the market's real condition id (candidate.bracket.ticker)
        -- required, no synthetic fallback. Issue #977: a prior
        ``f"{station}-order-{order_id[:8]}"`` placeholder, written when the caller
        didn't pass a real ticker, broke Database.has_live_trade_today()'s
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
        args = OrderArgs(
            token_id=token_id,
            price=price,
            size=size,
            side="BUY",  # Always BUY YES or NO tokens -- never short
        )
        options = self._order_options(token_id)
        resp = self.client.create_and_post_order(args, options)
        order_id = resp.get("orderID") or resp.get("id")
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
                    "[live] CRITICAL: CLOB order %s placed but DB write failed: %s. "
                    "Position details: token_id=%s side=%s price=%sc size=%s",
                    order_id, db_err, token_id, side, price_cents, size,
                )

        return order_id

    def place_ioc_buy(self, token_id: str, limit_price_cents: int, size_usdc: float) -> dict:
        """Place an immediate-or-cancel BUY limit order for the H4 favourite-
        rule pilot (issue #1554). Returns a fill-result dict; never writes to
        ``trades``/``open_positions`` and never raises.

        **Order type: FAK, not FOK.** Both are supported by the installed
        ``py_clob_client_v2`` for a V2 limit order (``OrderArgsV2`` built via
        ``create_order()``): ``clob_types.OrderType`` defines
        ``GTC``/``FOK``/``GTD``/``FAK``, and ``create_and_post_order()`` /
        ``post_order()`` pass ``order_type`` straight through to the exchange
        payload (``order_to_json_v2``'s ``orderType`` field) with no
        limit-vs-market restriction -- the only ``order_type`` guard in
        ``post_order()`` is "post_only is not supported for FOK/FAK", which
        does not apply here (``post_only`` is never set). FAK (fill-and-kill:
        a partial fill is allowed, the unmatched remainder is cancelled by
        the exchange) is required rather than FOK (fill-or-kill: all-or-
        nothing) because issue #1554's own acceptance criteria require a
        partial fill to count toward exposure/PnL -- FOK can never partially
        fill, so it would silently convert every partial-liquidity fill into
        a full cancel ("unfilled") and understate what's actually achievable.
        Either way the order never rests on the book (the issue's "stake/
        limit contracts" requirement).

        Args:
            token_id: the chosen side's CLOB token id.
            limit_price_cents: integer cents, e.g. quoted ask + slippage cap.
            size_usdc: stake in USD -- converted to contracts at the limit
                price (same ``round(size_usdc / price, 2)`` convention as
                ``place_order``).

        Returns:
            dict with keys ``order_id`` (str or None), ``status``
            (``"filled"``/``"partial"``/``"unfilled"``/``"rejected"``/
            ``"error"``/``"unknown"``), ``filled_contracts`` (float),
            ``avg_fill_price_cents`` (float or None -- None only when
            ``filled_contracts`` is 0; amended 2026-12-06, point 5: when
            ``filled_contracts > 0`` this is NEVER None, even if the cost
            lookup fails -- it falls back to ``limit_price_cents``, logged
            at WARNING, so exposure/settle PnL downstream never silently
            reads a real fill as $0), and ``error`` (str or None, set only
            on ``"error"``/``"rejected"``/``"unknown"``).

        **``unknown`` (amended 2026-12-06, issue #1554's real-money-safety
        review).** Used whenever the fill outcome genuinely cannot be
        confirmed, as opposed to a confirmed zero: (a) the submit call
        itself (``create_and_post_order``) raised -- the exchange may still
        have received the order (e.g. a timeout after send), so this is
        NOT the same as the pre-flight ``"error"`` case below, which can
        only happen before the order is ever sent; (b) an ``order_id`` was
        returned but the fill-status lookup (``client.get_order``) itself
        raised, as distinct from a lookup that *succeeds* and reports zero
        matched (a genuine ``"unfilled"``). ``src.strategy.favourite_pilot``
        counts ``unknown`` rows at full stake toward exposure (never
        assumed zero-risk) and reconciles them on a later poll.
        """
        price = round(limit_price_cents / 100, 4)
        size = round(size_usdc / price, 2) if price > 0 else 0.0
        if size <= 0:
            return {
                "order_id": None, "status": "rejected",
                "filled_contracts": 0.0, "avg_fill_price_cents": None,
                "error": f"non-positive order size ({size}) for price {price}",
            }

        try:
            args = OrderArgs(token_id=token_id, price=price, size=size, side="BUY")
            options = self._order_options(token_id)
        except Exception as e:
            # Pre-flight only -- the order was never sent to the exchange,
            # so this is unambiguous: 'error', never 'unknown'.
            log.exception("[pilot-live] pre-flight failed for token %s... -- order never sent", token_id[:14])
            return {
                "order_id": None, "status": "error",
                "filled_contracts": 0.0, "avg_fill_price_cents": None,
                "error": str(e),
            }

        try:
            resp = self.client.create_and_post_order(args, options, order_type=OrderType.FAK)
        except Exception as e:
            # The submit call itself raised -- the exchange may have
            # received the order anyway (e.g. a timeout after send), so
            # this must NOT be recorded as 'error' (which would imply
            # zero risk) nor silently dropped. 'unknown' -- reconciled on
            # a later poll via a wallet-position lookup (no order_id to
            # retry a fill-status check against).
            log.exception(
                "[pilot-live] submit failed for token %s... -- exchange may have received it", token_id[:14]
            )
            return {
                "order_id": None, "status": "unknown",
                "filled_contracts": 0.0, "avg_fill_price_cents": None,
                "error": str(e),
            }

        order_id = (resp or {}).get("orderID") or (resp or {}).get("id")
        if not order_id:
            log.warning("[pilot-live] order rejected for token %s...: %s", token_id[:14], resp)
            return {
                "order_id": None, "status": "rejected",
                "filled_contracts": 0.0, "avg_fill_price_cents": None,
                "error": f"no order id in response: {resp}",
            }

        try:
            order = self.client.get_order(order_id)
        except Exception as e:
            # The lookup itself failed -- NOT the same as a lookup that
            # succeeds and reports zero matched. We have a real order_id,
            # so a later poll's reconciliation can retry this directly.
            log.warning("[pilot-live] fill-status lookup failed for order %s...: %s", order_id[:12], e)
            return {
                "order_id": order_id, "status": "unknown",
                "filled_contracts": 0.0, "avg_fill_price_cents": None,
                "error": str(e),
            }

        filled_contracts = 0.0
        for field in ("size_matched", "matched_amount", "filled_size", "size_filled"):
            val = (order or {}).get(field)
            if val is not None:
                try:
                    filled_contracts = float(val)
                except (TypeError, ValueError):
                    filled_contracts = 0.0
                break

        if filled_contracts <= 0:
            return {
                "order_id": order_id, "status": "unfilled",
                "filled_contracts": 0.0, "avg_fill_price_cents": None,
                "error": None,
            }

        fill_cost_usd = self.get_order_fill_cost_usd(order_id)  # never raises -- 0.0 on its own failure
        if fill_cost_usd:
            avg_fill_price_cents = round((fill_cost_usd / filled_contracts) * 100, 4)
        else:
            # Amended 2026-12-06 (#1562 review, point 5): contracts ARE
            # filled but the cost lookup returned 0/failed -- this must
            # NEVER be None (None/0 downstream reads as $0 exposure and $0
            # settle PnL, hiding real losses from the kill switch). A BUY
            # never fills above its own limit price, so the limit is a
            # safe, conservative (never understates cost) upper bound.
            avg_fill_price_cents = float(limit_price_cents)
            log.warning(
                "[pilot-live] order %s... filled %.4f contracts but cost lookup "
                "returned 0/failed -- using limit price %sc as the conservative fill price",
                order_id[:12], filled_contracts, limit_price_cents,
            )
        status = "filled" if filled_contracts >= size - 1e-6 else "partial"
        return {
            "order_id": order_id, "status": status,
            "filled_contracts": filled_contracts,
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
        args = OrderArgs(
            token_id=token_id,
            price=round(sell_price_cents / 100, 4),
            size=size_floored,
            side="SELL",
        )
        options = self._order_options(token_id)
        resp = self.client.create_and_post_order(args, options)
        order_id = resp.get("orderID") or resp.get("id")
        if not order_id:
            raise RuntimeError(f"Sell order failed: {resp}")
        return order_id, sell_price_cents

    def get_order_fill_size(self, order_id: str) -> float:
        """Return the shares matched/filled for *order_id* so far (0.0 on error).

        Used after a cancelled IOC sell to detect partial fills before the
        cancel completed.  Never raises.
        """
        try:
            order = self.client.get_order(order_id)
            for field in ("size_matched", "matched_amount", "filled_size", "size_filled"):
                val = order.get(field)
                if val is not None:
                    return float(val)
            return 0.0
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
        (the #1336 approximation) wrong, sometimes by 50%+ of the stake:
        (1) a GTC BUY limit order that crosses the spread matches at a
        *better* price than its limit -- the placed price is only ever an
        upper bound; (2) Polymarket's CLOB is a hybrid off-chain-match /
        on-chain-settlement exchange, and a trade that matched off-chain can
        still fail to settle on-chain (``py_clob_client_v2.client`` already
        has its own ``FAILED_TRADE_STATUS = "FAILED"`` handling for exactly
        this, used internally by ``post_order()``'s settlement-hash
        resolution) -- counting it would overstate real spend.

        This walks the order's own ``associate_trades`` (the order's trade
        ids, same field ``post_order()`` resolves internally) via
        ``client.get_trades(TradeParams(id=...))``, and sums the cost of
        *our own leg* of every trade that is NOT ``status == "FAILED"`` --
        the exchange's own record of what actually executed, captured
        synchronously at the same call site that already queries fill
        state (no later reconstruction needed).

        Issue #1347: a trade record's top-level ``size``/``price`` describe
        the *taker's* own order and outcome -- correct to use directly only
        when ``order_id`` IS the taker (``trade["taker_order_id"] ==
        order_id``). When our order instead filled as a **maker** leg
        (resting liquidity matched by someone else's taker order --
        ``trade["trader_side"] == "MAKER"``), the top-level fields belong
        to the taker's complementary outcome (e.g. YES @ 0.79 for a trade
        where we supplied NO @ 0.21 -- prices sum to ~1, they are not
        interchangeable) and must not be used for our own cost. Verified
        against real production trades for the 3 corrupted rows in the
        issue (#334/#336/#338): each was a maker fill split across two
        trade events, and summing the top-level (taker-side) ``size *
        price`` instead of our own ``maker_orders[]`` leg reproduces the
        exact ~3.76x/~2.03x overcounts recorded in the DB. This is a
        wrong-field bug, not a duplicate-row one -- each ``trade_id``
        resolves to exactly one trade record.
        """
        try:
            order = self.client.get_order(order_id) or {}
        except Exception as e:
            log.warning("[live] get_order_fill_cost_usd %s... order lookup error: %s", order_id[:12], e)
            return 0.0
        trade_ids = order.get("associate_trades") or []
        if not trade_ids:
            return 0.0
        total = 0.0
        for trade_id in trade_ids:
            try:
                trades = self.client.get_trades(TradeParams(id=trade_id), only_first_page=True)
            except Exception as e:
                log.warning(
                    "[live] get_order_fill_cost_usd %s... trade %s... lookup error: %s",
                    order_id[:12], str(trade_id)[:12], e,
                )
                continue
            for trade in trades or []:
                if trade.get("id") != trade_id:
                    continue
                if str(trade.get("status") or "").upper() == "FAILED":
                    continue
                if trade.get("taker_order_id") == order_id:
                    # We were the taker: the top-level fields are our own fill.
                    legs = [{"matched_amount": trade.get("size"), "price": trade.get("price")}]
                else:
                    # We were a maker leg (possibly alongside other makers
                    # in the same multi-maker match) -- use only our own
                    # entry in maker_orders, never the taker-side totals.
                    legs = [
                        m for m in (trade.get("maker_orders") or [])
                        if m.get("order_id") == order_id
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
        args = OrderArgs(
            token_id=token_id,
            price=round(limit_cents / 100, 4),
            size=size_floored,
            side="SELL",
        )
        options = self._order_options(token_id)
        resp = self.client.create_and_post_order(args, options)
        order_id = resp.get("orderID") or resp.get("id")
        if not order_id:
            raise RuntimeError(f"Sell order failed: {resp}")
        status = (resp.get("status") or "").lower()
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

        Uses py_clob_client_v2's cancel_order API which raises exceptions
        on failure (network errors, unauthorized, etc.).
        """
        payload = OrderPayload(orderID=order_id)
        resp = self.client.cancel_order(payload)
        # If cancel_order() doesn't raise, treat as successful
        # Response may be None or a dict depending on exchange response
        cancelled = resp is not None and not resp.get("error")
        if cancelled and self._db is not None:
            self._db.close_position(order_id)
        return cancelled

    def check_fill(self, order_id: str) -> Literal["open", "filled", "cancelled"]:
        """Return current status of an order. Never raises."""
        try:
            order = self.client.get_order(order_id)
            status = (order.get("status") or "").lower()
            if status in ("matched", "filled"):
                return "filled"
            if status in ("cancelled", "canceled"):
                return "cancelled"
            return "open"
        except Exception as e:
            log.warning("[live] check_fill %s... error: %s", order_id[:12], e)
            return "open"  # Assume still open on error -- will retry

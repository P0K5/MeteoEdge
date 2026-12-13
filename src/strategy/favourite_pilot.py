"""H4 favourite-rule pilot engine -- paper mode (issue #1553, epic #1558).

**Context.** #1545 is a pre-registered forward test of a model-free
favourite-longshot rule (see ``src.scripts.favourite_rule_eval`` for the full
analysis). This module is the LIVE engine that runs the same rule every poll
cycle and records each decision -- but, in this issue, only ever in paper
mode: no real order is ever placed. Live execution is #1554.

**Isolation (issue #1553's own requirement).** ``run_favourite_pilot`` never
raises -- any failure is logged and swallowed so a bug here can never take
down the main poll loop. It writes to the ``fav_pilot_orders`` table only;
it never touches ``trades``, ``open_positions``, a scanner gate, a
``Candidate``, or any shadow/live trade.

**Rule.** For every ``direction='high'`` bracket snapshot the scanner
produced this poll (the same rows ``src.scripts.run`` appends to
``logs/snapshots``):

1. *Qualifying:* either side's ask is in ``[FAV_PILOT_ASK_MIN_CENTS,
   FAV_PILOT_ASK_MAX_CENTS]`` (inclusive). If both sides qualify, the higher
   ask is taken -- same tie-break as
   ``favourite_rule_eval.select_first_qualifying_entries``.
2. *Each ticker is decided exactly once,* at its first qualifying poll
   (``fav_pilot_orders.UNIQUE(ticker)``). A market skipped because of a cap
   is never entered later -- this keeps paper-mode results directly
   comparable to the #1545 backtest.
3. *Decision = entered unless a cap blocks it.* Caps are checked in this
   order, each against the live ``fav_pilot_orders`` table (so caps always
   see every decision already made this run, including earlier in the same
   poll):

   - ``cap_city_day``: already entered ``FAV_PILOT_MAX_PER_CITY_DAY`` markets
     for ``(station, market_date)`` -- the market's own settlement date
     (``snap["date"]``, already ``Candidate.market_date``/``_decision_date``,
     issue #1543), not the UTC entry date.
   - ``cap_daily``: already entered ``FAV_PILOT_MAX_TRADES_PER_DAY`` markets
     today (UTC day of the decision).
   - ``cap_exposure``: open (unsettled) entered stake + this stake would
     exceed ``FAV_PILOT_MAX_OPEN_EXPOSURE_USD``.

**Paper fill.** An ``entered`` row gets ``status='paper'``,
``requested_contracts = filled_contracts = stake_usd / (ask_cents/100)``,
``avg_fill_price_cents = quoted ask``, and
``fee_usd = filled_contracts * fee_fraction(ask/100)`` (Polymarket's 1%
weather taker rate, issue #1544, via
``src.scripts.favourite_rule_eval.fee_fraction`` -- the same pre-registered
fee constant #1545 scored against). ``skipped`` rows are recorded too, with
``skip_reason`` set and no order-fill fields populated.

**live mode (issue #1554).** ``FAV_PILOT_MODE=live`` places a real
immediate-or-cancel BUY order (``LiveTrader.place_ioc_buy``, FAK) for each
``entered`` decision, after the same cap checks plus two live-only safety
checks (wallet balance, market minimum order size) -- any failure is
recorded as a normal ``skipped`` decision with the matching ``skip_reason``,
exactly like a cap failure. ``run_favourite_pilot`` requires a ``live_trader``
(the same ``LiveTrader``/CLOB client the main bot's own ``--live`` mode
uses) to do anything in live mode -- if the bot process itself is not
running with ``--live`` (so no ``LiveTrader`` exists), live mode behaves
like ``off`` and logs one WARNING per process, same latch pattern as the
pre-#1554 "not implemented yet" placeholder. A daily realized-loss kill
switch (``FAV_PILOT_DAILY_LOSS_LIMIT_USD``) is checked before every live
order and after every settle run; tripping it sets ``FAV_PILOT_MODE=off``,
records ``FAV_PILOT_KILL_SWITCH_TRIPPED_AT``/``_REASON`` in ``bot_config``,
and writes a ``guardrail_events`` row. A second, independent kill switch
(issue #1576) trips on ``CONSECUTIVE_REJECTION_LIMIT`` (3) consecutive
``rejected``/``error`` live order outcomes -- persisted across polls via
``db.fav_pilot_live_trailing_rejections()`` (not an in-process counter:
the 2026-12-12 incident's orders arrived 1-2 per poll, hours apart, so a
per-poll counter would never reach the threshold), using the same
``bot_config``/``guardrail_events`` mechanism -- this catches the
2026-12-12 incident (every order rejected by the exchange, zero realized
PnL impact) that the loss-based switch cannot. Pilot live positions are isolated
from the existing live-trading machinery by construction: this module never
calls ``db.insert_trade()``/``db.open_position()``, and
``src.execution.order_manager``'s wallet reconciliation explicitly excludes
every ``mode='live'`` pilot ``token_id`` (``Database.fav_pilot_live_token_ids``).

**Settlement.** ``settle_pilot_orders(db)`` is called from the existing
daily settle job (``src.scripts.settle``, same timer as
``settle_live_trades``/``settle_shadow_trades`` -- no new unit). It resolves
every unsettled ``entered`` row via
``src.scripts.favourite_rule_eval.load_outcomes`` (``market_resolutions``,
falling back to the Gamma cache) and fills in ``resolved_yes``, ``won``,
``pnl_usd``, ``settled_at``. Idempotent: only rows with ``settled_at IS
NULL`` are ever touched.

**Hourly settlement (issue #1567).** The daily settle job alone leaves a
position open for up to ~23h after Polymarket has already resolved it
(resolutions reach ``market_resolutions``/the Gamma cache only once a day),
which locks up ``FAV_PILOT_MAX_OPEN_EXPOSURE_USD`` and directly costs
trades. ``maybe_settle_pilot_orders_hourly(db)`` is called from the bot poll
loop (``src.scripts.run.poll_once``) and settles at most once per
``HOURLY_SETTLE_INTERVAL_SECONDS`` via a module-level monotonic-time guard;
``src.scripts.resolve_bracket_outcomes.main`` also calls
``settle_pilot_orders(db, fetch_gamma_live=True)`` once per run, right after
it resolves its own outcomes. Both hourly paths pass
``fetch_gamma_live=True``, which fetches outcomes directly from the Gamma
API (batched ``condition_ids``, ``closed=true``) for the open pilot tickers
only, before falling back to ``load_outcomes`` for anything Gamma didn't
resolve -- this is what actually closes the "resolution lands once a day"
gap rather than just removing the 12:00-vs-13:00 skew. A market only
counts as resolved here when ``closed`` is true AND ``outcomePrices`` is
exactly ``["1", "0"]`` or ``["0", "1"]`` -- never a provisional/fractional
price. Both hooks are isolated: a failure never raises into the poll loop
or the resolve-outcomes job, and neither changes settle math, caps, or the
live/paper decision logic.
"""
from __future__ import annotations

import json
import logging
import os
import statistics
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

from pathlib import Path

from src.config import (
    CONFIG_DEFAULTS,
    HTTP_TIMEOUT_SECONDS,
    POLYMARKET_GAMMA_API,
    SNAPSHOTS_JSONL,
    get_live_config,
)
from src.data.polymarket import get_orderbook
from src.http_client import fetch
from src.scripts.favourite_rule_eval import (
    DEFAULT_DB_PATH,
    DEFAULT_FEE_RATE,
    DEFAULT_GAMMA_CACHE_PATH,
    ISSUE_1545_T0,
    build_trade_rows,
    clustered_bootstrap,
    fee_fraction,
    load_outcomes,
    load_snapshots,
    select_first_qualifying_entries,
)

log = logging.getLogger(__name__)

#: FAV_PILOT_MODE values (issue #1553's own CONFIG_DEFAULTS table).
MODE_OFF = "off"
MODE_PAPER = "paper"
MODE_LIVE = "live"

#: Skip reasons, checked in this exact order every poll.
CAP_CITY_DAY = "cap_city_day"
CAP_DAILY = "cap_daily"
CAP_EXPOSURE = "cap_exposure"

#: Live-only pre-order safety-check skip reasons (issue #1554), checked
#: after the three caps above (same "skip with a reason, never place the
#: order" mechanism -- a permanent decision via UNIQUE(ticker), exactly
#: like a cap skip).
SKIP_INSUFFICIENT_BALANCE = "insufficient_balance"
SKIP_BELOW_MIN_ORDER_SIZE = "below_min_order_size"
SKIP_NO_TOKEN_ID = "no_token_id"
#: Amended 2026-12-06 per the #1562 review, point 3: the main live book
#: already holds (or already traded today) this exact ticker/token --
#: checked before the balance/min-order-size network calls, alongside the
#: three caps, since it's a cheap DB-only check.
SKIP_MAIN_BOOK_POSITION = "main_book_position"

#: guardrail_events event_type for the daily-loss kill switch (issue #1554).
KILL_SWITCH_EVENT_TYPE = "fav_pilot_kill_switch"

#: guardrail_events reason tag for the consecutive-order-rejection kill
#: switch (issue #1576).
CONSECUTIVE_REJECTIONS_REASON = "consecutive_order_rejections"

#: Number of consecutive rejected/error live pilot orders that trips the
#: kill switch (issue #1576). The 2026-12-12 pilot incident burned 13
#: markets and 13 daily-cap slots placing orders that were ALL rejected
#: (bad POLY_1271 signatures) -- this stops that bleed after 3, independent
#: of (and in addition to) the daily realized-loss kill switch above, which
#: cannot trip on rejected orders (they never cost any realized PnL).
CONSECUTIVE_REJECTION_LIMIT = 3

#: Module-level latch (issue #1554) so the "FAV_PILOT_MODE=live but no
#: live_trader is available this process" WARNING is logged once per
#: process, not once per poll. Replaces the pre-#1554 "live mode isn't
#: implemented at all" placeholder latch, now that live mode IS
#: implemented but still requires the bot's own --live LiveTrader to do
#: anything.
_warned_live_no_trader = False

#: Amended 2026-12-06 per the #1562 review, point 1: a status='unknown'
#: row still unresolved after this many hours is logged at ERROR, once
#: per process per row (flood-protected via _unknown_stale_warned_ids),
#: rather than every poll.
UNKNOWN_STALE_HOURS = 24
_unknown_stale_warned_ids: set = set()


def select_qualifying_side(
    row: dict, lo_cents: int, hi_cents: int,
) -> "tuple[str, int] | None":
    """Return ``(side, ask_cents)`` for the qualifying side of *row*, or
    ``None`` if neither side qualifies.

    Mirrors ``favourite_rule_eval.select_first_qualifying_entries``'s
    per-row selection (same ``[lo_cents, hi_cents]`` inclusive band; the
    higher ask is taken when both sides qualify) -- but evaluated one row
    at a time, for a live poll, rather than over a historical stream. This
    is what makes the acceptance criterion "paper-mode selection is
    identical to H4 Rule A when every cap is unlimited" hold by
    construction rather than by coincidence.
    """
    yes_ask = row.get("yes_ask")
    no_ask = row.get("no_ask")
    candidates: "list[tuple[str, int]]" = []
    if isinstance(yes_ask, (int, float)) and lo_cents <= yes_ask <= hi_cents:
        candidates.append(("YES", int(yes_ask)))
    if isinstance(no_ask, (int, float)) and lo_cents <= no_ask <= hi_cents:
        candidates.append(("NO", int(no_ask)))
    if not candidates:
        return None
    return max(candidates, key=lambda c: c[1])


def run_favourite_pilot(
    snapshots: "list[dict]", db, poll_ts: "str | None" = None, live_trader=None,
) -> None:
    """Evaluate this poll's bracket rows against the H4 favourite-rule pilot.

    Isolated by design (issue #1553): any failure is logged here and never
    raised into ``src.scripts.run.poll_once``'s main loop.

    ``live_trader`` (issue #1554): the SAME ``LiveTrader`` instance the
    main bot's own ``--live`` mode uses (same CLOB client, same wallet).
    Only consulted when ``FAV_PILOT_MODE=live`` -- ``None`` in paper/off
    mode has no effect. If ``FAV_PILOT_MODE=live`` but ``live_trader`` is
    ``None`` (the bot process itself is not running with ``--live``), live
    mode behaves exactly like ``off``.
    """
    try:
        _run_favourite_pilot(snapshots, db, poll_ts, live_trader)
    except Exception:
        log.exception("[favourite_pilot] poll failed -- isolated, not raised")


def _maybe_trip_kill_switch(db, live_cfg: dict, now_iso: str) -> bool:
    """Trip the daily realized-loss kill switch if today's settled
    ``mode='live'`` pilot PnL is at or below ``-FAV_PILOT_DAILY_LOSS_LIMIT_USD``
    (issue #1554, amended by design spec #1559).

    Called both after every settle run (``settle_pilot_orders``) and before
    every live order placement (this module's live branch) -- only REALIZED
    losses count, never an unrealized mark-to-market.

    On trip: sets ``FAV_PILOT_MODE=off``, records
    ``FAV_PILOT_KILL_SWITCH_TRIPPED_AT`` (UTC ISO) and
    ``FAV_PILOT_KILL_SWITCH_REASON`` in ``bot_config`` (plain keys, not
    ``CONFIG_DEFAULTS``/``_CONFIG_META`` -- the dashboard Config tab has no
    "read-only" field support yet, so per #1559's amendment these are
    informational-only, read directly from ``bot_config`` rather than
    exposed as a tunable), and writes one ``guardrail_events`` row.
    Per #1559: these two keys are NEVER cleared on a later re-enable --
    only a fresh trip overwrites them.

    Returns True if the pilot is (now, or already) in a tripped-off state
    for today's realized loss -- the caller should not place/decide any
    further live orders this call.
    """
    limit = float(
        live_cfg.get("FAV_PILOT_DAILY_LOSS_LIMIT_USD", CONFIG_DEFAULTS["FAV_PILOT_DAILY_LOSS_LIMIT_USD"])
    )
    today = str(now_iso)[:10]
    try:
        realized = db.fav_pilot_live_realized_pnl_usd(today)
    except Exception:
        log.exception("[favourite_pilot] kill-switch PnL check failed -- treating as not tripped")
        return False

    if realized > -limit:
        return False

    if db.get_config("FAV_PILOT_MODE") == MODE_OFF:
        # Already off (either a prior trip today, or the operator turned it
        # off themselves) -- don't re-log/re-trip within the same call chain.
        return True

    reason = f"daily_loss_limit: {realized:.2f} <= -{limit:.2f}"
    _trip_kill_switch(db, now_iso, reason, realized, -limit)
    return True


def _trip_kill_switch(db, now_iso: str, reason: str, value: float, threshold: float) -> None:
    """Common trip action shared by every ``favourite_pilot`` kill switch
    (issue #1554's daily realized-loss switch, issue #1576's consecutive-
    order-rejection switch): ``FAV_PILOT_MODE`` -> ``off``, the two
    informational ``bot_config`` markers, and one ``guardrail_events`` row.
    Callers are responsible for their own "already off" short-circuit --
    this always writes.
    """
    db.set_config("FAV_PILOT_MODE", MODE_OFF)
    db.set_config("FAV_PILOT_KILL_SWITCH_TRIPPED_AT", now_iso)
    db.set_config("FAV_PILOT_KILL_SWITCH_REASON", reason)
    try:
        db.log_guardrail_event(now_iso, "GLOBAL", KILL_SWITCH_EVENT_TYPE, value, threshold, ticker=reason[:200])
    except Exception:
        log.exception("[favourite_pilot] kill-switch guardrail_event write failed")
    log.error("[favourite_pilot] KILL SWITCH TRIPPED -- %s -- FAV_PILOT_MODE set to 'off'", reason)


def _maybe_trip_consecutive_rejection_kill_switch(db, now_iso: str, consecutive_count: int) -> bool:
    """Trip the kill switch if ``consecutive_count`` live pilot orders in a
    row have come back ``rejected``/``error`` (issue #1576).

    ``consecutive_count`` comes from ``db.fav_pilot_live_trailing_rejections()``
    -- a persisted, cross-poll count, not an in-process counter (amended
    per PM review: the real incident's orders arrived 1-2 per poll, hours
    apart, so an in-process counter reset every poll would never reach the
    trip threshold).

    Independent of ``_maybe_trip_kill_switch``'s daily realized-loss check
    above -- a string of rejected orders costs zero realized PnL (no funds
    ever moved), so the loss-based switch can never catch the exact
    2026-12-12 incident (13 straight HTTP-400 signature rejections) this
    guards against.

    Returns True if the pilot is (now, or already) tripped off for this.
    """
    if consecutive_count < CONSECUTIVE_REJECTION_LIMIT:
        return False
    if db.get_config("FAV_PILOT_MODE") == MODE_OFF:
        # Already off -- don't re-log/re-trip within the same call chain.
        return True
    reason = (
        f"{CONSECUTIVE_REJECTIONS_REASON}: {consecutive_count} consecutive "
        f"rejected/error live orders (limit {CONSECUTIVE_REJECTION_LIMIT})"
    )
    _trip_kill_switch(db, now_iso, reason, float(consecutive_count), float(CONSECUTIVE_REJECTION_LIMIT))
    return True


def _place_live_order(
    live_trader,
    token_id: "str | None",
    ask_cents: int,
    stake_usd: float,
    max_slippage_cents: int,
    requested_contracts: "float | None",
) -> dict:
    """Run issue #1554's live-only pre-order safety checks and, if they all
    pass, place the IOC buy.

    Returns either ``{"skip_reason": ...}`` (no order attempted -- caller
    records a normal ``skipped`` decision) or the fill-result dict to merge
    straight into ``insert_fav_pilot_order``'s kwargs (``order_id``,
    ``status``, ``filled_contracts``, ``avg_fill_price_cents``, ``fee_usd``).
    Never raises -- every branch degrades to a skip reason or an
    ``error``-status fill rather than propagating.
    """
    if not token_id:
        return {"skip_reason": SKIP_NO_TOKEN_ID}
    if requested_contracts is None or requested_contracts <= 0:
        return {"skip_reason": SKIP_BELOW_MIN_ORDER_SIZE}

    try:
        balance = live_trader.get_usdc_balance()
    except Exception:
        log.exception("[favourite_pilot] wallet balance check failed -- skipping live entry")
        return {"skip_reason": SKIP_INSUFFICIENT_BALANCE}
    if balance < stake_usd:
        return {"skip_reason": SKIP_INSUFFICIENT_BALANCE}

    try:
        ob = get_orderbook(token_id)
        min_order_size = float(ob.get("min_order_size") or 0.0)
    except Exception:
        log.exception("[favourite_pilot] orderbook/min-order-size check failed -- skipping live entry")
        return {"skip_reason": SKIP_BELOW_MIN_ORDER_SIZE}
    if min_order_size > 0 and requested_contracts < min_order_size:
        return {"skip_reason": SKIP_BELOW_MIN_ORDER_SIZE}

    limit_cents = min(99, int(ask_cents) + int(max_slippage_cents))
    try:
        fill = live_trader.place_ioc_buy(token_id, limit_cents, stake_usd)
    except Exception as e:
        # place_ioc_buy() already catches its own exceptions and returns
        # status='error' -- this is belt-and-suspenders only (issue #1554's
        # own acceptance criterion: "an exception records status='error'
        # and does not crash the poll loop").
        log.exception("[favourite_pilot] place_ioc_buy raised unexpectedly")
        fill = {"order_id": None, "status": "error", "filled_contracts": 0.0,
                "avg_fill_price_cents": None, "error": str(e)}

    filled_contracts = fill.get("filled_contracts") or 0.0
    avg_fill_price_cents = fill.get("avg_fill_price_cents")
    fee_usd = (
        filled_contracts * fee_fraction(avg_fill_price_cents / 100.0, DEFAULT_FEE_RATE)
        if filled_contracts and avg_fill_price_cents is not None else 0.0
    )
    return {
        "order_id": fill.get("order_id"),
        "status": fill.get("status") or "error",
        "filled_contracts": filled_contracts,
        "avg_fill_price_cents": avg_fill_price_cents,
        "fee_usd": fee_usd,
    }


def _main_book_overlap(
    db, station: str, ticker: str, side: str, market_date: str, token_id: "str | None",
) -> bool:
    """True if the bot's OWN main live book already holds an open position
    or has a live trade today for this ticker/token (issue #1554's
    2026-12-06 amendment, point 3).

    Required because ``fav_pilot_live_token_ids()``'s reconciliation
    exclusion (point 2) hides a token from wallet reconciliation once the
    pilot holds it -- but a ``token_id`` is NOT unique to the pilot; it can
    just as easily be the main book's own real position. Without this
    check, the pilot could enter a market the bot already holds, and the
    exclusion would then hide THAT overlap from reconciliation too. Fails
    closed: any lookup error is treated as an overlap (skip), never as
    "no overlap" (real-money safety over availability).
    """
    try:
        if token_id and db.get_open_position_by_token(token_id):
            return True
    except Exception:
        log.exception("[favourite_pilot] main-book open-position check failed -- treating as overlap")
        return True
    try:
        if db.has_live_trade_today(station, ticker, side, market_date):
            return True
    except Exception:
        log.exception("[favourite_pilot] main-book live-trade-today check failed -- treating as overlap")
        return True
    return False


def _wallet_token_sizes() -> "dict[str, float]":
    """Map ``token_id -> current wallet size`` via the shared cached
    ``/v2/positions`` fetch (``order_manager._fetch_wallet_positions_raw``)
    -- issue #1554's reconciliation path for a ``status='unknown'`` row
    with no ``order_id`` to retry a fill-status lookup against directly.
    Never raises; returns ``{}`` on any failure or when the wallet env var
    is unset.
    """
    wallet = os.environ.get("POLYMARKET_DEPOSIT_WALLET", "")
    if not wallet:
        return {}
    try:
        from src.execution.order_manager import _fetch_wallet_positions_raw  # noqa: PLC0415
        data = _fetch_wallet_positions_raw(wallet)
    except Exception:
        log.exception("[favourite_pilot] wallet position fetch failed for unknown-order reconciliation")
        return {}
    sizes: "dict[str, float]" = {}
    for row in data or []:
        token = str(row.get("token_id") or "")
        if not token:
            continue
        try:
            sizes[token] = float(row.get("current_size") or 0.0)
        except (TypeError, ValueError):
            sizes[token] = 0.0
    return sizes


def _reconcile_unknown_live_orders(db, live_trader, now_iso: str, max_slippage_cents: int) -> None:
    """Resolve every ``mode='live' decision='entered' status='unknown'``
    row (issue #1554, amended 2026-12-06). Runs once per poll in live
    mode, BEFORE any new decision is made that poll.

    - **With an order_id:** retry ``LiveTrader.get_order_fill_size()`` /
      ``get_order_fill_cost_usd()``. A confirmed non-zero fill resolves
      the row to ``filled``/``partial``. A still-zero (or still-failing --
      both wrappers already degrade to 0.0 on their own error) retry
      leaves the row ``unknown`` -- it is never downgraded to
      ``unfilled`` from an ambiguous retry; only a confirmed non-zero fill
      moves it forward.
    - **Without an order_id** (the submit-exception case -- there is no
      order to retry against): read the wallet's current position size
      for the row's ``token_id`` via the shared cached
      ``order_manager._fetch_wallet_positions_raw``. A size > 0 means
      ``partial``/``filled``, with ``avg_fill_price_cents`` approximated
      as the limit price the order would have been placed at
      (``quoted_ask_cents + FAV_PILOT_MAX_SLIPPAGE_CENTS``, since the
      actual limit used at placement time isn't itself persisted); size
      == 0 means ``unfilled``.
    - Rows still unresolved after ``UNKNOWN_STALE_HOURS`` are logged at
      ERROR once per process per row (never spammed every poll) for
      manual review.

    Never raises -- isolated like the rest of this module.
    """
    try:
        rows = db.fav_pilot_unknown_live_orders()
    except Exception:
        log.exception("[favourite_pilot] unknown-order reconciliation: fetch failed")
        return
    if not rows:
        return

    wallet_sizes: "dict[str, float] | None" = None  # lazy, shared across rows this call

    for row in rows:
        row_id = row["id"]
        order_id = row.get("order_id")
        requested = row.get("requested_contracts") or 0.0
        resolved = False

        if order_id:
            try:
                filled = live_trader.get_order_fill_size(order_id)
                cost = live_trader.get_order_fill_cost_usd(order_id)
            except Exception:
                log.warning(
                    "[favourite_pilot] unknown-order retry failed for order %s...", str(order_id)[:12],
                )
                filled, cost = 0.0, 0.0
            if filled and filled > 0:
                avg_cents = round((cost / filled) * 100, 4) if cost else None
                status = "filled" if filled >= requested - 1e-6 else "partial"
                fee = (
                    filled * fee_fraction(avg_cents / 100.0, DEFAULT_FEE_RATE)
                    if avg_cents is not None else 0.0
                )
                db.fav_pilot_update_fill(
                    row_id, status=status, filled_contracts=filled,
                    avg_fill_price_cents=avg_cents, fee_usd=fee,
                )
                log.info(
                    "[favourite_pilot] unknown order id=%s resolved via retry: %s (%.4f contracts)",
                    row_id, status, filled,
                )
                resolved = True
        else:
            token_id = row.get("token_id")
            if wallet_sizes is None:
                wallet_sizes = _wallet_token_sizes()
            size = wallet_sizes.get(token_id, 0.0) if token_id else 0.0
            if size > 0:
                limit_cents = min(99, int(row.get("quoted_ask_cents") or 0) + int(max_slippage_cents))
                status = "filled" if size >= requested - 1e-6 else "partial"
                fee = size * fee_fraction(limit_cents / 100.0, DEFAULT_FEE_RATE)
                db.fav_pilot_update_fill(
                    row_id, status=status, filled_contracts=size,
                    avg_fill_price_cents=float(limit_cents), fee_usd=fee,
                )
                log.info(
                    "[favourite_pilot] unknown order id=%s resolved from wallet size: %s (%.4f, wallet-derived)",
                    row_id, status, size,
                )
            else:
                db.fav_pilot_update_fill(
                    row_id, status="unfilled", filled_contracts=0.0,
                    avg_fill_price_cents=None, fee_usd=0.0,
                )
                log.info("[favourite_pilot] unknown order id=%s resolved from wallet size: unfilled", row_id)
            resolved = True

        if not resolved:
            decided_at = row.get("decided_at") or ""
            try:
                age_hours = (
                    datetime.fromisoformat(str(now_iso)) - datetime.fromisoformat(str(decided_at))
                ).total_seconds() / 3600.0
            except Exception:
                age_hours = 0.0
            if age_hours >= UNKNOWN_STALE_HOURS and row_id not in _unknown_stale_warned_ids:
                _unknown_stale_warned_ids.add(row_id)
                log.error(
                    "[favourite_pilot] pilot order id=%s ticker=%s has been status='unknown' for "
                    "%.1fh -- manual review needed",
                    row_id, row.get("ticker"), age_hours,
                )


def _run_favourite_pilot(
    snapshots: "list[dict]", db, poll_ts: "str | None", live_trader=None,
) -> None:
    global _warned_live_no_trader

    if db is None:
        return
    # NOTE: deliberately NOT bailing out early when `snapshots` is empty --
    # the live-mode unknown-order reconciliation below (issue #1554,
    # amended 2026-12-06) must still run every poll regardless of whether
    # this poll produced any bracket rows to decide. An empty `snapshots`
    # still makes the per-row loop further down a no-op, same as before.

    live = get_live_config(db)
    mode = live.get("FAV_PILOT_MODE", CONFIG_DEFAULTS["FAV_PILOT_MODE"])

    if mode == MODE_LIVE and live_trader is None:
        if not _warned_live_no_trader:
            log.warning(
                "[favourite_pilot] FAV_PILOT_MODE=live but no live_trader is "
                "available this process (the bot itself is not running with "
                "--live) -- behaving exactly like 'off': zero rows written, "
                "no orders placed"
            )
            _warned_live_no_trader = True
        return

    if mode not in (MODE_PAPER, MODE_LIVE):
        # 'off' (default) or any unrecognised value: zero rows, zero
        # behaviour change.
        return
    live_execution = mode == MODE_LIVE

    lo_cents = int(live.get("FAV_PILOT_ASK_MIN_CENTS", CONFIG_DEFAULTS["FAV_PILOT_ASK_MIN_CENTS"]))
    hi_cents = int(live.get("FAV_PILOT_ASK_MAX_CENTS", CONFIG_DEFAULTS["FAV_PILOT_ASK_MAX_CENTS"]))
    stake_usd = float(live.get("FAV_PILOT_STAKE_USD", CONFIG_DEFAULTS["FAV_PILOT_STAKE_USD"]))
    max_per_city_day = int(live.get("FAV_PILOT_MAX_PER_CITY_DAY", CONFIG_DEFAULTS["FAV_PILOT_MAX_PER_CITY_DAY"]))
    max_per_day = int(live.get("FAV_PILOT_MAX_TRADES_PER_DAY", CONFIG_DEFAULTS["FAV_PILOT_MAX_TRADES_PER_DAY"]))
    max_open_exposure = float(
        live.get("FAV_PILOT_MAX_OPEN_EXPOSURE_USD", CONFIG_DEFAULTS["FAV_PILOT_MAX_OPEN_EXPOSURE_USD"])
    )
    max_slippage_cents = int(
        live.get("FAV_PILOT_MAX_SLIPPAGE_CENTS", CONFIG_DEFAULTS["FAV_PILOT_MAX_SLIPPAGE_CENTS"])
    )

    if live_execution:
        # Amended 2026-12-06 (#1562 review, point 1): resolve any
        # status='unknown' row BEFORE any new decision is made this poll.
        _reconcile_unknown_live_orders(
            db, live_trader,
            poll_ts or datetime.now(timezone.utc).isoformat(),
            max_slippage_cents,
        )

    decided_tickers = db.fav_pilot_decided_tickers()
    kill_switch_tripped = False

    for row in snapshots:
        if live_execution and kill_switch_tripped:
            # Stop deciding anything else this poll -- leave remaining
            # qualifying tickers UNDECIDED (not a permanent 'skipped' row)
            # so they're reconsidered once the pilot is live/paper again,
            # rather than burning the market forever on an outage that has
            # nothing to do with that specific market.
            break
        if (row.get("direction") or "high") != "high":
            continue
        ticker = row.get("ticker")
        station = row.get("station")
        # row["date"] is already the market's own settlement date
        # (src.strategy.scanner's _decision_date -- issue #1543), not a
        # UTC-day label.
        market_date = row.get("date")
        if not ticker or not station or not market_date:
            continue
        if ticker in decided_tickers:
            continue

        qualifying = select_qualifying_side(row, lo_cents, hi_cents)
        if qualifying is None:
            continue
        side, ask_cents = qualifying

        decided_at = (
            poll_ts or row.get("ts") or row.get("poll_ts")
            or datetime.now(timezone.utc).isoformat()
        )
        decided_date = str(decided_at)[:10]
        token_id = row.get("yes_token_id") if side == "YES" else row.get("no_token_id")

        skip_reason = None
        if db.fav_pilot_entries_count_city_day(station, market_date, mode) >= max_per_city_day:
            skip_reason = CAP_CITY_DAY
        elif db.fav_pilot_entries_count_day(decided_date, mode) >= max_per_day:
            skip_reason = CAP_DAILY
        elif db.fav_pilot_open_exposure_usd(max_slippage_cents, mode) + stake_usd > max_open_exposure:
            skip_reason = CAP_EXPOSURE
        elif live_execution and _main_book_overlap(db, station, ticker, side, market_date, token_id):
            # Amended 2026-12-06 (#1562 review, point 3): never enter a
            # market the main live book already holds or has already
            # traded today -- a token_id is not unique to the pilot, so
            # fav_pilot_live_token_ids()'s reconciliation exclusion could
            # otherwise hide one of the bot's own real positions.
            skip_reason = SKIP_MAIN_BOOK_POSITION

        p = ask_cents / 100.0
        requested_contracts = stake_usd / p if p > 0 else None

        kwargs: dict = dict(
            decided_at=decided_at,
            station=station,
            ticker=ticker,
            token_id=token_id,
            market_date=market_date,
            bracket_low=row.get("bracket_low"),
            bracket_high=row.get("bracket_high"),
            side=side,
            quoted_ask_cents=ask_cents,
            mode=mode,
            decision="skipped" if skip_reason else "entered",
            skip_reason=skip_reason,
            stake_usd=stake_usd,
            requested_contracts=requested_contracts,
        )

        live_order_attempted = False
        if skip_reason is None and not live_execution:
            filled_contracts = requested_contracts
            fee_usd = (
                filled_contracts * fee_fraction(p, DEFAULT_FEE_RATE)
                if filled_contracts is not None else None
            )
            kwargs.update(
                status="paper",
                filled_contracts=filled_contracts,
                avg_fill_price_cents=ask_cents,
                fee_usd=fee_usd,
            )
        elif skip_reason is None and live_execution:
            if _maybe_trip_kill_switch(db, live, decided_at):
                kill_switch_tripped = True
                break  # this ticker is left undecided too -- see note above
            live_result = _place_live_order(
                live_trader, token_id, ask_cents, stake_usd, max_slippage_cents, requested_contracts,
            )
            if "skip_reason" in live_result:
                kwargs["decision"] = "skipped"
                kwargs["skip_reason"] = live_result["skip_reason"]
            else:
                kwargs.update(live_result)
                # Issue #1576: a real order was attempted (not just a cap/
                # pre-trade skip) -- the consecutive-rejection check below
                # (after this row is recorded) only applies to these.
                live_order_attempted = True

        db.insert_fav_pilot_order(**kwargs)
        # Keep this poll's own view in sync -- guards against a duplicate
        # snapshot row for the same ticker within one poll (not expected
        # from scan_markets, but cheap to guard against).
        decided_tickers.add(ticker)

        if live_order_attempted:
            # Issue #1576 (amended per PM review): the real 2026-12-12
            # incident's orders arrived 1-2 per poll, hours apart -- an
            # in-process counter reset every poll (or every process
            # restart) would never reach the trip threshold. Query the
            # persisted trailing run instead, AFTER this row is recorded
            # so it counts toward its own streak. Independent of the daily
            # realized-loss switch above (a rejected order costs zero
            # realized PnL, so that switch alone can never catch a string
            # of rejections).
            trailing_rejections = db.fav_pilot_live_trailing_rejections()
            if _maybe_trip_consecutive_rejection_kill_switch(db, decided_at, trailing_rejections):
                kill_switch_tripped = True  # takes effect from the NEXT row -- this one is already recorded


#: Batch size for the direct Gamma outcome fetch below (issue #1567, PM
#: amendment 5) -- same conservative ~40-id-per-request pattern as
#: ``src.scripts.backfill_trade_market_date``'s ``GAMMA_BATCH_SIZE``.
FAV_PILOT_GAMMA_BATCH_SIZE = 40

#: Minimum interval between hourly-guarded settle runs from the poll loop
#: (issue #1567). A module-level monotonic timestamp, not a bot_config key,
#: so this needs no DB write/read of its own and resets cleanly (settles
#: once immediately) across a process restart.
HOURLY_SETTLE_INTERVAL_SECONDS = 3600

#: Guard state for ``maybe_settle_pilot_orders_hourly`` -- ``None`` until
#: the first hourly settle call in this process.
_last_hourly_settle_monotonic: "float | None" = None


def _parse_strict_gamma_outcome(raw_outcome_prices) -> "bool | None":
    """Classify a Gamma ``outcomePrices`` value as resolved YES (``True``),
    resolved NO (``False``), or not-yet-final (``None``).

    Issue #1567 (PM amendment, after rejecting PR #1568's threshold-based
    reuse of ``src.data.polymarket._classify_resolution``): this is
    intentionally STRICTER than that 95c/5c-threshold classifier -- a
    market only counts as resolved here when the prices are *exactly*
    ``["1", "0"]`` (YES won) or ``["0", "1"]`` (NO won). Anything else --
    fractional prices, a missing/malformed field, more or fewer than two
    entries -- is treated as unresolved, never guessed.

    ``outcomePrices`` arrives from the Gamma API as a JSON-encoded
    *string* (e.g. ``'["1", "0"]'``), not a list -- ``json.loads`` it when
    it's a ``str``; accept it as-is if it is already a list (defends
    against a future API change or a test fixture passing a list
    directly).
    """
    if raw_outcome_prices is None:
        return None
    if isinstance(raw_outcome_prices, str):
        try:
            prices = json.loads(raw_outcome_prices)
        except (ValueError, TypeError):
            return None
    else:
        prices = raw_outcome_prices
    if not isinstance(prices, (list, tuple)) or len(prices) != 2:
        return None
    try:
        yes_price, no_price = float(prices[0]), float(prices[1])
    except (TypeError, ValueError, IndexError):
        return None
    if yes_price == 1.0 and no_price == 0.0:
        return True
    if yes_price == 0.0 and no_price == 1.0:
        return False
    return None


def _fetch_gamma_outcomes_batch(
    tickers: "set[str]",
    batch_size: int = FAV_PILOT_GAMMA_BATCH_SIZE,
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> "dict[str, bool]":
    """Resolve *tickers* (0x condition IDs) directly against the Gamma API,
    strictly (see ``_parse_strict_gamma_outcome``), batched at *batch_size*
    repeated ``condition_ids=`` query keys per request (never comma-joined
    -- see ``src.data.polymarket._fetch_resolution_batch_once``).

    Returns only the tickers that resolved decisively this call -- a
    ticker absent from the response, not ``closed``, or with a
    non-final/unparseable ``outcomePrices`` is simply omitted (never
    mapped to ``None``), so callers can treat "absent from this dict" and
    "fall back to ``load_outcomes``" as the same thing.

    On any HTTP or parse error for a batch, that batch is logged and
    skipped -- never raised, and never partially trusted (a failed batch
    contributes nothing to the result, leaving every one of its tickers
    to the ``load_outcomes`` fallback).
    """
    out: "dict[str, bool]" = {}
    unique = list(dict.fromkeys(tickers))
    for i in range(0, len(unique), batch_size):
        chunk = unique[i:i + batch_size]
        query = "&".join(f"condition_ids={cid}" for cid in chunk)
        url = f"{POLYMARKET_GAMMA_API}/markets?{query}&closed=true"
        try:
            r = fetch(url, timeout=timeout)
            r.raise_for_status()
            markets = r.json()
        except Exception as exc:
            log.warning(
                "[favourite_pilot] hourly Gamma outcome fetch failed for batch of %d "
                "ticker(s): %s -- falling back to load_outcomes for this batch",
                len(chunk), exc,
            )
            continue
        if not isinstance(markets, list):
            continue
        by_condition_id = {}
        for market in markets:
            cid = market.get("conditionId") or market.get("condition_id")
            if cid:
                by_condition_id[str(cid).lower()] = market
        for cid in chunk:
            market = by_condition_id.get(str(cid).lower())
            if market is None or not market.get("closed"):
                continue
            resolved_yes = _parse_strict_gamma_outcome(market.get("outcomePrices"))
            if resolved_yes is not None:
                out[cid] = resolved_yes
    return out


def settle_pilot_orders(
    db,
    db_path=DEFAULT_DB_PATH,
    gamma_cache_path=DEFAULT_GAMMA_CACHE_PATH,
    fetch_gamma_live: bool = False,
) -> dict:
    """Resolve outcomes for every unsettled ``entered`` pilot row.

    Idempotent: only rows with ``settled_at IS NULL`` are ever touched, so
    calling this again before/after a market resolves never double-counts
    or rewrites an already-settled row. Returns ``{"settled": n, "pending":
    n}`` for the caller to log.

    Amended 2026-12-06 (per the #1562 review): ``status='unknown'`` rows
    are skipped entirely here -- their fill is unconfirmed, so settling
    them now would guess a PnL from a fill that might not even exist.
    They become eligible again once the per-poll reconciliation step
    (``_reconcile_unknown_live_orders``) resolves them to a real status.

    Amended 2026-12-06, point 5 (second review of PR #1562): a row with
    ``filled_contracts > 0`` but a NULL ``avg_fill_price_cents`` (should no
    longer happen now that ``LiveTrader.place_ioc_buy`` falls back to the
    limit price itself, but defended here too against any row written
    before that fix) no longer prices itself at $0 (``or 0.0``) -- it
    falls back to the same conservative limit-price estimate
    (``quoted_ask_cents + FAV_PILOT_MAX_SLIPPAGE_CENTS``) used by
    ``fav_pilot_open_exposure_usd``. Pricing a real fill at $0 would hide
    a real loss from the daily-loss kill switch (and overstate a win).

    Amended 2026-12-07 (issue #1567): ``fetch_gamma_live=True`` (used by
    the hourly poll-loop guard and the resolve-outcomes job, never by the
    unmodified daily settle job -- default stays ``False``, zero behaviour
    change there) fetches outcomes directly from Gamma for the open pilot
    tickers in *this call* (``_fetch_gamma_outcomes_batch``, strict
    resolution only) before falling back to the existing ``load_outcomes``
    (DB ``market_resolutions``, then the Gamma cache file) for any ticker
    Gamma didn't resolve this call. This is what actually closes the
    "resolution only reaches market_resolutions/the cache once a day" gap,
    rather than just the 12:00-vs-13:00 skew between the two existing
    daily jobs.
    """
    if db is None:
        return {"settled": 0, "pending": 0}

    rows = [r for r in db.fav_pilot_unsettled_entered() if r.get("status") != "unknown"]
    if not rows:
        return {"settled": 0, "pending": 0}

    live_cfg = get_live_config(db)
    max_slippage_cents = int(
        live_cfg.get("FAV_PILOT_MAX_SLIPPAGE_CENTS", CONFIG_DEFAULTS["FAV_PILOT_MAX_SLIPPAGE_CENTS"])
    )

    tickers = {row["ticker"] for row in rows}
    outcomes: "dict[str, bool]" = {}
    if fetch_gamma_live:
        try:
            outcomes = _fetch_gamma_outcomes_batch(tickers)
        except Exception:
            log.warning("[favourite_pilot] direct Gamma outcome fetch failed", exc_info=True)
            outcomes = {}
    missing = tickers - outcomes.keys()
    if missing:
        outcomes.update(load_outcomes(missing, db_path=db_path, gamma_cache_path=gamma_cache_path))

    settled_now = 0
    now = datetime.now(timezone.utc).isoformat()
    for row in rows:
        resolved_yes = outcomes.get(row["ticker"])
        if resolved_yes is None:
            continue  # not yet resolved -- stays unsettled

        side = row.get("side")
        won = bool(resolved_yes) if side == "YES" else not bool(resolved_yes)
        filled_contracts = row.get("filled_contracts") or 0.0
        avg_fill_price_cents = row.get("avg_fill_price_cents")
        if not avg_fill_price_cents and filled_contracts > 0:
            avg_fill_price_cents = (row.get("quoted_ask_cents") or 0) + max_slippage_cents
            log.warning(
                "[favourite_pilot] pilot order id=%s ticker=%s has filled_contracts>0 but no "
                "avg_fill_price_cents at settle time -- using limit price %sc as the conservative fallback",
                row.get("id"), row.get("ticker"), avg_fill_price_cents,
            )
        avg_fill_price = (avg_fill_price_cents or 0.0) / 100.0
        fee_usd = row.get("fee_usd") or 0.0
        pnl_usd = (
            filled_contracts * (1.0 if won else 0.0)
            - filled_contracts * avg_fill_price
            - fee_usd
        )

        db.fav_pilot_settle_order(
            row["id"],
            resolved_yes=bool(resolved_yes),
            won=won,
            pnl_usd=pnl_usd,
            settled_at=now,
        )
        settled_now += 1

    pending = len(rows) - settled_now
    log.info(
        "[favourite_pilot] settle: %d settled this run, %d still pending resolution",
        settled_now, pending,
    )

    # Issue #1554: a settlement is the only place a live row's REALIZED PnL
    # changes, so the daily-loss kill switch is checked here too (not just
    # before each live order) -- a losing day's switch should trip right
    # after settle.py runs, not wait for the next poll's live-entry attempt.
    try:
        _maybe_trip_kill_switch(db, live_cfg, now)
    except Exception:
        log.exception("[favourite_pilot] kill-switch check after settle failed")

    return {"settled": settled_now, "pending": pending}


def maybe_settle_pilot_orders_hourly(
    db,
    db_path=DEFAULT_DB_PATH,
    gamma_cache_path=DEFAULT_GAMMA_CACHE_PATH,
    now_fn=time.monotonic,
    interval_seconds: float = HOURLY_SETTLE_INTERVAL_SECONDS,
) -> "dict | None":
    """Call ``settle_pilot_orders(db, fetch_gamma_live=True)`` at most once
    per *interval_seconds* (issue #1567).

    Called from the bot poll loop (``src.scripts.run.poll_once``), in
    addition to -- never instead of -- the existing daily settle job: the
    daily job is unchanged, this just closes most of the up-to-~23h gap
    between a market resolving and the pilot noticing, which otherwise
    locks up ``FAV_PILOT_MAX_OPEN_EXPOSURE_USD`` for a day longer than
    necessary.

    Guarded by a module-level monotonic timestamp, not a bot_config key --
    simplest option that satisfies "at most once per hour" for a guard
    that only needs to survive within one running process; a fresh
    process (restart/deploy) settles once immediately, then falls back to
    the hourly cadence. ``now_fn`` is injectable so tests can drive the
    guard with a fake clock instead of sleeping for real.

    Isolated like every other hook in this module: returns ``None``
    (never raises) on a closed/missing db or inside the guard window, and
    logs-and-swallows any exception from the settle run itself.
    """
    global _last_hourly_settle_monotonic
    if db is None:
        return None

    now = now_fn()
    if (
        _last_hourly_settle_monotonic is not None
        and now - _last_hourly_settle_monotonic < interval_seconds
    ):
        return None
    _last_hourly_settle_monotonic = now

    try:
        return settle_pilot_orders(
            db, db_path=db_path, gamma_cache_path=gamma_cache_path, fetch_gamma_live=True,
        )
    except Exception:
        log.exception("[favourite_pilot] hourly settle failed")
        return None


# ---------------------------------------------------------------------------
# Health report (issue #1555, epic #1558)
# ---------------------------------------------------------------------------
#
# Amended 2026-12-05 (PM): per design spec #1559, the benchmark series is
# now PERSISTED (fav_pilot_benchmark table, idempotent per (date, mode)) so
# the dashboard (#1557) never re-scans logs/snapshots itself. Everything
# below is descriptive, never part of any verdict (build_report() wraps
# every section in its own try/except already; section() below adds a
# second, inner one, matching favourite_rule_eval.section()'s own belt-
# and-suspenders pattern).

#: A position entered against a market settling on day D is approximated as
#: still "open" (counted toward FAV_PILOT_MAX_OPEN_EXPOSURE_USD) through the
#: end of day D, clearing this many days later -- see
#: _replay_h4_with_caps' docstring for why this approximation exists.
EXPOSURE_CLEAR_DAYS = 1

#: bot_config keys proposed (not yet implemented -- #1554) for the
#: kill-switch banner/status, per design spec #1559's own "Open questions"
#: #1 ("a FAV_PILOT_KILL_SWITCH_TRIPPED_AT / _REASON pair of live-read
#: bot_config keys, mirroring the existing FAV_PILOT_MODE pattern"). Reading
#: them now (via plain get_config, never raising if absent) means this
#: section picks up real kill-switch data automatically the day #1554 starts
#: writing these keys, with no further changes needed here -- until then
#: get_config() returns None for both and the section renders "n/a".
KILL_SWITCH_TRIPPED_AT_KEY = "FAV_PILOT_KILL_SWITCH_TRIPPED_AT"
KILL_SWITCH_REASON_KEY = "FAV_PILOT_KILL_SWITCH_REASON"


def _fmt_usd(value: "float | None") -> str:
    if value is None:
        return "n/a"
    sign = "+" if value >= 0 else "-"
    return f"{sign}${abs(value):,.2f}"


def _fmt_pct(value: "float | None", digits: int = 2) -> str:
    if value is None:
        return "n/a"
    return f"{value * 100:+.{digits}f}%"


def _mode_window_start(db) -> str:
    """ISO8601 timestamp the current ``FAV_PILOT_MODE`` value was last
    written -- the start of its active window (issue #1555: "window =
    current mode's active period, restarts at each mode change").

    Falls back to #1545's own T0 if ``bot_config`` has no row yet (should
    not happen after ``seed_config()`` runs, but this function must never
    raise out of the health report)."""
    return db.get_config_updated_at("FAV_PILOT_MODE") or ISSUE_1545_T0


def _replay_h4_with_caps(
    snapshots: "list[dict]",
    *,
    lo_cents: int,
    hi_cents: int,
    stake_usd: float,
    max_per_city_day: int,
    max_per_day: int,
    max_open_exposure: float,
) -> "list[dict]":
    """Replay H4 Rule A's own entry selection against *snapshots*, applying
    the SAME three caps ``run_favourite_pilot`` enforces live, in the same
    order (``cap_city_day`` -> ``cap_daily`` -> ``cap_exposure``), against
    fresh in-memory counters -- NOT a read of ``fav_pilot_orders``. This is
    "what would H4 Rule A have entered, under today's caps, over this
    window" -- issue #1555's Benchmark section.

    **Exposure-clearing approximation.** The live engine's ``cap_exposure``
    gate checks real settlement state (``fav_pilot_orders.settled_at``) --
    this historical replay has no such clock, only each entry's own
    ``market_date``. Every market here settles same-day or next-day (see
    this module's docstring), so a position is approximated as open through
    the end of its ``market_date`` and cleared ``EXPOSURE_CLEAR_DAYS`` later
    -- a documented stand-in for data this replay doesn't have, deliberately
    on the side of over-counting (never under-counting) open exposure.

    Returns one dict per entered ticker, same shape as
    ``select_first_qualifying_entries`` plus ``stake_usd``.
    """
    entries = select_first_qualifying_entries(snapshots, lo_cents, hi_cents, hourly=False)
    # Chronological replay -- caps depend on decision order, same as a live
    # poll loop sees them. A missing ts can't be ordered; drop it (mirrors
    # select_first_qualifying_entries's own "can't be keyed" drops).
    entries = [e for e in entries if e.get("ts")]
    entries.sort(key=lambda e: e["ts"])

    city_day_counts: "dict[tuple, int]" = defaultdict(int)
    day_counts: "dict[str, int]" = defaultdict(int)
    open_positions: "list[tuple[str, float]]" = []  # (clears_on date str, stake_usd)
    entered: "list[dict]" = []

    for e in entries:
        decided_date = str(e["ts"])[:10]
        station, market_date = e["station"], e["date"]

        open_positions = [
            (clears_on, s) for clears_on, s in open_positions if clears_on > decided_date
        ]
        open_exposure = sum(s for _clears_on, s in open_positions)

        if city_day_counts[(station, market_date)] >= max_per_city_day:
            continue
        if day_counts[decided_date] >= max_per_day:
            continue
        if open_exposure + stake_usd > max_open_exposure:
            continue

        try:
            clears_on = (
                date.fromisoformat(str(market_date)) + timedelta(days=EXPOSURE_CLEAR_DAYS)
            ).isoformat()
        except (TypeError, ValueError):
            clears_on = decided_date  # unparseable -- never blocks a later entry

        city_day_counts[(station, market_date)] += 1
        day_counts[decided_date] += 1
        open_positions.append((clears_on, stake_usd))
        entered.append({**e, "stake_usd": stake_usd})

    return entered


def compute_h4_benchmark(
    db,
    *,
    window_start: str,
    window_end: "str | None" = None,
    n_resamples: int = 2000,
    snapshot_base: Path = SNAPSHOTS_JSONL,
    db_path: "Path | None" = DEFAULT_DB_PATH,
    gamma_cache_path: "Path | None" = DEFAULT_GAMMA_CACHE_PATH,
) -> dict:
    """Same-window H4 Rule A, same pilot caps, replayed against the
    snapshot archive -- issue #1555's "Benchmark" section / the persisted
    ``fav_pilot_benchmark`` table.

    Uses ``favourite_rule_eval.load_snapshots`` -- the same date-pruned,
    field-projected streaming loader the #1545 forward test itself uses --
    so a growing snapshot archive never makes this slow (issue #1555's own
    memory/runtime constraint). *snapshot_base*/*db_path*/*gamma_cache_path*
    mirror ``favourite_rule_eval.evaluate``'s own override parameters, so
    tests never need to monkeypatch module globals.

    Returns ``{"n_entered", "n", "mean_roi", "ci_lo", "ci_hi", "p5",
    "cum_pnl_per_stake"}``, all ``None``/0 when nothing qualifies. *n* is the
    number of RESOLVED (settled) entries the bootstrap actually scored --
    the figure that should be compared with the pilot's own n side by side.
    """
    live = get_live_config(db)
    lo_cents = int(live.get("FAV_PILOT_ASK_MIN_CENTS", CONFIG_DEFAULTS["FAV_PILOT_ASK_MIN_CENTS"]))
    hi_cents = int(live.get("FAV_PILOT_ASK_MAX_CENTS", CONFIG_DEFAULTS["FAV_PILOT_ASK_MAX_CENTS"]))
    stake_usd = float(live.get("FAV_PILOT_STAKE_USD", CONFIG_DEFAULTS["FAV_PILOT_STAKE_USD"]))
    max_per_city_day = int(
        live.get("FAV_PILOT_MAX_PER_CITY_DAY", CONFIG_DEFAULTS["FAV_PILOT_MAX_PER_CITY_DAY"])
    )
    max_per_day = int(
        live.get("FAV_PILOT_MAX_TRADES_PER_DAY", CONFIG_DEFAULTS["FAV_PILOT_MAX_TRADES_PER_DAY"])
    )
    max_open_exposure = float(
        live.get("FAV_PILOT_MAX_OPEN_EXPOSURE_USD", CONFIG_DEFAULTS["FAV_PILOT_MAX_OPEN_EXPOSURE_USD"])
    )

    snapshots = load_snapshots(since=window_start, until=window_end, base=snapshot_base)
    entered = _replay_h4_with_caps(
        snapshots,
        lo_cents=lo_cents, hi_cents=hi_cents, stake_usd=stake_usd,
        max_per_city_day=max_per_city_day, max_per_day=max_per_day,
        max_open_exposure=max_open_exposure,
    )
    outcomes = load_outcomes(
        {e["ticker"] for e in entered}, db_path=db_path, gamma_cache_path=gamma_cache_path
    )
    rows = build_trade_rows(entered, outcomes, fee_rate=DEFAULT_FEE_RATE)
    boot = clustered_bootstrap(rows, n_resamples=n_resamples)

    cum_pnl_per_stake = sum(
        r["roi"] * r["stake_usd"] for r in rows if r["roi"] is not None
    )
    return {
        "n_entered": len(entered),
        "n": boot["n"],
        "mean_roi": boot["mean_roi"],
        "ci_lo": boot["ci_lo"],
        "ci_hi": boot["ci_hi"],
        "p5": boot["p5"],
        "cum_pnl_per_stake": cum_pnl_per_stake,
    }


def _clustered_roi_summary(rows: "list[dict]", n_resamples: int = 2000) -> dict:
    """*rows* is ``db.fav_pilot_settled_rows()``'s own shape -- one dict per
    settled pilot entry, keys ``pnl_usd``/``stake_usd``/``station``/
    ``market_date``. Builds the ``{"roi", "cluster_key"}`` shape
    ``clustered_bootstrap`` expects (key ``(station, market_date)``, per
    issue #1555's own "Money" bullet) and returns its result plus
    ``realized_pnl_usd``."""
    realized_pnl_usd = sum(r["pnl_usd"] for r in rows if r["pnl_usd"] is not None)
    boot_rows = [
        {"roi": r["pnl_usd"] / r["stake_usd"], "cluster_key": (r["station"], r["market_date"])}
        for r in rows
        if r["pnl_usd"] is not None and r["stake_usd"]
    ]
    boot = clustered_bootstrap(boot_rows, n_resamples=n_resamples)
    boot["realized_pnl_usd"] = realized_pnl_usd
    return boot


def _build_money_lines(db, mode: str) -> "list[str]":
    rows = db.fav_pilot_settled_rows(mode)
    if not rows:
        return [f"    {mode}: no settled entries yet"]

    summary = _clustered_roi_summary(rows)
    line = (
        f"    {mode}: realized {_fmt_usd(summary['realized_pnl_usd'])}, "
        f"n={summary['n']}, mean ROI/entry {_fmt_pct(summary['mean_roi'])}"
    )
    if summary["n"] >= 30:
        line += f", 95% CI [{_fmt_pct(summary['ci_lo'])}, {_fmt_pct(summary['ci_hi'])}]"
    else:
        line += f" (CI needs n>=30, have {summary['n']})"
    return [line]


def _build_live_fill_quality_lines(db) -> "list[str]":
    rows = db.fav_pilot_live_entered_rows()
    if not rows:
        # #1554 (live execution) hasn't shipped -- FAV_PILOT_MODE=live
        # writes zero rows today (this module's own docstring), so there is
        # nothing to score yet. Dependency note on issue #1555 itself.
        return ["    (n/a -- live execution ships in #1554, no live fills yet)"]

    n_live = len(rows)
    status_counts = Counter(r["status"] for r in rows)
    fill_rate = (status_counts.get("filled", 0) + status_counts.get("partial", 0)) / n_live

    slippages = [
        r["avg_fill_price_cents"] - r["quoted_ask_cents"]
        for r in rows
        if r["status"] in ("filled", "partial")
        and r["avg_fill_price_cents"] is not None and r["quoted_ask_cents"] is not None
    ]
    lines = [f"    Fill rate: {_fmt_pct(fill_rate)} ({n_live} live entries)"]
    if slippages:
        sorted_slip = sorted(slippages)
        p90_idx = min(int(0.9 * len(sorted_slip)), len(sorted_slip) - 1)
        mean_slip = statistics.mean(slippages)
        at_ask = sum(1 for s in slippages if s == 0)
        lines.append(
            f"    Slippage: mean {mean_slip:+.2f}c, p90 {sorted_slip[p90_idx]:+.2f}c, "
            f"{at_ask / len(slippages) * 100:.1f}% filled at quoted ask"
        )
    else:
        lines.append("    Slippage: n/a (no filled/partial live fills yet)")
    return lines


def section(db, today) -> "tuple[list[str], dict]":
    """Health-report adapter (``(db, today)`` builder signature, mirrors
    ``favourite_rule_eval.section``) -- ``daily_health_report.py`` imports
    and calls this directly.

    Purely descriptive -- never feeds ``_build_verdict`` -- and wrapped in
    its own try/except (``build_report`` also wraps every section, but this
    mirrors ``favourite_rule_eval.section``'s own belt-and-suspenders
    pattern) so a bug here can never break the rest of the report.
    """
    lines = ["Favourite pilot (H4)", "-" * 50]
    try:
        today_str = today.strftime("%Y-%m-%d") if hasattr(today, "strftime") else str(today)[:10]
        live = get_live_config(db)
        mode = live.get("FAV_PILOT_MODE", CONFIG_DEFAULTS["FAV_PILOT_MODE"])
        mode_changed_at = db.get_config_updated_at("FAV_PILOT_MODE") or "n/a"
        kill_switch_tripped_at = db.get_config("FAV_PILOT_KILL_SWITCH_TRIPPED_AT")

        if kill_switch_tripped_at:
            reason = db.get_config("FAV_PILOT_KILL_SWITCH_REASON") or "unknown reason"
            kill_switch_line = f"tripped at {kill_switch_tripped_at} ({reason})"
        else:
            # Issue #1554 implements the kill switch -- "n/a" here means
            # never tripped, not "not implemented yet" (the pre-#1554 state
            # this message used to describe).
            kill_switch_line = "n/a -- never tripped"
        lines.append(f"  Mode: {mode} (since {mode_changed_at}); kill switch: {kill_switch_line}")

        # Decided / entered / skipped -- today and all-time, skip_reason breakdown.
        for label, decided_date in (("Today", today_str), ("All-time", None)):
            decision_counts = db.fav_pilot_decision_counts(decided_date)
            decided = sum(decision_counts.values())
            entered = decision_counts.get("entered", 0)
            skipped = decision_counts.get("skipped", 0)
            skip_breakdown = db.fav_pilot_skip_reason_counts(decided_date)
            breakdown_str = ", ".join(f"{reason}={cnt}" for reason, cnt in skip_breakdown.items()) or "none"
            lines.append(
                f"  {label}: decided={decided} entered={entered} skipped={skipped} "
                f"(skip reasons: {breakdown_str})"
            )

        lines.append("  Fill quality (live):")
        lines.extend(_build_live_fill_quality_lines(db))

        lines.append("  Money:")
        max_slippage_cents = int(
            live.get("FAV_PILOT_MAX_SLIPPAGE_CENTS", CONFIG_DEFAULTS["FAV_PILOT_MAX_SLIPPAGE_CENTS"])
        )
        open_exposure = db.fav_pilot_open_exposure_usd(max_slippage_cents, mode)
        max_open_exposure = float(
            live.get("FAV_PILOT_MAX_OPEN_EXPOSURE_USD", CONFIG_DEFAULTS["FAV_PILOT_MAX_OPEN_EXPOSURE_USD"])
        )
        lines.append(f"    Open exposure: {_fmt_usd(open_exposure)} / cap {_fmt_usd(max_open_exposure)}")
        for m in ("paper", "live"):
            lines.extend(_build_money_lines(db, m))
        if mode in ("paper", "live"):
            daily_loss_limit = float(
                live.get("FAV_PILOT_DAILY_LOSS_LIMIT_USD", CONFIG_DEFAULTS["FAV_PILOT_DAILY_LOSS_LIMIT_USD"])
            )
            today_pnl = db.fav_pilot_realized_pnl_on(mode, today_str)
            lines.append(
                f"    Today's realized PnL ({mode}): {_fmt_usd(today_pnl)} / "
                f"daily loss limit {_fmt_usd(-daily_loss_limit)}"
            )

        lines.append("  Benchmark (same window, H4 Rule A, same caps applied to the snapshot logs):")
        if mode in ("paper", "live"):
            window_start = _mode_window_start(db)
            benchmark = compute_h4_benchmark(db, window_start=window_start)
            try:
                db.upsert_fav_pilot_benchmark(
                    date=today_str, mode=mode, n=benchmark["n"],
                    mean_roi=benchmark["mean_roi"], cum_pnl_per_stake=benchmark["cum_pnl_per_stake"],
                )
            except Exception:
                log.exception("[favourite_pilot] fav_pilot_benchmark upsert failed")
            lines.append(
                f"    Benchmark ({mode} window since {window_start}): "
                f"n={benchmark['n']} mean ROI/entry {_fmt_pct(benchmark['mean_roi'])}"
                + (
                    f", 95% CI [{_fmt_pct(benchmark['ci_lo'])}, {_fmt_pct(benchmark['ci_hi'])}]"
                    if benchmark["n"] >= 30 else f" (CI needs n>=30, have {benchmark['n']})"
                )
            )
            lines.append(
                f"    This gap (pilot realized vs benchmark) is the cost of real execution."
            )
        else:
            lines.append("    n/a -- pilot is off, no active window")

        since_7d = (today - timedelta(days=7)).isoformat() if hasattr(today, "isoformat") else None
        if since_7d:
            week_entered, week_filled, week_pnl = db.fav_pilot_last_n_days_summary(since_7d)
            lines.append(
                f"  Last 7 days: entered={week_entered} filled={week_filled} "
                f"PnL={_fmt_usd(week_pnl)}"
            )
    except Exception:
        log.exception("[favourite_pilot] health report section failed")
        lines.append("  (unavailable -- query error)")
    lines.append("")
    return lines, {}

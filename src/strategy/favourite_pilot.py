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

**live mode.** Not implemented by this issue: ``FAV_PILOT_MODE=live``
behaves identically to ``off`` (zero rows, zero orders) and logs one
WARNING per process so an operator who sets it early notices nothing is
happening yet.

**Settlement.** ``settle_pilot_orders(db)`` is called from the existing
daily settle job (``src.scripts.settle``, same timer as
``settle_live_trades``/``settle_shadow_trades`` -- no new unit). It resolves
every unsettled ``entered`` row via
``src.scripts.favourite_rule_eval.load_outcomes`` (``market_resolutions``,
falling back to the Gamma cache) and fills in ``resolved_yes``, ``won``,
``pnl_usd``, ``settled_at``. Idempotent: only rows with ``settled_at IS
NULL`` are ever touched.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

from src.config import CONFIG_DEFAULTS, get_live_config, HTTP_TIMEOUT_SECONDS, POLYMARKET_GAMMA_API
from src.http_client import fetch
from src.scripts.favourite_rule_eval import (
    DEFAULT_DB_PATH,
    DEFAULT_FEE_RATE,
    DEFAULT_GAMMA_CACHE_PATH,
    fee_fraction,
    load_outcomes,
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

#: Module-level latch so the FAV_PILOT_MODE=live "not implemented yet"
#: WARNING is logged once per process, not once per poll.
_warned_live_mode = False

#: Last timestamp (monotonic clock) when settle_pilot_orders_hourly ran.
#: Guards against running more than once per hour from the poll loop.
#: Initialize to a very negative value so the first call always runs.
_last_hourly_settle_time = -float("inf")

#: Batch size for Gamma API requests (conservative, matching backfill_trade_market_date).
_GAMMA_BATCH_SIZE = 40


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


def run_favourite_pilot(snapshots: "list[dict]", db, poll_ts: "str | None" = None) -> None:
    """Evaluate this poll's bracket rows against the H4 favourite-rule pilot.

    Isolated by design (issue #1553): any failure is logged here and never
    raised into ``src.scripts.run.poll_once``'s main loop.
    """
    try:
        _run_favourite_pilot(snapshots, db, poll_ts)
    except Exception:
        log.exception("[favourite_pilot] poll failed -- isolated, not raised")


def _run_favourite_pilot(snapshots: "list[dict]", db, poll_ts: "str | None") -> None:
    global _warned_live_mode

    if db is None or not snapshots:
        return

    live = get_live_config(db)
    mode = live.get("FAV_PILOT_MODE", CONFIG_DEFAULTS["FAV_PILOT_MODE"])

    if mode == MODE_LIVE:
        if not _warned_live_mode:
            log.warning(
                "[favourite_pilot] FAV_PILOT_MODE=live is not implemented yet "
                "(issue #1554) -- behaving exactly like 'off': zero rows "
                "written, no orders placed"
            )
            _warned_live_mode = True
        return

    if mode != MODE_PAPER:
        # 'off' (default) or any unrecognised value: zero rows, zero
        # behaviour change.
        return

    lo_cents = int(live.get("FAV_PILOT_ASK_MIN_CENTS", CONFIG_DEFAULTS["FAV_PILOT_ASK_MIN_CENTS"]))
    hi_cents = int(live.get("FAV_PILOT_ASK_MAX_CENTS", CONFIG_DEFAULTS["FAV_PILOT_ASK_MAX_CENTS"]))
    stake_usd = float(live.get("FAV_PILOT_STAKE_USD", CONFIG_DEFAULTS["FAV_PILOT_STAKE_USD"]))
    max_per_city_day = int(live.get("FAV_PILOT_MAX_PER_CITY_DAY", CONFIG_DEFAULTS["FAV_PILOT_MAX_PER_CITY_DAY"]))
    max_per_day = int(live.get("FAV_PILOT_MAX_TRADES_PER_DAY", CONFIG_DEFAULTS["FAV_PILOT_MAX_TRADES_PER_DAY"]))
    max_open_exposure = float(
        live.get("FAV_PILOT_MAX_OPEN_EXPOSURE_USD", CONFIG_DEFAULTS["FAV_PILOT_MAX_OPEN_EXPOSURE_USD"])
    )

    decided_tickers = db.fav_pilot_decided_tickers()

    for row in snapshots:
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
        if db.fav_pilot_entries_count_city_day(station, market_date) >= max_per_city_day:
            skip_reason = CAP_CITY_DAY
        elif db.fav_pilot_entries_count_day(decided_date) >= max_per_day:
            skip_reason = CAP_DAILY
        elif db.fav_pilot_open_exposure_usd() + stake_usd > max_open_exposure:
            skip_reason = CAP_EXPOSURE

        p = ask_cents / 100.0
        requested_contracts = stake_usd / p if p > 0 else None
        decision = "skipped" if skip_reason else "entered"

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
            mode=MODE_PAPER,
            decision=decision,
            skip_reason=skip_reason,
            stake_usd=stake_usd,
            requested_contracts=requested_contracts,
        )
        if decision == "entered":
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

        db.insert_fav_pilot_order(**kwargs)
        # Keep this poll's own view in sync -- guards against a duplicate
        # snapshot row for the same ticker within one poll (not expected
        # from scan_markets, but cheap to guard against).
        decided_tickers.add(ticker)


def _fetch_outcomes_from_gamma(tickers: "list[str]") -> "dict[str, bool | None]":
    """Fetch final outcomes from Gamma API for open pilot tickers.

    For each ticker, tries to get the market's resolution from Gamma. A market
    is treated as resolved ONLY when closed=true AND outcomePrices is exactly
    ["1","0"] (YES won) or ["0","1"] (NO won). Any other state (fractional
    prices, missing field, closed but unsettled) is treated as unresolved
    (None).

    Args:
        tickers: list of 0x condition IDs (up to ~40 per request)

    Returns:
        dict[ticker, resolved_yes]: maps each ticker to True (YES won), False
        (NO won), or None (not yet resolved or error).
    """
    result: "dict[str, bool | None]" = {}
    if not tickers:
        return result

    unique = list(dict.fromkeys(tickers))
    for i in range(0, len(unique), _GAMMA_BATCH_SIZE):
        chunk = unique[i:i + _GAMMA_BATCH_SIZE]
        # Repeated condition_ids= keys -- a comma-joined list silently
        # returns empty response (verified, see backfill_trade_market_date.py).
        query = "&".join(f"condition_ids={cid}" for cid in chunk)
        url = f"{POLYMARKET_GAMMA_API}/markets?{query}&closed=true"
        try:
            r = fetch(url, timeout=HTTP_TIMEOUT_SECONDS)
            r.raise_for_status()
            markets = r.json()
        except Exception as e:
            log.warning(
                "[favourite_pilot] Gamma fetch batch of %d failed: %s -- skipping this batch",
                len(chunk), e,
            )
            for cid in chunk:
                result.setdefault(cid, None)
            continue

        if not isinstance(markets, list):
            markets = []

        by_cid = {}
        for mkt in markets:
            cid = mkt.get("conditionId") or mkt.get("condition_id")
            if cid:
                by_cid[str(cid).lower()] = mkt

        for cid in chunk:
            mkt = by_cid.get(str(cid).lower())
            if mkt is None:
                result[cid] = None
                continue

            # A market is only resolved if closed=true AND outcomePrices
            # is exactly ["1","0"] or ["0","1"].
            if not mkt.get("closed"):
                result[cid] = None
                continue

            outcome_prices = mkt.get("outcomePrices")
            if outcome_prices == ["1", "0"]:
                result[cid] = True  # YES won
            elif outcome_prices == ["0", "1"]:
                result[cid] = False  # NO won
            else:
                # Closed but unsettled (fractional prices, etc.)
                result[cid] = None

    return result


def settle_pilot_orders(
    db,
    db_path=DEFAULT_DB_PATH,
    gamma_cache_path=DEFAULT_GAMMA_CACHE_PATH,
    use_gamma_direct: bool = False,
) -> dict:
    """Resolve outcomes for every unsettled ``entered`` pilot row.

    Idempotent: only rows with ``settled_at IS NULL`` are ever touched, so
    calling this again before/after a market resolves never double-counts
    or rewrites an already-settled row. Returns ``{"settled": n, "pending":
    n}`` for the caller to log.

    Args:
        db: Database connection
        db_path: path to the meteoedge.db file
        gamma_cache_path: path to the Gamma cache file
        use_gamma_direct: if True, fetch outcomes directly from Gamma API for
            open pilot tickers first, then fall back to load_outcomes. If False,
            use load_outcomes only (the original behaviour, used by daily settle).
    """
    if db is None:
        return {"settled": 0, "pending": 0}

    rows = db.fav_pilot_unsettled_entered()
    if not rows:
        return {"settled": 0, "pending": 0}

    tickers = {row["ticker"] for row in rows}
    outcomes = {}

    # On hourly settle, try Gamma API first for open pilot tickers only.
    if use_gamma_direct:
        gamma_outcomes = _fetch_outcomes_from_gamma(list(tickers))
        outcomes.update(gamma_outcomes)
        # Fall back to load_outcomes for tickers not resolved by Gamma.
        missing = {t for t in tickers if outcomes.get(t) is None}
        if missing:
            fallback = load_outcomes(missing, db_path=db_path, gamma_cache_path=gamma_cache_path)
            outcomes.update(fallback)
    else:
        # Daily settle: use load_outcomes (DB, then cache).
        outcomes = load_outcomes(tickers, db_path=db_path, gamma_cache_path=gamma_cache_path)

    settled_now = 0
    now = datetime.now(timezone.utc).isoformat()
    for row in rows:
        resolved_yes = outcomes.get(row["ticker"])
        if resolved_yes is None:
            continue  # not yet resolved -- stays unsettled

        side = row.get("side")
        won = bool(resolved_yes) if side == "YES" else not bool(resolved_yes)
        filled_contracts = row.get("filled_contracts") or 0.0
        avg_fill_price = (row.get("avg_fill_price_cents") or 0.0) / 100.0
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
    return {"settled": settled_now, "pending": pending}


def settle_pilot_orders_hourly(db, db_path=DEFAULT_DB_PATH) -> dict:
    """Hourly settlement call with Gamma API direct fetch and timestamp guard.

    Safe to call every poll, wrapped in try/except. Only actually settles if
    at least 3600 seconds (1 hour) have elapsed since the last run.

    Args:
        db: Database connection
        db_path: path to the meteoedge.db file

    Returns:
        dict: {"settled": n, "pending": n} if the settlement ran, or
              {"settled": 0, "pending": 0, "skipped": True} if rate-limited.
    """
    global _last_hourly_settle_time

    if db is None:
        return {"settled": 0, "pending": 0}

    now = time.monotonic()
    if now - _last_hourly_settle_time < 3600:
        # Not yet time for the hourly run.
        return {"settled": 0, "pending": 0, "skipped": True}

    _last_hourly_settle_time = now
    return settle_pilot_orders(db, db_path=db_path, use_gamma_direct=True)

"""Market scanner — identifies mispriced Polymarket temperature brackets.

For each market fetched from Polymarket, this module:
1. Checks if it's a 'highest temperature in <city>' or 'lowest temperature in <city>' market
2. Parses the bracket (e.g., '82-84°F') into a Bracket object
3. Computes true P(yes) using the weather envelope model (high) or low-side model (low)
4. Computes expected value for YES and NO sides
5. Returns Candidate objects for any market with edge >= MIN_EDGE_CENTS
"""
import json
import logging
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from dateutil import parser as dtparse

from src.config import (
    STATIONS, MIN_EDGE_CENTS, MAX_EDGE_CENTS, MIN_PRICE_CENTS, MIN_CONFIDENCE_YES,
    MAX_CONFIDENCE_YES_FOR_NO, MIN_MINUTES_TO_SETTLEMENT,
    ENABLE_CLOB_ENRICHMENT, MIN_FORECAST_BRACKET_MARGIN_F, DISABLED_STATIONS,
    SHADOW_STATIONS, SHADOW_STATIONS_YES, SHADOW_STATIONS_NO,
    CONFIG_DEFAULTS, get_live_config, MODEL_PROB_CAP, FORECAST_STDDEV_F,
    ENVELOPE_SIGMA_CLIMB_FRACTION, parse_station_list, STATION_ACTIVE_HOURS,
)
from src.model.envelope import (
    Bracket, WeatherState, true_probability_yes, compute_envelope,
    next_day_probability_yes,
)
from src.model.emos_mode import (
    get_city_mode, emos_serving_mu, _check_ready_for_promotion, resolve_sigma_raw,
    _select_emos_row,
)
from src.model.residual_correction import compute_residual_stats, MAX_RESIDUAL_MAE_F_FOR_LIVE
from src.model.ensemble_distribution import get_ensemble_distribution
from src.data.polymarket import get_orderbook, fetch_books_batch
from src.data.taf_disruption import check_taf_disruption
from src.data.open_meteo import fetch_open_meteo_with_spread, fetch_gfs_with_spread
from src.strategy.fee import estimate_fee_cents
# Canonical gate-verdict enum -- single source of truth in
# src.strategy.gate_verdicts (issue #912; see that module's docstring for
# why this used to be duplicated and broke a production migration).
# Re-exported here as GATE_VERDICTS so existing call sites/tests that do
# `from src.strategy.scanner import GATE_VERDICTS` keep working unchanged.
from src.strategy.gate_verdicts import GATE_VERDICTS

log = logging.getLogger(__name__)

# Station -> (lat, lon), for next-day forecast fetches (issue #687). Built
# from the same STATIONS tuples as POLYMARKET_CITY_TO_STATION/STATION_TO_CITY
# below.
STATION_COORDS: dict[str, tuple[float, float]] = {
    station: (lat, lon) for station, lat, lon, *_ in STATIONS
}


# Map Polymarket city name (lowercase) → METAR station code
POLYMARKET_CITY_TO_STATION: dict[str, str] = {
    city.lower(): station for station, _, _, city, *_ in STATIONS
}

# Reverse map: METAR station code → Polymarket city name
STATION_TO_CITY: dict[str, str] = {
    station: city for station, _, _, city, *_ in STATIONS
}

# Low-side city alias map.  Polymarket uses different city name conventions on
# "lowest temperature in" markets vs "highest temperature in" markets (e.g.
# "NYC" vs "New York City", "London" vs a specific airport alias).  Build this
# map explicitly — do NOT auto-derive from POLYMARKET_CITY_TO_STATION.
POLYMARKET_CITY_TO_STATION_LOW: dict[str, str] = {
    "chicago":       "KORD",
    "miami":         "KMIA",
    "los angeles":   "KLAX",
    "atlanta":       "KATL",
    "houston":       "KHOU",
    "seoul":         "RKSI",
    "kuala lumpur":  "WMKK",
    "busan":         "RKPK",
    "shenzhen":      "ZGSZ",
    "singapore":     "WSSS",
    "panama city":   "MPMG",
    # Low-side markets use shortened names for some cities
    "nyc":           "KJFK",   # Polymarket uses "NYC" on low-side markets
    "new york":      "KJFK",
    "london":        "EGLC",
    "paris":         "LFPB",
    "tokyo":         "RJTT",
    "shanghai":      "ZSPD",
}

# Reverse map for low-side: station → city display name
STATION_TO_CITY_LOW: dict[str, str] = {v: k.title() for k, v in POLYMARKET_CITY_TO_STATION_LOW.items()}


def is_highest_temp_market(market: dict) -> tuple[bool, "str | None"]:
    """
    Return (True, station_code) if this is a 'Will the highest temperature in
    <city> be <bracket> on <date>?' market for one of our configured cities.
    Lowest-temperature markets are explicitly skipped — the envelope model
    is built around the daily high, not the daily low.
    """
    q = (market.get("question") or "").lower()
    if "highest temperature in" not in q:
        return False, None
    for city, station in POLYMARKET_CITY_TO_STATION.items():
        if f"highest temperature in {city}" in q:
            return True, station
    return False, None


def is_lowest_temp_market(market: dict) -> tuple[bool, "str | None"]:
    """Return (True, station_code) for 'lowest temperature in <city>' markets.

    Uses POLYMARKET_CITY_TO_STATION_LOW which has explicit city aliases
    for low-side markets (Polymarket uses different names on the low side).
    """
    q = (market.get("question") or "").lower()
    if "lowest temperature in" not in q:
        return False, None
    for city, station in POLYMARKET_CITY_TO_STATION_LOW.items():
        if f"lowest temperature in {city}" in q:
            return True, station
    return False, None


def _decode_json_string(value, default):
    """Polymarket Gamma API returns several fields as JSON-encoded strings."""
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return value


# Bracket label patterns. Each regex captures the optional unit character [FC] so
# we can detect °C labels and convert bracket boundaries to °F before they enter
# the envelope model (which is entirely °F-native). US markets label in °F;
# all non-US Polymarket markets label in °C.
#
# Sign handling (#1528): LTE/GTE/EXACT are single-value patterns, so their
# value group allows an optional leading '-' ("-2°C", "-3°C or below") with
# no ambiguity. BETWEEN/RANGE_DASH are deliberately left sign-less: both
# already use '-'/'–' as the *range separator* between two values, and a
# leading minus on either side would be ambiguous with that separator (e.g.
# a hypothetical "-5-2°C"). A live Gamma API pull across all open weather
# markets (2026-11-15, 500 unique markets, tag_id=84) found negative-value
# labels only in LTE ("-3°C or below" et al.) and EXACT ("-1°C", "-2°C" ...)
# shapes -- zero BETWEEN/RANGE_DASH labels contain a negative value. Treat
# negative ranges as an open question rather than guess at the disambiguation
# rule now; revisit if live data ever shows one.
_LABEL_LTE = re.compile(
    r"(-?\d{1,3})\s*°?\s*([FC])?\s+or\s+(?:below|less|lower|under)", re.IGNORECASE
)
_LABEL_GTE = re.compile(
    r"(-?\d{1,3})\s*°?\s*([FC])?\s+or\s+(?:above|more|higher|over)", re.IGNORECASE
)
_LABEL_BETWEEN = re.compile(
    r"between\s+(\d{1,3})\s*(?:and|to|-|–)\s*(\d{1,3})\s*°?\s*([FC])?", re.IGNORECASE
)
# Range-dash requires an explicit unit character to avoid ambiguity with bare integers.
_LABEL_RANGE_DASH = re.compile(r"(\d{1,3})\s*[-–]\s*(\d{1,3})\s*°\s*([FC])", re.IGNORECASE)
# Bare single-value: "21°C" or "82°F". Polymarket Asian markets list each possible
# integer daily high as its own market option. Treat as 1-unit-wide bracket [N, N+1).
_LABEL_EXACT = re.compile(r"^\s*(-?\d{1,3})\s*°\s*([FC])\s*$", re.IGNORECASE)


def _to_f(val: float, unit_char: "str | None") -> float:
    """Convert val to °F if unit_char is 'C', otherwise return as-is."""
    if unit_char and unit_char.upper() == "C":
        return val * 9 / 5 + 32
    return val


def parse_bracket_from_market(market: dict) -> "Bracket | None":
    """
    Parse a Polymarket bracket market into a Bracket using the `groupItemTitle`
    field (e.g. "55°F or below", "between 28-30°C", "92°F or above"). Falls
    back to the question text when groupItemTitle is missing.
    All bracket boundaries are normalised to °F before storage — the envelope
    model is entirely °F-native.
    """
    condition_id = market.get("conditionId") or market.get("condition_id") or market.get("id")
    if not condition_id:
        return None

    label = (market.get("groupItemTitle") or market.get("question") or "").strip()
    if not label:
        return None

    if (m := _LABEL_LTE.search(label)):
        # Top-of-range label ("55°F or below") includes 55 itself, so the
        # exclusive-upper integral must extend to 56 (#917).
        unit = m.group(2)
        lo, hi = -50.0, _to_f(float(m.group(1)) + 1, unit)
    elif (m := _LABEL_GTE.search(label)):
        unit = m.group(2)
        lo, hi = _to_f(float(m.group(1)), unit), 200.0
    elif (m := _LABEL_BETWEEN.search(label)):
        # "between 28-30°C" means the daily high is 28, 29, OR 30 -- the real
        # interval [28, 31). Add 1 to the top edge before unit conversion,
        # matching _LABEL_EXACT (#917).
        unit = m.group(3)
        lo, hi = _to_f(float(m.group(1)), unit), _to_f(float(m.group(2)) + 1, unit)
    elif (m := _LABEL_RANGE_DASH.search(label)):
        # Check for ambiguous negative-range pattern (issue #1530): if the match
        # is immediately preceded by a dash, it's likely a negative-range attempt
        # like "-5-2°C", which mis-parses as "5-2°C" (dropping the leading minus)
        # and produces an inverted bracket. Fail loud instead of silent.
        start_pos = m.start()
        if start_pos > 0 and label[start_pos - 1] in '-–':
            log.warning("[parse] unparseable label: %r", label[:60])
            return None

        # "88-89°F" means the daily high is 88 OR 89 -- the real interval
        # [88, 90). Add 1 to the top edge before unit conversion, matching
        # _LABEL_EXACT (#917). Without this, p_normal_between integrates only
        # half the bracket's true width.
        unit = m.group(3)
        lo, hi = _to_f(float(m.group(1)), unit), _to_f(float(m.group(2)) + 1, unit)
    elif (m := _LABEL_EXACT.search(label)):
        unit = m.group(2)
        val = float(m.group(1))
        lo, hi = _to_f(val, unit), _to_f(val + 1, unit)
    else:
        log.warning("[parse] unparseable label: %r", label[:60])
        return None

    outcomes = _decode_json_string(market.get("outcomes"), [])
    prices = _decode_json_string(market.get("outcomePrices"), [])
    token_ids = _decode_json_string(market.get("clobTokenIds"), [])

    yes_idx = next((i for i, o in enumerate(outcomes) if str(o).lower() == "yes"), 0)
    no_idx = next((i for i, o in enumerate(outcomes) if str(o).lower() == "no"), 1)

    def _safe_price(idx: int) -> float:
        try:
            return float(prices[idx])
        except (IndexError, TypeError, ValueError):
            return 0.5

    yes_price = _safe_price(yes_idx)
    no_price = _safe_price(no_idx)
    yes_token = token_ids[yes_idx] if len(token_ids) > yes_idx else None
    no_token = token_ids[no_idx] if len(token_ids) > no_idx else None

    return Bracket(
        ticker=condition_id,
        low_f=lo,
        high_f=hi,
        # Clamped to the tradeable integer-cent range -- see Bracket's own
        # docstring comment for why, and yes_price_raw/no_price_raw below
        # for the unclamped float this destroys (issue #1076).
        yes_ask_cents=max(1, min(99, round(yes_price * 100))),
        yes_ask_size=0,
        no_ask_cents=max(1, min(99, round(no_price * 100))),
        no_ask_size=0,
        yes_token_id=yes_token,
        no_token_id=no_token,
        yes_price_raw=yes_price,
        no_price_raw=no_price,
    )


def minutes_to_settlement(market: dict) -> float:
    close_str = (
        market.get("endDate")
        or market.get("end_date_iso")
        or market.get("endDateIso")
        or market.get("close_time")
    )
    if not close_str:
        return 9999
    try:
        close = dtparse.parse(str(close_str))
        if close.tzinfo is None:
            close = close.replace(tzinfo=timezone.utc)
        return (close - datetime.now(timezone.utc)).total_seconds() / 60
    except Exception:
        return 9999


def _fetch_next_day_forecast(station: str, lead_hours: float) -> "tuple[float, float | None] | None":
    """Fetch (mu_f, sigma_f) for a station's next-day forecast (issue #687).

    Follows the same open_meteo -> gfs fallback convention as
    src/scripts/capture_forecasts.py: try the multi-model spread fetch first
    (both mu and cross-model sigma); if unavailable, fall back to the
    single-model GFS fetch (mu only -- sigma is always None there, since a
    single deterministic run has no cross-member spread to compute).

    Returns None when no station coordinates are configured or neither
    fetcher returns a usable forecast (e.g. all upstream requests failed).
    """
    coords = STATION_COORDS.get(station)
    if coords is None:
        return None
    lat, lon = coords
    result = fetch_open_meteo_with_spread(lat, lon, lead_hours=round(lead_hours))
    if result is not None:
        return result
    return fetch_gfs_with_spread(lat, lon, lead_hours=round(lead_hours))


def _resolve_next_day_mu_sigma(
    station: str, city: str, lead_hours: float, db, next_day_sigma_multiplier: float,
) -> "tuple[float, float] | None":
    """Resolve (mu, sigma) for a next-day candidate (issue #687).

    Implements the round-2 review's binding calibration consistency rule:
    per evaluation, use the matched EMOS lead-bin row's full (a, b, c, d), or
    none of it -- never a calibrated sigma paired with an uncalibrated mu.

    - If a fitted lead bin covers ``lead_hours``: mu = a + b*mu_stack,
      sigma = c + d*sigma_stack (exactly the transform EMOS serving would
      apply at that lead -- see src.model.emos_mode.apply_emos).
    - Otherwise: raw mu_stack (uncalibrated) with
      sigma = FORECAST_STDDEV_F * NEXT_DAY_SIGMA_MULTIPLIER (issue #687
      amendment 2 -- the same-day fallback FORECAST_STDDEV_F alone is tuned
      too tight for 12-36h lead).

    Returns None when no next-day forecast is available at all for the
    station (caller should skip the candidate, same as any other
    forecast-unavailable condition).
    """
    fetched = _fetch_next_day_forecast(station, lead_hours)
    if fetched is None:
        return None
    mu_stack, sigma_stack = fetched

    row = _select_emos_row(city, db, lead_hours * 60.0) if db is not None else None
    if row is not None:
        a, b, c, d = row["a"], row["b"], row["c"], row["d"]
        # sigma_stack may be None (GFS-only fallback carries no cross-model
        # spread) -- FORECAST_STDDEV_F stands in as the *raw* sigma fed into
        # this same row's (c, d) transform, so mu and sigma still come from
        # the identical calibration row (never fitted sigma with an
        # uncalibrated mu).
        sigma_raw = sigma_stack if sigma_stack is not None else FORECAST_STDDEV_F
        mu_cal = a + b * mu_stack
        sigma_cal = c + d * sigma_raw
        if sigma_cal > 0:
            return mu_cal, sigma_cal
        log.warning(
            "[next-day] sigma_cal=%.4f <= 0 for city=%s -- falling back to raw stack + multiplier",
            sigma_cal, city,
        )

    return mu_stack, FORECAST_STDDEV_F * next_day_sigma_multiplier


def _top_book_levels(
    entries: "list[dict] | None", best_first_desc: bool, limit: int = 3,
) -> "list[dict]":
    """Parse raw book entries into up to *limit* (default 3)
    {"price": float, "size": float} levels, sorted best-first (descending
    price for bids, ascending for asks).

    A single malformed entry (missing/unparseable price or size) is dropped
    rather than raising -- it should not cost us the rest of the book.
    """
    levels: "list[dict]" = []
    for entry in entries or []:
        try:
            levels.append({
                "price": float(entry["price"]),
                "size": float(entry.get("size") or 0),
            })
        except (KeyError, TypeError, ValueError):
            continue
    levels.sort(key=lambda lv: lv["price"], reverse=best_first_desc)
    return levels[:limit]


def _enrich_side_from_book(
    bracket: Bracket,
    side: "Literal['yes', 'no']",
    token_id: "str | None",
    orderbooks: "dict[str, dict] | None",
) -> None:
    """Populate one side's ask/bid/depth/status fields on *bracket* in place.

    Distinguishes a fetch failure from a genuine empty book WITHOUT changing
    ``fetch_orderbooks_batch``'s tested contract (it maps a failed fetch to
    ``{}``, which several other callers already rely on) -- a real CLOB `/book`
    response always carries "bids"/"asks" keys (even with empty lists when
    there's no liquidity), so a dict with neither key present is treated as a
    failed fetch, matching ``fetch_orderbooks_batch``'s ``{}`` sentinel.
    """
    if not token_id:
        return
    status_attr = f"{side}_book_status"
    try:
        if orderbooks is not None:
            ob = orderbooks.get(token_id)
        else:
            ob = get_orderbook(token_id)

        if not isinstance(ob, dict) or ("bids" not in ob and "asks" not in ob):
            setattr(bracket, status_attr, "fetch_failed")
            return

        bids = _top_book_levels(ob.get("bids"), best_first_desc=True)
        asks = _top_book_levels(ob.get("asks"), best_first_desc=False)
        setattr(bracket, f"{side}_bid_levels", bids or None)
        setattr(bracket, f"{side}_ask_levels", asks or None)

        if asks:
            best_ask = asks[0]["price"]
            setattr(bracket, f"{side}_ask_cents", max(1, min(99, round(best_ask * 100))))
            setattr(bracket, f"{side}_ask_size", sum(max(0, int(lv["size"])) for lv in asks))
            setattr(bracket, f"{side}_price_raw", best_ask)
        if bids:
            setattr(bracket, f"{side}_bid_raw", bids[0]["price"])

        if not bids and not asks:
            log.debug("[clob] %s %s...: empty book (no bid or ask levels)",
                       side.upper(), bracket.ticker[:14])
            setattr(bracket, status_attr, "empty_book")
        else:
            setattr(bracket, status_attr, "ok")
    except Exception as e:
        log.warning("[clob] %s %s...: %s", side.upper(), bracket.ticker[:14], e)
        setattr(bracket, status_attr, "fetch_failed")


def _enrich_from_clob(bracket: Bracket, orderbooks: "dict[str, dict] | None" = None) -> None:
    """Overwrite bracket ask prices with live CLOB data, and record top-of-book
    bid/ask plus per-level depth (top 3, both sides) -- issue #1077.

    Only called when ENABLE_CLOB_ENRICHMENT=True. Reuses whatever order book
    was already fetched (no extra HTTP calls beyond what enrichment already
    made for the ask price alone) -- the book response already contains bids
    and further ask/bid levels; this just stops discarding them.

    Args:
        bracket: The bracket to enrich in-place.
        orderbooks: Optional pre-fetched dict mapping token_id → orderbook.
            When provided the cached result is used directly (no HTTP call).
            When ``None`` (default) a fresh ``get_orderbook()`` call is made
            per token, preserving backward-compatible single-market behaviour.
    """
    if not ENABLE_CLOB_ENRICHMENT:
        return

    _enrich_side_from_book(bracket, "yes", bracket.yes_token_id, orderbooks)
    _enrich_side_from_book(bracket, "no", bracket.no_token_id, orderbooks)


# Ask-side band (inclusive, integer cents) that triggers a real order-book
# fetch purely for telemetry -- issue #1579. The only band the H4
# favourite-rule forward test (#1545) trades, so bounding the batched
# fetch to this band keeps it cheap regardless of how many brackets
# scan_markets evaluates this poll.
H4_ZONE_ASK_MIN_CENTS = 75
H4_ZONE_ASK_MAX_CENTS = 99


def _ask_in_h4_zone(ask_cents) -> bool:
    return ask_cents is not None and H4_ZONE_ASK_MIN_CENTS <= ask_cents <= H4_ZONE_ASK_MAX_CENTS


def enrich_h4_zone_book_levels(
    snapshots: "list[dict]",
    fetch_books_batch_fn=None,
) -> None:
    """Populate ``yes``/``no`` ``*_ask_levels``/``*_bid_levels``/
    ``*_book_status`` on each H4-zone snapshot, via exactly ONE batched
    order-book request -- issue #1579.

    **Why this exists.** ``yes_ask_cents``/``no_ask_cents`` are the Gamma
    ``outcomePrices`` displayed/mid price, not a real ask -- #1545's H4
    forward test was measured against that displayed price, not the book.
    The snapshot fields this writes already exist (``Bracket``'s own
    ``_enrich_from_clob``/``_enrich_side_from_book`` populate them) but
    only when ``ENABLE_CLOB_ENRICHMENT=True``, which defaults off and has
    never been enabled in production (0 rows, Oct-Dec 2026). This function
    is independent of that flag -- it always runs -- and bounded to the H4
    zone so it stays cheap.

    **Additive only.** Mutates qualifying dicts in *snapshots* in place;
    it NEVER writes ``yes_ask``/``no_ask``/``yes_price_raw``/
    ``no_price_raw`` or any gate/sizing field -- the H4 forward test and
    its evaluator depend on those being untouched. Non-qualifying
    snapshots, and sides whose ``*_book_status`` is already set (e.g. by
    ``ENABLE_CLOB_ENRICHMENT``'s own per-bracket fetch, if ever enabled
    alongside this), are left exactly as they were -- this only fills
    gaps, never overwrites an already-populated side.

    A snapshot qualifies when EITHER side's already-computed ask
    (``snap["yes_ask"]``/``snap["no_ask"]``) is in
    ``[H4_ZONE_ASK_MIN_CENTS, H4_ZONE_ASK_MAX_CENTS]``. Out-of-band
    snapshots are skipped entirely: no token id is collected for them and
    no HTTP request is made on their behalf.

    **Never fails or slows a poll.** Bounded to exactly one
    ``fetch_books_batch_fn`` call (a single batched HTTP request with a
    short timeout) regardless of how many brackets qualify this poll. On
    any failure -- the batched call itself raises, or returns something
    unusable -- every attempted side's ``*_book_status`` is set to
    ``"error"`` and the function returns normally; it never raises, never
    retries, and never falls back to a per-bracket fetch.

    Args:
        snapshots: the list of snapshot dicts scan_markets() returned
            (mutated in place).
        fetch_books_batch_fn: injected for tests; defaults to
            ``src.data.polymarket.fetch_books_batch``.
    """
    fetch_fn = fetch_books_batch_fn or fetch_books_batch
    in_zone = [
        snap for snap in snapshots
        if _ask_in_h4_zone(snap.get("yes_ask")) or _ask_in_h4_zone(snap.get("no_ask"))
    ]
    if not in_zone:
        return

    targets: "list[tuple[dict, str, str]]" = []  # (snap, side, token_id)
    for snap in in_zone:
        for side in ("yes", "no"):
            if snap.get(f"{side}_book_status") is not None:
                continue  # already populated by another path -- don't overwrite
            tid = snap.get(f"{side}_token_id")
            if tid:
                targets.append((snap, side, tid))

    if not targets:
        return

    token_ids = list(dict.fromkeys(tid for _, _, tid in targets))

    try:
        books = fetch_fn(token_ids)
    except Exception as e:
        log.warning("[h4-zone-book] batched fetch raised: %s", e)
        books = {}

    if not isinstance(books, dict):
        books = {}

    for snap, side, tid in targets:
        ob = books.get(tid)
        if not isinstance(ob, dict) or ("bids" not in ob and "asks" not in ob):
            snap[f"{side}_book_status"] = "error"
            continue
        bids = _top_book_levels(ob.get("bids"), best_first_desc=True, limit=5)
        asks = _top_book_levels(ob.get("asks"), best_first_desc=False, limit=5)
        snap[f"{side}_bid_levels"] = bids or None
        snap[f"{side}_ask_levels"] = asks or None
        snap[f"{side}_book_status"] = "ok" if (bids or asks) else "empty"


def enrich_candidate_entry_book_levels(
    candidates: "list[Candidate]",
    fetch_books_batch_fn=None,
) -> None:
    """Populate ``real_ask_cents``/``entry_book_status`` on every *candidate*
    with a real order-book read of the side actually being entered, via
    exactly ONE batched order-book request -- issue #1595.

    **Why this exists.** ``enrich_h4_zone_book_levels`` (#1579) only reads a
    real book for brackets whose *displayed* ask sits in the 75-99c H4 band --
    a repricing check (#1595) found 46/128 recent shadow trades had no real
    price at all because their displayed price fell outside that band, and
    the ones that did have a real price were mispriced by +2.7c (YES) /
    +5.1c (NO) on average versus the stored ``actual_price``. This function
    covers every bracket that actually produces a shadow or live candidate,
    regardless of its displayed price -- the H4 zone band itself
    (``H4_ZONE_ASK_MIN/MAX_CENTS``) is untouched; this is a second, wider
    capture aimed at a different population (candidates, not all snapshots).

    **Additive only.** Sets only ``real_ask_cents``/``entry_book_status`` on
    each *candidate* object -- it never touches ``cand.price_cents``,
    ``cand.edge_cents``, ``cand.confidence``, or any other field any gate or
    ``actual_price``/``pnl`` computation reads.

    Only the side actually bought is fetched: ``cand.bracket.yes_token_id``
    for a YES candidate, ``cand.bracket.no_token_id`` for a NO candidate
    (never the other side -- the #737 class of bug, where a NO row was once
    priced off the YES side).

    **Never fails or slows a poll.** Bounded to exactly one
    ``fetch_books_batch_fn`` call (a single batched HTTP request with a
    short timeout) regardless of how many candidates this poll produced; no
    call at all when there are no candidates or none carry a token id. On
    any failure -- the batched call itself raises, or returns something
    unusable -- every attempted candidate's ``entry_book_status`` is set to
    ``"error"`` (``real_ask_cents`` stays ``None``) and the function returns
    normally; it never raises, never retries, and never falls back to a
    per-candidate fetch.

    Args:
        candidates: the list of Candidate objects scan_markets() returned
            (mutated in place).
        fetch_books_batch_fn: injected for tests; defaults to
            ``src.data.polymarket.fetch_books_batch``.
    """
    fetch_fn = fetch_books_batch_fn or fetch_books_batch

    targets: "list[tuple[Candidate, str]]" = []  # (candidate, token_id)
    for cand in candidates:
        token_id = cand.bracket.yes_token_id if cand.side == "YES" else cand.bracket.no_token_id
        if token_id:
            targets.append((cand, token_id))
        else:
            cand.entry_book_status = "error"

    if not targets:
        return

    token_ids = list(dict.fromkeys(tid for _, tid in targets))

    try:
        books = fetch_fn(token_ids)
    except Exception as e:
        log.warning("[entry-book] batched fetch raised: %s", e)
        books = {}

    if not isinstance(books, dict):
        books = {}

    for cand, tid in targets:
        ob = books.get(tid)
        if not isinstance(ob, dict) or ("bids" not in ob and "asks" not in ob):
            cand.entry_book_status = "error"
            continue
        asks = _top_book_levels(ob.get("asks"), best_first_desc=False, limit=1)
        if asks:
            cand.real_ask_cents = round(asks[0]["price"] * 100, 2)
            cand.entry_book_status = "ok"
        else:
            cand.entry_book_status = "empty"


@dataclass
class Candidate:
    """A market where our model sees a tradeable edge."""
    station: str
    bracket: Bracket
    side: str           # "YES" or "NO"
    edge_cents: float   # expected value in cents (must be >= MIN_EDGE_CENTS)
    price_cents: int    # ask price in cents for the flagged side
    confidence: float   # p_yes for YES side, 1-p_yes for NO side
    p_yes: float        # raw model probability (always P(YES))
    ev_yes: float       # expected value of buying YES
    ev_no: float        # expected value of buying NO
    minutes_to_settlement: float
    market: dict        # raw market dict (for logging, do not mutate)
    # Pre-clamp (uncapped) model probability and its derived edges -- issue #551.
    # Always populated by scan_markets(); equals the capped p_yes/ev_* fields when
    # MODEL_PROB_CAP did not fire. Entry gates never read these -- only ranking
    # (behind RANK_ON_RAW_PROB) and logging do.
    p_yes_raw: "float | None" = field(default=None)
    ev_yes_raw: "float | None" = field(default=None)
    ev_no_raw: "float | None" = field(default=None)
    taf_disruption: bool = field(default=False)  # TEMPO/PROB TS/SH/FG overlap
    shadow: bool = field(default=False)           # True when yes_enabled=False for station
    direction: Literal["high", "low"] = field(default="high")  # daily-high or daily-low market
    # True when this candidate came from next-day evaluation (issue #687) --
    # a forecast-only evaluation of a station's next market, always shadow=True
    # regardless of station overrides (no live entries from next-day eval).
    is_next_day: bool = field(default=False)
    # True when a same-station LIVE position was open at next-day-evaluation
    # time (issue #704, Gap 2) -- read-only telemetry so the shadow window can
    # quantify cross-day exposure overlap; always False for same-day
    # candidates (is_next_day=False). Never used to gate or alter the live
    # entry decision.
    today_position_open: bool = field(default=False)
    # The market's own settlement date (YYYY-MM-DD), issue #1543 -- always
    # ``_decision_date`` (the market's end_dt.date()), which is already
    # correct on every path: same-day, next-day evaluation (issue #687), and
    # the #820 day-mismatch evening path. Exists because `is_next_day` is a
    # UTC-day label that silently mislabels evening western-hemisphere
    # entries as "same-day" when the market itself settles on the station's
    # next local day -- this field records the truth without changing
    # `is_next_day`, any gate, or any probability. Purely descriptive.
    market_date: "str | None" = field(default=None)
    # Real order-book ask (cents, float -- not clamped to [1, 99]) of the
    # side actually entered, and how it was obtained -- issue #1595.
    # Populated by enrich_candidate_entry_book_levels() after scan_markets()
    # returns; None/None until then (e.g. in any test building a Candidate
    # directly). Purely descriptive telemetry: never read by any gate,
    # `price_cents`/`edge_cents`, or `actual_price`/`pnl` computation.
    real_ask_cents: "float | None" = field(default=None)
    entry_book_status: "str | None" = field(default=None)  # 'ok' / 'empty' / 'error'


def no_entry_margin_gap(
    bracket: Bracket, state: WeatherState, market_date: date | None = None,
) -> float | None:
    """Distance in °F between the bracket and the expected daily high, for NO entries.

    Returns None when the gate does not apply:
    - no forecast or running-high data available
    - the forecast sits inside the bracket (historically 7% loss rate — the
      envelope model prices these adequately)
    - the running daily high already exceeds the bracket top (the daily max
      cannot decrease, so NO can no longer lose)

    market_date is the market's settlement date. In the evening window where a
    market is already same-day by UTC but the station's local day has not
    rolled over (issue #784), ``current_high_f`` was observed on the *previous*
    local day and says nothing about the market's own daily max — every
    current-high branch above would misfire on it, so the gate falls back to
    forecast only.
    """
    forecast = state.forecast_high_f if state.forecast_high_f is not None else state.secondary_forecast_f
    current = state.current_high_f
    if market_date is not None and state.now_local.date() != market_date:
        current = None
    bases = [v for v in (forecast, current) if v is not None]
    if not bases:
        return None
    base = max(bases)
    if base < bracket.low_f:
        # Bracket above: at risk if the temp climbs into it
        return bracket.low_f - base
    if bracket.high_f < 200 and base > bracket.high_f:
        if current is not None and current > bracket.high_f:
            return None
        return base - bracket.high_f
    return None


def scan_markets(
    weather: "dict[str, WeatherState]",
    markets: list,
    db=None,
    orderbooks: "dict[str, dict] | None" = None,
    weather_low: "dict | None" = None,
    prob_low_fn=None,
) -> "tuple[list[Candidate], list[dict]]":
    """Scan all Polymarket markets against current weather states.

    Args:
        weather: dict mapping station code → WeatherState (only stations we have data for)
        markets: list of raw market dicts from get_weather_markets()
        db: optional Database instance — when provided, TAF disruption is checked per candidate
        orderbooks: optional pre-fetched dict mapping token_id → orderbook dict.
            When provided, CLOB enrichment reads from this dict instead of
            making individual HTTP calls (one call per token, batched upstream).
            When ``None``, falls back to per-bracket ``get_orderbook()`` calls.
        weather_low: optional dict mapping station → low-side weather state for low markets.
            When None, low-side markets are detected but not scored (skipped silently).
        prob_low_fn: callable(bracket, state_low, mins_left, forecast_stddev_f) → float.
            Required when weather_low is provided. Injected by the caller so this
            module does not directly depend on the low-side model package.

    Returns:
        (candidates, all_snapshots) where:
        - candidates: markets where edge >= MIN_EDGE_CENTS for YES or NO side
        - all_snapshots: every evaluated market as a snapshot dict (for logging)
    """
    candidates: list[Candidate] = []
    snapshots: list[dict] = []
    ts = datetime.now(timezone.utc).isoformat()
    skip_reason_counts: Counter = Counter()  # Track skip reasons for final summary

    # Ensemble summary cache for the scan_decisions "Forecast inputs" fields
    # (issue #756 locked data contract: demote, don't retire -- these are
    # sourced from the same read-only model_forecast_log query the old Edge
    # tab used, get_ensemble_distribution(), never a live fetch). Cached per
    # (station, date) for this scan only so a station with several brackets
    # doesn't repeat the DB read once per bracket.
    _ensemble_cache: "dict[tuple[str, str], dict | None]" = {}

    def _ensemble_summary(station_code: str, date_str: str) -> dict:
        key = (station_code, date_str)
        if key not in _ensemble_cache:
            try:
                _ensemble_cache[key] = (
                    get_ensemble_distribution(station_code, date_str, db) if db is not None else None
                )
            except Exception as e:
                log.debug("[ensemble_summary] %s %s: %s", station_code, date_str, e)
                _ensemble_cache[key] = None
        ens = _ensemble_cache[key]
        if not ens:
            return {"ensemble_mean": None, "ensemble_members": None,
                    "ensemble_range_low": None, "ensemble_range_high": None}
        rng = ens.get("range") or (None, None)
        mean = ens.get("ensemble_mean")
        return {
            "ensemble_mean": round(mean, 2) if mean is not None else None,
            "ensemble_members": ens.get("member_count"),
            "ensemble_range_low": round(rng[0], 2) if rng[0] is not None else None,
            "ensemble_range_high": round(rng[1], 2) if rng[1] is not None else None,
        }

    # Read shadow YES thresholds from live config (DB-backed) so they can be
    # tuned via the dashboard without restarting the bot.  Fall back to
    # CONFIG_DEFAULTS when db is unavailable (tests, CLI runs without a DB).
    if db is not None:
        _live = get_live_config(db)
        shadow_yes_edge_min  = float(_live.get("SHADOW_MIN_EDGE_CENTS_YES",  CONFIG_DEFAULTS["SHADOW_MIN_EDGE_CENTS_YES"]))
        shadow_yes_conf_min  = float(_live.get("SHADOW_MIN_CONFIDENCE_YES",  CONFIG_DEFAULTS["SHADOW_MIN_CONFIDENCE_YES"]))
        shadow_yes_price_min = int(_live.get("SHADOW_MIN_PRICE_CENTS_YES", CONFIG_DEFAULTS["SHADOW_MIN_PRICE_CENTS_YES"]))
        rank_on_raw_prob = bool(_live.get("RANK_ON_RAW_PROB", CONFIG_DEFAULTS["RANK_ON_RAW_PROB"]))
        # DEB_ENABLED resolved once per scan from live config (issue #549) —
        # passed into true_probability_yes so the dashboard toggle is respected
        # without a per-bracket DB read.
        _deb_enabled = bool(_live.get("DEB_ENABLED", CONFIG_DEFAULTS["DEB_ENABLED"]))
        # USE_ENSEMBLE_SIGMA resolved once per scan from live config (issue #448) —
        # same pattern as DEB_ENABLED. Default off: no live behaviour change
        # until a station's ensemble_sigma_f is populated AND this is flipped on.
        _use_ensemble_sigma = bool(_live.get("USE_ENSEMBLE_SIGMA", CONFIG_DEFAULTS["USE_ENSEMBLE_SIGMA"]))
        # Entry-gate thresholds live-read from bot_config (issue #644): the
        # dashboard already exposed these keys, but the gates below consumed
        # the import-time module constants, so edits (e.g. MIN_PRICE_CENTS=75
        # set on 2026-07) were silently ignored until a process restart with
        # matching env vars. Raw rows (not get_live_config) so that a key the
        # DB has never seeded falls back to the module constant, which is
        # env-var aware.
        try:
            _raw_cfg = db.get_all_config()
        except Exception:
            _raw_cfg = {}

        def _cfg(key, default, cast):
            try:
                return cast(_raw_cfg[key]) if key in _raw_cfg else default
            except (ValueError, TypeError):
                return default
        min_edge_cents      = _cfg("MIN_EDGE_CENTS", MIN_EDGE_CENTS, float)
        max_edge_cents      = _cfg("MAX_EDGE_CENTS", MAX_EDGE_CENTS, float)
        min_price_cents     = _cfg("MIN_PRICE_CENTS", MIN_PRICE_CENTS, lambda v: int(float(v)))
        max_conf_yes_for_no = _cfg("MAX_CONFIDENCE_YES_FOR_NO", MAX_CONFIDENCE_YES_FOR_NO, float)
        sigma_climb_fraction = _cfg("ENVELOPE_SIGMA_CLIMB_FRACTION", ENVELOPE_SIGMA_CLIMB_FRACTION, float)
        # Next-day evaluation (issue #687), default off -- resolved once per
        # scan, same pattern as DEB_ENABLED/USE_ENSEMBLE_SIGMA above.
        next_day_evaluation = bool(_live.get("NEXT_DAY_EVALUATION", CONFIG_DEFAULTS["NEXT_DAY_EVALUATION"]))
        next_day_sigma_multiplier = float(_live.get(
            "NEXT_DAY_SIGMA_MULTIPLIER", CONFIG_DEFAULTS["NEXT_DAY_SIGMA_MULTIPLIER"]
        ))
        # LOW-direction scan rollback (issue #733), default off -- resolved
        # once per scan, same pattern as NEXT_DAY_EVALUATION above.
        enable_low_markets = bool(_live.get("ENABLE_LOW_MARKETS", CONFIG_DEFAULTS["ENABLE_LOW_MARKETS"]))
        # Station exclusion (issue #1500), default empty -- resolved once per
        # scan, same live-config pattern as the flags above. Unlike
        # SHADOW_STATIONS/DISABLED_STATIONS (which only suppress LIVE trading),
        # an excluded station is skipped below before any evaluation.
        excluded_stations = parse_station_list(
            _live.get("EXCLUDED_STATIONS", CONFIG_DEFAULTS["EXCLUDED_STATIONS"])
        )
        # Earliest same-day entry hour (issue #1506), default 6 -- resolved
        # once per scan, same live-config pattern as excluded_stations above.
        # Applied to the same-day loop only -- see the per-market gate below.
        earliest_entry_local_hour = int(_live.get(
            "EARLIEST_ENTRY_LOCAL_HOUR", CONFIG_DEFAULTS["EARLIEST_ENTRY_LOCAL_HOUR"]
        ))
    else:
        shadow_yes_edge_min  = float(CONFIG_DEFAULTS["SHADOW_MIN_EDGE_CENTS_YES"])
        shadow_yes_conf_min  = float(CONFIG_DEFAULTS["SHADOW_MIN_CONFIDENCE_YES"])
        shadow_yes_price_min = int(CONFIG_DEFAULTS["SHADOW_MIN_PRICE_CENTS_YES"])
        rank_on_raw_prob = bool(CONFIG_DEFAULTS["RANK_ON_RAW_PROB"])
        _deb_enabled = None  # no DB: envelope falls back to the DEB_ENABLED env var
        _use_ensemble_sigma = None  # no DB: envelope falls back to the USE_ENSEMBLE_SIGMA env var
        min_edge_cents      = MIN_EDGE_CENTS
        max_edge_cents      = MAX_EDGE_CENTS
        min_price_cents     = MIN_PRICE_CENTS
        max_conf_yes_for_no = MAX_CONFIDENCE_YES_FOR_NO
        sigma_climb_fraction = ENVELOPE_SIGMA_CLIMB_FRACTION
        # No DB: fall back to the env var (same precedence pattern as
        # DEB_ENABLED/USE_ENSEMBLE_SIGMA's env-var fallback, applied here
        # directly since next-day resolution has no downstream env fallback
        # of its own).
        next_day_evaluation = os.getenv(
            "NEXT_DAY_EVALUATION", str(CONFIG_DEFAULTS["NEXT_DAY_EVALUATION"])
        ).strip().lower() == "true"
        next_day_sigma_multiplier = float(os.getenv(
            "NEXT_DAY_SIGMA_MULTIPLIER", str(CONFIG_DEFAULTS["NEXT_DAY_SIGMA_MULTIPLIER"])
        ))
        enable_low_markets = os.getenv(
            "ENABLE_LOW_MARKETS", str(CONFIG_DEFAULTS["ENABLE_LOW_MARKETS"])
        ).strip().lower() == "true"
        excluded_stations = parse_station_list(
            os.getenv("EXCLUDED_STATIONS", str(CONFIG_DEFAULTS["EXCLUDED_STATIONS"]))
        )
        earliest_entry_local_hour = int(os.getenv(
            "EARLIEST_ENTRY_LOCAL_HOUR", str(CONFIG_DEFAULTS["EARLIEST_ENTRY_LOCAL_HOUR"])
        ))

    # Next-day evaluation (issue #687): per-station eligibility + which future
    # date to treat as "next-day" for that station. Computed once per scan,
    # entirely behind next_day_evaluation (default off) -- while off,
    # eligible_next_day_date stays empty and the per-market wrong_date check
    # below never takes the next-day branch, so behaviour is byte-for-byte
    # unchanged from today.
    #
    # Eligibility is per-station: once today's own market for a station is
    # past MIN_MINUTES_TO_SETTLEMENT (or absent from the fetched market set),
    # that station's next market (by closest endDate) becomes evaluable. A
    # station whose today-market is still live is unaffected.
    today_utc = datetime.now(timezone.utc).date()
    eligible_next_day_date: dict = {}
    if next_day_evaluation:
        _today_mins_by_station: dict = {}
        _next_dates_by_station: dict = {}
        for _m in markets:
            _is_temp, _station = is_highest_temp_market(_m)
            if not _is_temp or _station not in weather:
                continue
            _end_str = (
                _m.get("endDate") or _m.get("end_date_iso")
                or _m.get("endDateIso") or _m.get("close_time") or ""
            )
            if not _end_str:
                continue
            try:
                _end_dt = dtparse.parse(str(_end_str))
                if _end_dt.tzinfo is None:
                    _end_dt = _end_dt.replace(tzinfo=timezone.utc)
            except Exception:
                continue
            if _end_dt.date() == today_utc:
                _mins = minutes_to_settlement(_m)
                _today_mins_by_station[_station] = max(
                    _today_mins_by_station.get(_station, -9999.0), _mins
                )
            elif _end_dt.date() > today_utc:
                _next_dates_by_station.setdefault(_station, set()).add(_end_dt.date())

        for _station, _dates in _next_dates_by_station.items():
            _today_mins = _today_mins_by_station.get(_station)
            if _today_mins is not None and _today_mins >= MIN_MINUTES_TO_SETTLEMENT:
                continue  # today's market still live for this station -- not eligible
            # Issue #704 (Note 3): deliberately `min(_dates)` -- the closest
            # future-dated market -- rather than a strict `today_utc + 1`.
            # If a station's day+1 market is unlisted but day+2 exists, this
            # picks a 36-60h-lead market instead of hard-skipping the station
            # for the day. Decision: keep `min(_dates)` rather than restrict to
            # strict day+1, because the actual lead is already recorded per
            # candidate row and does not need a second column to be
            # analyzable. Below, `mins_left` for the next-day branch is that
            # market's OWN lead time (its close is this future date, not
            # today's) -- it flows unchanged into
            # Candidate.minutes_to_settlement and from there into
            # candidates.minutes_to_settlement (see run.py's insert_candidate
            # call), so the shadow window can already segment by actual lead
            # bucket (e.g. ~24h vs ~48h) without any new instrumentation.
            # Shadow-only routing (is_next_day_eval forces shadow=True) and
            # the lead-binned EMOS sigma machinery (#665) make a stale/long
            # lead tolerable in the meantime.
            eligible_next_day_date[_station] = min(_dates)  # closest future date

    for market in markets:
        try:
            is_temp, station = is_highest_temp_market(market)
            if not is_temp:
                # Market is not a highest-temp market; don't even count it
                continue
            if station in excluded_stations:
                # Issue #1500: station fully excluded from evaluation -- no
                # candidates, no scan_decisions row, counted separately from
                # every other skip reason so exclusions stay visible.
                log.debug("[%s] -- SKIPPED %s: in EXCLUDED_STATIONS", station, "station_excluded")
                skip_reason_counts["station_excluded"] += 1
                continue
            if station not in weather:
                # It's a highest-temp market but we have no weather data for this station
                skip_reason_counts["not_highest_temp"] += 1
                continue

            mins_left = minutes_to_settlement(market)
            if mins_left < MIN_MINUTES_TO_SETTLEMENT:
                label = market.get("groupItemTitle") or market.get("question", "")[:40]
                log.debug("[%s] -- SKIPPED %s: closes in %.1f min < %d min",
                          station, "outside_window", mins_left, MIN_MINUTES_TO_SETTLEMENT)
                skip_reason_counts["outside_window"] += 1
                continue

            # Only trade markets that settle today (UTC). Markets closing on a future
            # date use tomorrow's weather — our METAR data is only valid for today.
            end_str = (
                market.get("endDate") or market.get("end_date_iso")
                or market.get("endDateIso") or market.get("close_time") or ""
            )
            wrong_date_skipped = False
            is_next_day_eval = False
            _day_mismatch = False  # issue #820: local day != settlement day
            # The settlement date this bracket's scan_decisions row is keyed
            # on (issue #756) -- today for the same-day path, the market's own
            # future date for a next-day evaluation. Defaults to today_utc so
            # a market with no parseable end date still gets a sane key.
            _decision_date = today_utc.isoformat()
            if end_str:
                try:
                    end_dt = dtparse.parse(str(end_str))
                    if end_dt.tzinfo is None:
                        end_dt = end_dt.replace(tzinfo=timezone.utc)
                    if end_dt.date() != today_utc:
                        # Issue #687: a station past its own MIN_MINUTES_TO_SETTLEMENT
                        # (or with no today-market at all) may evaluate its next
                        # market instead of hard-skipping here -- see the
                        # eligible_next_day_date precompute above. Per-station only;
                        # a station whose today-market is still live never reaches
                        # this branch's eligibility (precompute excludes it).
                        if next_day_evaluation and eligible_next_day_date.get(station) == end_dt.date():
                            is_next_day_eval = True
                            _decision_date = end_dt.date().isoformat()
                        else:
                            label = market.get("groupItemTitle") or market.get("question", "")[:40]
                            log.debug("[%s] -- SKIPPED %s: closes %s != today (%s)",
                                      station, "wrong_date", end_dt.date(), today_utc)
                            skip_reason_counts["wrong_date"] += 1
                            wrong_date_skipped = True
                except Exception:
                    pass

            if wrong_date_skipped:
                continue

            if not is_next_day_eval:
                # Issue #1506: EARLIEST_ENTRY_LOCAL_HOUR raises (never
                # lowers) this station's same-day entry start past its own
                # STATION_ACTIVE_HOURS start. Same-day only, by design --
                # next-day evaluation (is_next_day_eval branch, issue #687)
                # is shadow-only research on tomorrow's market and is
                # explicitly excluded from this gate (and from every live or
                # shadow decision either way).
                _active_start, _ = STATION_ACTIVE_HOURS.get(station, (6, 23))
                _effective_start = max(_active_start, earliest_entry_local_hour)
                _local_hour = weather[station].now_local.hour
                if _local_hour < _effective_start:
                    log.debug(
                        "[%s] -- SKIPPED %s: local hour %d < entry hour %02d:00",
                        station, "before_earliest_entry_hour", _local_hour, _effective_start,
                    )
                    skip_reason_counts["before_earliest_entry_hour"] += 1
                    continue

            bracket = parse_bracket_from_market(market)
            if not bracket:
                label = market.get("groupItemTitle") or market.get("question", "")[:40]
                log.debug("[%s] -- SKIPPED %s: %s", station, "bracket_parse_fail", label)
                skip_reason_counts["bracket_parse_fail"] += 1
                continue

            if ENABLE_CLOB_ENRICHMENT:
                _enrich_from_clob(bracket, orderbooks=orderbooks)

            state = weather[station]
            city = STATION_TO_CITY.get(station, station)

            # Only meaningful for next-day candidates (issue #704, Gap 2);
            # stays False for the same-day path below.
            _next_day_today_position_open = False

            if is_next_day_eval:
                # Issue #687: next-day evaluation is its own explicit
                # probability path -- never true_probability_yes on a doctored
                # state (see envelope.next_day_probability_yes docstring).
                # mins_left here is this market's own lead time (its close is
                # the next-day date, not today's), so it doubles as the lead
                # hours the #665 lead-bin machinery expects.
                emos_mode_used = get_city_mode(city, db) if db is not None else "legacy"
                # Issue #704 (Gap 2): record whether a same-station LIVE
                # position is open right now, so the shadow window can
                # quantify cross-day exposure overlap for the deferred
                # cross-day-exposure-policy question. Read-only lookup --
                # never gates or alters this (or any) live decision.
                _next_day_today_position_open = (
                    db.has_open_live_position(station) if db is not None else False
                )
                _resolved = _resolve_next_day_mu_sigma(
                    station, city, mins_left / 60.0, db, next_day_sigma_multiplier
                )
                if _resolved is None:
                    label = market.get("groupItemTitle") or market.get("question", "")[:40]
                    log.debug("[%s] -- SKIPPED %s: no next-day forecast available",
                              station, "next_day_forecast_unavailable")
                    skip_reason_counts["next_day_forecast_unavailable"] += 1
                    continue
                _next_day_mu, _next_day_sigma = _resolved
                p_yes = next_day_probability_yes(bracket, _next_day_mu, _next_day_sigma)
                # Next-day rows have no today-anchored running high/latest temp
                # to report (that's the whole point of forecast-only
                # evaluation) -- forecast_high reflects the actual mean fed
                # into p_yes rather than today's (irrelevant) forecast_high_f.
                _snap_current_high = None
                _snap_latest_temp = None
                _snap_forecast_high = _next_day_mu
            else:
                # EMOS mode switching: determine mode for this city and optionally
                # apply linear bias correction to forecast_mean and forecast_stddev.
                emos_mode_used = "legacy"
                emos_stddev_override = None
                # Sigma EMOS serving should feed apply_emos (issue #448): the
                # station's ensemble_sigma_f when USE_ENSEMBLE_SIGMA is on and the
                # value is available, else the legacy fixed FORECAST_STDDEV_F.
                # Resolves to FORECAST_STDDEV_F unchanged while the flag is off.
                _sigma_raw = resolve_sigma_raw(state, _use_ensemble_sigma, FORECAST_STDDEV_F)
                if db is not None:
                    mode = get_city_mode(city, db)
                    if mode == "emos_shadow":
                        # Shadow: compute the SERVING construction (#658 — plain
                        # stack mean → apply_emos → + intraday delta) for logging
                        # only; legacy probabilities are served unchanged. Logging
                        # the same values the primary path would serve keeps the
                        # shadow comparison honest. mins_left drives per-lead-bin
                        # sigma coefficient selection when a city has been
                        # retrained at more than one lead bin (issue #665); a
                        # city fit only at the legacy default bin sees no change.
                        _serving = emos_serving_mu(state, city, db, _sigma_raw, minutes_to_settlement=mins_left)
                        if _serving is not None:
                            _mu_final, _sigma_cal = _serving
                            log.debug(
                                "[emos] shadow city=%s legacy_mu=%.2f emos_mu=%.2f"
                                " legacy_sigma=%.2f emos_sigma=%.2f",
                                city,
                                state.corrected_mu_f or state.deb_mu_f or state.forecast_high_f or 0.0,
                                _mu_final,
                                _sigma_raw,
                                _sigma_cal,
                            )
                        emos_mode_used = "emos_shadow"
                    elif mode == "emos_primary":
                        if not _check_ready_for_promotion(city, db):
                            log.warning(
                                "[emos] city=%s emos_primary but ready_for_promotion=0"
                                " — falling back to legacy",
                                city,
                            )
                            emos_mode_used = "legacy"
                        else:
                            # #658 layer contract: EMOS consumes the plain
                            # equal-weight stack mean it was TRAINED on — never
                            # corrected_mu_f/deb_mu_f (train/serve parity; the
                            # residual correction drops out of this path because
                            # EMOS's intercept learns the same static bias). The
                            # decayed intraday delta is layered on top inside
                            # emos_serving_mu. mins_left drives per-lead-bin sigma
                            # coefficient selection (issue #665) -- unchanged
                            # behaviour for any city fit only at the legacy
                            # default lead bin.
                            _serving = emos_serving_mu(state, city, db, _sigma_raw, minutes_to_settlement=mins_left)
                            if _serving is None:
                                log.warning(
                                    "[emos] city=%s emos_primary but no stack member"
                                    " forecast on state — falling back to legacy",
                                    city,
                                )
                                emos_mode_used = "legacy"
                            else:
                                _mu_final, _sigma_cal = _serving
                                # Inject calibrated values into a patched state so
                                # true_probability_yes uses the EMOS-corrected mean.
                                # We do this by temporarily wrapping: pass corrected_mu_f
                                # and a stddev override without mutating the shared state.
                                #
                                # obs_bias_offset_f=None alongside it is NOT optional
                                # (issue #657 recurrence): true_probability_yes adds
                                # obs_bias_offset_f on top of forecast_mean unconditionally
                                # (src/model/envelope.py), regardless of where forecast_mean
                                # came from. builder.py already clears that field to None
                                # whenever ITS OWN intraday correction (compute_correction)
                                # succeeds, for exactly this double-counting reason -- but
                                # compute_correction legitimately returns None for several
                                # ordinary reasons (no deb_mu_f, no fresh observation, a
                                # stale one), and emos_serving_mu() above does not depend on
                                # it succeeding at all. Left unset here, an emos_primary
                                # city on a poll where compute_correction happened to miss
                                # would get EMOS's already bias-corrected mean (its fitted
                                # intercept exists specifically to absorb that bias) PLUS
                                # the uncapped legacy nowcast nudge stacked on top -- the
                                # same error class #657 fixed for the legacy path, just
                                # unguarded on this newer one.
                                from dataclasses import replace as _dc_replace
                                state = _dc_replace(state, corrected_mu_f=_mu_final,
                                                     obs_bias_offset_f=None)
                                emos_stddev_override = _sigma_cal
                                emos_mode_used = "emos_primary"

                if emos_stddev_override is not None:
                    # emos_stddev_override is already the EMOS-calibrated sigma (derived
                    # from _sigma_raw, which itself may already be ensemble_sigma_f-based
                    # -- see resolve_sigma_raw above). Pass use_ensemble_sigma=False so
                    # true_probability_yes uses this value as-is instead of re-overriding
                    # it with the raw state.ensemble_sigma_f (issue #448).
                    p_yes = true_probability_yes(bracket, state, mins_left, forecast_stddev=emos_stddev_override, deb_enabled=_deb_enabled, sigma_climb_fraction=sigma_climb_fraction, use_ensemble_sigma=False, settlement_date=date.fromisoformat(_decision_date))
                else:
                    p_yes = true_probability_yes(bracket, state, mins_left, deb_enabled=_deb_enabled, sigma_climb_fraction=sigma_climb_fraction, use_ensemble_sigma=_use_ensemble_sigma, settlement_date=date.fromisoformat(_decision_date))
                _snap_current_high = state.current_high_f
                _snap_latest_temp = state.latest_temp_f
                _snap_forecast_high = state.corrected_mu_f or state.deb_mu_f or state.forecast_high_f

                # Issue #820: evening false-certainty entries. When the
                # WeatherState's local day differs from the market's settlement
                # day (e.g. 19:00-22:00 CDT where UTC has rolled over but
                # Chicago hasn't), current_high_f and the observation-anchored
                # envelope are from the wrong day. true_probability_yes already
                # skips the observation-based certainty shortcuts in this
                # scenario (via the settlement_date parameter) -- here we force
                # the candidate to shadow so no live entry can fire on a
                # day-mismatched evaluation.
                _day_mismatch = (not is_next_day_eval
                                 and state.now_local.date() != date.fromisoformat(_decision_date))
                if _day_mismatch:
                    log.info(
                        "[%s] day-mismatch: state local=%s market=%s"
                        " -- forcing shadow (issue #820)",
                        station, state.now_local.date(), _decision_date,
                    )

            raw_p_yes = p_yes
            # round() avoids IEEE 754 creep: 1.0-0.95 = 0.050000000000000044
            # which would silently fail the p_yes <= MAX_CONFIDENCE_YES_FOR_NO=0.05 gate.
            _cap_lower = round(1.0 - MODEL_PROB_CAP, 10)
            p_yes = min(max(p_yes, _cap_lower), MODEL_PROB_CAP)
            if raw_p_yes != p_yes and db is not None:
                db.log_guardrail_event(
                    ts, station, "cap_applied", raw_p_yes, p_yes, bracket.ticker
                )
            fee = estimate_fee_cents(min(bracket.yes_ask_cents, bracket.no_ask_cents))

            ev_yes = p_yes * 100 - bracket.yes_ask_cents - fee
            ev_no = (1 - p_yes) * 100 - bracket.no_ask_cents - fee
            # Raw (pre-clamp) edges -- logging + optional ranking only (issue #551).
            # Entry gates above/below always use ev_yes/ev_no (capped).
            ev_yes_raw = raw_p_yes * 100 - bracket.yes_ask_cents - fee
            ev_no_raw = (1 - raw_p_yes) * 100 - bracket.no_ask_cents - fee

            snap = {
                "ts": ts, "station": station, "ticker": bracket.ticker,
                "bracket_low": bracket.low_f, "bracket_high": bracket.high_f,
                "yes_ask": bracket.yes_ask_cents, "no_ask": bracket.no_ask_cents,
                # Token ids for each side, always populated by
                # parse_bracket_from_market() regardless of
                # ENABLE_CLOB_ENRICHMENT -- additive, issue #1553. The only
                # consumer is src.strategy.favourite_pilot (needs the
                # qualifying side's token id for the eventual #1554 order);
                # scan_decisions deliberately does NOT persist these (see
                # _SCAN_DECISION_KNOWN_DROPPED_FIELDS in src/scripts/run.py).
                "yes_token_id": bracket.yes_token_id, "no_token_id": bracket.no_token_id,
                # Unclamped float prices alongside the clamped cents fields
                # above -- issue #1076. Additive only; no consumer of
                # yes_ask/no_ask changes behaviour.
                "yes_price_raw": bracket.yes_price_raw, "no_price_raw": bracket.no_price_raw,
                # Real order-book bid/ask + top-3 depth per side, captured at
                # scan time when ENABLE_CLOB_ENRICHMENT=True -- issue #1077.
                # All None when enrichment is off, a side had no token_id, or
                # the fetch failed (never a fabricated price -- see
                # yes_book_status/no_book_status for why a field is None).
                "yes_bid_raw": bracket.yes_bid_raw, "no_bid_raw": bracket.no_bid_raw,
                "yes_bid_levels": bracket.yes_bid_levels, "yes_ask_levels": bracket.yes_ask_levels,
                "no_bid_levels": bracket.no_bid_levels, "no_ask_levels": bracket.no_ask_levels,
                "yes_book_status": bracket.yes_book_status, "no_book_status": bracket.no_book_status,
                "current_high": _snap_current_high, "latest_temp": _snap_latest_temp,
                "forecast_high": _snap_forecast_high, "p_yes": round(p_yes, 4),
                "raw_p_yes": round(raw_p_yes, 4), "capped_p_yes": round(p_yes, 4),
                "ev_yes": round(ev_yes, 2), "ev_no": round(ev_no, 2),
                "ev_yes_raw": round(ev_yes_raw, 2), "ev_no_raw": round(ev_no_raw, 2),
                "minutes_to_settlement": round(mins_left, 1),
                "emos_mode": emos_mode_used,
                "is_next_day": 1 if is_next_day_eval else 0,
                "direction": "high",  # issue #876 -- all high-side snapshots
                # scan_decisions fields (issue #756) -- date/poll_ts key + persist
                # the poll this bracket was evaluated in; side/gate_* are filled
                # in below once the gate outcome for this bracket is known.
                "date": _decision_date, "poll_ts": ts,
                "side": None, "gate_verdict": None, "gate_actual": None,
                "gate_threshold": None, "gate_unit": None, "gate_detail": None,
            }
            snap.update(_ensemble_summary(station, _decision_date))
            snapshots.append(snap)

            # Check for a tradeable edge
            candidate = None
            skipped_reason = None
            label = market.get("groupItemTitle") or f"{bracket.low_f:.0f}-{bracket.high_f:.0f}°F"

            # Determine per-side shadow status from DB override or env fallback
            station_override = db.get_station_override(station) if db else None
            if station_override is not None:
                yes_enabled = station_override["yes_enabled"]
                no_enabled = station_override["no_enabled"]
            else:
                # Fall back to env vars: shadow if in SHADOW_STATIONS or per-side set
                yes_enabled = (station not in SHADOW_STATIONS) and (station not in SHADOW_STATIONS_YES)
                no_enabled = (station not in SHADOW_STATIONS) and (station not in SHADOW_STATIONS_NO)

            shadow_yes = not yes_enabled
            shadow_no = not no_enabled

            # Unbiased bracket-evaluation execution mode (#826): station-level
            # determination of whether any live trading is possible for this
            # bracket's station.  "shadow" when both sides are shadow-only,
            # "live" otherwise (paper-mode override applied in run.py).
            if yes_enabled or no_enabled:
                execution_mode = "live"
            else:
                execution_mode = "shadow"
            snap["execution_mode"] = execution_mode
            snap["settlement_date"] = _decision_date

            # Use looser shadow thresholds on the YES shadow path so the
            # shadow loop can collect data.  The NO branch is untouched.
            _yes_edge = shadow_yes_edge_min if shadow_yes else min_edge_cents
            _yes_conf = shadow_yes_conf_min if shadow_yes else MIN_CONFIDENCE_YES
            _yes_price = shadow_yes_price_min if shadow_yes else min_price_cents

            # Gate-verdict fields (issue #756) -- set alongside skipped_reason/
            # candidate at each existing branch below, purely observational
            # (never read back into any gate condition in this function).
            gate_verdict = None
            gate_actual = None
            gate_threshold = None
            gate_unit = None
            gate_detail = None

            if ev_yes >= _yes_edge and p_yes >= _yes_conf and bracket.yes_ask_cents >= _yes_price:
                if ev_yes > max_edge_cents:
                    skipped_reason = "max_edge"
                    log.debug("[%s] -- SKIPPED %s: %s edge=%.2f¢ > MAX=%.2f¢",
                              station, skipped_reason, "YES", ev_yes, max_edge_cents)
                    skip_reason_counts[skipped_reason] += 1
                    gate_verdict = "above_max_edge"
                    gate_actual, gate_threshold, gate_unit = ev_yes, max_edge_cents, "cents"
                else:
                    candidate = Candidate(
                        station=station, bracket=bracket, side="YES",
                        edge_cents=ev_yes, price_cents=bracket.yes_ask_cents,
                        confidence=p_yes, p_yes=p_yes,
                        ev_yes=ev_yes, ev_no=ev_no,
                        minutes_to_settlement=mins_left, market=market,
                        # Issue #687: next-day candidates are always shadow-only
                        # -- no live entries under any circumstance -- regardless
                        # of the station's own yes_enabled override. The gate
                        # thresholds above (_yes_edge/_yes_conf/_yes_price) still
                        # use the station's real shadow_yes classification
                        # unchanged; only the final routing flag is forced here.
                        # Issue #820: day-mismatch candidates are also forced to
                        # shadow -- the WeatherState's local day differs from the
                        # settlement day, so observations are from the wrong day.
                        shadow=(shadow_yes or is_next_day_eval or _day_mismatch),
                        p_yes_raw=raw_p_yes, ev_yes_raw=ev_yes_raw, ev_no_raw=ev_no_raw,
                        is_next_day=is_next_day_eval,
                        today_position_open=_next_day_today_position_open,
                        market_date=_decision_date,
                    )
                    if _day_mismatch:
                        gate_verdict = "day_mismatch_shadow"
                    elif is_next_day_eval:
                        gate_verdict = "next_day_shadow"
                    elif shadow_yes:
                        gate_verdict = "shadow_only"
                    else:
                        # Pre-execution placeholder -- run.py's entry-guard /
                        # execution seam resolves this to entry_guard,
                        # timeout_today, or (confirmed) traded_live.
                        gate_verdict = "traded_live"
            elif ev_no >= min_edge_cents and p_yes <= max_conf_yes_for_no and bracket.no_ask_cents >= min_price_cents:
                # Next-day: skip the margin gate rather than evaluate it against
                # `state.forecast_high_f`/`current_high_f` -- those are today's
                # observation-anchored values and have no bearing on a next-day
                # bracket (same safety property as the probability path itself).
                # Same-day: pass the settlement date so the gate can drop
                # `current_high_f` when the station's local day lags it (#784).
                margin_gap = (
                    no_entry_margin_gap(
                        bracket, state, market_date=date.fromisoformat(_decision_date),
                    )
                    if not is_next_day_eval else None
                )
                if ev_no > max_edge_cents:
                    skipped_reason = "max_edge"
                    log.debug("[%s] -- SKIPPED %s: %s edge=%.2f¢ > MAX=%.2f¢",
                              station, skipped_reason, "NO", ev_no, max_edge_cents)
                    skip_reason_counts[skipped_reason] += 1
                    gate_verdict = "above_max_edge"
                    gate_actual, gate_threshold, gate_unit = ev_no, max_edge_cents, "cents"
                elif margin_gap is not None and margin_gap < MIN_FORECAST_BRACKET_MARGIN_F:
                    skipped_reason = "margin_gate"
                    log.debug("[%s] -- SKIPPED %s: bracket %.1f-%.1fF within %.1fF of expected high (< %.1fF)",
                              station, skipped_reason, bracket.low_f, bracket.high_f,
                              margin_gap, MIN_FORECAST_BRACKET_MARGIN_F)
                    skip_reason_counts[skipped_reason] += 1
                    gate_verdict = "margin_gate"
                    gate_actual, gate_threshold, gate_unit = margin_gap, MIN_FORECAST_BRACKET_MARGIN_F, "degrees_f"
                else:
                    # MAE gate (issue #307): suppress live NO entries when rolling MAE
                    # exceeds MAX_RESIDUAL_MAE_F_FOR_LIVE. Shadow continues so data
                    # keeps accumulating while the station is gated.
                    _mae_suppressed = False
                    _mae_actual = None
                    if db is not None and not shadow_no:
                        _res_stats = compute_residual_stats(city, db)
                        if _res_stats is not None and _res_stats.live_suppressed:
                            shadow_no = True
                            _mae_suppressed = True
                            _mae_actual = _res_stats.rolling_mae
                            log.info(
                                "[%s] MAE gate: rolling_mae=%.2f°F > threshold → "
                                "forcing NO to shadow (live suppressed)",
                                station, _res_stats.rolling_mae,
                            )
                    candidate = Candidate(
                        station=station, bracket=bracket, side="NO",
                        edge_cents=ev_no, price_cents=bracket.no_ask_cents,
                        confidence=1 - p_yes, p_yes=p_yes,
                        ev_yes=ev_yes, ev_no=ev_no,
                        minutes_to_settlement=mins_left, market=market,
                        shadow=(shadow_no or is_next_day_eval or _day_mismatch),
                        p_yes_raw=raw_p_yes, ev_yes_raw=ev_yes_raw, ev_no_raw=ev_no_raw,
                        is_next_day=is_next_day_eval,
                        today_position_open=_next_day_today_position_open,
                        market_date=_decision_date,
                    )
                    if _day_mismatch:
                        gate_verdict = "day_mismatch_shadow"
                    elif is_next_day_eval:
                        gate_verdict = "next_day_shadow"
                    elif _mae_suppressed:
                        gate_verdict = "mae_gate"
                        gate_actual, gate_threshold, gate_unit = (
                            _mae_actual, MAX_RESIDUAL_MAE_F_FOR_LIVE, "degrees_f"
                        )
                    elif shadow_no:
                        gate_verdict = "shadow_only"
                    else:
                        # Pre-execution placeholder -- same seam as the YES path.
                        gate_verdict = "traded_live"
            else:
                # YES gates passed but NO gate failed (or both edges below MIN_EDGE_CENTS).
                # YES branch is now handled above unconditionally, so only NO failures
                # and low-edge cases reach here.
                if ev_no >= min_edge_cents:
                    if p_yes > max_conf_yes_for_no:
                        skipped_reason = "confidence_gate"
                        log.debug("[%s] -- SKIPPED %s: p_yes=%.4f > MAX=%.4f",
                                  station, skipped_reason, p_yes, max_conf_yes_for_no)
                        gate_verdict = "below_min_confidence"
                        gate_actual, gate_threshold, gate_unit = p_yes, max_conf_yes_for_no, "probability"
                    elif bracket.no_ask_cents < min_price_cents:
                        skipped_reason = "min_edge"
                        log.debug("[%s] -- SKIPPED %s: NO price=%.0f¢ < MIN=%.0f¢",
                                  station, skipped_reason, bracket.no_ask_cents, min_price_cents)
                        # NOTE: skipped_reason is mislabeled "min_edge" here for the
                        # skip_reason_counts summary (pre-existing, left as-is -- out
                        # of scope for #756) -- the real failing condition is the NO
                        # price floor, so the verdict reflects that correctly.
                        gate_verdict = "below_min_price"
                        gate_actual, gate_threshold, gate_unit = bracket.no_ask_cents, min_price_cents, "cents"
                    else:
                        # Unreachable in practice: if ev_no/p_yes/no_ask all satisfy
                        # the elif above, this bracket would already have taken the
                        # NO-candidate branch above it. Kept only so skipped_reason/
                        # gate_verdict are never left unset.
                        skipped_reason = "min_edge"
                        gate_verdict = "below_min_edge"
                        gate_actual, gate_threshold, gate_unit = max(ev_yes, ev_no), min_edge_cents, "cents"
                    skip_reason_counts[skipped_reason] += 1
                else:
                    # Both edges below MIN_EDGE_CENTS
                    skipped_reason = "min_edge"
                    log.debug("[%s] -- SKIPPED %s: max(%.2f¢, %.2f¢) < MIN=%.2f¢",
                              station, skipped_reason, ev_yes, ev_no, min_edge_cents)
                    skip_reason_counts[skipped_reason] += 1
                    gate_verdict = "below_min_edge"
                    gate_actual, gate_threshold, gate_unit = max(ev_yes, ev_no), min_edge_cents, "cents"

            snap["side"] = candidate.side if candidate else None
            snap["gate_verdict"] = gate_verdict
            snap["gate_actual"] = round(gate_actual, 4) if gate_actual is not None else None
            snap["gate_threshold"] = gate_threshold
            snap["gate_unit"] = gate_unit
            snap["gate_detail"] = gate_detail

            if candidate and db:
                _taf_city = STATION_TO_CITY.get(station, "")
                if _taf_city:
                    now_utc = datetime.now(timezone.utc)
                    peak_start = now_utc.isoformat()
                    peak_end = (now_utc + timedelta(minutes=mins_left)).isoformat()
                    taf_flag = check_taf_disruption(_taf_city, db, peak_start, peak_end)
                    candidate.taf_disruption = taf_flag
                    if taf_flag:
                        factor = float(os.getenv("TAF_DISRUPTION_CONFIDENCE_FACTOR", "0.85"))
                        candidate.confidence *= factor
                        log.info(
                            "  [cue] %s taf_disruption=True confidence=%.2f",
                            _taf_city, candidate.confidence,
                        )

            if candidate:
                candidates.append(candidate)
                label = market.get("groupItemTitle") or f"{bracket.low_f:.0f}-{bracket.high_f:.0f}°F"
                end_date = market.get("endDate") or market.get("end_date_iso") or "?"
                log.info(
                    "  ** FLAGGED [%s] %s %s @ %sc edge=%.2fc p=%.2f%% closes=%s",
                    station, label, candidate.side, candidate.price_cents,
                    candidate.edge_cents, candidate.confidence * 100, str(end_date)[:10],
                )

        except Exception as e:
            mid = (market.get("conditionId") or market.get("id") or "unknown")[:16]
            log.warning("[market] error processing %s...: %s, skipping", mid, e, exc_info=True)
            continue

    # -----------------------------------------------------------------------
    # Low-side scan (Epic C, shadow-only).  Only runs when weather_low is
    # provided — absent that dict no low-side state is available to score.
    # All low-side candidates are emitted with shadow=True regardless of any
    # station_overrides settings (promotion to live is tracked in #458).
    #
    # Issue #733 (2026-07-17 rollback decision): additionally gated behind
    # ENABLE_LOW_MARKETS, default OFF — the bot focuses on daily-HIGH markets
    # only. LOW never traded live (shadow-only since #455) but accumulated a
    # disproportionate bug trail (#554, #610, permanently-unsettled LOW shadow
    # rows). Flip the flag to restore the previous shadow-only behaviour.
    # -----------------------------------------------------------------------
    if enable_low_markets and weather_low and prob_low_fn is not None:
        for market in markets:
            try:
                is_low, station = is_lowest_temp_market(market)
                if not is_low:
                    continue
                if station in excluded_stations:
                    # Issue #1500: same exclusion as the HIGH-direction loop above.
                    log.debug("[%s] -- SKIPPED %s: in EXCLUDED_STATIONS", station, "station_excluded")
                    skip_reason_counts["station_excluded"] += 1
                    continue
                if station not in weather_low:
                    skip_reason_counts["low_no_state"] += 1
                    continue

                mins_left = minutes_to_settlement(market)
                if mins_left < MIN_MINUTES_TO_SETTLEMENT:
                    skip_reason_counts["outside_window"] += 1
                    continue

                end_str = (
                    market.get("endDate") or market.get("end_date_iso")
                    or market.get("endDateIso") or market.get("close_time") or ""
                )
                if end_str:
                    try:
                        end_dt = dtparse.parse(str(end_str))
                        if end_dt.tzinfo is None:
                            end_dt = end_dt.replace(tzinfo=timezone.utc)
                        if end_dt.date() != datetime.now(timezone.utc).date():
                            skip_reason_counts["wrong_date"] += 1
                            continue
                    except Exception:
                        pass

                bracket = parse_bracket_from_market(market)
                if not bracket:
                    skip_reason_counts["bracket_parse_fail"] += 1
                    continue

                if ENABLE_CLOB_ENRICHMENT:
                    _enrich_from_clob(bracket, orderbooks=orderbooks)

                state_low = weather_low[station]
                p_yes = prob_low_fn(bracket, state_low, mins_left, FORECAST_STDDEV_F)
                raw_p_yes_low = p_yes
                # Issue #567 decision: clamp symmetrically to [1-cap, cap], matching the
                # high-side clamp above (~L744), instead of the upper-only clamp PR #564
                # deliberately left in place (that PR's scope excluded any live-gate
                # change; it flagged this asymmetry as a follow-up). No concrete reason
                # was found for the low side needing an unfloored small p, so we align
                # for consistency. This is still shadow-only (low-side scanner currently
                # records zero shadow trades per bug #554) so it has no live impact.
                _cap_lower_low = round(1.0 - MODEL_PROB_CAP, 10)
                p_yes = min(max(p_yes, _cap_lower_low), MODEL_PROB_CAP)

                ev_yes = (p_yes * 100 - bracket.yes_ask_cents) - estimate_fee_cents(bracket.yes_ask_cents)
                ev_no  = ((1 - p_yes) * 100 - bracket.no_ask_cents) - estimate_fee_cents(bracket.no_ask_cents)
                # Raw (pre-clamp) edges -- logging + optional ranking only (issue #551).
                ev_yes_raw = (raw_p_yes_low * 100 - bracket.yes_ask_cents) - estimate_fee_cents(bracket.yes_ask_cents)
                ev_no_raw  = ((1 - raw_p_yes_low) * 100 - bracket.no_ask_cents) - estimate_fee_cents(bracket.no_ask_cents)

                low_candidate = None
                if ev_no >= min_edge_cents and bracket.no_ask_cents >= min_price_cents:
                    if ev_no <= max_edge_cents:
                        low_candidate = Candidate(
                            station=station, bracket=bracket, side="NO",
                            edge_cents=ev_no, price_cents=bracket.no_ask_cents,
                            confidence=1 - p_yes, p_yes=p_yes,
                            ev_yes=ev_yes, ev_no=ev_no,
                            minutes_to_settlement=mins_left, market=market,
                            shadow=True,          # low-side is shadow-only this week
                            direction="low",
                            p_yes_raw=raw_p_yes_low, ev_yes_raw=ev_yes_raw, ev_no_raw=ev_no_raw,
                        )
                    else:
                        skip_reason_counts["max_edge"] += 1
                elif ev_yes >= min_edge_cents and p_yes >= MIN_CONFIDENCE_YES and bracket.yes_ask_cents >= min_price_cents:
                    if ev_yes <= max_edge_cents:
                        low_candidate = Candidate(
                            station=station, bracket=bracket, side="YES",
                            edge_cents=ev_yes, price_cents=bracket.yes_ask_cents,
                            confidence=p_yes, p_yes=p_yes,
                            ev_yes=ev_yes, ev_no=ev_no,
                            minutes_to_settlement=mins_left, market=market,
                            shadow=True,          # low-side is shadow-only this week
                            direction="low",
                            p_yes_raw=raw_p_yes_low, ev_yes_raw=ev_yes_raw, ev_no_raw=ev_no_raw,
                        )
                    else:
                        skip_reason_counts["max_edge"] += 1
                else:
                    skip_reason_counts["min_edge"] += 1

                if low_candidate:
                    candidates.append(low_candidate)
                    label = market.get("groupItemTitle") or f"{bracket.low_f:.0f}-{bracket.high_f:.0f}°F"
                    log.info(
                        "  ** FLAGGED LOW [%s] %s %s @ %sc edge=%.2fc p=%.2f%% (shadow)",
                        station, label, low_candidate.side, low_candidate.price_cents,
                        low_candidate.edge_cents, low_candidate.confidence * 100,
                    )

            except Exception as e:
                mid = (market.get("conditionId") or market.get("id") or "unknown")[:16]
                log.warning("[low-market] error processing %s...: %s, skipping", mid, e, exc_info=True)
                continue

    # Log summary at INFO level
    num_flagged = len(candidates)
    total_markets = len(markets)
    counts_str = ", ".join(f"{count} {reason}" for reason, count in skip_reason_counts.most_common())
    log.info("[scan] %d markets: %d flagged, %s", total_markets, num_flagged, counts_str)

    # RANK_ON_RAW_PROB (issue #551, default off): re-order candidates for execution
    # by the raw-probability-derived edge on their flagged side, instead of scan
    # order. Entry gates above are untouched either way -- this only changes which
    # candidate is preferred when capital/risk slots run out. Bit-identical to
    # today's behaviour while the flag is off (no sort is applied at all).
    if rank_on_raw_prob:
        candidates.sort(
            key=lambda c: c.ev_yes_raw if c.side == "YES" else c.ev_no_raw,
            reverse=True,
        )

    return candidates, snapshots

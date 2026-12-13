"""Polymarket API client. No authentication required for read-only access."""
import logging
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx

from src.http_client import cached_fetch_json, fetch, USER_AGENT

log = logging.getLogger(__name__)
from src.config import (
    POLYMARKET_GAMMA_API, POLYMARKET_CLOB_API,
    POLYMARKET_WEATHER_TAG_ID, HTTP_TIMEOUT_SECONDS,
    CLOB_BOOKS_BATCH_TIMEOUT_SECONDS,
)


#: Safety cap on the number of `/markets/keyset` pages `get_weather_markets()`
#: will walk before giving up (issue #1434). At 100 markets/page this allows
#: up to 100,000 markets -- ~29x the ~3,400 active weather markets seen live
#: on 2026-10-16 -- so it should never bite in practice. It exists purely to
#: guarantee termination if the API ever echoes a `next_cursor` forever (a
#: server bug), and treats that case as a real failure (raises) rather than
#: silently returning a partial list, for the same reason a fetch failure
#: does below.
MAX_WEATHER_MARKET_PAGES = 1000


def get_weather_markets() -> list[dict]:
    """Fetch all active weather-tagged markets via Polymarket Gamma API.

    Paginated via the Gamma API's cursor-based `/markets/keyset` endpoint
    (100 per page, walked via the `after_cursor` it returns) -- NOT the
    `offset`-based `/markets` endpoint this used before issue #1434. The
    Gamma API hard-rejects `offset >= 2100` for this query
    (`422 "offset too large, use /markets/keyset for deeper pagination"`),
    and as of 2026-10-15 the weather-market universe grew past that wall, so
    every market created after it went silently unseen. `/markets/keyset`
    also rejects `offset` outright ("offset is not allowed on keyset
    endpoints") -- `after_cursor` is the only supported pagination param.

    Each page URL (including the cursor) is cached for 5 min so back-to-back
    polls don't re-fetch. Markets open/close infrequently within a session.

    A fetch failure on ANY page -- including the first -- raises
    ``RuntimeError`` rather than returning whatever was accumulated so far.
    ``cached_fetch_json`` collapses "offset too large" and a transient
    network failure into the same ``None`` return, so this function cannot
    (and must not try to) tell them apart; what matters is that neither one
    is silently treated as "reached the end of the list" the way the old
    offset loop treated an API rejection. Callers already handle this:
    ``src/scripts/run.py`` wraps this call in try/except and skips the poll
    on exception, logging it loudly instead of recording a falsely-healthy
    "N weather markets fetched" line.
    """
    all_markets: list[dict] = []
    seen_ids: set[str] = set()
    cursor: "str | None" = None

    for page_num in range(MAX_WEATHER_MARKET_PAGES):
        url = (
            f"{POLYMARKET_GAMMA_API}/markets/keyset"
            f"?limit=100&active=true&closed=false"
            f"&tag_id={POLYMARKET_WEATHER_TAG_ID}"
        )
        if cursor:
            url += f"&after_cursor={cursor}"
        data = cached_fetch_json(url, ttl_minutes=5)
        if data is None:
            raise RuntimeError(
                f"[polymarket] weather market fetch failed on page {page_num} "
                f"(after {len(all_markets)} market(s) collected) -- refusing "
                f"to treat this as end-of-results"
            )

        batch = data.get("markets", []) if isinstance(data, dict) else (
            data if isinstance(data, list) else []
        )
        for m in batch:
            mid = m.get("conditionId") or m.get("condition_id") or m.get("id")
            if mid and mid not in seen_ids:
                seen_ids.add(mid)
                all_markets.append(m)

        cursor = data.get("next_cursor") if isinstance(data, dict) else None
        if not cursor:
            log.info(
                "[polymarket] %s weather markets fetched (complete, %s page(s))",
                len(all_markets), page_num + 1,
            )
            return all_markets

    raise RuntimeError(
        f"[polymarket] weather market pagination did not terminate within "
        f"{MAX_WEATHER_MARKET_PAGES} pages ({len(all_markets)} market(s) "
        f"collected) -- treating as a failure rather than returning a "
        f"silently truncated list"
    )


def _select_matching_market(result: "list[dict]", ticker: str) -> "dict | None":
    """Return the entry in *result* whose condition ID equals *ticker*.

    The Gamma ``/markets?condition_ids=...`` endpoint is expected to return
    exactly the requested market, but nothing guarantees that: a filter that
    is silently ignored/mis-applied, or a response with more than one
    element, would previously have been resolved via a blind ``result[0]``
    -- reading an arbitrary market's price as this ticker's resolution
    (issue #867).

    - If any entry carries an identifiable condition ID (``conditionId`` or
      ``condition_id``) that matches *ticker* (case-insensitive), that entry
      is returned -- regardless of its position in the list.
    - If entries carry condition IDs and NONE of them match, the response is
      positively for the wrong market(s): returns ``None``.
    - If no entry carries an identifiable condition ID at all (e.g. a stub
      response), the match cannot be verified either way -- falls back to
      ``result[0]`` for backward compatibility.
    """
    saw_any_condition_id = False
    for market in result:
        cid = market.get("conditionId") or market.get("condition_id")
        if cid is None:
            continue
        saw_any_condition_id = True
        if str(cid).lower() == str(ticker).lower():
            return market
    if saw_any_condition_id:
        return None
    return result[0]


def _parse_outcome_yes_price(market: dict) -> "int | None":
    """Extract the YES ``outcomePrices`` value (in cents, rounded) from one
    Gamma API market record, or ``None`` if the field is absent/unparseable.

    Shared by ``fetch_market_final_price`` (single-market path) and
    ``fetch_market_resolutions_batch`` (batched path, issue #1227) so the
    parsing logic -- and its failure modes -- has exactly one implementation.
    """
    import json as _json

    raw = market.get("outcomePrices")
    if raw is None:
        return None

    # outcomePrices may arrive as a JSON string or already a list
    if isinstance(raw, str):
        try:
            prices = _json.loads(raw)
        except Exception:
            return None
    else:
        prices = raw

    if not prices:
        return None

    try:
        yes_price = float(prices[0])
    except (ValueError, TypeError, IndexError):
        return None

    return round(yes_price * 100)


#: ticker -> final YES price (cents) for every market whose ``closed=true``
#: lookup in this process returned a verified matching row (issue #1387).
#: Written by ``fetch_market_final_price`` as a free by-product of the call
#: ``fetch_market_resolution`` already makes; read via ``market_seen_closed``.
_CLOSED_SEEN: "dict[str, int | None]" = {}


def market_seen_closed(ticker: str) -> bool:
    """True if the most recent ``fetch_market_final_price(ticker)`` in this
    process got a matching ``closed=true`` row (so Gamma says the market is
    closed). Costs no HTTP call. Never feeds a settlement decision."""
    return ticker in _CLOSED_SEEN


def fetch_market_final_price(ticker: str) -> int | None:
    """Fetch the final resolved YES price (in cents) for a closed market.

    Queries the Polymarket Gamma API for the market identified by *ticker*
    (the 0x condition ID). Returns the YES ``outcomePrices`` value rounded to
    the nearest integer cent, or ``None`` if the market is not found, not yet
    resolved, the API call fails, or the response does not verifiably match
    *ticker* (see ``_select_matching_market`` -- issue #867: a market whose
    ``conditionId`` disagrees with the requested ticker is never trusted).

    The ``outcomePrices`` field is a JSON-encoded list of decimal strings where
    index 0 is the YES price and index 1 is the NO price, e.g.
    ``'["0.97", "0.03"]'``.  A resolved-YES market shows YES ~= 1.00 (100c)
    and a resolved-NO market shows YES ~= 0.00 (0c).
    """
    url = f"{POLYMARKET_GAMMA_API}/markets?condition_ids={ticker}&closed=true"
    _CLOSED_SEEN.pop(ticker, None)
    try:
        r = fetch(url, timeout=HTTP_TIMEOUT_SECONDS)
        r.raise_for_status()
        result = r.json()
        if not result:
            log.debug("[polymarket] fetch_market_final_price(%s...): empty response (market not yet resolved)", ticker[:14])
            return None
        market = _select_matching_market(result, ticker)
        if market is None:
            log.warning(
                "[polymarket] fetch_market_final_price(%s...): response condition_id(s) "
                "did not match the requested ticker -- refusing to read a foreign market",
                ticker[:14],
            )
            return None
    except Exception as e:
        log.warning("[polymarket] fetch_market_final_price(%s...): %s", ticker[:14], e)
        return None

    price = _parse_outcome_yes_price(market)
    _CLOSED_SEEN[ticker] = price
    return price


# A market only counts as definitively resolved when its final YES price is
# pinned at an extreme. A market that is closed (trading ended) but not yet
# resolved by UMA can report intermediate last-trade prices; settling from
# those (or from METAR truth) booked wrong outcomes ~22% of the time (#644).
RESOLVED_YES_MIN_CENTS = 95
RESOLVED_NO_MAX_CENTS = 5


def _classify_resolution(price: "int | None", ticker: str) -> "bool | None":
    """Map a final YES price (cents) to True/False/None per the
    RESOLVED_YES_MIN_CENTS/RESOLVED_NO_MAX_CENTS thresholds. Shared by
    ``fetch_market_resolution`` and ``fetch_market_resolutions_batch``
    (issue #1227) so both paths apply the exact same definition of
    "resolved" -- see ``fetch_market_resolution``'s docstring for why an
    intermediate price is treated as unresolved, not guessed.
    """
    if price is None:
        return None
    if price >= RESOLVED_YES_MIN_CENTS:
        return True
    if price <= RESOLVED_NO_MAX_CENTS:
        return False
    log.warning(
        "[polymarket] market %s... closed with ambiguous final YES price %sc "
        "-- treating as unresolved", str(ticker)[:14], price,
    )
    return None


def _parse_gamma_dt(raw) -> "datetime | None":
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _opt_float(raw) -> "float | None":
    try:
        return None if raw is None else float(raw)
    except (TypeError, ValueError):
        return None


def fetch_market_state(ticker: str) -> "dict | None":
    """Market metadata for stuck-position triage (issue #1301). Read-only;
    does NOT feed any settlement decision and does not touch
    ``_classify_resolution`` / ``RESOLVED_*_CENTS``.

    Gamma returns nothing for a closed market unless ``closed=true`` is
    passed, and (per the 2026-10-13 host diagnosis) nothing for an open one
    when it is -- so both lookups are tried (closed=true first, then the
    default) and the first row matching *ticker* wins. Returns
    ``{'closed': bool, 'end_date': datetime|None, 'uma': str|None,
    'yes_price_cents': int|None, 'best_bid'/'best_ask'/'last_trade':
    float|None}`` (liquidity fields, #1388), or ``None`` if both lookups succeeded but
    found no matching market. Raises ``RuntimeError`` if a lookup failed and
    nothing was found (a network error must not read as "unretrievable").
    """
    from datetime import datetime  # noqa: F401
    failed = False
    for suffix in ("&closed=true", ""):
        url = f"{POLYMARKET_GAMMA_API}/markets?condition_ids={ticker}{suffix}"
        try:
            r = fetch(url, timeout=HTTP_TIMEOUT_SECONDS)
            r.raise_for_status()
            result = r.json()
        except Exception as e:
            log.warning("[polymarket] fetch_market_state(%s...): %s", str(ticker)[:14], e)
            failed = True
            continue
        market = _select_matching_market(result, ticker) if result else None
        if market is None:
            continue
        return {
            "closed": bool(market.get("closed")),
            "end_date": _parse_gamma_dt(market.get("endDate")),
            "uma": market.get("umaResolutionStatus"),
            "yes_price_cents": _parse_outcome_yes_price(market),
            "best_bid": _opt_float(market.get("bestBid")),
            "best_ask": _opt_float(market.get("bestAsk")),
            "last_trade": _opt_float(market.get("lastTradePrice")),
        }
    if failed:
        raise RuntimeError(f"Gamma lookup failed for {ticker}")
    return None


def fetch_market_resolution(ticker: str) -> "bool | None":
    """Return the definitive resolution of a market, or None if not resolved.

    True  → YES won (final YES price >= RESOLVED_YES_MIN_CENTS)
    False → NO won  (final YES price <= RESOLVED_NO_MAX_CENTS)
    None  → market not found, still open/awaiting resolution, API failure,
            or ambiguous final price. Callers must leave the trade unsettled
            and retry on a later run — never substitute weather-derived truth
            for a 0x market that will eventually resolve on-chain.
    """
    price = fetch_market_final_price(ticker)
    return _classify_resolution(price, ticker)


#: Batch size for ``fetch_market_resolutions_batch``'s repeated
#: ``condition_ids`` query keys (issue #1227). The Gamma API's actual
#: per-request limit was not probed -- this starts conservative (the low
#: end of the 25-50 range the issue suggested) precisely because going too
#: high and getting silently truncated would look identical to "some of
#: these markets aren't resolved yet", the same failure mode this issue
#: exists to avoid. Raise it later only once a higher value has been
#: verified against live traffic, the same way the comma-vs-repeated-keys
#: behaviour was verified before this issue was scoped.
DEFAULT_RESOLUTION_BATCH_SIZE = 25


def _index_by_condition_id(result: "list[dict]") -> "dict[str, dict]":
    """Map lowercased ``conditionId`` -> market, for every entry in *result*
    that carries an identifiable condition ID.

    This is the batched-response counterpart of ``_select_matching_market``'s
    mismatch guard (issue #867): a market with no identifiable condition ID
    is dropped rather than guessed at, and -- because callers only ever look
    a specific requested id up in the returned map -- a market whose
    ``conditionId`` doesn't match anything that was asked for is simply
    never read, regardless of what position it came back in.
    """
    index: "dict[str, dict]" = {}
    for market in result:
        cid = market.get("conditionId") or market.get("condition_id")
        if cid is None:
            continue
        index[str(cid).lower()] = market
    return index


def _fetch_resolution_batch_once(tickers: "list[str]") -> "dict[str, bool | None] | None":
    """Resolve one batch (already <= DEFAULT_RESOLUTION_BATCH_SIZE) in a
    single Gamma API request. Returns ``None`` (not a dict) if the request
    itself failed/timed out, signalling the caller should fall back to the
    per-market path -- never a partial/best-effort dict for a failed
    request, so a network failure can't be confused with "no markets
    resolved".
    """
    # Repeated query keys, e.g. "condition_ids=A&condition_ids=B" -- NOT a
    # comma-joined list. Verified against the live API (issue #1221's
    # investigation, restated in #1227): condition_ids=A,B silently returns
    # an empty list, indistinguishable from "none of these markets exist".
    # Anyone re-deriving this from scratch should assume the comma form is
    # untested-safe; it is not.
    query = "&".join(f"condition_ids={cid}" for cid in tickers)
    url = f"{POLYMARKET_GAMMA_API}/markets?{query}&closed=true"
    try:
        r = fetch(url, timeout=HTTP_TIMEOUT_SECONDS)
        r.raise_for_status()
        result = r.json()
    except Exception as e:
        log.warning(
            "[polymarket] fetch_market_resolutions_batch: batch of %s failed (%s) "
            "-- falling back to per-market resolution for this batch", len(tickers), e,
        )
        return None

    if not isinstance(result, list):
        result = []

    by_condition_id = _index_by_condition_id(result)
    resolved: "dict[str, bool | None]" = {}
    for ticker in tickers:
        market = by_condition_id.get(str(ticker).lower())
        if market is None:
            # Requested id absent from the response -- unresolved, exactly
            # like the single-market path's empty response (issue #1221's
            # poisoning invariant: the caller must never cache this as a
            # resolved market).
            resolved[ticker] = None
            continue
        price = _parse_outcome_yes_price(market)
        resolved[ticker] = _classify_resolution(price, ticker)
    return resolved


def fetch_market_resolutions_batch(
    tickers: "list[str]", batch_size: int = DEFAULT_RESOLUTION_BATCH_SIZE,
) -> "dict[str, bool | None]":
    """Resolve many markets in as few Gamma API requests as possible.

    Splits *tickers* into chunks of at most *batch_size* and fetches each
    chunk with repeated ``condition_ids`` query keys (never a comma-joined
    list -- see ``_fetch_resolution_batch_once``). Duplicate tickers are
    de-duplicated (first occurrence order preserved) so a wallet that
    traded the same market many times only pays for it once.

    A ticker absent from its batch's response is mapped to ``None``
    (unresolved) -- callers (see ``PersistentResolutionCache.__setitem__``
    in ``copy_wallet_screening.py``) must not persist that ``None`` as a
    resolved market, same as the single-market path.

    A market present in the response but returned by
    ``_select_matching_market``'s batched counterpart as belonging to an
    id nobody asked for is never trusted (issue #867's guard, preserved
    via ``_index_by_condition_id``).

    If a chunk's request itself fails or times out, that chunk alone falls
    back to sequential single-market ``fetch_market_resolution`` calls --
    the run degrades to the pre-#1227 cost for that chunk instead of
    losing every market in it.
    """
    unique_tickers = list(dict.fromkeys(tickers))
    resolved: "dict[str, bool | None]" = {}

    for i in range(0, len(unique_tickers), batch_size):
        chunk = unique_tickers[i:i + batch_size]
        chunk_result = _fetch_resolution_batch_once(chunk)
        if chunk_result is None:
            for ticker in chunk:
                resolved[ticker] = fetch_market_resolution(ticker)
        else:
            resolved.update(chunk_result)

    return resolved


def get_orderbook(token_id: str) -> dict:
    """Fetch live CLOB order book for a single token (YES or NO side).

    Not cached — the orderbook changes tick by tick.
    Returns dict with 'bids' and 'asks' lists of {price: str, size: str}.
    """
    url = f"{POLYMARKET_CLOB_API}/book?token_id={token_id}"
    try:
        r = fetch(url, timeout=HTTP_TIMEOUT_SECONDS)
        return r.json()
    except Exception as e:
        raise RuntimeError(f"Polymarket CLOB request failed for token {token_id}: {e}") from e


def fetch_orderbooks_batch(
    token_ids: list,
    max_workers: int = 8,
) -> dict:
    """Fetch orderbooks for multiple tokens in parallel.

    Each token is fetched independently using a thread pool bounded by
    ``max_workers``. A failed fetch for any single token returns ``{}`` for
    that token so the poll can continue with the remaining results.

    Args:
        token_ids: List of CLOB token IDs to fetch.
        max_workers: Maximum concurrent HTTP requests (default 8).

    Returns:
        dict mapping token_id → orderbook dict. Missing/failed tokens map
        to an empty dict ``{}``.
    """
    if not token_ids:
        return {}

    # Deduplicate while preserving order so we make exactly one request per
    # unique token regardless of how many markets share a token.
    unique_ids = list(dict.fromkeys(token_ids))

    results: dict = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(get_orderbook, tid): tid for tid in unique_ids}
        for fut in as_completed(futures):
            tid = futures[fut]
            try:
                results[tid] = fut.result()
            except Exception as e:
                log.warning("[clob-batch] %s...: %s", tid[:14], e)
                results[tid] = {}
    return results


def fetch_books_batch(token_ids: list, timeout: float = CLOB_BOOKS_BATCH_TIMEOUT_SECONDS) -> dict:
    """Fetch order books for multiple tokens in ONE batched ``POST /books``
    request (issue #1579) -- unlike ``fetch_orderbooks_batch`` above (N
    individual GET ``/book`` requests via a thread pool), this hits the
    public CLOB's batch endpoint exactly once, bounding the per-poll cost
    to a single HTTP round trip no matter how many tokens need a book. No
    auth required (public market data), same as ``get_orderbook``.

    Request body: a JSON list of ``{"token_id": <id>}`` objects, one per
    (deduplicated) token. Response: a JSON list of book dicts, one per
    requested token -- each has ``'asks'``/``'bids'`` lists of
    ``{"price": str, "size": str}``, NOT guaranteed sorted on either side
    (callers must sort themselves: ascending for asks, descending for
    bids). A response item is matched back to its token_id via an
    ``asset_id``/``token_id`` field when present, falling back to request
    order (``zip`` with the deduplicated id list) otherwise.

    Never raises -- this must never fail or noticeably slow a poll. ANY
    failure (network error, timeout, non-2xx status, malformed/non-list
    response) logs a warning and returns ``{}`` for every requested token,
    so a caller can tell "could not fetch" (missing key) apart from a
    genuinely empty book (present key with empty 'asks'/'bids' lists).

    Args:
        token_ids: CLOB token IDs to fetch (deduplicated internally).
        timeout: short request timeout in seconds (default
            ``CLOB_BOOKS_BATCH_TIMEOUT_SECONDS`` -- deliberately much
            shorter than the single-token ``HTTP_TIMEOUT_SECONDS``).

    Returns:
        dict mapping token_id -> book dict. Entirely empty on any failure.
    """
    if not token_ids:
        return {}

    # Deduplicate while preserving order, same convention as
    # fetch_orderbooks_batch -- exactly one book requested per unique token
    # regardless of how many snapshots share it.
    unique_ids = list(dict.fromkeys(token_ids))

    try:
        resp = httpx.post(
            f"{POLYMARKET_CLOB_API}/books",
            json=[{"token_id": tid} for tid in unique_ids],
            timeout=timeout,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        log.warning("[books-batch] fetch failed for %d token(s): %s", len(unique_ids), e)
        return {}

    if not isinstance(data, list):
        log.warning("[books-batch] unexpected response shape (not a list): %s", type(data).__name__)
        return {}

    results: dict = {}
    for i, item in enumerate(data):
        if not isinstance(item, dict):
            continue
        tid = item.get("asset_id") or item.get("token_id")
        if not tid and i < len(unique_ids):
            tid = unique_ids[i]  # positional fallback -- response carries no id field
        if tid:
            results[tid] = item
    return results

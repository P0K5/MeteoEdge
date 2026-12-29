"""Shared HTTP client with per-domain rate limiting, retry, and response caching.

Design decisions:
- User-Agent is mandatory: both api.weather.gov and aviationweather.gov block
  requests without it.
- DomainRateLimiter enforces a minimum gap between successive requests to the
  same host, across all threads/coroutines (lock-protected).
- fetch() retries on 429 / 503 with exponential backoff, honoring Retry-After.
- get_client() returns one long-lived httpx.Client per thread (issue #1605):
  fetch() runs from both the main poll loop and the collector threads (TAF,
  JMA, MSS), so a fresh httpx.get() call used to build a brand new TLS
  context (loading the whole CA bundle) on every single request. That churn
  -- 87% of all allocations in a 30-min memray capture -- was the dominant
  source of the bot's RSS growth via glibc heap fragmentation, not an object
  leak. A client per thread (threading.local()) sidesteps any question of
  httpx.Client thread-safety under concurrent use; it is replaced (closed and
  recreated) if a request raises a transport-level error that may have left
  it unusable.
- NWS /points cache: the grid-cell URL for a lat/lon never changes, so we
  cache it for the lifetime of the process (no TTL needed).
- Forecast cache (30-min TTL): NWS hourly forecast and Open-Meteo change at
  most hourly — polling faster is pure noise and burns quota.
- Polymarket market list (5-min TTL): markets open/close infrequently within
  a single session.
- cached_fetch_json's `_json_cache` is bounded (issue #1607): entries expired
  longer than `CACHE_STALE_GRACE_MINUTES` are evicted on every write, and a
  hard cap `CACHE_MAX_ENTRIES` evicts the oldest-expiring entries first.
  Without this, cursor-paginated callers (Polymarket's `/markets/keyset`)
  that build a new URL on every page walk would retain every page they have
  ever fetched, forever.
"""

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------

USER_AGENT = (
    "MeteoEdge/1.0 "
    "(Polymarket weather-arbitrage research bot; "
    "contact: andre.freixo.santos@gmail.com)"
)

# ---------------------------------------------------------------------------
# Per-domain rate limiter
# ---------------------------------------------------------------------------

class DomainRateLimiter:
    """Enforce a minimum interval (seconds) between consecutive requests to
    the same domain.  Thread-safe via a per-domain lock slot."""

    def __init__(self, default_interval_s: float = 1.0):
        self._default = default_interval_s
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, domain: str, interval_s: float | None = None) -> None:
        gap = interval_s if interval_s is not None else self._default
        with self._lock:
            now = time.monotonic()
            last = self._last.get(domain, 0.0)
            remaining = gap - (now - last)
            if remaining > 0:
                time.sleep(remaining)
            self._last[domain] = time.monotonic()


# Singleton used by all callers in this process.
_limiter = DomainRateLimiter(default_interval_s=1.0)

# Per-domain overrides (seconds between requests).
_DOMAIN_INTERVALS: dict[str, float] = {
    "api.weather.gov": 1.2,           # conservative; NWS has undisclosed limit
    "aviationweather.gov": 0.5,
    "api.open-meteo.com": 0.5,
    "gamma-api.polymarket.com": 0.5,
    "data-api.polymarket.com": 0.5,
    "api.etherscan.io": 0.25,          # free tier: 5 req/s
}

# ---------------------------------------------------------------------------
# Per-thread long-lived httpx.Client (issue #1605)
# ---------------------------------------------------------------------------

_thread_local = threading.local()


def get_client() -> httpx.Client:
    """Return this thread's long-lived ``httpx.Client``, creating it on first
    use.

    One client per thread, never shared across threads -- this is called
    from both the main poll loop and the collector threads (TAF, JMA, MSS),
    so a per-thread client sidesteps any question of ``httpx.Client``
    thread-safety under concurrent use. Reusing the client (instead of a
    fresh ``httpx.Client``/TLS context per call) is the fix for issue #1605's
    allocation-churn-driven RSS growth. ``User-Agent`` and
    ``follow_redirects=True`` are set once here, matching the per-call
    defaults ``fetch()`` used before.
    """
    client = getattr(_thread_local, "client", None)
    if client is None:
        client = httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True)
        _thread_local.client = client
    return client


def _reset_client() -> None:
    """Close and drop this thread's client so the next ``get_client()`` call
    builds a fresh one.

    Called after a transport-level error that may have left the client's
    connection pool unusable -- never after an ordinary HTTP error status.
    """
    client = getattr(_thread_local, "client", None)
    if client is not None:
        try:
            client.close()
        except Exception:
            pass
        _thread_local.client = None


# ---------------------------------------------------------------------------
# Core fetch with retry
# ---------------------------------------------------------------------------

def fetch(url: str, timeout: float = 15.0, max_retries: int = 3) -> httpx.Response:
    """GET *url* with User-Agent, domain rate limiting, and exponential
    backoff on 429 / 503 / transient network errors.

    Raises the last exception if all retries are exhausted.
    """
    from urllib.parse import urlparse
    domain = urlparse(url).netloc
    interval = _DOMAIN_INTERVALS.get(domain, 1.0)

    backoff = 2.0
    last_exc: Exception | None = None

    for attempt in range(max_retries):
        _limiter.wait(domain, interval)
        try:
            r = get_client().get(url, timeout=timeout)

            if r.status_code in (429, 503):
                retry_after = float(r.headers.get("Retry-After", backoff))
                retry_after = min(retry_after, 60.0)  # cap at 60 s
                log.warning(
                    "[http] %s returned %s (attempt %s/%s), sleeping %ss",
                    domain, r.status_code, attempt + 1, max_retries, f"{retry_after:.0f}",
                )
                time.sleep(retry_after)
                backoff = min(backoff * 2, 60.0)
                continue

            r.raise_for_status()
            return r

        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (429, 503):
                time.sleep(backoff)
                backoff = min(backoff * 2, 60.0)
                last_exc = exc
            else:
                raise  # non-retriable 4xx / 5xx

        except (httpx.ConnectError, httpx.TimeoutException, httpx.RemoteProtocolError) as exc:
            log.warning(
                "[http] %s network error (%s) attempt %s/%s: %s",
                domain, type(exc).__name__, attempt + 1, max_retries, exc,
            )
            # The client's connection pool may be in a bad state after a
            # transport-level failure -- replace it so the next attempt (this
            # retry loop, or the next fetch() call on this thread) starts clean.
            _reset_client()
            time.sleep(backoff)
            backoff = min(backoff * 2, 60.0)
            last_exc = exc

    raise last_exc or RuntimeError(f"fetch failed after {max_retries} attempts: {url}")


# ---------------------------------------------------------------------------
# NWS /points cache  (no TTL — grid cell URLs are permanent)
# ---------------------------------------------------------------------------

_nws_points_cache: dict[tuple[float, float], str] = {}


def get_nws_forecast_url(lat: float, lon: float) -> str | None:
    """Return the NWS hourly-forecast URL for *lat/lon*, fetching once and
    caching permanently for the lifetime of the process.

    The /points endpoint maps coordinates to a static grid-cell URL that never
    changes, so re-fetching it every poll is pure waste.
    """
    key = (round(lat, 4), round(lon, 4))
    if key in _nws_points_cache:
        return _nws_points_cache[key]

    try:
        r = fetch(f"https://api.weather.gov/points/{lat},{lon}")
        url = r.json()["properties"]["forecastHourly"]
        _nws_points_cache[key] = url
        log.debug("[nws-points] cached forecast URL for (%s,%s)", lat, lon)
        return url
    except Exception as exc:
        # Cache None so we don't retry (and re-log) every poll — NWS only covers US coords
        _nws_points_cache[key] = None
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status == 404:
            log.info("[nws-points] (%s,%s) not covered by NWS (non-US station)", lat, lon)
        else:
            log.warning("[nws-points] (%s,%s) error: %s", lat, lon, exc)
        return None


# ---------------------------------------------------------------------------
# Generic JSON response cache with TTL
# ---------------------------------------------------------------------------

@dataclass
class _CacheEntry:
    value: Any
    expires: datetime


_json_cache: dict[str, _CacheEntry] = {}
_cache_lock = threading.Lock()

#: How long past its TTL an entry is kept around purely so a fetch error can
#: still serve it as a stale fallback (issue #1607, tightened 2026-12-29).
#: Cursor-paginated callers (e.g. Polymarket's `/markets/keyset`) build a new
#: URL on every page walk, so without this grace period `_json_cache` would
#: retain every page it has ever seen, forever -- the mechanism behind
#: #1607's ~45-55 MB bursty RSS growth per poll. 10 min is 2x the 5-min
#: market-list TTL: the original 60-min default let the cache plateau at
#: ~1-2 GB (one market page is ~3-5 MB parsed, and the cache kept ~13
#: refreshes' worth of them). NWS/Open-Meteo use stable URLs with 30-min
#: TTLs, so they refresh in place and are unaffected by the shorter grace.
CACHE_STALE_GRACE_MINUTES = 10

#: Hard cap on the number of entries `_json_cache` may hold (issue #1607,
#: tightened 2026-12-29). Enforced on every write by evicting the
#: oldest-expiring entries first, so a pathological burst of distinct URLs
#: (e.g. runaway cursor churn) cannot grow the cache without bound even
#: within the stale grace period. At TTL + grace = 15 min, the market pages
#: need at most ~3 walks x 28 pages ~= 84 entries, plus NWS/Open-Meteo's
#: stable-URL entries -- 150 leaves headroom while keeping the worst case to
#: a few hundred MB (the original 500 default allowed up to ~2 GB).
CACHE_MAX_ENTRIES = 150


def _evict_locked(now: datetime) -> None:
    """Evict cache entries past the stale grace period and enforce the hard
    entry cap. Caller must already hold ``_cache_lock``. Never raises --
    eviction must not be allowed to break a cache write.
    """
    try:
        stale_cutoff = now - timedelta(minutes=CACHE_STALE_GRACE_MINUTES)
        for stale_url in [u for u, e in _json_cache.items() if e.expires < stale_cutoff]:
            del _json_cache[stale_url]

        overflow = len(_json_cache) - CACHE_MAX_ENTRIES
        if overflow > 0:
            oldest_expiring = sorted(_json_cache.items(), key=lambda kv: kv[1].expires)
            for evict_url, _entry in oldest_expiring[:overflow]:
                _json_cache.pop(evict_url, None)
    except Exception:
        log.warning("[cache] eviction failed", exc_info=True)


def cached_fetch_json(url: str, ttl_minutes: float = 30) -> Any:
    """GET *url* and return parsed JSON, serving from an in-memory cache
    for *ttl_minutes* before re-fetching.

    Returns None on error (caller should treat as "data unavailable").
    """
    now = datetime.utcnow()
    with _cache_lock:
        entry = _json_cache.get(url)
        if entry and now < entry.expires:
            return entry.value  # cache hit

    try:
        r = fetch(url)
        data = r.json()
        expires = now + timedelta(minutes=ttl_minutes)
        with _cache_lock:
            _json_cache[url] = _CacheEntry(value=data, expires=expires)
            _evict_locked(now)
        return data
    except Exception as exc:
        log.warning("[cache] fetch error for %s: %s", url[:80], exc)
        # Return stale value if available rather than None
        with _cache_lock:
            entry = _json_cache.get(url)
            if entry:
                log.info("[cache] serving stale entry for %s", url[:80])
                return entry.value
        return None


def json_cache_size() -> int:
    """Return the current number of entries held in the JSON response cache
    (issue #1607) -- exposed so callers like `run.py`'s per-poll RSS log line
    don't need to reach into the private `_json_cache` dict."""
    with _cache_lock:
        return len(_json_cache)


def invalidate_cache(url: str) -> None:
    """Force a fresh fetch on the next call for *url*."""
    with _cache_lock:
        _json_cache.pop(url, None)

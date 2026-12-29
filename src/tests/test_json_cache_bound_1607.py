"""Tests for bounding `src/http_client.py::cached_fetch_json`'s `_json_cache`
(issue #1607).

Context: `_json_cache` is keyed by URL and never evicted. Cursor-paginated
callers (Polymarket's `/markets/keyset`, walked via `after_cursor`) build a
new URL on every page as the cursor changes between polls, so a whole parsed
page is retained forever for every distinct cursor ever seen -- the
mechanism behind #1607's bursty per-poll RSS growth.

Covers:
- Writing an entry evicts entries expired longer than the stale grace period,
  and keeps entries still inside it.
- An entry inside the grace period is still served on fetch error (the
  existing stale-serve behaviour).
- Exceeding the hard entry cap evicts the oldest-expiring entries first, and
  the size never exceeds the cap.
- Cursor-churn simulation: many refreshes with ever-changing cursor URLs,
  with time advanced past TTL + grace between each, keep the cache bounded.
- The per-poll `[run] RSS=` log line (#1605) also logs `json_cache_entries`.
"""
import logging
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from src import http_client
from src.http_client import (
    CACHE_MAX_ENTRIES,
    CACHE_STALE_GRACE_MINUTES,
    _CacheEntry,
    cached_fetch_json,
    json_cache_size,
)


@pytest.fixture(autouse=True)
def _clean_json_cache():
    """Each test starts and ends with an empty `_json_cache` so entries never
    leak between tests."""
    http_client._json_cache.clear()
    yield
    http_client._json_cache.clear()


def _fake_response(data):
    resp = MagicMock()
    resp.json.return_value = data
    return resp


class TestGraceEviction:
    def test_write_evicts_entries_past_the_grace_period(self):
        now = datetime.utcnow()
        http_client._json_cache["old"] = _CacheEntry(
            value="stale-too-long",
            expires=now - timedelta(minutes=CACHE_STALE_GRACE_MINUTES + 1),
        )
        http_client._json_cache["within-grace"] = _CacheEntry(
            value="stale-but-within-grace",
            expires=now - timedelta(minutes=CACHE_STALE_GRACE_MINUTES - 1),
        )

        with patch("src.http_client.fetch", return_value=_fake_response({"ok": True})):
            cached_fetch_json("https://example.test/new", ttl_minutes=5)

        assert "old" not in http_client._json_cache, (
            "entry expired longer than the grace period must be evicted on write"
        )
        assert "within-grace" in http_client._json_cache, (
            "entry still inside the grace period must be kept"
        )
        assert "https://example.test/new" in http_client._json_cache


class TestStaleServeStillWorksWithinGrace:
    def test_fetch_error_serves_stale_entry_inside_grace_period(self):
        now = datetime.utcnow()
        http_client._json_cache["https://example.test/a"] = _CacheEntry(
            value={"stale": "data"},
            expires=now - timedelta(minutes=5),  # expired, but well within grace
        )

        with patch("src.http_client.fetch", side_effect=RuntimeError("network down")):
            result = cached_fetch_json("https://example.test/a", ttl_minutes=5)

        assert result == {"stale": "data"}


class TestHardCapEviction:
    def test_overflow_evicts_oldest_expiring_first_and_never_exceeds_cap(self):
        cap = 5
        now = datetime.utcnow()
        with patch("src.http_client.CACHE_MAX_ENTRIES", cap):
            # Pre-fill up to the cap, each with an increasing `expires` so
            # ordering by "oldest-expiring" is unambiguous.
            for i in range(cap):
                http_client._json_cache[f"url-{i}"] = _CacheEntry(
                    value=i, expires=now + timedelta(minutes=i + 1),
                )
            assert json_cache_size() == cap

            # One more write should push it over the cap and evict the
            # oldest-expiring entry (url-0), not any arbitrary one.
            with patch("src.http_client.fetch", return_value=_fake_response({"ok": True})):
                cached_fetch_json("https://example.test/overflow", ttl_minutes=5)

            assert json_cache_size() <= cap
            assert "url-0" not in http_client._json_cache, (
                "the oldest-expiring entry must be evicted first on overflow"
            )
            assert "url-1" in http_client._json_cache
            assert "https://example.test/overflow" in http_client._json_cache

    def test_size_never_exceeds_cap_across_many_writes(self):
        cap = 5
        with patch("src.http_client.CACHE_MAX_ENTRIES", cap):
            for i in range(cap * 4):
                with patch(
                    "src.http_client.fetch", return_value=_fake_response({"i": i})
                ):
                    cached_fetch_json(f"https://example.test/many/{i}", ttl_minutes=30)
                assert json_cache_size() <= cap


class TestCursorChurnStaysBounded:
    def test_fifty_ever_changing_cursor_urls_keep_cache_bounded(self):
        """Simulates #1607's real-world trigger: a cursor-paginated caller
        (e.g. get_weather_markets()) hits a new URL on every refresh because
        the cursor changed, with time advanced past TTL + grace between each
        refresh -- the cache must not grow to 50x the page count."""

        class _FakeDatetime(datetime):
            _now = datetime(2026, 1, 1, 0, 0, 0)

            @classmethod
            def utcnow(cls):
                return cls._now

        advance = timedelta(minutes=CACHE_STALE_GRACE_MINUTES + 10)  # past ttl(5) + grace

        with patch("src.http_client.datetime", _FakeDatetime):
            for i in range(50):
                _FakeDatetime._now = _FakeDatetime._now + advance
                with patch(
                    "src.http_client.fetch",
                    return_value=_fake_response({"page": i}),
                ):
                    cached_fetch_json(
                        f"https://gamma-api.polymarket.com/markets/keyset?after_cursor={i}",
                        ttl_minutes=5,
                    )

        assert json_cache_size() <= 2, (
            "cache must stay bounded, not grow to one entry per cursor ever seen"
        )


class TestRssLogIncludesJsonCacheEntries:
    def test_rss_log_line_includes_json_cache_entries(self, caplog):
        http_client._json_cache["https://example.test/x"] = _CacheEntry(
            value={"x": 1}, expires=datetime.utcnow() + timedelta(minutes=5),
        )

        proc_status = "VmRSS:\t   81920 kB\n"

        def _fake_open(*args, **kwargs):
            mock_file = MagicMock()
            mock_file.__enter__.return_value = iter(proc_status.splitlines(keepends=True))
            mock_file.__exit__.return_value = False
            return mock_file

        from src.scripts.run import _log_rss_and_uptime

        with patch("builtins.open", _fake_open):
            with caplog.at_level(logging.INFO, logger="src.scripts.run"):
                _log_rss_and_uptime()

        rss_lines = [r for r in caplog.records if "RSS=" in r.getMessage()]
        assert len(rss_lines) == 1
        msg = rss_lines[0].getMessage()
        assert "json_cache_entries=1" in msg

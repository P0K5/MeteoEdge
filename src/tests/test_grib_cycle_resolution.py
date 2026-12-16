"""Regression tests for GRIB cycle resolution with herbie 2025.12.0 H.grib=None fix.

Root cause: H.idx returns None (not raises) for an unpublished cycle, so the old
try/except pattern around H.idx accepted grib=None cycles.  The fix checks
H.grib is not None explicitly so that unpublished cycles are correctly skipped.

These tests inject a fake herbie module so they run offline without herbie installed.
"""

import sys
import types
from unittest.mock import MagicMock
import pytest


def _make_herbie_module(herbie_cls):
    mod = types.ModuleType("herbie")
    mod.Herbie = herbie_cls
    return mod


def _published():
    h = MagicMock()
    h.grib = MagicMock()  # not None — published
    return h


def _unpublished():
    h = MagicMock()
    h.grib = None  # None — not yet published
    return h


class TestGribNoneStepBack:
    """H.grib=None must cause the resolver to step back, not return the unpublished cycle."""

    def test_grib_cache_steps_back_on_grib_none(self):
        from src.data.grib_cache import _resolve_latest_cycle

        call_count = 0

        def fake_herbie(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return _unpublished() if call_count == 1 else _published()

        sys.modules["herbie"] = _make_herbie_module(fake_herbie)
        try:
            result = _resolve_latest_cycle("hrrr")
        finally:
            sys.modules.pop("herbie", None)

        assert result is not None, "Should return fallback cycle when newest grib=None"
        assert result.tzinfo is None
        assert call_count >= 2, "Should have stepped back at least once"

    def test_grib_cache_never_returns_grib_none_cycle(self):
        """Resolver must not return a cycle for which grib=None."""
        from src.data.grib_cache import _resolve_latest_cycle

        returned_dts = []
        call_count = 0

        def fake_herbie(dt, **kwargs):
            nonlocal call_count
            call_count += 1
            returned_dts.append(dt)
            return _unpublished() if call_count == 1 else _published()

        sys.modules["herbie"] = _make_herbie_module(fake_herbie)
        try:
            result = _resolve_latest_cycle("hrrr")
        finally:
            sys.modules.pop("herbie", None)

        # The cycle returned must be the second candidate (step-back), not the first
        assert result is not None
        assert len(returned_dts) >= 2
        # result should be 1 hour earlier than the first candidate
        from datetime import timedelta
        assert result == returned_dts[0] - timedelta(hours=1)

    def test_nbm_steps_back_on_grib_none(self):
        from src.data.nbm import _resolve_nbm_cycle

        call_count = 0

        def fake_herbie(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return _unpublished() if call_count == 1 else _published()

        sys.modules["herbie"] = _make_herbie_module(fake_herbie)
        try:
            result = _resolve_nbm_cycle(fxx=0)
        finally:
            sys.modules.pop("herbie", None)

        assert result is not None
        assert result.tzinfo is None
        assert call_count >= 2

    def test_ecmwf_steps_back_on_grib_none(self):
        from src.data.ecmwf_open import _resolve_ecmwf_cycle

        call_count = 0

        def fake_herbie(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return _unpublished() if call_count == 1 else _published()

        sys.modules["herbie"] = _make_herbie_module(fake_herbie)
        try:
            result = _resolve_ecmwf_cycle(fxx=1)
        finally:
            sys.modules.pop("herbie", None)

        assert result is not None
        assert result.tzinfo is None
        assert call_count >= 2

    def test_icon_steps_back_on_grib_none(self):
        # _resolve_icon_cycle now uses httpx.head (not herbie); first HEAD
        # returns 404 (not published), second returns 200 (published).
        import sys
        import types
        from src.data.icon import _resolve_icon_cycle

        call_count = 0

        def fake_head(url, **kwargs):
            nonlocal call_count
            call_count += 1
            resp = MagicMock()
            resp.status_code = 404 if call_count == 1 else 200
            return resp

        fake_httpx = types.ModuleType("httpx")
        fake_httpx.head = fake_head
        sys.modules["httpx"] = fake_httpx
        try:
            result = _resolve_icon_cycle()
        finally:
            sys.modules.pop("httpx", None)

        assert result is not None
        assert result.tzinfo is not None  # _resolve_icon_cycle returns tz-aware UTC
        assert call_count >= 2

    def test_returns_none_when_all_grib_none(self):
        """When every candidate returns grib=None, resolver returns None (no crash)."""
        from src.data.grib_cache import _resolve_latest_cycle

        sys.modules["herbie"] = _make_herbie_module(lambda *a, **kw: _unpublished())
        try:
            result = _resolve_latest_cycle("hrrr")
        finally:
            sys.modules.pop("herbie", None)

        assert result is None


class TestGefsLookback:
    """GEFS resolver must use 24h look-back (not 6h) to find published cycles."""

    def test_gefs_lookback_exceeds_6h(self):
        """GEFS resolver must keep trying beyond one 6h step to find a published cycle.

        Since #1587, GEFS is probed in 6-hour steps (its real cycle cadence),
        so the full 24h window is exactly 5 candidates (0, -6, -12, -18,
        -24h) rather than the 25 hourly candidates probed before the fix.
        """
        from src.data.grib_cache import _resolve_latest_cycle

        # Only the 5th candidate (24h back, the edge of the window) is published.
        call_count = 0

        def fake_herbie(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return _published() if call_count >= 5 else _unpublished()

        sys.modules["herbie"] = _make_herbie_module(fake_herbie)
        try:
            result = _resolve_latest_cycle("gefs")
        finally:
            sys.modules.pop("herbie", None)

        assert result is not None, "GEFS resolver should find a cycle within the full 24h window"
        assert call_count == 5, f"expected exactly 5 six-hourly probes across the 24h window, got {call_count}"


class TestCycleStepAlignment:
    """Issue #1587: GEFS must probe its own 6h cadence, never hour-by-hour."""

    def test_gefs_steps_back_six_hours_not_one(self):
        """At e.g. 12:40 UTC with 12Z unpublished, GEFS must probe 12Z then 06Z

        only -- never 11/10/09Z. The fake Herbie below publishes only the
        second candidate, so a correct resolver makes exactly two calls, 6h
        apart, both on a real GEFS cycle hour (00/06/12/18).
        """
        from datetime import timedelta
        from src.data.grib_cache import _resolve_latest_cycle

        candidates = []

        def fake_herbie(dt, **kwargs):
            candidates.append(dt)
            return _published() if len(candidates) >= 2 else _unpublished()

        sys.modules["herbie"] = _make_herbie_module(fake_herbie)
        try:
            result = _resolve_latest_cycle("gefs", fxx=6)
        finally:
            sys.modules.pop("herbie", None)

        assert result is not None
        assert len(candidates) == 2, (
            f"expected exactly 2 probes (current cycle hour, then -6h); got {candidates}"
        )
        assert candidates[0] - candidates[1] == timedelta(hours=6), (
            f"GEFS must step back 6h at a time, not hourly; got {candidates}"
        )
        for c in candidates:
            assert c.hour % 6 == 0, f"probed a non-cycle hour: {c.hour}Z"

    def test_hrrr_still_steps_one_hour_at_a_time(self):
        """HRRR (and any other hourly model) must be unaffected by the GEFS fix."""
        from datetime import timedelta
        from src.data.grib_cache import _resolve_latest_cycle

        candidates = []

        def fake_herbie(dt, **kwargs):
            candidates.append(dt)
            return _published() if len(candidates) >= 2 else _unpublished()

        sys.modules["herbie"] = _make_herbie_module(fake_herbie)
        try:
            result = _resolve_latest_cycle("hrrr")
        finally:
            sys.modules.pop("herbie", None)

        assert result is not None
        assert len(candidates) == 2
        assert candidates[0] - candidates[1] == timedelta(hours=1), (
            f"HRRR must still step back 1h at a time; got {candidates}"
        )


class TestCycleResolutionCaching:
    """Issue #1587: one (model, fxx) pair must resolve at most once per process."""

    def test_second_call_with_same_model_and_fxx_is_a_cache_hit(self):
        from src.data.grib_cache import _resolve_latest_cycle

        call_count = 0

        def fake_herbie(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return _published()

        sys.modules["herbie"] = _make_herbie_module(fake_herbie)
        try:
            first = _resolve_latest_cycle("hrrr", fxx=3)
            second = _resolve_latest_cycle("hrrr", fxx=3)
        finally:
            sys.modules.pop("herbie", None)

        assert first == second
        assert call_count == 1, (
            f"second call with the same (model, fxx) should hit the cache; "
            f"Herbie was constructed {call_count} times"
        )

    def test_different_fxx_does_not_share_the_cache(self):
        from src.data.grib_cache import _resolve_latest_cycle

        call_count = 0

        def fake_herbie(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return _published()

        sys.modules["herbie"] = _make_herbie_module(fake_herbie)
        try:
            _resolve_latest_cycle("hrrr", fxx=1)
            _resolve_latest_cycle("hrrr", fxx=2)
        finally:
            sys.modules.pop("herbie", None)

        assert call_count == 2, "different fxx values must not share a cache entry"

    def test_failed_resolution_is_not_cached_and_retries(self):
        """A failure (every probe unpublished) must never be cached.

        Caching None would disable a model for every remaining station in a
        run after one transient outage (e.g. a host DNS failure), where
        today each station retries independently. A later call for the same
        (model, fxx) must probe again and can succeed once the backend
        recovers.
        """
        from src.data.grib_cache import _resolve_latest_cycle

        call_count = 0
        should_fail = True

        def fake_herbie(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return _unpublished() if should_fail else _published()

        sys.modules["herbie"] = _make_herbie_module(fake_herbie)
        try:
            first = _resolve_latest_cycle("hrrr", fxx=9)
            calls_after_first = call_count
            should_fail = False
            second = _resolve_latest_cycle("hrrr", fxx=9)
        finally:
            sys.modules.pop("herbie", None)

        assert first is None, "first call should fail (every probe unpublished)"
        assert second is not None, "second call must retry, not reuse a cached failure"
        assert call_count > calls_after_first, (
            "Herbie must be constructed again on the second call; a failed "
            "resolution must never be cached"
        )


class TestHerbiePriorityExcludesAzure:
    """Issue #1587: every Herbie(...) built by _resolve_latest_cycle must exclude azure."""

    def test_priority_constant_is_forwarded_without_azure(self):
        from src.data.grib_cache import _resolve_latest_cycle, HERBIE_SOURCE_PRIORITY

        MockHerbie = MagicMock()
        instance = MagicMock()
        instance.grib = "s3://fake/path.grib2"
        MockHerbie.return_value = instance

        fake_module = types.ModuleType("herbie")
        fake_module.Herbie = MockHerbie
        sys.modules["herbie"] = fake_module
        try:
            _resolve_latest_cycle("hrrr")
        finally:
            sys.modules.pop("herbie", None)

        assert MockHerbie.call_args_list, "Herbie was never constructed"
        for c in MockHerbie.call_args_list:
            assert c.kwargs.get("priority") == HERBIE_SOURCE_PRIORITY
            assert "azure" not in (c.kwargs.get("priority") or []), (
                "azure must never appear in the Herbie priority list (403s since 2026-12-15)"
            )

    def test_nbm_resolve_cycle_also_excludes_azure(self):
        """nbm.py builds Herbie directly (not through grib_cache) and must reuse the
        same priority constant (same 403s apply there too)."""
        from src.data.grib_cache import HERBIE_SOURCE_PRIORITY
        from src.data.nbm import _resolve_nbm_cycle

        MockHerbie = MagicMock()
        instance = MagicMock()
        instance.grib = "s3://fake/path.grib2"
        MockHerbie.return_value = instance

        fake_module = types.ModuleType("herbie")
        fake_module.Herbie = MockHerbie
        sys.modules["herbie"] = fake_module
        try:
            _resolve_nbm_cycle(fxx=0)
        finally:
            sys.modules.pop("herbie", None)

        assert MockHerbie.call_args_list, "Herbie was never constructed"
        for c in MockHerbie.call_args_list:
            assert c.kwargs.get("priority") == HERBIE_SOURCE_PRIORITY
            assert "azure" not in (c.kwargs.get("priority") or [])


class TestFetchHrrrFieldCycleReuse:
    """fetch_hrrr_field must accept a pre-resolved cycle_dt to avoid re-resolution."""

    def test_accepts_pre_resolved_cycle_dt(self, tmp_path):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from src.data.grib_cache import fetch_hrrr_field

        cycle = datetime(2024, 6, 15, 18, 0, 0)
        fake_path = tmp_path / "fake.grib2"
        fake_path.write_bytes(b"fake")

        with (
            patch("src.data.grib_cache._get_cache_dir", return_value=tmp_path),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._evict_expired"),
            patch("src.data.grib_cache._resolve_latest_cycle") as mock_resolve,
            patch("src.data.grib_cache._fetch_grib_slice", return_value=fake_path),
            patch("src.data.grib_cache._read_grib_nearest", return_value=295.0),
        ):
            result = fetch_hrrr_field("TMP_2m", 39.73, -104.99, fxx=1, cycle_dt=cycle)

        mock_resolve.assert_not_called()
        assert result == 295.0

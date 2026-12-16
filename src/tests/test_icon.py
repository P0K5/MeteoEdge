"""Unit tests for src/data/icon.py.

All network calls and GRIB I/O are mocked; the suite runs fully offline without
herbie, cfgrib or eccodes installed.

Patch targets
-------------
icon.py imports grib_cache at call time via ``from src.data import grib_cache``.
We therefore patch at ``src.data.grib_cache.<name>`` so the mock is seen by
the module under test. ``_resolve_icon_cycle``, ``_resolve_icon_grid_index``,
``_fetch_icon_grib`` and ``_read_icon_value_array`` are patched on the icon
module itself since they live there.

#1588 note: the v1 opendata layout serves T_2M on ICON's native unstructured
grid, so icon.py no longer calls grib_cache._read_grib_nearest — it resolves
a nearest-cell index once via CLAT/CLON (_resolve_icon_grid_index) and reads
values directly via ecCodes (_read_icon_value_array).
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from src.data.icon import (
    _dwd_run_segment,
    _dwd_step_segment,
    _dwd_url,
    _fetch_icon_grib,
    _grid_distance_sq,
    _is_eu_domain,
    _kelvin_to_fahrenheit,
    _resolve_icon_cycle,
    _resolve_icon_grid_index,
    fetch_icon_hourly,
    warm_icon_cache,
)
from src.data.hrrr import HourlyTemp

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CYCLE_DT = datetime(2024, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

# Milan Malpensa — well within ICON-EU domain
MILAN_LAT = 45.63
MILAN_LON = 8.72
MILAN_STATION = "LIMC"

# Denver, CO — outside EU domain
DENVER_LAT = 39.73
DENVER_LON = -104.99

# Tokyo — outside EU domain
TOKYO_LAT = 35.68
TOKYO_LON = 139.69

# Helsinki — inside EU domain
HELSINKI_LAT = 60.32
HELSINKI_LON = 24.96
HELSINKI_STATION = "EFHK"


# ---------------------------------------------------------------------------
# _kelvin_to_fahrenheit
# ---------------------------------------------------------------------------

class TestKelvinToFahrenheit:
    def test_freezing(self):
        assert abs(_kelvin_to_fahrenheit(273.15) - 32.0) < 1e-6

    def test_boiling(self):
        assert abs(_kelvin_to_fahrenheit(373.15) - 212.0) < 1e-6

    def test_sane_european_summer(self):
        # 293.15 K = 20 °C = 68 °F
        result = _kelvin_to_fahrenheit(293.15)
        assert abs(result - 68.0) < 1e-6


# ---------------------------------------------------------------------------
# _is_eu_domain
# ---------------------------------------------------------------------------

class TestIsEuDomain:
    def test_milan_is_eu(self):
        assert _is_eu_domain(MILAN_LAT, MILAN_LON) is True

    def test_helsinki_is_eu(self):
        assert _is_eu_domain(HELSINKI_LAT, HELSINKI_LON) is True

    def test_london_is_eu(self):
        # EGLC: 51.50, -0.05
        assert _is_eu_domain(51.50, -0.05) is True

    def test_denver_not_eu(self):
        assert _is_eu_domain(DENVER_LAT, DENVER_LON) is False

    def test_tokyo_not_eu(self):
        assert _is_eu_domain(TOKYO_LAT, TOKYO_LON) is False

    def test_lat_below_eu(self):
        # Below 29 N
        assert _is_eu_domain(28.0, 10.0) is False

    def test_lat_above_eu(self):
        # Above 72 N
        assert _is_eu_domain(73.0, 10.0) is False

    def test_lon_too_far_west(self):
        # West of -25
        assert _is_eu_domain(50.0, -30.0) is False

    def test_lon_too_far_east(self):
        # East of 45
        assert _is_eu_domain(50.0, 50.0) is False

    def test_boundary_lat_min(self):
        assert _is_eu_domain(29.0, 10.0) is True

    def test_boundary_lat_max(self):
        assert _is_eu_domain(72.0, 10.0) is True

    def test_boundary_lon_min(self):
        assert _is_eu_domain(50.0, -25.0) is True

    def test_boundary_lon_max(self):
        assert _is_eu_domain(50.0, 45.0) is True


# ---------------------------------------------------------------------------
# DWD v1 URL builder (#1588)
# ---------------------------------------------------------------------------

class TestDwdUrlBuilderV1Layout:
    """The old layout (icon-eu/grib/{HH}/...) 404s since 2026-12-15; the new
    v1 layout URL-encodes the run colon and uses PT<fxx>H00M steps."""

    def test_run_segment_encodes_colon(self):
        dt = datetime(2026, 12, 16, 9, 0, 0)
        assert _dwd_run_segment(dt) == "2026-12-16T09%3A00"

    def test_run_segment_pads_single_digit_hour(self):
        dt = datetime(2026, 12, 16, 3, 0, 0)
        assert _dwd_run_segment(dt) == "2026-12-16T03%3A00"

    def test_step_segment_format(self):
        assert _dwd_step_segment(1) == "PT001H00M"
        assert _dwd_step_segment(24) == "PT024H00M"
        assert _dwd_step_segment(0) == "PT000H00M"

    def test_full_url_matches_verified_v1_layout(self):
        dt = datetime(2026, 12, 16, 9, 0, 0)
        url = _dwd_url(dt, fxx=1)
        assert url == (
            "https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p/T_2M/r/"
            "2026-12-16T09%3A00/s/PT001H00M.grib2"
        )

    def test_url_uses_requested_var(self):
        dt = datetime(2026, 12, 16, 9, 0, 0)
        url = _dwd_url(dt, fxx=0, var="CLAT")
        assert url == (
            "https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p/CLAT/r/"
            "2026-12-16T09%3A00/s/PT000H00M.grib2"
        )

    def test_old_layout_no_longer_produced(self):
        dt = datetime(2026, 12, 16, 9, 0, 0)
        url = _dwd_url(dt, fxx=1)
        assert "icon-eu/grib" not in url
        assert ".bz2" not in url


# ---------------------------------------------------------------------------
# _fetch_icon_grib — no bz2 decompression in the v1 layout (#1588)
# ---------------------------------------------------------------------------

class TestFetchIconGribNoBz2:
    def test_plain_grib2_payload_written_without_decompression(self, tmp_path):
        # A real GRIB2 file starts with the "GRIB" magic bytes; the v1 layout
        # serves these uncompressed, unlike the old bz2-wrapped tree.
        raw_grib_bytes = b"GRIB" + b"\x00" * 60

        mock_resp = MagicMock()
        mock_resp.content = raw_grib_bytes
        mock_resp.raise_for_status = MagicMock()

        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.__exit__.return_value = False
        mock_client.get.return_value = mock_resp

        with (
            patch("src.data.grib_cache._cache_key", return_value="icon_T_2M_test"),
            patch("src.data.grib_cache._cache_path", return_value=tmp_path / "icon_T_2M_test.grib2"),
            patch("src.data.grib_cache._is_cache_valid", return_value=False),
            patch("httpx.Client", return_value=mock_client),
        ):
            path = _fetch_icon_grib(CYCLE_DT, 1, tmp_path, 6.0)

        assert path is not None
        assert path.read_bytes() == raw_grib_bytes  # unchanged — no bz2.decompress

    def test_http_failure_returns_none_and_removes_partial_cache(self, tmp_path):
        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.__exit__.return_value = False
        mock_client.get.side_effect = RuntimeError("connection refused")

        cache_path = tmp_path / "icon_T_2M_test.grib2"

        with (
            patch("src.data.grib_cache._cache_key", return_value="icon_T_2M_test"),
            patch("src.data.grib_cache._cache_path", return_value=cache_path),
            patch("src.data.grib_cache._is_cache_valid", return_value=False),
            patch("httpx.Client", return_value=mock_client),
        ):
            path = _fetch_icon_grib(CYCLE_DT, 1, tmp_path, 6.0)

        assert path is None


# ---------------------------------------------------------------------------
# _resolve_icon_cycle — 3-hourly cadence, step-back fallback (#1588)
# ---------------------------------------------------------------------------

class TestResolveIconCycleV1Cadence:
    def test_returns_latest_cycle_when_published(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200

        with patch("httpx.head", return_value=mock_resp):
            result = _resolve_icon_cycle()

        assert result is not None
        assert result.tzinfo is not None

    def test_steps_back_three_hours_when_newest_404s(self):
        call_count = 0

        def fake_head(url, **kwargs):
            nonlocal call_count
            call_count += 1
            resp = MagicMock()
            resp.status_code = 404 if call_count == 1 else 200
            return resp

        with patch("httpx.head", side_effect=fake_head):
            result = _resolve_icon_cycle()

        assert result is not None
        assert call_count >= 2

    def test_returns_none_when_all_cycles_404(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 404

        with patch("httpx.head", return_value=mock_resp):
            result = _resolve_icon_cycle()

        assert result is None

    def test_returns_none_when_all_requests_raise(self):
        with patch("httpx.head", side_effect=RuntimeError("timeout")):
            result = _resolve_icon_cycle()

        assert result is None


# ---------------------------------------------------------------------------
# _resolve_icon_grid_index — unstructured-grid nearest-cell lookup (#1588)
# ---------------------------------------------------------------------------

class TestResolveIconGridIndex:
    def test_picks_nearest_cell(self, tmp_path):
        import numpy as np

        clat = np.array([50.0, 51.0, 52.0])
        clon = np.array([0.0, 0.0, 0.0])
        fake_clat_path = tmp_path / "clat.grib2"
        fake_clon_path = tmp_path / "clon.grib2"

        def fake_fetch(cycle_dt, fxx, cache_dir, ttl_hours, var="T_2M"):
            return fake_clat_path if var == "CLAT" else fake_clon_path

        def fake_read(path):
            return clat if path == fake_clat_path else clon

        with (
            patch("src.data.icon._fetch_icon_grib", side_effect=fake_fetch),
            patch("src.data.icon._read_icon_value_array", side_effect=fake_read),
        ):
            idx = _resolve_icon_grid_index(CYCLE_DT, 51.2, 0.0, tmp_path, 6.0)

        assert idx == 1  # 51.0 is nearest to target 51.2

    def test_returns_none_when_clat_fetch_fails(self, tmp_path):
        with (
            patch("src.data.icon._fetch_icon_grib", return_value=None),
        ):
            idx = _resolve_icon_grid_index(CYCLE_DT, 51.2, 0.0, tmp_path, 6.0)

        assert idx is None

    def test_returns_none_on_mismatched_array_lengths(self, tmp_path):
        import numpy as np

        def fake_fetch(cycle_dt, fxx, cache_dir, ttl_hours, var="T_2M"):
            return tmp_path / f"{var}.grib2"

        def fake_read(path):
            return np.array([1.0, 2.0]) if "CLAT" in str(path) else np.array([1.0])

        with (
            patch("src.data.icon._fetch_icon_grib", side_effect=fake_fetch),
            patch("src.data.icon._read_icon_value_array", side_effect=fake_read),
        ):
            idx = _resolve_icon_grid_index(CYCLE_DT, 51.2, 0.0, tmp_path, 6.0)

        assert idx is None

    def test_masks_nan_clat_clon_cells(self, tmp_path):
        """A NaN CLAT/CLON entry must never win argmin just by being first."""
        import numpy as np

        # idx 0 is NaN but would otherwise be nearest by raw degree offset;
        # idx 1 is the real nearest finite cell; idx 2 is finite but farther.
        clat = np.array([51.2, 51.0, 49.0])
        clon = np.array([float("nan"), 0.0, 0.0])
        fake_clat_path = tmp_path / "clat.grib2"
        fake_clon_path = tmp_path / "clon.grib2"

        def fake_fetch(cycle_dt, fxx, cache_dir, ttl_hours, var="T_2M"):
            return fake_clat_path if var == "CLAT" else fake_clon_path

        def fake_read(path):
            return clat if path == fake_clat_path else clon

        with (
            patch("src.data.icon._fetch_icon_grib", side_effect=fake_fetch),
            patch("src.data.icon._read_icon_value_array", side_effect=fake_read),
        ):
            idx = _resolve_icon_grid_index(CYCLE_DT, 51.2, 0.0, tmp_path, 6.0)

        assert idx == 1

    def test_masks_nan_in_clon_only(self, tmp_path):
        """A NaN in CLON alone (CLAT finite) must also be masked out."""
        import numpy as np

        clat = np.array([51.2, 51.0])
        clon = np.array([0.0, float("nan")])
        fake_clat_path = tmp_path / "clat.grib2"
        fake_clon_path = tmp_path / "clon.grib2"

        def fake_fetch(cycle_dt, fxx, cache_dir, ttl_hours, var="T_2M"):
            return fake_clat_path if var == "CLAT" else fake_clon_path

        def fake_read(path):
            return clat if path == fake_clat_path else clon

        with (
            patch("src.data.icon._fetch_icon_grib", side_effect=fake_fetch),
            patch("src.data.icon._read_icon_value_array", side_effect=fake_read),
        ):
            idx = _resolve_icon_grid_index(CYCLE_DT, 51.2, 0.0, tmp_path, 6.0)

        assert idx == 0

    def test_returns_none_when_all_coords_non_finite(self, tmp_path):
        import numpy as np

        clat = np.array([float("nan"), float("inf")])
        clon = np.array([0.0, 0.0])
        fake_clat_path = tmp_path / "clat.grib2"
        fake_clon_path = tmp_path / "clon.grib2"

        def fake_fetch(cycle_dt, fxx, cache_dir, ttl_hours, var="T_2M"):
            return fake_clat_path if var == "CLAT" else fake_clon_path

        def fake_read(path):
            return clat if path == fake_clat_path else clon

        with (
            patch("src.data.icon._fetch_icon_grib", side_effect=fake_fetch),
            patch("src.data.icon._read_icon_value_array", side_effect=fake_read),
        ):
            idx = _resolve_icon_grid_index(CYCLE_DT, 51.2, 0.0, tmp_path, 6.0)

        assert idx is None


# ---------------------------------------------------------------------------
# _grid_distance_sq — cos(lat) longitude scaling (#1588 review blocker)
# ---------------------------------------------------------------------------

class TestGridDistanceCosLatScaling:
    """A naive unscaled squared-distance and the cos(lat)-scaled fix must be
    able to disagree on which cell is nearest — proving the scaling matters,
    not just that *some* distance function exists."""

    # Target at lat=60 (cos(60°) == 0.5 exactly, convenient for hand checking).
    TARGET_LAT = 60.0
    TARGET_LON = 0.0
    CLAT = [60.0, 60.3]   # idx 0: pure-longitude neighbour; idx 1: pure-latitude neighbour
    CLON = [0.5, 0.0]

    def _naive_unscaled_dist_sq(self, clat, clon, lat, lon):
        return [(la - lat) ** 2 + (lo - lon) ** 2 for la, lo in zip(clat, clon)]

    def test_naive_and_scaled_distance_disagree_on_nearest_cell(self):
        import numpy as np

        clat = np.array(self.CLAT)
        clon = np.array(self.CLON)

        naive = self._naive_unscaled_dist_sq(clat, clon, self.TARGET_LAT, self.TARGET_LON)
        naive_idx = int(np.argmin(naive))

        scaled = _grid_distance_sq(clat, clon, self.TARGET_LAT, self.TARGET_LON)
        scaled_idx = int(np.argmin(scaled))

        # This is the whole point of the fix: the two methods must disagree
        # for this configuration, or the test doesn't exercise the bug.
        assert naive_idx != scaled_idx
        assert naive_idx == 1    # the bug: naive squared-distance picks the latitude neighbour
        assert scaled_idx == 0   # the fix: cos(lat)-scaled distance correctly picks the longitude neighbour

    def test_resolve_icon_grid_index_uses_scaled_distance(self, tmp_path):
        """End-to-end: _resolve_icon_grid_index must pick the cos(lat)-correct
        cell, not the one a naive unscaled distance would pick."""
        import numpy as np

        clat = np.array(self.CLAT)
        clon = np.array(self.CLON)
        fake_clat_path = tmp_path / "clat.grib2"
        fake_clon_path = tmp_path / "clon.grib2"

        def fake_fetch(cycle_dt, fxx, cache_dir, ttl_hours, var="T_2M"):
            return fake_clat_path if var == "CLAT" else fake_clon_path

        def fake_read(path):
            return clat if path == fake_clat_path else clon

        with (
            patch("src.data.icon._fetch_icon_grib", side_effect=fake_fetch),
            patch("src.data.icon._read_icon_value_array", side_effect=fake_read),
        ):
            idx = _resolve_icon_grid_index(CYCLE_DT, self.TARGET_LAT, self.TARGET_LON, tmp_path, 6.0)

        assert idx == 0

    def test_equator_scaling_is_a_no_op(self):
        """cos(0) == 1, so at the equator scaled and unscaled distance agree."""
        import numpy as np

        clat = np.array([0.0, 0.5])
        clon = np.array([0.4, 0.0])

        naive = self._naive_unscaled_dist_sq(clat, clon, 0.0, 0.0)
        scaled = _grid_distance_sq(clat, clon, 0.0, 0.0)

        np.testing.assert_allclose(naive, scaled)


# ---------------------------------------------------------------------------
# warm_icon_cache — parallel prefetch (#1588 review round 3)
# ---------------------------------------------------------------------------

class TestWarmIconCache:
    """A cold fetch_icon_hourly measured ~167s sequentially (24 T_2M
    downloads at ~6.7s each, plus CLAT/CLON) -- comfortably past
    capture_forecasts.CAPTURE_FETCH_TIMEOUT_SECONDS (90s). warm_icon_cache
    fetches the same 26 files in parallel, once per run, before any
    station's per-fetch timeout starts ticking."""

    def test_fetches_each_var_fxx_exactly_once(self):
        """26 jobs total: CLAT + CLON (both at the grid step) + one T_2M
        slice per forecast hour 1..24. No duplicates, nothing missing."""
        calls: list[tuple[int, str]] = []
        lock = threading.Lock()

        def fake_fetch(cycle_dt, fxx, cache_dir, ttl_hours, var="T_2M"):
            with lock:
                calls.append((fxx, var))
            return Path(f"/fake/{var}_{fxx:03d}.grib2")

        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._fetch_icon_grib", side_effect=fake_fetch),
        ):
            fetched = warm_icon_cache()

        assert fetched == 26
        assert len(calls) == 26
        assert len(set(calls)) == 26  # no duplicate (fxx, var) pairs
        assert set(calls) == {(0, "CLAT"), (0, "CLON")} | {(fxx, "T_2M") for fxx in range(1, 25)}

    def test_returns_zero_when_no_cycle_available(self):
        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=None),
            patch("src.data.icon._fetch_icon_grib") as mock_fetch,
        ):
            fetched = warm_icon_cache()

        assert fetched == 0
        mock_fetch.assert_not_called()

    def test_per_file_failure_does_not_raise_and_is_not_counted(self):
        """A mix of successes and failures: only successes are counted, and
        nothing propagates."""
        def fake_fetch(cycle_dt, fxx, cache_dir, ttl_hours, var="T_2M"):
            if var == "T_2M" and fxx in (1, 2, 3):
                return None  # simulate a failed download
            return Path(f"/fake/{var}_{fxx:03d}.grib2")

        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._fetch_icon_grib", side_effect=fake_fetch),
        ):
            fetched = warm_icon_cache()

        assert fetched == 23  # 26 - 3 failed T_2M fetches

    def test_per_file_exception_does_not_raise_and_is_not_counted(self):
        def fake_fetch(cycle_dt, fxx, cache_dir, ttl_hours, var="T_2M"):
            if var == "T_2M" and fxx == 5:
                raise RuntimeError("connection reset")
            return Path(f"/fake/{var}_{fxx:03d}.grib2")

        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._fetch_icon_grib", side_effect=fake_fetch),
        ):
            fetched = warm_icon_cache()  # must not raise

        assert fetched == 25


# ---------------------------------------------------------------------------
# fetch_icon_hourly — happy path (European station)
# ---------------------------------------------------------------------------

class TestFetchIconHourlyHappyPath:
    """All 24 forecast hours return a valid temperature."""

    def _make_grib_slice_path(self) -> Path:
        return Path("/fake/icon_TMP_2m_2024.grib2")

    def test_returns_24_results(self):
        import numpy as np

        kelvin = 293.15  # 20 °C = 68 °F
        fake_path = self._make_grib_slice_path()
        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._resolve_icon_grid_index", return_value=0),
            patch("src.data.icon._fetch_icon_grib", return_value=fake_path),
            patch("src.data.icon._read_icon_value_array", return_value=np.array([kelvin])),
        ):
            results = fetch_icon_hourly(MILAN_LAT, MILAN_LON, station=MILAN_STATION)

        assert len(results) == 24

    def test_result_type(self):
        import numpy as np

        kelvin = 293.15
        fake_path = self._make_grib_slice_path()
        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._resolve_icon_grid_index", return_value=0),
            patch("src.data.icon._fetch_icon_grib", return_value=fake_path),
            patch("src.data.icon._read_icon_value_array", return_value=np.array([kelvin])),
        ):
            results = fetch_icon_hourly(MILAN_LAT, MILAN_LON)

        for r in results:
            assert isinstance(r, HourlyTemp)
            assert isinstance(r.ts_utc, datetime)
            assert r.ts_utc.tzinfo is not None  # must be timezone-aware
            assert isinstance(r.temp_f, float)

    def test_valid_times_are_cycle_plus_fxx(self):
        import numpy as np

        kelvin = 293.15
        fake_path = self._make_grib_slice_path()
        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._resolve_icon_grid_index", return_value=0),
            patch("src.data.icon._fetch_icon_grib", return_value=fake_path),
            patch("src.data.icon._read_icon_value_array", return_value=np.array([kelvin])),
        ):
            results = fetch_icon_hourly(MILAN_LAT, MILAN_LON)

        for i, r in enumerate(results):
            expected_fxx = i + 1  # fxx=1..24
            expected_ts = CYCLE_DT + timedelta(hours=expected_fxx)
            assert r.ts_utc == expected_ts, (
                f"fxx={expected_fxx}: expected {expected_ts}, got {r.ts_utc}"
            )

    def test_kelvin_converted_to_fahrenheit(self):
        import numpy as np

        kelvin = 273.15  # exactly 32 °F
        fake_path = self._make_grib_slice_path()
        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._resolve_icon_grid_index", return_value=0),
            patch("src.data.icon._fetch_icon_grib", return_value=fake_path),
            patch("src.data.icon._read_icon_value_array", return_value=np.array([kelvin])),
        ):
            results = fetch_icon_hourly(MILAN_LAT, MILAN_LON)

        assert len(results) == 24
        for r in results:
            assert abs(r.temp_f - 32.0) < 1e-6

    def test_station_label_passed_for_logging(self):
        """Ensure the function accepts a station kwarg without error."""
        import numpy as np

        kelvin = 280.0
        fake_path = self._make_grib_slice_path()
        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._resolve_icon_grid_index", return_value=0),
            patch("src.data.icon._fetch_icon_grib", return_value=fake_path),
            patch("src.data.icon._read_icon_value_array", return_value=np.array([kelvin])),
        ):
            results = fetch_icon_hourly(HELSINKI_LAT, HELSINKI_LON, station=HELSINKI_STATION)

        assert len(results) == 24


# ---------------------------------------------------------------------------
# fetch_icon_hourly — non-EU station returns []
# ---------------------------------------------------------------------------

class TestFetchIconHourlyNonEU:
    def test_denver_returns_empty_list(self):
        with patch("src.data.icon._resolve_icon_cycle") as mock_cycle:
            result = fetch_icon_hourly(DENVER_LAT, DENVER_LON, station="KDEN")

        assert result == []
        mock_cycle.assert_not_called()

    def test_tokyo_returns_empty_list(self):
        with patch("src.data.icon._resolve_icon_cycle") as mock_cycle:
            result = fetch_icon_hourly(TOKYO_LAT, TOKYO_LON)

        assert result == []
        mock_cycle.assert_not_called()

    def test_non_eu_never_calls_grib_fetch(self):
        with (
            patch("src.data.icon._resolve_icon_cycle") as mock_cycle,
            patch("src.data.icon._fetch_icon_grib") as mock_fetch,
        ):
            result = fetch_icon_hourly(DENVER_LAT, DENVER_LON)

        assert result == []
        mock_cycle.assert_not_called()
        mock_fetch.assert_not_called()

    def test_south_of_domain_returns_empty_list(self):
        # 20 N is below the 29 N min
        result = fetch_icon_hourly(20.0, 10.0)
        assert result == []

    def test_east_of_domain_returns_empty_list(self):
        # Eastern Turkey / Iran — outside ICON-EU east boundary
        result = fetch_icon_hourly(40.0, 50.0)
        assert result == []


# ---------------------------------------------------------------------------
# fetch_icon_hourly — missing cycle fallback
# ---------------------------------------------------------------------------

class TestFetchIconHourlyMissingCycle:
    def test_returns_empty_list_not_none(self):
        with patch("src.data.icon._resolve_icon_cycle", return_value=None):
            result = fetch_icon_hourly(MILAN_LAT, MILAN_LON, station=MILAN_STATION)

        assert result == []
        assert result is not None  # must be empty list, not None

    def test_does_not_call_grib_fetch_when_no_cycle(self):
        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=None),
            patch("src.data.icon._fetch_icon_grib") as mock_fetch,
        ):
            fetch_icon_hourly(MILAN_LAT, MILAN_LON)

        mock_fetch.assert_not_called()


# ---------------------------------------------------------------------------
# fetch_icon_hourly — grid index cannot be resolved
# ---------------------------------------------------------------------------

class TestFetchIconHourlyMissingGridIndex:
    def test_returns_empty_list_when_grid_index_unresolved(self):
        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._resolve_icon_grid_index", return_value=None),
            patch("src.data.icon._fetch_icon_grib") as mock_fetch,
        ):
            result = fetch_icon_hourly(MILAN_LAT, MILAN_LON)

        assert result == []
        mock_fetch.assert_not_called()


# ---------------------------------------------------------------------------
# fetch_icon_hourly — partial fetch failures
# ---------------------------------------------------------------------------

class TestFetchIconHourlyPartialFailure:
    """Some forecast hours fail; only successful ones are returned."""

    def test_partial_results_returned_when_some_grib_slices_missing(self):
        import numpy as np

        fake_path = Path("/fake/icon.grib2")
        kelvin = 293.15

        # Return None for odd fxx, a path for even fxx
        def _grib_side_effect(cycle_dt, fxx, cache_dir, ttl_hours):
            return fake_path if fxx % 2 == 0 else None

        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._resolve_icon_grid_index", return_value=0),
            patch("src.data.icon._fetch_icon_grib", side_effect=_grib_side_effect),
            patch("src.data.icon._read_icon_value_array", return_value=np.array([kelvin])),
        ):
            results = fetch_icon_hourly(MILAN_LAT, MILAN_LON)

        # fxx 2,4,6,8,10,12,14,16,18,20,22,24 → 12 results
        assert len(results) == 12

    def test_all_hours_fail_returns_empty_list(self):
        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._resolve_icon_grid_index", return_value=0),
            patch("src.data.icon._fetch_icon_grib", return_value=None),
        ):
            result = fetch_icon_hourly(MILAN_LAT, MILAN_LON)

        assert result == []

    def test_grib_read_returns_none_skips_hour(self):
        fake_path = Path("/fake/icon.grib2")
        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._resolve_icon_grid_index", return_value=0),
            patch("src.data.icon._fetch_icon_grib", return_value=fake_path),
            patch("src.data.icon._read_icon_value_array", return_value=None),
        ):
            result = fetch_icon_hourly(MILAN_LAT, MILAN_LON)

        assert result == []

    def test_nan_extracted_value_skips_hour_not_propagated(self):
        """A non-finite value at the resolved grid cell must be skipped, not
        turned into a bogus HourlyTemp via _kelvin_to_fahrenheit(nan)."""
        import numpy as np

        fake_path = Path("/fake/icon.grib2")
        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._resolve_icon_grid_index", return_value=0),
            patch("src.data.icon._fetch_icon_grib", return_value=fake_path),
            patch("src.data.icon._read_icon_value_array", return_value=np.array([float("nan")])),
        ):
            result = fetch_icon_hourly(MILAN_LAT, MILAN_LON)

        assert result == []

    def test_inf_extracted_value_skips_hour(self):
        import numpy as np

        fake_path = Path("/fake/icon.grib2")
        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._resolve_icon_grid_index", return_value=0),
            patch("src.data.icon._fetch_icon_grib", return_value=fake_path),
            patch("src.data.icon._read_icon_value_array", return_value=np.array([float("inf")])),
        ):
            result = fetch_icon_hourly(MILAN_LAT, MILAN_LON)

        assert result == []

    def test_nan_only_on_some_hours_returns_the_finite_ones(self):
        """A mix of finite and non-finite values per hour: only the finite
        ones should come through."""
        import numpy as np

        fake_path = Path("/fake/icon.grib2")

        def _value_side_effect(path):
            # keyed off the call count isn't available here, so vary by a
            # module-level counter closure instead
            _value_side_effect.calls += 1
            return np.array([float("nan")]) if _value_side_effect.calls % 2 == 0 else np.array([293.15])

        _value_side_effect.calls = 0

        with (
            patch("src.data.icon._resolve_icon_cycle", return_value=CYCLE_DT),
            patch("src.data.grib_cache._get_cache_ttl_hours", return_value=6.0),
            patch("src.data.grib_cache._get_cache_dir", return_value=Path(".grib_cache")),
            patch("src.data.icon._resolve_icon_grid_index", return_value=0),
            patch("src.data.icon._fetch_icon_grib", return_value=fake_path),
            patch("src.data.icon._read_icon_value_array", side_effect=_value_side_effect),
        ):
            result = fetch_icon_hourly(MILAN_LAT, MILAN_LON)

        # 24 hours, half finite (odd calls) half NaN (even calls) -> 12 results
        assert len(result) == 12
        for r in result:
            assert abs(r.temp_f - 68.0) < 1e-6  # 293.15K -> 68F

"""DWD ICON-EU hourly 2-m temperature ingestion for European stations.

Fetches hourly 2-m temperature forecasts from the ICON-EU model (Deutscher
Wetterdienst) for forecast hours 1 through 24.  ICON-EU only covers Europe;
stations outside the approximate bounding box (lat 29–72, lon -25 to 45)
return an empty list immediately without any network calls.

DWD opendata ``v1`` layout (migrated 2026-12, #1588 — the old
``/weather/nwp/icon-eu/grib/...`` tree now 404s):

  https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p/{VAR}/r/{RUN}/s/{STEP}.grib2
  where VAR  = T_2M (also used: CLAT, CLON — see grid note below)
        RUN  = ISO run timestamp with a URL-encoded colon, e.g. "2026-12-16T09%3A00"
        STEP = ISO-8601-style duration, e.g. "PT001H00M" (fxx=1)

Files are plain (uncompressed) GRIB2 — unlike the old tree, no bz2 step is
needed.  ICON-EU cycles now publish every 3h (00/03/06/09/12/15/18/21 UTC);
the main synoptic runs (00/06/12/18) reach F120, the intermediate runs
(03/09/15/21) reach only ~F051 — both comfortably cover the F01–F24 window
this module fetches.

Grid note (verified against a live file on 2026-12-16, see #1588): the v1
tree serves T_2M on ICON's **native unstructured triangular grid**
(``gridType == 'unstructured_grid'``, ~768k cells for the EU domain), not the
old regridded regular-lat-lon product. ecCodes/cfgrib cannot derive
per-point lat/lon for this grid type, so :func:`grib_cache._read_grib_nearest`
(which assumes a regular or curvilinear lat/lon grid) does not work here.
DWD separately publishes the per-cell centre coordinates as the ``CLAT``/
``CLON`` fields at step ``PT000H00M`` of every run, in the same cell order as
every other field for that run. This module fetches/caches CLAT/CLON on disk
once per cycle (shared across every station via grib_cache's existing TTL
cache) and reads ecCodes value arrays directly (bypassing grib_cache) to do
the nearest-cell lookup itself. The lookup scales longitude by cos(lat)
(ICON-EU spans 29-72N, where a degree of longitude is far shorter than a
degree of latitude) and masks non-finite CLAT/CLON/T_2M values rather than
letting a missing cell silently win an ``argmin``. No additional in-process
cache: re-parsing an already disk-cached CLAT/CLON pair measured ~0.03-0.09s
on the server (#1588 PR), too fast to be worth the extra global state.

A cold ``fetch_icon_hourly`` call downloads CLAT+CLON plus 24 T_2M slices
**sequentially** and measured ~167s on the server (#1588 PR) — well over
``capture_forecasts.CAPTURE_FETCH_TIMEOUT_SECONDS`` (90s). :func:`warm_icon_cache`
pre-fetches the same 26 files **in parallel** (a small thread pool) once per
run, before any station's per-fetch timeout starts ticking, mirroring
issue #895's GEFS cache warm-up (``capture_forecasts._warm_gefs_cache``).
Every station's subsequent ``fetch_icon_hourly`` call is then a warm-cache
hit.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from src.data.hrrr import HourlyTemp

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# ICON-EU domain bounds (approximate)
# ---------------------------------------------------------------------------

_EU_LAT_MIN = 29.0
_EU_LAT_MAX = 72.0
_EU_LON_MIN = -25.0
_EU_LON_MAX = 45.0

# Forecast hours to fetch (F01 … F24)
_FORECAST_HOURS = list(range(1, 25))

# Cycle cadence — v1 layout publishes every 3h (00/03/06/09/12/15/18/21 UTC)
_ICON_CYCLE_STEP_H = 3
_ICON_MAX_LOOKBACK_CYCLES = 8  # look back up to 24 hours

_DWD_BASE = "https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p"

# Step segment used to resolve/fetch the grid-coordinate fields (invariant
# per run, published once at the analysis step).
_GRID_STEP_FXX = 0

# No in-process cache for CLAT/CLON: measured on the server (#1588 PR) at
# ~0.03-0.09s to re-parse an already disk-cached CLAT/CLON pair via ecCodes —
# well under the threshold where in-process memoisation would be worth the
# added global-state/test-isolation complexity. The one-time network fetch
# (~6s) is already deduplicated per cycle by grib_cache's on-disk TTL cache,
# shared across every station regardless of this module.


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _is_eu_domain(lat: float, lon: float) -> bool:
    """Return True if (lat, lon) falls within the approximate ICON-EU domain."""
    return (
        _EU_LAT_MIN <= lat <= _EU_LAT_MAX
        and _EU_LON_MIN <= lon <= _EU_LON_MAX
    )


def _kelvin_to_fahrenheit(kelvin: float) -> float:
    return (kelvin - 273.15) * 9.0 / 5.0 + 32.0


def _floor_to_icon_cycle(dt: datetime) -> datetime:
    """Return dt floored to the nearest past ICON-EU cycle (3-hourly)."""
    hour = (dt.hour // _ICON_CYCLE_STEP_H) * _ICON_CYCLE_STEP_H
    return dt.replace(hour=hour, minute=0, second=0, microsecond=0)


def _dwd_run_segment(cycle_dt: datetime) -> str:
    """Build the URL-encoded ISO run segment the v1 tree expects.

    e.g. cycle_dt = 2026-12-16 09:00 -> "2026-12-16T09%3A00"
    """
    return quote(cycle_dt.strftime("%Y-%m-%dT%H:00"), safe="")


def _dwd_step_segment(fxx: int) -> str:
    """Build the ISO-8601-duration-style step segment, e.g. fxx=1 -> "PT001H00M"."""
    return f"PT{fxx:03d}H00M"


def _dwd_url(cycle_dt: datetime, fxx: int, var: str = "T_2M") -> str:
    run = _dwd_run_segment(cycle_dt)
    step = _dwd_step_segment(fxx)
    return f"{_DWD_BASE}/{var}/r/{run}/s/{step}.grib2"


def _resolve_icon_cycle() -> Optional[datetime]:
    """Return the most recent available ICON-EU cycle datetime (UTC).

    Steps back in 3-hour increments up to _ICON_MAX_LOOKBACK_CYCLES times,
    issuing an HTTP HEAD request for the F001 T_2M file of each candidate
    cycle to confirm the cycle is published on DWD opendata.

    Returns:
        UTC datetime (tz-naive) of the latest available cycle, or None.
    """
    try:
        import httpx  # type: ignore[import]
    except ImportError as exc:
        raise ImportError("httpx is required: pip install httpx") from exc

    now_utc = datetime.now(timezone.utc)
    candidate = _floor_to_icon_cycle(now_utc).replace(tzinfo=None)

    for attempt in range(_ICON_MAX_LOOKBACK_CYCLES + 1):
        url = _dwd_url(candidate, fxx=1)
        try:
            r = httpx.head(url, timeout=10, follow_redirects=True)
            if r.status_code == 200:
                log.debug("[icon] resolved cycle: %s (attempt %d)", candidate, attempt)
                return candidate.replace(tzinfo=timezone.utc)
            log.debug("[icon] cycle %s not yet published (HTTP %d), stepping back", candidate, r.status_code)
        except Exception as exc:
            log.debug("[icon] cycle %s HEAD failed: %s, stepping back", candidate, exc)
        candidate = candidate - timedelta(hours=_ICON_CYCLE_STEP_H)

    log.warning(
        "[icon] no available ICON-EU cycle found in last %dh",
        _ICON_MAX_LOOKBACK_CYCLES * _ICON_CYCLE_STEP_H,
    )
    return None


def _fetch_icon_grib(
    cycle_dt: datetime,
    fxx: int,
    cache_dir: Path,
    ttl_hours: float,
    var: str = "T_2M",
) -> Optional[Path]:
    """Download a single ICON-EU GRIB2 slice, with caching.

    The v1 layout serves plain (uncompressed) GRIB2 — no bz2 step needed,
    unlike the pre-#1588 layout. Writes the raw GRIB2 to cache_dir and
    returns the path on success.
    """
    from src.data.grib_cache import _cache_key, _cache_path, _is_cache_valid

    key = _cache_key("icon", f"ICON_{var}", cycle_dt, fxx)
    path = _cache_path(cache_dir, key)

    if _is_cache_valid(path, ttl_hours):
        log.debug("[icon] cache hit: %s", key)
        return path

    url = _dwd_url(cycle_dt, fxx, var=var)
    log.info("[icon] fetching %s fxx=%03d from %s", var, fxx, url)

    try:
        import httpx  # type: ignore[import]
    except ImportError as exc:
        raise ImportError("httpx is required: pip install httpx") from exc

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        with httpx.Client(timeout=60, follow_redirects=True) as client:
            resp = client.get(url)
            resp.raise_for_status()
            grib_bytes = resp.content
        path.write_bytes(grib_bytes)
        log.info("[icon] cached %s fxx=%03d → %s (%d bytes)", var, fxx, path, len(grib_bytes))
        return path
    except Exception as exc:
        log.warning("[icon] fetch failed %s fxx=%03d: %s", var, fxx, exc)
        path.unlink(missing_ok=True)
        return None


def _read_icon_value_array(path: Path):
    """Return the raw ecCodes value array for the first GRIB2 message in *path*.

    Used instead of grib_cache's cfgrib/xarray-based reader because the v1
    ICON-EU layout is on an unstructured native grid that cfgrib cannot
    resolve coordinates for (see module docstring). Every field for a given
    cycle shares the same cell ordering, so a value array here lines up
    index-for-index with the CLAT/CLON arrays from :func:`_resolve_icon_grid_index`.
    """
    import eccodes  # type: ignore[import]
    import numpy as np  # type: ignore[import]

    with open(path, "rb") as f:
        gid = eccodes.codes_grib_new_from_file(f)
        if gid is None:
            return None
        try:
            return np.asarray(eccodes.codes_get_values(gid))
        finally:
            eccodes.codes_release(gid)


def _grid_distance_sq(clat, clon, lat: float, lon: float):
    """Planar-approximate squared distance from (lat, lon) to each grid cell.

    The longitude term is scaled by cos(lat) because a degree of longitude
    at ICON-EU latitudes (29-72N) covers only ~0.3-0.87x the ground distance
    of a degree of latitude; an unscaled squared-difference systematically
    distorts which neighbouring native-grid cell is truly nearest (#1588
    review) and can select a cell several km off for east/west-displaced
    candidates. *lat* (the query latitude) is used for the scale since every
    candidate cell here is within one ICON-EU grid spacing (~6.5 km).
    """
    lon_scale = math.cos(math.radians(lat))
    return (clat - lat) ** 2 + ((clon - lon) * lon_scale) ** 2


def _resolve_icon_grid_index(
    cycle_dt: datetime,
    lat: float,
    lon: float,
    cache_dir: Path,
    ttl_hours: float,
) -> Optional[int]:
    """Fetch/cache CLAT+CLON for *cycle_dt* and return the nearest cell index to (lat, lon).

    Returns None if either coordinate file can't be fetched or parsed, or if
    every cell has a non-finite CLAT/CLON (both are masked out of the search).
    """
    import numpy as np  # type: ignore[import]

    clat_path = _fetch_icon_grib(cycle_dt, _GRID_STEP_FXX, cache_dir, ttl_hours, var="CLAT")
    clon_path = _fetch_icon_grib(cycle_dt, _GRID_STEP_FXX, cache_dir, ttl_hours, var="CLON")
    if clat_path is None or clon_path is None:
        log.warning("[icon] could not fetch grid coordinates (CLAT/CLON) for cycle %s", cycle_dt)
        return None

    clat = _read_icon_value_array(clat_path)
    clon = _read_icon_value_array(clon_path)
    if clat is None or clon is None or len(clat) == 0 or len(clat) != len(clon):
        log.warning("[icon] invalid grid coordinates for cycle %s", cycle_dt)
        return None

    finite_mask = np.isfinite(clat) & np.isfinite(clon)
    if not finite_mask.any():
        log.warning("[icon] no finite grid coordinates for cycle %s", cycle_dt)
        return None

    dist = _grid_distance_sq(clat, clon, lat, lon)
    dist = np.where(finite_mask, dist, np.inf)
    return int(np.argmin(dist))


# Number of worker threads for warm_icon_cache's parallel prefetch. Small —
# this is 26 short-lived HTTP downloads against one DWD host, not something
# that benefits from heavy concurrency, and a smaller pool is gentler on the
# opendata server.
_WARMUP_MAX_WORKERS = 6


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def warm_icon_cache() -> int:
    """Pre-fetch CLAT+CLON and all 24 T_2M forecast-hour slices for the
    latest ICON-EU cycle, in parallel, once per capture run (#1588).

    A cold ``fetch_icon_hourly`` call downloads these 26 files
    **sequentially** and measured ~167s on the server — well past
    ``capture_forecasts.CAPTURE_FETCH_TIMEOUT_SECONDS`` (90s), so the first
    EU station in a run would always time out, and (per
    ``capture_forecasts._call_with_timeout``) its abandoned worker thread
    keeps downloading in the background and can race later stations into
    re-requesting files that aren't cached yet. Fetching the same 26 files
    with a small thread pool first means every station's subsequent
    ``fetch_icon_hourly`` call is a warm-cache hit.

    Resolves its own cycle (does not take one as an argument) so it can run
    standalone before any station is known, mirroring issue #895's GEFS
    cache warm-up (``capture_forecasts._warm_gefs_cache``).

    Returns the number of files successfully fetched/cached (0-26). Returns
    0 (without raising) if no cycle can be resolved at all; a per-file
    failure is logged and simply not counted — callers should treat any
    return value, including 0, as "the per-station path may still need to
    fetch cold" rather than as an error to propagate.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from src.data.grib_cache import _get_cache_dir, _get_cache_ttl_hours

    cycle_dt = _resolve_icon_cycle()
    if cycle_dt is None:
        log.warning("[icon] warm-up: no available ICON-EU cycle found")
        return 0

    ttl_hours = _get_cache_ttl_hours()
    cache_dir = _get_cache_dir()

    # Exactly one job per (var, fxx): the two grid files, then one T_2M
    # slice per forecast hour.
    jobs: list[tuple[int, str]] = [(_GRID_STEP_FXX, "CLAT"), (_GRID_STEP_FXX, "CLON")]
    jobs += [(fxx, "T_2M") for fxx in _FORECAST_HOURS]

    fetched = 0
    with ThreadPoolExecutor(
        max_workers=_WARMUP_MAX_WORKERS, thread_name_prefix="icon-warmup",
    ) as pool:
        future_to_job = {
            pool.submit(_fetch_icon_grib, cycle_dt, fxx, cache_dir, ttl_hours, var): (fxx, var)
            for fxx, var in jobs
        }
        for future in as_completed(future_to_job):
            fxx, var = future_to_job[future]
            try:
                path = future.result()
            except Exception as exc:
                log.warning("[icon] warm-up: %s fxx=%03d raised: %s", var, fxx, exc)
                continue
            if path is not None:
                fetched += 1
            else:
                log.warning("[icon] warm-up: failed to fetch %s fxx=%03d", var, fxx)

    log.info(
        "[icon] warm-up: fetched %d/%d files for cycle %s",
        fetched, len(jobs), cycle_dt.strftime("%Y-%m-%dT%HZ"),
    )
    return fetched


def fetch_icon_hourly(
    lat: float,
    lon: float,
    station: Optional[str] = None,
) -> list[HourlyTemp]:
    """Fetch ICON-EU hourly 2-m temperature forecasts for the next 24 forecast hours.

    Resolves the latest available ICON-EU cycle (3-hourly) via HTTP HEAD
    against DWD opendata's v1 tree, resolves the nearest native-grid cell to
    (lat, lon) via the cycle's CLAT/CLON fields, then downloads plain GRIB2
    files for forecast hours F01 through F24 and reads the temperature at
    that cell index.

    Args:
        lat:     Latitude (WGS-84).
        lon:     Longitude (WGS-84).
        station: Optional station identifier for logging only.

    Returns:
        List of :class:`~src.data.hrrr.HourlyTemp` instances (F01 … F24), or
        an empty list if the station is outside the ICON-EU domain, no cycle
        is currently available, grid coordinates can't be resolved, or all
        forecast-hour fetches fail.
    """
    label = station or f"({lat:.4f},{lon:.4f})"

    if not _is_eu_domain(lat, lon):
        log.debug(
            "[icon] %s is outside ICON-EU domain (lat 29–72, lon -25 to 45) — skipping",
            label,
        )
        return []

    from src.data.grib_cache import _get_cache_dir, _get_cache_ttl_hours

    cycle_dt = _resolve_icon_cycle()
    if cycle_dt is None:
        log.warning("[icon] no available ICON-EU cycle found for %s", label)
        return []

    log.info("[icon] using cycle %s for %s", cycle_dt.strftime("%Y-%m-%dT%HZ"), label)

    ttl_hours = _get_cache_ttl_hours()
    cache_dir = _get_cache_dir()

    grid_idx = _resolve_icon_grid_index(cycle_dt, lat, lon, cache_dir, ttl_hours)
    if grid_idx is None:
        log.warning("[icon] no grid index resolved for %s — skipping cycle %s", label, cycle_dt)
        return []

    results: list[HourlyTemp] = []
    for fxx in _FORECAST_HOURS:
        path = _fetch_icon_grib(cycle_dt, fxx, cache_dir, ttl_hours)
        if path is None:
            log.debug("[icon] fxx=%03d unavailable for %s", fxx, label)
            continue
        values = _read_icon_value_array(path)
        if values is None or grid_idx >= len(values):
            log.debug("[icon] fxx=%03d read returned None for %s", fxx, label)
            continue
        kelvin = float(values[grid_idx])
        if not math.isfinite(kelvin):
            log.debug("[icon] fxx=%03d non-finite value at grid cell for %s — skipping", fxx, label)
            continue
        temp_f = _kelvin_to_fahrenheit(kelvin)
        valid_time = cycle_dt + timedelta(hours=fxx)
        results.append(HourlyTemp(ts_utc=valid_time, temp_f=temp_f))

    log.info(
        "[icon] %s — cycle %s — retrieved %d/%d forecast hours",
        label,
        cycle_dt.strftime("%Y-%m-%dT%HZ"),
        len(results),
        len(_FORECAST_HOURS),
    )
    return results

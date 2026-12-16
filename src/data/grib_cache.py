"""GRIB2 / HRRR ingestion layer using herbie for model-run resolution and byte-range
AWS S3 fetches.

Design decisions
----------------
herbie (MIT, NOAA-archive-aware) is used instead of a custom cfgrib+s3fs wrapper
because:
1. herbie already implements model-run latency detection and automatic fallback to
   the previous cycle — reimplementing that logic correctly is non-trivial.
2. herbie generates the IDX (index) sidecar URL and parses it to identify exact
   byte ranges per variable, so we never download multi-hundred-MB GRIB files.
3. MIT license is compatible with this project's commercial use.

Only TMP_2m and DPT_2m fields are fetched.  HRRR is US-only; use Denver (39.73,
-104.99) for smoke tests.

AWS public buckets (no auth):
  HRRR: s3://noaa-hrrr-bdp-pds/
  NBM:  s3://noaa-nbm-grib2-pds/

Config params (all wired through CONFIG_DEFAULTS + get_live_config):
  GRIB_CACHE_TTL_HOURS  — on-disk cache TTL in hours (default 6)
  GRIB_CACHE_DIR        — directory for cached GRIB slices (default .grib_cache)
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config helpers — live-read pattern (same as rest of codebase)
# ---------------------------------------------------------------------------

def _get_cache_ttl_hours(db=None) -> float:
    """Return GRIB cache TTL in hours. Reads live config when db is provided."""
    if db is not None:
        try:
            from src.config import get_live_config
            cfg = get_live_config(db)
            return float(cfg.get("GRIB_CACHE_TTL_HOURS", 6.0))
        except Exception:
            pass
    return float(os.getenv("GRIB_CACHE_TTL_HOURS", "6.0"))


def _get_cache_dir(db=None) -> Path:
    """Return GRIB on-disk cache directory. Reads live config when db is provided."""
    if db is not None:
        try:
            from src.config import get_live_config
            cfg = get_live_config(db)
            raw = cfg.get("GRIB_CACHE_DIR", ".grib_cache")
            return Path(str(raw))
        except Exception:
            pass
    return Path(os.getenv("GRIB_CACHE_DIR", ".grib_cache"))


# ---------------------------------------------------------------------------
# Variable matchers — only TMP_2m and DPT_2m
# ---------------------------------------------------------------------------

SUPPORTED_VARS = {
    "TMP_2m": ":TMP:2 m above ground:",
    "DPT_2m": ":DPT:2 m above ground:",
    "ICON_T2M": ":t_2m:",  # DWD ICON-EU 2-m temperature (Kelvin)
    "GEFS_TMP_2m": ":TMP:2 m above ground:",  # GEFS 2-m temperature (Kelvin)
}

# ---------------------------------------------------------------------------
# Herbie source priority (issue #1587)
# ---------------------------------------------------------------------------
#
# herbie's default template order tries every source for a candidate cycle:
# aws, nomads, google, azure. ``azure`` is Microsoft's Planetary Computer SAS
# endpoint, which has been returning 403 Forbidden since 2026-12-15 (429 Too
# Many Requests before that) and can never succeed — but herbie still pays
# its ~6 s round trip on every probe of every non-published cycle hour.
# Passing an explicit priority without "azure" removes that dead weight.
# Defined once here; reused by src/data/nbm.py, which constructs Herbie
# directly instead of going through this module.
HERBIE_SOURCE_PRIORITY = ["aws", "nomads", "google"]

# ---------------------------------------------------------------------------
# Cache key & file helpers
# ---------------------------------------------------------------------------

def _cache_key(model: str, var: str, cycle_dt, fxx: int, member: str | None = None) -> str:
    """Build a unique string key for a cached GRIB slice.

    When *member* is provided (e.g. ``"gec00"``, ``"gep01"``), it is embedded
    between the model name and variable so that different ensemble members are
    cached independently.
    """
    ts = cycle_dt.strftime("%Y%m%dT%HZ")
    if member is not None:
        return f"{model}_{member}_{var}_{ts}_f{fxx:03d}"
    return f"{model}_{var}_{ts}_f{fxx:03d}"


def _cache_path(cache_dir: Path, key: str) -> Path:
    return cache_dir / f"{key}.grib2"


def _is_cache_valid(path: Path, ttl_hours: float) -> bool:
    """Return True if *path* exists and is younger than ttl_hours."""
    if not path.exists():
        return False
    age_seconds = time.time() - path.stat().st_mtime
    return age_seconds < ttl_hours * 3600


def _evict_expired(cache_dir: Path, ttl_hours: float) -> None:
    """Delete all .grib2 files in cache_dir that have exceeded the TTL."""
    if not cache_dir.exists():
        return
    now = time.time()
    cutoff = ttl_hours * 3600
    for f in cache_dir.glob("*.grib2"):
        try:
            if now - f.stat().st_mtime > cutoff:
                f.unlink(missing_ok=True)
                log.debug("[grib_cache] evicted %s", f.name)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Core fetch — herbie byte-range download
# ---------------------------------------------------------------------------

def _fetch_grib_slice(
    model: str,
    var: str,
    cycle_dt,
    fxx: int,
    cache_dir: Path,
    ttl_hours: float,
    member: str | None = None,
    herbie_member=None,
) -> Optional[Path]:
    """Download (or return cached) a single GRIB2 message for *var*.

    Uses herbie's built-in byte-range (IDX sidecar) logic — never downloads
    the full GRIB file.

    Args:
        model:          herbie model name (e.g. "hrrr", "gefs").
        var:            Variable key from SUPPORTED_VARS (e.g. "TMP_2m").
        cycle_dt:       datetime of the model cycle (UTC).
        fxx:            Forecast hour offset (0 = analysis).
        cache_dir:      Path to the on-disk cache directory.
        ttl_hours:      Cache TTL in hours.
        member:         Optional member identifier used **only** for the cache
                        key (e.g. ``"gec00"``, ``"gep01"``).  When provided it
                        is embedded in the filename so each member is cached
                        independently.
        herbie_member:  Optional value forwarded to the ``Herbie(member=...)``
                        constructor.  When None, *member* is used instead
                        (backward-compatible).  Pass an ``int`` here for GEFS
                        (herbie 2025.12.0 requires integers).

    Returns:
        Path to the cached .grib2 slice, or None on failure.
    """
    if var not in SUPPORTED_VARS:
        raise ValueError(f"Unsupported variable '{var}'. Choose from: {list(SUPPORTED_VARS)}")

    cache_dir.mkdir(parents=True, exist_ok=True)
    key = _cache_key(model, var, cycle_dt, fxx, member=member)
    path = _cache_path(cache_dir, key)

    if _is_cache_valid(path, ttl_hours):
        log.debug("[grib_cache] cache hit: %s", key)
        return path

    try:
        from herbie import Herbie  # type: ignore[import]
    except ImportError as exc:
        raise ImportError(
            "herbie-data is required: pip install herbie-data"
        ) from exc

    matcher = SUPPORTED_VARS[var]
    log.info("[grib_cache] fetching %s %s cycle=%s fxx=%d member=%s", model, var, cycle_dt, fxx, member)
    try:
        herbie_kwargs: dict = dict(
            model=model,
            fxx=fxx,
            save_dir=str(cache_dir),
            overwrite=False,
            verbose=False,
            priority=HERBIE_SOURCE_PRIORITY,
        )
        # herbie_member overrides member for the Herbie constructor when provided
        # (e.g. GEFS requires int members in herbie 2025.12.0).
        herbie_member_val = herbie_member if herbie_member is not None else member
        if herbie_member_val is not None:
            herbie_kwargs["member"] = herbie_member_val
        H = Herbie(cycle_dt.replace(tzinfo=None), **herbie_kwargs)
        # download() with searchString fetches only matching byte ranges via
        # the IDX sidecar — never the full GRIB2 file.
        downloaded = H.download(matcher, save_dir=str(cache_dir), overwrite=False)
        # herbie returns the path it wrote; rename to our deterministic key path
        if downloaded and Path(downloaded).exists() and Path(downloaded) != path:
            Path(downloaded).rename(path)
        elif not path.exists():
            log.warning("[grib_cache] herbie did not produce expected file for %s", key)
            return None
        log.info("[grib_cache] cached %s → %s", key, path)
        return path
    except Exception as exc:
        log.warning("[grib_cache] fetch failed for %s: %s", key, exc)
        return None


# ---------------------------------------------------------------------------
# Model cycle resolution — latest available with fallback
# ---------------------------------------------------------------------------

# Issue #1587: GEFS only publishes at 00/06/12/18Z, but the resolver used to
# step back one hour at a time regardless of model, so at e.g. 12:40 UTC it
# probed 12, 11, 10, 09, 08, 07Z (each a guaranteed miss, and each paying for
# a dead azure retry) before finally reaching the real 06Z cycle. Stepping by
# the model's actual cadence skips straight from 12Z to 06Z. Any model not
# listed here keeps the original hourly cadence (HRRR and friends).
_CYCLE_STEP_HOURS = {"gefs": 6}
_DEFAULT_CYCLE_STEP_HOURS = 1

# Issue #1587: resolving the same (model, fxx) once per station (30 stations
# x 2 leads ~= 60x redundant Herbie probing per run) instead of once per
# capture run. Keyed on the aligned cycle hour so a new hour (or a fresh
# process) naturally invalidates it; cleared between tests by the
# `_reset_grib_cycle_cache` fixture in src/tests/conftest.py.
_CYCLE_CACHE: dict = {}


def _clear_cycle_cache() -> None:
    """Clear the per-process cycle-resolution cache (test hook, issue #1587)."""
    _CYCLE_CACHE.clear()


def _resolve_latest_cycle(model: str, fxx: int = 0):
    """Return the most recent available model cycle datetime (UTC).

    Tries the current cycle hour, then steps back by the model's cycle
    cadence (see ``_CYCLE_STEP_HOURS``) up to MAX_LOOKBACK_HOURS to find a
    cycle whose H.grib is not None (i.e. the GRIB file is published on S3).
    Using H.grib instead of H.idx catches the herbie 2025.12.0 behaviour
    where .idx returns None (rather than raising) for an unpublished cycle.

    GEFS publishes at 6-hour cadence with 4–6h latency, so its look-back
    window is widened to 24 h so that non-cycle hours (where grib=None) and
    publication lag are both crossed naturally; it is also probed in 6-hour
    steps (not hourly) since every other hour cannot possibly be a cycle.

    A successful resolution is cached per (model, fxx, aligned cycle hour)
    within this process (issue #1587) so a capture run resolves each
    (model, fxx) at most once rather than once per station. A failure
    (no cycle found) is deliberately NOT cached: today, every station
    retries resolution independently, so a transient outage (e.g. a host
    DNS failure) only costs that one probe; caching None would instead
    disable the model for every remaining station in the run.

    Args:
        model: herbie model name (e.g. "hrrr", "gefs").
        fxx:   Forecast hour (default 0 = analysis).

    Returns:
        datetime of the latest available cycle, or None if none found.
    """
    from datetime import datetime, timezone, timedelta

    step_hours = _CYCLE_STEP_HOURS.get(model, _DEFAULT_CYCLE_STEP_HOURS)
    # GEFS cycles at 6 h with up to 6 h publication lag → need 24 h window.
    MAX_LOOKBACK_HOURS = 24 if model == "gefs" else 6

    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    # Align the starting candidate to the model's cycle cadence so the first
    # probe is itself a real cycle hour (e.g. 12Z, not 12:40's bare hour
    # floor if that ever differed) — a no-op when step_hours == 1.
    aligned_hour = (now_utc.hour // step_hours) * step_hours
    now_utc = now_utc.replace(hour=aligned_hour)

    cache_key = (model, fxx, now_utc)
    if cache_key in _CYCLE_CACHE:
        log.debug("[grib_cache] cycle cache hit for model=%s fxx=%d: %s",
                  model, fxx, _CYCLE_CACHE[cache_key])
        return _CYCLE_CACHE[cache_key]

    try:
        from herbie import Herbie  # type: ignore[import]
    except ImportError as exc:
        raise ImportError("herbie-data is required: pip install herbie-data") from exc

    # GEFS requires an integer member kwarg in herbie 2025.12.0; without it,
    # constructing a GEFS Herbie raises AttributeError.
    extra_herbie_kwargs: dict = {}
    if model == "gefs":
        extra_herbie_kwargs["member"] = 0

    result = None
    num_steps = MAX_LOOKBACK_HOURS // step_hours
    for step in range(num_steps + 1):
        candidate = now_utc - timedelta(hours=step * step_hours)
        try:
            H = Herbie(
                candidate.replace(tzinfo=None),
                model=model,
                fxx=fxx,
                verbose=False,
                priority=HERBIE_SOURCE_PRIORITY,
                **extra_herbie_kwargs,
            )
            if H.grib is not None:
                log.debug("[grib_cache] resolved cycle: %s", candidate)
                result = candidate.replace(tzinfo=None)
                break
            log.debug("[grib_cache] cycle %s grib=None (not yet published), stepping back %dh",
                      candidate, step_hours)
        except Exception:
            log.debug("[grib_cache] cycle %s not yet available, stepping back %dh", candidate, step_hours)

    if result is None:
        log.warning("[grib_cache] no available cycle found for %s in last %dh", model, MAX_LOOKBACK_HOURS)
        # Do not cache a failure: a transient outage must not disable this
        # model for every remaining station in the run (issue #1587 review).
        return None

    _CYCLE_CACHE[cache_key] = result
    return result


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def fetch_hrrr_field(
    var: str,
    lat: float,
    lon: float,
    fxx: int = 0,
    db=None,
    cycle_dt=None,
) -> Optional[float]:
    """Fetch a single scalar HRRR field value at (lat, lon).

    Resolves the latest available HRRR cycle (or uses a pre-resolved one),
    fetches only the matching GRIB2 message (byte-range via IDX sidecar),
    caches it on disk, and returns the value at the nearest grid point.

    Pass *cycle_dt* when calling in a loop over multiple fxx values so that
    cycle resolution happens once rather than once per forecast hour.

    Args:
        var:      Variable key — "TMP_2m" or "DPT_2m".
        lat:      Latitude (WGS-84).
        lon:      Longitude (WGS-84).
        fxx:      Forecast hour offset (default 0 = analysis/F00).
        db:       Optional DB handle for live config reads.
        cycle_dt: Pre-resolved cycle datetime.  When None (default),
                  _resolve_latest_cycle is called internally.

    Returns:
        Scalar field value at the nearest HRRR grid point (Kelvin for temperature),
        or None if unavailable.
    """
    ttl_hours = _get_cache_ttl_hours(db)
    cache_dir = _get_cache_dir(db)

    # Opportunistic eviction on every fetch call (cheap glob scan)
    _evict_expired(cache_dir, ttl_hours)

    if cycle_dt is None:
        cycle_dt = _resolve_latest_cycle("hrrr", fxx=fxx)
    if cycle_dt is None:
        log.warning("[grib_cache] could not resolve HRRR cycle")
        return None

    path = _fetch_grib_slice("hrrr", var, cycle_dt, fxx, cache_dir, ttl_hours)
    if path is None:
        return None

    try:
        value = _read_grib_nearest(path, lat, lon)
        if value is None:
            return None
        log.info("[grib_cache] %s at (%.4f, %.4f) = %.2f", var, lat, lon, value)
        return value
    except Exception as exc:
        log.warning("[grib_cache] cfgrib read failed for %s: %s", path, exc)
        return None


def _read_grib_nearest(path: Path, lat: float, lon: float) -> Optional[float]:
    """Open *path* with cfgrib and return the value at the nearest grid point.

    Extracted into its own function so tests can mock it without patching the
    cfgrib import machinery.

    Args:
        path: Path to a GRIB2 slice file.
        lat:  Target latitude.
        lon:  Target longitude.

    Returns:
        Scalar value (Kelvin for temperature fields), or None if unreadable.
    """
    import cfgrib  # type: ignore[import]
    import numpy as np  # type: ignore[import]

    # cfgrib >=0.9.10 exposes open_datasets; older versions use open_file.
    if hasattr(cfgrib, "open_datasets"):
        ds_list = cfgrib.open_datasets(str(path))
    else:
        ds_list = [cfgrib.open_file(str(path))]

    if not ds_list:
        log.warning("[grib_cache] cfgrib returned no datasets for %s", path)
        return None
    ds = ds_list[0]

    data_vars = list(ds.data_vars)
    if not data_vars:
        log.warning("[grib_cache] no data variables in dataset for %s", path)
        return None

    da = ds[data_vars[0]]

    # Normalise coord names: some models use "lat"/"lon" instead of "latitude"/"longitude"
    coord_names = set(ds.coords)
    lat_name = "latitude" if "latitude" in coord_names else ("lat" if "lat" in coord_names else None)
    lon_name = "longitude" if "longitude" in coord_names else ("lon" if "lon" in coord_names else None)

    if lat_name and lon_name:
        lats = ds.coords[lat_name].values
        lons = ds.coords[lon_name].values
        # Detect longitude convention at runtime: HRRR/GEFS/NBM use 0…360;
        # ICON-EU (DWD) and any other –180…+180 grid must NOT have lon % 360
        # applied, or negative-longitude stations (e.g. EGLC at –0.05°) clamp
        # to 180°E and return Pacific temperatures.
        lon_query = lon % 360 if lons.min() >= 0 else lon
        if lats.ndim == 1:
            # 1D regular grid (GEFS, NBM, ICON-EU, ECMWF-open): use xarray nearest selection
            val = da.sel({lat_name: lat, lon_name: lon_query}, method="nearest")
            return float(val.values)
        else:
            # 2D curvilinear grid (HRRR): manual nearest-neighbour search
            dist = np.sqrt((lats - lat) ** 2 + (lons - lon_query) ** 2)
            idx = np.unravel_index(np.argmin(dist), dist.shape)
            return float(da.values[idx])
    else:
        log.warning("[grib_cache] lat/lon coords not found, returning first grid point")
        return float(da.values.flat[0])

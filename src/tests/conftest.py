"""Shared pytest configuration for the MeteoEdge test suite.

Isolates the SQLite database **per test process** so the suite can run in
parallel (`pytest -n auto`, pytest-xdist) without workers racing on the database.

Why this is needed
------------------
`src/data/db.py` binds the default DB path at import time::

    _DEFAULT_PATH = os.getenv("DB_PATH", "data/meteoedge.db")

and `src/dashboard/api.py` opens it eagerly at import time::

    _db = Database()

Every test module that imports `src.dashboard.api` (11 of them) therefore opens
the real, shared ``data/meteoedge.db`` WAL file the moment it is collected. Under
xdist each worker is a separate process that repeats this open and runs the DDL +
migrations (writes) against the *same* file, racing on the WAL lock::

    sqlite3.OperationalError: database is locked

Giving each process its own DB file removes the race and also stops tests from
touching the developer's real local database.

Why ``pytest_configure`` and not module-level code
--------------------------------------------------
xdist spawns workers that **inherit the controller's environment**. If we set
``DB_PATH`` once at conftest import, the controller's value is inherited by every
worker and they all share a single file — defeating the isolation. ``pytest_configure``
runs in the controller *and* in each worker (each with its own ``workerid``), and
runs before test modules are collected/imported, so it is the correct place to
assign a per-process path.
"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
from pathlib import Path

import pytest

from src.logging_config import setup_logging


def pytest_configure(config):
    """Point this process (controller or xdist worker) at its own SQLite DB."""
    # ``workerinput`` only exists in xdist worker processes; the controller and a
    # plain sequential run fall back to "main". The pid keeps it unique even if two
    # processes ever report the same worker id.
    worker = getattr(config, "workerinput", {}).get("workerid", "main")
    db_dir = Path(tempfile.gettempdir()) / "meteoedge-tests"
    db_dir.mkdir(parents=True, exist_ok=True)
    os.environ["DB_PATH"] = str(db_dir / f"test-{worker}-{os.getpid()}.db")


@pytest.fixture(autouse=True)
def _restore_api_db():
    """Snapshot and restore ``src.dashboard.api._db`` around every test.

    The dashboard endpoints read a module-level ``_db`` global. Several tests
    intentionally reassign it (``set_db(...)``, ``_db = None``, ``_db = MagicMock()``)
    to exercise the 503/no-DB paths, and not all of them restore it. A leaked value
    would poison later tests on the same process — e.g. a left-over ``_db = None``
    makes an unrelated endpoint test raise ``AttributeError`` instead of querying the
    DB. This is order-dependent and was exposed once `pytest-xdist` started packing
    multiple test files onto one worker. Restoring here makes the global hermetic per
    test regardless of what each test does to it.
    """
    mod = sys.modules.get("src.dashboard.api")
    if mod is None:
        # API module not imported by this test — nothing to protect.
        yield
        return
    saved = mod._db
    try:
        yield
    finally:
        mod._db = saved


@pytest.fixture(autouse=True)
def _reset_nws_forecast_cache():
    """Clear the issue #814 process-level NWS forecast cache around every test.

    ``src.dashboard.api._NWS_FORECAST_CACHE`` is a module-level dict keyed by
    city with a 5-minute TTL, intended to persist across real requests. Left
    alone across tests in the same process (xdist packs multiple files onto
    one worker), a city cached with a mocked value in one test would leak
    into a later test that mocks ``fetch_nws_forecast_high`` differently for
    the same city — mirrors the ``_restore_api_db``/``_reset_portfolio_cache``
    pattern already used for the other module-level caches in this file.
    """
    mod = sys.modules.get("src.dashboard.api")
    if mod is None:
        yield
        return
    saved = dict(mod._NWS_FORECAST_CACHE)
    mod._NWS_FORECAST_CACHE.clear()
    try:
        yield
    finally:
        mod._NWS_FORECAST_CACHE.clear()
        mod._NWS_FORECAST_CACHE.update(saved)


@pytest.fixture(autouse=True)
def _reset_grib_cycle_cache():
    """Clear the issue #1587 process-level GRIB cycle-resolution cache.

    ``src.data.grib_cache._CYCLE_CACHE`` is keyed by (model, fxx, aligned
    cycle hour) and is meant to persist within a real capture run so every
    station reuses the first resolution. Left alone across tests in the same
    process (xdist packs multiple files onto one worker), a (model, fxx)
    pair resolved with one test's fake ``herbie`` module would leak into a
    later test expecting a fresh resolution for the same pair within the
    same wall-clock hour — same hazard as ``_reset_nws_forecast_cache`` above.
    """
    mod = sys.modules.get("src.data.grib_cache")
    if mod is None:
        yield
        return
    mod._CYCLE_CACHE.clear()
    try:
        yield
    finally:
        mod._CYCLE_CACHE.clear()


class _CaptureHandler(logging.Handler):
    """Collect records rendered by this handler's formatter (strings, not LogRecords)."""

    def __init__(self):
        super().__init__()
        self.formatted_records = []

    def emit(self, record):
        self.formatted_records.append(self.formatter.format(record))


@pytest.fixture
def real_log_capture():
    """Capture lines rendered by the formatter that ``setup_logging()`` configures.

    Yields a handler exposing ``formatted_records`` (rendered strings) and
    ``formatter`` (the real formatter read off the root logger's handler), so tests
    can assert on the actual output format instead of a copy of it.

    Root handlers are cleared before setup because ``setup_logging()`` uses
    ``basicConfig()``, which is a no-op when handlers already exist, and pytest's
    caplog handler would otherwise mask the real formatter. Teardown restores the
    original root handlers and root level.
    """
    root_logger = logging.getLogger()
    original_handlers = root_logger.handlers[:]
    original_level = root_logger.level
    root_logger.handlers = []
    try:
        setup_logging()

        formatter = None
        for handler in root_logger.handlers:
            if handler.formatter:
                formatter = handler.formatter
                break
        assert formatter is not None, "setup_logging() must configure a formatter on the root logger"

        capture = _CaptureHandler()
        capture.setFormatter(formatter)
        root_logger.addHandler(capture)
        yield capture
    finally:
        root_logger.handlers = original_handlers
        root_logger.setLevel(original_level)

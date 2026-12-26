"""Tests for the nightly-restart skip condition (issue #1599 memory-leak
stopgap). ``systemctl`` is mocked; no real systemd needed."""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from src.config import seed_config
from src.data.db import Database
from src.scripts import nightly_restart_guard as guard


def _db() -> Database:
    db = Database(":memory:")
    seed_config(db)
    return db


# ---------------------------------------------------------------------------
# favourite_pilot_live_enabled
# ---------------------------------------------------------------------------

def test_favourite_pilot_off_by_default_does_not_block():
    db = _db()
    assert not guard.favourite_pilot_live_enabled(db)


def test_favourite_pilot_paper_does_not_block():
    db = _db()
    db.set_config("FAV_PILOT_MODE", "paper")
    assert not guard.favourite_pilot_live_enabled(db)


def test_favourite_pilot_live_blocks():
    db = _db()
    db.set_config("FAV_PILOT_MODE", "live")
    assert guard.favourite_pilot_live_enabled(db)


# ---------------------------------------------------------------------------
# live_weather_trading_enabled
# ---------------------------------------------------------------------------

def test_no_overrides_falls_back_to_shadow_stations_env_default():
    """Fresh DB, no station_overrides rows for most stations (seed_config
    only seeds the 6 low-side-rollout cities) -- falls back to the
    SHADOW_STATIONS env default (just RKSI), so every other station is
    live-enabled by default, matching scanner.py's own fallback."""
    db = _db()
    assert guard.live_weather_trading_enabled(db)


def test_all_stations_halted_via_station_overrides_is_not_enabled():
    """Mirrors src.scripts.halt_live_trading: every known station flipped to
    yes_enabled=False, no_enabled=False via the production mechanism."""
    from src.config import STATIONS
    db = _db()
    for station_tuple in STATIONS:
        db.set_station_override(station_tuple[0], yes_enabled=False, no_enabled=False)
    assert not guard.live_weather_trading_enabled(db)


def test_one_station_live_enabled_is_enough():
    from src.config import STATIONS
    db = _db()
    for station_tuple in STATIONS:
        db.set_station_override(station_tuple[0], yes_enabled=False, no_enabled=False)
    db.set_station_override("KORD", yes_enabled=True, no_enabled=False)
    assert guard.live_weather_trading_enabled(db)


# ---------------------------------------------------------------------------
# restart_allowed
# ---------------------------------------------------------------------------

def test_restart_allowed_when_everything_halted():
    from src.config import STATIONS
    db = _db()
    for station_tuple in STATIONS:
        db.set_station_override(station_tuple[0], yes_enabled=False, no_enabled=False)
    allowed, reason = guard.restart_allowed(db)
    assert allowed
    assert "safe" in reason


def test_restart_blocked_by_favourite_pilot_live():
    from src.config import STATIONS
    db = _db()
    for station_tuple in STATIONS:
        db.set_station_override(station_tuple[0], yes_enabled=False, no_enabled=False)
    db.set_config("FAV_PILOT_MODE", "live")
    allowed, reason = guard.restart_allowed(db)
    assert not allowed
    assert "favourite-pilot" in reason


def test_restart_blocked_by_live_weather_trading():
    db = _db()  # default state: live-enabled (see test above)
    allowed, reason = guard.restart_allowed(db)
    assert not allowed
    assert "live-enabled" in reason


# ---------------------------------------------------------------------------
# main() -- exit codes and the systemctl call
# ---------------------------------------------------------------------------

def test_main_skips_without_calling_systemctl(tmp_path: Path):
    from src.config import STATIONS
    db_path = tmp_path / "meteoedge.db"
    db = Database(str(db_path))
    seed_config(db)
    for station_tuple in STATIONS:
        db.set_station_override(station_tuple[0], yes_enabled=False, no_enabled=False)
    db.set_config("FAV_PILOT_MODE", "live")
    db._conn.close()

    with patch("subprocess.run") as mock_run:
        rc = guard.main(["--db", str(db_path)])
    assert rc == 0
    mock_run.assert_not_called()


def test_main_restarts_when_allowed(tmp_path: Path):
    from src.config import STATIONS
    db_path = tmp_path / "meteoedge.db"
    db = Database(str(db_path))
    seed_config(db)
    for station_tuple in STATIONS:
        db.set_station_override(station_tuple[0], yes_enabled=False, no_enabled=False)
    db._conn.close()

    with patch("subprocess.run") as mock_run:
        mock_run.return_value = None
        rc = guard.main(["--db", str(db_path)])
    assert rc == 0
    mock_run.assert_called_once()
    args, kwargs = mock_run.call_args
    # p0k5 has no root sudo beyond this narrowly-scoped command (OPERATIONS.md
    # sudoers drop-in) -- a bare "systemctl restart" would fail every night.
    assert args[0] == ["sudo", "-n", "/usr/bin/systemctl", "restart", "meteoedge.service"]
    assert kwargs.get("check") is True


def test_restart_command_is_the_exact_sudo_invocation():
    """Pins the argv itself, independent of main()'s wiring -- a future
    refactor that drops `-n` or the absolute path would silently reintroduce
    either a password prompt (hangs the oneshot) or a PATH-dependent lookup."""
    assert guard.RESTART_COMMAND == ["sudo", "-n", "/usr/bin/systemctl", "restart", "meteoedge.service"]


def test_main_dry_run_never_calls_systemctl(tmp_path: Path):
    from src.config import STATIONS
    db_path = tmp_path / "meteoedge.db"
    db = Database(str(db_path))
    seed_config(db)
    for station_tuple in STATIONS:
        db.set_station_override(station_tuple[0], yes_enabled=False, no_enabled=False)
    db._conn.close()

    with patch("subprocess.run") as mock_run:
        rc = guard.main(["--db", str(db_path), "--dry-run"])
    assert rc == 0
    mock_run.assert_not_called()


def test_main_missing_db_returns_nonzero(tmp_path: Path):
    rc = guard.main(["--db", str(tmp_path / "nope.db")])
    assert rc == 1


def test_main_systemctl_failure_returns_nonzero(tmp_path: Path):
    from src.config import STATIONS
    db_path = tmp_path / "meteoedge.db"
    db = Database(str(db_path))
    seed_config(db)
    for station_tuple in STATIONS:
        db.set_station_override(station_tuple[0], yes_enabled=False, no_enabled=False)
    db._conn.close()

    with patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, "systemctl")):
        rc = guard.main(["--db", str(db_path)])
    assert rc == 1

"""Nightly restart stopgap for the ``meteoedge.service`` memory leak
(issue #1599).

**Context.** ``meteoedge.service`` leaks ~57-68 MB/hour; #1593/#1594 fixed a
real inefficiency but not the leak itself (root cause still unknown, pending
a live profiler run). Left alone it would reach the host's 15 GB limit in
~9-10 days and get picked by the kernel OOM-killer at a random moment. This
module is the oneshot ``meteoedge-nightly-restart.service``'s ``ExecStart``
(fired daily at 03:30 UTC by ``meteoedge-nightly-restart.timer``): it
restarts the bot in a controlled, predictable way *unless* doing so could
interrupt a real order.

**Skip condition -- same sources the bot itself uses, so this can never
disagree with what the bot would do on its next poll:**

- :func:`favourite_pilot_live_enabled` -- ``FAV_PILOT_MODE`` (DB-backed live
  config, ``src.config.get_live_config``) equals ``"live"``, the only pilot
  mode that places a real order (``src.strategy.favourite_pilot``, issue
  #1554). ``"off"``/``"paper"`` never touch real money, so they never block
  the restart.
- :func:`live_weather_trading_enabled` -- at least one station currently
  allows a live (non-shadow) order on either side, using the exact
  per-station lookup ``src.strategy.scanner.py`` performs each poll: a
  ``station_overrides`` DB row if one exists, else the ``SHADOW_STATIONS``/
  ``SHADOW_STATIONS_YES``/``SHADOW_STATIONS_NO`` env vars. This is also the
  mechanism ``src.scripts.halt_live_trading`` uses to turn live trading off
  for every station at once -- there is no separate "live weather trading"
  flag to read instead.

When either is true the restart is skipped: exit 0, logged why (not a
failure -- a skip is the deliberately safe outcome, and should never flip
the unit to "failed" in ``daily_health_report.py``'s Services section).
When both are false, live trading is off everywhere and a restart costs
nothing, so it proceeds.

Open live positions are NOT part of this check: ``run.py``'s own startup
("[startup] recovered N open position(s) from DB") already handles a
position surviving a restart safely -- the risk this guards against is an
order actively in flight, not one already resting in the DB.

**Privilege.** This script itself runs unprivileged as ``p0k5`` (same as
every other timer-driven script in this repo); only the actual restart needs
root, exactly like ``scripts/connectivity_watchdog.py``'s reboot call. It
invokes ``sudo -n /usr/bin/systemctl restart meteoedge.service`` -- the
narrowly-scoped, passwordless sudoers entry this requires is documented in
``docs/OPERATIONS.md`` (one-time, manual ``visudo`` step, never applied by
the service itself).

Usage::

    python -m src.scripts.nightly_restart_guard --db data/meteoedge.db
    python -m src.scripts.nightly_restart_guard --db data/meteoedge.db --dry-run
"""
from __future__ import annotations

import argparse
import logging
import subprocess
from pathlib import Path

from src.config import SHADOW_STATIONS, SHADOW_STATIONS_NO, SHADOW_STATIONS_YES, STATIONS, get_live_config
from src.data.db import Database

log = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

SERVICE_NAME = "meteoedge.service"
_SYSTEMCTL_TIMEOUT_S = 30

# p0k5 has no root sudo beyond the narrowly-scoped sudoers drop-in this
# requires (docs/OPERATIONS.md's nightly-restart section) -- same pattern as
# scripts/connectivity_watchdog.py's REBOOT_COMMAND. -n: never prompt for a
# password; if the sudoers entry is missing this fails fast instead of
# hanging the oneshot.
RESTART_COMMAND = ["sudo", "-n", "/usr/bin/systemctl", "restart", SERVICE_NAME]


def favourite_pilot_live_enabled(db: Database) -> bool:
    """True when the favourite pilot is in live mode (places real orders)."""
    live_cfg = get_live_config(db)
    return live_cfg.get("FAV_PILOT_MODE") == "live"


def live_weather_trading_enabled(db: Database) -> bool:
    """True when at least one station currently allows a live (non-shadow)
    order on either side. Mirrors ``src.strategy.scanner``'s per-station
    shadow_yes/shadow_no resolution exactly (DB override row first, env-var
    fallback), so this check can never diverge from the bot's own decision.
    """
    overrides = db.get_all_station_overrides()
    for station_tuple in STATIONS:
        station = station_tuple[0]
        override = overrides.get(station)
        if override is not None:
            yes_enabled = override["yes_enabled"]
            no_enabled = override["no_enabled"]
        else:
            yes_enabled = (station not in SHADOW_STATIONS) and (station not in SHADOW_STATIONS_YES)
            no_enabled = (station not in SHADOW_STATIONS) and (station not in SHADOW_STATIONS_NO)
        if yes_enabled or no_enabled:
            return True
    return False


def restart_allowed(db: Database) -> "tuple[bool, str]":
    """Return ``(allowed, reason)`` for tonight's restart."""
    if favourite_pilot_live_enabled(db):
        return False, "FAV_PILOT_MODE=live -- skipping to avoid interrupting a live favourite-pilot order"
    if live_weather_trading_enabled(db):
        return False, "at least one station is live-enabled (yes_enabled/no_enabled) -- skipping to avoid interrupting a live order"
    return True, "favourite pilot is not live and no station is live-enabled -- live trading is off, restart is safe"


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", type=Path, required=True, help="Path to meteoedge.db")
    ap.add_argument("--dry-run", action="store_true",
                     help="Log the decision; never actually run systemctl restart")
    args = ap.parse_args(argv)

    if not args.db.exists():
        log.error("[nightly-restart] no such database: %s", args.db)
        return 1

    db = Database(str(args.db))
    try:
        allowed, reason = restart_allowed(db)
    finally:
        db._conn.close()

    if not allowed:
        log.info("[nightly-restart] SKIPPED -- %s", reason)
        return 0

    log.info("[nightly-restart] %s -- restarting %s", reason, SERVICE_NAME)
    if args.dry_run:
        log.info("[nightly-restart] --dry-run: not actually restarting")
        return 0

    try:
        subprocess.run(RESTART_COMMAND, check=True, timeout=_SYSTEMCTL_TIMEOUT_S)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        log.exception("[nightly-restart] systemctl restart %s failed", SERVICE_NAME)
        return 1

    log.info("[nightly-restart] restarted %s", SERVICE_NAME)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

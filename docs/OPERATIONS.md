# Operations Runbook

This document covers deployment, configuration, runtime modes, settlement processes, recovery procedures, and logging for MeteoEdge.

> **Copy-trading sections throughout this document are discontinued (2026-11, issue #1502).**
> The copy-trading program was wound down (#1501: services stopped/disabled;
> #1502: application code removed). The operational instructions below for
> `meteoedge-copy-*` services, `copy_wallet_promotion.py`, the Copy-Trading
> dashboard tab, and related config keys no longer apply -- those services,
> scripts, systemd units, and endpoints do not exist in the codebase anymore.
> Kept in place, not deleted, for historical/forensic reference only. The
> underlying `copy_*` database tables and their historical data are
> deliberately retained (operator decision) -- see `docs/DB_SCHEMA.md`.

## Deployment

### Prerequisites

- Linux/Unix system with systemd
- **Python 3.11+** (bumped from 3.10 by issue #1576: `polymarket-client`
  requires >=3.11). The server has `/usr/bin/python3.11`.
- Virtual environment with dependencies installed (see `requirements.txt`)
- API credentials for Polymarket (L1 wallet key + L2 derived credentials for live mode)

### Python 3.11 venv rebuild (issue #1576)

The bot venv was built against Python 3.10 before #1576; `polymarket-client`
(order placement/cancellation/status, replacing `py-clob-client-v2`'s
rejected POLY_1271 signing) requires Python >=3.11. Rebuild the venv against
3.11 rather than trying to upgrade it in place:

```bash
cd ~/MeteoEdge && git pull
mv .venv .venv-py310-bak   # rollback is `mv .venv-py310-bak .venv` if anything goes wrong
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
sudo systemctl restart meteoedge
```

Restart the other units that read from `.venv` the same way (dashboard,
timers pick up the rebuilt venv automatically — they all reference
`.venv/bin/python` in their unit files, not a version-pinned path). Before
flipping `FAV_PILOT_MODE`/live trading back on, run a 1¢ GTC probe through
the bot's own `LiveTrader` (not a one-off script) to confirm order signing
works end-to-end against the rebuilt venv.

### Installation

Run `deploy/systemd/install.sh` as root to install systemd units:

```bash
sudo deploy/systemd/install.sh
```

This script:
1. Disables the old meteoedge.timer if present
2. Installs three service units and one timer to `/etc/systemd/system/`
3. Reloads systemd, removes retired units, and enables the bot and timers
4. Displays current status

Re-running `sudo deploy/systemd/install.sh` after pulling a change to any
unit file in `deploy/systemd/` re-installs the updated copy to
`/etc/systemd/system/` and reloads systemd — this is also how the
`MemoryMax`/`Nice` caps below reach a host that already has the units
installed from before issue #1550.

### Host safety net: `MemoryMax`/`Nice` caps (issue #1550)

Four heavy, timer-driven batch units — `meteoedge-archive.service`,
`meteoedge-capture-forecasts.service`, `meteoedge-resolve-outcomes.service`,
and `meteoedge-health-report.service` — now set `MemoryMax` and `Nice=10`:

| Unit | `MemoryMax` |
|---|---|
| `meteoedge-archive.service` | `4G` |
| `meteoedge-capture-forecasts.service` | `4G` |
| `meteoedge-resolve-outcomes.service` | `4G` |
| `meteoedge-health-report.service` | `3G` |

**`meteoedge-settle.service` is deliberately NOT capped by this change**,
unlike the original issue's step-2 list. It is trading-critical (writes
settlement rows), and AI/DeepSeek PR review on #1551 blocked an unmeasured
cap on it as a settlement-integrity risk (an OOM-kill mid-run could leave
partial settlement state) — see the follow-up issue linked from #1550 to
measure its real peak and apply a cap there once measured.

**Why cap the other four:** a buggy or data-growth-driven runaway in any one
of these batch jobs now gets OOM-killed by the cgroup on its own (that job
fails, visible in `systemctl status`/the health report's restart count)
instead of exhausting all 15 GB of host RAM and freezing everything,
including the live trading bot — the exact failure mode issue #1550 was
filed for (originally observed on `meteoedge-prob-cap-report.service`, since
retired; see the row above).

**`meteoedge.service` (the live trading bot) is deliberately never capped**
— it is the one process that must not be killed under memory pressure.

**Measurement caveat.** The archive/capture-forecasts/resolve-outcomes (4G)
and health-report (3G) figures reuse the PM's own originally-specified
values from issue #1550's first version, not numbers freshly re-measured
this session — this development environment has no access to the
production host or to systemd at all (Windows, no WSL distro with systemd),
so `systemctl show <unit> -p MemoryPeak` / journald's "memory peak" line
could not be read locally. **Operator action item:** after deploying, check
`systemctl show <unit> -p MemoryPeak` for each of the four units after their
first real run under the new caps, and tighten/loosen the cap if the
measured peak isn't comfortably (~2x) below it.

### Nightly restart stopgap for the memory leak (issue #1599)

`meteoedge.service` leaks ~57-68 MB/hour (10.9 GB after 7.4 days before
#1593/#1594; 4.54 GB after 65h after #1593/#1594 — that fix removed a real
inefficiency but **not** the leak; root cause still unknown, pending a live
`py-spy`/`memray` profiler run). Left alone it reaches the host's 15 GB
limit in ~9-10 days and the kernel OOM-killer picks it at a random moment.

**This is a stopgap, not the fix** — remove `meteoedge-nightly-restart.*`
and the `MemoryHigh`/`MemoryMax` caps below once the leak's root cause is
found and fixed (track on issue #1599).

- `meteoedge-nightly-restart.timer` fires `meteoedge-nightly-restart.service`
  daily at **03:30 UTC** (`Persistent=false` — a missed fire due to downtime
  is not made up; tomorrow's fire is enough).
- The service (`Type=oneshot`) runs `src.scripts.nightly_restart_guard`,
  which **skips the restart (exits 0, logs why) rather than risk
  interrupting a live order** if either is true, read from the exact same
  sources the bot itself uses so this can never disagree with it:
  - `FAV_PILOT_MODE` (DB-backed live config) is `live` — the only favourite-
    pilot mode that places a real order (issue #1554). `off`/`paper` never
    block the restart.
  - At least one station currently has `yes_enabled`/`no_enabled=True` —
    the `station_overrides` DB row (or, absent a row, the `SHADOW_STATIONS`/
    `SHADOW_STATIONS_YES`/`SHADOW_STATIONS_NO` env vars), the same per-station
    lookup `src/strategy/scanner.py` performs each poll and the same
    mechanism `src/scripts/halt_live_trading.py` uses to turn live trading
    off for every station at once. There is no separate "live weather
    trading" flag.
  - An existing open position is deliberately **not** part of this check —
    `run.py`'s own startup ("`[startup] recovered N open position(s) from
    DB`") already recovers one safely across a restart; the risk here is an
    order actively in flight, not one already resting in the DB.
  - When neither blocks it, it runs
    `sudo -n /usr/bin/systemctl restart meteoedge.service` (see "Sudoers
    drop-in" below — `p0k5` otherwise has no root sudo beyond
    `/sbin/reboot`, same as `scripts/connectivity_watchdog.py`).
- Unit-tested in `src/tests/test_nightly_restart_guard.py`
  (`restart_allowed()`/`favourite_pilot_live_enabled()`/
  `live_weather_trading_enabled()`/`main()`, including a test pinning the
  exact `RESTART_COMMAND` argv).
- Does **not** produce false WARNs in the daily health report: a
  `systemctl restart` is a manual stop+start, never a systemd `Restart=`
  trigger, so it does not increment the `NRestarts` the Services section
  alarms on (`UNIT_RESTART_WARN` in `daily_health_report.py`); the restart
  itself takes seconds, well under the 20-minute Bot Pulse gap threshold.
  See `src/tests/test_health_report_services.py::
  test_nightly_restart_does_not_flag_services_warn` and
  `src/tests/test_daily_health_report.py::TestBuildBotHealth::
  test_nightly_restart_gap_does_not_warn`.

**Sudoers drop-in (owner, one-time, manual — not scripted).** `p0k5` runs
the oneshot itself unprivileged, same as every other timer-driven script in
this repo; only the actual restart needs root. Grant exactly that command,
nothing broader, following the same pattern as
`docs/DEPLOY_CONNECTIVITY_WATCHDOG.md`'s reboot sudoers entry:

```bash
sudo visudo -f /etc/sudoers.d/meteoedge-restart
```

Add exactly this line (no wildcards beyond the single command):

```
p0k5 ALL=(root) NOPASSWD: /usr/bin/systemctl restart meteoedge.service
```

`visudo -f` already validates syntax on save. Then lock down permissions and
re-validate explicitly:

```bash
sudo chmod 0440 /etc/sudoers.d/meteoedge-restart
sudo visudo -cf /etc/sudoers.d/meteoedge-restart
sudo -l -U p0k5   # expect: (root) NOPASSWD: /usr/bin/systemctl restart meteoedge.service
```

Confirm `p0k5` can run exactly this command without a password, and nothing
broader is permitted:

```bash
sudo -u p0k5 sudo -n /usr/bin/systemctl restart meteoedge.service  # should run without prompting
sudo -u p0k5 sudo -n /usr/bin/systemctl stop meteoedge.service     # should FAIL (not permitted)
```

**Install (owner-run, sudo required):**
```bash
sudo cp deploy/systemd/meteoedge-nightly-restart.* /etc/systemd/system/
sudo cp deploy/systemd/meteoedge.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now meteoedge-nightly-restart.timer
sudo systemctl restart meteoedge.service   # apply the new MemoryHigh/MemoryMax caps
```

**Post-deploy manual validation (owner, do once after the sudoers entry is
in place):**
```bash
sudo -u p0k5 /home/p0k5/MeteoEdge/.venv/bin/python -m src.scripts.nightly_restart_guard \
  --db /home/p0k5/MeteoEdge/data/meteoedge.db --dry-run   # confirm the skip/allow decision logs correctly, no sudo prompt
sudo systemctl start meteoedge-nightly-restart.service    # run it for real, once, outside the 03:30 window
sudo journalctl -u meteoedge-nightly-restart.service -n 20  # confirm "restarted meteoedge.service" (or a logged skip reason) with no permission error
systemctl show meteoedge.service -p NRestarts              # re-check after a few nights (see judgment-call note above) that this hasn't climbed by ~1/night
```

### Per-poll RSS/uptime log line (issues #1605, #1607)

A 30-min `memray` capture of the live process found the leak above is not an
object leak -- it's glibc heap fragmentation from `fetch()` building a brand
new `httpx.Client` (and TLS context, loading the whole CA bundle) on every
single HTTP request (87% of all allocations). `src/http_client.py::fetch()`
and `src/data/polymarket.py::fetch_books_batch()` now reuse one long-lived
`httpx.Client` per thread (`threading.local()`) instead.

A second, separate mechanism (issue #1607) was found after #1605 landed: RSS
still grew in bursty single-poll steps. `src/http_client.py::cached_fetch_json()`
keys its in-memory `_json_cache` by URL and never evicted it -- cursor-paginated
callers (Polymarket's `/markets/keyset`, walked via `after_cursor`) build a new
URL on every page as the cursor changes between polls, so a whole parsed page
was retained forever for every cursor ever seen. The cache now evicts entries
expired longer than a stale grace period (`CACHE_STALE_GRACE_MINUTES` -- the
existing "serve stale on fetch error" behaviour still works inside it) on
every write, and enforces a hard cap (`CACHE_MAX_ENTRIES`), evicting the
oldest-expiring entries first. Both constants were tightened on 2026-12-29:
the original defaults (grace 1h, cap 500) still let the cache plateau at
~1-2 GB (one market page is ~3-5 MB parsed, cursor URLs change on most
refreshes). `CACHE_STALE_GRACE_MINUTES` is now 2x the 5-min market-list TTL,
and `CACHE_MAX_ENTRIES` is sized for ~3 pagination walks' worth of market
pages plus NWS/Open-Meteo's stable-URL entries -- see the constants'
docstrings in `src/http_client.py` for the exact current values and the math
behind them.

Each `poll_once()` (`src/scripts/run.py`) ends by logging one INFO line:

```
[run] RSS=123.4MB uptime=5678s json_cache_entries=42
```

`RSS`/`uptime` are read from `/proc/self/status`'s `VmRSS`; `json_cache_entries`
is `src/http_client.py::json_cache_size()`, the live entry count of
`_json_cache`. The line never raises (logs nothing if `/proc` is unreadable).
This is the only proof these fixes work -- a single-threaded isolated repro
did not reproduce the #1605 fragmentation, so **compare this log's trend over
24-48h post-deploy** against the pre-#1605 ~60-75 MB/hour RSS baseline, and
confirm `json_cache_entries` stays well under `CACHE_MAX_ENTRIES` rather than
climbing with every cursor-paginated page ever seen, not a unit test:

```bash
journalctl -u meteoedge.service --since "-24h" | grep -oP 'RSS=\K[0-9.]+(?=MB)'
journalctl -u meteoedge.service --since "-24h" | grep -oP 'json_cache_entries=\K[0-9]+'
```

### Systemd Units

#### meteoedge.service
Runs the main polling loop in live or paper trading mode.

```ini
[Unit]
Description=MeteoEdge live trading bot
After=network-online.target
Wants=network-online.target
# persistent trading process: never give up after transient outages; crash loops are surfaced by the daily health report Services section (restarts > 5)
StartLimitIntervalSec=0

[Service]
Type=simple
User=p0k5
WorkingDirectory=/home/p0k5/MeteoEdge
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/home/p0k5/MeteoEdge/.env
ExecStart=/home/p0k5/MeteoEdge/.venv/bin/python -u -m src.scripts.run --live
Restart=always
RestartSec=10s
MemoryHigh=6G
MemoryMax=8G
StandardOutput=append:/home/p0k5/MeteoEdge/logs/bot.log
StandardError=append:/home/p0k5/MeteoEdge/logs/bot.log

[Install]
WantedBy=multi-user.target
```

**Key settings:**
- **User**: p0k5 (change to match your deployment user)
- **WorkingDirectory**: /home/p0k5/MeteoEdge (change to match your install path)
- **EnvironmentFile**: Points to `.env` for credentials and configuration
- **ExecStart**: Runs with `--live` for real trading (change to `--paper` for simulation)
- **Restart**: Always restarts (10-second delay); never gives up (`StartLimitIntervalSec=0`, explicit, issue #1384) -- see "Restart policy audit"
- **MemoryHigh=6G / MemoryMax=8G** (issue #1599, defence-in-depth for the memory leak above): `MemoryHigh` throttles and applies reclaim pressure past 6G; `MemoryMax` is the 8G hard cap -- `Restart=always` above already brings the process back if it's ever hit. With the nightly restart in place, neither should ever be reached in practice.
- **Logging**: Appends to `/home/p0k5/MeteoEdge/logs/bot.log`

**Operational commands:**
```bash
# Start the service
sudo systemctl start meteoedge.service

# Stop the service
sudo systemctl stop meteoedge.service

# Check status
sudo systemctl status meteoedge.service

# View logs in real time
sudo journalctl -u meteoedge.service -f

# Or view the appended log file
tail -f /home/p0k5/MeteoEdge/logs/bot.log
```

#### The dashboard — served by meteoedge.service, no unit of its own

`src/scripts/run.py:930` calls `start_dashboard()`, which serves :8000 from a
background thread inside the bot process. There is no `meteoedge-dashboard.service`
and no standalone launcher.

There deliberately isn't one. `start_dashboard()` spawns a `daemon=True` thread and
returns — correct when called from inside a long-running process, useless as an
entrypoint, because the process then exits immediately and the daemon thread dies
with it. A `run_dashboard.py` that did exactly that shipped as
`meteoedge-dashboard.service` with `Restart=always`, so systemd retried a process
that exited 0 roughly every ten seconds: **~78,000 restarts over nine days**,
never serving a request, and invisible because the bot was serving :8000 anyway.

`install.sh` removes the unit from any host that still has it.

**Access the dashboard:**
- Navigate to `http://<machine-ip>:8000` on the same network
- Shows live positions, cash balance, mark-to-market P&L, and trading statistics
- Its lifecycle is the bot's: `systemctl restart meteoedge.service` restarts both,
  and `journalctl -u meteoedge.service -f` carries its log

### Restart policy audit (issue #1384)

Follow-up to the #944 incident (`Restart=always` on a process that exited 0, ~78,000 restarts).
Audited every unit in `deploy/systemd/`:

| Units | Type | Restart | Verdict |
|---|---|---|---|
| `meteoedge`, `meteoedge-copy-signals` | simple (persistent) | `always`, `RestartSec=10s` | Intentional. `StartLimitIntervalSec=0` declared explicitly (never give up) |
| `cryptoedge` | simple (persistent) | `always`, `RestartSec=15s` | Intentional. `StartLimitIntervalSec=0` declared explicitly (never give up) |
| every other `.service` (archive, capture-forecasts, copy-health, copy-live-settle, copy-screening, copy-settle, cryptoedge-resolve, health-report, purge-retention, resolve-outcomes, rotate-logs, settle) | oneshot, timer-driven | none (default `no`) | Correct. Must stay without `Restart=` |

Persistent units deliberately never enter `failed` from restart rate: they declare
`StartLimitIntervalSec=0` so a transient outage (network/API/DNS) cannot leave the live
trading bot dead with open positions and the risk guards not running. A crash loop
therefore restarts forever every `RestartSec`; it is visible as restarts > 5 in the
Services section of the daily health report and via `systemctl show <unit> -p NRestarts`.
The #944 failure mode (a non-persistent unit restarted forever) is prevented by the
test below, not by a start limit.

Check on the host: `systemctl show <unit> -p Restart,RestartUSec,StartLimitIntervalUSec,NRestarts`.

`src/tests/test_systemd_restart_policy.py` parses every unit and fails if a oneshot or
timer-driven service sets `Restart=always|on-success`, if `Restart=always` appears on a
unit not in its `PERSISTENT_UNITS` allowlist, or if a persistent unit loses its
`RestartSec`/explicit `StartLimitIntervalSec`.

#### meteoedge-copy-signals.service
Runs the copy-trading signal detection loop as a **persistent process** (continuous, not scheduled). Detects new trades from followed wallets, decides execute-or-skip per the exposure and market-state rules (epic #1101, story B3), and maintains the copy-trading signal log.

```ini
[Unit]
Description=MeteoEdge copy-signal detection loop
After=network-online.target
Wants=network-online.target
# persistent trading process: never give up after transient outages; crash loops are surfaced by the daily health report Services section (restarts > 5)
StartLimitIntervalSec=0

[Service]
Type=simple
User=p0k5
WorkingDirectory=/home/p0k5/MeteoEdge
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/home/p0k5/MeteoEdge/.env
ExecStart=/home/p0k5/MeteoEdge/.venv/bin/python -u -m src.scripts.copy_signal_loop
Restart=always
RestartSec=10s
StandardOutput=append:/home/p0k5/MeteoEdge/logs/copy_signals.log
StandardError=append:/home/p0k5/MeteoEdge/logs/copy_signals.log

[Install]
WantedBy=multi-user.target
```

**Key settings:**
- **Type**: `simple` — continuous process, not scheduled. Runs continuously once started, unlike the timer-based oneshot services.
- **Restart**: Always restarts (10-second delay) with the same start limit as `meteoedge.service` (issue #1384).
- **Polling interval**: Reads `COPY_SIGNAL_POLL_INTERVAL_SECONDS` from live config (default 300s / 5 minutes) each cycle. Configurable via dashboard config tab.
- **Kill switch**: `COPY_TRADING_ENABLED` (live-read each cycle, not just at startup) — operator can disable without stopping the service. When `False` (default), cycles run silently with no signals executed; when `True`, actively detects and executes trades within exposure limits.
- **Realized-P&L circuit breaker** (issue #1139): checked every cycle, same place as the kill switch. `COPY_DAILY_LOSS_LIMIT_USD` blocks new signal execution for the rest of the UTC day once today's realized copy-trading P&L is `<= -this value`; `COPY_DRAWDOWN_STOP_PCT` blocks it until manually cleared once cumulative realized P&L is a drawdown of at least this fraction of `COPY_TRADING_CAPITAL_USD`. Both are DB-derived (`Database.get_copy_realized_pnl_total[_for_date]`), not in-memory, so they survive a service restart. Unlike the kill switch, a tripped breaker never stops the loop from *detecting* and logging signals — it only blocks execution, and never affects settlement (`copy_settle.py`). Both keys are live-editable via the dashboard config tab (`copy_trading` group).
- **Live drawdown baseline** (issue #1317): `COPY_LIVE_DRAWDOWN_SINCE` (ISO-8601 UTC timestamp, must include a timezone). Empty means every live loss counts toward the stop. A timestamp means only settled live trades on or after it count, so earlier losses are closed as a phase. A future timestamp is rejected on the config tab, since it would ignore all live losses. A value that fails to parse falls back to all-time, the stricter rule. Set it from the dashboard config tab (`copy_trading` group), or it takes effect on the next cycle without a restart.
- **LIVE realized-P&L circuit breaker** (issue #1175, epic I): the live-specific counterpart of the paper breaker above, scoped to `copy_live_positions` and `COPY_LIVE_CAPITAL_USD` instead — a losing streak on one side can never trip (or mask) the other. Checked once per cycle, only while `COPY_LIVE_TRADING_ENABLED` is `True` and the exposure sanity check passes (`src/risk/copy_risk_manager.py::allow_live_copy_signal`). Two keys, **not documented anywhere else in this file before issue #1300**:
  - `COPY_LIVE_DAILY_LOSS_LIMIT_USD` — blocks new live execution for the rest of the UTC day once today's realized live P&L is `<= -this value`. Auto-clears at the next UTC midnight; no manual action needed or possible for this one (it has a natural daily reset).
  - `COPY_LIVE_DRAWDOWN_STOP_PCT` — blocks new live execution once cumulative realized live P&L (since `COPY_LIVE_DRAWDOWN_SINCE`, or all-time if unset) is a drawdown of at least this fraction of `COPY_LIVE_CAPITAL_USD`. This one does **not** auto-clear — a blocked breaker blocks the very trades that would let realized P&L recover, so it is a one-way door until an operator intervenes (see "Manual clear runbook" below).

  Both keys are live-editable via the dashboard config tab (`copy_trading` group), same mechanism as the paper limits.

  **The trip itself is persisted** (issue #1348, `bot_config` key `COPY_LIVE_BREAKER_TRIP_STATE`), not purely re-derived every call: once either limit trips, the breaker stays tripped for the rest of the UTC day even if a later settlement would otherwise have pulled the day's P&L back above the limit (no flicker). It auto-clears and re-evaluates fresh at the next UTC day boundary — except the drawdown breaker, which (per above) only clears that persisted flag, not the underlying all-time loss, so it will immediately re-trip on the new day if the cumulative figure is still bad. The current trip state (tripped/not, reason, since when) is visible on the dashboard's Copy · Live tab without reading the database, and every rejected live attempt is also recorded per-row in `copy_live_positions.rejected_reason`.

  **Fails closed without capital (issue #1300).** While `COPY_LIVE_TRADING_ENABLED` is `True`, if `COPY_LIVE_CAPITAL_USD` is `<= 0` — its own safety default — live execution is refused outright (`live_circuit_breaker_no_capital`, shown as "COPY_LIVE_CAPITAL_USD is not configured (<= 0) -- set it and restart" on the Activity Feed) rather than silently skipping the drawdown check the way it used to. This reason is never persisted as a trip (there is nothing to manually clear for it) — it clears itself the instant an operator sets real capital and restarts the service.

  **`COPY_LIVE_CAPITAL_USD` is env-only and deploy-critical.** Unlike every other key in this section, it is a module constant read once from the environment at process start (`src/config.py`), not a `bot_config` row — it is deliberately **not** on the dashboard config tab (capital is meant to be a deliberate restart, not a live-editable value). A deploy that drops or loses this env var used to silently disarm the drawdown stop (the old `if COPY_LIVE_CAPITAL_USD > 0:` guard just skipped the check); as of issue #1300 it instead fails closed per the paragraph above. Still, confirm `COPY_LIVE_CAPITAL_USD` is actually set to the intended value after any deploy that touches the live copy-trading service's environment — a missing var degrades to "live trading refused," not "live trading at full exposure," but it is still a service that silently stopped doing its job.

  **Manual clear runbook** — only the drawdown breaker needs this (the daily-loss one rolls over on its own at UTC midnight):
  1. Confirm `COPY_LIVE_TRADING_ENABLED` and `COPY_LIVE_CAPITAL_USD` are both set as intended (see the env-only note above) — a reset with capital still misconfigured will immediately re-trip as `live_circuit_breaker_no_capital` instead.
  2. Review the situation: the Copy · Live tab's banner shows the current trip's reason and when it tripped; the Activity Feed shows the per-attempt `rejected_reason` history.
  3. Click **Reset** on the Copy · Live tab (or `POST /api/copy-trading/live-breaker/reset`). This clears the persisted trip immediately, independent of the UTC day boundary, and moves the drawdown's measurement baseline forward to the moment of the clear — pre-clear `copy_live_positions` rows are never read for writing or modified; the clear only changes what counts toward a *future* drawdown trip, it never erases history.
  4. The reset is logged at `warning` in the service's own log (fact, timestamp, the reason it had tripped for, and the cumulative P&L figure at the moment of the clear) — this log line is the audit trail for this single-operator system; there is no separate `bot_config` or DB row to inspect.
  5. The very next `copy_signal_loop.py` cycle re-evaluates fresh. If the underlying situation genuinely hasn't improved, it can legitimately re-trip right away — that is a fresh assessment, not a bug.
- **Logging**: Appends to `/home/p0k5/MeteoEdge/logs/copy_signals.log`. Signal detection, execution, skips, and errors all logged here.

**Operational commands:**
```bash
# Check status
sudo systemctl status meteoedge-copy-signals.service

# View logs in real time
sudo journalctl -u meteoedge-copy-signals.service -f

# Or view the appended log file
tail -f /home/p0k5/MeteoEdge/logs/copy_signals.log

# Disable copy-trading (soft stop — service keeps running)
# Via the dashboard: Settings → Config → COPY_TRADING_ENABLED = false

# Hard stop the service (no new signals detected)
sudo systemctl stop meteoedge-copy-signals.service

# Restart the service
sudo systemctl restart meteoedge-copy-signals.service
```

**Safe defaults:**
- `COPY_TRADING_ENABLED` defaults to `False` — **the service is safe to leave running indefinitely** before an operator deliberately opts in via the dashboard. Cycles run and log normally; no trades execute.
- `COPY_SIGNAL_POLL_INTERVAL_SECONDS` defaults to 300s (5 minutes). No polling storms; a single detect-decide-execute cycle is expected to complete in seconds.

#### meteoedge-settle.service
One-shot service that runs daily settlement (updates DB with market outcomes, calculates final P&L). Triggered by meteoedge-settle.timer.

```ini
[Unit]
Description=MeteoEdge daily settlement
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=p0k5
WorkingDirectory=/home/p0k5/MeteoEdge
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/home/p0k5/MeteoEdge/.env
ExecStart=/home/p0k5/MeteoEdge/.venv/bin/python -u -m src.scripts.settle
StandardOutput=append:/home/p0k5/MeteoEdge/logs/settle.log
StandardError=append:/home/p0k5/MeteoEdge/logs/settle.log
```

#### meteoedge-settle.timer
Systemd timer that runs the settlement service every day at 12:00 UTC (typically ~9 hours after US markets close, allowing NWS Daily Climate Reports to publish).

```ini
[Unit]
Description=Run MeteoEdge settlement daily at 12:00 UTC

[Timer]
OnCalendar=*-*-* 12:00:00 UTC
AccuracySec=1m
Persistent=true

[Install]
WantedBy=timers.target
```

**Operational commands:**
```bash
# Check next scheduled run
sudo systemctl list-timers meteoedge-settle.timer

# Manually trigger settlement (useful for re-settling a past date)
sudo systemctl start meteoedge-settle.service

# View settlement logs
sudo journalctl -u meteoedge-settle.service -f
```

#### meteoedge-prob-cap-report.service / meteoedge-prob-cap-report.timer — RETIRED (issue #1550)

This unit ran `scripts/prob_cap_shadow_report.py` daily at 12:30 UTC, the
self-gating shadow report for the `MODEL_PROB_CAP` decision tracked by issues
#551/#570. That decision was closed on 2026-11-10 (cap=0.97, adopted via
#1490), nothing downstream ever consumed the report's output, and the user
disabled the timer on the host on 2026-12-05. Issue #1550 deleted the script,
its tests, and the `meteoedge-prob-cap-report.{service,timer}` unit files,
and removed them from `deploy/systemd/install.sh`.

If the unit is still installed on a host from before this change, clean it up:
```bash
sudo systemctl disable --now meteoedge-prob-cap-report.timer
sudo rm -f /etc/systemd/system/meteoedge-prob-cap-report.{service,timer}
sudo systemctl daemon-reload
```

Historical `logs/reports/prob_cap_shadow_*.md` files on the host, and the
committed `backtest_results/prob_cap_shadow_*.md` decision-evidence report,
are unaffected and kept as a historical record.

#### meteoedge-resolve-outcomes.service / meteoedge-resolve-outcomes.timer

One-shot service, run daily at **13:00 UTC** (after `meteoedge-settle.timer` at
12:00 UTC) by `meteoedge-resolve-outcomes.timer`. Runs
`src/scripts/resolve_bracket_outcomes.py` — the outcome-resolution dry run
(issue #850) with the ground-truth quality checks (issue #870).

```ini
[Unit]
Description=MeteoEdge bracket-outcome resolution + Gamma cache warm (issues #850 / #870 / #861)
After=network-online.target meteoedge-settle.service
Wants=network-online.target

[Service]
Type=oneshot
User=p0k5
WorkingDirectory=/home/p0k5/MeteoEdge
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/home/p0k5/MeteoEdge/.env
ExecStart=/home/p0k5/MeteoEdge/.venv/bin/python -u -m src.scripts.resolve_bracket_outcomes --out logs/reports
MemoryMax=4G
Nice=10
StandardOutput=append:/home/p0k5/MeteoEdge/logs/resolve_outcomes.log
StandardError=append:/home/p0k5/MeteoEdge/logs/resolve_outcomes.log
```

```ini
[Unit]
Description=Run MeteoEdge bracket-outcome resolution daily at 13:00 UTC (after settlement)

[Timer]
OnCalendar=*-*-* 13:00:00 UTC
AccuracySec=1m
Persistent=true

[Install]
WantedBy=timers.target
```

**Why it runs on a timer — the Gamma cache is the point.** Polymarket's official
on-chain resolution is the authoritative ground truth (#860), and a
Gamma-resolved bracket **never consults the bracket-interval logic**, so it is
immune to the boundary-convention bug in #861. A METAR-resolved bracket is not.
The difference is large and measured:

| Run | Gamma share | Boundary collisions |
|---|---|---|
| 2026-07-26 (warm cache) | 95% | 5 / 300 station-days |
| 2026-07-28 (`--no-network`, cold cache) | 12% | **70 / 105 station-days** |

Running daily keeps the cache ahead of the accruing population (~290 brackets/day
at 11 brackets × ~26 station-days), so #822's M3 gate is scored on
Gamma-dominated truth by default rather than by remembering to warm it first.
It also amortises the fetch: a cold-cache Pass 2 near the M3 date would be
several thousand sequential HTTP requests in one run.

There is **no data-loss window** — a settled market's outcome never changes, so
a ticker fetched late resolves identically, and the cache is permanent for that
reason. `BRACKET_EVAL_RETAIN_DAYS` is 90, so nothing ages out of
`logs/bracket_evals.*.jsonl` before M3 either. This timer is about cache warmth
and daily monitoring, not about catching a closing window.

**What it does:**
- **Read-only.** Opens `meteoedge.db` `mode=ro`, writes only a markdown report
  plus the Gamma cache at `logs/gamma_resolution_cache.json`. Never touches
  trading config, the model, or any table.
- Self-gating: with no `logs/bracket_evals.*.jsonl` and no database it logs one
  line and exits 0 — safe to install from day one.
- Writes `logs/reports/bracket_outcome_resolution_dryrun_<date>.md`. Note
  `--out logs/reports`, **not** the default `backtest_results/` — otherwise a
  dated report accumulates in the repo every day.
- Doubles as daily monitoring: the report carries the multi-YES collision counts
  split `boundary` (#861) vs `disjoint` (#867), the Gamma-vs-METAR disagreement
  rate, zero-YES station-days, and ladder completeness. Watch for ladder
  completeness slipping off 11/11 or the disagreement rate moving.
- Failure-tolerant: a per-ticker Gamma fetch error degrades that bracket to
  METAR and never aborts the run, so a bad night costs one day of warming.
- Markets that have not resolved decisively are deliberately **not** cached, so
  they are retried on the next run. This leaves a small permanent retry tail for
  anything that never settles — expected, and bounded at this scale.

**Operational commands:**
```bash
# Check next scheduled run
sudo systemctl list-timers meteoedge-resolve-outcomes.timer

# Manually trigger a run (e.g. to warm the cache immediately)
sudo systemctl start meteoedge-resolve-outcomes.service

# Or run directly, cache-only with zero HTTP requests
python -m src.scripts.resolve_bracket_outcomes --no-network --out logs/reports

# View logs
sudo journalctl -u meteoedge-resolve-outcomes.service -f
tail -f logs/resolve_outcomes.log

# Confirm the cache is growing
python -c "import json; print(len(json.load(open('logs/gamma_resolution_cache.json'))))"
```

#### meteoedge-health-report.service / meteoedge-health-report.timer

One-shot service, run daily at **14:00 UTC** (after settlement at 12:00 and
resolve-outcomes at 13:00) by
`meteoedge-health-report.timer`. Runs `src/scripts/daily_health_report.py`,
which queries the database for bot health, per-table write liveness, trading
activity, data pipeline status, guardrail events, M3 station-day accrual,
EMOS shadow progress, and open blocker status, then emails a plain-text
summary via the existing SMTP infrastructure (`src/monitoring/alerts.py`).

```ini
[Unit]
Description=MeteoEdge daily health report email
After=network-online.target meteoedge-settle.service meteoedge-resolve-outcomes.service
Wants=network-online.target

[Service]
Type=oneshot
User=p0k5
WorkingDirectory=/home/p0k5/MeteoEdge
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/home/p0k5/MeteoEdge/.env
ExecStart=/home/p0k5/MeteoEdge/.venv/bin/python -u -m src.scripts.daily_health_report
MemoryMax=3G
Nice=10
StandardOutput=append:/home/p0k5/MeteoEdge/logs/health_report.log
StandardError=append:/home/p0k5/MeteoEdge/logs/health_report.log
```

```ini
[Unit]
Description=Run MeteoEdge daily health report at 14:00 UTC (after all daily pipelines)

[Timer]
OnCalendar=*-*-* 14:00:00 UTC
AccuracySec=1m
Persistent=true

[Install]
WantedBy=timers.target
```

**What it does:**
- Read-only. Queries `data/meteoedge.db` for health metrics across `trades`,
  `scan_decisions`, `observations`, `model_forecast_log`, `settlements`,
  `guardrail_events`, `open_positions`, `emos_crps_log`, and
  `emos_calibration` tables. Never writes.
- Sends a plain-text email to `andre.freixo.santos@gmail.com` via Gmail SMTP
  (configured in `.env` as `SMTP_USER` / `SMTP_PASS`). If SMTP is not
  configured, logs a warning and exits 0.
- Emails a structured report with sections for Services, Scheduled Jobs,
  Connectivity Watchdog, Bot Pulse, Table Liveness, Trading, Data Pipeline,
  EMOS Status, Errors/silent failures, Log WARNING/ERROR classes, the #1507
  package-test tracker, Real order book (H4 zone), the H4 Favourite Rule
  Forward Test, the favourite pilot, and a one-line Verdict. The Guardrails
  counter section, the M3 Progress section, the 2026-10-11 entry-gate
  widening experiment's impact tracker, and the per-station shadow-PnL
  breakdowns were all removed in issue #1581 (closed/superseded features;
  station-level ROI does not persist out of sample).
- **Table Liveness (issue #1237):** asserts `poll_runs`, `candidates`,
  `scan_decisions`, `observations`, and `model_forecast_log` have each
  received a write within their expected cadence (`TABLE_LIVENESS_SPECS` in
  the script), and WARNs naming the table and the age of its newest row if
  not. This is a generic fix for the class of bug where `scan_decisions`
  stopped receiving writes for a month and every other section — which reads
  a *value* from a table, never asks whether the table is still *live* —
  kept reporting as if nothing were wrong. `copy_live_positions` and
  `risk_state` are deliberately excluded (`TABLE_LIVENESS_QUIET_OK`): both
  legitimately sit empty for long stretches and are not swept.

**Operational commands:**
```bash
# Check next scheduled run
sudo systemctl list-timers meteoedge-health-report.timer

# Manually trigger a run (sends a real email)
sudo systemctl start meteoedge-health-report.service

# Dry-run locally (prints to stdout, no email)
python -m src.scripts.daily_health_report --dry-run

# View logs
sudo journalctl -u meteoedge-health-report.service -f
tail -f logs/health_report.log
```

**Services section of the health report (issue #944, trimmed in #1581):** the
first section of the report asks systemd about unit health, so a
crash-looping or dead unit can no longer leave every other line green. For
each `.service`/`.timer` in `deploy/systemd/` it runs `systemctl show` and
prints a line **only** for a unit that is `failed`, in `auto-restart`, or has
`NRestarts` above `UNIT_RESTART_WARN` (5) -- a high restart count alarms
regardless of the unit's state at sampling time -- plus one summary line
("N unit(s) OK") for everything healthy; it used to print one line per
managed unit unconditionally (20 lines of "OK" most days). Units shipped in
the repo but not installed on the host are skipped. It also lists
`systemctl list-units 'meteoedge*' --all` and flags any unit on the host that
is absent from `deploy/systemd/` (unmanaged). Warnings are folded into the
Verdict line. This needs `systemctl` on the host and the `deploy/systemd/`
directory beside the code; if either is missing or `systemctl` fails, the
section prints `(unavailable -- systemctl query error)` and the verdict adds
"partial data only" instead of crashing the report.

**Log WARNING/ERROR classes section of the health report (issue #1385,
follow-up to #913):** counts WARNING/ERROR/CRITICAL lines from `logs/*.log`
(plus `*.log.1`, the newest rotation, by name) over the last 24h per
`[logger]` + normalized message class, and labels each class `NEW` (absent from
the prior 7 days), `SPIKE` (>= 3x the prior 7-day daily average) or `STEADY`;
classes under 3 occurrences are always `STEADY`. Normalization (see
`src/data/log_error_classes.py`) collapses URLs, `0x...`/long hex ids,
UUIDs, paths and numbers, so "timeout after 12ms" and "timeout after 40ms" are
one class. INFO (e.g. httpx) is ignored. Any `NEW`/`SPIKE` class adds a WARN to
the Verdict; no new alerting channel.
- Runtime is bounded: each file is read backwards from its end and scanning
  stops at the first line older than 8 days; hard caps of 1,000,000 lines /
  256 MiB per file, with a "scan capped" note in the section if hit. Expect well
  under a few seconds even for multi-GB logs.
- Timestamps: UTC since #1312 (2026-10-14). Older lines are host-local (WEST,
  UTC+1): lines dated before 2026-10-14 are shifted back 1h; the switch day
  itself is read as UTC, so at most a 1h error at a window edge, on the boundary
  day only. Unparseable records are skipped and counted.
- Check without emailing: `python -m src.scripts.daily_health_report --dry-run`.

**Scheduled Jobs section of the health report (issue #1422, expanded in
#1581):** a heartbeat for every managed timer-driven job (`SCHEDULED_JOB_INTERVALS_S`
in the script): `meteoedge-archive`, `-capture-forecasts`, `-resolve-outcomes`,
`-settle`, `-health-report`, `-rotate-logs`, `-purge-retention`, and
`cryptoedge-resolve`. Per job it prints the last trigger (UTC, from
`systemctl show <job>.timer -p LastTriggerUSec`), age, and the last `Result`
of `<job>.service`, with marks `[OVERDUE]` (age above `JOB_OVERDUE_FACTOR` =
2x the interval in `SCHEDULED_JOB_INTERVALS_S`), `[FAILED]` (non-`success`
result or non-zero exit), `[INACTIVE]` (timer not active) and `[NEVER RUN]`
(installed, active, but has never fired -- a WARN since #1581: every job
here is a long-established production timer, so "never run" is itself the
anomaly). Any mark folds into the Verdict as WARN. A job whose timer is not
installed on the host prints "timer not installed" and never warns -- that
legitimately happens on a dev box. If `systemctl` fails the section is
`(unavailable ...)`/UNKNOWN. The interval table must be updated together with
the `OnCalendar`/`OnUnitActiveSec` of the timer file;
`src/tests/test_health_report_job_heartbeat.py` fails on drift. Check with
`python -m src.scripts.daily_health_report --dry-run`: healthy means every
job shows a recent `last=` with `result=success` and no marks.

**EMOS Status section of the health report (issue #1495, compressed in
#1581):** two lines -- promoted-city count + refresh status (WARN names any
stale `emos_primary` city), then shadow vs legacy CRPS. The former "Top 5 by
samples" per-city list is dropped.

**#1507 Package Test Status section of the health report (issue #1521):**
progress toward the n=150 futility checkpoint and n=400 final decision,
then overall / by-side / emos_primary-promoted-vs-rest breakdowns and the
#1543 true-market-date split, all since `ISSUE_1507_T0`. The former
`[FUTILITY CHECK DUE]` marker (issue #1581) is removed outright rather than
fixed: it kept showing at 351/150 for weeks because this module has no
signal for "a human already ran the futility check", only for "n has
reached it" -- the plain `n/N` counts are the marker now.

**Real order book (H4 zone) section of the health report (issue #1581):**
placed directly before the H4 Favourite Rule Forward Test section. #1545's
forward test has only ever been scored against Gamma's displayed/mid price
(see that section's own added note, "priced at displayed/mid price -- see
Real order book section"); #1579/#1580 started capturing real top-5
order-book levels (`*_ask_levels`/`*_bid_levels`, `*_book_status`
'ok'/'empty'/'error') for brackets displayed in 75-99c. This section reads
only today's (UTC) and the trailing-7-day `logs/snapshots.*.jsonl[.gz]`
files via its own streaming, file-level-date-pruned reader (memory-bounded
like `favourite_rule_eval.load_snapshots`, but keeping the book fields that
module's own projection drops) and reports:
1. **Capture health (24h):** per-side `ok`/`empty`/`error`/`missing`
   `book_status` counts for rows displayed in 75-99c on either side. WARNs
   into the Verdict if `ok` is below 80% of in-zone row x side observations,
   or if not a single row has any book status at all (a silent capture
   outage).
2. **Spread (7d):** for in-zone, `book_status='ok'` sides, `(best ask x 100 -
   displayed price)` in cents -- median/mean/p75 by band (75-84/85-89/90-97/
   98-99) -- plus the share fillable at the displayed price.
3. **H4-R / H5 (pre-registered #1545, since 2026-12-14T19:09Z) -- issue
   #1584, replacing #1582's "H4 at real ask" sub-block above:** #1545's
   "Amendment 2026-12-14T19:09:07Z" registered two rules on the same
   Rule-A trigger (first-qualifying poll, displayed ask in 80-97c):
   **H4-R** prices it as a TAKER at the real best ask (excluding, as "not
   fillable", any trigger whose chosen side's book isn't `'ok'` or whose
   real ask is above 97c), reported for the primary 80-97c band and the
   secondary 90-97c (H4-D) band; **H5** prices it as a MAKER resting a bid
   at the displayed price (immediate fill if the real ask already clears
   it, otherwise filled at that price on the first later poll whose real
   ask goes STRICTLY below it, before settlement or the ticker's last
   poll, else unfilled -- no fee). Both reuse `favourite_rule_eval`'s
   `select_first_qualifying_entries`/`load_outcomes`/`clustered_bootstrap`/
   `fee_fraction` unchanged, via its own `evaluate_h4r_h5` (which owns its
   own full-population loader since T0_R -- a separate, longer window than
   this section's own trailing 7 days used by A.1/A.2 above). For each of
   H4-R (both bands) and H5 the section prints n resolved toward the
   1,000/2,000-market checkpoints, mean ROI / 95% CI / p5, and the
   `collecting` / `first read (descriptive)` / `ELIGIBLE` / `DROP` /
   `CONTINUE` status string (`favourite_rule_eval.h4r_h5_verdict`); H5 adds
   its fill rate and win-rate-filled-vs-unfilled (adverse selection) lines.
   The report's own bootstrap (2,000 resamples) is DISPLAY ONLY and labeled
   as such -- a human decision read must use the evaluator's own
   10,000-resample, seed-1545 run. `REAL_ASK_FIRST_READ_N` (the #1582
   sub-block's own threshold) is removed; nothing else used it.
Never writes anywhere, and never changes `favourite_rule_eval`'s own
outputs. Check with `python -m src.scripts.daily_health_report --dry-run`.

#### meteoedge-purge-retention.service / meteoedge-purge-retention.timer

One-shot service, run daily at **01:00 UTC** by
`meteoedge-purge-retention.timer`. Runs `src/scripts/purge_retention.py`,
which enforces the retention policy for the `candidates` and
`guardrail_events` tables (issue #699). Installed and enabled by
`deploy/systemd/install.sh` (issue #705). See [`candidates` and
`guardrail_events` retention policy](../OPERATIONS.md) in the root
`OPERATIONS.md` for the full retention-window and configuration details.

```ini
[Unit]
Description=MeteoEdge daily retention purge (candidates, guardrail_events)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=p0k5
WorkingDirectory=/home/p0k5/MeteoEdge
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/home/p0k5/MeteoEdge/.env
ExecStart=/home/p0k5/MeteoEdge/.venv/bin/python -u -m src.scripts.purge_retention
StandardOutput=append:/home/p0k5/MeteoEdge/logs/purge.log
StandardError=append:/home/p0k5/MeteoEdge/logs/purge.log
```

```ini
[Unit]
Description=Run MeteoEdge retention purge daily at 01:00 UTC

[Timer]
OnCalendar=*-*-* 01:00:00 UTC
AccuracySec=1m
Persistent=true

[Install]
WantedBy=timers.target
```

**Operational commands:**
```bash
# Check next scheduled run
sudo systemctl list-timers meteoedge-purge-retention.timer

# Manually trigger a run
sudo systemctl start meteoedge-purge-retention.service

# Or run directly without systemd (dry-run, no deletion)
python -m src.scripts.purge_retention --dry-run

# View logs
sudo journalctl -u meteoedge-purge-retention.service -f
tail -f logs/purge.log
```

#### meteoedge-copy-screening.service / meteoedge-copy-screening.timer

One-shot service, run daily at **03:00 UTC** by `meteoedge-copy-screening.timer`. Runs
`src/scripts/copy_wallet_screening`, which screens the Polymarket leaderboard for
profitable traders, persists results to `copy_wallet_candidates` table, and implements
the stability check required by copy-trading architecture (issue #1099, story 2).

```ini
[Unit]
Description=MeteoEdge copy-wallet screening (leaderboard scan)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=p0k5
WorkingDirectory=/home/p0k5/MeteoEdge
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/home/p0k5/MeteoEdge/.env
ExecStart=/home/p0k5/MeteoEdge/.venv/bin/python -u -m src.scripts.copy_wallet_screening --top 50
StandardOutput=append:/home/p0k5/MeteoEdge/logs/copy_screening.log
StandardError=append:/home/p0k5/MeteoEdge/logs/copy_screening.log
```

```ini
[Unit]
Description=Run MeteoEdge copy-wallet screening daily at 03:00 UTC

[Timer]
OnCalendar=*-*-* 03:00:00 UTC
AccuracySec=1m
Persistent=true

[Install]
WantedBy=timers.target
```

**Why 03:00 UTC:** Isolated from the 12:00–14:00 UTC settlement/report cluster
(settle at 12:00, resolve-outcomes at 13:00, health-report at 14:00) and the
00:05 purge-retention run at 01:00 UTC. No other timer occupies the
03:00 slot.

**Rate-limit decision — shared host isolation:** The copy-screening job calls both
`data-api.polymarket.com` and `gamma-api.polymarket.com`, both rate-limited by
`DomainRateLimiter` (`src/http_client.py:42-63`). That limiter is a process-local
singleton — running screening as a separate systemd process means its calls are
**not jointly throttled** with the live weather bot's own traffic on `gamma-api.polymarket.com`
(via `fetch_market_resolution`). v1 mitigation: `MAX_WALLETS_PER_RUN=50` caps
worst-case call volume per run, plus the isolated 03:00 UTC schedule. A cross-process
shared rate limiter is explicitly deferred — no incident has justified that
complexity yet; revisit if 429s / throttling are observed against either host.

**Run-time bound and timer overlap (issue #1114):** `MAX_RUN_SECONDS = 2 * 60 * 60`
(2 hours) in `src/scripts/copy_wallet_screening.py` is a wall-clock budget for one
run. It is checked before each wallet: once the budget is spent, the run stops
screening further wallets, keeps every `copy_wallet_candidates` row it has already
persisted, logs a warning with how many wallets were left unscreened, and exits 0.
Worst-case overshoot is the duration of the wallet in progress when the budget
expires. Why 2h: the timer fires every 24h, so a bounded run always finishes well
before the next 03:00 UTC trigger. Overlap is also guarded independently by the
single-instance `fcntl` lock (`data/.copy_wallet_screening.lock`, issue #1247), and
systemd does not start a second instance of this `Type=oneshot` service while one is
still active. Unscreened wallets get no row for that run; the next day's run re-fetches the
leaderboard and screens them again if they are still in the top N. The budget is a module constant (not a live config key) and is not
exposed as a CLI flag.

**Operational commands:**
```bash
# Check next scheduled run
sudo systemctl list-timers meteoedge-copy-screening.timer

# Manually trigger a run
sudo systemctl start meteoedge-copy-screening.service

# View logs
sudo journalctl -u meteoedge-copy-screening.service -f
tail -f logs/copy_screening.log
```

#### meteoedge-copy-settle.service / meteoedge-copy-settle.timer

One-shot service, run **every 15 minutes** by `meteoedge-copy-settle.timer`
(hourly before 2026-09-25 — see "Why every 15 minutes" below for the
change). Runs
`src/scripts/copy_settle`, which settles open `copy_positions` rows (epic
#1102 story C2, issue #1132): for every `status='open'` row, resolves its
market via `fetch_market_resolution` (the only truth source for a
copy-trading position — never METAR or any other weather-derived truth),
computes realized P&L via `src.data.copy_pnl.compute_realized_pnl_usd`
(story C1, issue #1131), and persists it via `Database.settle_copy_position`.
Open positions are grouped by distinct `market` first, so a market with
several open positions spends one `fetch_market_resolution` call, not one
per position. Unresolved markets leave their rows `open`, retried on the
next hourly run. A single row that fails to settle (exception) is logged
and skipped — it never aborts the run or blocks the remaining rows.

```ini
[Unit]
Description=MeteoEdge copy-trading position settlement
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=p0k5
WorkingDirectory=/home/p0k5/MeteoEdge
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/home/p0k5/MeteoEdge/.env
ExecStart=/home/p0k5/MeteoEdge/.venv/bin/python -u -m src.scripts.copy_settle
StandardOutput=append:/home/p0k5/MeteoEdge/logs/copy_settle.log
StandardError=append:/home/p0k5/MeteoEdge/logs/copy_settle.log
```

```ini
[Unit]
Description=Run MeteoEdge copy-trading position settlement every 15 minutes

[Timer]
OnCalendar=*:0/15
AccuracySec=1m
Persistent=true

[Install]
WantedBy=timers.target
```

**Why every 15 minutes (changed from hourly 2026-09-25):** settlement
latency doesn't just affect how fast the phase-7 go/no-go comparison sees
resolved P&L — it directly gates capital reuse. `copy_signal_loop.py`'s
exposure caps (`COPY_MAX_EXPOSURE_PER_WALLET_USD`/`COPY_MAX_TOTAL_EXPOSURE_USD`)
only stop counting a position once its row flips from `open` to `settled`,
so a position sitting unsettled for up to an hour was a full hour a
followed wallet's exposure slot stayed tied up even after the underlying
market had actually resolved. Observed in production: a high-frequency
followed wallet had 140 of 141 signals in a single day skipped with
`wallet_exposure_limit`, almost entirely because its already-resolved
positions hadn't been settled yet, not because the wallet's picks were
bad. Worst-case capital-reuse latency drops from ~65 minutes (60min
settle wait + up to 5min for the next signal-loop cycle to re-check
exposure) to ~20 minutes. Affordable because a run with nothing open is a
near-free no-op (one DB query, zero API calls, confirmed via
`logs/copy_settle.log`'s own "no open copy positions to settle" lines
under the previous hourly cadence) — cost scales with distinct open
markets on a run that actually has work, not with how often the timer
fires.

**Stuck-position categories and PAST_END_TRADING (#1388):** Gamma's `endDate`
is sometimes a placeholder (Brazilian-election markets show 2026-10-05 but
resolve after the runoff). A market past `endDate` that is still
`closed=false` AND *actively trading* is classified `PAST_END_TRADING`:
level 0, never escalated, shown in the health report's "Copy-trading stuck
positions" section as a plain count plus one line per position (like the
NOT_DUE count) and never contributing to the WARN verdict. "Actively
trading" (`copy_stuck.is_actively_trading`, deliberately conservative) means
ALL of: `closed=false`; Gamma `bestBid` > 0, `bestAsk` < 1, `bestAsk >=
bestBid` and `bestAsk - bestBid <= 0.10`; and `lastTradePrice` strictly in
(0, 1). Any missing field means not trading, so the existing escalation
applies. De-escalation: a previously escalated position observed trading is
reset to `stuck_level=0` (`Database.reset_copy_position_stuck`); if it later
stops trading it alerts again from the 48h step (once per step, as before).
`RESOLVED_*_CENTS`/`_classify_resolution` are unchanged; the abandon /
settle-at-price paths remain operator-only.

**Early void detection (#1387):** the market-state lookup is no longer
gated on the 48h age alone. It is *due* for a distinct market when the
position is older than 48h **or** the hourly resolution poll
(`fetch_market_final_price`, `closed=true` query, already made for every open
market) just returned a matching row, i.e. Gamma says the market is closed
(`polymarket.market_seen_closed`, an in-process by-product, zero extra HTTP).
A closed market whose price is not pinned is exactly the 50/50-void candidate,
so `classify_market` (unchanged) reports a verified one (closed + UMA
`resolved` + ambiguous price) as `CLOSED_AMBIGUOUS` on the first run that sees
it (position 2775 previously waited ~2.6 days). Cost: one extra state lookup
(one request, since the `closed=true` query hits) only for young positions on
closed-but-unresolved markets; not-due/open markets add no calls. **Rejected:**
looking up every market whose `endDate` is past: `endDate` is not stored and
open markets return nothing for `closed=true`, so learning it costs an extra
call per open market every hour (~2x Gamma load for mostly long-dated markets),
and `PAST_END_UNRESOLVED` is not urgent before 48h past `endDate` anyway.
Verify on the host: `grep "STUCK CLOSED_AMBIGUOUS" logs/copy_settle.log` shows
the record with `age_h` < 48.

**Live stuck positions in the health report (#1393, design on #1365):** the
daily health report has a "Live copy-trading stuck positions" section
(`_build_copy_live_stuck`), read-only, next to the paper one. It shows:
`filled`/`partial` rows with `stuck_level >= 1` (written by `copy_live_settle`,
#1392) as `[CATEGORY/LEVEL] id wallet market age status stake`; stale
`pending` rows (older than `LIVE_PENDING_STALE_HOURS = 2`, i.e. a crash
mid-cycle -- a healthy order leaves `pending` within the fill-wait plus one
settle cycle) as `[STALE_PENDING]`; unresolved `cancel_failed_ghost` rows
(`Database.get_ghost_order_positions`; recovery rewrites the reason once
resolved) as `[GHOST_UNRESOLVED]`, which may be real fills and ARE counted
as exposure at `stake_usd` until `recover_ghost_orders` resolves them (#1395). A ghost older than `LIVE_GHOST_ESCALATE_HOURS = 48` (the live 48h threshold) is tagged `[GHOST_ESCALATED]` instead and counted in the line's `escalated` figure (#1396, alert-only, no status change);
and an "Unsettled live exposure counted: $X of cap $Y" line (the same
`live_exposure_usd` sum the order gate uses against
`COPY_LIVE_MAX_TOTAL_EXPOSURE_USD`; `partial` rows stay at `stake_usd`). Stuck, stale-pending and ghost
rows each add one WARN to the verdict (no new alerting channel). Alert-only:
there is no live abandon path; resolving a real void is the deferred #1394.
Check without emailing: `python -m src.scripts.daily_health_report --dry-run`.

**Rate-limit decision — shared with copy-screening and the live weather
bot:** `fetch_market_resolution` calls `gamma-api.polymarket.com`, throttled
by the same process-local `DomainRateLimiter` (`src/http_client.py:42-63`)
the weather strategy's own settlement and copy-screening use. Running
copy-settle as its own systemd process means its calls are **not**
jointly throttled with those other processes' traffic on that host (same
isolation caveat as `meteoedge-copy-screening.service`'s "Rate-limit
decision" above). v1 mitigation: distinct-market grouping already caps
each run to one call per open market rather than one per position, and a
run with nothing open makes zero calls at all — quadrupling the timer
frequency (hourly to every 15 minutes) does not quadruple real API load,
since most of the added runs are no-ops. **Observed evidence, not just
assertion:** production `logs/copy_settle.log` on 2026-09-21 shows 6
consecutive hourly runs (09:00, 10:00, 11:00, 12:00, 13:00, plus a manual
13:33 trigger) each logging `no open copy positions to settle` — zero
`fetch_market_resolution` calls across a 4.5-hour span with no followed-wallet
activity. Quadrupling the check frequency during quiet periods like that
one still costs zero API calls; the added load only materializes on runs
that actually have open positions to resolve, which is exactly the case
this change is meant to serve faster. A cross-process shared rate limiter
remains explicitly deferred — revisit if 429s / throttling are observed.

**Operational commands:**
```bash
# Check next scheduled run
sudo systemctl list-timers meteoedge-copy-settle.timer

# Manually trigger a run
sudo systemctl start meteoedge-copy-settle.service

# View logs
sudo journalctl -u meteoedge-copy-settle.service -f
tail -f logs/copy_settle.log
```

#### meteoedge-copy-live-settle.service / meteoedge-copy-live-settle.timer

One-shot service, run **every 15 minutes** by
`meteoedge-copy-live-settle.timer` (hourly before 2026-09-25) --
same cadence as `meteoedge-copy-settle.timer`, but a fully separate process
and unit (issue #1100 isolation: never touches `copy_positions`/
`open_positions`/`trades`). Runs `src/scripts/copy_live_settle`
(epic I #1160, issue #1174), which does three independent things for REAL
(live) copy-trading positions each run:

1. **Settlement:** for every `copy_live_positions` row with `status IN
   ('filled','partial')`, resolves its market via `fetch_market_resolution`
   (grouped by distinct market, same rate-limit pattern as `copy_settle.py`),
   computes realized P&L via `src.data.copy_pnl.compute_realized_pnl_usd`,
   and persists via `Database.settle_copy_live_position`. A `'partial'`
   row's P&L uses its actual `filled_stake_usd` (issue #1171 item 3), never
   the full originally-intended `stake_usd`.
2. **Ghost-order recovery** (issue #1171 item 1): re-checks any
   `rejected_reason='cancel_failed_ghost'` row (left ambiguous by a failed
   GTC cancel in `copy_live_executor.py`) via `LiveTrader.check_fill`/
   `get_order_fill_size`, and trues it up to `'filled'`/`'partial'` (a real
   fill, escalated via `log.critical`) or a confirmed
   `'cancel_confirmed_zero_fill'` rejection. Still-ambiguous rows (order
   still resting) are left for the next run.
3. **Wallet-balance reconciliation (rebuilt, issue #1345):** compares the
   real CLOB USDC balance (`LiveTrader.get_usdc_balance()`) against an
   expected balance computed as a **full cash-accounting reconciliation of
   the deposit wallet's entire real transaction history** --
   Data API trade/redeem cash flow, plus external deposits/withdrawals
   detected on-chain (Etherscan pUSD `Transfer` events, gated on
   `ETHERSCAN_API_KEY` above) -- not a delta from the static
   `COPY_LIVE_CAPITAL_USD` constant as before. This correctly accounts for
   manual trades and deposits/withdrawals the bot's own `copy_live_positions`
   table never sees. `log.critical`s when the drift exceeds
   `COPY_LIVE_BALANCE_DRIFT_TOLERANCE_USD` (live-editable via the dashboard
   config tab, default $2.00); also logs distinctly when on-chain transfers
   are unverified (no/invalid `ETHERSCAN_API_KEY`) or when a transfer looks
   like trade settlement but is missing from the Data API (known gap,
   issue #1342) -- neither case is silently folded into the drift number.
   Skipped entirely (no CLOB call) when `COPY_LIVE_CAPITAL_USD<=0` or
   `POLYMARKET_DEPOSIT_WALLET` is unset -- the same "no real capital
   allocated yet" safety default `COPY_LIVE_TRADING_ENABLED` and
   `live_startup_sanity_check` already use elsewhere in this epic set. See
   `src/data/wallet_reconciliation.py` for the full computation, and run
   `python -m src.scripts.verify_wallet_reconciliation` any time to manually
   verify it against the real wallet.

**Stuck-position escalation (issue #1392, design #1365; annotation only):**
inside the settlement pass, a `filled`/`partial` row whose market is still
unresolved and which is older than 48h gets one `fetch_market_state` lookup
per distinct market (read-only), classified by the shared
`copy_stuck.classify_market` (`PAST_END_UNRESOLVED`, `CLOSED_AMBIGUOUS` e.g. a
50/50 void, `UNRETRIEVABLE`; `NOT_DUE` and `PAST_END_TRADING` are never
escalated). The level is persisted once per step in
`copy_live_positions.stuck_level` / `stuck_category` / `stuck_first_seen_at`
and a structured `[copy-live-settle] STUCK <category>/<step> position=...
wallet=... market=... age_h=...` WARNING is logged once per step. It never
changes `status`, P&L or exposure and never settles anything: a void stays
`filled` and keeps counting as exposure until an operator resolves it (the
operator path, `void_pending_reconcile`, is a later phase, #1394). Genuine
resolutions settle exactly as before; a Gamma error skips escalation for that
market for the run. Verify: `grep "STUCK" logs/copy_live_settle.log` and
`SELECT id, stuck_level, stuck_category FROM copy_live_positions WHERE stuck_level>0;`.

A single row/check that fails is logged and skipped — it never aborts the
run or blocks the other two things this script does.

```ini
[Unit]
Description=MeteoEdge live copy-trading settlement, wallet reconciliation, and ghost-order recovery
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=p0k5
WorkingDirectory=/home/p0k5/MeteoEdge
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/home/p0k5/MeteoEdge/.env
ExecStart=/home/p0k5/MeteoEdge/.venv/bin/python -u -m src.scripts.copy_live_settle
StandardOutput=append:/home/p0k5/MeteoEdge/logs/copy_live_settle.log
StandardError=append:/home/p0k5/MeteoEdge/logs/copy_live_settle.log
```

```ini
[Unit]
Description=Run MeteoEdge live copy-trading settlement/reconciliation every 15 minutes

[Timer]
OnCalendar=*:7/15
AccuracySec=1m
Persistent=true

[Install]
WantedBy=timers.target
```

**Why every 15 minutes (changed from hourly 2026-09-25):** same
capital-reuse rationale as `meteoedge-copy-settle.timer` above, plus this
job's own reconciliation/ghost-order-recovery duties benefit from the
same latency reduction -- a resolved real position, an unresolved
ghost-order, or a wallet-balance drift sitting undetected for up to an
hour is a worse outcome for real-money reconciliation than for the
once-daily weather strategy, same as the original hourly-over-daily
reasoning, just carried one step further.

**Staggered from copy-settle (issue #1334):** `meteoedge-copy-settle.timer`
fires at `:00/:15/:30/:45`; this timer fires at `:07/:22/:37/:52`. Before
the change both used `OnCalendar=*:0/15`, so the two processes started in
the same second and both write the one SQLite DB (`copy_settle` ->
`settle_copy_position`, `copy_live_settle` -> `settle_copy_live_position`),
producing `database is locked` in the same second on 2026-09-30 and
2026-10-03. Decision: **stagger** (not serialise, not shorten hold time) --
it is a two-line, deterministic change that needs no code or new unit
ordering (`After=` does not order two timer-triggered oneshots that start
independently, and a `flock` wrapper would change both ExecStart lines).
A 7-minute offset with `AccuracySec=1m` leaves a >=5 minute gap, far more
than a no-op run (one query) and normally more than a run with open
positions. Residual: if a copy-settle run ever exceeds ~5 minutes the two
could still overlap; that would show up in the grep below and justify
a hold-time/`flock` follow-up. `meteoedge-copy-health.timer` (daily 03:45
UTC) also shared a start second with copy-settle at 03:45; it was moved to
03:56 UTC in issue #1386 (see the copy-health section below).

**Verify after deploy (no lock errors for a day):**
```bash
grep -n -i "database is locked" logs/copy_settle.log logs/copy_live_settle.log
sudo systemctl list-timers meteoedge-copy-settle.timer meteoedge-copy-live-settle.timer
```
Expected: no matches dated after the deploy; the two NEXT columns differ
by 7 minutes.

**Operational commands:**
```bash
# Check next scheduled run
sudo systemctl list-timers meteoedge-copy-live-settle.timer

# Manually trigger a run
sudo systemctl start meteoedge-copy-live-settle.service

# View logs
sudo journalctl -u meteoedge-copy-live-settle.service -f
tail -f logs/copy_live_settle.log
```

#### meteoedge-copy-health.service / meteoedge-copy-health.timer

One-shot service, run daily at **03:56 UTC** by `meteoedge-copy-health.timer`.
Runs `src/scripts/copy_wallet_health`, the automated wallet-health monitor +
auto-pause job (epic #1138 story D2, issue #1140). For every `status='active'`
followed wallet: (1) pulls its two most recent `copy_wallet_candidates` rows
and reuses `copy_wallet_screening.py::check_stability` on them — auto-pauses
(`paused_reason="stability_check_failed"`) on a failed pairwise check *or* if
the latest row's own `eligible_to_follow` is `0`; (2) for wallets with at
least `MIN_SETTLED_TRADES_FOR_ROI_CHECK` (5) settled `copy_positions` rows,
computes the **total realized PnL over deduped decisions** (fills of the
same market/outcome summed into one decision; see
`_realized_pnl_pause_reason`) and auto-pauses
(`paused_reason="realized_roi_negative"`) if it's negative. (Not a median
per-trade ROI.) The screening job (`copy_wallet_screening`) screens every
followed wallet each run, in addition to the leaderboard top-N, so these
stability comparisons always use fresh rows (issue #1256). An
already-`paused` wallet is left alone by both checks (idempotent, matching
`copy_wallet_promotion.py`'s own guard). Logs a summary line (checked /
paused-for-stability / paused-for-roi counts) at the end of the run.

```ini
[Unit]
Description=MeteoEdge copy-trading wallet health monitor (auto-pause)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=p0k5
WorkingDirectory=/home/p0k5/MeteoEdge
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/home/p0k5/MeteoEdge/.env
ExecStart=/home/p0k5/MeteoEdge/.venv/bin/python -u -m src.scripts.copy_wallet_health
StandardOutput=append:/home/p0k5/MeteoEdge/logs/copy_health.log
StandardError=append:/home/p0k5/MeteoEdge/logs/copy_health.log
```

```ini
[Unit]
Description=Run MeteoEdge copy-trading wallet health monitor daily at 03:56 UTC

[Timer]
OnCalendar=*-*-* 03:56:00 UTC
AccuracySec=1m
Persistent=true

[Install]
WantedBy=timers.target
```

**Why 03:56 UTC:** After `meteoedge-copy-screening.timer`'s 03:00 UTC
run, so a fresh screening row already exists for the stability check to
compare against on the same day, rather than diffing against a stale
previous-day pair. Issue #1386 moved it off 03:45 (which shared a start
second with `meteoedge-copy-settle.timer`'s :45 slot). The settle slots are
:00/:15/:30/:45 and :07/:22/:37/:52, so no minute is 5+ minutes from all of
them; :56 is the largest achievable gap (4 minutes from :52 and from the
04:00 copy-settle run). No other timer occupies 03:56.

**Operational commands:**
```bash
# Check next scheduled run
sudo systemctl list-timers meteoedge-copy-health.timer

# Manually trigger a run
sudo systemctl start meteoedge-copy-health.service

# View logs
sudo journalctl -u meteoedge-copy-health.service -f
tail -f logs/copy_health.log
```

#### copy_wallet_promotion.py — wallet follow/pause/resume CLI (issue #1122)

Not a systemd service — a human-run CLI, mirroring how `src/model/promotion_gate.py`
is documented under "Station Shadow→Live Promotion" in the root `OPERATIONS.md`.

### Advisory only — this tool never auto-follows a wallet

`copy_wallet_promotion.py` never runs unattended. The default (no-flag)
invocation is a **read-only** advisory report: it lists wallets whose latest
`copy_wallet_candidates` screening run has `eligible_to_follow=1` and that
aren't already in `copy_wallets_followed`, sorted by `median_roi` descending,
plus how many follow slots remain (`COPY_MAX_WALLETS_FOLLOWED` minus the
current active count). It writes nothing to the database. Promoting a wallet
into `copy_wallets_followed` only happens when a human explicitly runs
`--follow <address>`.

### Commands

```bash
# Advisory report — read-only, changes nothing
python -m src.scripts.copy_wallet_promotion

# Follow a wallet (refuses unless its latest screening run has
# eligible_to_follow=1 and COPY_MAX_WALLETS_FOLLOWED isn't already hit).
# --stake defaults to COPY_DEFAULT_FLAT_STAKE_USD if omitted.
python -m src.scripts.copy_wallet_promotion --follow 0xabc... --stake 10

# Pause a followed wallet (requires a reason -- the audit trail for this
# human-run tool)
python -m src.scripts.copy_wallet_promotion --pause 0xabc... --reason "unstable win rate"

# Resume a paused wallet (refuses if it isn't currently paused, or if
# resuming would exceed COPY_MAX_WALLETS_FOLLOWED active wallets)
python -m src.scripts.copy_wallet_promotion --resume 0xabc...
```

Every `--follow`/`--pause`/`--resume` invocation prints a confirmation line
naming what changed, since this tool's stdout is the only audit trail for a
promotion/pause/resume decision until the followed-wallet-management
dashboard UI ships (#1104).

#### Dashboard API — Copy-Trading Candidates view (issue #1146)

The Copy-Trading tab's Candidates view (`src/dashboard/static/index.html`)
is served by three read/write endpoints in `src/dashboard/api.py`:

- `GET /api/copy-trading/candidates` — every screened wallet's latest run
  (`Database.get_latest_wallet_screenings()`), each annotated with a
  recomputed instability flag (`copy_wallet_screening.py::check_stability`
  against `Database.get_previous_wallet_screenings()`), whether it's
  already followed, and the roster's `slots_remaining`/`max_followed`/
  `active_follow_count` (same computation as the advisory report above,
  via `copy_wallet_promotion.py::active_follow_count`) — one response, not
  a round-trip per row. Optional server-side paging (issue #1274): `page`
  (>=1), `page_size` (25|50|100, default 25), `sort` (`address`, `window`,
  `screened_at`, `n_buy_trades`, `n_resolved`, `win_rate`, `mean_roi`,
  `median_roi`, `mirrored_dollar_pnl`, `flat_dollar_pnl`, `flat_stake`,
  `eligible_to_follow`, `truncated`, `followed`, `unstable`; default
  `median_roi`), `dir` (`asc`|`desc`, default `desc`), `q` (address
  substring, >=3 chars, else ignored). If any is given the request is paged
  and the response also carries `total`, `unfiltered_total`, `page`,
  `page_size`, `total_pages`; no params = the legacy full list.
  The dashboard's Copy · Wallets tab (issue #1276) always calls it paged:
  Prev/Next + `Page X of Y`, page size 25/50/100 (remembered in the browser's
  `localStorage` key `copyWalletsPageSize`), header-click sort and a >=3-char
  address search (200 ms debounce, in-flight request aborted) all go to the
  server; the 5-minute poll re-requests the page/sort/search being viewed.
- `GET /api/copy-trading/wallets/{address}/history` — a single wallet's
  recent screening runs, for the detail panel's median-ROI sparkline.
- `POST /api/copy-trading/wallets/{address}/follow` — the dashboard's
  equivalent of `--follow` above: wraps `copy_wallet_promotion.py::follow()`
  directly (same refusal checks: roster full, ineligible, already
  followed), plus a `COPY_MAX_EXPOSURE_PER_WALLET_USD` stake cap the CLI
  itself doesn't enforce (the CLI is a human-run, single-invocation tool;
  the dashboard form needs its own guardrail against a fat-fingered or
  scripted stake value).

#### src/scripts/copy_signal_loop.py (manual run for now — no systemd unit yet)

Persistent process (like `run.py`, not a oneshot) that detects new BUY
trades from `active` followed wallets and paper-executes them at the
wallet's flat `stake_per_trade` (issue #1123). Systemd packaging is
tracked separately (epic #1101 story B4) — until that lands, an operator
runs it manually, the same way `run.py` itself is run outside systemd
during development:

```bash
# Single cycle then exit (useful for manual verification)
python -m src.scripts.copy_signal_loop --once

# Persistent loop (Ctrl-C to stop)
python -m src.scripts.copy_signal_loop
```

Requires `COPY_TRADING_ENABLED=true` (live-read every cycle — the kill
switch takes effect on the next cycle, no restart needed) and at least
one `active`-status row in `copy_wallets_followed` to do anything.
Refuses to start at all if `COPY_MAX_TOTAL_EXPOSURE_USD` exceeds
`COPY_TRADING_CAPITAL_USD` (see "Configuration" below).

**`COPY_SIGNAL_POLL_INTERVAL_SECONDS`** (default `300`, i.e. 5 minutes,
matching `POLL_INTERVAL_SECONDS`'s own default) — seconds between poll
cycles. Live-editable via the dashboard config tab (`copy_trading` group)
or the env var of the same name; re-read every cycle, so an operator can
retune cadence without restarting the process.

---

## Configuration

All configuration is controlled via environment variables (defaults in `src/config.py`). Load from `.env` file:

### Strategy Configuration

| Variable | Default | Unit | Description | Requires Credentials |
|----------|---------|------|-------------|----------------------|
| `MIN_EDGE_CENTS` | 15.0 | ¢ | Minimum edge in cents to flag a candidate | No |
| `MAX_EDGE_CENTS` | 20.0 | ¢ | Maximum edge; higher edges may indicate adverse selection | No |
| `MIN_PRICE_CENTS` | 60 | ¢ | Reject trades below this price; below 60¢ ROI is negative | No |
| `ENABLE_YES_TRADES` | false | boolean | Enable YES-side live/paper trades. When false, YES candidates that pass all gates are still logged as `mode='shadow'` rows in the trades table (no order placed, no capital at risk) so outcomes can be tracked for later validation. | No |
| `MAX_CONFIDENCE_YES_FOR_NO` | 0.05 | probability | Confidence threshold for NO-side trades; only enter when p(YES) ≤ this | No |
| `MAX_MINUTES_TO_SETTLEMENT` | 1440 | minutes | Reject markets further than this from resolution | No |
| `POLL_INTERVAL_SECONDS` | 300 | seconds | How often to poll Polymarket for new markets (5 min default) | No |
| `FORECAST_STDDEV_F` | 2.0 | °F | Forecast uncertainty (stddev) for Bayesian prior on undetermined brackets | No |

### Shadow YES Gate Thresholds (issue #284)

The YES gate is intentionally strict for live trading but uses looser thresholds on the shadow path so the shadow loop can collect outcome data without loosening live-order gates.

These three parameters apply **only when `shadow_yes=True`** (station is in `SHADOW_STATIONS`, `SHADOW_STATIONS_YES`, or `ENABLE_YES_TRADES=false`). They have **no effect on live YES orders or the NO side**.

| Key | Default | Unit | Description |
|-----|---------|------|-------------|
| `SHADOW_MIN_EDGE_CENTS_YES` | 3.0 | ¢ | Minimum EV to emit a shadow YES candidate (live YES uses `MIN_EDGE_CENTS=15`) |
| `SHADOW_MIN_CONFIDENCE_YES` | 0.55 | probability | Minimum p(YES) for a shadow YES candidate (live YES uses `MIN_CONFIDENCE_YES=0.85`) |
| `SHADOW_MIN_PRICE_CENTS_YES` | 20 | ¢ | Minimum YES ask price for a shadow candidate (live YES uses `MIN_PRICE_CENTS=60`) |

All three keys are DB-backed (editable via the dashboard Config tab or `PATCH /api/config`) and support live reload without a bot restart.

**NO side guarantee:** The NO branch in `src/strategy/scanner.py` uses `MIN_EDGE_CENTS`, `MAX_CONFIDENCE_YES_FOR_NO`, and `MIN_PRICE_CENTS` unconditionally. None of the `SHADOW_MIN_*_YES` keys affect NO candidate detection.

### Model Guardrails

| Variable | Default | Unit | Description | Requires Credentials |
|----------|---------|------|-------------|----------------------|
| `MODEL_PROB_CAP` | 0.95 | probability | Symmetric cap applied to `p_yes` after `true_probability_yes()`: clamps to `[1-cap, cap]`. Interim guard against overconfidence until EMOS (#70) is promoted. Set to `1.0` to disable. | No |
| `USE_ENSEMBLE_SIGMA` | false | boolean | When true AND `WeatherState.ensemble_sigma_f` is populated (per-station GEFS ensemble spread), `true_probability_yes()` and the EMOS-shadow/primary serving path use it instead of the fixed `FORECAST_STDDEV_F`. Default off — this is plumbing only (issue #448); no live behaviour change until a station's ensemble sigma producer is wired (#449/#665) and this is promoted per station. | No |

### Residual Bias Correction

Per-city rolling bias correction derived from `intraday_corrections.delta_f` (observed − model). As of issue #340, the residual correction module is **pair-scoped**: it first tries to compute stats from the top-priority `(station, source)` pair for the city (per `source_priority.yaml`). If that pair has fewer than `RESIDUAL_MIN_SAMPLES` rows in the trailing window, it falls back to city-wide aggregation. The `ResidualStats.scope` field indicates which path was taken (`"pair"` or `"city_fallback"`).

Controlled entirely by env vars; DB-backed via `CONFIG_DEFAULTS`.

| Variable | Default | Unit | Description | Requires Credentials |
|----------|---------|------|-------------|----------------------|
| `RESIDUAL_CORRECTION_ENABLED` | true | boolean | Master on/off switch for per-city bias correction | No |
| `RESIDUAL_WINDOW_DAYS` | 30 | days | Trailing window of delta_f rows used for rolling bias estimate | No |
| `RESIDUAL_MIN_SAMPLES` | 10 | count | Minimum rows before bias is applied (too few = noise) | No |
| `RESIDUAL_MAX_CORRECTION_F` | 5.0 | °F | Hard clamp on applied bias — correction is clamped to ±this value | No |
| `MAX_RESIDUAL_MAE_F_FOR_LIVE` | 8.0 | °F | Rolling MAE above this suppresses live NO entries for that city (forces shadow) | No |

#### Edge Tab — Analysis API

`GET /api/analysis/{station}?date=YYYY-MM-DD&next_day=false` returns the bot's-eye per-bracket decision view for a given station and date (issue #757): a read-only mirror of the scanner's last poll, sourced from the persisted `scan_decisions` table (#756) — the same `p_yes`/`ev_yes`/`ev_no`/`emos_mode` numbers the scanner actually traded on, plus the per-bracket `gate_verdict`. This is a **repoint**, not a v1 continuation — it no longer calls `get_ensemble_distribution()`/`get_bracket_analysis()` (`src/model/ensemble_distribution.py` / `src/model/bracket_analysis.py`) on the request path; those remain in the codebase (`get_ensemble_distribution()` still has a live caller in `src.strategy.scanner`, which is how the `ensemble_*` columns land in `scan_decisions` in the first place) but are demoted off this endpoint, not deleted.

**Query params:**

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `date` | string (YYYY-MM-DD) | today (UTC), or tomorrow when `next_day=true` | Settlement date to query. `scan_decisions` rows are keyed by their own settlement date, so a next-day evaluation's row naturally lives under tomorrow's date already — see `is_next_day` below |
| `next_day` | bool | `false` | Day selector — `false` returns the Today (`is_next_day=0`) partition, `true` returns the D+1 (`is_next_day=1`) partition. Rows are filtered by `is_next_day` in addition to `date`, so a caller-supplied `date` that disagrees with `next_day` degrades to an empty result rather than serving the wrong partition |

**HTTP status codes:**

| Code | Condition |
|------|-----------|
| 200 | Success — data returned, or an empty bracket list (with `poll_ts: null`) when there is no recent scan for the station/date |
| 404 | Unknown station (not in STATIONS config) |
| 422 | Malformed date parameter |
| 503 | Database not initialised |

**Response schema (200):**

| Field | Type | Description |
|-------|------|-------------|
| `station` | string | METAR code (upper-cased) |
| `date` | string | YYYY-MM-DD settlement date resolved for the query |
| `is_next_day` | bool | Echoes the resolved `next_day` selector |
| `poll_ts` | string \| null | ISO 8601 timestamp of the poll that produced these rows; `null` when there is no recent scan |
| `poll_interval_seconds` | int | Live value of `POLL_INTERVAL_SECONDS` (`src/config.py`, DB-overridable via `GET/PATCH /api/config`) — the UI uses 2× this as the stale-scan threshold for the freshness pill |
| `forecast_inputs` | object \| null | Demoted "forecast inputs" secondary block (design spec §3) — `null` when the scan_decisions row carries no ensemble data. **Never a live recompute**: sourced from the same poll's persisted snapshot |
| `brackets` | array | One row per bracket the scanner evaluated in the persisted scan, ascending `bracket_low` order (see below) |

**`forecast_inputs` object:**

| Field | Type | Description |
|-------|------|-------------|
| `ensemble_mean` | float \| null | Weighted ensemble forecast mean (°F), as read by the scanner at poll time |
| `ensemble_range_low` / `ensemble_range_high` | float \| null | Min/max forecast value across contributing models |
| `ensemble_members` | int \| null | Number of distinct forecast models contributing |

**Each `brackets` element:**

| Field | Type | Description |
|-------|------|-------------|
| `range` | string | Human-readable label (e.g. `"68–70°F"`) |
| `bracket_low` / `bracket_high` | float | Bracket bounds (°F) |
| `market_yes_ask` / `market_no_ask` | int \| null | Market ask price on each side at scan time (¢) |
| `p_yes` | float \| null | Model probability, capped (served/traded-on) |
| `raw_p_yes` | float \| null | Model probability, raw (pre-`MODEL_PROB_CAP` clamp) |
| `ev_yes` / `ev_no` | float \| null | Expected value of buying YES / NO at the capped probability (¢) |
| `emos_mode` | string \| null | Which forecast-serving path produced `p_yes` this poll |
| `forecast_high` / `current_high` | float \| null | Forecast/observed high at scan time |
| `minutes_to_settlement` | float \| null | Time to market close at scan time |
| `gate_verdict` | string \| null | One of the 11 canonical verdicts (see `docs/DB_SCHEMA.md`'s `scan_decisions` section) |
| `side` | `"YES"` \| `"NO"` \| null | The traded/candidate side |
| `gate_actual` / `gate_threshold` / `gate_unit` | float / float / string \| null | The compared numbers for the six numeric-rejection verdicts; `null` for every other verdict |
| `gate_detail` | string \| null | Prose detail for `entry_guard` (guard reason verbatim) / `timeout_today` (execution outcome); `null` otherwise |
| `execution_mode` | `"live"` \| `"paper"` \| null | Issue #780: whether this poll had a live trader configured. Combined with `gate_verdict`, distinguishes a confirmed live exchange fill (`traded_live` + `"live"`) from the scanner's unconfirmed "would trade live" placeholder (`traded_live` + `"paper"`) |
| `poll_ts` | string \| null | ISO 8601 timestamp of the poll this bracket was evaluated in |

Dropped from the pre-#757 contract: `bias_corrected` (no parallel model to compute it from any more) and the raw `distribution` histogram (superseded by the `forecast_inputs` summary above).

#### Edge Tab — Frontend (issue #758)

`src/dashboard/static/index.html`'s Edge tab renders the per-bracket decision
view described in `docs/design/edge-tab-bracket-decisions.md`, consuming the
API above 1:1 (no client-side recompute). A few implementation decisions
that operators/reviewers may want to know about, beyond what the design spec
already covers:

- **D+1 button enablement.** The endpoint has no dedicated "does a D+1
  market exist" field, so the frontend fetches the D+1 partition in parallel
  with Today's on every station select and enables the D+1 toggle only when
  that partition is non-empty. An empty D+1 partition can mean either "no
  market yet" or "not scanned yet" — both read as "nothing to show" from the
  UI's point of view, so the button stays disabled with the (unchanged from
  v1) "No D+1 market available for this station yet" tooltip either way.
- **`traded_live` is qualified by `execution_mode` (issue #780).** The chip
  label/tooltip/aria-label read "Traded live" (`execution_mode='live'`, a
  confirmed exchange fill) or "Traded (paper)" (`execution_mode='paper'`,
  the scanner's unconfirmed "would trade live" placeholder from a poll with
  no live trader configured) — see `GATE_CHIP_META`/`gateChipHTML`/
  `gateTooltip` in `index.html`. Prior to #780 the chip always read the
  same neutral "Traded" regardless of which case a row was, because
  `scan_decisions` had no column to distinguish them.
- **Forecast-inputs range label.** `forecast_inputs.ensemble_range_low/high`
  are the raw min/max across contributing models, not a percentile — the UI
  labels the row "Range (min–max)" rather than the design spec's original
  "5th–95th pct" wording, to avoid claiming a statistic the data doesn't
  represent.
- **#528 (click-through to the matching Polymarket market)** is not
  implemented — the response above carries no market identifier
  (slug/`condition_id`/ticker) per bracket to link to.

#### Per-Station Residual API

`GET /api/stations/{metar}/residual` returns a list of residual stats entries, one per distinct `(station, source)` pair that has qualified data (≥ `RESIDUAL_MIN_SAMPLES` rows) in the trailing `RESIDUAL_WINDOW_DAYS`. Each entry includes:

| Field | Description |
|-------|-------------|
| `station` | Station identifier (e.g. `"Busan"`, `"RKPK"`) |
| `source` | Data source (e.g. `"amos"`, `"metar"`) |
| `mean_signed_error` | Mean bias in °F (positive = warm bias) |
| `rolling_mae` | Rolling MAE in °F |
| `sample_count` | Number of delta_f rows used |
| `clamped_correction` | Correction actually applied, clamped to ±`RESIDUAL_MAX_CORRECTION_F` |
| `correction_applied` | True when clamped correction is non-zero |
| `live_suppressed` | True when MAE exceeds `MAX_RESIDUAL_MAE_F_FOR_LIVE` |
| `last_obs_time` | ISO timestamp of the most recent obs for this pair (last 30 days) |
| `scope` | Always `"pair"` for this endpoint |

Returns 404 when the METAR is not in the STATIONS config.

### Risk Management

| Variable | Default | Unit | Description | Requires Credentials |
|----------|---------|------|-------------|----------------------|
| `STARTING_CAPITAL_EUR` | 500.0 | € | Reference capital for drawdown calculation | No |
| `RISK_DAILY_LOSS_LIMIT_EUR` | 50.0 | € | Stop trading for the day if daily loss exceeds this | No |
| `RISK_MAX_OPEN_POSITIONS` | 15 | count | Maximum simultaneous open positions | No |
| `RISK_DRAWDOWN_STOP_PCT` | 0.15 | fraction | Stop all trading if drawdown exceeds this fraction of starting capital | No |
| `RISK_MIN_LIQUIDITY` | 50 | contracts | Minimum combined order book size to accept a trade | No |
| `LIVE_ALLOW_BRACKET_REENTRY` | false | bool | Allow re-entering a bracket after an exit on the same day (see below). Never allows stacking on an open position. | No |

#### Live entry guard (issue #611)

Live mode enforces **one position max per (station, ticker, side, day)**.
Before `risk_manager.allow_trade`, every live candidate passes an entry gate
that blocks it when any of these hold:

1. the same `(station, ticker, side, day)` key already passed the gate earlier
   in the **same poll** (duplicate scanner flags collapse to one order);
2. an **open position** already exists for the candidate's token
   (`open_positions.token_id`) — this always blocks, in every configuration;
3. `LIVE_ALLOW_BRACKET_REENTRY=false` (the default) and **any** live trade row
   already exists today for the key — filled, sold, **or timeout attempt**.
   Timeout attempts count deliberately: repeated timeout retries were part of
   the observed stacking (7x KATL 98–99°F on 2026-07-02; 3 fills + 5 timeout
   attempts on WMKK on 2026-07-03, turning a flat €5 exposure into €15–35).

With `LIVE_ALLOW_BRACKET_REENTRY=true`, re-entry after an exit (sold /
settled) is allowed, but check 2 still applies — the bot never stacks a
second order on a token it currently holds.

"Day" is the market's `end_date` when present (matching how settlement
resolves a trade's date since #609), falling back to the UTC date of the
trade's `ts` for legacy rows.

Every block is visible in two places:

- **Logs** — a WARNING line:
  `[entry-guard] blocked KATL NO 0xkatl-98-99...: already placed a live order for this bracket today (LIVE_ALLOW_BRACKET_REENTRY=false)`
  plus a per-poll count in the scan summary line (`... N entry-guard blocked`).
- **Dashboard** — a counter in `GET /api/guardrail-events` under
  `entry_guard_blocks` (`total` / `last_7d`), backed by
  `guardrail_events.event_type='entry_guard_block'`.

### Position Management

| Variable | Default | Unit | Description | Requires Credentials |
|----------|---------|------|-------------|----------------------|
| `POSITION_SIZE_EUR` | 5.0 | € | EUR staked per trade | No |
| `TAKE_PROFIT_BUFFER_CENTS` | 2 | ¢ | Exit when market bid reaches (predicted_price - buffer) | No |
| `TAKE_PROFIT_BUFFER_CENTS_{STATION}` | (uses default) | ¢ | Per-station take-profit override, e.g. `TAKE_PROFIT_BUFFER_CENTS_KMIA=3` | No |
| `FORCE_EXIT_MINUTES_TO_SETTLEMENT` | 60 | min | Force-exit open positions this many minutes before settlement. Set to 0 to disable. | No |
| `STOP_LOSS_MIN_BID_CENTS` | 40 | ¢ | Model-confidence stop-loss only sells while the NO bid is at or above this floor | No |
| `STOP_LOSS_CONSECUTIVE_POLLS` | 2 | polls | Consecutive polls with model fair value below entry before the stop fires | No |
| `STOP_LOSS_MIN_DEPTH_SHARES` | 10 | shares | Minimum best-bid depth required before selling into it | No |
| `STOP_LOSS_SELL_AGGRESSION_CENTS` | 2 | ¢ | Sell limit priced through the best bid (immediate-or-cancel; never left resting) | No |
| `STOP_LOSS_MIN_BRACKET_PROXIMITY_F` | 0.5 | °F | Don't fire while running daily high is more than this many °F below bracket_low (set ≤0 to disable) | No |
| `STOP_LOSS_RESPECT_FORECAST_OVERSHOOT` | true | bool | Suppress stop-loss firing when forecast exceeds bracket_high (NO wins on overshoot) | No |
| `MIN_FORECAST_BRACKET_MARGIN_F` | 2.5 | °F | Skip NO entries whose bracket is closer than this to the expected daily high | No |
| `SHADOW_STATIONS` | RKSI | codes | Comma-separated station codes where BOTH sides are shadowed (orders logged at $1 notional, not placed). Alias: `DISABLED_STATIONS` (back-compat). | No |
| `DISABLED_STATIONS` | RKSI | codes | Alias for `SHADOW_STATIONS` — kept for backwards compatibility. Both env vars are equivalent. | No |
| `SHADOW_STATIONS_YES` | (unset) | codes | Comma-separated stations where only the YES side is shadowed; NO side trades normally. | No |
| `SHADOW_STATIONS_NO` | (unset) | codes | Comma-separated stations where only the NO side is shadowed; YES side trades normally. | No |
| `EXCLUDED_STATIONS` | (empty) | codes | Issue #1500: comma-separated station codes removed from evaluation **entirely** — no candidates, no `scan_decisions` rows, no shadow or live trades, counted under skip reason `station_excluded`. Unlike `SHADOW_STATIONS`/`DISABLED_STATIONS` above (which still shadow-evaluate), this is a full exclusion. Live-config-backed (dashboard Config tab → Stations group); takes effect on the next poll, no restart. Also idles the Singapore-only MSS collector (`src/data/collectors/mss.py`) while `WSSS` is in this list, which silences its staleness CRITICAL noise too. | No |
| `EARLIEST_ENTRY_LOCAL_HOUR` | 6 | hour (0-23) | Issue #1506: earliest station-local hour a **same-day** entry may open. Each station's effective entry start is `max(STATION_ACTIVE_HOURS[station].start, EARLIEST_ENTRY_LOCAL_HOUR)` — raised, never lowered, so a per-station later start (e.g. RKSI/RKPK/ZGSZ at 11:00) is unaffected by a lower setting. Markets evaluated before that hour get no candidate and no shadow or live trade, counted under skip reason `before_earliest_entry_hour`. Default 6 is a no-op (every `STATION_ACTIVE_HOURS` start is already >= 6). Does **not** apply to next-day evaluation (shadow-only research on tomorrow's market). Live-config-backed (dashboard Config tab → Stations group); takes effect on the next poll, no restart. | No |

### Operational & API

| Variable | Default | Description | Requires Credentials |
|----------|---------|-------------|----------------------|
| `DB_PATH` | data/meteoedge.db | SQLite database file path | No |
| `POLYMARKET_HOST` | https://clob.polymarket.com | Polymarket CLOB endpoint | No |
| `ENABLE_CLOB_ENRICHMENT` | false | Enrich market prices with live CLOB orderbook data (~2 API calls per candidate). Since issue #1077, when on this also persists real bid/ask + top-3-level depth into `bracket_evals` (see below) -- still off by default, no production-enable decision recorded yet. | No |
| `POLYMARKET_DEPOSIT_WALLET` | (unset) | Your ERC-1967 proxy address for live trading | **Yes (live mode)** |
| `POLYMARKET_API_KEY` | (unset) | Your wallet private key (L1) for live trading | **Yes (live mode)** |
| `POLYMARKET_L2_API_KEY` | (unset) | Derived L2 API key for live trading | **Yes (live mode)** |
| `POLYMARKET_L2_API_SECRET` | (unset) | Derived L2 API secret for live trading | **Yes (live mode)** |
| `POLYMARKET_L2_API_PASSPHRASE` | (unset) | Derived L2 API passphrase for live trading | **Yes (live mode)** |
| `POLYMARKET_CHAIN_ID` | 137 | 137 for mainnet (real), 80002 for Amoy testnet | No |
| `ETHERSCAN_API_KEY` | (unset) | Etherscan v2 multichain API key (free tier), used by `check_wallet_balance_drift`'s on-chain reconciliation (issue #1345) to read pUSD `Transfer` events on Polygon for `POLYMARKET_DEPOSIT_WALLET` -- detects external deposits/withdrawals the Data API alone cannot see. Absent-safe: without it, the wallet-balance drift check still runs (from Data API trade/redeem activity alone) but persists `transfers_unverified=true` instead of silently assuming zero external transfers. Get a free key at etherscan.io -- it works across all their supported chains including Polygon, no cost. | No (degrades, does not block live trading) |

**Live mode requirements:**
- `POLYMARKET_DEPOSIT_WALLET`: Your funded L2 proxy address (see `.env.example`)
- `POLYMARKET_API_KEY`: Your L1 wallet private key (see `.env.example`)
- `POLYMARKET_L2_API_*`: Derived credentials (see `.env.example` for derivation command)
- `ETHERSCAN_API_KEY` (optional but recommended for live trading): without it, the wallet-balance
  drift check (below) can't verify external deposits/withdrawals -- real drift could be masked by
  an unverified manual deposit/withdrawal. Run `python -m src.scripts.verify_wallet_reconciliation`
  after setting it to confirm it's picking up your wallet's real history correctly.

**Order-book fields on `bracket_evals` (issue #1077).** When `ENABLE_CLOB_ENRICHMENT=true`,
every `logs/bracket_evals.*.jsonl` row also carries, per side (`yes`/`no`):
- `{side}_bid_raw` -- top-of-book bid, unclamped float `[0,1]` (mirrors `{side}_price_raw`,
  which is already the top-of-book ask)
- `{side}_bid_levels` / `{side}_ask_levels` -- top 3 price levels, best-first, as
  `[{"price": float, "size": float}, ...]`
- `{side}_book_status` -- `"ok"` / `"empty_book"` (fetched, zero levels either side) /
  `"fetch_failed"` (request errored -- every field above stays `null`, never a fabricated
  price) / `null` (not attempted: enrichment off, or this side has no token)

No new HTTP requests: this reuses the order book `_enrich_from_clob` was already fetching for
the ask price alone (`get_orderbook`/`fetch_orderbooks_batch`, `src/data/polymarket.py`) --
those responses already include bids and further levels that were previously discarded.

**Rate-limit measurement (2026-08-28, for this issue).** The Gamma weather-tag endpoint
(`tag_id=84`, the same one `get_weather_markets()` paginates) currently returns **~2,100**
active markets globally. `run.py`'s scan-time token collection, when `ENABLE_CLOB_ENRICHMENT`
is on, previously iterated **every** returned market regardless of station -- at ~256 polls/day
(the observed healthy cadence, not the nominal 288) that is on the order of 2,100 markets x 2
tokens x 256 polls ~= **1.08M requests/day naively**, an order of magnitude past the ~95k/day
figure in the issue (which already assumed only our 30 stations x ~11 brackets). Fixed as part
of this issue: the collection loop now filters to `is_highest_temp_market`/`is_lowest_temp_market`
matches only (our 30 configured stations), the same filter `scan_markets()` itself applies --
bringing it back down to the ~95k/day naive ballpark, deduplicated further by
`fetch_orderbooks_batch`'s per-token dedup (repeat tokens across markets/polls collapse to one
request). **Recommendation:** still leave `ENABLE_CLOB_ENRICHMENT` off in production; before
flipping it on continuously, either restrict token collection further to legs at a price rail
(~74% of rows per issue #1076) or reduce book-capture poll frequency independently of the main
scan cadence. No production-enable decision has been made as of this writing.

**H4-zone order-book capture (issue #1579) -- always on, independent of
`ENABLE_CLOB_ENRICHMENT`.** The flag above has always defaulted off, so the
fields it documents were never actually populated in production (0 rows,
Oct-Dec 2026) -- #1545's H4 forward test was measured against the Gamma
displayed/mid price (`yes_ask`/`no_ask`), never a real book. This issue adds
a second, always-on populator for the same `yes_bid_levels`/`yes_ask_levels`/
`no_bid_levels`/`no_ask_levels`/`yes_book_status`/`no_book_status` fields
(on `logs/snapshots.*.jsonl` and `logs/bracket_evals.*.jsonl`, same as
above), bounded to brackets whose displayed ask on either side is in
`[75, 99]` cents -- the band the H4 rule actually trades -- so the extra
cost is one batched `POST https://clob.polymarket.com/books` request per
poll (public endpoint, no auth), never a per-bracket fetch. It never
overwrites a side `ENABLE_CLOB_ENRICHMENT` already populated, never touches
`yes_ask`/`no_ask`/`yes_price_raw`/`no_price_raw`, and never fails or slows
a poll: any error (timeout, non-2xx, malformed response) is recorded as
`book_status="error"` and the poll continues. Levels here are top 5 (not
top 3) per side, and `book_status` uses `"ok"`/`"empty"`/`"error"` (distinct
from `ENABLE_CLOB_ENRICHMENT`'s own `"ok"`/`"empty_book"`/`"fetch_failed"`
vocabulary above -- the two populators are independent code paths that
happen to share field names). See `enrich_h4_zone_book_levels()` in
`src/strategy/scanner.py`.

---

## Run Modes

### Paper Trading (Default)

Simulates order execution with realistic slippage and queue delays. **Safe for testing; no real funds at risk.**

```bash
python -m src.scripts.run --paper
# or (--paper is the default)
python -m src.scripts.run
```

**What it does:**
- Polls Polymarket every 5 minutes (configurable)
- Evaluates candidates against risk limits
- Simulates order fills with realistic slippage (0.5–3¢)
- Logs trading candidates to `logs/candidates.csv`
- Logs market snapshots to `logs/snapshots.jsonl`
- Logs simulated trades to `logs/live_trades.jsonl`
- Tracks positions and P&L in SQLite `data/meteoedge.db`
- Respects all risk limits (capital, position count, drawdown)
- Starts dashboard at `http://localhost:8000`

**When to use:** Validation before going live, continuous testing, backtesting.

### Live Trading

Executes real trades on Polymarket with real funds. **Requires full setup and careful monitoring.**

```bash
python -m src.scripts.run --live
```

**Prerequisites:**
1. Set `POLYMARKET_DEPOSIT_WALLET` (your funded L2 proxy address)
2. Set `POLYMARKET_API_KEY` (your L1 wallet private key)
3. Run L2 credential derivation command (see `.env.example`)
4. Set `POLYMARKET_L2_API_KEY`, `POLYMARKET_L2_API_SECRET`, `POLYMARKET_L2_API_PASSPHRASE`

**What it does:**
- Same as paper mode, but executes real orders on Polymarket CLOB
- Maintains open order dedup guard to prevent duplicate fills
- Reconciles timeout fills against wallet state (GTC orders that filled post-timeout)
- Implements take-profit exits: sell NO positions when market bid reaches (predicted_price - buffer)
- Tracks real P&L; settlement updates final outcomes after market resolution
- Logs real trades to `logs/live_trades.jsonl` with order IDs and execution details

**Risk safeguards:**
- All risk limits enforced (daily loss, open position count, drawdown)
- Position size fixed per config (`POSITION_SIZE_EUR`)
- Minimum price and minimum liquidity gates apply to all trades

**First deployment:**
1. Start with `STARTING_CAPITAL_EUR=100.0` and small position size (5–10 EUR)
2. Monitor the first 7 days continuously
3. Increase capital only after validating all systems

### Single Poll Mode

Run one cycle of data collection and candidate generation, then exit.

```bash
python -m src.scripts.run --once
```

**Useful for:**
- Testing a single poll cycle without waiting
- Cron job integration (run once per time period)
- Debugging specific market conditions

---

## Settlement

### Automatic Daily Settlement (Timer)

The systemd timer `meteoedge-settle.timer` runs settlement every day at 12:00 UTC:

```bash
sudo systemctl list-timers meteoedge-settle.timer
```

### Manual Settlement

To re-settle a specific past date (e.g., if NWS data became available late):

```bash
python -m src.scripts.settle 2024-06-03
```

### What Settlement Does

1. **Fetches actual daily high temperatures** from METAR history for each station (48-hour lookback)
2. **Reads candidates.csv** from the target date
3. **Determines outcomes** for each candidate:
   - For YES trades: YES wins if actual_high falls within bracket
   - For NO trades: NO wins if actual_high falls outside bracket
4. **Calculates P&L** per candidate:
   - Win: `100¢ - entry_price`
   - Loss: `-entry_price`
5. ~~Writes settlements.csv~~ — **deprecated (issue #683)**, see
   [The settlements.csv leg is deprecated](#the-settlementscsv-leg-is-deprecated-issue-683)
   below. This step is now a no-op log line.
6. **Settles live held-to-expiry trades from the DB** (`settle_live_trades()`, see
   [Live-trade settlement is DB-driven](#live-trade-settlement-is-db-driven-issue-609)
   below) and **best-effort enriches** the matching `live_trades.jsonl` record
   (adds `actual_high`, `yes_won`, `pnl`) purely so the dashboard's
   closed-positions panel can display it — the JSONL write is never required
   for the DB settlement itself to succeed.
7. **Cleans up `open_positions`** for each row settled from the DB (removes the
   resolved position so it stops showing as "open").

### The settlements.csv leg is deprecated (issue #683)

`settle_yesterday()` used to write `logs/settlements.csv` by joining
yesterday's rows out of the **live** `logs/candidates.csv`. Date-based log
rotation (#169, 2026-06-16) moves each day's rows into
`candidates.YYYY-MM-DD.csv` before the 13:00 UTC settle run, so that join
stopped matching anything on 2026-06-18 — `settlements.csv` has been frozen
(dead) since, with every daily run logging `"No candidates matched ...
nothing written."` and settling nothing to the file. The same cutover froze
`logs/live_trades.jsonl` (see the #609 section below); this is the same bug
class hitting the CSV settlement leg instead.

Additionally, `settlements.csv` never carried `p_yes_raw`/`ev_no_raw`
(pre-#564 schema — #564 added those columns to the DB tables, not the CSVs)
and has no header row, so even revived it could not serve the #682 shadow
report.

**Decision (issue #683): deprecate, don't fix.** Settlement truth is
DB-first — the `settlements` table (`src/data/settlements.py`,
`record_settlement`) and same-row `trades` settlement (see below) are
healthy and unaffected. `settle_yesterday()` and the `python -m
src.scripts.settle <date>` manual path no longer read `candidates.csv` or
write `settlements.csv`; they log a single `"CSV settlement leg is
deprecated (#683)"` info line and proceed straight to DB settlement.

Former remaining consumer: `scripts/prob_cap_shadow_report.py` used to read
`logs/settlements.csv` (via `SETTLEMENTS_CSV` in `src/config.py`) as one of
its data sources for the #682 report, tolerating a missing or stale file
(`rotated_sources()` skips nonexistent paths). That script was retired in
issue #1550 (the `MODEL_PROB_CAP` decision it tracked closed on 2026-11-10),
so `settlements.csv` now has no remaining readers anywhere in the codebase.

### Live-trade settlement is DB-driven (issue #609)

`settle_live_trades()` used to rewrite `logs/live_trades.jsonl` in place. That
file was frozen from 2026-06-16 once log rotation moved writes to dated files
(`live_trades.YYYY-MM-DD.jsonl`), so every nightly run silently settled
nothing while `outcome='filled'` live rows accumulated in the DB with
`pnl=NULL, settled_at=NULL`.

Settlement is now DB-driven, mirroring `settle_shadow_trades()`:

- Selects `mode='live' AND outcome='filled' AND settled_at IS NULL` from the
  `trades` table via `db.get_unsettled_live_trades()`.
- Matches each row to the target date via the `end_date` column (populated at
  order-placement time from the market's `endDate`) or, for legacy rows
  written before that column existed, the station-local calendar date of
  `ts` (`STATION_TZ` + pytz).
- PnL: `shares = capital_before / (actual_price/100)`; full win pays
  `(100 - actual_price)` per share, full loss pays `-actual_price` per share;
  NO wins when the bracket is **not** hit. Identical formula to the old
  JSONL path.
- Sold (early-exit) positions are never double-settled: the sell path flips
  the *same* row from `outcome='filled'` to `outcome='sold'` (matched by
  `order_id`), so it's excluded from the unsettled-live query rather than
  re-settled.
- `live_trades.jsonl` is enrichment-only going forward: `_write_db_settlements()`
  (the `settlements`-table writer) reads it via `iter_rotated_jsonl()` so it
  still sees rotated per-day files, and any JSONL read/write failure is
  logged and swallowed — it can never block DB settlement.

Each run logs a summary line of the form:

```
[settle] settled <N> live trade(s) from DB for <date> (<M> skipped[: reason; reason; ...])
```

### One-off: backfilling stranded live settlements (issue #609)

`src/scripts/backfill_live_settlements.py` settles the live trades stranded
by the bug above (42+ rows from 2026-06-20 onward at the time of the fix). It
calls the exact same `settle_live_trades()` function used nightly — for each
stranded date it builds a truth dict from the DB `observations` table
(MAX(temp_f) per station's LOCAL calendar day, since the live METAR fetch
used for normal settlement only looks back ~48h) and hands it to
`settle_live_trades()`, so backfill and nightly settlement logic can never
diverge. Any (date, station) with no observations on record is **skipped and
reported**, never guessed.

```bash
# Default range: 2026-06-20 (first stranded date) -> yesterday
python -m src.scripts.backfill_live_settlements

# Preview only -- runs against a throwaway copy of the DB; the real
# database file is only ever opened to be copied, never written.
python -m src.scripts.backfill_live_settlements --dry-run

# Explicit range
python -m src.scripts.backfill_live_settlements --from 2026-06-20 --to 2026-07-03

# Against a non-default DB path (defaults to $DB_PATH or data/meteoedge.db)
python -m src.scripts.backfill_live_settlements --db-path /path/to/meteoedge.db
```

Safe to run more than once: settlement only ever selects `settled_at IS NULL`
rows, so a rerun after a successful pass finds nothing left to settle for
dates it already covered.

### Shadow-trade settlement and direction (issue #610)

`settle_shadow_trades()` (part of the daily settlement run) resolves shadow
rows against the daily HIGH fetched from METAR history. Rows with
`direction='low'` (low-market candidates, e.g. "lowest temperature") **cannot**
be settled against the daily high without producing spurious results, so
they are skipped and counted rather than resolved. Each run logs a summary
line of the form:

```
[settle] settled <N> shadow trade(s) for <date> (skipped <M> direction=low row(s))
```

`M` should track roughly the volume of low-side shadow candidates logged
that day; a growing, never-settled backlog is expected until daily-LOW
truth settlement lands (Epic C, issues #458/#452). This is advisory-only —
`compute_promotion_bar()` also filters to `direction='high'` explicitly, so
unsettled or mislabeled low-side rows cannot enter the Wilson promotion
statistics either way.

### One-off: quarantining mislabeled shadow rows

`src/scripts/quarantine_mislabeled_shadow_trades.py` is a one-shot,
idempotent script for correcting a specific set of shadow rows that were
inserted with the wrong `direction` before the #610 fix landed (the shadow
upsert previously dropped `direction`, defaulting every candidate — including
low-side ones — to `'high'`). For each row it verifies the row's
station/side/bracket match the expected values before touching it, then sets
`direction='low'`, `settled_at=<now>`, `pnl=NULL`, and a `close_reason` note
so the row is excluded from all shadow statistics.

```bash
# Preview only
python -m src.scripts.quarantine_mislabeled_shadow_trades --dry-run

# Apply
python -m src.scripts.quarantine_mislabeled_shadow_trades

# Against a non-default DB path
python -m src.scripts.quarantine_mislabeled_shadow_trades --db-path /path/to/meteoedge.db
```

Safe to run more than once — already-quarantined rows are detected and
skipped. If any row's station/side/bracket does not match what the script
expects, it refuses to touch that row, reports a mismatch, and exits
non-zero so the operator can investigate before re-running.

### One-off: merging duplicate open_positions rows (issue #611)

Before the live entry guard landed, the bot could re-enter a bracket it
already held on every poll, leaving multiple `open_positions` rows for the
same `token_id` (three rows for one WMKK token on 2026-07-03).
`src/scripts/merge_duplicate_open_positions.py` collapses each such token to
a single row:

- `shares` summed across all rows
- `entry_price` = share-weighted average, rounded to the nearest cent
- `entry_ts` = earliest across the rows
- `id`/`trade_id`/`order_id` kept from the earliest-entry row
- most protective `stop_loss_cents` (highest) / `take_profit_cents` (lowest);
  a warning is printed whenever duplicate rows disagreed

The extra `trades`-table rows from the stacked orders are deliberately left
untouched — settlement (#609) handles those independently. Exits are
unaffected either way: every sell path already groups fills by token and
sells the whole position in one order.

```bash
# Preview only
python -m src.scripts.merge_duplicate_open_positions --dry-run

# Apply
python -m src.scripts.merge_duplicate_open_positions

# Against a non-default DB path (defaults to $DB_PATH or data/meteoedge.db)
python -m src.scripts.merge_duplicate_open_positions --db-path /path/to/meteoedge.db
```

Idempotent — a second run finds no duplicates and exits 0. If rows for one
token span different stations or sides (data corruption), the script refuses
to merge that token and exits non-zero.

### Re-running Settlement

If settlement fails or incomplete for a date:

```bash
# Trigger manually
sudo systemctl start meteoedge-settle.service

# Or re-settle a past date
python -m src.scripts.settle 2024-06-01

# View logs
sudo journalctl -u meteoedge-settle.service -f
tail -f logs/settle.log
```

---

## Recovery & Restart

### In-Memory State Lost on Restart

The RiskManager maintains in-memory daily state (daily P&L, open position count). On restart:
- The `risk_state` table in the database preserves daily P&L per trade_date
- Open positions are recovered from the `open_positions` table in the database
- Risk manager is re-initialized from the database; the prior day's state is not reloaded

```python
# In src/scripts/run.py, main()
db = Database()
open_positions = db.get_open_positions()
if open_positions:
    print(f"[startup] recovered {len(open_positions)} open position(s) from DB")
```

### State in Database (Persisted)

The SQLite database (`data/meteoedge.db`) persists:

**observations** — All METAR observations and high-frequency weather data
- Indexed by station and timestamp
- Includes computed daily high temperatures
- Used for intraday correction and model input

**trades** — All executed trades (paper or live)
- Indexed by station, timestamp, and mode
- Includes entry price, actual fill price, slippage, predicted edge, outcome, P&L
- Used to compute statistics and validate settlement

**settlements** — Outcomes of resolved markets
- One row per market (unique on ticker)
- Includes actual daily high, resolved YES/NO, final market price
- Used for reconciliation and P&L verification

**open_positions** — Positions currently held
- One row per open order
- Includes entry price, shares, stop-loss, take-profit thresholds
- Cleared on exit (take-profit, stop-loss, or market resolution)

**risk_state** — Daily P&L and position counts
- One row per trade_date
- Stores accumulated daily_pnl and open_position_count
- Survives restart; used to enforce daily loss limit

**candidates** — Trade candidates evaluated each poll
- Includes all metrics: bracket, predicted_price, confidence, minutes_to_settlement, etc.
- Used for backtesting and trade analysis

**Other tables** — model_weights, model_forecast_log, intraday_corrections, taf_windows
- Support model training and forecast tracking

### Reconciliation on Restart (Live Mode)

On restart in live mode, `_sync_open_orders()` reconciles two sources:

1. **Exchange state**: Queries Polymarket CLOB for open GTC orders still pending
2. **DB state**: Reads today's filled positions from `open_positions` table

The bot rebuilds `_open_orders` set from both sources to prevent duplicate fills.

### Order Timeout Reconciliation

GTC (Good-Till-Canceled) limit orders sometimes fill after the 5-minute wait window expires. The `_reconcile_timeout_fills()` function:
1. Reads `live_trades.jsonl` for records with outcome='timeout'
2. Fetches the wallet's current holdings via Polymarket data API
3. Patches records where the token is in the wallet to outcome='filled'
4. Rewrites the file, restoring visibility to take-profit and stop-loss monitors

---

## Logging

### Log Files (Appended)

Systemd appends logs to files in `logs/`:

| File | Source | Contents |
|------|--------|----------|
| `logs/bot.log` | meteoedge.service | Polling loop, market scans, trade execution |
| `logs/bot.YYYY-MM-DD.log` | meteoedge-rotate-logs.timer (daily) | Rotated/archived bot.log (365-day retention) |
| `logs/bot.YYYY-MM-DD.log.gz` | meteoedge-rotate-logs.timer (daily) | Compressed archived bot.log |
| `logs/settle.log` | meteoedge-settle.service | Daily settlement (outcomes, P&L) |

**View live:**
```bash
tail -f logs/bot.log
tail -f logs/settle.log
```

### Journald Logs (Systemd)

Logs are also captured by journald (systemd's journal):

```bash
# View bot logs in real time
sudo journalctl -u meteoedge.service -f

# View last 50 lines
sudo journalctl -u meteoedge.service -n 50

# View logs since last boot
sudo journalctl -u meteoedge.service -b

# View logs for the past hour
sudo journalctl -u meteoedge.service --since "1 hour ago"
```

### Log Rotation (bot.log)

`bot.log` is rotated daily by the `meteoedge-rotate-logs.timer` systemd unit to prevent unbounded growth.

**Rotation details:**
- **Schedule**: Daily at 00:05 UTC (before market opens)
- **Method**: Copytruncate (safe for systemd's `StandardOutput=append:` targets)
- **Retention**: 365 days (matches snapshot/audit-trail retention policy)
- **Compression**: Files compressed after 1 day, deleted after 365 days
- **Ownership**: Automatically fixed to `p0k5:p0k5` (from root:root)

**Check rotation status:**
```bash
sudo systemctl status meteoedge-rotate-logs.timer
sudo systemctl list-timers meteoedge-rotate-logs.timer
sudo journalctl -u meteoedge-rotate-logs.service -n 20
```

**View archived logs:**
```bash
# Recent dated logs (plaintext)
ls -lh logs/bot.*.log | tail -10

# Compressed archived logs
ls -lh logs/bot.*.log.gz | tail -10

# Decompress and view an old log
gunzip -c logs/bot.2026-08-10.log.gz | tail -50
```

**For detailed deployment and troubleshooting information, see [`DEPLOY_BOT_LOG_ROTATION.md`](DEPLOY_BOT_LOG_ROTATION.md).**

### Structured Log Files (JSONL)

In addition to appended log files, the bot writes structured data to JSONL files in `logs/`:

| File | Contents | Columns |
|------|----------|---------|
| `logs/candidates.csv` | Trade candidates per poll | ts, station, ticker, bracket_low/high, side, predicted_price, market_price, confidence, minutes_to_settlement, flagged_first |
| `logs/snapshots.jsonl` | Market state snapshots during evaluation | ts, station, ticker, bracket, p_yes, ev_yes, ev_no, and orderbook state |
| `logs/live_trades.jsonl` | All live (real) trades executed | ts, order_id, station, ticker, side, entry price, actual fill price, outcome, pnl, and exit reason if sold early |
| `logs/position_snapshots.jsonl` | Intraday position monitoring | ts, ticker, no_token_id, bracket, current entry/bid/ask, model re-evaluation, fair value |
| `logs/settlements.csv` | **Deprecated (#683), no longer written.** Frozen since 2026-06-16; settlement truth is now DB-first (`settlements`/`trades` tables). | candidate row + actual_high, yes_won, candidate_won, pnl_cents |

### Diagnosing Issues

**First three things to check when the bot misbehaves:**

1. **Is the bot running?**
   ```bash
   sudo systemctl status meteoedge.service
   sudo journalctl -u meteoedge.service -n 20
   ```

2. **Are there API errors?**
   ```bash
   tail -f logs/bot.log | grep -i error
   tail -f logs/bot.log | grep -i "polymarket\|clob\|timeout"
   ```

3. **Is the database locked or corrupted?**
   ```bash
   ls -lh data/meteoedge.db data/meteoedge.db-wal data/meteoedge.db-shm
   sqlite3 data/meteoedge.db "SELECT COUNT(*) FROM trades;"
   ```

### Log Levels

The bot uses standard Python logging via `logging` module. The main output is printed to stdout/stderr (captured by journald and appended to `logs/bot.log`).

**Common log prefixes:**
- `[run]` — Main polling loop
- `[<STATION>]` — Station-specific data (METAR, forecasts, scans)
- `[polymarket]` — Polymarket API calls
- `[live]` — Live trading execution
- `[paper]` — Paper trading simulation
- `[risk]` — Risk manager decisions
- `[orders]` — Order state tracking
- `[settle]` — Settlement process
- `[snap]` — Position snapshots
- `[tp]` — Take-profit exits
- `[exit]` — METAR stop-loss exits (currently disabled)
- `[balance]` — USDC balance checks
- `[reconcile]` — Timeout fill reconciliation

---

## Monitoring & Alerts

### Dashboard

Access the web dashboard at `http://<machine-ip>:8000` to view:
- Open positions (symbol, entry price, current bid/ask)
- Cash balance
- Mark-to-market P&L
- Trading statistics (win rate, ROI, P&L over time)

### Email Alerts

AlertManager sends email notifications on these conditions:
- Daily loss exceeds `RISK_DAILY_LOSS_LIMIT_EUR`
- Drawdown exceeds `RISK_DRAWDOWN_STOP_PCT`
- No poll has run in the past 30 minutes (poll-missed alert)

Configure email via env vars (see `.env.example`).

Separately, the daily health report (below) WARNs if any of `poll_runs`,
`candidates`, `scan_decisions`, `observations`, or `model_forecast_log` stops
receiving writes — a table can silently stop being written to while the poll
loop itself keeps running and the poll-missed alert above stays quiet (issue
#1237: `scan_decisions` went a month with no writes and no alert).

### Manual Monitoring

Check the bot's health continuously:

```bash
# Is the service running?
sudo systemctl is-active meteoedge.service

# Last 10 polls (look for error lines)
tail -f logs/bot.log | grep "=== Poll"

# Check open orders on the exchange
# (Requires Polymarket API credentials)

# Is the dashboard responding?
curl http://localhost:8000/status
```

### Ladder Mass Conservation (M3 window integrity)

```bash
cd ~/MeteoEdge && bash scripts/run_m3_diagnostics.sh
```

**Read-only.** Opens no database connection and writes nothing under `logs/` or `data/`. Run it
on the bot host before the M3 decision gate, and any time bracket-probability code changes.

**What it checks.** A gap-free bracket ladder must sum to ~1.0. Nothing else in the stack asserts
that against production data, and its absence is how two independent probability-mass defects
(#917, #920) survived for weeks in `p_yes_raw` — the exact quantity the M3 gate scores. Reads
`logs/bracket_evals.*.jsonl`, **not** `scan_decisions`, which upserts on
`(station, ticker, date)` and so assembles "ladders" from brackets observed at different times.

**What the wrapper does**, in order: refuses to start if any *tracked* file is modified (the
working tree on this host is production); fast-forwards master so the report describes the
deployed code; runs the diagnostic; publishes the output to the `claude/m3-diagnostics-output`
branch so it can be read from a phone; and returns the checkout to master via an EXIT trap on
every path, including failures. Untracked files are left alone. If the push fails the full
report is printed instead of being stranded on the host.

**Reading the verdict.** Expect `VERDICT: mass conserved from 2026-08-06` and every cut level
(`none` / `bottom` / `top` / `both`) at ~1.00.

| Symptom | Meaning |
|---|---|
| A day conserves mass **uncensored** but not **censored** | A truncation is being applied without renormalising — #920's signature. Expected before 2026-08-06; **after it, a regression** |
| `top` or `both` deficient while `none` is healthy | The upper-envelope cut is losing mass. This is the expensive one (~15%, vs ~3% for the bottom cut) |
| 1.0 °F-wide ladders still appearing | The #917 parser fix is not deployed — bracket width fingerprints the code version (1.0 °F pre-fix, 2.0 °F post-fix, 1.8 °F = °C) |
| `VERDICT: no clean day` | **Stop the M3 clock.** The gate must not run on this window |
| `VERDICT: REGRESSION -- clean from <date>, N bad day(s) since` | A day **after** the clock start has a deficient ladder that could not be excused. Every station-day since the first bad day is suspect. The offending ladders are named beneath the verdict — go look at them |
| `N short ladder(s) excused (no open tail bracket)` | **Not an alarm.** These ladders lack an open-ended `[-50, lo)` or `[hi, 200)` cap, so the market offered nowhere for that tail's mass to go and they cannot reach 1.0 however correct the arithmetic. Common on next-day markets, which Polymarket lists incrementally |
| `+Nexc` in the kind table | Same thing, per ladder kind. The `bad` count beside it is judged ladders only, so the table always agrees with the verdict |

**Why excused ladders are not judged.** A ladder missing a tail bracket is
measuring Polymarket's listing, not our probabilities. Judging it would fire
most mornings — and a check that cries wolf daily is a check that gets ignored,
which is exactly how #917 and #920 both survived for weeks. The exemption is
deliberately narrow, and keyed on the **bracket ranges present**, never on the
probabilities in them:

- a coverage-limited ladder that *does* conserve still counts as ordinary evidence;
- an **excess** is never excused — missing brackets can only lose mass;
- **#920 would still be caught in full**, because it zeroed brackets that still
  existed, leaving both tails open and the ladder judgeable;
- a day with no judgeable ladder at all does **not** pass — absent evidence has
  never been a pass in this tool.

Extra arguments are forwarded to the diagnostic, so `--since 2026-07-24` re-reads the void first
window. Without `--since` it defaults to `M3_CLEAN_DATA_CLOCK_START` — see `docs/REMEDIATION_PLAN.md`,
M3 section.

### EMOS-Shadow-vs-Market Skill Test (issue #1041)

```bash
python -m src.scripts.emos_shadow_vs_market_report --since 2026-08-06
```

**Read-only, manually invoked only — not wired into cron/CI/the bot's runtime.** Opens
`data/meteoedge.db` through a read-only connection (`mode=ro` plus a write-denying SQLite
authorizer, `src.scripts.emos_shadow_reconstruction.ReadOnlyDatabase`) and is safe to run
alongside the live bot at any time, including during an active M3 clean-data collection window —
it cannot affect the M3 gate.

**What it answers.** M3 (`bss_market_vs_model_report.py --population all-bracket`) scores only
the legacy served model (fixed sigma=2.0, `p_yes_raw`); EMOS is 100% shadow, so nothing it
computes has ever reached `bracket_evals` and a negative M3 verdict says nothing about EMOS one
way or the other. This script reconstructs the probability EMOS shadow's *current* coefficients
would have assigned to every bracket already in the M3 window (calling `apply_emos`,
`resolve_sigma_raw`, and `true_probability_yes` directly rather than re-deriving their math) and
scores it against the market with the exact same methodology M3 uses — imported from
`bss_market_vs_model_report.py`, which this script does not modify.

**Output:** `backtest_results/emos_shadow_vs_market_<date>.md` — never
`bss_market_vs_model_pass1_*`/`pass2_*`, which are the actual M3 gate artifacts.

**Read every report with these two caveats** (also rendered into the report itself, always):

1. Every city is at roughly 28 of the 60 `EMOS_MIN_SAMPLES_PROMOTION` CRPS-logged shadow days
   required for promotion in this window — this scores an undertrained model. Treat any BSS the
   same way Pass 1 is treated: directional, not a verdict, in either direction.
2. The `sigma_source='ensemble'` coefficients used here were fit against rows that were actually
   scored with fixed sigma=2.0 (`ensemble_sigma_f` was never populated in this window), so this
   result reflects EMOS's `(a, b)` mu-correction only, not the sharper-sigma model issues #885/#893
   are meant to eventually produce.

`--since` defaults to `2026-08-06`, the same window M3 uses, for direct comparability of the two
BSS numbers; pass a different date to re-window. Scoped to same-day, high-direction rows only —
see `src.scripts.emos_shadow_reconstruction.reconstruct_bracket_row`'s docstring for what is out
of scope (next-day and low-direction rows) and why.

### Copy-signal skip reasons (issue #1314)

The daily health report has a **Copy-trading skipped signals (last 24h)** section: per wallet, how many
signals were `placed` vs `skipped`, and the skipped count per reason (counts only). Read a wallet's
paper P&L alongside this line — skipped signals are excluded from its record, so the denominator is
incomplete by exactly that many trades (same caveat as stuck positions, #1301).

**Trend basis:** the last 24h count versus the average daily count over the preceding 7 days. `NEW` =
at least 5 in 24h and none in the baseline; `SPIKE` = at least 5 and >= 3x the baseline daily average;
otherwise `STEADY` (a wallet steadily dropping 30/day reads `STEADY`, one that dropped 30 once reads
`NEW`/`SPIKE`). The verdict line gets a WARN only for structural or unknown-class skips; routine
reasons never raise it. Source: `src/data/copy_skip_reasons.py` (the vocabulary table is the code).

| skip_reason | class | meaning |
|---|---|---|
| `non_binary_outcome_index` | **structural** | multi-outcome market (index 2+); the engine only models binary markets — the wallet's strategy cannot be represented |
| `missing_outcome_index` | **structural** | trade tape gave no usable outcome side |
| `below_min_entry_price` | routine | source price under `COPY_MIN_ENTRY_PRICE` |
| `duplicate_market_exposure` | routine | wallet already holds an open position in the market |
| `opposite_side_above_parity` | routine | opposite side already held above parity |
| `wallet_exposure_limit` / `total_exposure_limit` | routine | per-wallet / total exposure cap reached |
| `wallet_newly_followed` | lifecycle | first poll of a newly followed wallet; history is not copied |
| `market_resolved` | lifecycle | market already resolved when the trade was seen |
| `circuit_breaker_daily_loss` / `circuit_breaker_drawdown` | breaker | paper breaker tripped (account-level) |
| anything else | unknown | not in the vocabulary (new reason or typo) — flagged WARN so it cannot hide |

**Accepted structural skips (#1390).** A permanent WARN trains readers to ignore the section, so known,
reviewed structural skips can be listed in `ACCEPTED_STRUCTURAL` in `src/data/copy_skip_reasons.py`, keyed
by `(wallet address prefix, reason)` (empty prefix = every wallet) with the accepting issue/PR and a
rationale. An accepted skip still renders, annotated `accepted (#NNN)`, but no longer raises the verdict.
It warns again if it is `NEW` or `SPIKE` (>= 3x its baseline), and any unknown reason or unlisted
structural reason warns as before. Seeded entry: `0xbca08c1b` / `non_binary_outcome_index` (#1390). To
accept another, add an entry in a PR that cites the issue recording the decision; classification of the
reason itself is unchanged. Verify with `python -m src.scripts.daily_health_report --dry-run`.

Live-side reasons (`copy_live_positions.rejected_reason`) are classified separately by the dashboard
and are not part of this section.

---

## Concurrent Writers & Busy Timeout (issue #1232)

`data/meteoedge.db` is a single SQLite file with **seven concurrent writer
processes**: `meteoedge` (weather loop + dashboard, continuous),
`meteoedge-copy-signals` (every 60s), `meteoedge-copy-settle` (every 15
min), `meteoedge-copy-live-settle` (timer), `meteoedge-copy-health` (daily
03:56), `meteoedge-copy-screening` (daily 04:00, can run for hours), and
`cryptoedge` (continuous). Every one of them constructs its own `Database`
(`src/data/db.py`), and WAL mode (`PRAGMA journal_mode=WAL`, never
changed) keeps readers from blocking writers — but **writer-vs-writer
access still serialises**: only one process can hold the write lock at a
time.

`Database.__init__` sets an explicit busy timeout of 30 seconds
(`_BUSY_TIMEOUT_SECONDS` in `src/data/db.py`, applied via both
`sqlite3.connect(timeout=...)` and `PRAGMA busy_timeout`) instead of
relying on the Python `sqlite3` module's 5-second default. This makes a
writer that finds the lock already held **wait** up to 30s rather than
immediately raise `sqlite3.OperationalError: database is locked`. The
2026-09-27 `meteoedge-copy-screening` run hit exactly this at the old 5s
default and died after 8h11m having completed only 30 of 50 wallets.

30 seconds is a large margin over an ordinary WAL checkpoint, not a fix
for genuine contention: if a writer holds the lock for longer than that
(e.g. a code path that keeps a write transaction open across a slow
network call), the failure returns. If you see `database is locked` after
this change, first check whether any recently-changed code path executes
a network call (HTTP fetch, `fetch_market_resolution`, CLOB order
placement, etc.) while still inside a `db._lock` block or an open SQLite
transaction — see `copy_signal_loop.py`'s `_handle_buy_trade` for the
established "no network I/O under the lock" convention to follow.

---

## Troubleshooting

### Bot Exits or Restarts Repeatedly

```bash
# Check the error
sudo journalctl -u meteoedge.service -n 50

# Common causes:
# 1. API key invalid: POLYMARKET_API_KEY or L2 credentials missing/wrong
# 2. Database locked: another process held data/meteoedge.db's write lock
#    for longer than the 30s busy timeout -- see "Concurrent Writers &
#    Busy Timeout (issue #1232)" above
# 3. Network: Cannot reach Polymarket or weather APIs

# Restart the bot
sudo systemctl restart meteoedge.service
```

### Settlement Fails

```bash
# Check logs
tail -f logs/settle.log

# Common causes:
# 1. NWS API unreachable: METAR fetch failed (transient, retry later)
# 2. Missing candidates.csv: No trades on the target date
# 3. Database error: Check "Database locked" above

# Retry settlement manually
python -m src.scripts.settle 2024-06-03
```

### Dashboard Unreachable

```bash
# Check if service is running
sudo systemctl status meteoedge.service   # the dashboard runs inside it

# Check the port
sudo netstat -tlnp | grep 8000

# Restart the dashboard (it lives inside the bot process)
sudo systemctl restart meteoedge.service
```

### No Candidates Generated

```bash
# Check bot logs
tail logs/bot.log | grep "\[polymarket\]"

# Check that at least one station is in active hours
# (See STATION_ACTIVE_HOURS in src/config.py)
python3 -c "from src.config import STATION_ACTIVE_HOURS; import datetime; print(datetime.datetime.now().hour)"

# Manually run one poll to debug
python -m src.scripts.run --once 2>&1 | head -50
```

### Position Not Closed After Settlement

1. Check if the market actually resolved:
   ```bash
   sqlite3 data/meteoedge.db "SELECT ticker FROM settlements WHERE DATE(ts) = '2024-06-03';"
   ```

2. Check if the trade was in the database:
   ```bash
   sqlite3 data/meteoedge.db "SELECT ticker, outcome FROM trades WHERE DATE(ts) = '2024-06-03';"
   ```

3. Manually re-settle:
   ```bash
   python -m src.scripts.settle 2024-06-03
   ```

---

## Maintenance

### Rotating Logs

Systemd appended logs grow indefinitely. Set up log rotation:

```bash
# Create /etc/logrotate.d/meteoedge
sudo tee /etc/logrotate.d/meteoedge <<EOF
/home/p0k5/MeteoEdge/logs/*.log {
    daily
    rotate 30
    compress
    delaycompress
    notifempty
    create 0644 p0k5 p0k5
}
EOF

# Test it
sudo logrotate -f /etc/logrotate.d/meteoedge

# Verify rotation happened
ls -la logs/bot.log*
```

### Database Maintenance

The SQLite database uses WAL (Write-Ahead Logging) for performance. Periodically checkpoint the WAL:

```bash
sqlite3 data/meteoedge.db "PRAGMA optimize; VACUUM;"
```

### Archive Old Data

Export and archive old trades/candidates/settlements:

```bash
# Export trades older than 30 days
sqlite3 data/meteoedge.db ".mode csv" ".output archive_trades_$(date +%Y%m%d).csv" \
  "SELECT * FROM trades WHERE DATE(ts) < DATE('now', '-30 days');"

# Delete archived records from DB
sqlite3 data/meteoedge.db "DELETE FROM trades WHERE DATE(ts) < DATE('now', '-30 days');"
```

### Syncing Production Data to a Desktop (issue #1230)

`logs/` and `data/` on a developer desktop are **copies** of the host's files.
`scripts/Fetch-RemoteData.ps1` refreshes them over SSH, incrementally. Nothing
runs on the host except a short-lived Python worker the script uploads to
`/tmp` and deletes afterwards; it **never writes to the host's databases**.

```powershell
powershell -File scripts\Fetch-RemoteData.ps1            # normal refresh
powershell -File scripts\Fetch-RemoteData.ps1 -DryRun    # report, transfer nothing
powershell -File scripts\Fetch-RemoteData.ps1 -SkipDatabases      # logs/ only
powershell -File scripts\Fetch-RemoteData.ps1 -Only 'data/meteoedge.db,logs/bot.log'
powershell -File scripts\Fetch-RemoteData.ps1 -Full      # ignore state, refetch all
```

Use `powershell`, not `pwsh` — the desktop has Windows PowerShell 5.1 only.
Exit 0 on success, 1 on failure; it fails within seconds when the host is
unreachable or `REMOTE_*` is absent, rather than hanging.

**Why databases are safe to trust.** A live SQLite file in WAL mode cannot be
copied byte-for-byte while the bot writes it — that yields torn pages, and
pairing them with a `-wal` captured at another instant is worse. The script
instead has the host produce a consistent snapshot through SQLite (read-only
connection, single read transaction: it neither blocks nor is blocked by the
bot's writers), transfers only the 4 MiB blocks that differ from the local
copy, and digest-verifies the result before it replaces anything. `-wal` /
`-shm` are never transferred, and stale local ones are deleted. A local
`PRAGMA integrity_check` failure after a sync is therefore a real finding.

State lives in `.remote-sync-state.json` at the repo root (gitignored). Delete
it, or pass `-Full`, to force a complete verified refresh.

| `.env` variable | Default | Purpose |
|---|---|---|
| `REMOTE_HOST` | — | Host running the bot (required) |
| `REMOTE_USER` | — | SSH user (required) |
| `REMOTE_KEY_PATH` | — | SSH private key; `~` allowed (required) |
| `REMOTE_PROJECT_ROOT` | — | Repo path on the host (required) |
| `REMOTE_SYNC_DIRS` | `logs,data` | Which directories to sync |
| `REMOTE_SYNC_EXCLUDE` | _(none)_ | Globs never to transfer, e.g. `cryptoedge.db,*.bak*` — matched on the repo-relative path or the bare filename |
| `REMOTE_SYNC_DB_METHOD` | `backup` | `backup` = SQLite online backup API, preserves page layout so deltas stay small; `vacuum` = `VACUUM INTO`, compacts and is faster on the host but makes nearly every block read as changed |

Requires Python on the desktop (the repo venv is found automatically) and the
OpenSSH `ssh`/`scp` that ship with Windows. No `rsync` — it does not exist
there, which is why the delta is computed by the script itself.

**Note:** The deprecated `scripts/fetch_remote_data.sh` (rsync) copied live
databases byte-for-byte while the bot was writing them, producing torn/unreadable
copies. This fundamental flaw cannot be fixed in the rsync approach. Use
`scripts/Fetch-RemoteData.ps1` or `scripts/remote_sync.py` instead (issue #1239).

---

## Deployment Checklist

Before going live, verify:

- [ ] `.env` file present with all required credentials
- [ ] `POLYMARKET_API_KEY`, `POLYMARKET_L2_API_*`, `POLYMARKET_DEPOSIT_WALLET` set
- [ ] `ETHERSCAN_API_KEY` set for live copy-trading (issue #1345) -- without it the
      wallet-balance drift check can't verify external deposits/withdrawals; run
      `python -m src.scripts.verify_wallet_reconciliation` to confirm it's working
- [ ] `STARTING_CAPITAL_EUR` set to a safe amount (start with 100-500 EUR)
- [ ] `POSITION_SIZE_EUR` set appropriately (recommend 5-10 EUR per position)
- [ ] `RISK_DAILY_LOSS_LIMIT_EUR` set (recommend 10-20% of capital)
- [ ] Systemd units installed via `deploy/systemd/install.sh`
- [ ] Services enabled: `sudo systemctl enable meteoedge.service meteoedge-settle.timer`
- [ ] All services running: `sudo systemctl start meteoedge.service`
- [ ] Dashboard accessible at `http://localhost:8000`
- [ ] Settlement timer scheduled: `sudo systemctl list-timers meteoedge-settle.timer`
- [ ] Logs flowing: `tail -f logs/bot.log`
- [ ] Monitor first 7 days continuously before increasing capital

---

## Guardrail Telemetry

Three Stage-1 guardrails are instrumented and queryable via `GET /api/guardrail-events`:

### Forced exits (`close_reason = 'forced_exit'`)

Fires when a NO position is closed early because settlement is within
`FORCE_EXIT_MINUTES_TO_SETTLEMENT` minutes and bid depth is adequate.

- Queried from the `trades` table directly.
- **Alert threshold**: >5 forced exits per day suggests the exit window
  (`FORCE_EXIT_MINUTES_TO_SETTLEMENT`) may be too wide, or that markets are
  regularly held too close to settlement. Investigate position entry timing.

### Cap events (`event_type = 'cap_applied'`)

Fires when the model probability `p_yes` is clamped to the `[1−MODEL_PROB_CAP,
MODEL_PROB_CAP]` interval (default 5%–95%).

- Stored in `guardrail_events`.
- **Alert threshold**: >5 cap events per day per station suggests the model is
  frequently overconfident, which may indicate data quality issues or that
  `MODEL_PROB_CAP` is too tight for current market conditions.
  Consider raising `MODEL_PROB_CAP` or investigating the model inputs.

### Correction events (`event_type = 'correction_applied'`)

Fires when the rolling residual bias correction (`apply_residual_correction`)
shifts the ensemble mean by more than 0°F.

- Stored in `guardrail_events`.
- **Alert threshold**: `avg_delta_f` (average °F shift) persistently above ±3°F
  suggests the model has a systematic bias for that station. This is expected
  early in deployment; if it persists after 30+ settled days, review the
  forecast source weights via the DEB panel.

### Example query

```bash
curl http://localhost:8000/api/guardrail-events | python3 -m json.tool
```

```json
{
  "forced_exits": {"total": 12, "last_7d": 3, "by_station": {"KLAX": 5, "KORD": 7}},
  "cap_events":   {"total": 8,  "last_7d": 2, "avg_delta_p": -0.0312},
  "correction_events": {"total": 41, "last_7d": 9, "avg_delta_f": -1.4}
}
```

---

## EMOS Data Reset

### Background (Issues #422, #423, #424, #425)

Prior to 2026-06-25, the `model_forecast_log` table accumulated "nowcast snapshots" — end-of-day forecasts at a single hardcoded σ — which could not be used for EMOS calibration. The EMOS algorithm (`src/model/emos_calibration.py`) requires:

1. Forecast-vs-actual pairs at **fixed lead times** (e.g., 24-hour leads)
2. Realistic ensemble spread (σ) from source models (NWS, Open-Meteo, GFS)
3. At least **MIN_SAMPLES=60 triples** per city to fit meaningful calibration coefficients

### Reset Timestamp

When the new capture pipeline (#425) was deployed and confirmed healthy (24h of valid data), the pre-migration rows were archived to `model_forecast_log_legacy_v1` (migration #422) and a reset marker was inserted into the `bot_config` table:

```sql
-- Query the reset timestamp
SELECT value FROM bot_config WHERE key = 'model_forecast_log_reset_at';
```

**Reset date (UTC):** 2026-06-25T15:00:14.400085+00:00

### Expected Timeline to EMOS Readiness

- **First 0–10 days**: New pipeline captures forecasts at multiple lead times (24h, 12h, 6h, 3h).
- **Day 10–30**: DEB weighting (`src/model/deb_weighting.py`) falls back to equal weights (0.333 each) because only ~10 settlement rows are available.
- **Day 30–60**: DEB gains traction as settlement count reaches `_MIN_SAMPLES=10`.
- **Day 60+**: EMOS calibration becomes available; first cities ready for promotion are those with high daily-forecast cadence:
  - **Singapore (WSSS)**: High-cadence mss station, typically ready first (~day 60–75)
  - **Korean stations (RKSI, RKPK, RKPB, RKTU, RKNN)**: AMOS data, typically ready ~day 60–90
  - **North America (KORD, KLAX, KMIA, KBOS)**: METAR only (once-daily), typically ready ~day 90–120

### Data Quality Checks

Use the provided script to monitor EMOS data readiness:

```bash
python scripts/check_emos_data_quality.py [--db /path/to/db]
```

This script:
- Counts rows per (city, lead_hours, model) from `model_forecast_log`
- Flags cities with < 60 rows at 24h lead as "at risk"
- Projects estimated readiness date: reset_date + (60 - current_rows) days

### Impact on Live Trading

- **Before reset (legacy nowcasts)**: EMOS disabled; DEB uses empirical RMSE weights
- **After reset (new pipeline, <60 days)**: EMOS still disabled; DEB uses equal weights (0.333)
- **After 60 days**: EMOS shadow runs; coefficients calibrate; ready for promotion to active
- **Current mode** (`EMOS_DEFAULT_MODE="legacy"`): Live envelope still uses the legacy method until manually promoted

No trading halt is required. The reset affects only EMOS calibration; all live trading, risk limits, and settlement continue unchanged.

### Forecast-stack expansion: promote sequentially, never in parallel (2026-07-21 audit; updated after #759/#760 landed)

**Promote forecast stacks sequentially — finish baseline, then start an expanded stack (`hrrr_nbm`, `intl_ecmwf_icon`, `full`) on its own clean clock.** As of the 2026-07-21 audit this was *impossible* (two mechanics collided); both have since been fixed (**#759**, **#760**, merged 2026-07-21), so independent per-stack evaluation now works. The sequential plan below is still the correct, honest way to run it — do **not** switch the scored stack mid-collection expecting one shared promotion clock.

The two mechanics that used to block this, now resolved:

1. **CRPS promotion counter is now stack-aware (#759, landed).** `emos_crps_log` has a `forecast_source` column, and `get_emos_crps_count` / `emos_crps_logged_for_date` key on `(city, model_mode, forecast_source)`. Each stack accrues its own promotion samples, two stacks can log CRPS on the same calendar day without colliding, and the promotion guard counts only the **active** stack's evidence (legacy rows backfilled to `'baseline'`). Previously the counter was keyed on `(city, model_mode)` only, giving one shared shadow slot per city per day.

2. **Serving path now carries the active stack's members (#760, landed).** `_SERVING_MEMBERS` derives from the active `FORECAST_STACK` (no longer the hardcoded baseline pair), scan-time `WeatherState` carries the expanded channels (ECMWF/ICON/HRRR/NBM from `model_forecast_log`), and `emos_serving_mu` averages exactly the members training used. `test_serving_members_parity_guard` passes for `hrrr_nbm` and `intl_ecmwf_icon`, and baseline serving is byte-for-byte unchanged. Flipping `FORECAST_STACK` to an expanded stack no longer fails the parity guard structurally — **but it must stay `baseline` in production until an expanded stack is actually being promoted** (this is parity plumbing, not a promotion).

**Correct sequence for the forecast-stack milestone:**

1. Finish and promote **baseline** EMOS first (~mid-Sept on clean, matched evidence). Baseline keeps accruing regardless of the below.
2. ~~Land #759 (stack-aware CRPS counter) and #760 (scan-time serving-member plumbing).~~ **Done** — both merged 2026-07-21; expanded stacks can now be shadow-evaluated *then* promoted independently.
3. Start expanded collection with a deliberate `scripts/reset_emos_data.py` reset so the expanded stack gets a clean 60-day clock on matched evidence. This **does** cost a fresh 60 days for the expanded stack, and that is correct — it prevents baseline's samples from masquerading as expanded's. It is not a "lost" reset; it is the honest start of the expanded stack's own clock.

Before a blanket promotion, triage the cities where EMOS is worse than legacy (**#762**, done 2026-07-21): EMOS beat legacy in 23/30 cities but regressed on Jinan, Shenzhen, Tel Aviv, and Manila. Triage outcome — **hold** Jinan (dead feed since 07-17), Shenzhen (2-hourly obs undershoots the daily-high label), and Tel Aviv (genuine regression, stable ~0.5 CRPS gap); **resume-and-recheck** Manila (~1–2 weeks; narrowing gap, EMOS edged ahead on 07-21). Holds enforced via `emos_mode_override` at promotion time. Follow-ups: **#765** (Jinan repair/delist), **#766** (Shenzhen cadence/bias), **#767** (Tel Aviv fit diagnostics).

---

## Architectural Decisions

### DB `open_positions` as Single Source of Truth (2026-06-20)

**Decision:** The dashboard reads open position enrichment (station, bracket, predicted_price) **exclusively** from the `open_positions` DB table via the existing endpoint `/api/portfolio`. The JSONL audit trail (`logs/live_trades.*.jsonl`) is write-only and is never consulted for the dashboard read path.

**Rationale:**
- The database table is the canonical state, written by `order_manager.sync_open_orders()` at poll start
- JSONL is for replay and debugging, not for live dashboard rendering
- Separating concerns (DB for state, JSONL for audit) simplifies reconciliation logic and prevents fallback cascades

**Impact on future agents:**
- Do not re-introduce a JSONL fallback for `station`, `bracket_low`, `bracket_high`, or `predicted_price` in the dashboard
- If enrichment is missing from open_positions, the root cause is in sync_open_orders or the trades table, not in JSONL
- Any changes to position enrichment logic must update both the DB write path and the dashboard read path consistently

**Reference:** See `docs/design/open-positions-source-of-truth.md` for the full architecture spec.

### Per-Channel `sigma_f` Sourcing Policy (issue #555)

**Decision:** `model_forecast_log.sigma_f` must either carry a genuine dispersion
signal or be an honestly-`NULL` "we don't have one" — never a silently-invented
number. Prior to #555, `compute_ensemble_sigma()` (which applies
`SIGMA_FLOOR_F=1.0°F`) was called directly at GEFS capture time and its
*floored* return value was persisted verbatim: 240 of 345 GEFS rows sat at
exactly the 1.00°F floor, destroying the real ensemble-spread signal EMOS
needs to learn its spread coefficient `d` (`σ_calibrated = c + d·σ_ensemble`).

The fix splits capture-time and consumption-time sigma:

- **Capture time** (`src/scripts/capture_forecasts.py`): for the `gefs`
  channel, `raw_member_sigma()` (`src/model/ensemble_sigma.py`) computes the
  **unfloored** sample stdev of the raw ensemble members and persists it
  as-is — including genuine near-zero spreads — or `NULL` when fewer than 2
  members are available.
- **Consumption time** (live probability/trading, EMOS shadow
  self-calibration, etc.): `compute_ensemble_sigma()` is unchanged — it still
  applies `SIGMA_FLOOR_F` (and the historical-calibration regression when
  enough history exists). Its behavior and output are identical to
  pre-#555 for the same inputs; no existing or future caller of that function
  sees any behavior change.

**Committed per-channel decision table:**

| Channel | Decision | Rationale |
|---|---|---|
| `nws` | Derive | Climatological σ keyed on `lead_hours` (see `src/data/nws.py:_nws_sigma_for_lead`) — a documented static per-lead dispersion table, not a raw ensemble, but a real signal. |
| `open_meteo` | Derive | Cross-model stdev across 4 constituent NWP runs (`ecmwf_ifs04`/`gfs_seamless`/`jma_seamless`/`best_match`) — genuine multi-model spread. |
| `gfs` | NULL | Single deterministic run (#548); no ensemble or multi-model spread exists to derive from. **#824 investigation:** the 1170/3546 historical rows with non-NULL `sigma_f` predate PR #563 (merged 2026-07-02), when `fetch_gfs_with_spread()` literally called `fetch_open_meteo_with_spread()` — i.e. the `gfs` channel duplicated the `open_meteo` multi-model spread. This is expected historical data, not a live bug: every row captured since #563 is correctly NULL. |
| `gefs` | Derive (raw, unfloored) | Raw stdev of the ~30 GEFS members — the one true ensemble-member spread captured. `SIGMA_FLOOR_F` is applied only at consumption (`src/model/ensemble_sigma.py::compute_ensemble_sigma`), never at capture. |
| `hrrr` | NULL | Single deterministic run, hourly grid only; no member spread. A lagged-run spread (diff between consecutive HRRR cycles) could be derived but requires additional cycle-history plumbing not yet built — left NULL rather than inventing a static number. Revisit if a future issue adds lagged-run ingestion. |
| `nbm` | NULL | NBM itself blends models internally but the open endpoint used here exposes only the point forecast, not its internal spread — left NULL rather than a fabricated constant. **#824 investigation:** NOAA does publish an NBM "qmd" percentile file (10th/25th/50th/75th/90th pct) — a genuine spread proxy without a full ensemble — but it's a distinct GRIB product/variable not yet in `grib_cache.SUPPORTED_VARS`; scoped as its own follow-up issue. |
| `ecmwf` | Derive (raw, unfloored) | **Updated by #824.** `forecast_high_f` still comes from ECMWF Open Data's "oper" (HRES deterministic) product, but `sigma_f` is now the raw stdev of the separate "enfo" ENS product's ~51 members (`fetch_ecmwf_ensemble_spread()` in `src/data/ecmwf_open.py`). The pre-#824 assumption that Open Data doesn't expose the ECMWF ensemble was incorrect — it's exposed under a different `product=` than the deterministic run (confirmed via herbie's bundled ECMWF template, `herbie/models/ecmwf.py`, `PRODUCTS = {"oper": ..., "enfo": ...}`). NULL when the ENS cycle/fetch is unavailable — never fabricated. |
| `icon` | NULL | Single deterministic run (ICON-EU). **#824 investigation:** DWD does publish an ICON-EPS ensemble (`icon-eu-eps`, ~40 members) at a different opendata path, but it isn't wired here yet — new endpoint + new member-loop plumbing; scoped as its own follow-up issue rather than folded into #824. |

**Impact on future agents:**
- Do not call `compute_ensemble_sigma()` from `capture_forecasts.py` — it
  floors its return value, which would reintroduce the bug #555 fixed. Use
  `raw_member_sigma()` for anything persisted to `model_forecast_log.sigma_f`.
- Do not call `raw_member_sigma()` from live probability/trading code — it
  deliberately omits the floor and the historical-calibration regression;
  `compute_ensemble_sigma()` remains the sanctioned consumption-time entry
  point (integration tracked in #448, Week 3).
- EMOS trains per-channel (see `forecast_source`/`regime` filtering in
  `src/model/emos_calibration.py:fetch_training_data`), so a NULL `sigma_f`
  for a given channel only means that channel's EMOS fit falls back to
  `FORECAST_STDDEV_F` — it does not block other channels from training on
  their own real sigma.
- Use `scripts/check_emos_data_quality.py` (`print_sigma_quality_report()`)
  to monitor floor-saturation and NULL-sigma rates per channel going forward.

**Reference:** See `src/scripts/capture_forecasts.py` module docstring and
`src/model/ensemble_sigma.py` module docstring for the same table maintained
alongside the code.

---

## Support & Escalation

For issues beyond this runbook, escalate to:
- Architecture questions: Tech Lead PM
- Bug reports: Include full logs (bot.log, settle.log) and database state (trades/settlements from the error date)
- Operational changes: Discuss with Tech Lead PM before modifying systemd units or core config

---

---

## GRIB2 / HRRR Data Ingestion (Epic A1)

### Overview

`src/data/grib_cache.py` provides byte-range GRIB2 fetches from public NOAA AWS S3
buckets using **herbie** (MIT-licensed).  Only `TMP_2m` and `DPT_2m` fields are
fetched.  Full GRIB files (several hundred MB) are **never** downloaded — herbie
reads the `.idx` sidecar to determine exact byte ranges for the requested variable.

### AWS bucket paths

| Model | S3 path | Auth required |
|---|---|---|
| HRRR | `s3://noaa-hrrr-bdp-pds/` | None (public, free egress) |
| NBM  | `s3://noaa-nbm-grib2-pds/` | None (public, free egress) |

HRRR path layout example:
```
s3://noaa-hrrr-bdp-pds/hrrr.20240615/conus/hrrr.t18z.wrfnatf00.grib2
s3://noaa-hrrr-bdp-pds/hrrr.20240615/conus/hrrr.t18z.wrfnatf00.grib2.idx  ← index/sidecar
```

herbie resolves the correct path automatically given a cycle datetime and model name.
No AWS credentials are needed.

### Cache location

Sliced GRIB2 messages are cached on disk at:

```
.grib_cache/          ← default (relative to repo root)
  hrrr_TMP_2m_20240615T18Z_f000.grib2
  hrrr_DPT_2m_20240615T18Z_f000.grib2
  ...
```

Override via the `GRIB_CACHE_DIR` environment variable.

### Eviction policy

The cache uses a **time-to-live (TTL)** approach:

- Default TTL: **6 hours** (configurable via `GRIB_CACHE_TTL_HOURS` env var).
- Eviction is triggered opportunistically on every call to `fetch_hrrr_field()`.
- Any `.grib2` file older than the TTL is deleted silently.
- No manual cache flush is required in normal operation; a `rm -rf .grib_cache/`
  will force a full refresh on next run.

### Config parameters

All GRIB config params follow the standard env-var-override pattern used throughout
`src/config.py`:

| Env var | Default | Description |
|---|---|---|
| `GRIB_CACHE_TTL_HOURS` | `6.0` | On-disk cache TTL in hours |
| `GRIB_CACHE_DIR` | `.grib_cache` | Directory for cached GRIB2 slices |

Set these in the `.env` file or systemd `EnvironmentFile` as needed.

### Model cycle resolution

`_resolve_latest_cycle()` tries the current UTC hour and steps back up to 6 hours
to find the most recent HRRR cycle whose `.idx` file is published on S3.  HRRR
typically publishes within 45–60 minutes of cycle time; the 6-hour lookback ensures
the system always has a valid cycle even during NOAA upload delays.

### Supported fields

Only the following fields may be requested via `fetch_hrrr_field()`:

| Key | GRIB2 matcher | Units |
|---|---|---|
| `TMP_2m` | `:TMP:2 m above ground:` | Kelvin |
| `DPT_2m` | `:DPT:2 m above ground:` | Kelvin |

HRRR is US-only.  Use a US coordinate (e.g. Denver: `lat=39.73, lon=-104.99`) for
testing; international coordinates will produce a grid lookup outside the HRRR
domain.

### Smoke test

```python
from src.data.grib_cache import fetch_hrrr_field

# Denver, CO — should return a value in 273–318 K in summer
val = fetch_hrrr_field("TMP_2m", lat=39.73, lon=-104.99)
print(f"TMP_2m Denver: {val} K ({val - 273.15:.1f} °C)")
assert val is not None and 273.0 <= val <= 318.0
```

### Dependencies

```
herbie-data>=2024.3.0   # MIT — NOAA model-run resolution + S3 byte-range fetch
cfgrib>=0.9.10          # Read GRIB2 slices into numpy/xarray
numpy>=1.24.0           # Nearest-grid-point arithmetic
```

eccodes (the underlying C library for cfgrib) is installed automatically on most
systems via the `cfgrib` wheel.  If it is missing, `fetch_hrrr_field()` returns
`None` and logs a warning — it does not raise.


---

## Open-Meteo Usage

### Commercial Use Policy

Open-Meteo's free API tier permits non-commercial use without restriction. MeteoEdge's use of Open-Meteo qualifies as **commercial use** because:
- Live PnL is generated on Polymarket (a real-money prediction market)
- Forecasts directly inform trading decisions and capital allocation
- The service generates revenue (or would, if operational)

### Current Status

**Commercial use is permitted as-is.** Open-Meteo's free API explicitly allows commercial use under the following conditions:

1. **Attribution**: Required in your application or documentation
2. **Rate limits**: 10,000 requests per day (soft limit, higher usage negotiable)
3. **No commercial redistribution**: You cannot resell or republish Open-Meteo data

**Cost**: Free (no payment required). Open-Meteo is entirely free for both non-commercial and commercial use.

### Attribution Requirement

Open-Meteo's license requires attribution. The attribution is already present in the inline documentation at `/src/data/open_meteo.py` (module docstring). No additional file-level attribution comment is required.

### Paid Tier (Not Needed)

Open-Meteo offers a paid plan (~€29/mo) only for:
- **Custom SLAs** (service level agreements)
- **Higher rate limits** (>10k requests/day)
- **Priority support**

MeteoEdge's current usage is well within the free tier:
- ~288 requests per day (11 stations × 24-hour polling at 5-min intervals)
- Current rate limit: 10,000 requests/day (97% headroom)

### Self-Hosting

Open-Meteo publishes models and infrastructure as open source. Self-hosting is technically possible but **not required** for commercial use. The free API already permits commercial trading.

### Conclusion

No action required. MeteoEdge may continue using Open-Meteo's free API for live trading without payment, licensing changes, or self-hosting. Attribution is already documented in the code.

---

## EMOS Shadow Fit Threshold (Issue #556)

**Two-tier min_samples control: 35 days for shadow fits, 60 days for promotion eligibility.**

The `fetch_training_data()` function requires a minimum number of settled forecast-vs-actual pairs to train EMOS. This was previously hardcoded at 60 days, blocking shadow observation during early deployments (forecast log started June 24 → first fit ~August 23, too late for summer markets).

### Configuration

| Parameter | Default | Purpose |
|-----------|---------|---------|
| `EMOS_MIN_SAMPLES_SHADOW` | 35 | Minimum samples for shadow-only fits (no live serving) |
| `EMOS_MIN_SAMPLES_PROMOTION` | 60 | Minimum samples for promotion-eligible fits |

Both are configurable via the dashboard **Config** tab under **EMOS Model Settings**.

### Behavior

- **Shadow fit (30–59 samples):** Runs daily on `scripts/run_emos_shadow.py`. Persists `ready_for_promotion=0` regardless of CRPS (hard guardrail, issue #556). CRPS rows logged to `emos_crps_log` for monitoring. Zero risk — nothing served live.
- **Promotion fit (≥60 samples):** Only after 60 settled days. Operator must manually promote via database update (see **§ Step 3 — Validate and promote** in **EMOS Retrain** below). Automatic promotion is never performed.

### First shadow fit timeline (June 24 deployment)

The forecast log started June 24. First cities cross the shadow threshold (~35 settled days) around **late July (July 28–31)**. First shadow CRPS rows begin appearing in the dashboard shortly after.

### Guardrails

1. **sample_count < 60 → ready_for_promotion=0 (enforced):** Even if CRPS is excellent, fits trained on <60 samples are shadow-only and cannot be promoted. Avoids overfitting risk (#226).
2. **GFS duplicate-era exclusion:** `fetch_training_data()` excludes "gfs" rows dated before 2026-07-02 (issue #548 duplicate-era rows are byte-identical copies of "open_meteo").

---

## EMOS Retrain for New Forecast Stack

**Rule: Whenever `FORECAST_STACK` changes (Epic A1/A2 promotion), retrain EMOS before switching live.**

EMOS coefficients correct the raw forecast mean and spread per city. When a new forecast stack
lands (e.g. HRRR/NBM for US, ECMWF/ICON for international), the existing coefficients are stale —
they were fitted on a different input distribution. Retrain per `(city, forecast_source)` before
promoting.

### When to retrain

- After ≥ 30 days of `model_forecast_log` rows exist for the new `forecast_source` identifier.
- Before `check_ready_for_promotion()` returns True for any city.
- Before calling any code that switches `FORECAST_STACK`.

### Step 1 — Check data availability

```bash
python - <<'EOF_SCRIPT'
from src.data.db import Database
from src.model.emos_calibration import fetch_training_data, InsufficientDataError

CITIES = ["Chicago", "Miami", "Los Angeles", "Atlanta", "Houston"]
SOURCE = "hrrr_nbm"  # change to your new stack

with Database() as db:
    for city in CITIES:
        try:
            rows = fetch_training_data(city, db, min_samples=1, forecast_source=SOURCE)
            print(f"  {city}: {len(rows)} rows OK")
        except InsufficientDataError as e:
            print(f"  {city}: INSUFFICIENT — {e}")
EOF_SCRIPT
```

### Step 2 — Fit and save coefficients

```bash
python - <<'EOF_SCRIPT'
from src.data.db import Database
from src.model.emos_calibration import (
    fetch_training_data, fit_emos, save_coefficients, InsufficientDataError
)

CITIES = ["Chicago", "Miami", "Los Angeles", "Atlanta", "Houston"]
SOURCE = "hrrr_nbm"

with Database() as db:
    for city in CITIES:
        try:
            data = fetch_training_data(city, db, forecast_source=SOURCE)
            a, b, c, d = fit_emos(data)
            from src.model.crps_score import crps_gaussian
            crps = sum(crps_gaussian(a + b*mu, max(c + d*sg, 1e-3), y)
                       for mu, sg, y in data) / len(data)
            save_coefficients(city, a, b, c, d, crps, db, forecast_source=SOURCE)
            print(f"  {city}: saved (a={a:.3f} b={b:.3f} c={c:.3f} d={d:.3f} CRPS={crps:.4f})")
        except InsufficientDataError as e:
            print(f"  {city}: SKIP — {e}")
EOF_SCRIPT
```

All rows are stored with `model_mode='emos_shadow'` and `ready_for_promotion=0`.

### Step 3 — Validate and promote (manual)

```bash
python - <<'EOF_SCRIPT'
from src.data.db import Database
from src.model.emos_calibration import check_ready_for_promotion

CITIES = ["Chicago", "Miami", "Los Angeles", "Atlanta", "Houston"]
SOURCE = "hrrr_nbm"

with Database() as db:
    # Inspect CRPS scores
    for row in db.get_all_emos_calibration():
        if row["forecast_source"] == SOURCE:
            print(f"  {row['city']}: CRPS={row['crps_score']:.4f} ready={row['ready_for_promotion']}")

    # Gate check (should be False until you manually set ready_for_promotion=1)
    ready = check_ready_for_promotion(db, SOURCE, CITIES)
    print(f"\nPromotion gate: {'OPEN' if ready else 'BLOCKED'}")
EOF_SCRIPT
```

After verifying CRPS and win-rate, set `ready_for_promotion=1` manually:

```bash
python - <<'EOF_SCRIPT'
from src.data.db import Database

CITIES = ["Chicago", "Miami", "Los Angeles", "Atlanta", "Houston"]
SOURCE = "hrrr_nbm"

with Database() as db:
    for city in CITIES:
        db._conn.execute(
            "UPDATE emos_calibration SET ready_for_promotion=1 "
            "WHERE city=? AND forecast_source=? AND model_mode='emos_shadow'",
            (city, SOURCE),
        )
    db._conn.commit()
    print("Done. Run check_ready_for_promotion() again to confirm gate is open.")
EOF_SCRIPT
```

### Notes

- Legacy `nws_open_meteo` coefficients are never deleted. The `(city, model_mode, forecast_source)`
  unique key ensures rows for different sources coexist.
- Do NOT run `fit_emos` in the live trading loop or CI — it is an offline, operator-run step.
- EMOS sigma retrain (#449) follows the same procedure.

- GEFS ensemble (30 members): ingested via capture-forecasts timer; `model='gefs'` rows written to `model_forecast_log` with `sigma_f` from `ensemble_sigma.py`.
- HRRR: hourly rows fetched via `src/data/hrrr.py`; mean temp stored as `model='hrrr'` with `sigma_f=None`. Built-in CONUS check — returns empty list outside the CONUS domain (no row written).
- NBM: daily-high forecast fetched via `src/data/nbm.py`; stored as `model='nbm'` with `sigma_f=None`. Built-in CONUS check — returns None outside the CONUS domain (no row written).
- ECMWF (Open): daily-high forecast fetched via `src/data/ecmwf_open.py`; stored as `model='ecmwf'` with `sigma_f=None`. Global domain — no domain restriction.
- ICON: hourly rows fetched via `src/data/icon.py`; mean temp stored as `model='icon'` with `sigma_f=None`. Built-in EU-domain check (lat 29–72, lon −25 to 45) — returns empty list outside EU (no row written).

All five shadow sources (GEFS, HRRR, NBM, ECMWF, ICON) are store/log only. They have zero effect on the live envelope, FORECAST_STACK, daily-high blend, or EMOS consumption. Each source is wrapped in an independent `try/except Exception` so a single source failure never affects the others.

### Forecast-Capture Timeouts (issues #717, #895, #1588)

`src/scripts/capture_forecasts.py` wraps every per-channel fetch in a hard
wall-clock timeout so one hung download can't stall the whole capture loop
(#717). Two sources ("warm-up" fetches that structurally take far longer
than a single per-station fetch) get their own larger budget instead of
sharing the default, each pre-downloading a per-cycle shared cache once at
run start so no individual station pays the cold-start cost.

| Variable | Default | Unit | Description |
|----------|---------|------|-------------|
| `CAPTURE_FETCH_TIMEOUT_SECONDS` | 90 | seconds | Default per-fetch timeout (issue #717) applied to every `_call_with_timeout` call that doesn't pass an explicit `_timeout` — i.e. every per-station channel fetch (NWS, Open-Meteo, GFS, GEFS, HRRR, NBM, ECMWF, ICON). The worker thread is not forcibly killed on timeout; it's abandoned to finish or error out in the background while the capture loop moves on. |
| `CAPTURE_GEFS_WARMUP_TIMEOUT_SECONDS` | 600 | seconds | Budget for `_warm_gefs_cache` (issue #895), which does 31 member GRIB downloads in one call — ~31x the work of a single-channel fetch, so holding it to `CAPTURE_FETCH_TIMEOUT_SECONDS` reproduced the #895 bug (first station in `STATIONS` paid for all 31 downloads and blew the per-fetch timeout on nearly every run). |
| `CAPTURE_ICON_WARMUP_TIMEOUT_SECONDS` | 180 | seconds | Budget for `_warm_icon_cache` (issue #1588), which pre-fetches ICON-EU's CLAT/CLON grid + all 24 T_2M forecast-hour slices via `src.data.icon.warm_icon_cache()` (a 6-worker parallel prefetch) before the station loop. A cold, sequential `fetch_icon_hourly` measured ~167s on the server — past the 90s default — so without this warm-up the first EU station would always time out and its abandoned worker thread could race later stations into re-requesting not-yet-cached files. Measured cold warm-up ~14s (6-worker parallel) against this 180s budget. |

All three are optional — every default above is what ships without any
`.env` entry; set one only to tune the timeout for a given deployment.

### EMOS Retrain Scoping (issue #494)

EMOS retrain is always scoped to the active FORECAST_STACK. The mapping of stack → model tags is `src/config.py:FORECAST_STACK_MODELS`. Run `scripts/auto_retrain_probability_calibration.py` (reads FORECAST_STACK from DB automatically). Never call `fetch_training_data` without `regime` or `forecast_source` — it raises ValueError.

---

## DEB Channel Group Assignments (issue #550)

### Background

DEB (`src/model/deb_weighting.py`) computes inverse-RMSE weights per registered
forecast channel, then caps the combined weight of any `group_id` at
`GROUP_WEIGHT_CAP` (default 0.7) so that correlated channels can't jointly
dominate the ensemble even though each looks independently well-calibrated.
Prior to #550, `open_meteo` and `gfs` were registered with `group_id=None`
("uncapped") even though both are Open-Meteo-API-derived and `open_meteo`'s
multi-model mean literally includes a `gfs_seamless` constituent — the same
raw model the dedicated `gfs` channel fetches. As `ecmwf`/`gefs` accumulate
enough samples to leave cold-start, DEB would otherwise let three channels
sharing the same underlying GFS/ECMWF signal converge into what looks like a
diversified 3-4 channel ensemble but is actually a monoculture.

### Raw-model provenance table

| Channel | Raw model(s) | Fetcher | Notes |
|---|---|---|---|
| `nws` | NWS/NDFD gridpoint forecast | `src/data/nws.py::fetch_nws_with_spread` | US-only (`/gridpoints` API). |
| `open_meteo` | Mean of **ecmwf_ifs04, gfs_seamless, jma_seamless, best_match** | `src/data/open_meteo.py::fetch_open_meteo_with_spread` | 4-model blend proxied through the Open-Meteo API. `best_match` picks Open-Meteo's own "best regional model" per location and is opaque/variable. |
| `gfs` | NOAA GFS deterministic (`gfs_seamless`) | `src/data/open_meteo.py::fetch_gfs_with_spread` | Scoped to `models=gfs_seamless` only (issue #548 — previously a byte-identical duplicate of `open_meteo`). Same raw model as one of `open_meteo`'s four constituents. |
| `hrrr` | NOAA HRRR (High-Resolution Rapid Refresh) | `src/data/hrrr.py::fetch_hrrr_hourly` | Direct GRIB via herbie. CONUS-only. |
| `nbm` | NOAA National Blend of Models | `src/data/nbm.py::fetch_nbm_daily_high` | Direct GRIB via herbie. CONUS-only. NBM is itself a statistical blend of multiple NOAA/NCEP guidance products, ingested here as one opaque channel. |
| `ecmwf` | ECMWF HRES IFS (deterministic, `2t`) | `src/data/ecmwf_open.py::fetch_ecmwf_daily_high` | Direct fetch from ECMWF Open Data (AWS `s3://ecmwf-forecasts/`) via herbie (`model="ifs"`). Global domain. |
| `icon` | DWD ICON-EU (independent German model) | `src/data/icon.py::fetch_icon_hourly` | Direct GRIB2 download from DWD opendata (not ECMWF-derived). EU domain only (lat 29–72, lon -25 to 45). |
| `gefs` | NOAA GEFS — 31-member GFS ensemble (`gec00` + `gep01`…`gep30`) | `src/data/gefs.py::fetch_gefs_ensemble` | **Not currently registered in the DEB registry.** Ingestion-only per the module's own docstring; wiring into the trading/strategy layer (and therefore into DEB) is tracked separately by issue #448. Rows are already written to `model_forecast_log` under `model="gefs"` by `capture_forecasts.py`, but `compute_weights()` silently ignores them today since no `register_model("gefs", ...)` call exists. |

### group_id assignments

| Channel | `group_id` | Rationale |
|---|---|---|
| `nws`, `hrrr`, `nbm` | `noaa_us` | Unchanged. All three are NOAA/NWS-family CONUS sources; correlated by shared observational network and model lineage. |
| `gfs`, `open_meteo` | `gfs_family` | **Changed by #550 (was `None` for both).** `open_meteo` shares a literal `gfs_seamless` constituent with `gfs`, and pre-#548 `gfs` was a byte-identical duplicate of `open_meteo` — the strongest available evidence of how tightly coupled these two channels are. `open_meteo`'s other constituents (`ecmwf_ifs04`, `jma_seamless`) are **not** captured by this single group_id — the registry only supports one group per channel. This is a deliberate, documented trade-off: open_meteo's GFS overlap is the tightest and best-evidenced correlation, so it anchors the choice, but the residual ECMWF/JMA correlation against `ecmwf_intl` remains uncapped. A follow-up could split `open_meteo` into per-constituent channels or extend the registry to support multiple group memberships — out of scope for #550. |
| `ecmwf`, `icon` | `ecmwf_intl` | **Reassessed, unchanged.** ICON-EU is DWD's own independently developed model, not literally ECMWF-derived, so this is not strictly a "shared raw model" grouping the way `gfs_family` is. Kept because both are non-NOAA-US, high-cadence deterministic international sources whose errors correlate in practice over the European domain (overlapping synoptic-scale observations/boundary conditions), and no evidence was found to justify decoupling them. |
| `gefs` | *(recommended: `gfs_family`, not yet applied)* | Not currently registered in DEB (see provenance table above) — issue #448 tracks wiring it in. When it is registered, it should join `gfs_family`: GEFS members are GFS-core perturbations, sharing the same underlying NWP system as `gfs`/`open_meteo`. |

Every currently-*registered* channel has a deliberate, non-`None` `group_id` — the "documented reason for `None`" escape hatch in the #550 acceptance criteria is not exercised by any channel today.

### Update (issue #761): `gfs` removed from the DEB registry entirely

On 2026-07-21, `model_weights` showed `open_meteo` averaging 0.301 and `gfs`
averaging 0.276 across 26 cities — a combined **~58% of DEB ensemble weight**
for what is, per the provenance table above, the same physical GFS model
counted twice. Rather than continue to merely *bound* the pair's combined
weight via `gfs_family`'s `GROUP_WEIGHT_CAP`, issue #761 removed the `gfs`
channel from the DEB registry outright (Option (a) from the issue, not the
group-cap alternative (b)) — `open_meteo` remains as the sole GFS
representative in DEB, and `open_meteo`'s `group_id="gfs_family"` is kept
unchanged as a forward-compatible placeholder for `gefs` (issue #448, not yet
wired in). With `gfs_family` now a single-member group, `GROUP_WEIGHT_CAP`
incidentally also bounds `open_meteo`'s own weight at 0.7 — a defensible
diversification safeguard, not a targeted behavior change.

Scope: this change touches only `src/model/deb_weighting.py`'s channel
registry (`register_model("gfs", ...)` removed, plus its now-dead
`GFS_DATA_VALID_FROM` duplicate-era filter). It does **not** touch
`src/config.py`'s `FORECAST_STACK_MODELS["baseline"]` (`{nws, open_meteo}`),
which the EMOS baseline regime depends on and which never included `gfs` in
the first place — DEB and EMOS's stack-membership mapping are independent
systems. `gfs` ingestion into `model_forecast_log` via
`src/scripts/capture_forecasts.py` is unaffected; DEB's `compute_weights()`
now simply skips those rows. See
`src/tests/test_deb_weighting.py::TestGfsDropPath` and
`::TestBaselineEmosRegimeUnaffectedByGfsDrop` for the regression coverage.

### `_apply_group_cap` redistribution fix

Grouping `open_meteo`/`gfs` under `gfs_family` means that for EU/global-only
stations (`nws`/`hrrr`/`nbm` excluded), **every** applicable channel now has a
real `group_id` — `open_meteo`/`gfs` in `gfs_family`, `ecmwf`/`icon` in
`ecmwf_intl` — with zero models left with `group_id=None`. The pre-#550
`_apply_group_cap` implementation only redistributed a capped group's freed
excess weight to explicitly ungrouped models; with none available, the freed
weight was silently dropped and the returned weights summed to **less than
1.0** (confirmed by direct test: a naive redistribution left weights summing
to 0.9 instead of 1.0 for a 4-channel EU scenario). `_apply_group_cap` was
fixed to redistribute freed weight to any model **not** a member of an
over-cap group (ungrouped models, plus members of any other group that stayed
within cap) instead of only literally-ungrouped models. See
`src/model/deb_weighting.py::_apply_group_cap` docstring and
`src/tests/test_deb_weighting.py::TestGfsFamilyRegistry::test_redistribution_when_no_ungrouped_models_remain`
for the regression test. This is a minimal, additive fix — verified against
the full existing test suite with no other behavioral regressions.

---

## Station Promotion Record (issue #557)

### ZGGG and EGLC → Live NO-Only (2026-07-02)

**Decision:** Promote ZGGG and EGLC from shadow to live NO-only mode (yes_enabled=0, no_enabled=1), effective 2026-07-02. YES side remains off for both; low-side flags untouched.

**Rationale:**
- Both stations show strong shadow NO performance: ZGGG +€5.42 (11 trades), EGLC +€4.41 (7 trades) over the last 8 days
- Both have solid observation cadence (hourly+), supporting reliable daily-high prediction
- Issue #571 (per-station climb lookup coverage for climb-based envelopes) merged to master on 2026-07-02 — both stations now have their climb tables in place and are ready for live trading
- Live volume dropped sharply after June 24 changes (losing stations disabled, MIN_PRICE_CENTS 60→75); promotion expected to recover volume
- 7–11 trades is noise-level, but both stations cleared cadence/obs quality bar; hold remaining candidates until settled

**Promotion SQL** (run by PM / operator, not code):

```sql
INSERT INTO station_overrides (station, yes_enabled, no_enabled, updated_at)
VALUES ('ZGGG', 0, 1, '2026-07-02T00:00:00+00:00'),
       ('EGLC', 0, 1, '2026-07-02T00:00:00+00:00')
ON CONFLICT(station) DO UPDATE
SET yes_enabled=0, no_enabled=1, updated_at='2026-07-02T00:00:00+00:00';
```

Alternatively, if rows already exist in station_overrides:

```sql
UPDATE station_overrides
SET yes_enabled=0, no_enabled=1, updated_at='2026-07-02T00:00:00+00:00'
WHERE station IN ('ZGGG', 'EGLC');
```

If rows do not yet exist, insert them:

```sql
INSERT OR IGNORE INTO station_overrides (station, yes_enabled, no_enabled, updated_at)
VALUES ('ZGGG', 0, 1, '2026-07-02T00:00:00+00:00'),
       ('EGLC', 0, 1, '2026-07-02T00:00:00+00:00');
```

**Re-review trigger:** Evaluate both ZGGG and EGLC after 2 weeks (2026-07-16) or 20 live trades, whichever comes first. Check:
- Live NO P&L: target >€2 per station
- Win rate: target ≥45%
- No unexpected edge collapse or liquidity drying up
- No new risk events (forced exits, stop-losses firing excessively)

### Remaining Shadow Candidates: Hold Bar (SBGR, EFHK, RCSS)

**Decision:** Do NOT promote SBGR (shadow +€4.90, 9 trades), EFHK, or RCSS until each clears the hold bar:
- ≥20–30 **settled** shadow NO trades (current state: all below this)
- Cumulative shadow NO P&L: positive
- Observation cadence: hourly+ (same as ZGGG/EGLC)

**Rationale:** 7–11 trades is insufficient signal; shadow data from more than 30 days or trades from a single week can be seasonally or weather-event biased. Require ~4–5 weeks of consistent shadow performance before considering promotion. The audit explicitly flagged this: "Honest caveat: 7–11 trades is noise-level."

**Re-evaluation:** After SBGR, EFHK, and RCSS each accumulate ≥20–30 settled NO trades AND maintain positive cumulative P&L, re-run the audit (see issue #557 audit process) and propose promotion in a new issue.

### Not Promoted (Negative Shadow Performance)

**LLBG, ZSPD:** Both showed shadow-negative NO P&L. Do NOT promote. No re-evaluation trigger until market conditions or model changes.

---

## Per-Station Verification-Source Policy (issue #558)

**Scope:** the training-data read path only (EMOS `fetch_training_data` / DEB
`_compute_weights_with_metadata`, both via `Database.get_daily_obs_high()` /
`Database.get_obs_highs_range()`). Live-trading entry gates and
`DISABLED_STATIONS` are untouched — a station can still trade live while being
excluded from training.

**Principle (2026-07-01 audit, findings §1.5 + §3.3):** every downstream
learner treats "max METAR temp_f per day" as ground truth. For each station we
ask (a) does the verification source match the settlement source, and (b) is
its cadence adequate to catch the true daily high? Stations failing either
test are excluded from training data.

### High-cadence verification routing

`get_daily_obs_high()` / `get_obs_highs_range()` resolve the queried ICAO to
its Polymarket city and pull observations from every DB key returned by
`config.get_canonical_station_feeds()` (the same primitive `weather/builder.py`
already uses for scan-time nowcasting), taking the max per local calendar day
across the unioned rows. This means verification automatically uses the
higher-cadence, settlement-matching feed for:

| City | Settlement/verification feed | Cadence | Falls back to |
|---|---|---|---|
| Tokyo | JMA AMeDAS (`jma_ameidas`) | 10 min | METAR (RJTT) |
| Seoul | AMOS | 15 min | METAR (RKSI) |
| Busan | AMOS | 15 min | METAR (RKPK) |
| Singapore (WSSS) | Singapore MSS | 1 min | METAR (WSSS) |

All other stations have no city-keyed high-cadence feed configured, so
`get_canonical_station_feeds()` returns just the ICAO key — no behavior change
for them.

### `training_eligible` exclusions

`config/source_priority.yaml` supports a per-entry `training_eligible: false`
flag (default `true` when omitted, and for cities with no entry at all).
`config.is_training_eligible(city)` reads it; `get_daily_obs_high()` /
`get_obs_highs_range()` short-circuit to `None` / `{}` for ineligible cities
without querying the DB. Because both EMOS `fetch_training_data` and DEB's
weight computation treat a missing daily high as "skip this date," and
`fetch_training_data_pooled` (issue #659) calls `fetch_training_data` per city
with `min_samples=1`, an ineligible city automatically contributes zero
triples to any training path — including pooled fits — with no per-call-site
filtering required.

Currently marked `training_eligible: false` (2026-07-01 audit):

| City (ICAO) | Reason |
|---|---|
| Jinan (ZSJN) | METAR feed nearly dead — 3–10 obs/day, no new observations since 2026-06-30 14:13 UTC. Code-level investigation (collector config, recent commits) found no collector bug; `src/data/collectors/` has no ZSJN-specific special-casing and the METAR fetch path is shared with all other METAR-only stations, so this reads as an upstream/data-source outage rather than an application bug. ZSJN is dropped from training pending upstream recovery — re-check obs cadence before re-enabling. |
| Wuhan (ZHHH) | 2-hourly real-world METAR cadence undershoots the true daily high by up to 1–3°F — larger than the edges traded. |
| Zhengzhou (ZHCC) | Same 2-hourly undershoot issue as ZHHH. |

**Source of truth:** `config/source_priority.yaml` is the single place to add,
remove, or adjust these exclusions — do not special-case cities in
`db.py`/`emos_calibration.py`/`deb_weighting.py`.

### Date-scoped re-entry: `training_eligible_since` (issue #766)

Shenzhen (ZGSZ) was one of the four cities above under the same 2-hourly
undershoot exclusion. Follow-up investigation (#762) confirmed its METAR feed
is otherwise healthy (fresh obs, not data-starved), so it was worth
re-checking whether the underlying cadence problem still held.

**Finding:** the ZGSZ METAR feed's real-world reporting cadence upgraded from
~2-hourly to hourly starting **2026-07-14** (station-side change, not a
MeteoEdge collector change) — confirmed from `observations` row counts:
~12/day for the ~5 weeks before 07-14, ~24/day for every day since, stable
through 2026-07-21. Subsampling the post-upgrade hourly data down to a
simulated 2-hourly cadence (both even- and odd-hour phase) reproduces a mean
undershoot of 0.2°F (max 1.8°F across 9 days) — consistent with, but smaller
than, the original audit's 1–3°F estimate, and using the native (now-hourly)
cadence as the training label eliminates the undershoot by construction going
forward.

**Decision:** rather than a blanket `training_eligible: true` flip (which
would let the DB's pre-upgrade, undershoot-biased daily highs back into
training), `config/source_priority.yaml` gets a new optional per-entry
`training_eligible_since: "YYYY-MM-DD"` field. `config.get_training_eligible_since(city)`
reads it; `get_daily_obs_high()` returns `None` for dates before the cutover,
and `get_obs_highs_range()` clamps its `since_date` lower bound up to the
cutover if later. Shenzhen is configured with `training_eligible_since:
"2026-07-14"` — pre-cutover dates remain excluded exactly as before, and only
dates using the new hourly-cadence label enter training. This is
purely additive: cities with no `training_eligible_since` entry (all others)
are unaffected, and cities with an unconditional `training_eligible: false`
(Jinan, Wuhan, Zhengzhou) are checked first and remain fully excluded
regardless of date.

**Source of truth:** `config/source_priority.yaml` is the single place to add,
remove, or adjust `training_eligible_since` cutovers — do not special-case
cities in `db.py`/`emos_calibration.py`/`deb_weighting.py`.

---

## Regenerating Climb Rate Lookup (issue #592)

The climb rate lookup table (`src/data/climb_lookup.py`) is used by the envelope model to estimate expected additional rise for each station at each hour of the day. The table is seeded with synthetic climatological values and can be incrementally refined with real observations accumulated in the database.

### Background

The lookup is indexed by station, month (1–12), and local hour (0–23). Each cell contains the p95 (95th percentile) daily temperature climb from that hour to the end of the day in °F. When external APIs (meteostat, Open-Meteo) are unavailable, the script uses synthetic climatological baselines. When running with `--from-db`, the script augments these synthetic values with p95-derived values computed from accumulated METAR/city-feed observations in the database (see issue #571).

### When to Regenerate

Regenerate `src/data/climb_lookup.py` after:
- Significant accumulation of new observation data in the database (typically 2–4 weeks of operation)
- Need to verify that sparse cells (month×hour combinations with <10 distinct dates) correctly fall back to synthetic values
- Suspicion that the current synthetic baseline is poisoned by a prior failed run or manual edit

### Regeneration Procedure

**Step 1: Ensure a clean baseline**

```bash
# Verify that src/data/climb_lookup.py is committed and clean
git diff -- src/data/climb_lookup.py
```

If the file is dirty (uncommitted changes), either:
- Discard them: `git checkout -- src/data/climb_lookup.py`
- Commit them: `git add src/data/climb_lookup.py && git commit -m "..."`

The dirty-file guard (issue #592) is in place to prevent accidentally poisoning the fallback baseline with garbage data. The fallback is used for sparse cells, so any corruption is silent and invisible in the run output.

**Step 2: Run the regeneration**

```bash
python scripts/build_climb_lookup.py --from-db [--db-path data/meteoedge.db]
```

Flags:
- `--from-db`: Replace synthetic values with p95-derived values from database observations.
- `--db-path PATH`: Path to the SQLite database (default: `data/meteoedge.db`).
- `--force`: Proceed even if `src/data/climb_lookup.py` has uncommitted changes (use only if you know the file is intentionally being incrementally refined on a reviewed baseline).

**Step 3: Review the output**

The script prints:
- Per-station row count of observations
- Per-station cell count: how many month×hour cells were populated from DB vs. fallback
- Plausibility warnings for any DB-derived columns with anomalously low climbs

Example output line:
```
  [KORD] 15,234 obs → 288/288 cells updated from DB
```

Sparse output (cells from fallback):
```
  [RKPK] 3,421 obs → 156/288 cells updated from DB, rest synthetic fallback
```

**Step 4: Commit and push**

```bash
git add src/data/climb_lookup.py
git commit -m "Regenerate climb_lookup from accumulated DB observations (issue #592)"
git push
```

### Plausibility Guard

The `--from-db` mode includes a plausibility guard (issue #587) that warns if any DB-derived month's hour-6 climb dips below half of both neighbors (signature of within-hour spread or UTC binning errors). These warnings warrant inspection before committing the table.

### Troubleshooting

- **"climb_lookup.py has uncommitted changes":** The file contains edits that would corrupt the fallback baseline. Restore or commit first, or use `--force` if refining on a reviewed baseline.
- **"git not available":** The script is running outside a git repo (e.g., in a container). The dirty-file check is skipped; ensure the baseline is manually verified.
- **Few cells from DB:** Accumulation period is too short. Wait 2–4 more weeks and re-run.

---

## Data Backup & Extraction

**Background:** Plain file copy (e.g., `cp data/meteoedge.db /backup/meteoedge.db`) can capture torn pages if the bot is actively writing to the database during the copy. This results in integrity failures on the backup (PRAGMA integrity_check fails) and makes the backup unusable for audit, analysis, or recovery.

**Solution:** Use `scripts/extract_data.sh`, which leverages SQLite's `.backup` command. The `.backup` command uses SQLite's backup API and retries on lock contention, guaranteeing a consistent, verified copy even during live writes.

### Running a Backup

```bash
mkdir -p /backups/$(date +\%Y-\%m-\%d)
scripts/extract_data.sh /backups/$(date +\%Y-\%m-\%d)
```

This creates:
- `/backups/2026-07-14/meteoedge.db` — consistent copy of the live trading database
- `/backups/2026-07-14/analytics.db` — consistent copy of the analytics database
- `/backups/2026-07-14/logs/` — copy of all logs (bot.log, dashboard.log, settle.log, etc.)

Exit code is 0 on success (all DBs verified with PRAGMA integrity_check); 1 on failure.

### Automated Daily Backups

Add to cron (as the p0k5 user):

```bash
# Daily backup at 02:00 UTC
0 2 * * * cd /home/p0k5/MeteoEdge && bash scripts/extract_data.sh /backups/$(date +\%Y-\%m-\%d) >> /var/log/meteoedge_backup.log 2>&1
```

Or use a systemd timer for more robust scheduling:

```ini
# /etc/systemd/system/meteoedge-backup.service
[Unit]
Description=MeteoEdge Daily Database Backup
After=network.target

[Service]
Type=oneshot
User=p0k5
WorkingDirectory=/home/p0k5/MeteoEdge
ExecStart=/bin/bash -c 'scripts/extract_data.sh /backups/$(date +\%Y-\%m-\%d)'
StandardOutput=append:/var/log/meteoedge_backup.log
StandardError=append:/var/log/meteoedge_backup.log

# /etc/systemd/system/meteoedge-backup.timer
[Unit]
Description=Daily MeteoEdge Database Backup

[Timer]
OnCalendar=daily
OnCalendar=*-*-* 02:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

Enable with:
```bash
sudo systemctl enable meteoedge-backup.timer
sudo systemctl start meteoedge-backup.timer
sudo systemctl status meteoedge-backup.timer
```

### Verifying a Backup

Check that a backup is consistent:

```bash
sqlite3 /backups/2026-07-14/meteoedge.db "PRAGMA integrity_check;"
sqlite3 /backups/2026-07-14/analytics.db "PRAGMA integrity_check;"
```

Both should return `ok`. If either returns an error, the backup is corrupted and must not be used.

### Troubleshooting

- **"sqlite3 CLI not found"** — Install sqlite3: `apt-get install sqlite3` (Ubuntu/Debian), `brew install sqlite` (macOS), etc.
- **"Integrity check FAILED"** — A corrupted backup. Delete it and re-run the extraction script. If this happens consistently, check for concurrent DB access or hardware issues.
- **"Cannot create destination directory"** — Insufficient permissions or disk space. Verify the destination path is writable.

---

## Support & Escalation

For issues beyond this runbook, escalate to:
- Architecture questions: Tech Lead PM
- Bug reports: Include full logs (bot.log, settle.log) and database state (trades/settlements from the error date)
- Operational changes: Discuss with Tech Lead PM before modifying systemd units or core config

---

## AI PR Review

`AI / DeepSeek review` (`scripts/ai_reviewer.py`, workflow `.github/workflows/ai-review.yml`) is a required check on every PR. It builds a review packet (PR description, diff, changed files, graphify context, linked-issue bodies and acceptance criteria, CLAUDE.md policy summary) and sends it to DeepSeek (`deepseek-chat` by default) for a `PASS`/`BLOCK` verdict, posted as both a Check Run and a PR comment.

Previously ran on NVIDIA NIM (`z-ai/glm-5.2`); switched to DeepSeek after NIM's endpoint proved unreliable under load and the EOL'd model had no working replacement on that backend (#1037).

### Packet content budgets (#1243)

Before #1243, the packet discarded the PR body entirely (only a regex-derived "closing keywords found" line reached the model) and capped each linked issue's body at a flat 500 characters — about one paragraph, cutting most issues in this repo mid-sentence and producing false `BLOCK` verdicts on PRs whose rationale lived in the body. The packet now includes:

- **PR Description** — the PR body verbatim, up to `PR_BODY_MAX_CHARS` (20,000 chars). An empty body is reported to the model as a genuine policy violation, not a blank section.
- **Linked issue bodies** — full text per issue, up to `ISSUE_BODY_MAX_CHARS` (16,000 chars each).
- **Acceptance criteria** — extracted from `## Acceptance criteria` / `**Acceptance criteria**` headings (nested/wrapped bullets kept), up to `AC_TEXT_MAX_CHARS` (4,000 chars).

Each budget is independent and additive with `DIFF_MAX_CHARS`; if any section is truncated, the packet says so explicitly and the reviewer prompt instructs the model to mark truncated criteria unverifiable rather than unmet. If a PR closes several large issues plus carries a near-cap diff, the combined packet can still exceed DeepSeek's context — that case is caught by the existing `DeepSeekContextLengthError` retry-with-smaller-diff-cap path (see below); the PR body and issue-body budgets are not currently reduced on that retry.

### Issue linkage is a deterministic, non-LLM fact (#1243 follow-up)

Live evidence (PR #1306, two commits, unchanged linkage state, opposite verdicts; PR #1305, closing keyword present, BLOCKed for its claimed absence) showed the reviewer sometimes re-deriving linkage itself instead of trusting the regex-computed fact already in the packet, and treating "no closing keyword" as equivalent to "no linked issue" even when a non-closing reference was present. Fixes:

- `extract_referenced_issue_numbers()` recognizes `Refs #N` / `Part of #N` / `Related to #N` / `See #N` (including a comma/"and"-separated list after one keyword) as valid, non-auto-closing linkage — the sanctioned pattern for one PR of a deliberately-sequenced multi-PR issue (#1001), and literally the remedy a reviewer run once suggested for a PR it had just blocked.
- The packet states linkage as two explicit lists (closing / referenced) labeled **"DETERMINISTIC FACT... do not independently re-derive"**, and fetches issues from the union of both so referenced-only issues still get their acceptance criteria shown.
- The reviewer prompt instructs the model never to dispute this list from the diff, branch name, or its own reading of the body, and to treat a non-empty references list as satisfying the linking requirement even when the closing-keywords list is empty.

### Criteria already delivered by an earlier PR (#1033, #1001)

Each linked issue now lists the other PRs that mention it (`fetch_related_prs()`, a GitHub issue search, capped at 10). These are context only. A criterion the diff does not show may be passed only when a listed PR is clearly named as delivering it; an unmet criterion with no such evidence still blocks. A failed search degrades to an empty list and is logged. Reviewer quotations must appear verbatim in the diff or PR description. Sequenced PRs (`Part of #N` / `Refs #N`) are documented in `.claude/instructions/governance.md`.

This narrows the gap but does not make the review fully deterministic — the underlying verdict is still an LLM call at `temperature=0.1`, not 0, so some run-to-run variance on borderline judgment calls (e.g. whether a genuinely unlinked PR's content justifies the exception) remains possible even with the fact stated unambiguously.

### Transient-failure handling, and fail-closed (issues #960, #1037)

`call_deepseek()` retries up to `DEEPSEEK_MAX_ATTEMPTS` (3) times with backoff (10s, 30s) on:

- client-side timeouts (connect 15s / read 150s), and
- HTTP 429/500/502/503/504 gateway/rate-limit responses.

If every attempt fails, the reviewer **fails closed**: it creates a **failing** Check Run (`AI Review: UNAVAILABLE`) explaining the backend could not be reached, and exits non-zero. A required review that could not run must not report success — an earlier version of this reviewer skipped-to-PASS on repeated failure, which is exactly the failure mode #1037 documents (an EOL/unreachable model producing a silent green check). A 5xx response whose body explicitly says `DEGRADED` is treated as a known backend state and fails immediately, with no retry.

### Troubleshooting

- **Check run shows `AI Review: ERROR` (failure)** — the reviewer hit a non-retryable error (missing env var, bad GitHub token, 4xx from DeepSeek other than DEGRADED, etc.). Check the workflow run logs for `AI reviewer failed: ...`.
- **Check run shows `AI Review: UNAVAILABLE` (failure)** — DeepSeek was unreachable (timeout) or returned repeated gateway/rate-limit errors across all retry attempts. This blocks the PR until the endpoint responds cleanly; it is not a signal about the PR's code quality, but it is a real block — do not merge past it.

## Agent Team (Claude Code)

The development agents (Tech Lead PM, Designer, Mid/Junior devs), their governance and workflow skills come from the shared **agent-team** Claude Code plugin (issue #1570), enabled in `.claude/settings.json` from the `P0K5/agent-team` marketplace. MeteoEdge-specific rules live in `.claude/team-profile.md`; the only project-only skill is `.claude/skills/meteo-health-triage/`.

- **Install / update:** open Claude Code in the repo and accept the plugin prompt (or `/plugin install agent-team@agent-team`); update with `claude plugin update agent-team@agent-team`. Start a PM session with `/agent-team:pm`.
- **Agent worktrees:** created by the plugin's `dev-workflow` skill (`skills/dev-workflow/scripts/ensure_worktree.sh` in the plugin) under `.claude/worktrees/agent-<branch>`; the PM removes each one after its PR merges. The old `scripts/ensure_worktree.sh` no longer exists.
- **Session context:** `.claude/session-context.env` is still generated by this repo's `scripts/bootstrap_session.sh` (CI: `refresh-session-context.yml`).

### Model backends for agents

Agents declare model aliases: `designer` and `mid-dev` use `sonnet`, `junior-dev` uses `haiku`. On the Anthropic backend nothing needs setting. On another backend, the session launcher must map the aliases through environment variables before starting `claude`:

| Backend | `ANTHROPIC_DEFAULT_SONNET_MODEL` | `ANTHROPIC_DEFAULT_HAIKU_MODEL` |
|---|---|---|
| DeepSeek (`cc-deepseek`) | `deepseek-v4-pro` | `deepseek-v4-flash` |
| NVIDIA NIM (`cc-nim`) | `nvidia_nim/z-ai/glm5` | `nvidia_nim/mistralai/mistral-nemo-12b-instruct` |

This replaces the old mechanism where `scripts/bootstrap_session.sh` rewrote each agent file's `model:` line from `.claude/model-config.env` (removed in #1570 — plugin agent files can't be rewritten per project). The `.claude/model-config.*.env` presets keep the same values for reference.

## Graphify Knowledge Graph

MeteoEdge uses [Graphify](https://pypi.org/project/graphifyy/) to maintain a knowledge graph of the codebase at `graphify-out/graph.json`.

### CI Jobs

| Job | Trigger | LLM dependency |
|---|---|---|
| `incremental-update` | Every push to `master` | None (AST-only, free) |
| `full-rebuild` | Weekly Monday 03:00 UTC or manual dispatch | DeepSeek |

### DeepSeek backend (full-rebuild)

The `full-rebuild` job uses graphify's native `deepseek` backend (previously NVIDIA NIM — switched per #1037):

| Variable | Value |
|---|---|
| `DEEPSEEK_API_KEY` | Secret — set in repo Settings → Secrets → Actions |

Model and base URL default to `deepseek-v4-flash` / `https://api.deepseek.com` inside graphify; override with `GRAPHIFY_DEEPSEEK_MODEL` if needed. The job passes `--backend deepseek` to `graphify extract` and `graphify cluster-only`.

### Manual full rebuild

```bash
pip install graphifyy
export DEEPSEEK_API_KEY=<your-key>
graphify extract . --backend deepseek --max-concurrency 4 --token-budget 32000 --no-cluster
graphify cluster-only . --backend deepseek
```

### Troubleshooting

- **`DEEPSEEK_API_KEY` not set:** The full-rebuild job will fail. Add the secret in repo Settings → Secrets → Actions.
- **Incremental update fails:** This job has no LLM dependency; check for git push permission issues.

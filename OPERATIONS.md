# Operations Reference

## Database Layout

MeteoEdge uses **two separate SQLite databases** by design:

| Database | Path | Purpose | Key tables |
|---|---|---|---|
| **Live** | `data/meteoedge.db` | Primary transactional database for real-time trading and observations | `trades`, `candidates`, `observations`, `settlements`, `guardrail_events`, `open_positions`, `model_forecast_log`, `bot_config` |
| **Analytics** | `data/analytics.db` | Archival-only database for long-term telemetry storage | `snapshot_archive`, `position_snapshot_archive` |

**Archive ingestion lag:** The analytics database is populated asynchronously by the archiver process (`src/data/archive_db.py`). Snapshot tables have a ~24h ingest lag — rows available in `meteoedge.db` are batch-inserted into `analytics.db` roughly one day later.

### Silent database creation footgun ⚠️

SQLite's default behavior with relative paths creates a **new empty database** if the file does not exist, instead of erroring. This has caused multiple false "data is gone" alerts (#617, #649, #685):

```bash
# If opened from the wrong cwd, this creates a fresh empty data/meteoedge.db:
sqlite3 data/meteoedge.db ".tables"  # 0 tables in the new file!
# Should have returned 499,300 guardrail_events rows instead.
```

**Solution:** Always use the `scripts/dbq` helper to open databases. It resolves the repo root (via `git rev-parse --show-toplevel`) and opens files read-only, preventing both accidental writes and the silent-create trap:

```bash
# Interactive shell on the live database
scripts/dbq

# Run a single query
scripts/dbq "SELECT COUNT(*) FROM guardrail_events;"

# Open the analytics database instead
scripts/dbq --analytics

# Run a query on analytics
scripts/dbq --analytics "SELECT COUNT(*) FROM snapshot_archive;"
```

The `--analytics` flag routes to `data/analytics.db`; omit it or use `--live` for the default `data/meteoedge.db`.

---

## Environment Variables

### Data Retention

| Variable | Default | Component | Effect |
|---|---|---|---|
| `SNAPSHOT_RETAIN_DAYS` | `365` | `src/utils/log_rotation.py` | How many days of snapshot JSONL files (`snapshots.jsonl`, `position_snapshots.jsonl`) to retain before deletion. Overrides `LOG_ROTATION_RETAIN_DAYS` for snapshot and position-snapshot log files only. |
| `ARCHIVE_DB_PATH` | `data/analytics.db` | `src/data/archive_db.py` | Path to the analytics SQLite database used by the archive pipeline. |

---

## Probability-Cap Shadow Report — RETIRED (issue #1550)

The `MODEL_PROB_CAP` decision this report tracked (#570/#551) was closed on
2026-11-10 (cap=0.97, adopted via #1490). Nothing consumed its output, so
`scripts/prob_cap_shadow_report.py`, its tests, and the
`meteoedge-prob-cap-report.{service,timer}` systemd units were deleted in
issue #1550, and the timer was disabled on the host the same day. Historical
`logs/reports/prob_cap_shadow_*.md` and committed `backtest_results/
prob_cap_shadow_*.md` files were left in place as a decision-evidence record
and are not affected.

The general convention this section used to document -- ephemeral,
`.gitignore`d `logs/reports/` output from a timer-driven script vs.
deliberately-committed `backtest_results/` snapshots used as decision
evidence (e.g. `python -m src.scripts.hrrr_nbm_backtest`) -- still applies to
other backtest/report scripts in this repo; it just no longer has a
prob-cap-report example to point at.

---

## Forecast Stacks

### FORECAST_STACK config flag

The `FORECAST_STACK` DB config key controls which ingestion channels are active:

| Value | Channels active | Use case |
|---|---|---|
| `baseline` | NWS + Open-Meteo | Default. Safe fallback. |
| `hrrr_nbm` | + HRRR + NBM (US stations) | After HRRR/NBM pass the promotion gate. |
| `intl_ecmwf_icon` | + ECMWF + ICON-EU (international stations) | After ECMWF/ICON pass the promotion gate. |
| `full` | All channels | Both stacks live. |

Change via the dashboard config panel or directly in the DB:

```bash
sqlite3 data/meteoedge.db "UPDATE bot_config SET value='baseline' WHERE key='FORECAST_STACK';"
```

---

### HRRR + NBM stack

**Run cadence:**
- HRRR: hourly runs (t00z–t23z). Ingested by `src/data/hrrr_ingest.py`.
- NBM: issued 4× daily (~00/06/12/18z). Ingested by `src/data/nbm_ingest.py`.
- Forecasts are written to `model_forecast_log` with `model='hrrr'` / `model='nbm'`.

**Failure modes:**
- NOMADS GRIB server outage: HRRR/NBM ingestion silently skips the cycle. The bot falls back to NWS + Open-Meteo for the affected hours. Check `logs/bot.log` for `[WARN] HRRR fetch failed` messages.
- Stale GRIB cache: delete `.grib_cache/` to force a fresh fetch on the next cycle.
- Missing `model_forecast_log` rows: run `python -m src.scripts.hrrr_nbm_backtest` to verify data presence.

**Roll back:**
```bash
sqlite3 data/meteoedge.db "UPDATE bot_config SET value='baseline' WHERE key='FORECAST_STACK';"
```

---

### ECMWF + ICON-EU stack

**Run cadence:**
- ECMWF Open Data: 2× daily (00z + 12z). Ingested by `src/data/ecmwf_ingest.py`.
- ICON-EU (DWD): 8× daily (every 3 h). Ingested by `src/data/icon_ingest.py`.
- Forecasts are written to `model_forecast_log` with `model='ecmwf'` / `model='icon'`.
- Applies to international stations only (EU: EGLC, LFPB, LIMC, EFHK, EPWA, LTFM, LTAC; non-EU: RKSI, WMKK, RKPK, ZGSZ, WSSS, MPMG).

**Failure modes:**
- ECMWF Open Data S3 outage: ingestion skips the cycle. The bot falls back to Open-Meteo for affected international stations.
- DWD ICON server throttling: icon_ingest retries up to 3× with exponential backoff. Persistent failures are logged as `[WARN] ICON fetch failed`.
- Missing rows: run `python -m src.scripts.ecmwf_icon_backtest` to verify data presence.

**Roll back:**
```bash
sqlite3 data/meteoedge.db "UPDATE bot_config SET value='baseline' WHERE key='FORECAST_STACK';"
```

---

### Promotion gate procedure

Run after at least 30 days of live ingestion data has accumulated.

**Step 1 — Re-run backtests with real DB data:**
```bash
python -m src.scripts.hrrr_nbm_backtest
python -m src.scripts.ecmwf_icon_backtest
```
Reports are saved to `backtest_results/`.

**Step 2 — Check the gate:**
```bash
python -m src.scripts.check_promotion_gate
```
Prints `PROMOTE / HOLD / KILL` for each stack. Exit code 0 = all pass, 1 = any fail.

**Step 3 — Promote if gate passes (MAE improvement ≥ 0.3 °F):**
```bash
# Promote HRRR+NBM only:
sqlite3 data/meteoedge.db "UPDATE bot_config SET value='hrrr_nbm' WHERE key='FORECAST_STACK';"

# Promote ECMWF+ICON only:
sqlite3 data/meteoedge.db "UPDATE bot_config SET value='intl_ecmwf_icon' WHERE key='FORECAST_STACK';"

# Promote both:
sqlite3 data/meteoedge.db "UPDATE bot_config SET value='full' WHERE key='FORECAST_STACK';"
```

**Step 4 — Monitor for 7 days** after promotion. Watch per-station MAE in the dashboard DEB panel. Roll back immediately if MAE regresses by > 0.5 °F vs pre-promotion baseline.

---

## Ensemble Sigma Promotion Gate (issue #451)

### USE_ENSEMBLE_SIGMA config flag

The `USE_ENSEMBLE_SIGMA` DB config key is a single global switch controlling whether `ensemble_sigma_f` is computed from per-model ensemble standard deviation instead of the hardcoded `FORECAST_STDDEV_F = 2.0`:

| Value | Behavior |
|---|---|
| `false` | Default. Uses hardcoded `FORECAST_STDDEV_F = 2.0` everywhere. |
| `true` | Computes per-model ensemble sigma wherever the EMOS-shadow path runs (see #448). |

Change via the dashboard config panel or directly in the DB:

```bash
sqlite3 data/meteoedge.db "UPDATE bot_config SET value='true' WHERE key='USE_ENSEMBLE_SIGMA';"
```

### There is no separate promote-to-live step for this flag

`USE_ENSEMBLE_SIGMA` does not have its own shadow→live lifecycle. Per #448's
scope, ensemble sigma is only wired into the **EMOS-shadow** path (the
per-city `emos_shadow` mode already tracked in `src/model/emos_mode.py`) —
turning this flag on does not, by itself, change what is served to any live
trade. A city only starts being served *live* ensemble sigma once that city
itself is promoted to live trading through the **existing** [Station
Shadow→Live Promotion (issue #559)](#station-shadowlive-promotion-issue-559)
mechanism below — the same statistical bar (`compute_promotion_bar()`,
`PROMOTION_MIN_SETTLED_TRADES`, Wilson lower bound vs. break-even) that gates
every other station+side promotion. This flag has no parallel promotion
mechanism of its own.

**Step 1 — Enable the flag:**
```bash
sqlite3 data/meteoedge.db "UPDATE bot_config SET value='true' WHERE key='USE_ENSEMBLE_SIGMA';"
```
This only affects cities currently running in `emos_shadow` mode (per #448);
cities on `legacy` or `emos_primary` are unaffected, and no city's live-served
predictions change as a result of this step alone.

**Step 2 — Monitor for 5 days:**
- Watch the dashboard **EMOS** tab for CRPS scores of shadow-mode cities (EMOS-vs-legacy comparison, per the existing `emos_crps_log` rows).
- Watch the dashboard **Promotion** tab (`/api/promotion-bar`) for any change in shadow win-rate statistics for affected cities.
- Check `logs/bot.log` for any errors related to ensemble sigma computation.

**Step 3 — Live promotion happens per-city via the existing #559 path:**
Once a city's shadow data (now informed by ensemble sigma) clears the #559
promotion bar, promote that city+side to live exactly as documented in
"Station Shadow→Live Promotion" below — e.g.:
```bash
sqlite3 data/meteoedge.db "UPDATE station_overrides SET no_enabled=1 WHERE station='WSSS';"
```
`USE_ENSEMBLE_SIGMA` itself is never "promoted" — it stays a global on/off
switch for whether shadow-mode cities compute ensemble sigma at all.

### Roll back

```bash
sqlite3 data/meteoedge.db "UPDATE bot_config SET value='false' WHERE key='USE_ENSEMBLE_SIGMA';"
```
Reverting the flag returns all EMOS-shadow cities to the hardcoded
`FORECAST_STDDEV_F` immediately; it has no effect on stations already
promoted to live via #559, since that promotion is tracked independently in
`station_overrides`.

---

## Station Shadow→Live Promotion (issue #559)

**This is the sole promotion path for moving a shadow station+side to live trading.**
It supersedes the ad-hoc thresholds proposed in issue #80 (`>=5 trades, 100% win
rate, >=3 days`, taken from an old `src/config.py` comment) — that bar was gameable
by noise (a handful of coin-flip wins reads as "100%") and never accounted for
trading costs. Issue #80 is **not closed**; see "Relationship to issue #80" below.

Do not confuse this with the **Forecast Stacks promotion gate** above — that gate
promotes a *forecast ingestion stack* (HRRR/NBM, ECMWF/ICON) based on backtested
MAE improvement. This section promotes a *station+side from shadow to live
trading* based on settled shadow P&L statistics.

### The rule

Implemented in `src/model/promotion_gate.py` (`compute_promotion_bar()`) and
surfaced on the dashboard's **Promotion** tab (`GET /api/promotion-bar`).

For each **station+side** with settled shadow trades, the tool computes:

- `n` — settled shadow trade count
- `win_rate` — wins / n
- `wilson_lower_bound` — the lower bound of the 95% Wilson score confidence
  interval on the win rate (see `wilson_lower_bound()`). The Wilson interval
  is used instead of the raw win rate specifically because it degrades
  gracefully for small `n` — a 5/5 or 9/9 streak reports a much lower bound
  than its headline win rate, which is what makes the #80 loophole
  statistically indefensible.
- `breakeven_win_rate` — the win rate required to break even at the station's
  average settled entry price, derived from `src/strategy/fee.py`'s taker fee
  model (`estimate_fee_cents()`), **not a bare 0.5**:
  `breakeven = (avg_entry_price_cents + fee_cents) / 100`.
- `days_coverage`, `avg_entry_price_cents`, `price_valid` (average entry price
  at/above `MIN_PRICE_CENTS` — below that, shadow data may not reflect live
  conditions; see the ZSPD comment in `src/config.py`).

**A station+side is eligible ⇔** `n >= PROMOTION_MIN_SETTLED_TRADES` **AND**
`wilson_lower_bound(wins, n) > breakeven_win_rate(avg_entry_price)`.

The dashboard reports one of three statuses per row:

| Status | Meaning |
|---|---|
| 🟢 `green` (ELIGIBLE) | Clears the bar: enough settled trades, Wilson lower bound beats break-even, and the average entry price is valid. |
| 🟡 `amber` (WATCH) | Directionally clears break-even but either `n` is still below the minimum, or the average entry price is below `MIN_PRICE_CENTS` (data-quality caveat). |
| 🔴 `red` (NOT YET) | No settled trades yet, or the Wilson lower bound does not clear break-even — the station+side has not demonstrated a statistically defensible edge net of costs. |

### Config

| Key | Default | Effect |
|---|---|---|
| `PROMOTION_MIN_SETTLED_TRADES` | `30` | Minimum settled shadow trades required for eligibility. |
| `PROMOTION_WILSON_CONFIDENCE` | `0.95` | Confidence level for the Wilson score lower bound. |
| `MIN_PRICE_CENTS` | `60` | Reused from the live entry gate to flag shadow data as price-valid. |

Editable via the dashboard **Config** tab (group: `promotion`) or directly in
the DB:

```bash
sqlite3 data/meteoedge.db "UPDATE bot_config SET value='30' WHERE key='PROMOTION_MIN_SETTLED_TRADES';"
```

### Advisory only — this tool never promotes anything

`compute_promotion_bar()` and `/api/promotion-bar` are **read-only**. They do
not write to `station_overrides`, `SHADOW_STATIONS`, or any other live-trading
config, and no automation acts on their output. A human (operator or Tech
Lead PM) must review the dashboard, judge whether the eligible station+side
also passes the data-coverage prerequisites (`/api/promotion-prerequisites` —
climb-rate history, ≥2 forecast models, TAF coverage, secondary observation
source, at least one settled loss), and then flip the station live manually,
e.g.:

```bash
sqlite3 data/meteoedge.db "UPDATE station_overrides SET no_enabled=1 WHERE station='WSSS';"
```

### Relationship to issue #80

Issue #80 proposed `scripts/station_promotion_check.py` (a standalone script)
plus the `>=5 trades / 100% WR / >=3 days` threshold and a
`/analytics/station_promotions` endpoint. Issue #559 supersedes the
*threshold* with the statistically defensible bar above, and the dashboard
surface with `/api/promotion-bar`. Issue #80 remains open — whether its
standalone script is still wanted (e.g. as a CLI wrapper around
`compute_promotion_bar()` for use outside the dashboard) is left as an open
question for the Tech Lead PM; see the comment thread on #80.

---

## `candidates` and `guardrail_events` retention policy (issue #699)

### Write volume

`poll_once()` now calls `db.insert_candidate()` for every scanned candidate,
alongside the existing `logs/candidates*.csv` write (which is unchanged and
remains the CSV surface). Before this, `db.log_candidate()`/`insert_candidate()`
had no production caller and `candidates` was always empty in production.

- **Expected volume:** ~25k rows/day (candidates), ~20k rows/day (guardrail_events).
- The CSV write in `_append_candidate()` is left in place; retiring it is a
  separate decision (#683), not part of this change.

### Retention policy

A daily purge job (`src/scripts/purge_retention.py`) removes old rows to control
database size:

| Table | Retention window | Schedule | Mechanism |
|---|---|---|---|
| `candidates` | 90 days | Daily at 01:00 UTC | DELETE WHERE ts < cutoff |
| `guardrail_events` | 60 days | Daily at 01:00 UTC | DELETE WHERE ts < cutoff |
| `copy_signals` | 30 days | Daily at 01:00 UTC | DELETE WHERE detected_at < cutoff (issue #1339) |

The purge job is:
- **Idempotent:** Safe to run repeatedly; only deletes rows older than the window.
- **Configurable:** Retention windows can be adjusted via environment variables:
  - `CANDIDATES_RETAIN_DAYS` (default: 90)
  - `GUARDRAIL_RETAIN_DAYS` (default: 60)
  - `COPY_SIGNALS_RETAIN_DAYS` (default: 30, issue #1339)
- **Monitorable:** Logs deleted row counts to `logs/purge.log`.

**Scheduled via systemd:**
```bash
systemctl enable meteoedge-purge-retention.timer
systemctl start meteoedge-purge-retention.timer
systemctl status meteoedge-purge-retention.timer
```

**Manual dry-run (no deletion):**
```bash
python -m src.scripts.purge_retention --dry-run
```

**Manual execution with custom retention windows:**
```bash
python -m src.scripts.purge_retention --candidates-days 120 --guardrail-days 90
```

Note: The 90-day candidates window allows sufficient time for population-level
analysis (#682 counterfactuals, #670 crowding backtests) and coincides with the
annual settlement cycle. The 60-day guardrail_events window balances operational
alerting history with database size, and can be extended during investigation
windows if needed (via `GUARDRAIL_RETAIN_DAYS` env var). The 30-day `copy_signals` window (issue #1339) matches the Activity Feed's own practical lookback -- the table was previously unbounded and growing ~120 rows/hour with no retention policy at all, which was also the root cause of the Activity Feed endpoint's full-table-scan latency (separately bounded via a query `LIMIT`, see `Database.get_copy_signals`).

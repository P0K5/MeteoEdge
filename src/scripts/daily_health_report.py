"""Daily health report email for MeteoEdge.

Gathers a snapshot of bot health, trading activity, data pipeline status,
EMOS progress, real order-book health for the H4 forward test's trading
zone, and standing progress tracking for the #1507 pre-registered package
test (#1521), then emails it as a plain-text report via SMTP.

The M3 remediation-plan metrics and their open-blocker checklist (#885/#897/
#893), the 2026-10-11 entry-gate widening experiment's impact tracker, the
per-station shadow-PnL breakdowns, and the Guardrails counter section are
retired from this report now that the weather-trading thesis is closed
(M3/M3d, 2026-08-28/2026-10-03) and station-level ROI was shown not to
persist out of sample (#1545 deep dive, issue #1581) -- their functions and
tests are deleted outright, not merely unregistered, per #1581's `git grep`
check that nothing outside this module and its own tests used them.

Usage::

    python -m src.scripts.daily_health_report           # send email
    python -m src.scripts.daily_health_report --dry-run # print to stdout

Schedule: systemd timer ``meteoedge-health-report.timer`` fires daily at
14:00 UTC (after settlement, resolve-outcomes, and prob-cap report).

Configuration (all from environment / ``.env``):

    SMTP_HOST        — SMTP server (default: smtp.gmail.com)
    SMTP_PORT        — SMTP port (default: 587)
    SMTP_USER        — SMTP sender address / login
    SMTP_PASS        — SMTP password or app password
    ALERT_EMAIL_TO   — recipient address (required)

Design constraints:
- Runs in ~seconds; all queries are lightweight aggregates.
- Degrades gracefully: if a section's data is unavailable it reports
  "(unavailable)" rather than crashing.
- All SMTP config comes from environment variables -- nothing committed.
"""

from __future__ import annotations

import argparse
import logging
import os
import smtplib
import sys
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

# ---------------------------------------------------------------------------
# Path setup -- make `src` importable from this script's location.
# ---------------------------------------------------------------------------
_HERE = Path(__file__).resolve().parent
if str(_HERE.parents[1]) not in sys.path:
    sys.path.insert(0, str(_HERE.parents[1]))

from src.logging_config import setup_logging  # noqa: E402
from src.data.log_error_classes import section as _build_log_errors  # noqa: E402
from src.scripts.favourite_rule_eval import (  # noqa: E402
    DEFAULT_FEE_RATE as _H4_DEFAULT_FEE_RATE,
    ENTRY_HI_CENTS as _H4_ENTRY_HI_CENTS,
    _fmt_pct as _fmt_roi_pct,
    _file_date as _h4_file_date,
    _parse_ts as _h4_parse_ts,
    build_trade_rows as _h4_build_trade_rows,
    clustered_bootstrap as _h4_clustered_bootstrap,
    load_outcomes as _h4_load_outcomes,
    section as _build_favourite_rule_status,
    select_first_qualifying_entries as _h4_select_first_qualifying_entries,
)
from src.strategy.favourite_pilot import section as _build_favourite_pilot_status  # noqa: E402
from src.strategy.scanner import (  # noqa: E402
    H4_ZONE_ASK_MAX_CENTS, H4_ZONE_ASK_MIN_CENTS, _ask_in_h4_zone as _in_h4_zone,
)
from src.utils.log_rotation import _read_jsonl_file, rotated_sources  # noqa: E402

#: Start of the M3 clean-data collection window, and the date station-days are
#: counted from. This has moved TWICE as probability defects landed mid-window
#: -- #917 (degF half-width ladders) went live 2026-08-01, #920 (truncation
#: without renormalisation) on 2026-08-05 -- so it is a constant rather than a
#: literal buried in a query. Both moves invalidated every station-day
#: collected before them; leaving the old date in place is how this report came
#: to print "362/300 (121%)" on 2026-08-04 against a window that was entirely
#: contaminated. Keep in step with docs/REMEDIATION_PLAN.md's M3 section.
M3_CLEAN_DATA_CLOCK_START = "2026-08-06"

#: Cities promoted to emos_primary as part of the 2026-10-11 entry-gate
#: change -- used by the #1507 package-test section to split "is the
#: promotion itself paying off" from the rest of the book.
EMOS_PRIMARY_PROMOTED_CITIES = (
    "Miami", "Seoul", "Kuala Lumpur", "Singapore",
    "Panama City", "London", "Paris",
)

#: T0 for #1507's pre-registered package test (YES>=0.90, no same-day
#: entries before 09:00 local, WSSS excluded, emos_primary daily refresh,
#: MODEL_PROB_CAP=0.97) -- the UTC instant the *last* of its four
#: components went live, confirmed by the PM in #1521's "T0 confirmed
#: (2026-11-10, PM)" comment on #1507. This has already moved twice as
#: components were added/corrected (2026-11-07 -> 2026-11-08 -> this value)
#: -- update by hand, in step with #1507's own "T0 confirmed"/"T0 RESET"
#: comments, never re-derive it from a restart log or guess it.
ISSUE_1507_T0 = "2026-11-10T21:30:41+00:00"

#: #1507's pre-registered decision checkpoints: an interim futility check
#: at n=150 settled trades (STOP -> NO-GO only if clearly losing), and the
#: final GO/NO-GO/INCONCLUSIVE decision at n=400. This report only tracks
#: progress toward them -- it never auto-applies the decision rule, which
#: needs a bootstrap read by a human (same discipline as #1452/#1453).
ISSUE_1507_FUTILITY_N = 150
ISSUE_1507_FINAL_N = 400

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# SMTP / email constants (mirrors src/monitoring/alerts.py)
# ---------------------------------------------------------------------------
ALERT_EMAIL_TO = os.getenv("ALERT_EMAIL_TO", "")
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")

# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------
POLL_WARN_MINUTES = 20
POLL_STALE_MINUTES = 60
# issue #914: warn if fewer than this fraction of expected polls landed in
# the last 24h, even if the most recent single poll was fine.
POLL_COUNT_WARN_RATIO = 0.7

# issue #1581: the Real order book (H4 zone) section's capture-health check.
# Below this fraction of in-zone rows (24h) actually getting a
# book_status='ok' outcome on either side, a WARN is folded into the
# Verdict -- a silent capture outage (ENABLE_CLOB_ENRICHMENT-style, or the
# #1579/#1580 batched fetch silently failing) must never still read
# "Healthy".
H4_BOOK_CAPTURE_OK_WARN_RATIO = 0.8
#: (lo, hi, label) cents bands for the spread table -- issue #1581's own
#: split, a finer cut of the capture zone than favourite_rule_eval's own
#: 80-84/85-89/90-97 (that module never sees 98-99c, since its own entry
#: band tops out at 97c).
H4_SPREAD_BANDS: "tuple[tuple[int, int, str], ...]" = (
    (H4_ZONE_ASK_MIN_CENTS, 84, "75-84"), (85, 89, "85-89"),
    (90, _H4_ENTRY_HI_CENTS, "90-97"), (98, H4_ZONE_ASK_MAX_CENTS, "98-99"),
)
#: First read of H4 at the real ask (issue #1581) -- a smaller, separate
#: threshold from the forward test's own final checkpoint (ISSUE_1545_FINAL_N
#: = 4000), since real-ask coverage only exists since book capture started
#: (#1579/#1580) and will take far longer to reach the H4 final itself.
REAL_ASK_FIRST_READ_N = 400

# issue #1495 requirement 6: staleness safety net for promoted cities'
# emos_primary coefficients. The daily refresh (scripts/run_emos_shadow.py
# :_refresh_primary) is expected to keep every promoted city's primary row
# current (subject to its own CRPS guard), so trained_at should normally
# never be more than a day or two old. 7 days tolerates the guard failing (or
# a thin-data day skipping the fit) for up to a week without WARNing, while
# still catching a stuck/broken refresh well within a season -- unlike the
# #1495 incident itself, where frozen 2026-10-10 coefficients went
# unnoticed for three weeks.
EMOS_PRIMARY_STALENESS_WARN_DAYS = 7

# issue #1237: `scan_decisions` stopped receiving writes on 2026-08-28 and
# nothing here noticed for a month, because every existing check reads a
# VALUE from a table (a count, a mean, a max) without first asking whether
# the table is still LIVE -- the same blind spot as #910-#914's unfireable
# rail metric, one layer up. `_build_table_liveness` below is the generic
# fix: assert liveness for every table this report actually depends on,
# rather than adding a fifth bespoke "is X stale" check.
#
# Each entry is (table, timestamp_column, warn_after_minutes).
# `warn_after_minutes` is "a few times" the table's normal write cadence --
# see the per-table comment -- never the cadence itself, so a single missed
# cycle does not WARN. Cadences are the ones observed in production and
# documented on issue #1237:
TABLE_LIVENESS_SPECS: "list[tuple[str, str, int]]" = [
    # ~200-255 rows/day (~6 min/row) via the unconditional per-poll
    # heartbeat -- already covered by `_build_bot_health`'s own gap/count
    # logic, but included here too so the generic mechanism is provably
    # able to catch it independently (issue #1237 test requirement).
    ("poll_runs", "poll_ts", 30),
    # ~200-255 rows/day, same order as poll_runs, but conditional on a
    # bracket actually clearing the candidate bar -- looser multiplier than
    # poll_runs to tolerate quiet stretches without a real fault.
    ("candidates", "ts", 60),
    # The table that actually died. ~319 distinct brackets/day when healthy;
    # it upserts on (station, ticker, date), but MAX(poll_ts) still advances
    # on every write regardless, so a stopped write path reads as its
    # newest row aging in real time. 6h catches the incident on day one
    # (age ~24h by day two), not a month later.
    ("scan_decisions", "poll_ts", 360),
    # Hourly per station.
    ("observations", "ts", 180),
    # Written once/day per station/model; 48h tolerates one missed day.
    ("model_forecast_log", "logged_at", 2880),
]

#: Tables that legitimately go quiet -- `risk_state` is written only on days
#: the bot actually trades -- and must therefore never appear in
#: ``TABLE_LIVENESS_SPECS``. This is an explicit allow-list, not a sweep of
#: every table (issue #1237 explicitly rules out the sweep: an unconditional
#: check would WARN on it every single day and train everyone to ignore the
#: report). Kept as a real constant, and asserted disjoint from
#: ``TABLE_LIVENESS_SPECS`` by a test, rather than left as an implicit
#: "just don't add them" convention nobody notices breaking.
TABLE_LIVENESS_QUIET_OK: "set[str]" = {"risk_state"}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: "datetime | None") -> str:
    if dt is None:
        return "N/A"
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def _fmt_pnl(eur: "float | None") -> str:
    if eur is None:
        return "N/A"
    sign = "+" if eur >= 0 else "-"
    return f"{sign}EUR{abs(eur):,.2f}"


def _fmt_pnl_contract(value: "float | None") -> str:
    """Shadow PnL is per single contract, not a EUR stake (win at 76c =
    +0.24, loss = -0.76) -- labelled distinctly from ``_fmt_pnl`` so it is
    never mistaken for a euro figure. Do not reuse ``_fmt_pnl`` here: it is
    shared with the live-trading sections, where the value really is EUR."""
    if value is None:
        return "N/A"
    sign = "+" if value >= 0 else "-"
    return f"{sign}{abs(value):,.2f}/contract"


def _fmt_pct(value: "float | None", digits: int = 1) -> str:
    if value is None:
        return "N/A"
    return f"{value * 100:.{digits}f}%"


def _fmt_age(minutes: float) -> str:
    """Render an age in minutes as the most readable unit for its size."""
    if minutes < 120:
        return f"{minutes:.0f} min"
    hours = minutes / 60
    if hours < 48:
        return f"{hours:.1f}h"
    return f"{hours / 24:.1f}d"


# ---------------------------------------------------------------------------
# Email delivery
# ---------------------------------------------------------------------------

def _send_email(subject: str, body: str) -> bool:
    """Deliver an email via SMTP.  Returns True on success."""
    if not SMTP_USER or not SMTP_PASS or not ALERT_EMAIL_TO:
        log.warning("SMTP not configured -- email not sent")
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = ALERT_EMAIL_TO
    msg.set_content(body)
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as smtp:
            smtp.ehlo()
            smtp.starttls()
            smtp.login(SMTP_USER, SMTP_PASS)
            smtp.send_message(msg)
        log.info("Health report email sent to %s", ALERT_EMAIL_TO)
        return True
    except Exception:
        log.exception("Failed to send health report email")
        return False


# ---------------------------------------------------------------------------
# Section builders -- each returns a list of lines (str).
# ---------------------------------------------------------------------------

def _build_header(today: datetime) -> list[str]:
    return [
        f"MeteoEdge Daily Health -- {today.strftime('%Y-%m-%d')}",
        "=" * 50,
        f"Generated: {_iso(today)}",
        "",
    ]


def _build_bot_health(db, today: datetime) -> "tuple[list[str], dict]":
    """Poll recency, poll count, and systemd status.

    Poll count and gap are derived from ``poll_runs`` -- an unconditional
    heartbeat written once per poll cycle by ``poll_once()`` (issue #914).
    ``scan_decisions`` is deliberately NOT used for this: it is only written
    when brackets are actually evaluated, which happens far less often than
    the bot polls, so counting it against a /288 denominator produced
    permanent false "5/288" alarms. The scan_decisions cadence is still
    surfaced below as a separate "Evaluated" line, since it is genuinely
    useful, just not a poll count.

    Returns ``(lines, flags)``. ``flags["status"]`` is one of
    ``OK / WARN / STALE / CRIT / UNKNOWN`` and is what ``_build_verdict``
    consumes -- never the rendered text (issue #914 defect 3).
    """
    lines = ["Bot Pulse", "-" * 10]
    flags: dict = {"status": "UNKNOWN"}
    try:
        row = db._conn.execute(
            "SELECT MAX(poll_ts) FROM poll_runs"
        ).fetchone()
        last_poll_str = row[0] if row and row[0] else None
        if last_poll_str:
            last_poll = datetime.fromisoformat(last_poll_str)
            gap_min = (_utc_now() - last_poll).total_seconds() / 60
            lines.append(f"  Last poll:   {_iso(last_poll)} ({gap_min:.0f} min ago)")

            # Polls in last 24h -- from the unconditional heartbeat, not
            # scan_decisions (issue #914 defect 1).
            cutoff = (today - timedelta(hours=24)).isoformat()
            count_row = db._conn.execute(
                "SELECT COUNT(*) FROM poll_runs WHERE poll_ts >= ?",
                (cutoff,),
            ).fetchone()
            poll_count = count_row[0] if count_row else 0
            expected = int(24 * 60 / 5)  # 288 polls/day at 5-min interval
            lines.append(f"  Polls 24h:   {poll_count}/{expected}")

            # Evaluated brackets (scan_decisions) -- a separate, genuinely
            # useful metric, but NOT a poll count: it is only written when
            # brackets are actually evaluated.
            # NOT COUNT(DISTINCT poll_ts): scan_decisions upserts on
            # (station, ticker, date), so each market keeps only its most
            # recent write and the surviving timestamps collapse to roughly one
            # per market's last scan. That query returned "4" on 2026-08-04 --
            # which reads as a dead pipeline and is in fact the expected steady
            # state of an upsert table. Count the live rows instead: it is
            # monotonic in coverage and means what the label says.
            eval_row = db._conn.execute(
                "SELECT COUNT(*) FROM scan_decisions WHERE poll_ts >= ?",
                (cutoff,),
            ).fetchone()
            eval_count = eval_row[0] if eval_row else 0
            lines.append(f"  Brackets live (scan_decisions, upserted): {eval_count}")

            # Check for gaps between heartbeats
            gaps = db._conn.execute(
                "SELECT poll_ts FROM poll_runs "
                "WHERE poll_ts >= ? ORDER BY poll_ts",
                (cutoff,),
            ).fetchall()
            max_gap = 0.0
            for i in range(1, len(gaps)):
                dt1 = datetime.fromisoformat(gaps[i - 1][0])
                dt2 = datetime.fromisoformat(gaps[i][0])
                gap = (dt2 - dt1).total_seconds() / 60
                if gap > max_gap:
                    max_gap = gap
            gap_warn = len(gaps) >= 2 and max_gap > POLL_WARN_MINUTES
            if gap_warn:
                lines.append(f"  [WARN] Max gap:    {max_gap:.0f} min (threshold: {POLL_WARN_MINUTES})")

            count_warn = poll_count < expected * POLL_COUNT_WARN_RATIO

            # issue #914 defect 2: fold the 24h poll-count shortfall and the
            # max gap into the status, not just the single most-recent gap.
            if gap_min > POLL_STALE_MINUTES:
                status = "STALE"
                detail = f"{gap_min:.0f} min since last poll"
            elif gap_warn or count_warn:
                status = "WARN"
                reasons = []
                if count_warn:
                    reasons.append(f"only {poll_count}/{expected} polls in 24h")
                if gap_warn:
                    reasons.append(f"max gap {max_gap:.0f} min")
                detail = ", ".join(reasons)
            elif gap_min > POLL_WARN_MINUTES:
                status = "WARN"
                detail = f"{gap_min:.0f} min since last poll"
            else:
                status = "OK"
                detail = "Healthy"

            tag = {"OK": "[OK]", "WARN": "[WARN]", "STALE": "[STALE]", "CRIT": "[CRIT]"}[status]
            lines.append(f"  Status:      {tag} {detail}")
            flags = {
                "status": status,
                "detail": detail,
                "poll_count_24h": poll_count,
                "expected_polls_24h": expected,
                "max_gap_min": max_gap,
            }
        else:
            lines.append("  Status:      [CRIT] No polls found in poll_runs")
            flags = {"status": "CRIT", "detail": "No polls found in poll_runs"}
    except Exception:
        log.exception("Bot health query failed")
        lines.append("  (unavailable -- query error)")
        flags = {"status": "UNKNOWN", "detail": "query error"}
    lines.append("")
    return lines, flags


def _build_table_liveness(db, today: datetime) -> "tuple[list[str], dict]":
    """WARN when a table this report depends on has stopped receiving writes.

    **The fix for issue #1237.** ``scan_decisions`` stopped receiving writes
    on 2026-08-28 and every section that reads it (bot pulse's "Brackets
    live" line, M3's leading indicators via ``bracket_evals`` -- a different
    table, but the same class of gap) kept reporting a VALUE computed from
    whatever was already there, with nothing asserting the table was still
    LIVE. This section is the generic version of that assertion, run against
    ``TABLE_LIVENESS_SPECS`` -- an explicit, hand-picked list of tables that
    must always be live, not a sweep of every table (``TABLE_LIVENESS_QUIET_OK``
    exists precisely because a sweep would false-WARN on tables that
    legitimately go quiet).

    Each table's ``MAX(timestamp_column)`` is compared against ``today``
    (mirroring ``_build_bot_health``'s own gap arithmetic). A table with zero
    rows reports as "no rows ever" rather than crashing on
    ``datetime.fromisoformat(None)`` -- absent data must WARN, not be
    silently skipped.

    Returns ``(lines, flags)``. ``flags["status"]`` is ``OK`` / ``WARN`` and
    ``flags["details"]`` carries one human-readable string per stale table
    for ``_build_verdict`` to surface -- there can be more than one stale
    table at once, unlike the single-status sections.
    """
    lines = ["Table Liveness", "-" * 14]
    flags: dict = {"status": "OK", "stale_tables": [], "details": []}
    for table, ts_col, warn_after_min in TABLE_LIVENESS_SPECS:
        try:
            row = db._conn.execute(f"SELECT MAX({ts_col}) FROM {table}").fetchone()
            newest_str = row[0] if row else None
        except Exception:
            log.exception("Table liveness query failed for %s", table)
            lines.append(f"  {table:<20} (unavailable -- query error)")
            continue

        if not newest_str:
            lines.append(f"  {table:<20} no rows ever                [WARN]")
            flags["stale_tables"].append(table)
            flags["details"].append(f"{table} has never been written to")
            continue

        newest = datetime.fromisoformat(newest_str)
        if newest.tzinfo is None:
            newest = newest.replace(tzinfo=timezone.utc)
        # Uses `today` (the moment `build_report` started), not a fresh
        # `_utc_now()` call, so this section's ages are deterministic given
        # its inputs and reproducible in tests -- unlike `_build_bot_health`,
        # which intentionally re-samples the wall clock for its single most
        # recent poll gap.
        age_min = (today - newest).total_seconds() / 60
        stale = age_min > warn_after_min
        age_str = _fmt_age(age_min)
        tag = "[WARN]" if stale else "[OK]"
        lines.append(f"  {table:<20} newest row {age_str:<10} old   {tag}")
        if stale:
            flags["stale_tables"].append(table)
            flags["details"].append(
                f"{table} stalled -- newest row {age_str} old "
                f"(warn threshold {_fmt_age(warn_after_min)})"
            )

    if flags["stale_tables"]:
        flags["status"] = "WARN"
    lines.append("")
    return lines, flags


def _build_trading(db, today: datetime) -> list[str]:
    """Live/shadow trades, P&L, open positions.

    Issue #1581: dropped "Win rate (last 20 settled, all-time)" and "Daily
    PnL: N/A" -- both describe the closed weather live book and read as
    misleading noise now that it has no live trading of its own (the
    favourite pilot has its own win-rate/PnL reporting in its own section).
    """
    lines = ["Trading (last 24h UTC)", "-" * 20]
    try:
        since = (today - timedelta(hours=24)).isoformat()

        # Live trades settled in last 24h
        live_row = db._conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(pnl), 0) FROM trades "
            "WHERE mode='live' AND settled_at IS NOT NULL AND pnl IS NOT NULL "
            "AND settled_at >= ?",
            (since,),
        ).fetchone()
        live_count, live_pnl = (live_row[0], live_row[1]) if live_row else (0, 0)
        lines.append(f"  Live settled:  {live_count} trades, {_fmt_pnl(live_pnl)}")

        # Shadow trades settled in last 24h (high direction only)
        shadow_row = db._conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(pnl), 0) FROM trades "
            "WHERE mode='shadow' AND direction='high' "
            "AND settled_at IS NOT NULL AND pnl IS NOT NULL "
            "AND settled_at >= ?",
            (since,),
        ).fetchone()
        shadow_count, shadow_pnl = (shadow_row[0], shadow_row[1]) if shadow_row else (0, 0)
        lines.append(f"  Shadow settled: {shadow_count} trades, {_fmt_pnl(shadow_pnl)}")

        # Open positions
        pos_row = db._conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(shares * entry_price / 100.0), 0) "
            "FROM open_positions"
        ).fetchone()
        open_count, exposure = (pos_row[0], pos_row[1]) if pos_row else (0, 0)
        lines.append(f"  Open positions: {open_count}, exposure {_fmt_pnl(exposure)}")

    except Exception:
        log.exception("Trading health query failed")
        lines.append("  (unavailable -- query error)")
    lines.append("")
    return lines


def _build_pipeline(db, today: datetime) -> list[str]:
    """Forecasts, observations, settlements recorded today."""
    lines = ["Data Pipeline (today UTC)", "-" * 18]
    try:
        today_str = today.strftime("%Y-%m-%d")

        # Observations
        obs = db._conn.execute(
            "SELECT COUNT(*) FROM observations WHERE date(ts) = ?",
            (today_str,),
        ).fetchone()[0]
        lines.append(f"  Observations:  {obs:,}")

        # Forecasts captured
        fc = db._conn.execute(
            "SELECT COUNT(*) FROM model_forecast_log WHERE date = ?",
            (today_str,),
        ).fetchone()[0]
        lines.append(f"  Forecasts:     {fc:,}")

        # Settlements resolved today
        settle_count = db._conn.execute(
            "SELECT COUNT(*) FROM settlements WHERE date(ts) = ?",
            (today_str,),
        ).fetchone()[0]
        lines.append(f"  Settlements:   {settle_count:,} resolved today")

        # Gamma vs METAR split
        gamma_count = db._conn.execute(
            "SELECT COUNT(*) FROM settlements WHERE date(ts) = ? "
            "AND resolution_source = 'gamma'",
            (today_str,),
        ).fetchone()[0]
        metar_count = db._conn.execute(
            "SELECT COUNT(*) FROM settlements WHERE date(ts) = ? "
            "AND resolution_source = 'metar'",
            (today_str,),
        ).fetchone()[0]
        if gamma_count + metar_count > 0:
            lines.append(f"    Gamma: {gamma_count}, METAR: {metar_count}")

    except Exception:
        log.exception("Pipeline health query failed")
        lines.append("  (unavailable -- query error)")
    lines.append("")
    return lines


def _marginal_accrual(pairs: "set[tuple[str, str]]",
                      today: "str | None" = None) -> int:
    """Station-days gained per additional COLLECTING DAY, from SETTLED dates.

    Not ``total / elapsed``: the first day opens two settlement dates at once
    (same-day and next-day together), so an average is inflated by it forever
    and only decays toward the truth.

    And not ``max`` over settlement dates either, which is what this did until
    2026-08-12. A settlement date's contribution SHRINKS as it settles -- its
    final polls are its most certain ones, so more brackets land on zero or the
    rail and are excluded, and de-duplication keeps the last poll. Measured:

        2026-08-06  16    2026-08-10  15
        2026-08-07  16    2026-08-11  15
        2026-08-08  16    2026-08-12  16
        2026-08-09  18    2026-08-13  28   <- not settled; max picked this
                          2026-08-14   1

    ``max`` locks onto the newest, least mature date and reported +28/day
    against a steady state of 16 -- projecting the 300 bar at 2026-08-18
    instead of ~2026-08-24, i.e. inviting the gate to run a week early on
    roughly 230 station-days.

    So: the MEDIAN over settlement dates that have finished collecting, which
    is every date before today. Median rather than mean because a single
    outage-thinned date should not drag the estimate (2026-08-11 collected 15
    against a normal 16). Dates from today onward are still accumulating polls
    and are excluded -- the same reasoning that excluded the partial current
    day before, applied to the right axis.
    """
    if not pairs:
        return 0
    if today is None:
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    per_settlement: "dict[str, int]" = {}
    for _station, settle in pairs:
        per_settlement[settle] = per_settlement.get(settle, 0) + 1

    settled = sorted(n for d, n in per_settlement.items() if d < today)
    if not settled:
        # Nothing has finished collecting yet -- fall back to the widest date
        # rather than reporting zero, but this is an early-window estimate.
        return max(per_settlement.values())
    mid = len(settled) // 2
    return (settled[mid] if len(settled) % 2
            else (settled[mid - 1] + settled[mid]) // 2)


def _scoreable_pairs(since_date: str,
                     rows: "list[dict] | None" = None) -> "set[tuple[str, str]]":
    """Distinct scoreable ``(station, settlement_date)`` pairs -- the 300 bar.

    **The exclusion set is the gate's, verbatim** -- shared predicates, not a
    re-matched list (see below). The UNIT counted is not verbatim: the gate
    (``apply_exclusions``) filters and counts ROWS; this counts distinct
    ``(station, settlement_date)`` PAIRS after de-duplicating each pair to its
    last poll. That is::

        {(station, settlement_date) for r in last_poll_per_pair
         if not excluded(r)}

    Distinct ``(station, settlement_date)`` pairs across the WHOLE window, not
    per poll day. That distinction is not pedantry. A settlement date is polled
    both as next-day and as same-day, so a per-poll-day count summed over days
    double-counts it -- which produced a "113/300, gate on 08-11" reading
    against a true 85/300 and a mid-August date.

    Reads ``bracket_evals``: it is append-only and is what the gate scores,
    while ``scan_decisions`` upserts on (station, ticker, date) and holds
    whatever a market last wrote. This
    count used to read ``scan_decisions`` even after #943 moved the mass check
    off it -- the two sat eight lines apart, disagreeing.

    Mirrors the gate's row exclusions -- missing prices, and every predicate
    in ``bss_market_vs_model_report.PRICE_EXCLUSION_PREDICATES`` (currently:
    exact-zero model probabilities, the fabricated-50/50 placeholder, and
    rail-clipped market prices) -- by iterating that SAME tuple
    ``apply_exclusions`` builds its cascade from, rather than naming
    individual predicates here. A predicate added to that tuple is picked up
    by this function automatically; this count cannot silently re-diverge
    from the gate's cascade the way it did the three times documented above
    (#1030), and a fourth time when #1028 added the fabricated-50/50
    exclusion to ``apply_exclusions`` only (#1035). The residual risk: a
    predicate added to ``apply_exclusions``'s inline cascade WITHOUT also
    being added to ``PRICE_EXCLUSION_PREDICATES`` still diverges silently --
    sharing the enumeration only closes the gap for predicates that go
    through it.

    One legitimate difference from ``apply_exclusions`` remains, and it is
    NOT a divergence to fix: this function counts distinct ``(station,
    settlement_date)`` PAIRS after de-duplicating to each pair's last poll,
    while ``apply_exclusions`` filters ROWS (every poll of every bracket).
    The exclusion PREDICATES are shared; the unit counted is not, because the
    300 bar and the gate's scored population answer different questions.
    """
    from src.scripts.bss_market_vs_model_report import (
        PRICE_EXCLUSION_PREDICATES, load_bracket_eval_rows)
    if rows is None:
        try:
            rows = load_bracket_eval_rows()
        except Exception:
            log.exception("bracket_evals read failed")
            return set()

    # DE-DUPLICATE FIRST, THEN EXCLUDE -- the gate's order, and the order is
    # the whole answer. `apply_exclusions` runs after de-duplication, so a
    # bracket-day is judged on the model's FINAL word about it: a bracket that
    # was contested at 09:00 and exact-zero by the last poll is excluded.
    #
    # Counting the other way round -- exclude every row, then take distinct
    # pairs -- keeps any bracket-day that was ever contested at any poll, and
    # on 2026-08-10 that read 173 against a true 111. Over half the count was
    # bracket-days the gate would drop.
    #
    # This is the third correction to this number. It first read scan_decisions
    # (an upsert table), then bracket_evals with the right unit but no
    # de-duplication, and now the gate's actual sequence. Each pass matched one
    # property of the funnel and missed another, so the invariant worth holding
    # on to is: mirror `bss_market_vs_model_report`'s pipeline, in its order.
    last_poll: "dict[tuple, tuple[str, dict]]" = {}
    for r in rows:
        ts = r.get("ts") or ""
        if ts[:10] < since_date:
            continue
        key = (r.get("station"), (r.get("end_date") or "")[:10], r.get("ticker"))
        prev = last_poll.get(key)
        if prev is None or ts > prev[0]:
            last_poll[key] = (ts, r)

    pairs: "set[tuple[str, str]]" = set()
    for (station, settle, _ticker), (_ts, r) in last_poll.items():
        if r.get("p_yes_raw") is None or r.get("yes_ask") is None or r.get("no_ask") is None:
            continue
        if any(pred(r) for pred in PRICE_EXCLUSION_PREDICATES):
            continue
        if station and settle:
            pairs.add((station, settle))
    return pairs


def _build_emos_progress(db, today: datetime) -> "tuple[list[str], dict]":
    """EMOS shadow status, CRPS comparison, and the emos_primary staleness
    safety net (issue #1495 requirement 6) -- compressed to 2 content lines
    (issue #1581): promoted-city count + refresh status, then shadow vs
    legacy CRPS. The per-city "Top 5 by samples" list is dropped; the #1507
    section below already tracks promotion-readiness detail that matters.

    Returns ``(lines, flags)``. ``flags["status"]`` is ``WARN`` when any city
    currently promoted to ``emos_primary`` (``emos_mode_override`` table) has
    a ``trained_at`` older than ``EMOS_PRIMARY_STALENESS_WARN_DAYS``, or no
    ``emos_primary`` row at all under the active forecast/sigma track. The
    daily refresh (``scripts/run_emos_shadow.py:_refresh_primary``) is
    expected to keep every promoted city's primary row current each day it
    clears its CRPS guard, so staleness here means that guard has been
    failing repeatedly, or the refresh has silently stopped running
    altogether -- exactly the failure mode #1495 was filed to stop from
    going unnoticed again (frozen 2026-10-10 coefficients, caught only by
    manual inspection three weeks later).
    """
    lines = ["EMOS Status", "-" * 10]
    flags: dict = {"status": "OK", "details": []}

    # --- Line 1: promoted-city count + refresh status (requirement 6) -----
    try:
        promoted = sorted(db.get_cities_with_effective_mode("emos_primary"))
        if promoted:
            stale: list[str] = []
            for city in promoted:
                row = db.get_emos_coefficients(city, "emos_primary")
                if row is None or not row.get("trained_at"):
                    stale.append(f"{city}: no emos_primary row for active track")
                    continue
                trained_at = datetime.fromisoformat(row["trained_at"])
                if trained_at.tzinfo is None:
                    trained_at = trained_at.replace(tzinfo=timezone.utc)
                age_days = (today - trained_at).total_seconds() / 86400
                if age_days > EMOS_PRIMARY_STALENESS_WARN_DAYS:
                    stale.append(f"{city}: emos_primary {age_days:.1f}d stale")

            if stale:
                flags["status"] = "WARN"
                flags["details"] = [f"emos_primary stale -- {s}" for s in stale]
                lines.append(
                    f"  Promoted (emos_primary): {len(promoted)} cities, "
                    f"[WARN] {len(stale)} stale: " + "; ".join(stale)
                )
            else:
                lines.append(
                    f"  Promoted (emos_primary): {len(promoted)} cities, "
                    f"[OK] all promoted cities refreshed within "
                    f"{EMOS_PRIMARY_STALENESS_WARN_DAYS}d"
                )
    except Exception:
        log.exception("EMOS primary staleness check failed")
        lines.append("  (emos_primary staleness check unavailable -- query error)")

    # --- Line 2: shadow vs legacy CRPS -------------------------------------
    try:
        shadow_row = db._conn.execute(
            "SELECT AVG(crps_score), COUNT(*) "
            "FROM emos_crps_log WHERE model_mode='emos_shadow'"
        ).fetchone()
        legacy_row = db._conn.execute(
            "SELECT AVG(crps_score), COUNT(*) "
            "FROM emos_crps_log WHERE model_mode='legacy'"
        ).fetchone()
        if shadow_row and shadow_row[0] is not None:
            shadow_crps, _n_shadow = shadow_row
            legacy_crps, _n_legacy = legacy_row if legacy_row else (None, 0)
            delta = (legacy_crps or 0) - (shadow_crps or 0)  # positive = EMOS better
            arrow = "OK" if delta > 0 else "watch"
            lines.append(f"  Shadow CRPS:    {shadow_crps:.2f} vs legacy {legacy_crps:.2f} ({arrow} d={delta:+.2f})")
        else:
            lines.append("  Shadow CRPS:    no cities in emos_shadow yet")
    except Exception:
        log.exception("EMOS progress query failed")
        lines.append("  (unavailable -- query error)")
    lines.append("")
    return lines, flags


def _build_1507_package_status(db, today: datetime) -> list[str]:
    """Standing progress tracker for #1507's pre-registered package test
    (issue #1521): progress toward the n=150 futility checkpoint and n=400
    final decision, then overall / by-side / emos_primary-promoted-vs-rest
    breakdowns, all since ``ISSUE_1507_T0``. The per-station breakdown this
    used to delegate to is gone (issue #1581: station-level ROI does not
    persist out of sample, #1545 deep dive).

    Same-day only (``COALESCE(is_next_day, 0) = 0``, ``direction='high'``):
    #1507's own pre-registration (population) is same-day only.

    This is descriptive status, not a WARN condition -- no ``_build_verdict``
    entry. It never auto-applies #1507's decision rule (that needs a
    bootstrap read by a human, same discipline as #1452/#1453); issue #1581
    dropped the former ``[FUTILITY CHECK DUE]`` marker for the same reason
    it was stale at 351/150 for weeks -- this module has no signal for
    "the PM already ran the futility check", only for "n has reached it",
    so the marker could only ever say "due", never "done", and nothing here
    may write that state back (this report is read-only by design). The
    plain ``n/N`` counts below are the marker now; a human watching #1507
    itself still decides when the check has actually been run.

    Every PnL figure is shown twice, explicitly labelled ``sum`` and
    ``avg`` -- this project has been burned once already by a sum being
    misread as a per-trade average (see #1521), so both are spelled out
    rather than left for the reader to infer.
    """
    t0_date = ISSUE_1507_T0.split("T")[0]
    lines = [f"#1507 Package Test Status (since {t0_date})", "-" * 50]
    try:
        since = ISSUE_1507_T0
        from src.config import STATIONS, station_city
        promoted_stations = tuple(
            s[0] for s in STATIONS if station_city(s) in EMOS_PRIMARY_PROMOTED_CITIES
        )

        def _agg(extra_sql: str = "", extra_params: tuple = ()):
            return db._conn.execute(
                "SELECT COUNT(*), "
                "SUM(CASE WHEN outcome IS NOT NULL THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END), "
                "COALESCE(SUM(pnl), 0), "
                "AVG(CASE WHEN outcome IS NOT NULL THEN actual_price END) "
                "FROM trades WHERE mode='shadow' AND direction='high' "
                "AND ts >= ? AND COALESCE(is_next_day, 0) = 0" + extra_sql,
                (since, *extra_params),
            ).fetchone()

        def _emit(label: str, row, indent: str = "    ") -> None:
            n, settled, wins, losses, pnl, avg_price = row
            n = n or 0
            settled = settled or 0
            wins = wins or 0
            losses = losses or 0
            pnl = pnl or 0.0
            pending = n - settled
            wr = (wins / (wins + losses)) if (wins or losses) else None
            breakeven = (avg_price / 100.0) if avg_price is not None else None
            pnl_display = pnl if settled else None
            avg_pnl = (pnl / settled) if settled else None
            lines.append(
                f"{indent}{label}: {n} trades, {settled} settled "
                f"({pending} pending), win% {_fmt_pct(wr)} "
                f"(breakeven {_fmt_pct(breakeven)}) ({wins}W/{losses}L)"
            )
            lines.append(
                f"{indent}  PnL: sum {_fmt_pnl_contract(pnl_display)}, "
                f"avg {_fmt_pnl_contract(avg_pnl)}"
            )

        overall_row = _agg()
        overall_n = overall_row[0] or 0
        if not overall_n:
            lines.append("  No #1507 trades yet.")
            lines.append("")
            return lines

        overall_settled = overall_row[1] or 0
        lines.append(
            f"  n={overall_settled}/{ISSUE_1507_FUTILITY_N} toward the "
            f"futility check, {overall_settled}/{ISSUE_1507_FINAL_N} "
            f"toward final"
        )
        lines.append("")

        _emit("Overall", overall_row)
        lines.append("")

        lines.append("  By side:")
        side_rows = db._conn.execute(
            "SELECT side, COUNT(*), "
            "SUM(CASE WHEN outcome IS NOT NULL THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END), "
            "COALESCE(SUM(pnl), 0), "
            "AVG(CASE WHEN outcome IS NOT NULL THEN actual_price END) "
            "FROM trades WHERE mode='shadow' AND direction='high' "
            "AND ts >= ? AND COALESCE(is_next_day, 0) = 0 "
            "GROUP BY side ORDER BY side",
            (since,),
        ).fetchall()
        for side, *rest in side_rows:
            _emit(side, tuple(rest))
        lines.append("")

        if promoted_stations:
            lines.append("  emos_primary-promoted (7) vs rest:")
            placeholders = ",".join("?" * len(promoted_stations))
            promoted_row = _agg(f" AND station IN ({placeholders})",
                                 promoted_stations)
            rest_row = _agg(f" AND station NOT IN ({placeholders})",
                             promoted_stations)
            _emit("Promoted (7)", promoted_row)
            _emit("Rest", rest_row)
            lines.append("")

        # Issue #1543: descriptive split of the SAME same-day population by
        # whether the market's own date (new `market_date` column, NULL for
        # rows written before this issue/unbackfilled) agrees with the
        # station-local calendar day the row was entered on. Purely
        # descriptive -- never changes the n/checkpoint counters, the
        # is_next_day population, or any gate/probability above. Guarded in
        # its own try/except so a DB without the `market_date` column (or
        # any other failure here) degrades only this block, not the whole
        # #1507 section.
        lines.extend(_build_1543_market_date_split(db, since))

    except Exception:
        log.exception("#1507 package-status query failed")
        lines.append("  (unavailable -- query error)")
        lines.append("")
    return lines


def _build_1543_market_date_split(db, since: str) -> list[str]:
    """Descriptive true-market-date split for ``_build_1507_package_status``
    (issue #1543) -- see that function's call site for why this must never
    change its n/checkpoint counters.

    Buckets the same same-day shadow population (``mode='shadow'``,
    ``direction='high'``, ``ts >= since``, ``COALESCE(is_next_day, 0) = 0``)
    into:
        - "true same-day": market_date == the station-local calendar date
          the row was entered on.
        - "next local day (UTC-evening)": market_date == that local date + 1
          day -- an evening western-hemisphere entry that is UTC-same-day
          but settles on the station's next local day (the #1543 bug).
        - "unknown": market_date is NULL (not yet backfilled) or the
          station has no known timezone.
    """
    lines = ["  By true market date (issue #1543):"]
    try:
        import pytz
        from dateutil import parser as dtparse

        from src.config import STATION_TZ

        rows = db._conn.execute(
            "SELECT station, ts, market_date, outcome, pnl, actual_price "
            "FROM trades WHERE mode='shadow' AND direction='high' "
            "AND ts >= ? AND COALESCE(is_next_day, 0) = 0",
            (since,),
        ).fetchall()

        buckets: dict = {
            "true same-day": [],
            "next local day (UTC-evening)": [],
            "unknown": [],
        }
        for station, ts, market_date, outcome, pnl, actual_price in rows:
            item = (outcome, pnl, actual_price)
            if not market_date:
                buckets["unknown"].append(item)
                continue
            try:
                md = date.fromisoformat(str(market_date)[:10])
            except ValueError:
                buckets["unknown"].append(item)
                continue
            tz_name = STATION_TZ.get(station)
            if tz_name is None:
                buckets["unknown"].append(item)
                continue
            try:
                t = dtparse.parse(ts)
                if t.tzinfo is None:
                    t = t.replace(tzinfo=pytz.UTC)
                local_date = t.astimezone(pytz.timezone(tz_name)).date()
            except (ValueError, OverflowError):
                buckets["unknown"].append(item)
                continue

            if md == local_date:
                buckets["true same-day"].append(item)
            elif md == local_date + timedelta(days=1):
                buckets["next local day (UTC-evening)"].append(item)
            else:
                buckets["unknown"].append(item)

        for label in ("true same-day", "next local day (UTC-evening)", "unknown"):
            items = buckets[label]
            n = len(items)
            settled_items = [it for it in items if it[0] is not None]
            settled = len(settled_items)
            wins = sum(1 for _, pnl, _ in settled_items if (pnl or 0) > 0)
            losses = sum(1 for _, pnl, _ in settled_items if (pnl or 0) < 0)
            pnl_sum = sum(pnl or 0.0 for _, pnl, _ in settled_items)
            prices = [ap for _, _, ap in settled_items if ap is not None]
            avg_price = (sum(prices) / len(prices)) if prices else None
            row = (n, settled, wins, losses, pnl_sum, avg_price)
            lines.extend(_format_1507_emit(label, row))
        lines.append("")
    except Exception:
        log.exception("#1543 market-date split query failed")
        lines.append("  (unavailable -- query error)")
        lines.append("")
    return lines


def _format_1507_emit(label: str, row, indent: str = "    ") -> list[str]:
    """Same formatting as the ``_emit`` closure inside
    ``_build_1507_package_status``, factored out so
    ``_build_1543_market_date_split`` can reuse it without reaching into a
    closure. Keep both in sync if the display format changes.
    """
    n, settled, wins, losses, pnl, avg_price = row
    n = n or 0
    settled = settled or 0
    wins = wins or 0
    losses = losses or 0
    pnl = pnl or 0.0
    pending = n - settled
    wr = (wins / (wins + losses)) if (wins or losses) else None
    breakeven = (avg_price / 100.0) if avg_price is not None else None
    pnl_display = pnl if settled else None
    avg_pnl = (pnl / settled) if settled else None
    return [
        f"{indent}{label}: {n} trades, {settled} settled "
        f"({pending} pending), win% {_fmt_pct(wr)} "
        f"(breakeven {_fmt_pct(breakeven)}) ({wins}W/{losses}L)",
        f"{indent}  PnL: sum {_fmt_pnl_contract(pnl_display)}, "
        f"avg {_fmt_pnl_contract(avg_pnl)}",
    ]


# ---------------------------------------------------------------------------
# Real order book (H4 zone) -- issue #1581
#
# #1545's H4 favourite-longshot forward test has only ever been scored
# against Gamma's displayed/mid price (`yes_ask`/`no_ask`), never a real
# order-book ask (see #1545 PM comment 2026-12-13). #1579/#1580 started
# capturing real top-5 book levels (`*_ask_levels`/`*_bid_levels`) and a
# per-side `*_book_status` ('ok'/'empty'/'error') for brackets displayed in
# [H4_ZONE_ASK_MIN_CENTS, H4_ZONE_ASK_MAX_CENTS] = [75, 99]c, bounded to one
# batched request/poll. This section asks three questions of that new data:
# is capture actually working, how far is the real ask from the displayed
# price, and does the H4 Rule A edge survive pricing at the real ask.
#
# `favourite_rule_eval.load_snapshots` projects each row down to the 9
# fields its own pipeline needs and drops every book field -- so this
# section has its own streaming, file-level-date-pruned reader below,
# mirroring that module's memory discipline (``MemoryMax=3G`` on the
# systemd unit) rather than reusing it directly. The ROI math itself
# (`select_first_qualifying_entries`/`build_trade_rows`/
# `clustered_bootstrap`/`fee_fraction`) IS reused, unchanged, from
# `favourite_rule_eval` -- this module must never re-derive or diverge from
# the forward test's own scoring, and never writes to any of that module's
# own outputs or tables.
# ---------------------------------------------------------------------------

#: The fields `_load_h4_book_snapshots` keeps per row -- `favourite_rule_eval
#: ._SNAPSHOT_FIELDS_NEEDED` plus the book fields that module's own
#: projection drops.
_H4_BOOK_FIELDS_NEEDED = (
    "ticker", "station", "date", "ts", "yes_ask", "no_ask", "is_next_day",
    "bracket_low", "bracket_high",
    "yes_book_status", "no_book_status",
    "yes_ask_levels", "no_ask_levels", "yes_bid_levels", "no_bid_levels",
)


def _load_h4_book_snapshots(
    since: str, until: "str | None" = None, base: "Path | None" = None,
) -> "list[dict]":
    """Stream ``direction='high'`` snapshot rows with ``ts`` in
    ``[since, until)``, projected to ``_H4_BOOK_FIELDS_NEEDED``.

    Mirrors ``favourite_rule_eval.load_snapshots``'s streaming, file-level
    date-pruned read over the rotated ``logs/snapshots.*.jsonl[.gz]``
    archive (same file-skip-by-filename-date logic, same per-row ``ts``
    filter, same "missing ``logs/`` -> empty list" self-gating) -- see that
    function's docstring for why decompressing/parsing every file on every
    call would fight this report's "runs in ~seconds" constraint. The only
    difference is the projection: book fields survive here, which is the
    whole reason this reader exists rather than reusing ``load_snapshots``.
    """
    from src.config import SNAPSHOTS_JSONL
    base = base if base is not None else SNAPSHOTS_JSONL
    since_dt = _h4_parse_ts(since)
    until_dt = _h4_parse_ts(until) if until else None
    since_date = since_dt.date() if since_dt is not None else None
    until_date = until_dt.date() if until_dt is not None else None

    out: "list[dict]" = []
    if not base.parent.exists():
        log.info("[real-order-book] %s missing -- no local logs/, skipping", base.parent)
        return out

    for path in rotated_sources(base):
        file_date = _h4_file_date(path)
        if file_date is not None:
            if since_date is not None and file_date < since_date:
                continue
            if until_date is not None and file_date > until_date:
                continue
        for row in _read_jsonl_file(path, is_gz=(path.suffix == ".gz")):
            if (row.get("direction") or "high") != "high":
                continue
            ts = _h4_parse_ts(row.get("ts"))
            if ts is None:
                continue
            if since_dt is not None and ts < since_dt:
                continue
            if until_dt is not None and ts >= until_dt:
                continue
            out.append({k: row.get(k) for k in _H4_BOOK_FIELDS_NEEDED})
    return out


def _rows_on_or_after(rows: "list[dict]", cutoff_dt: datetime) -> "list[dict]":
    """Rows whose ``ts`` parses to a datetime >= *cutoff_dt*. Every row from
    ``_load_h4_book_snapshots`` already has a parseable ``ts`` (unparseable
    ones are dropped at load time), so this never silently drops a row for
    a reason other than the cutoff."""
    out = []
    for r in rows:
        dt = _h4_parse_ts(r.get("ts"))
        if dt is not None and dt >= cutoff_dt:
            out.append(r)
    return out


def _level_price(level) -> "float | None":
    """Best price out of one book level. Production shape is a
    ``{"price": float, "size": float}`` dict (see
    ``scanner.enrich_h4_zone_book_levels``); a bare ``[price, size]``
    sequence is handled defensively too, since nothing here controls that
    module's on-disk format. Unparseable/missing -> ``None``, never a
    fabricated price."""
    if isinstance(level, dict):
        price = level.get("price")
    elif isinstance(level, (list, tuple)) and level:
        price = level[0]
    else:
        return None
    try:
        return float(price)
    except (TypeError, ValueError):
        return None


def _best_ask_price(levels: "list | None") -> "float | None":
    """First element of an ascending ask-levels list is the best (lowest)
    ask (issue #1579's own convention) -- ``None`` if *levels* is
    empty/missing."""
    if not levels:
        return None
    return _level_price(levels[0])


def _h4_zone_capture_health(rows: "list[dict]") -> dict:
    """Per-side ``book_status`` tally for rows displayed in the H4 zone on
    either side, and the capture-health WARN condition (issue #1581
    requirement A.1).

    WARNs when either (a) the ok-status share of in-zone row x side
    observations is below ``H4_BOOK_CAPTURE_OK_WARN_RATIO``, or (b) there
    is at least one in-zone row but not a single ok/empty/error status
    anywhere -- a silent capture outage (the batched fetch never even being
    attempted) must never still read healthy just because "empty" never
    happened to fire.
    """
    counts = {side: {"ok": 0, "empty": 0, "error": 0, "missing": 0}
              for side in ("yes", "no")}
    n_in_zone = 0
    for row in rows:
        if not (_in_h4_zone(row.get("yes_ask")) or _in_h4_zone(row.get("no_ask"))):
            continue
        n_in_zone += 1
        for side in ("yes", "no"):
            status = row.get(f"{side}_book_status")
            if status not in ("ok", "empty", "error"):
                status = "missing"
            counts[side][status] += 1

    total_ok = counts["yes"]["ok"] + counts["no"]["ok"]
    total_obs = n_in_zone * 2
    ok_ratio = (total_ok / total_obs) if total_obs else None
    any_status_at_all = any(
        counts[s][k] for s in ("yes", "no") for k in ("ok", "empty", "error")
    )
    warn = n_in_zone > 0 and (
        not any_status_at_all
        or (ok_ratio is not None and ok_ratio < H4_BOOK_CAPTURE_OK_WARN_RATIO)
    )
    return {
        "n_in_zone": n_in_zone, "counts": counts, "ok_ratio": ok_ratio,
        "any_status_at_all": any_status_at_all, "warn": warn,
    }


def _h4_spread_band(ask_cents) -> "str | None":
    for lo, hi, label in H4_SPREAD_BANDS:
        if ask_cents is not None and lo <= ask_cents <= hi:
            return label
    return None


def _h4_zone_spread_stats(rows: "list[dict]") -> dict:
    """Best-ask-vs-displayed spread (cents) for in-zone, ``book_status='ok'``
    sides, by band, plus the overall fillable-at-displayed-price share
    (issue #1581 requirement A.2). ``spread_cents = best_ask*100 -
    displayed_price`` -- positive means the real ask is WORSE (higher) than
    displayed."""
    by_band: "dict[str, list[float]]" = {label: [] for _, _, label in H4_SPREAD_BANDS}
    fillable = 0
    total = 0
    for row in rows:
        for side in ("yes", "no"):
            ask_cents = row.get(f"{side}_ask")
            if not _in_h4_zone(ask_cents):
                continue
            if row.get(f"{side}_book_status") != "ok":
                continue
            best = _best_ask_price(row.get(f"{side}_ask_levels"))
            if best is None:
                continue
            spread_cents = best * 100.0 - ask_cents
            band = _h4_spread_band(ask_cents)
            if band:
                by_band[band].append(spread_cents)
            total += 1
            if spread_cents <= 0:
                fillable += 1

    stats_by_band = {}
    for _, _, label in H4_SPREAD_BANDS:
        vals = sorted(by_band[label])
        n = len(vals)
        if not n:
            stats_by_band[label] = None
            continue
        median = (vals[n // 2] if n % 2
                  else (vals[n // 2 - 1] + vals[n // 2]) / 2.0)
        mean = sum(vals) / n
        p75 = vals[min(int(0.75 * n), n - 1)]
        stats_by_band[label] = {"n": n, "median": median, "mean": mean, "p75": p75}

    fillable_share = (fillable / total) if total else None
    return {"by_band": stats_by_band, "fillable_share": fillable_share, "n": total}


def _h4_real_ask_comparison(rows: "list[dict]", n_resamples: int = 2000) -> "dict | None":
    """H4 Rule A ROI at the real ask vs. the displayed price, on the SAME
    ``book_status='ok'`` subset (issue #1581 requirement A.3).

    *rows* must already be restricted to the window since the first
    snapshot carrying any book status (the caller's job -- this function
    has no opinion on dates). Reuses
    ``select_first_qualifying_entries``/``build_trade_rows``/
    ``clustered_bootstrap`` from ``favourite_rule_eval`` unchanged: this
    must score identically to the forward test itself, modulo the one
    deliberate change (cost = real best ask, not the displayed price).
    ``None`` when there are no Rule A entries at all in *rows*.
    """
    entries = _h4_select_first_qualifying_entries(rows)  # Rule A (hourly=False)
    if not entries:
        return None

    row_by_key: "dict[tuple, dict]" = {}
    for r in rows:
        row_by_key[(r.get("ticker"), r.get("ts"))] = r

    covered_entries: "list[dict]" = []
    real_ask_entries: "list[dict]" = []
    n_not_fillable = 0
    n_known_status = 0
    for e in entries:
        src_row = row_by_key.get((e["ticker"], e["ts"]))
        side = e["side"].lower()
        status = src_row.get(f"{side}_book_status") if src_row else None
        if status not in ("ok", "empty"):
            continue  # error/missing -- unknown, excluded from the fillability read too
        n_known_status += 1
        if status == "empty":
            n_not_fillable += 1
            continue
        best = _best_ask_price(src_row.get(f"{side}_ask_levels")) if src_row else None
        if best is None:
            n_not_fillable += 1
            continue
        best_cents = best * 100.0
        if best_cents > _H4_ENTRY_HI_CENTS:  # >97c -- outside the rule's own band
            n_not_fillable += 1
        covered_entries.append(e)
        real_ask_entries.append({**e, "ask_cents": best_cents})

    tickers = {e["ticker"] for e in entries}
    outcomes = _h4_load_outcomes(tickers)

    displayed_rows = _h4_build_trade_rows(covered_entries, outcomes, fee_rate=_H4_DEFAULT_FEE_RATE)
    real_rows = _h4_build_trade_rows(real_ask_entries, outcomes, fee_rate=_H4_DEFAULT_FEE_RATE)
    boot_displayed = _h4_clustered_bootstrap(displayed_rows, n_resamples=n_resamples)
    boot_real = _h4_clustered_bootstrap(real_rows, n_resamples=n_resamples)

    return {
        "n_entries": len(entries), "n_covered": len(covered_entries),
        "displayed": boot_displayed, "real_ask": boot_real,
        "n_not_fillable": n_not_fillable, "n_known_status": n_known_status,
    }


def _build_real_order_book(db, today: datetime) -> "tuple[list[str], dict]":
    """Real order book (H4 zone) -- issue #1581. See the module section
    above for the full rationale; this is the report-section adapter.

    Reads only today's (UTC) and the trailing-7-day snapshot files via
    ``_load_h4_book_snapshots`` (file-level date pruning keeps this well
    within the systemd unit's ``MemoryMax=3G``). Never writes anywhere, and
    never changes ``favourite_rule_eval``'s own outputs.
    """
    lines = ["Real order book (H4 zone)", "-" * 27]
    flags: dict = {"status": "OK", "details": []}
    try:
        since_24h_dt = today - timedelta(hours=24)
        since_7d = (today - timedelta(days=7)).isoformat()

        rows_7d = _load_h4_book_snapshots(since=since_7d)
        if not rows_7d:
            lines.append("  No snapshot data available (no local logs/, or none in the last 7d).")
            lines.append("")
            return lines, flags

        # --- A.1 capture health (24h) --------------------------------------
        rows_24h = _rows_on_or_after(rows_7d, since_24h_dt)
        health = _h4_zone_capture_health(rows_24h)
        lines.append(
            f"  Capture health (24h): {health['n_in_zone']} rows displayed in "
            f"{H4_ZONE_ASK_MIN_CENTS}-{H4_ZONE_ASK_MAX_CENTS}c"
        )
        for side in ("yes", "no"):
            c = health["counts"][side]
            lines.append(f"    {side.upper():<4} ok={c['ok']} empty={c['empty']} "
                         f"error={c['error']} missing={c['missing']}")
        if health["warn"]:
            flags["status"] = "WARN"
            if not health["any_status_at_all"]:
                detail = "H4-zone book capture: zero rows have a book status in the last 24h"
            else:
                detail = (f"H4-zone book capture: ok {health['ok_ratio'] * 100:.0f}% "
                          f"of in-zone rows in the last 24h")
            flags["details"].append(detail)
            lines.append(f"  [WARN] {detail}")
        elif health["n_in_zone"] == 0:
            lines.append("  [OK] no in-zone rows in the last 24h (nothing to capture)")
        else:
            lines.append(f"  [OK] ok {health['ok_ratio'] * 100:.0f}% of in-zone rows (24h)")
        lines.append("")

        # --- A.2 spread (7d) -----------------------------------------------
        spread = _h4_zone_spread_stats(rows_7d)
        lines.append("  Spread (best ask vs displayed, 7d, book_status='ok'):")
        for _, _, label in H4_SPREAD_BANDS:
            s = spread["by_band"][label]
            if s is None:
                lines.append(f"    {label:<6} n=0")
            else:
                lines.append(
                    f"    {label:<6} n={s['n']:<5} median={s['median']:+.1f}c "
                    f"mean={s['mean']:+.1f}c p75={s['p75']:+.1f}c"
                )
        if spread["fillable_share"] is not None:
            lines.append(
                f"    Fillable at displayed price (best ask <= displayed): "
                f"{spread['fillable_share'] * 100:.0f}% (n={spread['n']})"
            )
        else:
            lines.append("    Fillable at displayed price: no ok-status observations yet")
        lines.append("")

        # --- A.3 H4 Rule A at the real ask ----------------------------------
        # Entries are selected over the FULL loaded window (rows_7d), not a
        # window pre-truncated to "since the first book-bearing row" -- that
        # would risk the #1572 bug (a ticker's TRUE first-qualifying poll
        # sitting just before the truncation point, so a later poll gets
        # mistaken for "first"). Instead, "since the first snapshot carrying
        # book data" falls out naturally below: an entry whose true
        # first-qualifying row predates book capture simply has no book
        # status (`None`), and `_h4_real_ask_comparison` already treats that
        # as "unknown" and excludes it.
        has_any_book_status = any(
            r.get("yes_book_status") is not None or r.get("no_book_status") is not None
            for r in rows_7d
        )
        if not has_any_book_status:
            lines.append(f"  H4 at real ask: n=0 (needs >= {REAL_ASK_FIRST_READ_N} for a read) "
                         "-- no book data yet.")
            lines.append("")
        else:
            cmp_result = _h4_real_ask_comparison(rows_7d)
            if cmp_result is None or not cmp_result["n_covered"]:
                lines.append(f"  H4 at real ask: n=0 (needs >= {REAL_ASK_FIRST_READ_N} for a read)")
                lines.append("")
            else:
                n = cmp_result["real_ask"]["n"]
                lines.append(f"  H4 at real ask: n={n} (needs >= {REAL_ASK_FIRST_READ_N} for a read)")
                lines.append(
                    f"    Displayed price: mean ROI {_fmt_roi_pct(cmp_result['displayed']['mean_roi'])}  "
                    f"95% CI [{_fmt_roi_pct(cmp_result['displayed']['ci_lo'])}, "
                    f"{_fmt_roi_pct(cmp_result['displayed']['ci_hi'])}]  "
                    f"p5 {_fmt_roi_pct(cmp_result['displayed']['p5'])}"
                )
                lines.append(
                    f"    Real ask:        mean ROI {_fmt_roi_pct(cmp_result['real_ask']['mean_roi'])}  "
                    f"95% CI [{_fmt_roi_pct(cmp_result['real_ask']['ci_lo'])}, "
                    f"{_fmt_roi_pct(cmp_result['real_ask']['ci_hi'])}]  "
                    f"p5 {_fmt_roi_pct(cmp_result['real_ask']['p5'])}"
                )
                if cmp_result["n_known_status"]:
                    nf, nk = cmp_result["n_not_fillable"], cmp_result["n_known_status"]
                    lines.append(
                        f"    Not fillable (ask >{_H4_ENTRY_HI_CENTS}c or empty book): "
                        f"{nf}/{nk} ({nf / nk * 100:.0f}%) of entries with a known book status"
                    )
                lines.append("")
    except Exception:
        log.exception("Real order book section failed")
        lines.append("  (unavailable -- query error)")
        lines.append("")
        flags = {"status": "UNKNOWN", "details": []}
    return lines, flags


def _running_commit_sha() -> "str | None":
    """Short SHA of the checked-out code (issue #913 item 4)."""
    import subprocess
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
            cwd=str(Path(__file__).resolve().parent),
        )
        sha = out.stdout.strip()
        return sha if out.returncode == 0 and sha else None
    except Exception:
        return None


def _build_silent_failures(db, today: datetime) -> "tuple[list[str], dict]":
    """Errors / silent failures (24h): scan_decisions write failures (issue
    #913), recorded by run.py as guardrail_events rows, plus the running
    commit SHA so "merged" vs "deployed" is visible. Any non-zero write
    failure sets ``n_write_failed`` which the verdict reports as CRIT."""
    lines = ["Errors / silent failures (24h)", "-" * 30]
    flags: dict = {"n_write_failed": 0, "n_signature_mismatch": 0}
    try:
        since = (today - timedelta(hours=24)).isoformat()
        rows = db._conn.execute(
            "SELECT event_type, COUNT(*), COALESCE(SUM(raw_value), 0) "
            "FROM guardrail_events WHERE ts >= ? AND event_type IN "
            "('scan_decision_write_failed', 'scan_decision_signature_mismatch') "
            "GROUP BY event_type",
            (since,),
        ).fetchall()
        by_type = {r[0]: (int(r[1]), int(r[2])) for r in rows}
        polls_w, rows_w = by_type.get("scan_decision_write_failed", (0, 0))
        polls_s, rows_s = by_type.get("scan_decision_signature_mismatch", (0, 0))
        flags["n_write_failed"] = rows_w + rows_s
        flags["n_signature_mismatch"] = polls_s
        lines.append(
            f"  scan_decisions upsert failures: {rows_w + rows_s} rows over "
            f"{polls_w + polls_s} poll(s)  |  signature/schema mismatch polls: {polls_s}"
        )
        if rows_w + rows_s:
            lines.append(
                "  [CRIT] scan_decisions writes are failing -- M3 station-days "
                "are being lost; check logs for '[scan_decisions] upsert failed'"
            )
    except Exception:
        log.exception("Silent-failure query failed")
        lines.append("  (unavailable -- query error)")
    sha = _running_commit_sha()
    lines.append(f"  Running commit: {sha or 'unknown'}")
    lines.append("")
    return lines, flags


#: A unit with more restarts than this since its last (re)start is alarming
#: regardless of its momentary state (issue #944: 348,602 / 78,547 restarts).
UNIT_RESTART_WARN = 5

_SYSTEMD_DIR = Path(__file__).resolve().parents[2] / "deploy" / "systemd"
_SYSTEMCTL_TIMEOUT_S = 10


def _systemctl(*args: str) -> str:
    """Run ``systemctl <args>`` and return stdout. Raises on any failure
    (missing binary, non-zero exit, timeout) so callers can degrade."""
    import subprocess
    proc = subprocess.run(
        ["systemctl", *args], capture_output=True, text=True,
        timeout=_SYSTEMCTL_TIMEOUT_S, check=True,
    )
    return proc.stdout


def _managed_units() -> "list[str]":
    """Unit names shipped in ``deploy/systemd/`` (what install.sh manages)."""
    return sorted(p.name for p in _SYSTEMD_DIR.iterdir()
                  if p.suffix in (".service", ".timer"))


def _build_services(db, today: datetime) -> "tuple[list[str], dict]":
    """Systemd unit health (issue #944): failed / restarting units, a high
    ``NRestarts`` (itself the alarm, independent of current state), and
    ``meteoedge*`` units present on the host but absent from deploy/systemd/.
    Degrades to ``(unavailable)`` if systemctl cannot be queried.

    Issue #1581: prints only units that are NOT in their expected state
    (running for a ``.service``, active for a ``.timer``), plus one summary
    line "N units OK" -- this used to print one line per managed unit
    unconditionally (20 lines of "OK" most days), which is exactly the kind
    of healthy-noise a daily email trains people to stop reading.
    """
    lines = ["Services", "-" * 8]
    flags: dict = {"status": "OK", "details": []}
    try:
        managed = _managed_units()
        problems: list[str] = []
        n_ok = 0
        for unit in managed:
            out = _systemctl("show", unit, "-p",
                             "ActiveState,SubState,NRestarts,LoadState")
            props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
            if props.get("LoadState") == "not-found":
                continue  # shipped but not installed on this host
            active = props.get("ActiveState", "?")
            sub = props.get("SubState", "?")
            try:
                n_restarts = int(props.get("NRestarts") or 0)
            except ValueError:
                n_restarts = 0
            bad = (active == "failed" or "auto-restart" in sub
                   or n_restarts > UNIT_RESTART_WARN)
            if bad:
                lines.append(f"  {unit:<44} {active} ({sub})  restarts={n_restarts}  [WARN]")
                problems.append(f"{unit} ({n_restarts} restarts)")
            else:
                n_ok += 1
        lines.append(f"  {n_ok} unit(s) OK")
        host = _systemctl("list-units", "meteoedge*", "--all", "--plain",
                          "--no-legend", "--no-pager")
        host_units = {line.split()[0] for line in host.splitlines() if line.split()}
        unmanaged = sorted(u for u in host_units
                           if u.endswith((".service", ".timer"))
                           and u not in set(managed))
        for u in unmanaged:
            lines.append(f"  [WARN] unmanaged unit on host, not in deploy/systemd/: {u}")
        details = []
        if problems:
            lines.append(f"  [WARN] {len(problems)} unit(s) failed or restarting: "
                         + ", ".join(problems))
            details.append(f"{len(problems)} unit(s) failed/restarting: "
                           + ", ".join(problems))
        if unmanaged:
            details.append("unmanaged unit(s): " + ", ".join(unmanaged))
        if details:
            flags = {"status": "WARN", "details": details}
    except Exception:
        log.exception("Systemd unit query failed")
        lines.append("  (unavailable -- systemctl query error)")
        flags = {"status": "UNKNOWN", "details": []}
    lines.append("")
    return lines, flags


#: Scheduled jobs watched by the heartbeat section (issue #1422, expanded to
#: every managed timer in #1581) and their expected run interval in seconds.
#: Keyed to ``OnCalendar``/``OnUnitActiveSec`` in deploy/systemd/<job>.timer;
#: src/tests asserts the two cannot drift. A timer with N evenly-spaced daily
#: ``OnCalendar`` entries gets ``24h / N`` here (``meteoedge-capture-forecasts``
#: fires 4x/day at 06:02/12:02/18:02/21:02 UTC -- uneven, but 6h still clears
#: its real 9h worst gap with room under ``JOB_OVERDUE_FACTOR``).
SCHEDULED_JOB_INTERVALS_S = {
    "meteoedge-archive": 24 * 3600,            # daily 12:30 UTC
    "meteoedge-capture-forecasts": 6 * 3600,   # 4x/day: 06:02/12:02/18:02/21:02 UTC
    "meteoedge-resolve-outcomes": 24 * 3600,   # daily 13:00 UTC
    "meteoedge-settle": 24 * 3600,             # daily 12:00 UTC
    "meteoedge-health-report": 24 * 3600,      # daily 14:00 UTC (this report itself)
    "meteoedge-rotate-logs": 24 * 3600,        # daily 00:05 UTC
    "meteoedge-purge-retention": 24 * 3600,    # daily 01:00 UTC
    "cryptoedge-resolve": 15 * 60,             # every 15 min (OnUnitActiveSec)
}
#: A job is overdue when its last trigger is older than this many intervals.
JOB_OVERDUE_FACTOR = 2


def _parse_systemd_ts(value: str) -> "datetime | None":
    """Parse a ``systemctl show`` timestamp (``Tue 2026-10-13 12:00:01 UTC``)
    to an aware datetime; ``None`` for empty / ``n/a`` / ``0``. Non-UTC zone
    names are interpreted in the host's local zone (what systemd printed)."""
    value = (value or "").strip()
    if value in ("", "n/a", "0"):
        return None
    parts = value.split()
    if parts and parts[0].isalpha():
        parts = parts[1:]  # drop weekday
    if len(parts) < 2:
        return None
    try:
        naive = datetime.strptime(" ".join(parts[:2]), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    if len(parts) > 2 and parts[2] in ("UTC", "GMT"):
        return naive.replace(tzinfo=timezone.utc)
    return naive.astimezone().astimezone(timezone.utc)


def _show_props(*args: str) -> "dict[str, str]":
    out = _systemctl("show", *args)
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def _build_job_heartbeat(db, today: datetime) -> "tuple[list[str], dict]":
    """Scheduled-job heartbeat (issue #1422, expanded to every managed timer
    in #1581): per timer-driven job, last run, last result, age, and an
    [OVERDUE]/[FAILED]/[INACTIVE]/[NEVER RUN] mark. A job whose timer is not
    installed on this host is skipped, never a WARN. Degrades to UNKNOWN if
    systemctl cannot be queried.

    Issue #1581: a timer that is ACTIVE (installed, enabled) but has never
    fired is now a WARN, not silent -- every job in ``SCHEDULED_JOB_INTERVALS_S``
    is a long-established production timer, so "installed, active, never
    run" is a real anomaly (a stuck/misconfigured unit), unlike "not
    installed on this host" above, which legitimately happens on a dev box.
    """
    lines = ["Scheduled Jobs", "-" * 14]
    flags: dict = {"status": "OK", "details": []}
    try:
        problems: list[str] = []
        for job, interval in SCHEDULED_JOB_INTERVALS_S.items():
            timer = _show_props(f"{job}.timer", "-p",
                                "LoadState,ActiveState,LastTriggerUSec")
            if timer.get("LoadState") == "not-found":
                lines.append(f"  {job:<30} (timer not installed on this host)")
                continue
            svc = _show_props(f"{job}.service", "-p", "Result,ExecMainStatus")
            last = _parse_systemd_ts(timer.get("LastTriggerUSec", ""))
            result = svc.get("Result", "?")
            status = svc.get("ExecMainStatus", "0")
            marks: list[str] = []
            if timer.get("ActiveState") != "active":
                marks.append("[INACTIVE]")
                problems.append(f"{job} timer {timer.get('ActiveState', '?')}")
            if last is None:
                when = "never run"
                marks.append("[NEVER RUN]")
                problems.append(f"{job} never run")
            else:
                age_s = (today - last).total_seconds()
                when = (f"{last:%Y-%m-%d %H:%M} UTC "
                        f"({age_s / 3600:.1f}h ago)")
                if age_s > JOB_OVERDUE_FACTOR * interval:
                    marks.append("[OVERDUE]")
                    problems.append(f"{job} overdue ({age_s / 3600:.1f}h)")
            if result not in ("success", "?") or status not in ("0", ""):
                marks.append("[FAILED]")
                problems.append(f"{job} last run failed "
                                f"(result={result}, exit={status})")
            lines.append(f"  {job:<30} last={when}  result={result}"
                         + ("  " + " ".join(marks) if marks else ""))
        if problems:
            flags = {"status": "WARN", "details": problems}
    except Exception:
        log.exception("Scheduled job heartbeat query failed")
        lines.append("  (unavailable -- systemctl query error)")
        flags = {"status": "UNKNOWN", "details": []}
    lines.append("")
    return lines, flags


#: Mirrors scripts/connectivity_watchdog.py's own defaults -- not imported
#: from there directly because that module chdir()s and mutates sys.path as
#: an import-time side effect (fine for its own standalone invocation via
#: the timer, not something this report's process should trigger).
_WATCHDOG_STATE_FILE = Path(__file__).resolve().parents[2] / "data" / "connectivity_watchdog_state.json"
_WATCHDOG_UNIT = "meteoedge-connectivity-watchdog.service"
_WATCHDOG_DEFAULT_THRESHOLD = 6


def _build_connectivity_watchdog(db, today: datetime) -> "tuple[list[str], dict]":
    """Connectivity watchdog status (issue #1491): did it have to auto-reboot
    the host in the last 24h, and how close the current failure streak is to
    doing so. A missing state file or unit (e.g. not yet deployed on this
    host) is reported informationally, not as a WARN -- only an actual
    reboot, or a live near-threshold streak, is."""
    lines = ["Connectivity Watchdog", "-" * 21]
    flags: dict = {"status": "OK", "details": [], "n_reboots_24h": 0}
    try:
        import json
        import subprocess

        threshold = int(os.getenv(
            "CONNECTIVITY_WATCHDOG_FAILURE_THRESHOLD", str(_WATCHDOG_DEFAULT_THRESHOLD)
        ))

        consecutive = None
        try:
            state = json.loads(_WATCHDOG_STATE_FILE.read_text())
            consecutive = int(state.get("consecutive_failures", 0))
        except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError):
            pass

        if consecutive is None:
            lines.append("  (no state file -- watchdog not installed or hasn't run on this host)")
        elif consecutive == 0:
            lines.append(f"  Current failure streak: 0/{threshold} (healthy)")
        else:
            lines.append(
                f"  [WARN] Current failure streak: {consecutive}/{threshold} -- "
                "host may be degraded or close to an auto-reboot"
            )
            flags["details"].append(
                f"connectivity watchdog at {consecutive}/{threshold} consecutive failures"
            )

        since = (today - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S UTC")
        try:
            proc = subprocess.run(
                ["journalctl", "-u", _WATCHDOG_UNIT, "--since", since,
                 "-g", "REBOOTING", "--no-pager", "-o", "cat"],
                capture_output=True, text=True, timeout=_SYSTEMCTL_TIMEOUT_S,
            )
            # journalctl's exit code for "no matches" varies by version/grep
            # mode -- count stdout lines rather than branch on returncode; a
            # genuine query failure (binary missing, timeout) is caught below
            # and reported as unavailable instead of silently reading as 0.
            n_reboots = len([line for line in proc.stdout.splitlines() if line.strip()])
        except (OSError, subprocess.TimeoutExpired):
            n_reboots = None

        if n_reboots is None:
            lines.append("  Reboots triggered (24h): (unavailable -- journalctl query error)")
            flags["status"] = "UNKNOWN"
        else:
            flags["n_reboots_24h"] = n_reboots
            if n_reboots:
                lines.append(
                    f"  [WARN] Reboots triggered (24h): {n_reboots} -- host was unreachable "
                    f"long enough to auto-reboot; see journalctl -u {_WATCHDOG_UNIT} for timestamps"
                )
                flags["details"].append(
                    f"connectivity watchdog auto-rebooted the host {n_reboots} time(s) in 24h"
                )
            else:
                lines.append("  Reboots triggered (24h): 0")

        if flags["details"]:
            flags["status"] = "WARN"
    except Exception:
        log.exception("Connectivity watchdog query failed")
        lines.append("  (unavailable -- query error)")
        flags = {"status": "UNKNOWN", "details": [], "n_reboots_24h": 0}
    lines.append("")
    return lines, flags


def _build_blockers(db, today: datetime) -> list[str]:
    """Known open issues status check."""
    lines = ["Open Blockers", "-" * 8]
    try:
        # #885: ensemble_sigma_f -- check if GEFS data is flowing
        gefs_count = db._conn.execute(
            "SELECT COUNT(*) FROM model_forecast_log WHERE model='gefs'"
        ).fetchone()[0]
        gefs_status = f"{gefs_count:,} GEFS rows" if gefs_count > 0 else "[WARN] NO GEFS DATA"
        lines.append(f"  #885 [M2]  ensemble_sigma_f -- {gefs_status}")

        # #897: KORD GEFS gap
        kord_gefs = db._conn.execute(
            "SELECT COUNT(*) FROM model_forecast_log WHERE model='gefs' AND station='KORD'"
        ).fetchone()[0]
        kord_status = "[OK] data flowing" if kord_gefs > 0 else "[WARN] gap confirmed"
        lines.append(f"  #897       KORD GEFS capture gap -- {kord_status} ({kord_gefs} rows)")

        # #893: EMOS training sigma order-dependent
        lines.append("  #893       EMOS training sigma order -- OPEN (triaged, after M3)")

    except Exception:
        log.exception("Blocker query failed")
        lines.append("  (unavailable -- query error)")
    lines.append("")
    return lines


def _build_verdict(sections: "list[tuple[str, list[str], dict]]") -> list[str]:
    """One-line health verdict, built from each section's own structured
    result -- never a substring scan over the whole rendered report.

    ``sections`` is ``[(name, lines, flags), ...]`` as assembled by
    ``build_report``. Sections that have been migrated to the flags contract
    (currently: ``bot``, ``table_liveness``, ``emos``, ``real_order_book`` --
    issue #1495's staleness check and #1581's capture-health check) are
    checked via their ``flags`` dict, scoped to the section that produced
    the condition -- this is what eliminates the issue #914 defect-3 bug (a
    WARN anywhere in the report getting attributed to an unrelated section).
    Full flags migration for the remaining sections (``trading``,
    ``pipeline``) is a natural fast-follow.

    Add new conditions here by reading ``flags_by_section`` -- this is the
    extension point for #913's error-aggregation section and CRIT path.
    """
    flags_by_section = {name: flags for name, _lines, flags in sections}
    all_text = "\n".join(line for _name, lines, _flags in sections for line in lines)

    crit_issues: list[str] = []
    warn_issues: list[str] = []
    unknown_issues: list[str] = []

    bot_flags = flags_by_section.get("bot", {})
    bot_status = bot_flags.get("status")
    if bot_status in ("STALE", "CRIT"):
        crit_issues.append("bot stale")
    elif bot_status == "WARN":
        warn_issues.append(bot_flags.get("detail") or "bot pulse degraded")

    # issue #1237: a stale table is reported as its own WARN(s), one per
    # affected table, rather than folded into an unrelated section's label --
    # the same "name the thing that actually tripped" discipline as the M3
    # sub-indicators below.
    table_liveness_flags = flags_by_section.get("table_liveness", {})
    if table_liveness_flags.get("status") == "WARN":
        warn_issues.extend(table_liveness_flags.get("details", []))

    silent_flags = flags_by_section.get("silent_failures", {})
    if silent_flags.get("n_write_failed"):
        crit_issues.append(
            f"{silent_flags['n_write_failed']} scan_decisions write failure(s) in 24h"
        )

    log_flags = flags_by_section.get("log_errors", {})
    if log_flags.get("n_new") or log_flags.get("n_spike"):
        warn_issues.append(
            f"log errors: {log_flags.get('n_new', 0)} new, "
            f"{log_flags.get('n_spike', 0)} spiking class(es) in 24h"
        )

    # issue #944: failed / restarting / unmanaged systemd units.
    warn_issues.extend(flags_by_section.get("services", {}).get("details", []))

    # issue #1422: overdue / failed / inactive scheduled jobs.
    warn_issues.extend(flags_by_section.get("job_heartbeat", {}).get("details", []))

    # issue #1491: connectivity watchdog auto-reboot (or a live near-threshold streak).
    warn_issues.extend(flags_by_section.get("connectivity_watchdog", {}).get("details", []))

    # issue #1495: a promoted city's emos_primary coefficients going stale
    # (the daily refresh's CRPS guard failing repeatedly, or the refresh
    # silently stopping altogether).
    warn_issues.extend(flags_by_section.get("emos", {}).get("details", []))

    # issue #1581: the H4-zone real order-book capture silently failing (or
    # never having attempted a fetch at all) -- a silent capture outage must
    # never still let this report say "Healthy".
    warn_issues.extend(flags_by_section.get("real_order_book", {}).get("details", []))

    # "unavailable" is the shared query-error fallback string emitted by
    # every section's own except-block -- it is intentionally checked across
    # the whole report, unlike the section-specific WARN markers above.
    if "unavailable" in all_text:
        warn_issues.append("partial data only")

    # Precedence: CRIT > WARN > UNKNOWN > OK
    if crit_issues:
        all_issues = crit_issues + warn_issues + unknown_issues
        verdict = f"[CRIT] Degrading -- {', '.join(all_issues)}"
    elif warn_issues:
        all_issues = warn_issues + unknown_issues
        verdict = f"[WARN] Stable -- watch: {', '.join(all_issues)}"
    elif unknown_issues:
        verdict = f"[UNKNOWN] Cannot fully assess -- {', '.join(unknown_issues)}"
    else:
        verdict = "[OK] Healthy -- all systems nominal"

    return ["Verdict", "-" * 6, f"  {verdict}", ""]


def build_report(db) -> str:
    """Assemble the full report body from all sections.

    Each section builder may return either ``list[str]`` (the legacy
    contract) or ``(list[str], dict)`` -- lines plus structured status flags
    (issue #914 defect 3). Both are normalized here so ``_build_verdict`` can
    always work off structured, per-section results.
    """
    today = _utc_now()

    sections: list[tuple[str, list[str], dict]] = []
    for name, builder in [
        ("services", _build_services),
        ("job_heartbeat", _build_job_heartbeat),
        ("connectivity_watchdog", _build_connectivity_watchdog),
        ("bot", _build_bot_health),
        ("table_liveness", _build_table_liveness),
        ("trading", _build_trading),
        ("pipeline", _build_pipeline),
        ("emos", _build_emos_progress),
        ("silent_failures", _build_silent_failures),
        ("log_errors", _build_log_errors),
        ("package_1507", _build_1507_package_status),
        ("real_order_book", _build_real_order_book),
        ("favourite_rule_h4", _build_favourite_rule_status),
        ("favourite_pilot_h4", _build_favourite_pilot_status),
    ]:
        try:
            result = builder(db, today)
        except Exception:
            log.exception("Section %s failed entirely", name)
            sections.append((name, [f"({name} -- ERROR, see log)", ""], {}))
            continue
        if isinstance(result, tuple):
            lines, flags = result
        else:
            lines, flags = result, {}
        if name == "favourite_rule_h4" and lines and lines[-1] == "":
            # Issue #1581: the H4 section itself (favourite_rule_eval.section)
            # is never changed -- its numbers stay exactly as computed, priced
            # at the displayed/mid price. This note is appended here, by
            # build_report, not inside that module, so "do not change
            # favourite_rule_eval's outputs" stays literally true.
            lines = lines[:-1] + [
                "  (priced at displayed/mid price -- see Real order book section)",
                "",
            ]
        sections.append((name, lines, flags))

    # Collect all lines + verdict
    body_lines = _build_header(today)
    for _, lines, _flags in sections:
        body_lines.extend(lines)
    body_lines.extend(_build_verdict(sections))

    body_lines.append("-" * 50)
    body_lines.append("MeteoEdge daily health report -- auto-generated")
    return "\n".join(body_lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: "list[str] | None" = None) -> int:
    setup_logging()
    parser = argparse.ArgumentParser(
        description="MeteoEdge daily health report -- query DB, email summary."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print report to stdout instead of sending email.",
    )
    args = parser.parse_args(argv)

    # Lazy import so --help works without the DB module
    from src.data.db import Database

    db = Database()
    try:
        body = build_report(db)
    finally:
        db.close()

    if args.dry_run:
        try:
            print(body)
        except UnicodeEncodeError:
            # Windows console may not support all characters
            print(body.encode("ascii", errors="replace").decode("ascii"))
        return 0

    subject = f"MeteoEdge Daily Health -- {_utc_now().strftime('%Y-%m-%d')}"
    ok = _send_email(subject, body)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

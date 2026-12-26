"""Pre-registered forward test H4: model-free favourite-longshot rule
(issue #1545).

**Pre-registration.** Issue #1545's body is the pre-registration for this
rule, written 2026-11-27 before any evaluation data existed. The rule,
population, metric and decision thresholds below must match that issue body
exactly -- amend this module only in step with an "Amended <date> (PM)" line
on the issue itself. "Amended 2026-11-27 (PM)" corrected the issue's own
backtest table (an earlier sample-builder had checked the rule only once per
UTC hour, not at every poll) and declared a secondary rule, H4-C -- see
"Entry rules A and C" below. "Amendment 2026-12-14T19:09:07Z: H4-R and H5"
(issue #1584) registered two further, independent rules on the SAME Rule-A
trigger, priced at the real order book instead of the displayed price --
see the "H4-R / H5" section near the end of this module for their own
constants/functions, added additively (nothing above this docstring's own
A/C rules changed).

**Entry rules A and C.** Universe for both: every ``direction='high'``
bracket in ``logs/snapshots.*.jsonl[.gz]`` (same-day and next-day markets
alike -- ``scanner.py`` has only ever written ``direction='high'`` rows to
this log, so a missing field is treated as 'high' too).

- **A (registered, primary).** Entry: the FIRST poll (earliest ``ts``,
  among EVERY poll) where either side's ask is in **[80c, 97c]** (both
  inclusive) -- buy that side at that ask, one entry per market (ticker),
  ignoring every later poll.
- **C (declared 2026-11-27, secondary).** Identical to A, except only each
  market's FIRST poll within each UTC hour (keyed on ``ts[:13]``) is
  eligible to be checked at all -- the entry is taken at the first such
  TOP-OF-HOUR poll where either ask is in [80c, 97c]. C was found while
  debugging A's backtest (flickering/stale top-of-book quotes inflated A's
  apparent edge in a 2026-11-27 re-score), so it carries selection risk and
  is reported alongside A, never in place of it, with its own independent
  LIVE-PILOT-ELIGIBLE/DROP/INCONCLUSIVE verdict on post-T0 data only.
  ``select_first_qualifying_entries(..., hourly=True)`` implements C;
  ``hourly=False`` (default) is A. ``--entry-rule {every_poll,hourly,both}``
  (default ``both``) selects which rule(s) a given run reports.

**Payoff per contract (both rules):** ``win - ask/100 - fee``, where
``fee = fee_rate * p * (1 - p)``, ``p = ask/100``. ``fee_rate`` defaults to
0.01 -- Polymarket's published 1% weather taker rate (issue #1544, merged in
#1547: ``src.strategy.fee.WEATHER_FEE_RATE`` is 1% too as of that fix). This
module keeps its OWN explicit ``fee_rate`` parameter rather than importing
``src.strategy.fee.estimate_fee_cents`` directly: #1545 is a pre-registered
forward test and must score against the exact rate specified when it was
registered, not whatever the live trading engine's own fee constant happens
to be on any later day it is run -- the two constants agreeing today (both
0.01) is coincidental, not a coupling, and a future change to one must not
silently change the other. ``ROI = payoff / p``.

**Evaluation population.** Markets whose first qualifying poll (within the
loaded window) is at or after ``--since`` (default ``ISSUE_1545_T0``,
2026-11-24T00:00:00Z -- the pre-registration's own T0, and the moment the
Sep-Oct/Nov analysis stopped looking at data). Loading only starts at
``--since`` by design -- a market's whole polling window is at most a day or
two (same-day/next-day settlement), so this one flag doubles as both the
load window and the population cutoff, matching the issue's own flag list.

**Outcome resolution.** The ``market_resolutions`` table (``market`` column
= condition id, same string as a snapshot row's ``ticker``; ``resolved_yes``
column), falling back to ``logs/gamma_resolution_cache.v2.json`` via
``resolve_bracket_outcomes.load_gamma_cache`` (imported, unchanged -- same
cache file and format as #850/#860's resolver, one fewer place that needs to
independently agree on it). Analysis only: this module never writes to
``market_resolutions``, ``trades``, or any other live table.

**Clustering.** The bootstrap resamples CLUSTERS of ``(station,
settlement_date)`` -- never individual trades -- because every bracket
sharing a station-day shares the same observed outcome and is therefore not
an independent draw (same effective-sample-size reasoning
``resolve_bracket_outcomes`` documents).

**Known unknowns (see the issue).** Order-book depth isn't logged, so
whether a EUR5 stake actually fills at the top-of-book ask is unverified --
this module scores the rule as quoted, not as filled.

Usage (read-only; CLI)::

    python -m src.scripts.favourite_rule_eval
    python -m src.scripts.favourite_rule_eval --since 2026-11-24T00:00:00+00:00 \\
        --until 2026-12-15T00:00:00+00:00 --fee-rate 0.01

``section(db, today)`` is the ``(db, today)``-signature adapter
``daily_health_report.py`` imports directly (mirrors
``src.data.log_error_classes.section``) -- it ignores both arguments (opens
its own read-only connection, like every other offline report in this
package) and prints a short DESCRIPTIVE status for BOTH rules (A and C)
side by side: n toward the 2,000-market checkpoint, mean ROI, and the
clustered 95% CI. Descriptive only -- it never applies #1545's own
LIVE-PILOT-ELIGIBLE/DROP/INCONCLUSIVE decision rule (that needs a bootstrap
read by a human, same discipline as #1507/#1452/#1453).
"""
from __future__ import annotations

import argparse
import logging
import random
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Path setup -- make `src` importable from this script's location.
# ---------------------------------------------------------------------------
_HERE = Path(__file__).resolve().parent
if str(_HERE.parents[1]) not in sys.path:
    sys.path.insert(0, str(_HERE.parents[1]))

from dateutil import parser as dtparse  # noqa: E402

from src.config import SNAPSHOTS_JSONL  # noqa: E402
from src.utils.log_rotation import _read_jsonl_file, rotated_sources  # noqa: E402
from src.scripts.resolve_bracket_outcomes import (  # noqa: E402
    DEFAULT_DB_PATH,
    DEFAULT_GAMMA_CACHE_PATH,
    _connect_ro,
    load_gamma_cache,
)

log = logging.getLogger(__name__)

#: T0 from #1545's pre-registration -- start of the evaluation population.
ISSUE_1545_T0 = "2026-11-24T00:00:00+00:00"

#: Pre-registered checkpoints: an interim read at n=2,000 evaluated markets
#: (about 3 weeks), continuing to n=4,000 if INCONCLUSIVE.
ISSUE_1545_CHECKPOINT_N = 2000
ISSUE_1545_FINAL_N = 4000

#: Entry band, in integer cents -- matches the snapshot's own
#: yes_ask/no_ask unit (clamped integer cents, see src.model.envelope.Bracket).
ENTRY_LO_CENTS = 80
ENTRY_HI_CENTS = 97

#: Published Polymarket weather taker fee rate used by this pre-registration,
#: as a fraction (issue #1544; src.strategy.fee.WEATHER_FEE_RATE matches
#: today, but the two are deliberately not coupled -- see module docstring).
DEFAULT_FEE_RATE = 0.01

#: Open-ended-bracket sentinel convention (mirrors
#: src.dashboard.api._format_bracket_range): bounds outside [-49, 199] mean
#: "no lower/upper bound".
OPEN_ENDED_LOW_SENTINEL = -49.0
OPEN_ENDED_HIGH_SENTINEL = 199.0

#: Entry-rule keys accepted by --entry-rule / evaluate(entry_rule=...), and
#: the issue's own A/C labels for each (see module docstring).
ENTRY_RULE_EVERY_POLL = "every_poll"  # Rule A -- registered, primary
ENTRY_RULE_HOURLY = "hourly"          # Rule C -- declared 2026-11-27, secondary
ENTRY_RULE_BOTH = "both"
ENTRY_RULE_CHOICES = (ENTRY_RULE_EVERY_POLL, ENTRY_RULE_HOURLY, ENTRY_RULE_BOTH)
RULE_LABELS = {ENTRY_RULE_EVERY_POLL: "A", ENTRY_RULE_HOURLY: "C"}


# ---------------------------------------------------------------------------
# Loading + entry selection (pure, unit-tested)
# ---------------------------------------------------------------------------

def _parse_ts(ts: "str | None") -> "datetime | None":
    """Parse a timestamp into an aware UTC ``datetime``. None if unparseable
    -- callers must drop a row they can't date, never guess.

    Tries the stdlib ``datetime.fromisoformat`` first (a C-implemented
    exact match for every ``ts`` ``scanner.py`` has ever written, e.g.
    ``datetime.now(timezone.utc).isoformat()``'s own output) before falling
    back to ``dateutil.parser.parse`` for anything looser. A full
    multi-month backtest run streams millions of snapshot rows through this
    function -- dateutil's parse is 1-2 orders of magnitude slower per call
    than fromisoformat, and was the dominant cost in an early profiling run
    of this module against production data (issue #1545 review).
    """
    if not ts:
        return None
    s = str(ts)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = dtparse.parse(s)
        except (ValueError, OverflowError, TypeError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


#: Matches the "YYYY-MM-DD" date rotated_sources() embeds in a dated
#: filename, e.g. "snapshots.2026-11-24.jsonl.gz" -- see _file_date.
_DATE_IN_FILENAME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _file_date(path: Path):
    """Extract the rotation date from a dated snapshot filename, or None
    for the undated legacy plain file (and anything else unparseable)."""
    m = _DATE_IN_FILENAME_RE.search(path.name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%d").date()
    except ValueError:
        return None


#: The only fields select_first_qualifying_entries (and everything it feeds)
#: ever reads from a snapshot row -- see load_snapshots' projection step.
_SNAPSHOT_FIELDS_NEEDED = (
    "ticker", "station", "date", "yes_ask", "no_ask", "is_next_day",
    "bracket_low", "bracket_high", "ts",
)


def load_snapshots(
    since: str = ISSUE_1545_T0,
    until: "str | None" = None,
    base: Path = SNAPSHOTS_JSONL,
    lookback_days: int = 0,
) -> "list[dict]":
    """Stream every ``direction='high'`` snapshot row with ``ts`` in
    ``[actual_since, until)`` across the rotated ``.jsonl``/``.jsonl.gz`` archive.

    When *lookback_days* > 0, *actual_since* = *since* - *lookback_days*
    (issue #1572: load history to find entries' true first-qualifying polls,
    before filtering). A row with a missing/unparseable ``ts`` is dropped.
    ``direction`` defaults to 'high' for rows that predate issue #876 -- every
    row ``scanner.py`` has ever written to this log carries ``direction='high'``,
    there has never been a 'low' row here.

    **File-level date pruning.** This archive accumulates one dated file
    per day forever (``SNAPSHOT_RETAIN_DAYS=365`` in ``log_rotation.py``),
    so with months of history behind it, decompressing and JSON-parsing
    EVERY file on EVERY call -- then throwing most rows away in the per-row
    ``since``/``until`` filter below -- gets slower every day this module's
    daily-health-report section runs, in direct tension with that report's
    own "runs in ~seconds" design constraint. A dated file outside
    ``[actual_since.date(), until.date()]`` is skipped entirely, trusting the
    filename's own rotation date (this is how ``log_rotation.py`` always
    writes these files -- a given day's rows always live in that day's
    dated file; an adversarially mis-dated row would still be correctly
    excluded here, matching what ``log_rotation.py``'s own writers
    guarantee never happens). The legacy undated plain file (pre-rotation
    data, or a same-day symlink target) has no filename date and is always
    read.

    Self-gating like ``resolve_bracket_outcomes``: a missing ``logs/``
    directory logs an honest message and returns an empty list rather than
    raising.
    """
    since_dt = _parse_ts(since)
    if lookback_days > 0 and since_dt is not None:
        since_dt = since_dt - timedelta(days=lookback_days)
    until_dt = _parse_ts(until) if until else None
    since_date = since_dt.date() if since_dt is not None else None
    until_date = until_dt.date() if until_dt is not None else None

    out: "list[dict]" = []
    if not base.parent.exists():
        log.info("[favourite_rule_eval] %s missing -- no local logs/, skipping", base.parent)
        return out

    for path in rotated_sources(base):
        file_date = _file_date(path)
        if file_date is not None:
            if since_date is not None and file_date < since_date:
                continue
            if until_date is not None and file_date > until_date:
                continue
        for row in _read_jsonl_file(path, is_gz=(path.suffix == ".gz")):
            if (row.get("direction") or "high") != "high":
                continue
            ts = _parse_ts(row.get("ts"))
            if ts is None:
                continue
            if since_dt is not None and ts < since_dt:
                continue
            if until_dt is not None and ts >= until_dt:
                continue
            # Project down to only the fields select_first_qualifying_entries
            # ever reads, rather than retaining the full ~35-key snapshot row
            # (ensemble_*, gate_*, p_yes, emos_mode, ...). A multi-month run
            # keeps millions of rows alive at once (file-level pruning above
            # narrows WHICH files are read, not how much of each matching row
            # is kept) -- retaining full rows measured at ~10GB+ resident for
            # a Sep-Nov run against real production logs while validating
            # this PR (issue #1545 review), enough to make the host visibly
            # thrash. Projecting first cuts that by roughly the same factor
            # as the field-count reduction (~35 -> 9).
            out.append({k: row.get(k) for k in _SNAPSHOT_FIELDS_NEEDED})
    return out


def _first_poll_per_ticker_hour(snapshots: "list[dict]") -> "list[dict]":
    """Reduce *snapshots* to one row per (ticker, UTC-hour) -- the FIRST
    (earliest ``ts``) poll in that hour, keyed on ``ts[:13]``
    ('YYYY-MM-DDTHH'), the same hourly key
    ``calibration_report.pick_samples`` uses for its hourly dedup.

    Implements the "checked once per UTC hour" half of rule H4-C (issue
    #1545, "Amended 2026-11-27 (PM)"): non-top-of-hour polls are removed
    from consideration entirely, BEFORE ``select_first_qualifying_entries``
    looks for a qualifying ask -- a poll that only briefly shows a
    qualifying ask mid-hour must never be eligible under C, even if it was
    the earliest qualifying poll overall (that is exactly what A would pick,
    and the two rules diverging there is the point of C).

    A row missing ``ticker``/``ts``, or with an unparseable ``ts``, is
    dropped -- can't be keyed or ordered.
    """
    best: "dict[tuple, dict]" = {}
    best_dt: "dict[tuple, datetime]" = {}
    for row in snapshots:
        ticker = row.get("ticker")
        ts_raw = row.get("ts")
        if not ticker or not ts_raw:
            continue
        ts_dt = _parse_ts(ts_raw)
        if ts_dt is None:
            continue
        hour_key = (ticker, str(ts_raw)[:13])
        if hour_key in best_dt and ts_dt >= best_dt[hour_key]:
            continue
        best_dt[hour_key] = ts_dt
        best[hour_key] = row
    return list(best.values())


def select_first_qualifying_entries(
    snapshots: "list[dict]",
    lo_cents: int = ENTRY_LO_CENTS,
    hi_cents: int = ENTRY_HI_CENTS,
    hourly: bool = False,
) -> "list[dict]":
    """One entry per ticker: the FIRST (earliest ``ts``) poll where either
    side's ask is in ``[lo_cents, hi_cents]`` (both inclusive).

    ``hourly=False`` (default) is rule A -- the originally registered
    rule: every poll is eligible. ``hourly=True`` is rule C (issue #1545's
    2026-11-27 amendment): *snapshots* is first reduced to one poll per
    (ticker, UTC-hour) via ``_first_poll_per_ticker_hour`` -- only
    top-of-hour polls are ever eligible -- and the same first-qualifying
    selection below then runs on that reduced population.

    Returns one dict per qualifying ticker::

        {ticker, station, date, side ('YES'|'NO'), ask_cents,
         is_next_day (bool), bracket_low, bracket_high, ts}

    A ticker with no qualifying poll in *snapshots* is simply absent. Rows
    missing ``ticker``/``station``/``date`` are dropped (can't be keyed or
    clustered). Geometrically, ``yes_ask + no_ask`` sums to ~100 so both
    sides qualifying on the same poll should not happen -- handled
    defensively (not assumed) by keeping the higher of the two asks, the
    more extreme "favourite" the rule is about.
    """
    if hourly:
        snapshots = _first_poll_per_ticker_hour(snapshots)

    best: "dict[str, dict]" = {}
    best_dt: "dict[str, datetime]" = {}
    for row in snapshots:
        ticker = row.get("ticker")
        station = row.get("station")
        settlement_date = row.get("date")
        if not ticker or not station or not settlement_date:
            continue

        yes_ask = row.get("yes_ask")
        no_ask = row.get("no_ask")
        candidates = []
        if isinstance(yes_ask, (int, float)) and lo_cents <= yes_ask <= hi_cents:
            candidates.append(("YES", yes_ask))
        if isinstance(no_ask, (int, float)) and lo_cents <= no_ask <= hi_cents:
            candidates.append(("NO", no_ask))
        if not candidates:
            continue

        ts_dt = _parse_ts(row.get("ts"))
        if ts_dt is None:
            continue
        if ticker in best_dt and ts_dt >= best_dt[ticker]:
            continue  # already have an earlier (or equal) qualifying poll

        side, ask_cents = max(candidates, key=lambda c: c[1])
        best_dt[ticker] = ts_dt
        best[ticker] = {
            "ticker": ticker, "station": station, "date": settlement_date,
            "side": side, "ask_cents": ask_cents,
            "is_next_day": bool(row.get("is_next_day") or 0),
            "bracket_low": row.get("bracket_low"), "bracket_high": row.get("bracket_high"),
            "ts": row.get("ts"),
        }
    return list(best.values())


def _filter_entries_since_boundary(
    entries: "list[dict]",
    since: str,
) -> "list[dict]":
    """Filter *entries* to keep only those whose first-qualifying ``ts`` is
    at or after *since* (issue #1572).

    When entries are selected from a lookback window, this filters them so
    only markets whose first-qualifying poll happened at or after the
    evaluation boundary are kept. A market whose first qualifying poll was
    before *since* (even if it was polled again after *since*) is excluded.

    Returns a list (possibly empty) of entries that survived the filter.
    Entries with unparseable ``ts`` are dropped.
    """
    since_dt = _parse_ts(since)
    if since_dt is None:
        return entries  # can't filter, keep all
    return [
        e for e in entries
        if _parse_ts(e.get("ts")) is not None and _parse_ts(e.get("ts")) >= since_dt
    ]


# ---------------------------------------------------------------------------
# Outcome resolution
# ---------------------------------------------------------------------------

def load_outcomes(
    tickers: "set[str]",
    db_path: "Path | None" = DEFAULT_DB_PATH,
    gamma_cache_path: "Path | None" = DEFAULT_GAMMA_CACHE_PATH,
) -> "dict[str, bool]":
    """Return ``{ticker: resolved_yes}`` from ``market_resolutions``, falling
    back to the Gamma resolution cache for anything not in the DB.

    Read-only: opens *db_path* via ``resolve_bracket_outcomes._connect_ro``
    (never creates the file). A ticker resolved by neither source is simply
    absent -- not yet settled, not a guess.
    """
    out: "dict[str, bool]" = {}
    if tickers and db_path is not None:
        con = _connect_ro(Path(db_path))
        if con is not None:
            try:
                placeholders = ",".join("?" * len(tickers))
                cur = con.execute(
                    f"SELECT market, resolved_yes FROM market_resolutions "
                    f"WHERE market IN ({placeholders})",
                    tuple(tickers),
                )
                for market, resolved_yes in cur.fetchall():
                    out[market] = bool(resolved_yes)
            except sqlite3.OperationalError as exc:
                log.warning("[favourite_rule_eval] market_resolutions read failed: %s", exc)
            finally:
                con.close()

    missing = tickers - out.keys()
    if missing:
        cache = load_gamma_cache(gamma_cache_path)
        for t in missing:
            if t in cache:
                out[t] = cache[t]
    return out


# ---------------------------------------------------------------------------
# Payoff / fee / splits (pure, unit-tested)
# ---------------------------------------------------------------------------

def fee_fraction(p: float, fee_rate: float = DEFAULT_FEE_RATE) -> float:
    """``fee = fee_rate * p * (1 - p)``, as a fraction of $1 notional. See
    module docstring for why this is not ``src.strategy.fee.estimate_fee_cents``."""
    return fee_rate * p * (1.0 - p)


def is_open_ended(bracket_low, bracket_high) -> "bool | None":
    """True iff either bound is the open-ended sentinel (see
    ``OPEN_ENDED_LOW_SENTINEL``/``OPEN_ENDED_HIGH_SENTINEL``). None if a
    bound is missing/non-numeric -- callers must treat that as "unknown",
    not "interior"."""
    if bracket_low is None or bracket_high is None:
        return None
    try:
        lo, hi = float(bracket_low), float(bracket_high)
    except (TypeError, ValueError):
        return None
    return lo <= OPEN_ENDED_LOW_SENTINEL or hi >= OPEN_ENDED_HIGH_SENTINEL


def ask_band(ask_cents: int) -> str:
    """80-84 / 85-89 / 90-97 split -- issue #1545's own band breakdown."""
    if ask_cents <= 84:
        return "80-84"
    if ask_cents <= 89:
        return "85-89"
    return "90-97"


def build_trade_rows(
    entries: "list[dict]",
    outcomes: "dict[str, bool]",
    fee_rate: float = DEFAULT_FEE_RATE,
) -> "list[dict]":
    """Attach payoff/ROI/cluster key to every entry with a KNOWN outcome.

    An entry whose ticker is not yet in *outcomes* is dropped -- not yet
    settled, not scored as a loss or a win.
    """
    rows = []
    for e in entries:
        resolved_yes = outcomes.get(e["ticker"])
        if resolved_yes is None:
            continue
        won = resolved_yes if e["side"] == "YES" else (not resolved_yes)
        p = e["ask_cents"] / 100.0
        fee = fee_fraction(p, fee_rate)
        payoff = (1.0 if won else 0.0) - p - fee
        roi = payoff / p if p else None
        rows.append({
            **e,
            "resolved_yes": resolved_yes,
            "won": won,
            "fee": fee,
            "payoff": payoff,
            "roi": roi,
            "ask_band": ask_band(e["ask_cents"]),
            "open_ended": is_open_ended(e.get("bracket_low"), e.get("bracket_high")),
            "cluster_key": (e["station"], e["date"]),
        })
    return rows


def clustered_bootstrap(
    rows: "list[dict]", n_resamples: int = 10_000, seed: int = 1545,
    row_weights: "callable[[dict], float] | None" = None,
) -> dict:
    """Mean ROI + a clustered-bootstrap 95% CI and 5th percentile.

    Resamples CLUSTERS of ``cluster_key`` (station, settlement_date) with
    replacement -- not individual trades -- since brackets sharing a
    station-day are not independent draws. Returns
    ``{"n", "mean_roi", "ci_lo", "ci_hi", "p5"}``; all stats None when
    *rows* is empty.

    When *row_weights* is provided (default None), computes weighted mean
    and bootstrap statistics using Σ(w·roi) / Σw instead of unweighted mean.
    *row_weights* should be a callable that takes a row dict and returns its
    weight (float). With uniform weights (all 1.0), results are identical to
    the unweighted case (same seed). The AC requires: "With weights, the
    point estimate and every resample's statistic are Σw·roi / Σw over the
    rows in that sample" (issue #1545 amendment H6-W).
    """
    # Collect valid rows and their weights
    valid_rows: "list[dict]" = []
    weights_list: "list[float]" = []
    for r in rows:
        if r["roi"] is not None:
            valid_rows.append(r)
            weights_list.append(row_weights(r) if row_weights else 1.0)

    n = len(valid_rows)
    if n == 0:
        return {"n": 0, "mean_roi": None, "ci_lo": None, "ci_hi": None, "p5": None}

    # Compute point estimate: weighted or unweighted mean
    if row_weights:
        mean_roi = sum(w * r["roi"] for w, r in zip(weights_list, valid_rows)) / sum(weights_list)
    else:
        mean_roi = sum(r["roi"] for r in valid_rows) / n

    # Build clusters: map cluster_key to list of (roi, weight) tuples
    clusters: "dict[tuple, list[tuple[float, float]]]" = defaultdict(list)
    for w, r in zip(weights_list, valid_rows):
        clusters[r["cluster_key"]].append((r["roi"], w))

    cluster_list = list(clusters.values())
    n_clusters = len(cluster_list)
    if n_clusters == 0:
        return {"n": n, "mean_roi": mean_roi, "ci_lo": None, "ci_hi": None, "p5": None}

    # Bootstrap resamples
    rng = random.Random(seed)
    means = []
    for _ in range(n_resamples):
        # Resample clusters with replacement
        sample_data: "list[tuple[float, float]]" = []
        for _ in range(n_clusters):
            sample_data.extend(cluster_list[rng.randrange(n_clusters)])

        # Compute weighted or unweighted mean for this resample
        if row_weights:
            total_w_roi = sum(w * roi for roi, w in sample_data)
            total_w = sum(w for _, w in sample_data)
            means.append(total_w_roi / total_w if total_w > 0 else 0.0)
        else:
            means.append(sum(roi for roi, _ in sample_data) / len(sample_data) if sample_data else 0.0)

    means.sort()
    ci_lo = means[int(0.025 * n_resamples)]
    ci_hi = means[min(int(0.975 * n_resamples), n_resamples - 1)]
    p5 = means[int(0.05 * n_resamples)]
    return {"n": n, "mean_roi": mean_roi, "ci_lo": ci_lo, "ci_hi": ci_hi, "p5": p5}


def build_splits(rows: "list[dict]") -> "dict[str, dict]":
    """Per-split n/win_rate/mean_roi: side, ask band, same-day vs next-day,
    open-ended vs interior (issue #1545's own split list)."""

    def _summary(subset: "list[dict]") -> dict:
        n = len(subset)
        if not n:
            return {"n": 0, "win_rate": None, "mean_roi": None}
        wins = sum(1 for r in subset if r["won"])
        rois = [r["roi"] for r in subset if r["roi"] is not None]
        return {
            "n": n,
            "win_rate": wins / n,
            "mean_roi": (sum(rois) / len(rois)) if rois else None,
        }

    out: "dict[str, dict]" = {}
    for side in ("YES", "NO"):
        out[f"side={side}"] = _summary([r for r in rows if r["side"] == side])
    for band in ("80-84", "85-89", "90-97"):
        out[f"band={band}"] = _summary([r for r in rows if r["ask_band"] == band])
    out["same_day"] = _summary([r for r in rows if not r["is_next_day"]])
    out["next_day"] = _summary([r for r in rows if r["is_next_day"]])
    out["open_ended"] = _summary([r for r in rows if r["open_ended"] is True])
    out["interior"] = _summary([r for r in rows if r["open_ended"] is False])
    return out


# ---------------------------------------------------------------------------
# End-to-end evaluation
# ---------------------------------------------------------------------------

def _evaluate_one_rule(
    entries: "list[dict]", outcomes: "dict[str, bool]", fee_rate: float, n_resamples: int,
) -> dict:
    """Shared tail of the pipeline for a single entry rule (A or C): build
    trade rows, bootstrap, splits, markets/day and EUR/day."""
    rows = build_trade_rows(entries, outcomes, fee_rate=fee_rate)
    boot = clustered_bootstrap(rows, n_resamples=n_resamples)
    splits = build_splits(rows)

    n_days = len({r["date"] for r in rows})
    markets_per_day = (boot["n"] / n_days) if n_days else None
    eur_per_day = (
        boot["mean_roi"] * 5.0 * markets_per_day
        if boot["mean_roi"] is not None and markets_per_day is not None
        else None
    )
    return {
        "n_entries": len(entries), "n_resolved": boot["n"], "n_days": n_days,
        "markets_per_day": markets_per_day, "eur_per_day_at_5": eur_per_day,
        "mean_roi": boot["mean_roi"], "ci_lo": boot["ci_lo"], "ci_hi": boot["ci_hi"],
        "p5": boot["p5"], "splits": splits,
    }


def evaluate(
    since: str = ISSUE_1545_T0,
    until: "str | None" = None,
    fee_rate: float = DEFAULT_FEE_RATE,
    db_path: "Path | None" = DEFAULT_DB_PATH,
    snapshot_base: Path = SNAPSHOTS_JSONL,
    gamma_cache_path: "Path | None" = DEFAULT_GAMMA_CACHE_PATH,
    n_resamples: int = 10_000,
    entry_rule: str = ENTRY_RULE_BOTH,
) -> dict:
    """Load -> select entries (for rule A, C, or both) -> resolve outcomes
    -> clustered bootstrap, per rule.

    *entry_rule* is one of ``ENTRY_RULE_CHOICES`` (``"every_poll"`` = A,
    ``"hourly"`` = C, ``"both"`` = default). Snapshots are loaded once and
    outcomes are resolved once for the UNION of both rules' tickers, even
    when *entry_rule* is ``"both"`` -- each rule only ever differs in which
    polls are eligible to be checked, not in how outcomes are resolved.

    Returns ``{"since", "until", "fee_rate", "entry_rule", "checkpoint_n",
    "rules"}``, where ``rules`` maps each requested rule key
    (``"every_poll"``/``"hourly"``) to a dict with ``label`` ('A'/'C'),
    ``n_entries`` (qualifying markets found, including ones still awaiting
    settlement), ``n_resolved``/``mean_roi``/``ci_lo``/``ci_hi``/``p5``
    (the bootstrap, see ``clustered_bootstrap``), ``n_days``,
    ``markets_per_day``, ``eur_per_day_at_5`` (at a EUR5 stake), and
    ``splits``.
    """
    if entry_rule not in ENTRY_RULE_CHOICES:
        raise ValueError(f"entry_rule must be one of {ENTRY_RULE_CHOICES}, got {entry_rule!r}")
    rule_keys = (
        (ENTRY_RULE_EVERY_POLL, ENTRY_RULE_HOURLY) if entry_rule == ENTRY_RULE_BOTH
        else (entry_rule,)
    )

    snapshots = load_snapshots(since=since, until=until, base=snapshot_base, lookback_days=7)

    entries_by_rule: "dict[str, list[dict]]" = {}
    all_tickers: "set[str]" = set()
    for rk in rule_keys:
        entries = select_first_qualifying_entries(snapshots, hourly=(rk == ENTRY_RULE_HOURLY))
        entries = _filter_entries_since_boundary(entries, since)
        entries_by_rule[rk] = entries
        all_tickers |= {e["ticker"] for e in entries}

    outcomes = load_outcomes(all_tickers, db_path=db_path, gamma_cache_path=gamma_cache_path)

    rules: "dict[str, dict]" = {}
    for rk in rule_keys:
        rule_result = _evaluate_one_rule(entries_by_rule[rk], outcomes, fee_rate, n_resamples)
        rules[rk] = {"label": RULE_LABELS[rk], **rule_result}

    return {
        "since": since, "until": until, "fee_rate": fee_rate, "entry_rule": entry_rule,
        "checkpoint_n": ISSUE_1545_CHECKPOINT_N, "rules": rules,
    }


def _fmt_pct(x: "float | None") -> str:
    return f"{x * 100:+.2f}%" if x is not None else "n/a"


def _format_rule_report(label: str, r: dict, checkpoint_n: int) -> "list[str]":
    """Render one rule's block of ``evaluate()``'s result (shared by
    ``format_report`` and ``section``)."""
    lines = [
        f"[Rule {label}] n entries (qualifying, incl. unresolved): {r['n_entries']}",
        f"[Rule {label}] n resolved (scored): {r['n_resolved']} (checkpoint {checkpoint_n})",
    ]
    if r["mean_roi"] is None:
        lines.append(f"[Rule {label}]   no resolved trades yet")
        return lines
    lines.append(
        f"[Rule {label}] mean ROI: {_fmt_pct(r['mean_roi'])}  "
        f"95% CI [{_fmt_pct(r['ci_lo'])}, {_fmt_pct(r['ci_hi'])}]  "
        f"p5 {_fmt_pct(r['p5'])}"
    )
    if r["markets_per_day"] is not None:
        lines.append(
            f"[Rule {label}] markets/day: {r['markets_per_day']:.1f}  "
            f"EUR/day @ EUR5 stake: {r['eur_per_day_at_5']:+.2f}"
        )
    lines.append(f"[Rule {label}] Splits:")
    for name, s in r["splits"].items():
        if not s["n"]:
            continue
        wr = f"{s['win_rate'] * 100:.1f}%" if s["win_rate"] is not None else "n/a"
        roi = _fmt_pct(s["mean_roi"])
        lines.append(f"  {name}: n={s['n']} win%={wr} meanROI={roi}")
    return lines


def format_report(result: dict) -> str:
    """Render ``evaluate()``'s result as the CLI's plain-text report --
    rules A and/or C (per ``result['entry_rule']``), side by side."""
    header = f"H4 favourite-longshot rule -- since {result['since']}"
    if result.get("until"):
        header += f" until {result['until']}"
    lines = [header, "-" * 60]
    for r in result["rules"].values():
        lines.extend(_format_rule_report(r["label"], r, result["checkpoint_n"]))
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# daily_health_report.py adapter
# ---------------------------------------------------------------------------

def section(db, today) -> "tuple[list[str], dict]":
    """Report-section adapter (``(db, today)`` builder signature) --
    ``daily_health_report.py`` imports and calls this directly (mirrors
    ``src.data.log_error_classes.section``). Ignores both arguments: opens
    its own read-only DB connection, like every other offline report in this
    package.

    Descriptive only -- never applies #1545's own decision rule, for either
    rule. A smaller ``n_resamples`` than the CLI default keeps this cheap
    enough for a report meant to run in seconds even once the population has
    grown toward the 2,000/4,000-market checkpoints.
    """
    t0_date = ISSUE_1545_T0.split("T")[0]
    lines = [f"H4 Favourite Rule Forward Test (since {t0_date})", "-" * 50]
    try:
        result = evaluate(n_resamples=2000, entry_rule=ENTRY_RULE_BOTH)
        for r in result["rules"].values():
            label = r["label"]
            marker = (" [CHECKPOINT REACHED]"
                      if r["n_resolved"] >= ISSUE_1545_CHECKPOINT_N else "")
            lines.append(
                f"  [Rule {label}] n={r['n_resolved']}/{ISSUE_1545_CHECKPOINT_N} "
                f"toward the checkpoint ({r['n_entries']} entries found, some "
                f"may still be awaiting settlement){marker}"
            )
            if r["mean_roi"] is None:
                lines.append(f"  [Rule {label}] No resolved entries yet.")
            else:
                lines.append(
                    f"  [Rule {label}] mean ROI {_fmt_pct(r['mean_roi'])}, "
                    f"95% CI [{_fmt_pct(r['ci_lo'])}, {_fmt_pct(r['ci_hi'])}], "
                    f"p5 {_fmt_pct(r['p5'])}"
                )
    except Exception:
        log.exception("[favourite_rule_eval] section build failed")
        lines.append("  (unavailable -- query error)")
    lines.append("")
    return lines, {}


# ---------------------------------------------------------------------------
# H4-R / H5 -- issue #1584, #1545's "Amendment 2026-12-14T19:09:07Z: H4-R and
# H5" (registered before any outcome under either rule was examined).
#
# Both rules below score the SAME trigger -- Rule A's first-qualifying poll
# (``select_first_qualifying_entries``, reused unchanged) -- but price it
# differently: H4-R as a taker paying the real best ask (replacing #1545's
# own displayed-price scoring of H4 for markets at/after T0_R), H5 as a
# maker resting a bid at the displayed price. Additive only: nothing above
# this line changes, and this section never touches ``evaluate()``'s own
# population, checkpoints or outputs -- those remain H4/#1545's original
# since-2026-11-24 forward test.
#
# This module keeps its own loader (``load_h4r_h5_snapshots``) rather than
# reusing ``load_snapshots`` (drops every book field) or
# ``daily_health_report._load_h4_book_snapshots`` (a trailing-7-day reader --
# too short a window once this population needs its full multi-week history
# to reach the 1,000/2,000-market checkpoints). Its level-price parsing
# mirrors ``daily_health_report._level_price``/``_best_ask_price`` (same
# production shape: an ascending ``[{"price": float, "size": float}, ...]``
# list) rather than importing them -- ``daily_health_report.py`` already
# imports this module, so the reverse import would be circular.
# ---------------------------------------------------------------------------

#: T0 for the H4-R/H5 amendment -- the instant it was registered, before any
#: outcome under either rule was examined. Both rules' evaluation population
#: is "first-qualifying poll >= T0_R", exactly like H4/#1545's own T0 design
#: (see ``load_snapshots``'s docstring: loading only from ``since`` IS the
#: population cutoff, since a market's whole polling window is at most a
#: day or two).
T0_R = "2026-12-14T19:09:07+00:00"

#: Pre-registered checkpoints (#1545 amendment): a descriptive-only first
#: read at 400, a formal ELIGIBLE/DROP/CONTINUE checkpoint at 1,000, and a
#: final ELIGIBLE/DROP (no further continuing) at 2,000 -- "n" at every
#: stage is resolved TRADED (H4-R) / FILLED (H5) markets, never raw entries.
H4R_H5_FIRST_READ_N = 400
H4R_H5_CHECKPOINT_N = 1000
H4R_H5_FINAL_N = 2000

#: H6-W stake weights by displayed price at trigger poll (integer cents).
#: Issue #1545 amendment 2026-12-16T08:13:23Z: "Fixed weights, set by the
#: displayed price at the trigger poll (integer cents; for H5 this equals the
#: bid B)". Bands: 80–84c → 0.5, 85–89c → 1.0, 90–94c → 1.5, 95–97c → 2.0.
#: "No re-tuning of the weights or bands. Any other weighting is a new
#: registration."
H6W_STAKE_WEIGHTS = ((80, 84, 0.5), (85, 89, 1.0), (90, 94, 1.5), (95, 97, 2.0))

#: T0 for the H4-RE amendment (issue #1597, amendment 2026-12-26T09:22:39Z):
#: H4-RE is H4-R restricted to triggers >= T0_RE with minutes_to_settlement >= 960.
#: See issue #1545's H4-RE amendment for the full specification.
T0_RE = "2026-12-26T09:22:39+00:00"

#: H4-RE early-entry minimum minutes to settlement (issue #1597, amendment 2026-12-26).
#: Triggers are traded only if minutes_to_settlement >= 960 at the trigger poll.
#: See issue #1545's H4-RE amendment ("No re-tuning of the 960-minute threshold").
H4RE_MIN_MINUTES_TO_SETTLEMENT = 960

#: Fields ``load_h4r_h5_snapshots`` keeps per row (issue #1584's own list):
#: ts/ticker/station/settlement-date, the displayed yes_ask/no_ask, each
#: side's book status, and minutes_to_settlement (H5's resting-fill expiry
#: rule needs it). Each side's ``*_ask_levels`` list is collapsed to a
#: single best-ask-price float at load time (``yes_best_ask``/
#: ``no_best_ask``, dollars) rather than retained whole -- keeps this well
#: inside the systemd unit's ``MemoryMax=3G`` as the population accumulates
#: toward the 2,000-market final checkpoint.
_H4R_H5_FIELDS_NEEDED = (
    "ticker", "station", "date", "ts", "yes_ask", "no_ask",
    "yes_book_status", "no_book_status", "minutes_to_settlement",
)


def h6w_weight(row_or_ask_cents: "int | dict") -> float:
    """Return the H6-W stake weight for the given ask price in integer cents.

    Accepts either an integer ask_cents value or a row dict (extracts
    'ask_cents' key). Raises ValueError if ask_cents is outside [80, 97].
    Issue #1545 amendment 2026-12-16T08:13:23Z specifies these bands:
    - 80–84c → 0.5
    - 85–89c → 1.0
    - 90–94c → 1.5
    - 95–97c → 2.0
    """
    if isinstance(row_or_ask_cents, dict):
        ask_cents = row_or_ask_cents.get("ask_cents")
    else:
        ask_cents = row_or_ask_cents
    for lo, hi, weight in H6W_STAKE_WEIGHTS:
        if lo <= ask_cents <= hi:
            return weight
    raise ValueError(f"ask_cents {ask_cents} outside H6-W band [80, 97]")


def _h4r_h5_best_ask_price(levels: "list | None") -> "float | None":
    """Best (lowest) ask price in dollars from an ascending ``*_ask_levels``
    list (issue #1579's own convention -- the first element is the best).
    Mirrors ``daily_health_report._level_price``/``_best_ask_price``'s
    defensive shape handling (a ``{"price": ..., "size": ...}`` dict, or a
    bare ``[price, size]`` sequence) without importing it (see module note
    above). ``None`` when *levels* is empty/missing or the price is
    unparseable -- never a fabricated price.
    """
    if not levels:
        return None
    first = levels[0]
    if isinstance(first, dict):
        price = first.get("price")
    elif isinstance(first, (list, tuple)) and first:
        price = first[0]
    else:
        return None
    try:
        return float(price)
    except (TypeError, ValueError):
        return None


def load_h4r_h5_snapshots(
    since: str = T0_R, until: "str | None" = None, base: Path = SNAPSHOTS_JSONL,
    lookback_days: int = 0,
) -> "list[dict]":
    """Stream ``direction='high'`` snapshot rows with ``ts`` in
    ``[actual_since, until)``, projected to ``_H4R_H5_FIELDS_NEEDED`` plus
    each side's best real ask price (dollars).

    When *lookback_days* > 0, ``actual_since`` = *since* - *lookback_days*
    -- the same #1572 fix ``load_snapshots`` already applies: a market's
    TRUE first-qualifying poll can sit just before *since*, so callers must
    load a lookback window and find each ticker's real first-qualifying
    poll over the FULL loaded stream, then separately filter entries to
    keep only those whose first-qualifying ``ts`` is at/after *since*
    (``_filter_entries_since_boundary``) -- never truncate the LOAD window
    to *since* itself, which would silently mistake a later poll for "first".

    Same file-level date-pruned read as ``load_snapshots`` (see that
    function's docstring for why decompressing/parsing every rotated file on
    every call would fight this report's "runs in ~seconds" constraint) --
    duplicated rather than shared because the two loaders keep different
    fields and must each stay a simple, auditable projection of the raw
    snapshot row.
    """
    since_dt = _parse_ts(since)
    if lookback_days > 0 and since_dt is not None:
        since_dt = since_dt - timedelta(days=lookback_days)
    until_dt = _parse_ts(until) if until else None
    since_date = since_dt.date() if since_dt is not None else None
    until_date = until_dt.date() if until_dt is not None else None

    out: "list[dict]" = []
    if not base.parent.exists():
        log.info("[favourite_rule_eval] %s missing -- no local logs/, skipping", base.parent)
        return out

    for path in rotated_sources(base):
        file_date = _file_date(path)
        if file_date is not None:
            if since_date is not None and file_date < since_date:
                continue
            if until_date is not None and file_date > until_date:
                continue
        for row in _read_jsonl_file(path, is_gz=(path.suffix == ".gz")):
            if (row.get("direction") or "high") != "high":
                continue
            ts = _parse_ts(row.get("ts"))
            if ts is None:
                continue
            if since_dt is not None and ts < since_dt:
                continue
            if until_dt is not None and ts >= until_dt:
                continue
            projected = {k: row.get(k) for k in _H4R_H5_FIELDS_NEEDED}
            projected["yes_best_ask"] = _h4r_h5_best_ask_price(row.get("yes_ask_levels"))
            projected["no_best_ask"] = _h4r_h5_best_ask_price(row.get("no_ask_levels"))
            out.append(projected)
    return out


def _h4r_h5_fillable_ask_cents(row: "dict | None", side: str) -> "float | None":
    """Best ask in CENTS for *side* ('yes'/'no') on *row* -- ``None`` unless
    that side's book status is exactly ``'ok'`` AND it has a usable best-ask
    price. Callers must treat ``None`` as "can't price this", never a
    fabricated fill or a silently-assumed displayed price.
    """
    if row is None or row.get(f"{side}_book_status") != "ok":
        return None
    price = row.get(f"{side}_best_ask")
    return price * 100.0 if price is not None else None


def score_h4r_entries(
    entries: "list[dict]",
    row_by_key: "dict[tuple, dict]",
    outcomes: "dict[str, bool]",
    fee_rate: float = DEFAULT_FEE_RATE,
) -> "tuple[list[dict], int]":
    """H4-R: price each Rule-A trigger *entry* as a TAKER at the real best
    ask (issue #1545's "Amendment 2026-12-14T19:09:07Z").

    An entry is excluded -- and counted in the returned not-fillable count
    -- when its trigger row's book status isn't ``'ok'`` on the chosen side,
    or its real best ask is above ``ENTRY_HI_CENTS`` (97c, the rule's own
    band ceiling): both cases mean "not fillable", not "a loss". An entry
    with no yet-known outcome is dropped silently (not yet settled), same
    discipline as ``build_trade_rows``.

    Returns ``(rows, n_not_fillable)``. Each row carries ``roi``/
    ``cluster_key`` (station, settlement_date) for ``clustered_bootstrap``,
    plus ``ts`` (the entry's own first-qualifying poll time, for the
    verdict's "first N by first-qualifying time" ordering) and
    ``displayed_ask_cents`` (for the 90-97c secondary-band split).
    """
    rows: "list[dict]" = []
    n_not_fillable = 0
    for e in entries:
        row = row_by_key.get((e["ticker"], e["ts"]))
        side = e["side"].lower()
        best_cents = _h4r_h5_fillable_ask_cents(row, side)
        if best_cents is None or best_cents > ENTRY_HI_CENTS:
            n_not_fillable += 1
            continue
        resolved_yes = outcomes.get(e["ticker"])
        if resolved_yes is None:
            continue  # not yet settled
        won = resolved_yes if e["side"] == "YES" else (not resolved_yes)
        p = best_cents / 100.0
        fee = fee_fraction(p, fee_rate)
        payoff = (1.0 if won else 0.0) - p - fee
        roi = payoff / p if p else None
        if roi is None:
            continue
        rows.append({
            "ticker": e["ticker"], "ts": e["ts"], "won": won, "roi": roi,
            "ask_cents": e["ask_cents"],  # displayed price at trigger, for H6-W weighting
            "displayed_ask_cents": e["ask_cents"], "real_ask_cents": best_cents,
            "cluster_key": (e["station"], e["date"]),
        })
    return rows, n_not_fillable


def _h5_fill_for_entry(entry: dict, ticker_rows: "list[dict]") -> dict:
    """Simulate H5's maker fill for one trigger *entry* over *ticker_rows*
    (every loaded row for that ticker, sorted ascending by ``ts``).

    - **Immediate**: the trigger row's own best ask <= B (the displayed
      cents at trigger) -- filled at that best ask.
    - **Resting**: otherwise, the first LATER row (same ticker, same side)
      whose best ask is STRICTLY below B -- filled at B itself. An equal
      ask does not fill (price priority is a conservative stand-in for
      unknown queue position -- see the amendment).
    - **Expiry**: unfilled if no such row exists before
      ``minutes_to_settlement <= 0`` or the ticker's last loaded row.

    A row whose book status isn't ``'ok'`` has no usable best ask (see
    ``_h4r_h5_fillable_ask_cents``) and is simply skipped -- it neither
    triggers an immediate fill nor a resting match, the scan just
    continues to the next row.

    Returns ``{"filled", "fill_cents", "immediate", "trigger_ok"}`` --
    ``trigger_ok`` records whether the TRIGGER row itself had a known
    ('ok') book status, for the fill-rate diagnostic's own denominator.
    """
    side = entry["side"].lower()
    B = entry["ask_cents"]
    trigger_ts = entry["ts"]

    trigger_row = None
    later_rows: "list[dict]" = []
    for row in ticker_rows:
        if trigger_row is None and row.get("ts") == trigger_ts:
            trigger_row = row
            continue
        if trigger_row is not None:
            later_rows.append(row)

    if trigger_row is None:
        return {"filled": False, "fill_cents": None, "immediate": False, "trigger_ok": False}

    trigger_ok = trigger_row.get(f"{side}_book_status") == "ok"
    best0 = _h4r_h5_fillable_ask_cents(trigger_row, side)
    if best0 is not None and best0 <= B:
        return {"filled": True, "fill_cents": best0, "immediate": True, "trigger_ok": trigger_ok}

    for row in later_rows:
        mins_left = row.get("minutes_to_settlement")
        if mins_left is not None and mins_left <= 0:
            break
        best = _h4r_h5_fillable_ask_cents(row, side)
        if best is not None and best < B:
            return {"filled": True, "fill_cents": float(B), "immediate": False,
                     "trigger_ok": trigger_ok}

    return {"filled": False, "fill_cents": None, "immediate": False, "trigger_ok": trigger_ok}


def score_h5_entries(
    entries: "list[dict]",
    rows_by_ticker: "dict[str, list[dict]]",
    outcomes: "dict[str, bool]",
) -> "tuple[list[dict], dict]":
    """H5: simulate the maker fill for every Rule-A trigger *entry*, then
    score the FILLED ones (payoff with no fee, per the amendment) plus the
    always-reported diagnostics: fill rate, win rate of filled vs unfilled
    (adverse selection), and the ROI of the filled entries priced at the
    displayed price instead of their actual fill price.

    Returns ``(rows, diagnostics)``. *rows* carries ``roi``/``cluster_key``/
    ``ts`` for ``clustered_bootstrap`` and the verdict's time ordering, built
    only from filled entries with a now-known outcome.
    """
    rows: "list[dict]" = []
    n_trigger_ok = n_filled_trigger_ok = 0
    n_filled_known = n_unfilled_known = 0
    wins_filled = wins_unfilled = 0
    displayed_rois: "list[float]" = []

    for e in entries:
        fill = _h5_fill_for_entry(e, rows_by_ticker.get(e["ticker"], []))
        if fill["trigger_ok"]:
            n_trigger_ok += 1
            if fill["filled"]:
                n_filled_trigger_ok += 1

        resolved_yes = outcomes.get(e["ticker"])
        if resolved_yes is None:
            continue  # not yet settled
        won = resolved_yes if e["side"] == "YES" else (not resolved_yes)

        if not fill["filled"]:
            n_unfilled_known += 1
            if won:
                wins_unfilled += 1
            continue

        n_filled_known += 1
        if won:
            wins_filled += 1

        p = fill["fill_cents"] / 100.0
        if p:
            roi = ((1.0 if won else 0.0) - p) / p
            rows.append({
                "ticker": e["ticker"], "ts": e["ts"], "won": won, "roi": roi,
                "ask_cents": e["ask_cents"],  # displayed price at trigger, for H6-W weighting
                "cluster_key": (e["station"], e["date"]),
            })

        p_displayed = e["ask_cents"] / 100.0
        if p_displayed:
            displayed_rois.append(((1.0 if won else 0.0) - p_displayed) / p_displayed)

    diagnostics = {
        "fill_rate": (n_filled_trigger_ok / n_trigger_ok) if n_trigger_ok else None,
        "n_trigger_ok": n_trigger_ok,
        "win_rate_filled": (wins_filled / n_filled_known) if n_filled_known else None,
        "n_filled_known": n_filled_known,
        "win_rate_unfilled": (wins_unfilled / n_unfilled_known) if n_unfilled_known else None,
        "n_unfilled_known": n_unfilled_known,
        "roi_at_displayed": (
            sum(displayed_rois) / len(displayed_rois) if displayed_rois else None
        ),
    }
    return rows, diagnostics


def h4r_h5_verdict(
    rows: "list[dict]", n_resamples: int = 10_000, seed: int = 1545,
) -> dict:
    """The amendment's own decision ladder, for either H4-R or H5's already
    FILLED/TRADED+resolved *rows* (each needs ``ts``, ``roi``,
    ``cluster_key``):

    - below 400 resolved: ``"collecting"`` (no stats).
    - 400-999: ``"first read (descriptive)"`` -- stats over every resolved
      row so far, no decision.
    - >= 1,000: score EXACTLY the first 1,000 resolved rows, ordered by
      first-qualifying ``ts`` (never the most recent 1,000, and never all of
      them) -- ``"ELIGIBLE"`` (mean > 0 and p5 > 0), ``"DROP"`` (mean <= 0),
      else ``"CONTINUE"``.
    - >= 2,000: score EXACTLY the first 2,000 the same way -- ``"ELIGIBLE"``
      or ``"DROP"`` (an inconclusive 2,000-read collapses to DROP, per the
      amendment's own stopping rule; there is no checkpoint past 2,000).

    Reuses ``clustered_bootstrap`` unchanged -- *n_resamples*/*seed* pass
    straight through (the CLI/evaluator default is 10,000 at seed 1545;
    ``daily_health_report.py`` must use a smaller *n_resamples* for display
    only, and label it as such, never silently swap the decision-grade
    bootstrap for a cheaper one).
    """
    n = len(rows)
    if n < H4R_H5_FIRST_READ_N:
        return {"n": n, "status": "collecting", "n_scored": 0, "boot": None}

    rows_sorted = sorted(
        rows, key=lambda r: _parse_ts(r["ts"]) or datetime.min.replace(tzinfo=timezone.utc)
    )

    if n < H4R_H5_CHECKPOINT_N:
        boot = clustered_bootstrap(rows_sorted, n_resamples=n_resamples, seed=seed)
        return {"n": n, "status": "first read (descriptive)", "n_scored": n, "boot": boot}

    if n < H4R_H5_FINAL_N:
        scored = rows_sorted[:H4R_H5_CHECKPOINT_N]
        boot = clustered_bootstrap(scored, n_resamples=n_resamples, seed=seed)
        if boot["mean_roi"] is None:
            status = "CONTINUE"
        elif boot["mean_roi"] > 0 and boot["p5"] is not None and boot["p5"] > 0:
            status = "ELIGIBLE"
        elif boot["mean_roi"] <= 0:
            status = "DROP"
        else:
            status = "CONTINUE"
        return {"n": n, "status": status, "n_scored": len(scored), "boot": boot}

    scored = rows_sorted[:H4R_H5_FINAL_N]
    boot = clustered_bootstrap(scored, n_resamples=n_resamples, seed=seed)
    if (boot["mean_roi"] is not None and boot["mean_roi"] > 0
            and boot["p5"] is not None and boot["p5"] > 0):
        status = "ELIGIBLE"
    else:
        status = "DROP"
    return {"n": n, "status": status, "n_scored": len(scored), "boot": boot}


def worst_station_day_loss_per_stake(
    rows: "list[dict]",
    row_weight_fn: "callable[[dict], float] | None" = None,
) -> "float | None":
    """Compute worst single station-day loss per $1 of average stake (H6-W
    diagnostic, issue #1545 amendment H6-W). Groups rows by cluster_key
    (station, settlement_date), sums weighted loss in each group, and
    normalizes by the mean weight across all scored rows. Returns the most
    negative value.

    Per #1545 H6-W amendment: "worst single station-day loss per $1 of average
    stake" = for each cluster, Σ(wᵢ·roiᵢ) / w̄, where w̄ = mean(w) over all
    scored rows (PM review: average stake = mean weight across all rows).
    When *row_weight_fn* is None (unweighted), all w=1.0, so w̄=1 and
    the result is just Σ(roi) per cluster.
    """
    if not rows:
        return None

    # Collect valid rows and their weights
    valid_rows: "list[tuple[dict, float]]" = []
    for r in rows:
        if r["roi"] is not None:
            w = row_weight_fn(r) if row_weight_fn else 1.0
            valid_rows.append((r, w))

    if not valid_rows:
        return None

    # Compute mean weight across all scored rows
    mean_weight = sum(w for _, w in valid_rows) / len(valid_rows)

    # Group by cluster and sum weighted losses
    clusters_loss: "dict[tuple, float]" = defaultdict(float)
    for r, w in valid_rows:
        cluster_key = r["cluster_key"]
        clusters_loss[cluster_key] += w * r["roi"]

    # Find worst (most negative) loss per $1 of average stake
    worst = None
    for total_loss in clusters_loss.values():
        loss_per_stake = total_loss / mean_weight if mean_weight > 0 else 0.0
        if worst is None or loss_per_stake < worst:
            worst = loss_per_stake
    return worst


def h6w_verdict(
    rows: "list[dict]",
    parent_status: str,
    n_resamples: int = 10_000,
    seed: int = 1545,
) -> dict:
    """H6-W verdict: a stake-weighted twin of h4r_h5_verdict, applied only to
    the SAME first-N rows as the flat-stake parent (issue #1545 amendment H6-W).

    Issue #1545 H6-W amendment specifies:
    - Below 400: "collecting" (no stats).
    - 400–999: descriptive only, no decision.
    - At 1,000 and beyond: IF parent is DROP → H6-W is DROP. Else (parent
      ELIGIBLE or CONTINUE) → H6-W is ELIGIBLE if weighted mean > 0 AND
      weighted p5 > 0, else "not adopted". H6-W cannot rescue a failed parent.

    Returns dict with keys: ``n``, ``status``, ``n_scored``, ``boot``,
    ``worst_loss_per_stake`` (weighted tail diagnostic), and
    ``worst_loss_per_stake_flat`` (flat parent tail diagnostic).
    """
    n = len(rows)
    if n < H4R_H5_FIRST_READ_N:
        return {
            "n": n,
            "status": "collecting",
            "n_scored": 0,
            "boot": None,
            "worst_loss_per_stake": None,
            "worst_loss_per_stake_flat": None,
        }

    rows_sorted = sorted(
        rows, key=lambda r: _parse_ts(r["ts"]) or datetime.min.replace(tzinfo=timezone.utc)
    )

    if n < H4R_H5_CHECKPOINT_N:
        # Descriptive only: score all rows so far
        weighted_boot = clustered_bootstrap(
            rows_sorted, n_resamples=n_resamples, seed=seed, row_weights=h6w_weight
        )
        worst_loss = worst_station_day_loss_per_stake(rows_sorted, row_weight_fn=h6w_weight)
        flat_worst_loss = worst_station_day_loss_per_stake(rows_sorted, row_weight_fn=None)
        return {
            "n": n,
            "status": "first read (descriptive)",
            "n_scored": n,
            "boot": weighted_boot,
            "worst_loss_per_stake": worst_loss,
            "worst_loss_per_stake_flat": flat_worst_loss,
        }

    # At 1,000 and beyond: score only the first checkpoint/final rows
    scored_rows = rows_sorted[:H4R_H5_CHECKPOINT_N if n < H4R_H5_FINAL_N else H4R_H5_FINAL_N]

    # At n>=1000, parent_status must be DROP, ELIGIBLE, or CONTINUE
    if parent_status == "DROP":
        weighted_boot = clustered_bootstrap(
            scored_rows, n_resamples=n_resamples, seed=seed, row_weights=h6w_weight
        )
        worst_loss = worst_station_day_loss_per_stake(scored_rows, row_weight_fn=h6w_weight)
        flat_worst_loss = worst_station_day_loss_per_stake(scored_rows, row_weight_fn=None)
        return {
            "n": n,
            "status": "DROP",
            "n_scored": len(scored_rows),
            "boot": weighted_boot,
            "worst_loss_per_stake": worst_loss,
            "worst_loss_per_stake_flat": flat_worst_loss,
        }
    elif parent_status not in ("ELIGIBLE", "CONTINUE"):
        raise ValueError(
            f"At n={n} (>={H4R_H5_CHECKPOINT_N}), parent_status must be 'DROP', "
            f"'ELIGIBLE', or 'CONTINUE', not {parent_status!r}"
        )

    # Parent is ELIGIBLE or CONTINUE: apply weighted decision logic
    weighted_boot = clustered_bootstrap(
        scored_rows, n_resamples=n_resamples, seed=seed, row_weights=h6w_weight
    )
    if weighted_boot["mean_roi"] is None:
        status = "not adopted"
    elif weighted_boot["mean_roi"] > 0 and weighted_boot["p5"] is not None and weighted_boot["p5"] > 0:
        status = "ELIGIBLE"
    else:
        status = "not adopted"

    worst_loss = worst_station_day_loss_per_stake(scored_rows, row_weight_fn=h6w_weight)
    flat_worst_loss = worst_station_day_loss_per_stake(scored_rows, row_weight_fn=None)
    return {
        "n": n,
        "status": status,
        "n_scored": len(scored_rows),
        "boot": weighted_boot,
        "worst_loss_per_stake": worst_loss,
        "worst_loss_per_stake_flat": flat_worst_loss,
    }


def evaluate_h4r_h5(
    since: str = T0_R,
    until: "str | None" = None,
    fee_rate: float = DEFAULT_FEE_RATE,
    db_path: "Path | None" = DEFAULT_DB_PATH,
    snapshot_base: Path = SNAPSHOTS_JSONL,
    gamma_cache_path: "Path | None" = DEFAULT_GAMMA_CACHE_PATH,
    n_resamples: int = 10_000,
) -> dict:
    """Load -> trigger (Rule A, reused) -> score H4-R (primary 80-97c,
    secondary 90-97c), H4-RE (early-entry), and H5 -> verdict each, per the amendments.

    Loads a 7-day LOOKBACK before *since* (same fix as #1572/PR #1573 for
    H4 itself): a market's TRUE first-qualifying poll can sit just before
    *since*, so entries are selected over the FULL loaded stream first,
    then filtered (``_filter_entries_since_boundary``) to keep only those
    whose first-qualifying ``ts`` is at/after *since* -- never the other
    way round, which would let a later poll get mistaken for "first" just
    because an earlier qualifying one fell outside a *since*-truncated
    load window. H5's later-row fill scan (``rows_by_ticker``) is built
    from the full lookback-inclusive stream too, though it only ever
    looks FORWARD from a (now-filtered, so already >= *since*) trigger.

    Returns ``{"since", "until", "h4r_primary", "h4r_secondary", "h4re", "h5",
    "h6w_h4r", "h6w_h5"}``.
    - ``h4r_primary``/``h4r_secondary``: add ``n_not_fillable``/``n_entries``
      to ``h4r_h5_verdict``'s own dict.
    - ``h4re``: H4-R restricted to triggers >= T0_RE with minutes_to_settlement >= 960
      (issue #1597). Adds ``n_not_fillable``, ``n_entries``, ``n_before_t0`` (entries
      with ts < T0_RE), and ``n_not_early`` (entries with ts >= T0_RE but
      minutes_to_settlement < 960 or None).
    - ``h5``: adds ``score_h5_entries``'s diagnostics (fill rate, win rate
      filled/unfilled, ROI at displayed).
    - ``h6w_h4r``/``h6w_h5``: stake-weighted variants (issue #1545 amendment
      H6-W), each holding weighted stats/status and worst station-day loss per
      $1 of average stake (``worst_loss_per_stake`` weighted, and
      ``worst_loss_per_stake_flat`` for the flat parent).
    """
    rows = load_h4r_h5_snapshots(since=since, until=until, base=snapshot_base, lookback_days=7)
    entries = select_first_qualifying_entries(rows)  # Rule A trigger, 80-97c
    entries = _filter_entries_since_boundary(entries, since)

    row_by_key: "dict[tuple, dict]" = {(r.get("ticker"), r.get("ts")): r for r in rows}
    rows_by_ticker: "dict[str, list[dict]]" = defaultdict(list)
    for r in rows:
        rows_by_ticker[r.get("ticker")].append(r)
    for ticker_rows in rows_by_ticker.values():
        ticker_rows.sort(
            key=lambda r: _parse_ts(r.get("ts")) or datetime.min.replace(tzinfo=timezone.utc)
        )

    tickers = {e["ticker"] for e in entries}
    outcomes = load_outcomes(tickers, db_path=db_path, gamma_cache_path=gamma_cache_path)

    secondary_entries = [e for e in entries if e["ask_cents"] >= 90]  # H4-D band, 90-97c
    h4r_rows, n_not_fillable = score_h4r_entries(entries, row_by_key, outcomes, fee_rate=fee_rate)
    h4r_secondary_rows, n_not_fillable_secondary = score_h4r_entries(
        secondary_entries, row_by_key, outcomes, fee_rate=fee_rate
    )
    h5_rows, h5_diagnostics = score_h5_entries(entries, rows_by_ticker, outcomes)

    # H4-RE: H4-R restricted to triggers >= T0_RE with minutes_to_settlement >= 960
    # (issue #1597, amendment 2026-12-26T09:22:39Z). Filter entries to those with
    # ts >= T0_RE and whose trigger snapshot has minutes_to_settlement >= 960.
    h4re_entries = []
    n_h4re_before_t0 = 0  # entries dropped because ts < T0_RE
    n_h4re_not_early = 0  # entries dropped because ts >= T0_RE but minutes_to_settlement < 960 or None
    h4re_t0_dt = _parse_ts(T0_RE)
    for e in entries:
        entry_ts = _parse_ts(e.get("ts"))
        # Check if entry is at or after T0_RE
        if entry_ts is None or entry_ts < h4re_t0_dt:
            n_h4re_before_t0 += 1
            continue
        # Check if trigger snapshot has minutes_to_settlement >= 960
        trigger_row = row_by_key.get((e.get("ticker"), e.get("ts")))
        mins_to_settlement = trigger_row.get("minutes_to_settlement") if trigger_row else None
        if mins_to_settlement is None or mins_to_settlement < H4RE_MIN_MINUTES_TO_SETTLEMENT:
            n_h4re_not_early += 1
            continue
        h4re_entries.append(e)

    h4re_rows, n_h4re_not_fillable = score_h4r_entries(
        h4re_entries, row_by_key, outcomes, fee_rate=fee_rate
    )
    h4re_verdict = h4r_h5_verdict(h4re_rows, n_resamples=n_resamples)
    h4re = {
        **h4re_verdict,
        "n_not_fillable": n_h4re_not_fillable, "n_entries": len(h4re_entries),
        "n_before_t0": n_h4re_before_t0, "n_not_early": n_h4re_not_early,
    }

    h4r_primary_verdict = h4r_h5_verdict(h4r_rows, n_resamples=n_resamples)
    h4r_primary = {
        **h4r_primary_verdict,
        "n_not_fillable": n_not_fillable, "n_entries": len(entries),
    }

    h4r_secondary_verdict = h4r_h5_verdict(h4r_secondary_rows, n_resamples=n_resamples)
    h4r_secondary = {
        **h4r_secondary_verdict,
        "n_not_fillable": n_not_fillable_secondary, "n_entries": len(secondary_entries),
    }

    h5_verdict = h4r_h5_verdict(h5_rows, n_resamples=n_resamples)
    h5 = {**h5_verdict, **h5_diagnostics}

    # H6-W: stake-weighted variants (secondary, cannot override flat-stake parent)
    h6w_h4r = h6w_verdict(
        h4r_rows, parent_status=h4r_primary_verdict["status"],
        n_resamples=n_resamples, seed=1545,
    )
    h6w_h5 = h6w_verdict(
        h5_rows, parent_status=h5_verdict["status"],
        n_resamples=n_resamples, seed=1545,
    )

    return {
        "since": since, "until": until,
        "h4r_primary": h4r_primary, "h4r_secondary": h4r_secondary, "h5": h5,
        "h4re": h4re, "h6w_h4r": h6w_h4r, "h6w_h5": h6w_h5,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: "list[str] | None" = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", default=ISSUE_1545_T0,
                    help="earliest snapshot ts to load (ISO8601, default T0)")
    ap.add_argument("--until", default=None, help="exclusive upper bound (ISO8601)")
    ap.add_argument("--fee-rate", type=float, default=DEFAULT_FEE_RATE,
                    help="Polymarket weather taker rate as a fraction (default 0.01)")
    ap.add_argument("--db", default=str(DEFAULT_DB_PATH))
    ap.add_argument("--n-resamples", type=int, default=10_000)
    ap.add_argument("--entry-rule", choices=ENTRY_RULE_CHOICES, default=ENTRY_RULE_BOTH,
                    help="A: every_poll (registered, primary); C: hourly "
                         "(secondary, #1545 2026-11-27 amendment); both (default)")
    args = ap.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"{db_path} not found -- market_resolutions lookups will "
              f"fall back to the Gamma cache only")
        db_path = None

    result = evaluate(
        since=args.since, until=args.until, fee_rate=args.fee_rate,
        db_path=db_path, n_resamples=args.n_resamples, entry_rule=args.entry_rule,
    )
    print(format_report(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())

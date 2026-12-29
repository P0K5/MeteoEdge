"""Pre-registered CF1 and CF2 -- crypto favourite rule at the real ask.

Pre-registration:
- **CF1 (issue #1598):** 5-minute windows, fixed at **T0_CF = 2026-12-26T09:22:39Z**
- **CF2 (issue #1609):** 15-minute windows, fixed at **T0_CF2 = 2026-12-29T10:46:29Z**

Both written before anyone looked at favourite-side outcomes in the respective
data windows. Nothing below may change after those timestamps; any variant is a
new registration.

The question: the weather favourite-longshot bias was real at the displayed
price but not capturable at the real ask (#1545, H4-R ~= 0). Crypto up/down
windows have had real two-sided books from day one, so the identical
model-free rule -- buy whichever side is the favourite when its real ask sits
in a band -- can be tested directly at a tradable price, no model required.

**Stated prior: NULL.** These are low-frequency markets, a latency game,
observed every 15s, with a crypto fee 7x the weather fee. The test is cheap
and decisive, not likely to pay.

Isolation: opens the cryptoedge DB READ-ONLY (``file:...?mode=ro``) and never
writes to it. This module places no orders and is structurally incapable of
doing so (see cryptoedge/README.md, "Isolation invariant").

Scale: the DB is 6.2 GB. This module issues exactly ONE bounded SQL query per
asset (quotes JOIN resolutions, ordered by ``slug, poll_ts``) and streams the
cursor -- it never materializes more than one window's quotes in memory, and
never loads the DB whole.

One look: ``run()`` refuses to print a verdict below
``MIN_PRIMARY_TRADED_WINDOWS`` primary (BTC or ETH) traded windows -- progress only.
"""
from __future__ import annotations

import argparse
import itertools
import logging
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import numpy as np

log = logging.getLogger("cryptoedge.favourite_eval")

# --- fixed by pre-registrations -- DO NOT RETUNE ------

# CF1: issue #1598, fixed at 2026-12-26T09:22:39Z
T0_CF1 = "2026-12-26T09:22:39+00:00"
T0_CF1_MS = int(datetime.fromisoformat(T0_CF1).timestamp() * 1000)
WINDOW_MIN_CF1 = 5
BOOTSTRAP_SEED_CF1 = 1090
STS_BUCKETS_CF1 = (
    ("<120s", lambda s: s < 120),
    ("120-180s", lambda s: 120 <= s < 180),
    (">=180s", lambda s: s >= 180),
)

# CF2: issue #1609, fixed at 2026-12-29T10:46:29Z
T0_CF2 = "2026-12-29T10:46:29+00:00"
T0_CF2_MS = int(datetime.fromisoformat(T0_CF2).timestamp() * 1000)
WINDOW_MIN_CF2 = 15
BOOTSTRAP_SEED_CF2 = 1091
STS_BUCKETS_CF2 = (
    ("<180s", lambda s: s < 180),
    ("180-480s", lambda s: 180 <= s < 480),
    (">=480s", lambda s: s >= 480),
)

# Shared across variants
PRIMARY_ASSET = "btc"
REPLICATION_ASSET = "eth"

SECONDS_FLOOR = 60.0          # seconds_to_settlement >= this, at entry
ASK_LOW, ASK_HIGH = 0.80, 0.97
FEE_RATE = 0.07                # crypto schedule (cryptoedge/PREREGISTRATION.md)

MIN_PRIMARY_TRADED_WINDOWS = 1000   # the power bar -- the one look
BOOTSTRAP_N = 10000

# For backward compatibility with CF1 as the original default
T0_CF = T0_CF1
T0_CF_MS = T0_CF1_MS
WINDOW_MIN = WINDOW_MIN_CF1
BOOTSTRAP_SEED = BOOTSTRAP_SEED_CF1
STS_BUCKETS = STS_BUCKETS_CF1


def get_variant_config(variant: str = "cf1") -> dict:
    """Return configuration dict for the given variant.

    Args:
        variant: "cf1" or "cf2"

    Returns:
        dict with keys: t0_ms, window_min, bootstrap_seed, sts_buckets
    """
    if variant == "cf1":
        return {
            "t0_ms": T0_CF1_MS,
            "window_min": WINDOW_MIN_CF1,
            "bootstrap_seed": BOOTSTRAP_SEED_CF1,
            "sts_buckets": STS_BUCKETS_CF1,
        }
    elif variant == "cf2":
        return {
            "t0_ms": T0_CF2_MS,
            "window_min": WINDOW_MIN_CF2,
            "bootstrap_seed": BOOTSTRAP_SEED_CF2,
            "sts_buckets": STS_BUCKETS_CF2,
        }
    else:
        raise ValueError(f"Unknown variant: {variant}")


def connect_ro(db_path) -> sqlite3.Connection:
    """Open the cryptoedge DB strictly read-only. Never writes, never creates."""
    uri = f"file:{Path(db_path).resolve().as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def fee(p: float) -> float:
    """The crypto fee schedule: 0.07 * p * (1 - p)."""
    return FEE_RATE * p * (1 - p)


def payoff(p: float, win: bool) -> float:
    """Payoff per $1 staked: (win - p - fee(p)) / p."""
    return ((1.0 if win else 0.0) - p - fee(p)) / p


def _sane_book(bid, ask) -> bool:
    return bid is not None and ask is not None and 0 < bid < ask < 1


def classify_window(rows) -> dict:
    """Classify ONE window from its quotes, ordered by poll_ts ascending.

    Finds the earliest poll with ``seconds_to_settlement >= SECONDS_FLOOR``
    and a sane book at which a side's real ask falls in
    ``[ASK_LOW, ASK_HIGH]``. Returns one of:

    - ``{"status": "no_poll"}`` -- no poll ever met the floor + sanity + band
    - ``{"status": "skipped_both"}`` -- the qualifying poll had BOTH sides in
      the band; the window is skipped outright, no later poll substituted
    - ``{"status": "entered", "side", "ask", "sts", "resolved_up"}``
    """
    for r in rows:
        sts = r["seconds_to_settlement"]
        if sts is None or sts < SECONDS_FLOOR:
            continue
        bid, ask = r["best_bid"], r["best_ask"]
        if not _sane_book(bid, ask):
            continue
        up_ask = ask
        down_ask = 1 - bid
        up_q = ASK_LOW <= up_ask <= ASK_HIGH
        down_q = ASK_LOW <= down_ask <= ASK_HIGH
        if up_q and down_q:
            return {"status": "skipped_both"}
        if up_q:
            return {"status": "entered", "side": "up", "ask": up_ask,
                    "sts": sts, "resolved_up": r["resolved_up"]}
        if down_q:
            return {"status": "entered", "side": "down", "ask": down_ask,
                    "sts": sts, "resolved_up": r["resolved_up"]}
        # floor + sanity met, but neither side in band yet -- keep scanning
    return {"status": "no_poll"}


def iter_population(con, asset, window_min=WINDOW_MIN, t0_cf_ms=T0_CF_MS):
    """Stream one (slug, classification) pair per window for *asset*.

    ONE bounded query -- rows ordered by (slug, poll_ts), consumed by a
    streaming cursor via ``itertools.groupby``. Never materializes more than
    one window's quotes at a time, however large the table.
    """
    cur = con.execute(
        "SELECT q.slug, q.poll_ts, q.seconds_to_settlement, q.best_bid,"
        " q.best_ask, r.resolved_up"
        " FROM quotes q JOIN resolutions r ON r.slug = q.slug"
        " WHERE q.asset = ? AND q.window_min = ? AND r.resolved_up IS NOT NULL"
        "   AND r.window_end_ms IS NOT NULL AND r.window_end_ms > ?"
        " ORDER BY q.slug, q.poll_ts",
        (asset, window_min, t0_cf_ms))
    for slug, rows in itertools.groupby(cur, key=lambda r: r["slug"]):
        yield slug, classify_window(rows)


def evaluate_population(con, asset, window_min=WINDOW_MIN, t0_cf_ms=T0_CF_MS):
    """Evaluate the whole population for *asset*. One query, streamed."""
    considered = 0
    no_poll = 0
    skipped_both = 0
    traded = []
    for _slug, c in iter_population(con, asset, window_min, t0_cf_ms):
        considered += 1
        if c["status"] == "no_poll":
            no_poll += 1
        elif c["status"] == "skipped_both":
            skipped_both += 1
        else:
            win = bool(c["resolved_up"]) if c["side"] == "up" else not bool(c["resolved_up"])
            traded.append({
                "side": c["side"], "ask": c["ask"], "sts": c["sts"],
                "win": win, "payoff": payoff(c["ask"], win),
            })
    return {"asset": asset, "considered": considered, "no_poll": no_poll,
            "skipped_both": skipped_both, "traded": traded}


def bootstrap_mean_p5(values, n=BOOTSTRAP_N, seed=None):
    """Bootstrap over WINDOWS (the independent unit). Returns (mean, p5).

    Args:
        values: array of payoff values
        n: number of resamples (default: 10,000)
        seed: random seed (default: use BOOTSTRAP_SEED for backward compat)
    """
    if seed is None:
        seed = BOOTSTRAP_SEED
    arr = np.asarray(values, dtype=float)
    if arr.size == 0:
        return float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, arr.size, size=(n, arr.size))
    means = arr[idx].mean(axis=1)
    return float(arr.mean()), float(np.percentile(means, 5))


def sts_bucket_report(traded, sts_buckets=STS_BUCKETS):
    out = []
    for label, pred in sts_buckets:
        bucket = [t["payoff"] for t in traded if pred(t["sts"])]
        mean = float(np.mean(bucket)) if bucket else float("nan")
        out.append((label, len(bucket), mean))
    return out


def print_descriptive(pop, window_min=WINDOW_MIN, sts_buckets=STS_BUCKETS):
    traded = pop["traded"]
    n_traded = len(traded)
    considered = pop["considered"]
    print(f"\n=== {pop['asset'].upper()} {window_min}m -- descriptive ===")
    print(f"  windows considered            : {considered}")
    share_no_poll = (pop["no_poll"] / considered) if considered else float("nan")
    share_both = (pop["skipped_both"] / considered) if considered else float("nan")
    print(f"  share with no qualifying poll  : {share_no_poll:.4f} ({pop['no_poll']})")
    print(f"  share skipped (both qualified) : {share_both:.4f} ({pop['skipped_both']})")
    print(f"  traded windows                 : {n_traded}")
    if n_traded:
        win_rate = sum(t["win"] for t in traded) / n_traded
        mean_ask = float(np.mean([t["ask"] for t in traded]))
        print(f"  win rate                       : {win_rate:.4f}")
        print(f"  mean real ask                  : {mean_ask:.4f}")
        print("  ROI by seconds_to_settlement at entry:")
        for label, n, mean in sts_bucket_report(traded, sts_buckets):
            print(f"    {label:>9}: n={n:5d}  mean payoff={mean:+.4f}")


def run(db_path, variant: str = "cf1") -> int:
    """Run CF1 or CF2. Prints a verdict only once the power bar is cleared.

    Args:
        db_path: path to cryptoedge.db
        variant: "cf1" or "cf2" (default: "cf1")
    """
    cfg = get_variant_config(variant)
    con = connect_ro(db_path)
    try:
        primary = evaluate_population(
            con, PRIMARY_ASSET, window_min=cfg["window_min"],
            t0_cf_ms=cfg["t0_ms"])
        n_traded = len(primary["traded"])
        print(f"primary ({PRIMARY_ASSET}) traded windows: {n_traded} "
              f"(bar: >= {MIN_PRIMARY_TRADED_WINDOWS})")
        if n_traded < MIN_PRIMARY_TRADED_WINDOWS:
            print("UNDERPOWERED: below the pre-registered power bar. "
                  "Progress only -- no verdict is printed, by design. "
                  "Keep collecting.")
            return 0

        replication = evaluate_population(
            con, REPLICATION_ASSET, window_min=cfg["window_min"],
            t0_cf_ms=cfg["t0_ms"])
        primary_mean, primary_p5 = bootstrap_mean_p5(
            [t["payoff"] for t in primary["traded"]],
            seed=cfg["bootstrap_seed"])
        repl_mean, _repl_p5 = bootstrap_mean_p5(
            [t["payoff"] for t in replication["traded"]],
            seed=cfg["bootstrap_seed"])

        eligible = (primary_mean > 0 and primary_p5 > 0 and
                    not np.isnan(repl_mean) and repl_mean > 0)
        verdict = "ELIGIBLE" if eligible else "DROP"

        variant_upper = variant.upper()
        print(f"\n=== {variant_upper} VERDICT ===")
        print(f"  primary ({PRIMARY_ASSET}) mean payoff       : {primary_mean:+.4f}")
        print(f"  primary ({PRIMARY_ASSET}) bootstrap p5       : {primary_p5:+.4f}")
        print(f"  replication ({REPLICATION_ASSET}) mean payoff: {repl_mean:+.4f} "
              f"(n={len(replication['traded'])})")
        print(f"  VERDICT: {verdict}")
        if eligible:
            print("  ELIGIBLE means a crypto live pilot may be PROPOSED. Any live"
                  " trading is a separate owner decision that must first address"
                  " execution latency.")

        print_descriptive(primary, window_min=cfg["window_min"],
                          sts_buckets=cfg["sts_buckets"])
        print_descriptive(replication, window_min=cfg["window_min"],
                          sts_buckets=cfg["sts_buckets"])
    finally:
        con.close()
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default="data/cryptoedge.db")
    ap.add_argument("--variant", choices=["cf1", "cf2"], default="cf1",
                    help="Pre-registration variant: cf1 (default) or cf2")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(message)s")
    return run(a.db, variant=a.variant)


if __name__ == "__main__":
    raise SystemExit(main())

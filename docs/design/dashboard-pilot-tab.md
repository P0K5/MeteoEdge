# Design Spec — Dashboard Pilot Tab

Companion to the H4 favourite-rule pilot (Epic #1558, under #1449). Extends
the existing dashboard (`src/dashboard/api.py` + `src/dashboard/static/index.html`)
with a new **Pilot** tab — same stack, no new framework: vanilla JS/HTML/CSS,
Chart.js (lazy-loaded, matching the existing `_ensureChartJs()` pattern), FastAPI
JSON endpoints. Data model is `fav_pilot_orders` + the `FAV_PILOT_*` `bot_config`
keys, both specified in #1553's issue body — every field referenced below
traces to a real column or config key from that spec, not an assumed one.

This is a **spec-only** deliverable (#1556). Implementation (the tab markup,
JS, and the three API endpoints) is #1557, after #1553 (engine/table/config)
lands. Live execution (order fills, slippage, the kill switch itself) is
#1554 — several fields this spec needs do not exist yet; each is called out
explicitly in **Open questions** rather than assumed.

## User goal

Let the user — currently just the account owner — watch the H4 favourite-rule
pilot from the dashboard: is it running, in what mode, is it making money,
is it behaving like the forward-tested rule it's supposed to be, and is
anything about it currently blocked (a cap, or the kill switch). All of this
without reading `logs/`, querying the DB directly, or re-deriving ROI by hand.
Given this is the first dashboard surface for a strategy that can place real
orders, the design's first job is making it **impossible to mistake paper
results for live ones** — the same hard-won rule from the copy-trading
program (`docs/design/copy-trading-live-views.md`), applied here from the
start instead of retrofitted after an incident.

## User flow

1. User opens the **Pilot** tab (new, added to the existing 8-tab bar:
   Portfolio, Stations, Edge, EMOS, Promotion, Config, + Pilot).
2. Reads the **status header** first: is the pilot off, paper, or live right
   now — and if it just stopped itself (kill switch), why.
3. Scans the **KPI tiles** for the current mode's headline numbers: PnL, ROI
   per entry, exposure vs cap, today's entries vs cap, today's PnL vs the
   daily loss limit. If live, also fill rate and mean slippage — the two
   numbers that exist only once real orders are being placed, and the whole
   reason a live pilot exists (per #1558: "whether real orders fill at the
   quoted prices").
4. Checks the **cumulative PnL chart** to see whether the pilot is tracking
   the H4 forward-test benchmark it's supposed to replicate, or diverging
   from it.
5. Scrolls to **Recent decisions** when something looks off ("why didn't
   today's KORD market get traded?") before digging into logs — same
   diagnostic role the copy-trading Activity Feed played.
6. Checks **Open positions** / **Settled results** for the concrete trade
   ledger.
7. If the user wants to stop the pilot immediately, clicks **Stop pilot** in
   the status header (see below) rather than navigating to Config.

## Screen layouts

### Pilot tab (single screen — no sub-views)

Unlike Copy-Trading's four-view tab, this is one screen: the data volume (a
handful of markets a day, capped at 20) does not justify splitting
candidates/positions/activity into separate views the way a many-wallet
roster did. One screen, top to bottom: status header → KPI tiles →
cumulative PnL chart → Recent decisions → Open positions → Settled results.

- **Purpose:** single-glance health check of the pilot, with enough detail
  below to diagnose any one decision without leaving the tab.
- **Key components:** status header (mode badge, kill-switch banner, Stop
  pilot action, Config link); 7-tile KPI row; cumulative PnL line chart;
  three tables (Recent decisions, Open positions, Settled results).
- **Layout:** full-width single column, in the order above, matching every
  other tab's `.main` container (desktop 980px, unchanged).
- **States:** see "Posture states" and the per-component States below.

#### 1. Status header

- **Purpose:** the one thing the user must never be in doubt about — is the
  pilot off, paper, or live, and did the kill switch just fire.
- **Key components:**
  - **Pilot mode badge** — `off` / `paper` / `live`.
  - **Kill-switch banner** — only rendered when tripped (see below).
  - **Stop pilot** button — only rendered when mode is `paper` or `live`.
  - **Config link** — "Edit pilot settings →", always present, deep-links to
    `#tab-config` + the pilot config group.
- **Layout:** one row (`display:flex;flex-wrap:wrap;gap:var(--space-3)`),
  mode badge left, Stop pilot + Config link right; kill-switch banner (when
  present) is a full-width block directly beneath, before the KPI tiles —
  same "banner below badge row" pattern as `.edge-scan-freshness`.
- **Mode badge — new class, not a reuse of `.side-mode-badge`.** That class
  is reserved for the YES/NO per-*side* live/shadow axis (per-side execution
  state) — a different axis from "is the whole pilot off/paper/live." Reusing
  it would conflate two unrelated meanings under one class, the exact trap
  `copy-trading-live-views.md` named and avoided when it introduced
  `.mode-badge` instead of reusing `.side-mode-badge` for its own (also
  different) live/paper axis. Copy-trading's own `.mode-badge` class was
  removed with the program (#1502), so it isn't available to reuse either —
  define a new, Pilot-scoped class, same structural shape, same token values:
  ```css
  .pilot-mode-badge{
    display:inline-flex;align-items:center;gap:4px;
    padding:3px 8px;border-radius:var(--radius-full);
    font-size:var(--text-xs);font-weight:700;letter-spacing:.05em;
    text-transform:uppercase;
  }
  .pilot-mode-live{background:var(--yes-bg);color:var(--yes);}
  .pilot-mode-paper{background:var(--warn-bg);color:var(--warn);}
  .pilot-mode-off{background:var(--surface-off);color:var(--text);border:1px solid var(--border);letter-spacing:0;text-transform:none;font-weight:600;}
  ```
  `off` deliberately reuses the neutral treatment `polish-wave-rulings.md`
  established for "Live status unavailable" (`--surface-off`/`--text`, no
  letter-spacing/uppercase) — `off` is not a warning and not "paper," it's an
  inert state, and must not borrow amber (which this app's whole visual
  vocabulary now means "paper, running") or any alarming color.
  Text: **LIVE** / **PAPER** / **OFF**, always the full word. `aria-label`:
  `"Pilot mode: live"` / `"Pilot mode: paper"` / `"Pilot mode: off"` — never
  color-only, same rule as every other mode badge in this codebase.
- **Kill-switch banner** — shown when the backend reports the kill switch
  has tripped (see Open Questions for the exact field this needs — not yet
  in #1553's schema). Red family, matching the existing "this needs you"
  vocabulary (`.mode-badge-live-blocked`, `.gate-entry_guard`):
  ```css
  .pilot-kill-banner{
    display:flex;align-items:center;gap:var(--space-2);
    padding:var(--space-3) var(--space-4);
    background:var(--no-bg);color:var(--no);
    border-radius:var(--radius-md);font-weight:600;font-size:var(--text-sm);
    margin-top:var(--space-3);
  }
  ```
  Icon `alert-octagon` (reserved for the most severe banner state in this
  file; distinct from the `alert-circle`/`info` icons used elsewhere).
  Copy, verbatim pattern: **"Kill switch tripped — {reason}. Pilot mode set
  to OFF."** e.g. *"Kill switch tripped — today's PnL reached the $25.00
  daily loss limit. Pilot mode set to OFF."* `role="alert"` (this is the one
  banner in this tab that should interrupt, not just inform — it means real
  money stopped moving automatically). Stays visible until the user
  acknowledges it by changing the mode in Config (there is no separate
  "dismiss" — the banner's own truth condition, "mode is off because the
  kill switch tripped," is what clears it, not a button that could hide the
  fact while the condition still holds).
- **Stop pilot action.** **Decision: yes, a single prominent action exists**,
  per the issue's explicit question. Rationale: setting mode to `off` is the
  risk-*reducing* direction (identical reasoning to copy-trading's "Revert to
  paper" / "Resume," both un-confirmed) — a one-click stop with no dialog is
  the correct friction level, and making the user navigate to Config to do
  it would be a real Efficiency and Forgiveness regression for what is, by
  design, the dashboard's one safety-relevant quick action for this strategy.
  Turning the pilot **on**, or changing *which* mode (paper vs live), is the
  risk-*increasing* direction and deliberately stays Config-tab-only, with
  Config's existing min/max validation — this spec adds no second path to
  enable or promote the pilot.
  - Rendered only when mode is `paper` or `live` (nothing to stop when
    already `off` — the badge area shows the OFF badge + Config link only).
  - Button: `.btn-cfg.btn-stop-pilot` (new, reuses `.btn-cfg`'s existing
    sizing/shape, red-family rationale per "Go live" button precedent but
    inverted — stopping is safe, so it does **not** need `.btn-followed-golive`'s
    alarming green-for-"adds risk" treatment; use the existing neutral
    `.btn-outline` styling, no color modifier — stopping is not a dangerous
    click here, so it shouldn't look like one):
    `<button class="btn-outline" id="btn-stop-pilot">Stop pilot</button>`.
  - Click: `PATCH /api/config` (existing endpoint) with
    `{"FAV_PILOT_MODE": "off"}`, reusing the Config tab's existing save
    plumbing, not a new bespoke pilot endpoint — this is literally a Config
    write, just exposed from a second surface. `[Tech constraint: confirm
    with Tech Lead PM that the existing single-key config PATCH endpoint is
    callable from outside the Config tab's own JS module without duplicating
    its validation — agreed approach pending feasibility: reuse
    `configSaveEnum`-style logic rather than hand-rolling a second request
    path. Needs confirmation before #1557 implementation.]`
  - No confirmation dialog (see rationale above). On success: optimistic
    badge flip to OFF (safe direction — same optimistic-apply convention as
    copy-trading's Pause/Resume); on failure, roll back and show inline error
    text under the button: *"Could not stop the pilot — {detail}. Try
    again, or set FAV_PILOT_MODE to off in the Config tab."*
  - `aria-label="Stop the pilot — sets pilot mode to off"`.
- **Config link.** Plain link/button, icon `settings`, label **"Edit pilot
  settings →"**, `href="#tab-config"` + JS that also expands the pilot
  config group (see Open Questions — exact group name/anchor TBD, likely a
  new `pilot` entry in `_CFG_GROUP_LABELS`/`_CFG_GROUP_ICONS`).

#### 2. KPI tiles

- **Purpose:** the 7 at-a-glance figures the issue specifies, scoped so a
  user can never read a blended paper+live number as a single truth — the
  exact failure mode `copy-trading-live-views.md` was written to prevent,
  applied here before any incident makes it necessary.
- **Decision: KPIs are computed per mode (paper vs live), not lifetime-blended,
  because `FAV_PILOT_MODE` is a single global switch that can change over
  time (paper now, live later per the epic's rollout plan) — so a single
  "lifetime realized PnL" figure would silently mix a paper-era result with a
  live-era result the moment the user ever flips the switch, which is exactly
  the blending mistake the copy-trading incident (`0x924379a7`, 4/4 losing
  live trades) was traced back to in spirit, just via a different mechanism
  (one wallet's time-varying flag, here one global time-varying mode).** This
  is cheaper to do correctly here than it was for copy-trading: one grouped
  SQL query (`GROUP BY mode`) from a single `/api/pilot/summary` call, no
  second live API round-trip, because pilot data lives in one local table
  rather than requiring a separate on-chain fetch per regime. `[Tech
  constraint: confirm with Tech Lead PM that a single mode-grouped query adds
  no meaningful cost over an unscoped one — expected to be trivial given the
  table's size (≤20 entries/day) but flagging since this is the one
  structural decision in this spec that isn't purely visual.]`
  - **Rendering:** the tile row always reflects the **currently active
    mode** (`off`/`paper`/`live` from the status header) as its primary,
    large-type figures. If the pilot has *ever* run in the other mode too
    (e.g. currently `live`, but it ran `paper` for weeks before go-live), a
    small **"View paper history →"** link sits at the end of the tile row,
    expanding a second, clearly-labeled tile row below for the other mode —
    collapsed by default so the headline view never has two sets of numbers
    competing for attention, but the history is one click away, never
    deleted or hidden entirely. Each row's own heading states its mode in
    words (`<h3>Paper</h3>` / `<h3>Live</h3>`, `.pilot-mode-badge` styling,
    same "LIVE/PAPER always labeled, never positionally implied" rule as
    copy-trading's twin panels) so a screenshot of either row alone is still
    unambiguous.
  - **Mode = off:** tiles show the figures for whichever mode the pilot was
    most recently active in before stopping (so the user can still see "how
    did it do before I stopped it"), with the status-header OFF badge
    already making clear nothing is currently running — this mirrors the
    copy-trading rule that "off" and "zero" must never look the same, except
    here the risk runs the other way: hiding the last-known numbers behind a
    blank "Pilot is off" tile row would be a worse outcome (Clarity
    regression) than showing historical figures under an unmistakable OFF
    badge. If the pilot has *never* run at all (zero rows, ever), see the
    dedicated empty state below instead of a tile row with zeroes.
- **The 7 tiles, each `.pilot-kpi-tile` (structurally identical to
  `.wallet-card`/`.prob-item` — reuse, no new tile primitive):**
  1. **Realized PnL** — `sum(pnl_usd)` over settled, entered rows in the
     scoped mode. Sign-colored: `--yes` text if ≥ 0, `--no` if negative
     (same convention as `.copy-pnl-pos`/`.closed-pnl.win` elsewhere).
  2. **ROI per entry** — `sum(pnl_usd) / sum(stake_usd)` over the same
     settled set, as a percentage, **with a 95% CI shown only once n ≥ 30**
     settled entries (matching the H4 forward test's own convention and
     n-threshold, `#1545`). Below 30: show the point estimate plus
     **"n=12 (CI shown from n=30)"** in muted text — never a CI computed on
     too few points presented with the same visual confidence as one that
     is, and never hidden entirely (a user watching the pilot ramp up wants
     the running number, just honestly qualified).
  3. **Fill rate (live only)** — `filled + partial / (filled + partial +
     unfilled + rejected + error)` over live, entered rows. In `paper` mode
     this tile shows **"N/A — paper fills are simulated at the quoted
     ask"** (muted, neutral styling, no percentage at all) rather than
     "100%" or "—": a paper fill rate of "100%" would read as a real result
     when it is definitionally not one, the exact "zero vs absent" trap
     from copy-trading's Positions & P&L states, applied to a new metric.
  4. **Mean slippage (live only)** — mean of `avg_fill_price_cents -
     quoted_ask_cents` over live, filled/partial rows, in cents. Same N/A
     treatment as Fill rate when mode is `paper`.
  5. **Open exposure vs cap** — `sum(stake_usd)` over unsettled entered rows
     in the scoped mode, rendered as a bounded usage bar (`$37 / $100`),
     plus the raw figures. Bar fill color: `--yes` under 80% of cap, `--warn`
     80–100%, `--no` if somehow over (shouldn't happen given the engine's own
     gate, but the UI must not hide an inconsistent state if it does).
  6. **Entries today vs daily cap** — count of today's entered rows in the
     scoped mode vs `FAV_PILOT_MAX_TRADES_PER_DAY`, same bounded-bar
     treatment as #5. "Today" = UTC day of `decided_at`, matching the
     engine's own `cap_daily` definition in #1553.
  7. **Today's PnL vs loss limit** — `sum(pnl_usd)` over today's *settled*
     rows (scoped mode) vs `-FAV_PILOT_DAILY_LOSS_LIMIT_USD`, bounded bar
     oriented so the danger direction (approaching −$25) fills the bar, same
     three-color thresholding as #5/#6. This is the figure the kill switch
     itself watches — showing it as a bar (not just a number) makes "how
     close are we to tripping" legible before it happens, not just after.
- **Layout:** reuse the existing `.prob-row`/`.prob-item` 5-up grid component
  verbatim, extended to 7 items with the identical collapse rule already
  shipped (`768px → 3-up`, `600px → 2-up`), only the orphan-span selector's
  modulo changes from `nth-child(5n)` to `nth-child(7n)` — no new CSS
  pattern, per Consistency.
- **States:** default (above); loading — 7 skeleton tiles, same
  `.skeleton`/`--surface-off` treatment as elsewhere; error — inline
  `.error-banner` above the tile row, last-known-good tiles stay rendered
  beneath it (never blank on a fetch failure, same rule as every other tab).

#### 3. Cumulative PnL chart

- **Purpose:** is the pilot tracking the H4 forward test it's supposed to
  replicate, visually, over time.
- **Key components:** Chart.js line chart, two series: **"Pilot (mode)"**
  (actual cumulative `pnl_usd` of settled entries, scoped to the active
  mode, same scoping rule as the KPI tiles) and **"H4 benchmark"** (the
  cumulative PnL the H4 Rule A forward-test ROI/trade rate would predict
  over the same sequence of stakes — see Open Questions for the exact
  calculation, which is a data/methodology question for the Tech Lead PM,
  not a visual one).
- **Layout:** `.chart-wrap` (existing class, `position:relative;height:180px`
  desktop, `220px` per the responsive spec's phone rule), full width, legend
  below (matching the existing portfolio/EMOS chart convention). Pilot series
  solid line in `--yes`/`--warn` depending on scoped mode (so the chart's own
  line color still carries the live/paper signal, not just the tile rows
  above it); benchmark series dashed, `--muted`, so it reads as a reference
  line rather than a second "real" result competing for the same visual
  weight.
- **Interactions:** hover tooltip shows both series' values + the date;
  no date-range control in v1 (pilot data volume is low enough — ≤20
  entries/day — that a single fixed window, e.g. since the pilot started in
  its current mode, is sufficient; a range picker can be a Backlog follow-up
  if the user wants one once more history accumulates).
- **States:**
  - *Default:* both series plotted.
  - *Loading:* `.chart-empty` "Loading…" text (existing convention).
  - *Empty, mode has run but nothing settled yet:* `.chart-empty`
    **"No settled pilot trades yet — the chart will populate once entries
    resolve."** — distinct from the no-data-at-all case below, same
    "unresolved positions exist but nothing to plot yet" distinction
    copy-trading's Positions & P&L spec made for its own realized-P&L chart.
  - *Empty, pilot has never entered a trade in this mode:* `.chart-empty`
    **"No pilot entries yet in {mode} mode."**
  - *Error:* `.chart-empty` "Error: {message}" (existing convention,
    verbatim from `_ensureChartJs`'s error path).

#### 4. Recent decisions (table)

- **Purpose:** diagnose "why didn't/did market X get traded," per poll.
- **Columns, in order (sticky first column once #816 ships — see below):**
  `Decided at` | `Station` | `Market / bracket` (market_date + bracket_low–high)
  | `Side` | `Quoted ask` | `Decision` | `Reason` | `Fill` | `Slippage` | `Status`.
  - **Decision** pill: `entered` → `.pilot-decision-entered` (`--yes-bg`/`--yes`,
    same semantic as any other "this happened, successfully" pill in this
    app); `skipped` → neutral, **not** amber or red — being skipped by a cap
    is normal, expected engine behavior, not a problem, so it must not borrow
    the app's "something needs attention" colors: `.pilot-decision-skipped`
    (`--surface-off`/`--text`, same neutral treatment as `.mode-badge-unknown`).
  - **Reason** column: empty for `entered` rows; for `skipped`, a short
    human label mapped from `skip_reason`: `cap_city_day` → "Already traded
    this city today", `cap_daily` → "Daily entry cap reached", `cap_exposure`
    → "Open exposure cap reached". **Any `skip_reason` value not in this map
    renders literally, verbatim, rather than being hidden or mislabeled** —
    #1554 may add live-specific skip reasons (e.g. a slippage- or
    kill-switch-related skip) this spec can't enumerate yet; same "unknown
    reason falls through safely, never silently" rule as `polish-wave-rulings.md`'s
    live-status badge.
  - **Fill** column: for `entered` rows, `avg_fill_price_cents` (e.g. "92¢");
    for `skipped`, "—".
  - **Slippage** column: `avg_fill_price_cents - quoted_ask_cents` in cents,
    **only shown for `mode='live'` rows with `status` in
    (`filled`,`partial`)** — paper fills are simulated exactly at the quoted
    ask by construction (#1553: `avg_fill_price_cents = quoted ask`), so a
    paper "slippage" of 0¢ would be a fake precision reading, not a real
    measurement; render "N/A (paper)" for paper rows, "—" for skipped/pending.
  - **Status** column: the `status` enum (`paper`/`filled`/`partial`/
    `unfilled`/`rejected`/`error`). **Naming collision to design around, not
    ignore:** this column's value `paper` (a *fill* outcome, "this was a
    simulated fill") is a different fact from the tab's `mode` axis value
    `paper` (the *pilot's operating mode*) — the same word means two
    different things on two different columns of the same row. The table
    must never render a bare "Paper" with no qualifying label next to it;
    every Status cell is prefixed with its column context in the accessible
    name (`aria-label="Status: paper fill"` vs the Mode badge's
    `aria-label="Pilot mode: paper"`), and visually the Status cell uses
    plain text (no badge/pill), reserving pill styling for the Decision and
    Mode columns only — so the one column that reuses the ambiguous word is
    deliberately the least visually prominent one in the row, not a second
    badge competing with the real mode badge for the user's attention.
  - **Mode** is not a separate column — folded into the row via a small
    `.pilot-mode-badge` chip next to Station (every row's mode is visible at
    a glance without a dedicated column eating width from the comparison
    columns the user actually scans across).
- **Layout:** `.table-wrap{overflow-x:auto;position:relative}` (the proven,
  already-shipped baseline from `816-responsive-layer.md` §6 — Edge,
  Promotion, and Copy all use exactly this). **Not** the sticky-first-column
  enhancement from that same doc's §#816 section — that pattern is still an
  unverified proposal pending Tech Lead PM feasibility sign-off as of this
  writing (`polish-wave-rulings.md` marks it `[Tech constraint: UNVERIFIED]`).
  This spec deliberately builds on the stable baseline rather than a pending
  one, so #1557 is not blocked on #816 landing first; if/when #816 ships,
  this table should adopt sticky-first-column too, for consistency — no
  pilot-specific migration debt is created by waiting.
- **Interactions:** reverse-chronological by `decided_at`, newest first;
  `limit` query param (default 50, matching the API contract below);
  no filters in v1 (low daily volume makes a filter UI more chrome than
  value at this data scale — Backlog candidate once/if daily volume grows).
- **States:** default; loading (skeleton rows, existing convention); empty —
  **"No pilot decisions yet"** (mode has run but the scanner hasn't produced
  a qualifying bracket yet) vs **"Pilot has never run"** (mode has always
  been `off`) — same off-vs-ran-but-empty distinction used throughout this
  spec; error — `.error-banner`, last-known-good rows stay rendered beneath.

#### 5. Open positions (table)

- **Purpose:** the concrete, currently-unsettled trade ledger.
- **Rows:** `decision='entered' AND settled_at IS NULL`, scoped to whichever
  mode(s) the tile-row logic above is currently showing (same "don't blend"
  rule — if the "View paper history" expansion is open, its own Open
  positions sub-table, if any carries unsettled paper rows, is similarly
  labeled, though in practice this will almost always be empty once live
  starts, since paper positions settle on the same daily timer).
- **Columns:** `Station` | `Market / bracket` | `Side` | `Quoted ask` |
  `Stake` | `Decided at` | `Status`.
- **Layout:** same `.table-wrap` baseline as Recent decisions.
- **States:** default; loading; empty — **"No open pilot positions"**
  (reuses the existing inbox-icon empty-state markup pattern:
  `<div class="empty"><i data-lucide="inbox"></i><h3>No open pilot
  positions</h3><p>Entries will appear here once the pilot places one.</p></div>`);
  error — `.error-banner` + last-known-good.

#### 6. Settled results (table)

- **Purpose:** the resolved record — what won, what lost, exact PnL.
- **Rows:** `settled_at IS NOT NULL`, scoped mode, most recent first.
- **Columns:** `Station` | `Market / bracket` | `Side` | `Fill price` |
  `Resolved` (YES/NO) | `Won/Lost` | `PnL` | `Fee` | `Settled at`.
  - **Won/Lost** pill reuses `.result-won`/existing loss-equivalent styling
    if present in the codebase (`.result-stop_loss` is the nearest existing
    pattern per `polish-wave-rulings.md`'s contrast table — confirm exact
    class during implementation; if no generic "lost" class exists yet,
    `.pilot-result-lost{color:var(--no);}` is a one-line addition, not a new
    pattern).
  - **PnL** sign-colored (`--yes`/`--no`), consistent with the KPI tile.
- **Layout:** same `.table-wrap` baseline.
- **States:** default; loading; empty — **"No settled pilot trades yet"**;
  error — `.error-banner` + last-known-good.

### Posture states (tab-wide summary)

| State | Trigger | What renders |
|---|---|---|
| Never run | `FAV_PILOT_MODE` has always been `off`, zero rows ever | Status header shows OFF badge + Config link only (no Stop pilot). KPI tile row replaced by one full-tab empty block: `<div class="empty"><i data-lucide="pause-circle"></i><h3>Pilot has never run</h3><p>Turn it on in paper mode from the Config tab to start recording decisions with no money at risk.</p></div>` + a direct Config link. Chart and all three tables show their own "never run" variants of the empty states above. |
| Off, with history | Mode currently `off`, but rows exist | Status header: OFF badge + Config link (Stop pilot hidden, nothing to stop). KPI tiles, chart, and tables show the last-known mode's historical data in full, unmuted — the OFF badge is the only signal that nothing is currently active; data itself is never dimmed or hidden (dimming real numbers would read as "something is wrong with this data," which isn't the case). |
| Off, kill-switch tripped | Mode auto-set to `off` by the daily loss limit | Everything in "Off, with history" above, **plus** the kill-switch banner described in the status header section. This is the one state where OFF is not a neutral, user-chosen rest state — the banner is what makes that distinction. |
| Paper, running | Mode `paper` | Status header PAPER badge + Stop pilot. KPIs/chart/tables scoped to paper; fill-rate/slippage tiles show the N/A-in-paper state. |
| Live, running | Mode `live` | Status header LIVE badge + Stop pilot. KPIs/chart/tables scoped to live; fill-rate/slippage tiles populate with real figures; paper history (if any) collapsed behind "View paper history →". |

## Design tokens / references

No new design-token system introduced — hand-styled CSS in `index.html`,
matching the existing visual language exactly as every prior spec in this
repo has committed to. Specifically reused, no new hex values:

- `--yes` / `--yes-bg` (live, positive PnL, entered decisions)
- `--warn` / `--warn-bg` (paper)
- `--no` / `--no-bg` (kill switch, negative PnL, over-cap bar states)
- `--surface-off` / `--text` / `--border` (neutral/off/unknown states, per
  the `#1290` "Live status unavailable" precedent)
- `--muted` (benchmark chart line, N/A tile text, de-emphasized Reason text)
- `--space-*`, `--radius-full`, `--radius-md`, `--text-xs`/`--text-sm`
  (unchanged)
- `.table-wrap`, `.chart-wrap`, `.empty`, `.error-banner`, `.skeleton`,
  `.prob-row`/`.prob-item` (reused structurally, extended per above)

New classes (all structurally identical to an existing precedent, per the
rationale given inline above): `.pilot-mode-badge` (+ `-live`/`-paper`/`-off`
modifiers), `.pilot-kill-banner`, `.pilot-kpi-tile`, `.pilot-decision-entered`,
`.pilot-decision-skipped`, `.pilot-result-lost` (if no generic equivalent
exists already).

## Accessibility notes

- Every mode badge (`.pilot-mode-badge`) carries a full-sentence
  `aria-label`, never color-only — same rule as every other badge in this
  app.
- The kill-switch banner is `role="alert"` (interrupts, unlike the
  `role="status"` used for routine info banners elsewhere) given it reports
  an automatic real-money stop.
- The Decision/Status naming collision (§ Recent decisions) is resolved via
  distinct `aria-label` text on each cell, not just visual styling — a
  screen-reader user must not have to infer which "paper" they're hearing
  from column position alone.
- Bounded usage bars (exposure/cap, entries/cap, PnL/loss-limit) carry the
  raw numbers as text alongside the bar, never the bar alone — contrast/
  low-vision and color-blind users get the same information a sighted bar
  reader gets.
- All three tables keep proper `<th scope="col">` headers; `.table-wrap`
  gets `role="region"` + `aria-label` so keyboard users can reach and scroll
  them, matching the `816-responsive-layer.md` baseline convention.
- Chart series are distinguished by line style (solid vs dashed) in addition
  to color, so the pilot-vs-benchmark distinction survives grayscale/
  color-blind viewing.

## API payloads

Three endpoints, per the issue's acceptance criteria. Response shapes below
are written directly against `fav_pilot_orders`' real columns (#1553) — no
field here is invented without being flagged in Open Questions.

### `GET /api/pilot/summary`

```json
{
  "mode": "paper",
  "mode_source": "user",
  "kill_switch": {
    "tripped": false,
    "tripped_at": null,
    "reason": null
  },
  "caps": {
    "stake_usd": 5.0,
    "ask_min_cents": 80,
    "ask_max_cents": 97,
    "max_per_city_day": 1,
    "max_trades_per_day": 20,
    "max_open_exposure_usd": 100.0,
    "daily_loss_limit_usd": 25.0,
    "max_slippage_cents": 0
  },
  "paper": {
    "has_run": true,
    "realized_pnl_usd": 12.34,
    "roi_per_entry": { "value": 0.021, "n": 48, "ci_low": -0.004, "ci_high": 0.046 },
    "fill_rate": null,
    "mean_slippage_cents": null,
    "open_exposure_usd": 15.0,
    "open_exposure_cap_usd": 100.0,
    "entries_today": 2,
    "entries_today_cap": 20,
    "pnl_today_usd": -3.0,
    "pnl_today_loss_limit_usd": 25.0
  },
  "live": {
    "has_run": false,
    "realized_pnl_usd": null,
    "roi_per_entry": null,
    "fill_rate": null,
    "mean_slippage_cents": null,
    "open_exposure_usd": null,
    "open_exposure_cap_usd": 100.0,
    "entries_today": null,
    "entries_today_cap": 20,
    "pnl_today_usd": null,
    "pnl_today_loss_limit_usd": 25.0
  },
  "generated_at": "2026-12-05T18:00:00Z"
}
```

`roi_per_entry.ci_low`/`ci_high` are `null` whenever `n < 30` (the frontend
renders the "CI shown from n=30" qualifier in that case, never a CI computed
on fewer points). `fill_rate`/`mean_slippage_cents` are `null` for the
`paper` block always (paper has no real fills to measure — frontend renders
the dedicated N/A copy, not "0"). `has_run: false` is what the frontend uses
to decide "never run in this mode" vs "ran, nothing to show yet" (the latter
is `has_run: true` with all-zero/empty figures).

### `GET /api/pilot/decisions?limit=50&mode=&decision=`

```json
[
  {
    "id": 4821,
    "decided_at": "2026-12-05T13:02:00Z",
    "station": "KORD",
    "ticker": "0xabc123...",
    "market_date": "2026-12-05",
    "bracket_low": 34,
    "bracket_high": 35,
    "side": "NO",
    "quoted_ask_cents": 92,
    "mode": "paper",
    "decision": "entered",
    "skip_reason": null,
    "stake_usd": 5.0,
    "requested_contracts": 5.43,
    "order_id": null,
    "status": "paper",
    "filled_contracts": 5.43,
    "avg_fill_price_cents": 92,
    "fee_usd": 0.02,
    "slippage_cents": null,
    "resolved_yes": null,
    "won": null,
    "pnl_usd": null,
    "settled_at": null
  }
]
```

Every field is a direct passthrough of a `fav_pilot_orders` column except
`slippage_cents`, which is server-computed as `avg_fill_price_cents -
quoted_ask_cents` and is `null` whenever `mode != 'live'` or `status` is not
in (`filled`,`partial`) — the frontend never computes this client-side, to
keep the "paper has no real slippage" rule enforced in one place. `limit`
defaults to 50; `mode` and `decision` are optional exact-match filters (not
required by v1's UI, which has no filter controls, but included so #1557's
"Open positions"/"Settled results" tables can be served by the same
endpoint with different filters rather than needing two more endpoints —
`decision=entered&settled=false` for Open positions,
`decision=entered&settled=true` for Settled results — `settled` as a third
optional boolean filter on `settled_at IS (NOT) NULL`).

### `GET /api/pilot/equity?mode=paper&days=`

```json
{
  "mode": "paper",
  "series": {
    "pilot": [
      { "date": "2026-11-20", "cumulative_pnl_usd": 0.0 },
      { "date": "2026-11-21", "cumulative_pnl_usd": 1.2 }
    ],
    "h4_benchmark": [
      { "date": "2026-11-20", "cumulative_pnl_usd": 0.0 },
      { "date": "2026-11-21", "cumulative_pnl_usd": 0.98 }
    ]
  },
  "benchmark_methodology": "h4_rule_a_roi_per_trade",
  "generated_at": "2026-12-05T18:00:00Z"
}
```

`days` is optional (default: full history in the requested mode — see "no
date-range control in v1" above). `benchmark_methodology` is included so the
frontend can show it in a tooltip/footnote ("benchmark: H4 Rule A ROI/trade
applied to this pilot's own stake sequence") without hardcoding the
assumption — see Open Questions for which exact methodology this should be.

## Open questions

1. **Kill-switch tripped/reason fields do not exist in #1553's schema.**
   `fav_pilot_orders` has no column for "the kill switch fired" — that logic
   lives in #1554 (live execution and safety), which is scoped after this
   spec. This spec's kill-switch banner and `/api/pilot/summary`'s
   `kill_switch`/`mode_source` fields are a **proposal** for #1554 to
   implement (e.g. a `FAV_PILOT_KILL_SWITCH_TRIPPED_AT` /
   `FAV_PILOT_KILL_SWITCH_REASON` pair of live-read `bot_config` keys,
   mirroring the existing `FAV_PILOT_MODE` pattern, written once when the
   kill switch fires and read by `/api/pilot/summary`), not a confirmed
   dependency. **Needs Tech Lead PM confirmation during #1554 planning** —
   if #1554 ships without a way to distinguish "user turned it off" from
   "kill switch turned it off," the banner in this spec cannot render and
   should degrade gracefully to the plain OFF badge until that field exists.
2. **Mode-scoped KPI computation (§ KPI tiles) — confirm query cost.**
   Flagged inline above as a `[Tech constraint]`: expected trivial at this
   table's volume (≤20 entries/day), but the per-mode grouping in
   `/api/pilot/summary` is the one structural (not purely visual) decision
   in this spec and should get an explicit feasibility nod before #1557
   starts.
3. **H4 benchmark methodology for the cumulative PnL chart.** This spec
   specifies the *shape* of the comparison (two series, same chart, dashed
   benchmark line) but not the exact calculation — "apply the H4 Rule A
   forward-test ROI/trade rate to the pilot's own realized stake sequence"
   is this spec's working assumption, but the precise formula (point
   estimate vs a CI band around it; whether it should reset at each
   mode-change boundary) is a data/methodology call for the Tech Lead PM
   (and arguably `favourite_rule_eval.py`'s own author), not a design
   decision. Flagging explicitly rather than letting #1557 guess.
4. **Pilot config group name/anchor in the Config tab.** #1553 doesn't name
   a `_CONFIG_META` group for the new `FAV_PILOT_*` keys. This spec's "Edit
   pilot settings →" link assumes a new `pilot` group (anchor
   `#cfggroup-pilot`, following the existing `_CFG_GROUP_LABELS`/
   `_CFG_GROUP_ICONS` pattern, e.g. label "Pilot", icon `zap` or `flask-conical`)
   — needs confirmation from whoever implements #1553's config wiring so the
   two PRs' anchors agree.
5. **Reusing the existing single-key Config PATCH endpoint for "Stop pilot."**
   Flagged inline as a `[Tech constraint]` under Status header — needs
   confirmation the existing endpoint is safely callable from a second UI
   surface without duplicating Config's own validation/error-handling logic.
6. **"View paper history" expansion threshold.** This spec shows the
   secondary mode's tile row only when that mode `has_run: true`. Should it
   also require a minimum data volume (e.g. hide if paper ran for exactly 1
   day before going live) to avoid a near-empty secondary row cluttering the
   screen for no analytical value? Leaning toward: no threshold, `has_run`
   alone is sufficient — simpler rule, and even a short paper run is
   legitimate history worth one click away. Flagging in case the Tech Lead
   PM disagrees once real usage is observed.

# Team profile — MeteoEdge

<!--
Project-specific settings for the agent-team plugin, imported from CLAUDE.md.
The plugin's skills read values "from the team profile" — keep the headings
stable. Process rules live in the plugin; only MeteoEdge facts go here.
-->

## Project

MeteoEdge trades Polymarket weather markets: it collects live weather data
(METAR, NWS, JMA AMEDAS, AMOS, MSS, TAF, Open-Meteo), calibrates probabilistic
forecasts with EMOS, compares them with market-implied probabilities, and
executes trades. Python, SQLite (`data/meteoedge.db`), systemd services on a
remote host, a web dashboard. Specs in `docs/`, design specs in `docs/design/`.

## Repository

- GitHub: `P0K5/MeteoEdge` — default branch `master`
- PM account (GITHUB_TOKEN_SUPERVISOR): `P0K5`
- Operational account (GITHUB_TOKEN_OPERATIONAL): `ClaudioSenior` — dev PRs must show this author
- Project board: GitHub Projects v2 #4 (owner `P0K5`), `Status` field
  Backlog → Ready → In progress → In review → Done
- `.claude/session-context.env` is **committed and refreshed by CI**
  (`refresh-session-context.yml`, using this repo's `scripts/bootstrap_session.sh`).
  Never commit local changes to it on a PR branch; run the bootstrap locally
  only to refresh your own copy.

## Agent environment

- Worktrees come from the plugin's dev-workflow script (this repo no longer
  has `scripts/ensure_worktree.sh`).
- Non-Anthropic model backends: the launcher must set
  `ANTHROPIC_DEFAULT_SONNET_MODEL` / `ANTHROPIC_DEFAULT_HAIKU_MODEL` — values
  per backend in `docs/OPERATIONS.md` → "Agent Team (Claude Code)".
- Local interpreter: system `python` (has pandas, xdist, flake8, graphify).
  `.venv-win` has the `polymarket` SDK but not pandas — tests that import the
  SDK are verified in CI, not locally. `jq` is not installed: use `gh --jq`.

## Commands — what CI runs

- Lint: `python -m flake8 src/` (whole tree) and `bash scripts/check_prompt_drift.sh`
  — run both locally before every push.
- Test (CI): `python -m pytest src/tests -q -n auto --dist loadfile` (full suite).
  **Do not run the full suite locally** — the parallel run exhausts the user's
  RAM. Locally run only the tests you touched, single-process:
  `python -m pytest <test files> -q -p no:xdist`; CI runs the full suite.
- Typecheck / build: n/a

## Test conventions

- CI runs only `src/tests` and `tests/integration`. A test placed in `tests/`
  **never runs** — put new tests in `src/tests`.
- Before changing a constant, schedule, threshold or default:
  `grep -rn "<old value>" src/tests tests docs` — an existing test usually pins it.

## CI checks required for merge

- GitHub-enforced: `Guard against graphify-out/ changes`, `Lint (flake8)`,
  `Test (pytest)`, `PR body (How to deploy + issue link)`, `gitleaks`.
- **AI reviewer: `AI / DeepSeek review`** — prompt `agents/reviewer_prompt_deepseek.md`
  (CI-owned; agents never edit it). Not GitHub-enforced but **mandatory**: the
  PM verifies its verdict before approving. Reason it isn't enforced: the
  workflow sometimes posts a ghost duplicate check under another workflow
  name (`Secret Scanning` or `CI`) that fails instantly with zero steps
  (`steps: []`, `started_at == completed_at`). Confirm the real entry's
  verdict; one rerun is enough to try; if it recurs, file a backlog issue.
- The `PR body` check fails a body with no non-empty **How to deploy** section,
  or a `Closes #N` whose number isn't in the branch name, PR title or a commit message.

## Branch protection

- `master`: PRs required, 1 approving review, `enforce_admins: true` (no bypass
  for anyone, including the PM), strict up-to-date checks. A comment-approval
  does nothing; the only fix for a misauthored PR is to fix forward.
- Moving to a repository ruleset (#1534). Its only bypass actor is a write
  deploy key (`CI_PUSH_DEPLOY_KEY`), used solely by `graphify-update.yml` and
  `refresh-session-context.yml` to commit generated files. Humans and agents
  have no bypass. Provisioning it is an owner-side settings change, not a PR.

## PR body — mandatory sections

- Everything in `.github/pull_request_template.md`. In particular
  **How to deploy**: tick the applicable lines (code-only + which services to
  restart, dependencies, DB migration, one-off script, config/env change,
  post-deploy validation) or check **No deploy needed** for docs/tests/CI-only
  PRs. Missing or empty = review blocker. Applies to the PM's own PRs too.

## Docs that must stay current

- `docs/OPERATIONS.md` — when a PR adds/changes/removes env vars, run modes,
  log paths, deployment steps, CLI args, or API endpoints
- `docs/DB_SCHEMA.md` — when a PR changes DB tables/columns

## High-risk areas (PM does a manual deep-dive review)

- Trading logic and position sizing
- EMOS calibration
- Guardrail events / live-trading breakers
- DB schema migrations
- systemd units and deployment scripts

## Design

- Design specs: `docs/design/`
- Design system / tokens: the dashboard's existing components and theme

## Codebase navigation

- graphify: yes — invoke as `python -m graphify query "..."` (the bare
  `graphify` command is not on PATH; do not pip-install it).
  `graphify-out/graph.json` is committed, updated on pushes to
  `master` by `graphify-update.yml`, and rebuilt weekly with
  `--backend deepseek` (`DEEPSEEK_API_KEY`). PRs must not touch `graphify-out/`
  (CI guard). A local git hook rebuilds the graph on branch switch — stage
  files explicitly, never `git add -A`.

## Project-only skills

- `meteo-health-triage` — triaging a daily health report, bot log errors, or a
  "what's broken?" request against the synced production data.

## Reflection

- Metrics: `docs/reflection/metrics.jsonl`; proposals: `docs/reflection/proposals/`.
  Reviewer guidance: `docs/REFLECTION.md`.

## Known pitfalls

- Several past P0s were bugs in `src/scripts/daily_health_report.py`, not in the bot.
- Parallel agents have overwritten each other's PR bodies (#1375/#1376/#1363):
  re-read the body via the API after creating or editing a PR.
- GitHub honours a literal `[skip ci]` **anywhere** in a commit message,
  including a quoted bullet in the body — it silently suppresses every check
  (#1535). Never write that marker in a commit message on a PR branch.

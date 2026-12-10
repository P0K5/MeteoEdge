# MeteoEdge

## Project

Polymarket weather trading system. See `README.md` for what it does, `/docs`
for specifications (`docs/OPERATIONS.md`, `docs/DB_SCHEMA.md`) and
`/docs/design` for design specs.

## Team

This repo is developed by the **agent-team** plugin (shared across projects):
a Tech Lead PM, Designer, Mid and Junior developers, plus the governance,
board, dev-workflow, PR-review and reflection skills. The plugin is enabled in
`.claude/settings.json`.

- Start a planning or execution session as the PM: `/agent-team:pm`
  (e.g. then *"Execute epic #N"*).
- Process rules live in the plugin — never re-inline them here
  (`scripts/check_prompt_drift.sh` enforces this in CI).
- MeteoEdge-specific values and rules live in the team profile below.
  Project-only workflows live in `.claude/skills/` (`meteo-health-triage`).
- `agents/reviewer_prompt_deepseek.md` is the CI-consumed AI reviewer prompt —
  not an agent definition; agents never edit it.
- Continuous improvement: `/agent-team:reflect` (reviewer guide:
  `docs/REFLECTION.md`).

@.claude/team-profile.md

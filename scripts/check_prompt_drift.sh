#!/usr/bin/env bash
# =============================================================================
# check_prompt_drift.sh
#
# Drift guard for issue #748: the governance protocol, board-status mutation
# and graphify rules each exist in exactly one place. Since #1570 that place is
# the shared agent-team plugin, so this repo's prompt surface (CLAUDE.md,
# agents/, .claude/) must not re-inline them at all — project-specific values
# go in .claude/team-profile.md instead.
#
# Operational scripts, workflows, and docs/ are NOT prompt surface and are
# free to mention these strings.
#
# Usage: bash scripts/check_prompt_drift.sh   (from the repo root; CI runs it
# in the lint job)
# =============================================================================

set -euo pipefail

FAIL=0

prompt_surface() {
  ls CLAUDE.md 2>/dev/null
  # .claude/worktrees/ holds full checkouts of other branches — not this tree.
  find agents .claude -path .claude/worktrees -prune -o -name '*.md' -type f -print 2>/dev/null
}

check_only_in() {
  local pattern="$1" desc="$2"
  shift 2
  local allowed=("$@")

  local bad=""
  while IFS= read -r f; do
    grep -q -e "$pattern" "$f" || continue
    local ok=0
    for a in ${allowed[@]+"${allowed[@]}"}; do
      [ "$f" = "$a" ] && ok=1 && break
    done
    [ "$ok" -eq 1 ] || bad="$bad $f"
  done < <(prompt_surface)

  if [ -n "$bad" ]; then
    echo "DRIFT: $desc re-inlined in:$bad"
    echo "       Single source of truth: ${allowed[*]:-the agent-team plugin}"
    FAIL=1
  fi
}

# The GraphQL status mutation lives only in the plugin's board-status skill.
check_only_in "updateProjectV2ItemFieldValue"   "GraphQL status mutation"

# The mandatory status-transition table lives only in the plugin's governance skill.
check_only_in "Issue created and added to board"   "governance status-transition table"

# Graphify setup/rules live only in the plugin's codebase-nav skill.
check_only_in "pip install graphifyy"   "graphify setup rules"

if [ "$FAIL" -ne 0 ]; then
  echo ""
  echo "check_prompt_drift: FAILED — this text belongs to the agent-team plugin;"
  echo "reference the plugin skill instead, and keep project values in"
  echo ".claude/team-profile.md (see issues #748, #1570)."
  exit 1
fi

echo "check_prompt_drift: OK — no duplicated protocol content in the prompt surface."

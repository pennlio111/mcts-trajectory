#!/usr/bin/env bash
# Install this repo's skills into ~/.claude/skills so any repo picks them up.
#
# Re-runnable: run it again after pulling to refresh. The heavy, drift-prone
# parts (the CLI, the render template, the schema) are symlinked back here so
# they are never a stale copy. SKILL.md has to be a real file, because the
# plugin-only ${CLAUDE_PLUGIN_ROOT} is rewritten to the installed path.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SKILLS="$HOME/.claude/skills"
BACKUP="$HOME/.claude/.skills-backup"

install_mcts() {
  local dest="$SKILLS/mcts-trajectory"

  # Back up a previous non-symlinked install once, then take the directory over.
  if [ -d "$dest" ] && [ ! -L "$dest/scripts" ]; then
    mkdir -p "$BACKUP"
    mv "$dest" "$BACKUP/mcts-trajectory-$(date +%Y%m%d%H%M%S)"
  fi

  mkdir -p "$dest"
  ln -sfn "$REPO/scripts"   "$dest/scripts"
  ln -sfn "$REPO/templates" "$dest/templates"
  ln -sfn "$REPO/schema"    "$dest/schema"
  ln -sfn "$REPO/examples"  "$dest/examples"

  # As a user skill there is no CLAUDE_PLUGIN_ROOT; point the CLI at the
  # installed path instead, which reaches the repo through the symlink above.
  sed 's|${CLAUDE_PLUGIN_ROOT}|~/.claude/skills/mcts-trajectory|g' \
    "$REPO/skills/mcts-trajectory/SKILL.md" > "$dest/SKILL.md"

  echo "  mcts-trajectory     $dest  (scripts -> repo)"
}

mkdir -p "$SKILLS"
install_mcts
echo "  re-run after pulling:  $REPO/scripts/install_skills.sh"

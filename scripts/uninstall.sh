#!/usr/bin/env bash
#
# Remove DeepBridge.
#
#   ~/.deepbridge/scripts/uninstall.sh            # remove, keep credentials + sessions
#   ~/.deepbridge/scripts/uninstall.sh --purge    # remove everything
#
# Stops the proxy, restores Claude Code to the real Anthropic API, and removes the install
# directory and the `deepbridge` symlink.
#
# By default `data/` and `.env` are KEPT (moved aside to ~/.deepbridge.backup), because they
# hold your DeepSeek login, the logged-in browser profile and every resume mapping — losing
# those to a command you may have run to fix something is a bad trade. `--purge` deletes them.
set -euo pipefail

HOME_DIR="${DEEPBRIDGE_HOME:-$HOME/.deepbridge}"
BIN_DIR="${DEEPBRIDGE_BIN:-$HOME/.local/bin}"
BACKUP="$HOME_DIR.backup"
PURGE=0
[[ "${1:-}" == "--purge" ]] && PURGE=1

if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; N=$'\033[0m'
else
  B=""; G=""; Y=""; N=""
fi
say()  { printf '  %s\n' "$*"; }
ok()   { printf '  %sOK%s    %s\n' "$G" "$N" "$*"; }
warn() { printf '  %sWARN%s  %s\n' "$Y" "$N" "$*"; }

printf '\n  %sUninstalling DeepBridge%s\n' "$B" "$N"

if [[ ! -d "$HOME_DIR" ]]; then
  warn "nothing installed at $HOME_DIR"
  exit 0
fi

# Stop the proxy first, so the browser is closed cleanly rather than orphaned holding a lock
# on the profile we are about to move or delete.
if [[ -x "$HOME_DIR/bin/deepbridge" ]]; then
  "$HOME_DIR/bin/deepbridge" stop >/dev/null 2>&1 && ok "proxy stopped" || say "proxy not running"
  # Put Claude Code back on the real API — leaving it pointed at a proxy that no longer
  # exists would break every Claude Code session on this machine.
  if "$HOME_DIR/bin/deepbridge" off >/dev/null 2>&1; then
    ok "Claude Code restored to the Anthropic API"
  else
    warn "could not restore ~/.claude/settings.json — check ANTHROPIC_BASE_URL by hand"
  fi
fi

if (( PURGE )); then
  rm -rf "$HOME_DIR"
  ok "removed $HOME_DIR (including credentials and saved sessions)"
else
  rm -rf "$BACKUP"
  mkdir -p "$BACKUP"
  moved=0
  for keep in .env data; do
    if [[ -e "$HOME_DIR/$keep" ]]; then
      mv "$HOME_DIR/$keep" "$BACKUP/"
      moved=1
    fi
  done
  rm -rf "$HOME_DIR"
  if (( moved )); then
    ok "removed $HOME_DIR"
    say "your login, browser profile and saved sessions were kept in:"
    say "    $BACKUP"
    say "(delete it yourself, or re-install and move them back)"
  else
    rmdir "$BACKUP" 2>/dev/null || true
    ok "removed $HOME_DIR"
  fi
fi

if [[ -L "$BIN_DIR/deepbridge" ]]; then
  rm -f "$BIN_DIR/deepbridge"
  ok "removed $BIN_DIR/deepbridge"
fi

printf '\n  Done.\n\n'

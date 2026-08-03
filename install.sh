#!/usr/bin/env bash
#
# DeepBridge installer.
#
#   curl -fsSL https://deepbridge-releases.s3.ap-south-1.amazonaws.com/install.sh | bash
#
# Downloads the release tarball, builds a self-contained venv, fetches Chromium, and links
# `deepbridge` onto your PATH. Re-running it upgrades in place: the install directory is
# replaced but data/ (the logged-in browser profile, the resume database) and .env are
# carried across, so you never re-enter credentials or log in again.
#
# Environment overrides:
#   DEEPBRIDGE_VERSION    version to install (default: the latest release)
#   DEEPBRIDGE_BASE_URL   download base (default: the latest GitHub release; used by CI)
#   DEEPBRIDGE_HOME       install directory (default: ~/.deepbridge)
#   DEEPBRIDGE_BIN        symlink directory (default: ~/.local/bin)
#   PYTHON                interpreter to build the venv with (default: python3)
set -euo pipefail

# Where the published assets live. This is the one place the download host is defined — the
# regional S3 endpoint on purpose, since a bucket outside us-east-1 answers the bare
# <bucket>.s3.amazonaws.com host with a 301 until DNS propagates.
#
# CI builds and publishes a GitHub Release (so any contributor can verify a release came from
# the tagged commit), then mirrors the same assets here. Changing this one line is all it takes
# to move the download host later.
BASE_URL="${DEEPBRIDGE_BASE_URL:-https://deepbridge-releases.s3.ap-south-1.amazonaws.com}"
# Only used as a fallback to discover the latest version number.
REPO="${DEEPBRIDGE_REPO:-kenillakhani/deepbridge}"
HOME_DIR="${DEEPBRIDGE_HOME:-$HOME/.deepbridge}"
BIN_DIR="${DEEPBRIDGE_BIN:-$HOME/.local/bin}"
PY="${PYTHON:-python3}"
MIN_PY_MINOR=10

# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; R=$'\033[31m'; N=$'\033[0m'
else
  B=""; G=""; Y=""; R=""; N=""
fi
say()  { printf '  %s\n' "$*"; }
ok()   { printf '  %sOK%s    %s\n' "$G" "$N" "$*"; }
warn() { printf '  %sWARN%s  %s\n' "$Y" "$N" "$*"; }
die()  { printf '  %sFAIL%s  %s\n' "$R" "$N" "$*" >&2; exit 1; }
section() { printf '\n  %s%s%s\n' "$B" "$*" "$N"; }

cleanup() { [[ -n "${TMP:-}" && -d "${TMP:-}" ]] && rm -rf "$TMP"; }
trap cleanup EXIT

# `set -e` can abort mid-script with nothing printed — a silent failure is the worst possible
# outcome for an installer piped from curl, since the user has no log to inspect. Report the
# failing line explicitly.
on_error() {
  local code=$?
  printf '  %sFAIL%s  install aborted (line %s, exit %s)\n' "$R" "$N" "${BASH_LINENO[0]}" "$code" >&2
  printf '        re-run with: curl -fsSL %s/install.sh | bash -x\n' "$BASE_URL" >&2
  exit "$code"
}
trap on_error ERR

# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
section "Installing DeepBridge"

case "$(uname -s)" in
  Darwin|Linux) ;;
  *) die "unsupported platform: $(uname -s) (macOS and Linux only)" ;;
esac

command -v curl >/dev/null 2>&1 || die "curl is required"
command -v tar  >/dev/null 2>&1 || die "tar is required"

command -v "$PY" >/dev/null 2>&1 || die "$PY not found — install Python 3.${MIN_PY_MINOR}+ and re-run"
PY_MINOR="$("$PY" -c 'import sys; print(sys.version_info[1])')"
PY_MAJOR="$("$PY" -c 'import sys; print(sys.version_info[0])')"
if (( PY_MAJOR < 3 || (PY_MAJOR == 3 && PY_MINOR < MIN_PY_MINOR) )); then
  die "Python 3.${MIN_PY_MINOR}+ required (found $("$PY" -c 'import sys;print(sys.version.split()[0])'))"
fi
# A venv needs the stdlib venv module, which some distro pythons ship separately.
"$PY" -c 'import venv' 2>/dev/null || die "the venv module is missing (Debian/Ubuntu: apt install python3-venv)"
ok "python $("$PY" -c 'import sys;print(sys.version.split()[0])')"

# ---------------------------------------------------------------------------
# Resolve version and download
# ---------------------------------------------------------------------------
VERSION="${DEEPBRIDGE_VERSION:-}"
if [[ -z "$VERSION" ]]; then
  # A local test bucket publishes a VERSION file; a GitHub release does not, so fall back to
  # asking the API for the latest tag. Both paths are supported so CI can install from a
  # locally served tarball without a network round-trip to GitHub.
  VERSION="$(curl -fsSL "$BASE_URL/VERSION" 2>/dev/null | tr -d '[:space:]' || true)"
fi
if [[ -z "$VERSION" ]]; then
  # Bounded: without a timeout this call can hang for over a minute on a network that
  # blackholes the connection, and the user sees no output at all while it does.
  VERSION="$(curl -fsSL --max-time 15 \
    "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null \
    | sed -n 's/.*"tag_name": *"v\{0,1\}\([^"]*\)".*/\1/p' | head -1 || true)"
fi
[[ -n "$VERSION" ]] || die "could not determine the latest version (set DEEPBRIDGE_VERSION=x.y.z)"
say "version    $VERSION"

TMP="$(mktemp -d)"
TARBALL="deepbridge-${VERSION}.tar.gz"
say "downloading $BASE_URL/$TARBALL"
curl -fsSL "$BASE_URL/$TARBALL" -o "$TMP/$TARBALL" \
  || die "download failed: $BASE_URL/$TARBALL"

# Verify the checksum when one is published; a truncated download otherwise fails much later
# and far more confusingly.
if curl -fsSL "$BASE_URL/${TARBALL}.sha256" -o "$TMP/sum" 2>/dev/null; then
  expected="$(awk '{print $1}' "$TMP/sum")"
  if command -v shasum >/dev/null 2>&1; then
    actual="$(shasum -a 256 "$TMP/$TARBALL" | awk '{print $1}')"
  else
    actual="$(sha256sum "$TMP/$TARBALL" | awk '{print $1}')"
  fi
  [[ "$expected" == "$actual" ]] || die "checksum mismatch (expected $expected, got $actual)"
  ok "checksum verified"
else
  warn "no published checksum — skipping verification"
fi

mkdir -p "$TMP/unpacked"
tar -xzf "$TMP/$TARBALL" -C "$TMP/unpacked"
SRC="$(find "$TMP/unpacked" -maxdepth 1 -mindepth 1 -type d | head -1)"
[[ -n "$SRC" && -f "$SRC/scripts/proxy_server.py" ]] || die "the tarball does not look like DeepBridge"
ok "downloaded and unpacked"

# ---------------------------------------------------------------------------
# Install, preserving user state
# ---------------------------------------------------------------------------
UPGRADE=0
if [[ -d "$HOME_DIR" ]]; then
  UPGRADE=1
  section "Upgrading existing install"
  # Stop a running proxy first: swapping the source out from under it would leave a live
  # process running code that no longer exists on disk.
  if [[ -x "$HOME_DIR/bin/deepbridge" ]]; then
    "$HOME_DIR/bin/deepbridge" stop >/dev/null 2>&1 || true
  fi
  PRESERVE="$TMP/preserve"
  mkdir -p "$PRESERVE"
  # data/ holds the logged-in browser profile and the resume database; .env holds credentials.
  for keep in data .env; do
    [[ -e "$HOME_DIR/$keep" ]] && mv "$HOME_DIR/$keep" "$PRESERVE/" || true
  done
  rm -rf "$HOME_DIR.old"
  mv "$HOME_DIR" "$HOME_DIR.old"
fi

mkdir -p "$(dirname "$HOME_DIR")"
mv "$SRC" "$HOME_DIR"

if (( UPGRADE )); then
  for keep in data .env; do
    # ${HOME_DIR:?} aborts if the variable is somehow empty, rather than expanding to "/"
    # and running rm -rf on the filesystem root.
    [[ -e "$TMP/preserve/$keep" ]] \
      && rm -rf "${HOME_DIR:?}/$keep" \
      && mv "$TMP/preserve/$keep" "$HOME_DIR/" || true
  done
  ok "carried over your credentials, browser profile and saved sessions"
  rm -rf "$HOME_DIR.old"
fi

echo "$VERSION" > "$HOME_DIR/VERSION"
chmod +x "$HOME_DIR/bin/deepbridge" "$HOME_DIR/scripts/setup.sh" 2>/dev/null || true

# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------
section "Installing dependencies"
say "this builds a private venv in $HOME_DIR/.venv (a minute or two)"
PYTHON="$PY" "$HOME_DIR/scripts/setup.sh" >"$TMP/setup.log" 2>&1 || {
  tail -25 "$TMP/setup.log" | sed 's/^/      /'
  die "dependency install failed (full log: $TMP/setup.log)"
}
ok "dependencies installed"
ok "Chromium installed"

# ---------------------------------------------------------------------------
# Link onto PATH
# ---------------------------------------------------------------------------
mkdir -p "$BIN_DIR"
ln -sf "$HOME_DIR/bin/deepbridge" "$BIN_DIR/deepbridge"
ok "linked $BIN_DIR/deepbridge"

ON_PATH=0
case ":$PATH:" in *":$BIN_DIR:"*) ON_PATH=1 ;; esac

section "Done"
if (( UPGRADE )); then
  say "DeepBridge $VERSION installed. Your login and saved sessions were kept."
  say ""
  say "  deepbridge start          # run the proxy"
  say "  deepbridge                # open Claude Code on DeepSeek"
else
  say "DeepBridge $VERSION installed."
  say ""
  say "  1.  deepbridge setup      # enter your DeepSeek web login (once)"
  say "  2.  deepbridge start      # run the proxy in the background"
  say "  3.  deepbridge            # open Claude Code on DeepSeek"
  say ""
  say "A plain \`claude\` keeps using Anthropic — both can run at the same time."
fi

if (( ! ON_PATH )); then
  echo
  warn "$BIN_DIR is not on your PATH. Add it:"
  shell_rc="$HOME/.bashrc"
  case "${SHELL:-}" in */zsh) shell_rc="$HOME/.zshrc" ;; esac
  say "    echo 'export PATH=\"$BIN_DIR:\$PATH\"' >> $shell_rc && exec \$SHELL"
  say ""
  say "  or use the full path: $HOME_DIR/bin/deepbridge"
fi
echo

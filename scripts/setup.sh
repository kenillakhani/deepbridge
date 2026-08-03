#!/usr/bin/env bash
#
# Create (or recreate) the project virtualenv.
#
# WHY THIS EXISTS: a Python venv is not relocatable. `python -m venv` bakes absolute
# paths into pyvenv.cfg and into the shebang of every console script (pip, pytest,
# playwright, ...). Renaming or moving the project directory therefore breaks the venv:
#
#   zsh: .../.venv/bin/playwright: bad interpreter:
#        /old/path/.venv/bin/python3: no such file or directory
#
# Rewriting those shebangs by hand appears to fix it, but the same break returns on the
# next move and on anything that regenerates a script. Rebuilding is the real fix, so this
# script makes it a single reproducible command.
#
# Safe to run repeatedly. Nothing important lives inside .venv:
#   - the logged-in DeepSeek browser profile is in data/browser_profile
#   - Playwright's Chromium is cached in ~/Library/Caches/ms-playwright (Linux: ~/.cache)
# so recreating the venv does NOT require logging in again or re-downloading the browser.
#
# Usage:
#   ./scripts/setup.sh            # create if missing, otherwise verify
#   ./scripts/setup.sh --force    # delete and rebuild from scratch
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"
VENV="$ROOT/.venv"
PY="${PYTHON:-python3}"

force=0
[[ "${1:-}" == "--force" || "${1:-}" == "-f" ]] && force=1

# Console scripts whose shebang points at a python OTHER than this venv's. That is exactly
# the "bad interpreter" failure, and it is what a moved or renamed venv looks like.
#
# Compares RESOLVED paths. On macOS /tmp is a symlink to /private/tmp, so a venv created under
# /tmp records `#!/private/tmp/.../python` while $VENV is still the /tmp spelling. Comparing
# the raw strings reported a perfectly healthy venv as broken — which failed CI on macOS while
# the install itself was fine.
stale_shebangs() {
  local real_venv
  real_venv="$(cd "$VENV" 2>/dev/null && pwd -P || echo "$VENV")"
  grep -rI "^#!" "$VENV/bin" 2>/dev/null \
    | grep "bin/python" \
    | grep -v -e ":#!$VENV/" -e ":#!$real_venv/" || true
}

# A venv is stale if its interpreter is gone or its scripts point elsewhere.
venv_is_stale() {
  [[ -x "$VENV/bin/python" ]] || return 0
  "$VENV/bin/python" -c 'pass' >/dev/null 2>&1 || return 0
  [[ -n "$(stale_shebangs)" ]] && return 0
  return 1
}

if [[ -d "$VENV" ]] && (( force == 0 )); then
  if venv_is_stale; then
    echo "  .venv looks stale (its recorded paths do not match $ROOT)."
    echo "  Rebuilding — a venv cannot be moved or renamed."
    force=1
  else
    echo "  .venv already present and consistent."
  fi
fi

if (( force == 1 )); then
  echo "  Removing $VENV ..."
  rm -rf "$VENV"
fi

if [[ ! -d "$VENV" ]]; then
  echo "  Creating venv with $($PY --version) ..."
  "$PY" -m venv "$VENV"
fi

echo "  Installing dependencies ..."
"$VENV/bin/python" -m pip install --upgrade pip --quiet
"$VENV/bin/python" -m pip install -r "$ROOT/requirements.txt" --quiet

# Dev tools (pytest, pyflakes) only when this file is present. It is deliberately excluded
# from the release tarball, so a git checkout gets them and a user's install does not — the
# one condition that distinguishes "working on DeepBridge" from "running it".
if [[ -f "$ROOT/requirements-dev.txt" ]]; then
  echo "  Installing dev dependencies (checkout detected) ..."
  "$VENV/bin/python" -m pip install -r "$ROOT/requirements-dev.txt" --quiet
fi

echo "  Ensuring Chromium is installed for Playwright ..."
"$VENV/bin/python" -m playwright install chromium

echo
echo "  Verifying ..."
DEV_EXPECTED=0
[[ -f "$ROOT/requirements-dev.txt" ]] && DEV_EXPECTED=1
DEV_EXPECTED=$DEV_EXPECTED "$VENV/bin/python" - <<'PYEOF'
import importlib, os, sys

# Runtime dependencies: required in every install.
required = [("curl_cffi", "curl_cffi"), ("playwright", "playwright"),
            ("flask", "flask"), ("waitress", "waitress"),
            ("pydantic", "pydantic"), ("dotenv", "python-dotenv"),
            ("requests", "requests")]

# Dev dependencies are checked ONLY in a checkout. A released tarball ships no
# requirements-dev.txt, so demanding pytest there failed the install for every user —
# the verifier has to assert what was actually asked for, not a fixed list.
if os.environ.get("DEV_EXPECTED") == "1":
    required += [("pytest", "pytest"), ("pyflakes", "pyflakes")]

missing = []
for mod, label in required:
    try:
        importlib.import_module(mod)
    except ImportError:
        missing.append(label)
if missing:
    print("    MISSING:", ", ".join(missing))
    sys.exit(1)
import curl_cffi
from curl_cffi.requests import Session
# Streaming needs the modern API; a downgrade would silently revert to buffering.
assert hasattr(Session, "request"), "curl_cffi API mismatch"
print(f"    curl_cffi {curl_cffi.__version__} (streaming API present)")
print(f"    python    {sys.version.split()[0]}")
PYEOF

# The console scripts must point at THIS venv, or we have reintroduced the original bug.
bad="$(stale_shebangs)"
if [[ -n "$bad" ]]; then
  echo "    WARNING: console scripts point outside $VENV:"
  echo "$bad" | sed 's/^/      /'
  exit 1
fi
echo "    console scripts all point at $VENV ✓"

echo
echo "  Done. Activate with:"
echo "      source .venv/bin/activate"
echo "  Then run:"
echo "      PYTHONPATH=. python -m pytest tests/ -q"
echo "      PYTHONPATH=. python scripts/proxy_server.py"

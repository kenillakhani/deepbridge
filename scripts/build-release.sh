#!/usr/bin/env bash
#
# Build a release tarball (and checksum) for a GitHub Release.
#
#   ./scripts/build-release.sh              # build dist/deepbridge-<VERSION>.tar.gz
#   ./scripts/build-release.sh 1.2.0        # set the version, then build
#
# Normally you do NOT run this by hand: .github/workflows/deploy.yml runs it on a tag push and
# attaches the output to the Release. It is here so a release is reproducible locally and so
# CI has nothing bespoke in it.
#
# The tarball is SOURCE ONLY. It deliberately excludes .venv (a venv hardcodes absolute paths
# and cannot be relocated — install.sh builds a fresh one), data/ (the logged-in browser
# profile, the resume database, debug dumps) and .env (credentials). Shipping any of those
# would either break on the target machine or leak the maintainer's own session, so the build
# FAILS rather than publish them.
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"

# The version comes from the git tag, never from a file in the repo.
#
# There used to be a checked-in VERSION file, and it was a trap: build-release.sh wrote it
# inside the CI runner so the tarball was right, but that change was never committed back —
# so the repo's copy only matched the latest release if someone remembered to edit it by hand.
# Deriving it means there is nothing to keep in sync and nothing to forget.
#
# Resolution order: explicit argument (CI passes the tag) > the current tag > the most recent
# tag plus a -dev suffix, so a local build off an untagged commit is obviously not a release.
if [[ -n "${1:-}" ]]; then
  VERSION="${1#v}"
elif VERSION="$(git describe --tags --exact-match 2>/dev/null)"; then
  VERSION="${VERSION#v}"
elif LAST="$(git describe --tags --abbrev=0 2>/dev/null)"; then
  VERSION="${LAST#v}-dev.$(git rev-parse --short HEAD)"
else
  VERSION="0.0.0-dev.$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
fi
[[ -n "$VERSION" ]] || { echo "  could not determine a version" >&2; exit 1; }

NAME="deepbridge-$VERSION"
DIST="$ROOT/dist"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

echo
echo "  Building $NAME"

mkdir -p "$STAGE/$NAME"

# Copy the tracked source. Using git when available guarantees the tarball matches the
# repository rather than whatever untracked scratch files happen to be lying around.
if git -C "$ROOT" rev-parse --git-dir >/dev/null 2>&1; then
  git -C "$ROOT" ls-files -z \
    | tar --null -T - -cf - 2>/dev/null \
    | tar -xf - -C "$STAGE/$NAME"
else
  echo "  (not a git checkout — copying with excludes)"
  tar -cf - \
    --exclude='.venv' --exclude='data' --exclude='.env' --exclude='dist' \
    --exclude='__pycache__' --exclude='*.pyc' --exclude='.git' \
    -C "$ROOT" . | tar -xf - -C "$STAGE/$NAME"
fi

# The tarball carries a VERSION file so the installed copy can report itself
# (`deepbridge version`). Generated from the resolved version, never read from the repo.
printf '%s' "$VERSION" > "$STAGE/$NAME/VERSION"

# Belt and braces: never ship secrets, a non-relocatable venv, or local state.
rm -rf "$STAGE/$NAME/.venv" "$STAGE/$NAME/data" "$STAGE/$NAME/dist" \
       "$STAGE/$NAME/.env" "$STAGE/$NAME/research" 2>/dev/null || true

# Dev-only dependencies (pytest, pyflakes) must not reach a user's install. Removed here
# rather than via a tar --exclude because the git-checkout path stages with `git ls-files`,
# which ignores those excludes — the file is tracked, so it would ship.
# setup.sh installs requirements-dev.txt only when present, so its absence is what makes an
# installed release runtime-only.
rm -f "$STAGE/$NAME/requirements-dev.txt" 2>/dev/null || true
find "$STAGE/$NAME" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
find "$STAGE/$NAME" -name '*.pyc' -delete 2>/dev/null || true

# data/ must exist at runtime (the store and browser profile live there).
mkdir -p "$STAGE/$NAME/data"
cat > "$STAGE/$NAME/data/.gitkeep" <<'EOF'
Runtime state lives here: conversations.db (resume mappings), browser_profile
(the logged-in Chromium profile), run/ (pid + log), debug/ (optional dumps).
EOF

chmod +x "$STAGE/$NAME/bin/deepbridge" "$STAGE/$NAME/scripts/setup.sh" \
         "$STAGE/$NAME/scripts/build-release.sh" \
         "$STAGE/$NAME/scripts/uninstall.sh" 2>/dev/null || true

# Sanity-check the payload before publishing it.
for required in bin/deepbridge scripts/proxy_server.py scripts/setup.sh requirements.txt \
                src/deepbridge/cli/main.py; do
  [[ -e "$STAGE/$NAME/$required" ]] || { echo "  missing from tarball: $required" >&2; exit 1; }
done
for forbidden in .env .venv requirements-dev.txt; do
  [[ ! -e "$STAGE/$NAME/$forbidden" ]] || { echo "  MUST NOT ship: $forbidden" >&2; exit 1; }
done

mkdir -p "$DIST"
TARBALL="$DIST/$NAME.tar.gz"
tar -czf "$TARBALL" -C "$STAGE" "$NAME"

if command -v shasum >/dev/null 2>&1; then
  (cd "$DIST" && shasum -a 256 "$NAME.tar.gz" > "$NAME.tar.gz.sha256")
else
  (cd "$DIST" && sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256")
fi

SIZE="$(du -h "$TARBALL" | awk '{print $1}')"
echo "  wrote  $TARBALL  ($SIZE)"
echo "  wrote  $TARBALL.sha256"
echo
echo "  Release it:"
echo "    git tag v$VERSION && git push origin v$VERSION"
echo
echo "  CI then publishes the Release and users install with:"
echo "    curl -fsSL https://deepbridge-releases.s3.ap-south-1.amazonaws.com/install.sh | bash"
echo

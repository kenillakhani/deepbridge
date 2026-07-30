#!/usr/bin/env bash
#
# Build a release tarball (and checksum) ready to upload to S3.
#
#   ./scripts/release.sh              # build dist/deepbridge-<VERSION>.tar.gz
#   ./scripts/release.sh 1.2.0        # set the version, then build
#
# The tarball is SOURCE ONLY. It deliberately excludes .venv (a venv hardcodes absolute
# paths and cannot be relocated — install.sh builds a fresh one), data/ (the logged-in
# browser profile, the resume database, debug dumps) and .env (credentials). Shipping any of
# those would either break on the target machine or leak the maintainer's own session.
#
# Upload (example):
#   aws s3 cp dist/deepbridge-1.2.0.tar.gz         s3://BUCKET/ --acl public-read
#   aws s3 cp dist/deepbridge-1.2.0.tar.gz.sha256  s3://BUCKET/ --acl public-read
#   aws s3 cp install.sh                            s3://BUCKET/ --acl public-read
#   printf '1.2.0' | aws s3 cp - s3://BUCKET/VERSION --acl public-read
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"

if [[ -n "${1:-}" ]]; then
  echo "$1" > VERSION
fi
VERSION="$(tr -d '[:space:]' < VERSION)"
[[ -n "$VERSION" ]] || { echo "  VERSION is empty" >&2; exit 1; }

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
  # VERSION may be modified-but-uncommitted; make sure the staged copy is current.
  cp "$ROOT/VERSION" "$STAGE/$NAME/VERSION"
else
  echo "  (not a git checkout — copying with excludes)"
  tar -cf - \
    --exclude='.venv' --exclude='data' --exclude='.env' --exclude='dist' \
    --exclude='__pycache__' --exclude='*.pyc' --exclude='.git' \
    -C "$ROOT" . | tar -xf - -C "$STAGE/$NAME"
fi

# Belt and braces: never ship secrets, a non-relocatable venv, or local state.
rm -rf "$STAGE/$NAME/.venv" "$STAGE/$NAME/data" "$STAGE/$NAME/dist" \
       "$STAGE/$NAME/.env" "$STAGE/$NAME/research" 2>/dev/null || true
find "$STAGE/$NAME" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
find "$STAGE/$NAME" -name '*.pyc' -delete 2>/dev/null || true

# data/ must exist at runtime (the store and browser profile live there).
mkdir -p "$STAGE/$NAME/data"
cat > "$STAGE/$NAME/data/.gitkeep" <<'EOF'
Runtime state lives here: conversations.db (resume mappings), browser_profile
(the logged-in Chromium profile), run/ (pid + log), debug/ (optional dumps).
EOF

chmod +x "$STAGE/$NAME/bin/deepbridge" "$STAGE/$NAME/scripts/setup.sh" \
         "$STAGE/$NAME/scripts/release.sh" 2>/dev/null || true

# Sanity-check the payload before publishing it.
for required in bin/deepbridge scripts/proxy_server.py scripts/setup.sh requirements.txt \
                src/deepbridge/cli/main.py; do
  [[ -e "$STAGE/$NAME/$required" ]] || { echo "  missing from tarball: $required" >&2; exit 1; }
done
for forbidden in .env .venv; do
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
echo "  Upload:"
echo "    aws s3 cp $TARBALL         s3://\$BUCKET/ --acl public-read"
echo "    aws s3 cp $TARBALL.sha256  s3://\$BUCKET/ --acl public-read"
echo "    aws s3 cp install.sh       s3://\$BUCKET/ --acl public-read"
echo "    printf '$VERSION' | aws s3 cp - s3://\$BUCKET/VERSION --acl public-read"
echo
echo "  Users then run:"
echo "    curl -fsSL https://\$BUCKET/install.sh | bash"
echo

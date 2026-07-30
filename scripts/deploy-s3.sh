#!/usr/bin/env bash
#
# Publish a DeepBridge release to S3.
#
#   ./scripts/deploy-s3.sh                 # publish the current VERSION
#   ./scripts/deploy-s3.sh 1.0.1           # set the version, build, publish
#   ./scripts/deploy-s3.sh --dry-run       # show what would happen
#
# Idempotent: creates the bucket and its public-read policy only if missing, then uploads.
# Safe to re-run for every release.
#
# Env overrides:
#   BUCKET   bucket name          (default deepbridge-releases)
#   REGION   AWS region           (default ap-south-1)
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"

BUCKET="${BUCKET:-deepbridge-releases}"
REGION="${REGION:-ap-south-1}"
DRY=0

args=()
for a in "$@"; do
  case "$a" in
    --dry-run|-n) DRY=1 ;;
    *) args+=("$a") ;;
  esac
done
[[ ${#args[@]} -gt 0 ]] && echo "${args[0]}" > VERSION

VERSION="$(tr -d '[:space:]' < VERSION)"
TARBALL="deepbridge-${VERSION}.tar.gz"
# Regional endpoint: a bucket outside us-east-1 is only reachable at the bare
# <bucket>.s3.amazonaws.com host after DNS propagation, and returns a 301 with a
# PermanentRedirect until then. The regional form works immediately.
PUBLIC_URL="https://${BUCKET}.s3.${REGION}.amazonaws.com"

if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; R=$'\033[31m'; N=$'\033[0m'
else B=""; G=""; Y=""; R=""; N=""; fi
say()  { printf '  %s\n' "$*"; }
ok()   { printf '  %sOK%s    %s\n' "$G" "$N" "$*"; }
warn() { printf '  %sWARN%s  %s\n' "$Y" "$N" "$*"; }
die()  { printf '  %sFAIL%s  %s\n' "$R" "$N" "$*" >&2; exit 1; }
sect() { printf '\n  %s%s%s\n' "$B" "$*" "$N"; }

run() {
  if (( DRY )); then printf '  would run: %s\n' "$*"; else "$@"; fi
}

sect "Publishing DeepBridge $VERSION"
say "bucket   s3://$BUCKET  ($REGION)"
say "url      $PUBLIC_URL"
(( DRY )) && warn "dry run — nothing will be created or uploaded"

# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
command -v aws >/dev/null 2>&1 || die "aws CLI not found (brew install awscli)"

IDENTITY="$(aws sts get-caller-identity --output json 2>&1)" || {
  printf '  %sFAIL%s  not authenticated to AWS\n' "$R" "$N" >&2
  printf '        run:  aws login      (or: aws sso login --profile <name>)\n' >&2
  printf '        then re-run this script\n' >&2
  exit 1
}
ACCOUNT="$(printf '%s' "$IDENTITY" | python3 -c 'import json,sys;print(json.load(sys.stdin)["Account"])')"
ok "authenticated (account $ACCOUNT)"

# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------
sect "Building the release"
if (( DRY )); then
  say "would run: ./scripts/release.sh $VERSION"
else
  ./scripts/release.sh "$VERSION" >/dev/null || die "release build failed"
fi
[[ -f "dist/$TARBALL" ]] || (( DRY )) || die "dist/$TARBALL was not produced"
(( DRY )) || ok "dist/$TARBALL ($(du -h "dist/$TARBALL" | awk '{print $1}'))"

# The installer must point at the bucket we are publishing to, or users download from a
# placeholder host that does not exist.
if ! grep -q "$BUCKET" install.sh; then
  die "install.sh does not reference $BUCKET — update its BASE_URL default first"
fi
ok "install.sh points at $BUCKET"

# ---------------------------------------------------------------------------
# Bucket
# ---------------------------------------------------------------------------
sect "Bucket"
if aws s3api head-bucket --bucket "$BUCKET" >/dev/null 2>&1; then
  ok "s3://$BUCKET already exists"
else
  say "creating s3://$BUCKET in $REGION"
  if (( DRY )); then
    say "would run: aws s3api create-bucket ..."
  else
    # us-east-1 rejects a LocationConstraint; every other region requires one.
    if [[ "$REGION" == "us-east-1" ]]; then
      aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" >/dev/null \
        || die "could not create the bucket (name may be taken globally — set BUCKET=...)"
    else
      aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" \
        --create-bucket-configuration "LocationConstraint=$REGION" >/dev/null \
        || die "could not create the bucket (name may be taken globally — set BUCKET=...)"
    fi
    ok "created"
  fi
fi

# ---------------------------------------------------------------------------
# Public read access
# ---------------------------------------------------------------------------
sect "Public read access"
# Block Public Access is ON by default and silently overrides any bucket policy, so it must be
# cleared before the policy will take effect. Only the two public-*policy* blocks are
# disabled; ACL blocking stays on, since we grant access by policy and never by ACL.
run aws s3api put-public-access-block --bucket "$BUCKET" \
  --public-access-block-configuration \
  "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=false,RestrictPublicBuckets=false"
ok "public policies permitted (ACLs still blocked)"

POLICY=$(cat <<JSON
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "PublicReadForInstaller",
      "Effect": "Allow",
      "Principal": "*",
      "Action": "s3:GetObject",
      "Resource": "arn:aws:s3:::${BUCKET}/*"
    }
  ]
}
JSON
)
if (( DRY )); then
  say "would apply this bucket policy:"
  printf '%s\n' "$POLICY" | sed 's/^/      /'
else
  printf '%s' "$POLICY" > /tmp/deepbridge-bucket-policy.json
  aws s3api put-bucket-policy --bucket "$BUCKET" \
    --policy file:///tmp/deepbridge-bucket-policy.json \
    || die "could not apply the bucket policy"
  rm -f /tmp/deepbridge-bucket-policy.json
  ok "read-only policy applied (s3:GetObject for everyone)"
fi

# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------
sect "Uploading"
# No --acl: ACLs are disabled on buckets created since April 2023 (ObjectOwnership defaults to
# BucketOwnerEnforced), and passing one fails the upload. The bucket policy grants the access.
run aws s3 cp "dist/$TARBALL"          "s3://$BUCKET/$TARBALL"          --no-progress
run aws s3 cp "dist/$TARBALL.sha256"   "s3://$BUCKET/$TARBALL.sha256"   --no-progress
# install.sh is fetched by curl and executed, so it must never be served from cache after an
# update; the tarballs are immutable per version and can cache freely.
run aws s3 cp install.sh "s3://$BUCKET/install.sh" --no-progress \
  --content-type "text/x-shellscript" --cache-control "no-cache, max-age=0"

if (( DRY )); then
  say "would write s3://$BUCKET/VERSION = $VERSION"
else
  printf '%s' "$VERSION" > /tmp/deepbridge-version
  aws s3 cp /tmp/deepbridge-version "s3://$BUCKET/VERSION" --no-progress \
    --content-type "text/plain" --cache-control "no-cache, max-age=0"
  rm -f /tmp/deepbridge-version
fi
ok "uploaded"

# ---------------------------------------------------------------------------
# Verify as an anonymous user would
# ---------------------------------------------------------------------------
if (( ! DRY )); then
  sect "Verifying public access"
  fail=0
  for path in "VERSION" "install.sh" "$TARBALL"; do
    code="$(curl -fsS -o /dev/null -w '%{http_code}' "$PUBLIC_URL/$path" 2>/dev/null || echo "ERR")"
    if [[ "$code" == "200" ]]; then
      ok "GET /$path -> 200"
    else
      warn "GET /$path -> $code"
      fail=1
    fi
  done
  remote_version="$(curl -fsSL "$PUBLIC_URL/VERSION" 2>/dev/null || true)"
  [[ "$remote_version" == "$VERSION" ]] && ok "VERSION serves $VERSION" \
    || warn "VERSION served '$remote_version' (expected '$VERSION')"
  (( fail )) && warn "public reads failed — the policy may take a few seconds to propagate"
fi

sect "Done"
say "Users install with:"
printf '\n      curl -fsSL %s/install.sh | bash\n\n' "$PUBLIC_URL"
say "Then:  deepbridge setup && deepbridge start"
echo

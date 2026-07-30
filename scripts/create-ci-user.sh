#!/usr/bin/env bash
#
# Create the IAM user that GitHub Actions uses to publish releases, and print its keys.
#
#   ./scripts/create-ci-user.sh
#
# Run this ONCE, as a maintainer. It prints an access key pair — the secret is shown only at
# creation time and cannot be retrieved again, so copy it straight into GitHub.
#
# WHY A DEDICATED USER: these keys live in a public repository's CI. Reusing your own admin
# credentials would mean a workflow compromise costs you the whole AWS account. This user can
# do exactly one thing — write objects into the release bucket — so the worst case is someone
# overwriting release artifacts you can rebuild from a tag.
#
# It deliberately CANNOT: read the bucket policy, delete the bucket, list other buckets,
# touch any other service, or create more users.
set -euo pipefail

BUCKET="${BUCKET:-deepbridge-releases}"
USER_NAME="${CI_USER:-deepbridge-ci}"
POLICY_NAME="deepbridge-release-publish"

if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; R=$'\033[31m'; N=$'\033[0m'
else B=""; G=""; Y=""; R=""; N=""; fi
say()  { printf '  %s\n' "$*"; }
ok()   { printf '  %sOK%s    %s\n' "$G" "$N" "$*"; }
warn() { printf '  %sWARN%s  %s\n' "$Y" "$N" "$*"; }
die()  { printf '  %sFAIL%s  %s\n' "$R" "$N" "$*" >&2; exit 1; }
sect() { printf '\n  %s%s%s\n' "$B" "$*" "$N"; }

command -v aws >/dev/null 2>&1 || die "aws CLI not found"
aws sts get-caller-identity >/dev/null 2>&1 \
  || die "not authenticated to AWS — run: aws login"

sect "Creating the CI publisher"
say "user     $USER_NAME"
say "bucket   s3://$BUCKET"

# 1. The user itself.
if aws iam get-user --user-name "$USER_NAME" >/dev/null 2>&1; then
  ok "user already exists"
else
  aws iam create-user --user-name "$USER_NAME" \
    --tags "Key=purpose,Value=deepbridge-release-publishing" >/dev/null \
    || die "could not create the user (does your account allow IAM changes?)"
  ok "user created"
fi

# 2. Least-privilege policy: put objects in this bucket, nothing else.
#    s3:PutObject alone is enough for `aws s3 cp`. ListBucket is included only so a failed
#    upload reports a clear error instead of an opaque 403.
POLICY=$(cat <<JSON
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "PublishReleaseAssets",
      "Effect": "Allow",
      "Action": ["s3:PutObject"],
      "Resource": "arn:aws:s3:::${BUCKET}/*"
    },
    {
      "Sid": "ListForClearErrors",
      "Effect": "Allow",
      "Action": ["s3:ListBucket"],
      "Resource": "arn:aws:s3:::${BUCKET}"
    }
  ]
}
JSON
)
printf '%s' "$POLICY" > /tmp/deepbridge-ci-policy.json
aws iam put-user-policy --user-name "$USER_NAME" \
  --policy-name "$POLICY_NAME" \
  --policy-document file:///tmp/deepbridge-ci-policy.json \
  || die "could not attach the policy"
rm -f /tmp/deepbridge-ci-policy.json
ok "policy attached (s3:PutObject on $BUCKET only)"

# 3. Access key. AWS allows two per user; refuse to silently create a third.
EXISTING="$(aws iam list-access-keys --user-name "$USER_NAME" \
  --query 'AccessKeyMetadata[].AccessKeyId' --output text 2>/dev/null || true)"
if [[ -n "$EXISTING" ]]; then
  warn "this user already has key(s): $EXISTING"
  say "AWS never shows a secret twice, so an existing key cannot be recovered."
  say "To rotate, delete the old one first:"
  for k in $EXISTING; do say "    aws iam delete-access-key --user-name $USER_NAME --access-key-id $k"; done
  exit 1
fi

KEY_JSON="$(aws iam create-access-key --user-name "$USER_NAME" --output json)"
KEY_ID="$(printf '%s' "$KEY_JSON" | python3 -c 'import json,sys;print(json.load(sys.stdin)["AccessKey"]["AccessKeyId"])')"
SECRET="$(printf '%s' "$KEY_JSON" | python3 -c 'import json,sys;print(json.load(sys.stdin)["AccessKey"]["SecretAccessKey"])')"
ok "access key created"

sect "Add these as GitHub repository secrets"
say "Settings -> Secrets and variables -> Actions -> New repository secret"
echo
printf '      %sAWS_ACCESS_KEY_ID%s\n      %s\n\n' "$B" "$N" "$KEY_ID"
printf '      %sAWS_SECRET_ACCESS_KEY%s\n      %s\n\n' "$B" "$N" "$SECRET"
warn "the secret above is shown ONCE — copy it now"
say "if you lose it, delete the key and re-run this script"

sect "Or with the gh CLI"
say "gh secret set AWS_ACCESS_KEY_ID --body '$KEY_ID'"
say "gh secret set AWS_SECRET_ACCESS_KEY --body '<the secret above>'"
echo

#!/usr/bin/env bash
# Fetch the npm token from Secrets Manager and configure npm with it.
#
# npm does not read NPM_TOKEN. This writes //registry.npmjs.org/:_authToken
# into the user ~/.npmrc (never a repo .npmrc, which would override it).
#
# Must be sourced after assume-npm-ci-role.sh:
#   source scripts/ci/export-npm-token-from-secrets.sh
#
# Requires AWS credentials and aws + jq.
#
# Optional:
#   NPM_TOKEN_SECRET_ID     Default npm/access_token
#   AWS_DEFAULT_REGION      Default us-east-1
#   NPM_CONFIG_USERCONFIG   Override the user npmrc path
set -euo pipefail

if ! command -v aws >/dev/null 2>&1; then
  echo "error: aws CLI not found" >&2
  return 1 2>/dev/null || exit 1
fi
if ! command -v jq >/dev/null 2>&1; then
  echo "error: jq not found" >&2
  return 1 2>/dev/null || exit 1
fi

export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-east-1}"
NPM_TOKEN_SECRET_ID="${NPM_TOKEN_SECRET_ID:-npm/access_token}"

# Avoid printing the token (do not enable set -x around this).
export NPM_TOKEN
NPM_TOKEN="$(aws secretsmanager get-secret-value \
  --secret-id "${NPM_TOKEN_SECRET_ID}" \
  --query SecretString \
  --output text | jq -r .NPM_TOKEN)"

if [[ -z "${NPM_TOKEN}" || "${NPM_TOKEN}" == "null" ]]; then
  echo "error: NPM_TOKEN missing or null in secret ${NPM_TOKEN_SECRET_ID}" >&2
  return 1 2>/dev/null || exit 1
fi

# Keep the token out of the repo and out of the command log.
write_npm_user_auth() {
  local npmrc="${NPM_CONFIG_USERCONFIG:-${HOME}/.npmrc}"
  local dir tmp
  dir="$(dirname "${npmrc}")"
  mkdir -p "${dir}"
  tmp="$(mktemp "${dir}/.npmrc.XXXXXX")"
  if [[ -f "${npmrc}" ]]; then
    grep -v -E '^[[:space:]]*//registry\.npmjs\.org/:_authToken[[:space:]]*=' "${npmrc}" > "${tmp}" || true
  fi
  printf '//registry.npmjs.org/:_authToken=%s\n' "${NPM_TOKEN}" >> "${tmp}"
  chmod 600 "${tmp}"
  mv "${tmp}" "${npmrc}"
}

write_npm_user_auth

echo "Configured npm auth from ${NPM_TOKEN_SECRET_ID}"

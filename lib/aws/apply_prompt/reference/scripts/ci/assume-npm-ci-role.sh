#!/usr/bin/env bash
# Assume an IAM role via Bitbucket Pipelines OIDC and export AWS credentials.
#
# Required env:
#   NPM_CI_ROLE_ARN            IAM role ARN (e.g. bitbucket-npm-ci)
#   BITBUCKET_STEP_OIDC_TOKEN  Set automatically when the step has oidc: true
#
# Optional:
#   AWS_DEFAULT_REGION         Default us-east-1
#   ROLE_SESSION_NAME          Default bitbucket-npm-ci
set -euo pipefail

if [[ -z "${NPM_CI_ROLE_ARN:-}" ]]; then
  echo "error: NPM_CI_ROLE_ARN is required" >&2
  echo "       Create IAM role bitbucket-npm-ci (OIDC trust for Bitbucket)" >&2
  echo "       and set repository variable NPM_CI_ROLE_ARN to its ARN." >&2
  exit 1
fi
if [[ -z "${BITBUCKET_STEP_OIDC_TOKEN:-}" ]]; then
  echo "error: BITBUCKET_STEP_OIDC_TOKEN missing — enable oidc: true on this step" >&2
  exit 1
fi

export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-east-1}"
ROLE_SESSION_NAME="${ROLE_SESSION_NAME:-bitbucket-npm-ci}"

ASSUME_ROLE_OUTPUT="$(aws sts assume-role-with-web-identity \
  --role-arn "${NPM_CI_ROLE_ARN}" \
  --role-session-name "${ROLE_SESSION_NAME}" \
  --web-identity-token "${BITBUCKET_STEP_OIDC_TOKEN}" \
  --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' \
  --output text)"

export AWS_ACCESS_KEY_ID
export AWS_SECRET_ACCESS_KEY
export AWS_SESSION_TOKEN
AWS_ACCESS_KEY_ID="$(echo "${ASSUME_ROLE_OUTPUT}" | awk '{print $1}')"
AWS_SECRET_ACCESS_KEY="$(echo "${ASSUME_ROLE_OUTPUT}" | awk '{print $2}')"
AWS_SESSION_TOKEN="$(echo "${ASSUME_ROLE_OUTPUT}" | awk '{print $3}')"

echo "Assumed ${NPM_CI_ROLE_ARN}"

#!/usr/bin/env bash
# Assume an IAM role via Bitbucket Pipelines OIDC and export AWS credentials.
#
# Required env:
#   PIPELINE_ROLE_ARN          IAM role ARN to assume
#   BITBUCKET_STEP_OIDC_TOKEN  Provided automatically when the step has oidc: true
#
# Optional env:
#   AWS_DEFAULT_REGION         Defaults to us-east-1
#   ROLE_SESSION_NAME          Defaults to BitbucketPipelineSession
set -euo pipefail

if [[ -z "${PIPELINE_ROLE_ARN:-}" ]]; then
  echo "error: PIPELINE_ROLE_ARN is required" >&2
  exit 1
fi
if [[ -z "${BITBUCKET_STEP_OIDC_TOKEN:-}" ]]; then
  echo "error: BITBUCKET_STEP_OIDC_TOKEN is missing (enable oidc: true on this step)" >&2
  exit 1
fi

export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-east-1}"
ROLE_SESSION_NAME="${ROLE_SESSION_NAME:-BitbucketPipelineSession}"

ASSUME_ROLE_OUTPUT="$(aws sts assume-role-with-web-identity \
  --role-arn "${PIPELINE_ROLE_ARN}" \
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

echo "Assumed ${PIPELINE_ROLE_ARN} in ${AWS_DEFAULT_REGION}"

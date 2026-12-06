#!/usr/bin/env bash
# Fail unless BITBUCKET_TAG exactly equals package.json "version".
# Publish tags must be the semver string itself (e.g. 1.2.3), not v1.2.3
# and not inferred into package.json.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PKG_VERSION="$(node -p "require('${ROOT}/package.json').version")"

if [[ -z "${BITBUCKET_TAG:-}" ]]; then
  echo "error: BITBUCKET_TAG is unset — this script is for tag pipelines only" >&2
  exit 1
fi

if [[ "${BITBUCKET_TAG}" != "${PKG_VERSION}" ]]; then
  echo "error: git tag \"${BITBUCKET_TAG}\" does not match package.json version \"${PKG_VERSION}\"." >&2
  echo "       Retag with the exact package.json version (no v-prefix), or bump package.json to match the tag." >&2
  exit 1
fi

echo "OK: tag ${BITBUCKET_TAG} matches package.json version ${PKG_VERSION}."

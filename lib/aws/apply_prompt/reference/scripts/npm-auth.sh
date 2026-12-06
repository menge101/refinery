#!/usr/bin/env bash
# Shared npm auth helpers. Source this file; do not execute it.
#
# npm reads //registry.npmjs.org/:_authToken from the user ~/.npmrc.
# In CI, export-npm-token-from-secrets.sh writes that file after assuming
# the npm CI role. Locally, use your own ~/.npmrc. Do not add a repo .npmrc.

resolve_npm_token() {
  if [[ -n "${NPM_TOKEN:-}" ]]; then
    return 0
  fi

  local userconfig="${NPM_CONFIG_USERCONFIG:-${HOME}/.npmrc}"
  [[ -f "${userconfig}" ]] || return 0

  local token
  token="$(sed -n 's|^[[:space:]]*//registry\.npmjs\.org/:_authToken[[:space:]]*=[[:space:]]*||p' "${userconfig}" | tail -n 1)"
  token="${token%\"}"
  token="${token#\"}"

  if [[ -z "${token}" || "${token}" == '${'* ]]; then
    return 0
  fi

  export NPM_TOKEN="${token}"
}

require_npm_auth() {
  resolve_npm_token

  if npm whoami >/dev/null 2>&1; then
    return 0
  fi

  echo "error: not authenticated to registry.npmjs.org." >&2
  echo "       CI writes //registry.npmjs.org/:_authToken into ~/.npmrc via" >&2
  echo "       export-npm-token-from-secrets.sh. Locally, set that line in ~/.npmrc." >&2
  echo "       Anonymous requests 404 on this private package and would look unpublished." >&2
  return 1
}

# Echo published versions as a JSON array; empty array when the package has
# never been published. Requires prior require_npm_auth so a 404 is meaningful.
npm_published_versions_json() {
  local pkg_name="$1"
  local output status

  set +e
  output="$(npm view "${pkg_name}" versions --json 2>&1)"
  status=$?
  set -e

  if [[ ${status} -eq 0 ]]; then
    if [[ -z "${output}" || "${output}" == "null" ]]; then
      echo '[]'
    else
      echo "${output}"
    fi
    return 0
  fi

  if [[ "${output}" == *E404* ]]; then
    echo '[]'
    return 0
  fi

  echo "error: npm view ${pkg_name} failed:" >&2
  echo "${output}" >&2
  return 1
}

#!/usr/bin/env bash
# Fail if package.json version is already on npm, or is not strictly greater
# than the highest published version with the same major.
#
# Allows maintenance releases on older majors after a newer major is published
# (e.g. 1.5.0 after 2.0.0, as long as 1.5.0 > max published 1.x).
#
# Auth comes from the user ~/.npmrc. In CI, export-npm-token-from-secrets.sh
# writes the Secrets Manager token there after assume-npm-ci-role.sh.
# Locally, set //registry.npmjs.org/:_authToken in ~/.npmrc.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

# shellcheck source=scripts/npm-auth.sh
source "${ROOT}/scripts/npm-auth.sh"

PKG_NAME="$(node -p "require('${ROOT}/package.json').name")"
PKG_VERSION="$(node -p "require('${ROOT}/package.json').version")"

require_npm_auth

echo "Checking npm for ${PKG_NAME}@${PKG_VERSION} ..."

VERSIONS_JSON="$(npm_published_versions_json "${PKG_NAME}")"

if node -e "
const versions = JSON.parse(process.argv[1]);
const list = Array.isArray(versions) ? versions : [versions];
process.exit(list.includes(process.argv[2]) ? 0 : 1);
" "${VERSIONS_JSON}" "${PKG_VERSION}"; then
  echo "error: ${PKG_NAME}@${PKG_VERSION} already exists on npm." >&2
  echo "       Bump \"version\" in package.json (and package-lock.json name/version if needed) and push again." >&2
  exit 1
fi

if [[ "${VERSIONS_JSON}" == "[]" ]]; then
  echo "No published versions found for ${PKG_NAME} — ${PKG_VERSION} is clear for first publish."
  exit 0
fi

# Compare against max published version sharing the same major (not npm "latest").
node -e "
const pkgName = process.argv[1];
const local = process.argv[2];
const raw = process.argv[3];

function parse(v) {
  const core = String(v).split('-')[0];
  const parts = core.split('.').map((p) => parseInt(p, 10) || 0);
  return { major: parts[0] || 0, minor: parts[1] || 0, patch: parts[2] || 0, raw: String(v) };
}

function cmp(a, b) {
  if (a.major !== b.major) return a.major - b.major;
  if (a.minor !== b.minor) return a.minor - b.minor;
  return a.patch - b.patch;
}

let versions;
try {
  versions = JSON.parse(raw);
} catch (err) {
  console.error('error: failed to parse npm versions JSON');
  process.exit(1);
}
if (!Array.isArray(versions)) {
  versions = [versions];
}

const localParsed = parse(local);
const sameMajor = versions.map(parse).filter((v) => v.major === localParsed.major);
if (sameMajor.length === 0) {
  console.log(
    'OK: ' + pkgName + '@' + local +
      ' is unpublished; no prior ' + localParsed.major + '.x on npm.'
  );
  process.exit(0);
}

sameMajor.sort(cmp);
const maxSameMajor = sameMajor[sameMajor.length - 1];
if (cmp(localParsed, maxSameMajor) <= 0) {
  console.error(
    'error: package.json version ' + local +
      ' is not greater than highest published ' + localParsed.major +
      '.x (' + maxSameMajor.raw + ').'
  );
  console.error(
    '       Bump above ' + maxSameMajor.raw +
      ' within major ' + localParsed.major +
      ' (maintenance releases on older majors are allowed).'
  );
  process.exit(1);
}

console.log(
  'OK: ' + pkgName + '@' + local +
    ' is unpublished and newer than highest ' + localParsed.major +
    '.x (' + maxSameMajor.raw + ').'
);
" "${PKG_NAME}" "${PKG_VERSION}" "${VERSIONS_JSON}"

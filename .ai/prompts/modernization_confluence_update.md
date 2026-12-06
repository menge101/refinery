# Modernization Confluence Update prompt

Refresh the npm modernization Confluence table from live data. Packages = org list or
output/package-inventory/mavenmachines-org.md ## All packages. For each package resolve Bitbucket slug = name after
@mavenmachines/; 404 → not-found. On default branch, GET package.json, bitbucket-pipelines.yml, renovate.json; classify
with classify_manifest. Score Node, CI, Renovate from files. Tests / Lint / npm audit: Bitbucket commit statuses on
default HEAD only; open chore/apply-modernize-npm-library PR labels override those columns to red when present. Merged =
that branch’s PR state MERGED. Published = npm packument version vs default package.json after merge. Never use local
/tmp/modernize-* TRACE. Write status JSON, then update the Confluence table. Grey/— for skip kinds. Do not open PRs.
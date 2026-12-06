---
skill: bitbucket.modernize-npm-library
secret_id: bitbucket/agentWriteToken
---

# Modernize an npm library (one PR)

Worker skill. The apply-prompt runtime executes these steps. Auth is the
write token (`bitbucket/agentWriteToken` unless `--secret-id` overrides).
Scope: repository write (clone, push, pull request).

One clone, one branch (`chore/apply-modernize-npm-library`), one PR.

## 1. Classify

Read `package.json`, `bitbucket-pipelines.yml`, and `renovate.json` on the
default branch.

| Label | When | Apply |
| --- | --- | --- |
| `non-js` | no (valid) package.json | skip; human list |
| `js-service` | package.json plus ECS/copilot/kubectl/helm/SAM/EB/serverless deploy | skip |
| `already-modern` | library already has tests, Node >=22.13, complete pipeline, Renovate | skip |
| `npm-library` | JS/TS library otherwise | include |

## 2. Edit (preview/apply)

Keep existing tests if they are real (they import the library and assert
behavior), including Mocha/Chai `*.spec.ts` / `*.spec.js`. Do not add Jest
on top of an existing test runner. Otherwise add Jest (ts-jest when the
manifest is TypeScript) and generate tests from source. Coverage is not
the goal. Empty tests, comment-only bodies, `it.todo`, and placeholders
such as `test('resolve', () => { /* Mock and test */ })` are not tests:
discard them and keep generating until tests call the library and
`expect(...)` real behavior, or label `tests-red`. Feed `npm test` stderr
back into the next generate. Max 5 generate → `npm test` cycles when `npm`
is on PATH. Do not generate Jest files when the repo already has real tests.

Then, in the same tree:

- `engines.node` at least `>=22.13.0`
- Bitbucket pipeline: `feature-flags-client` is the **minimum** set of
  checks, not an exact match. Keep every existing step (including Node 14
  tests). Do not replace a digest-pinned image
  (`semgrep/semgrep:1.186.0@sha256:…`) with the unpinned tag. Do not replace
  a more specific scanner command (`semgrep scan … index.js register.js bin
  src`) with a broader one (`semgrep scan … .`). An existing step that
  already runs Semgrep, Gitleaks / git-leaks, or Trufflehog is sufficient;
  skip that scanner. Add only checks that are missing. Copy
  `scripts/npm-auth.sh` and `scripts/ci/*.sh` from the worker image
  (`lib/aws/apply_prompt/reference`) when the planned pipeline uses them.
- `renovate.json` `config:recommended` when missing
- After rewriting `package.json`, generate the lockfile with `npm install`
  (or the repo's package manager). Never write, patch, or rewrite
  `package-lock.json` / `npm-shrinkwrap.json` / `yarn.lock` /
  `pnpm-lock.yaml` by hand — not the worker, not Bedrock, not a human.
  Do not spend tokens emitting lockfile JSON. Commit whatever `npm install`
  wrote. The AgentCore image has Node 22 and git. If `npm` is missing or
  install fails, fail the job; do not open a PR with a desynced or
  hand-edited lockfile.
- `npm audit` loop, max 8 cycles, no `audit fix --force`, drop `overrides`.
  When a dependency is EOL and has no patched release, replace it with a
  modern library that serves the same purpose. Inflection is call-site
  count: few sites → remove the old package and update every usage to the
  new API; many sites → wrap the new library in an adapter that exposes
  the old interface. If that adapter is problematically hard, treat more
  sites as "few" and raise the bar for wrapping. If confidence in that
  call (count, replacement, or adapter) is low, do not guess: leave the
  old package, skip the swap, and label `needs-human`. Do not leave a
  shim or `file:` package that keeps the old call pattern on an
  unmaintained parent. Remaining audit findings: `audit-stuck`. Red tests
  after the cycle cap: `tests-red`. Stuck labels stay on the PR for humans.

## 2b. Self-evaluate and reloop

After writing files, score the clone against the same checklist as
`bitbucket.review-modernize-pr`:

- every test file imports the library (not `package.json`) and calls `expect(...)`
- digest-pinned images stay pinned
- specific semgrep path lists are not replaced with `.`
- extra steps (including Node 14) stay

Discard hollow tests. If the pipeline fails that checklist, restore the
previous pipeline and add only missing scanners. Regenerate tests. Repeat
up to 5 cycles. After the cap: `tests-red` if tests are still hollow or
failing; never ship a stripped pipeline (keep the original instead).

## 3. Apply

Always run the full job: tests, Node 22.13, npm audit, dependency updates,
and pipeline. An open PR that is a subset of that work (Node bump, lodash,
tests-only, pipeline-only) does not skip any of those steps.

Skip only when this skill already has an open PR on
`chore/apply-modernize-npm-library`. Otherwise clone, commit, push, open
one PR.

Do not merge. The merge skill waits for the pull-request pipeline.

# Post-move to-do list

Working checklist for the refinery cleanup. Source of truth for the work itself is
[docs/post-move-cleanup.md](post-move-cleanup.md); this file tracks progress.
Phases 0 to 2 can run unattended. Phases 3 and later change behavior, so confirm
with the project owner before starting each of them.

## Setup (read-only)

- [x] Read `context.md`, `AGENTS.md`, `docs/copy-manifest.md`, `docs/post-move-cleanup.md`
- [ ] Read `docs/bitbucket-apply-prompt.md`, `docs/bitbucket-apply-prompt-architecture.md`, `.cursor/rules/*.mdc`

## Phase 0 — Baseline

- [x] `uv python install 3.15.2`, then `uv lock` and `uv sync --all-groups` (stop and report if 3.15.2 or any dependency cannot be resolved)
- [x] Run the four gates from `AGENTS.md` and report every failure
- [x] Fix only what the move or the Python upgrade broke. Do not trim code yet. (One move-related test fix; see report. No trimming.)
- [x] Verify the copy's unverified items: `python:3.15-slim-bookworm` image tag exists (Docker Hub, pushed 2026-11-24, arm64 present), ruff `target-version = "py315"` (no warning from ruff 0.17.6), tests that assert Python versions (`tests/unit/test_apply_prompt_runtime.py:804` asserts `"python:3.15" in Dockerfile`; runs and passes under Node 22)
- [x] Stop and report: what changed, which gates passed, what is left for the owner

### Phase 0 report (2026-12-06)

Toolchain: Python 3.15.2 installed via `uv python install`; `uv lock` resolved
33 packages; `uv sync --all-groups` installed 31 packages. `uv.lock` now exists
(it was absent after the copy).

| Gate | Result |
| --- | --- |
| `uv run ruff format --check .` | pass (73 files already formatted) |
| `uv run ruff check .` | pass |
| `uvx ty check` | pass |
| `uv run pytest` | pass (154 passed) |

Environment notes:

- The four gates were run with Node 22.23.5 (nvm, `~/.nvm/versions/node/v22.23.5`)
  first on `PATH`. The old Homebrew `node` 25.6.1 is still installed and broken
  (linked against `libllhttp.9.3.dylib`, Homebrew now ships llhttp 9.5.0), and a
  Homebrew upgrade path is blocked on this macOS 14 host by a from-source `z3`
  build failure. In an interactive shell nvm puts Node 24 on `PATH` already; in a
  non-interactive shell use
  `export PATH="$HOME/.nvm/versions/node/v24.23.0/bin:$PATH"` before the gates.
  No project rebuild is needed; the Docker image build has its own Node 24 stage.
- `python:3.15-slim-bookworm` exists on Docker Hub (pushed 2026-11-24, arm64
  present). ruff 0.17.6 accepts `target-version = "py315"` without a warning.
  `tests/unit/test_apply_prompt_runtime.py:804` asserts `"python:3.15" in
  Dockerfile`, which matches `infrastructure/apply_prompt_runtime/Dockerfile`
  (`FROM .../python:3.15-slim-bookworm`) and now runs and passes.

One move-related fix was made:

- `tests/unit/test_apply_prompt_runtime.py::test_http_invocations_returns_before_worker_finishes`
  was not hermetic. `handle_agent` resolves a Bitbucket token before calling the
  patched worker, and with no `BITBUCKET_API_TOKEN` it made a real Secrets
  Manager call for `bitbucket/agentWriteToken`. That secret existed in the
  source account, which is why the test passed there; it does not exist in this
  environment. The test now sets `BITBUCKET_API_TOKEN=test-token` through
  `monkeypatch`, using `resolve_write_token`'s real env-token path. No
  production code changed.

Phase 0 is complete. Nothing was deployed, pushed, or committed.

## Phase 1 — Restore coverage

- [x] Run `uv run pytest --cov=lib --cov=tasks --cov-report=term-missing` to find code that is no longer relevant
- [x] Trim dead code and its tests (likely: unused `lib/aws/bitbucket/` helpers left over from package-bump and the project catalog; possibly `scripts/retag-unchanged-stacks.sh` and its test — see Phase 4). Do not remove anything the `.ai/prompts/` skills or the `bitbucket.*` invoke tasks reach.
- [x] Add the missing tests. Test doubles must match the installed library (see `.cursor/rules/verify-test-mocks.mdc`).
- [x] Restore `--cov=lib --cov=tasks --cov-report=term-missing --cov-fail-under=100` to `addopts` in `pyproject.toml`. The gates must pass.
- [x] Stop and report

### Phase 1 report (2026-12-06)

Baseline coverage was 97% (94 uncovered statements), all in `lib/aws/bitbucket/`.

- **Trimmed dead code** from `lib/aws/bitbucket/client.py`: `resolve_credentials`,
  `read_keychain_token`, and `list_repository_src` had no references anywhere
  outside `client.py` (no imports, docs, `.ai` skills, invoke tasks, or tests).
  They were used only by the tools left behind in the source repo. Also removed
  the now-unused `os` import and `DEFAULT_WORKSPACE` import. No tests referenced
  them.
- **Kept** `scripts/retag-unchanged-stacks.sh` and its test. They are not part of
  `lib`/`tasks` coverage, and the adapt-or-delete decision belongs to Phase 4.
- **Added `tests/unit/test_bitbucket_client.py`** (20 tests) for the live but
  untested branches: `_open_request` success/HTTPError/URLError, `default_fetch`,
  `default_post`, `_log_http`, `load_bitbucket_config`, auth-header validation,
  `_json_payload` errors, `read_repository_file` errors,
  `repository_default_branch`, `ref_target_hash`, `create_branch` conflict,
  `find_open_pullrequest` malformed entries, `resolve_workspace_account` config
  path, `token_from_secret_string` JSON branches, `resolve_write_token` with no
  token source, `run_command` unexpected runner result, and
  `stage_and_commit` with no existing paths.
- **Restored `addopts`** to
  `-n logical --dist worksteal --maxprocesses=8 -m 'not docker' --cov=lib --cov=tasks --cov-report=term-missing --cov-fail-under=100`
  and removed the placeholder comment above it.

| Gate | Result |
| --- | --- |
| `uv run ruff format --check .` | pass (74 files) |
| `uv run ruff check .` | pass |
| `uvx ty check` | pass |
| `uv run pytest` | pass (174 tests, 100% coverage of `lib` and `tasks`) |

Phase 1 is complete. Nothing was deployed, pushed, or committed.

## Phase 2 — Remove references to the old project

- [x] Fix: `infrastructure` repo mentions, `bitbucket.package-bump` (in `docs/*.md`, `context.md`, and the `package-bump@local` commit email in `lib/aws/bitbucket/git.py`), the old account id, the AWS profile `Maven-AWS/AccountAdmin`, the `source_code` tag URL and `environment=administration` tag in `infrastructure/apply_prompt_stack.py`, and "Python 3.13" in `context.md`
- [x] Hardcoded names that carry the old account: `RUNS_BUCKET_NAME` in both `infrastructure/apply_prompt_stack.py` and `lib/aws/apply_prompt/enqueue.py` (keep them in sync), and the docs and `context.md` examples
- [x] Do NOT change `lib/aws/apply_prompt/reference/` or the Bitbucket API code
- [x] `context.md` was written by the project owner. Edit only the statements that are now false, and list each change.
- [x] Stop and report

### Phase 2 report (2026-12-06)

Replacement values came from the active environment: AWS account
`779846793683`, profile `nate-admin-development`, region `us-east-1`. The new
GitHub repo does not exist yet (Phase 4), so the `source_code` tag is the
literal `TBD` as directed by the owner.

Code and config changes:

- `infrastructure/apply_prompt_stack.py`: `RUNS_BUCKET_NAME` is now
  `apply-prompt-runs-779846793683-us-east-1`; removed the
  `environment=administration` tag; `source_code` tag is `TBD`.
- `lib/aws/apply_prompt/enqueue.py`: `RUNS_BUCKET_NAME` updated to the same
  value (kept in sync with the stack).
- `lib/aws/bitbucket/git.py`: fallback commit email `package-bump@local` ->
  `refinery@local`.
- `docs/bitbucket-apply-prompt.md`: AWS profile -> `nate-admin-development`
  (16 occurrences), secret ARN account -> `779846793683` (2), removed the
  `bitbucket.package-bump` row from the related-tasks table.
- `docs/bitbucket-apply-prompt-architecture.md`: AWS profile ->
  `nate-admin-development`, bucket/secret ARNs -> `779846793683`, removed the
  `bitbucket.package-bump` "Related" paragraph.
- `scripts/apply-prompt-agent-image.sh`: example profile in the header comment.
- Tests: account ids updated to `779846793683` in
  `tests/unit/test_apply_prompt_runtime.py` and
  `tests/unit/test_apply_prompt_agent_image_script.py`;
  `tests/unit/test_apply_prompt_stack.py` uses `779846793683` as the synth
  account.
- `README.md`: removed the old-repo mention from the intro; updated the stale
  Status section (coverage has been enforced since Phase 1).
- `docs/copy-manifest.md`: updated the one line that said the apply-prompt docs
  still mention `bitbucket.package-bump`; other mentions there are historical
  copy records and were left as is.

Deferred to Phase 4 (will be rewritten or deleted there):
`bitbucket-pipelines.yml`, `scripts/retag-unchanged-stacks.sh`, and
`tests/unit/test_retag_unchanged_stacks.py` still contain the old account id in
old stack names and deploy steps. They are not part of the runtime code.

`context.md` changes (owner-written; only statements that are now false):

1. Line 3: "This repo (`infrastructure`)" -> "This repo (`refinery`)".
2. Task table: removed the `bitbucket.package-bump` row; that task is not
   registered in this project's `tasks/bitbucket/__init__.py`.
3. Local preview command: `AWS_PROFILE=Maven-AWS/AccountAdmin` ->
   `AWS_PROFILE=nate-admin-development`.
4. Runtime description: "Python 3.13" -> "Python 3.15".
5. Image build command: `AWS_PROFILE=Maven-AWS/AccountAdmin` ->
   `AWS_PROFILE=nate-admin-development`.
6. S3 example: previous account bucket ->
   `apply-prompt-runs-779846793683-us-east-1`.
7. AWS profile line: `Maven-AWS/AccountAdmin` -> `nate-admin-development`.

| Gate | Result |
| --- | --- |
| `uv run ruff format --check .` | pass (74 files) |
| `uv run ruff check .` | pass |
| `uvx ty check` | pass |
| `uv run pytest` | pass (174 tests, 100% coverage of `lib` and `tasks`) |

Phase 2 is complete. Nothing was deployed, pushed, or committed.

## Phase 3 — Rename (only if the owner gives the new name; confirm first)

- [x] No rename. The owner confirmed the project name `refinery` is apt for the new purpose, the `apply-prompt` / `apply_prompt` / `ApplyPromptStack` names remain accurate for the mechanism, and Bitbucket-specific names stay until that integration is removed. See report.
- [x] Stop and report

### Phase 3 report (2026-12-06)

No files changed. The owner's decisions:

- The project is `refinery`: refining task-specific skilled agents. The name
  fits the new purpose, so the `pyproject.toml` project name, README, and docs
  keep it.
- `apply-prompt` is approximately the same in the new purpose, so the
  `apply_prompt` / `apply_prompt_runtime` package paths, `ApplyPromptStack` id,
  ECR repo `apply-prompt-agent`, runtime name `applyPrompt2`, runs bucket, log
  group, `AGENT_RUNTIME_*` constants, Dockerfile paths, and the image script
  keep their names.
- Bitbucket-specific names (`lib/aws/bitbucket/`, the `bitbucket.*` task and
  skill ids, the `bitbucket/*` and `npm/access_token` secrets) stay as they
  are. That content is reference material for the new purpose and will be
  removed later, not renamed.

No gates were re-run because no files changed; the Phase 2 gate results stand
(174 tests, 100% coverage). Nothing was deployed, pushed, or committed.

## Phase 4 — GitHub (confirm first)

- [x] Convert `bitbucket-pipelines.yml` into workflows under `.github/workflows/`:
  - quality: ruff format --check, ruff check, ty check, pytest, cdk synth
  - security: gitleaks, trufflehog (with `scripts/ci/trufflehog-allowlist.txt`), semgrep, pip-audit, trivy (carry over what the Bitbucket file has)
  - deploy: `cdk deploy ApplyPromptStack` through GitHub OIDC with `aws-actions/configure-aws-credentials` (needs `permissions: id-token: write`)
- [x] Delete `scripts/ci/assume-oidc-role.sh` once nothing uses it
- [x] Decide with the owner what replaces the Bitbucket deploy git tag `apply_prompt`: a GitHub Environment, a tag trigger, or a manual `workflow_dispatch`
- [x] Decide with the owner whether to adapt `scripts/retag-unchanged-stacks.sh` and `tests/unit/test_retag_unchanged_stacks.py` to GitHub or delete them with their test (if deleted, update the README layout)
- [x] Do not create the IAM role or the GitHub OIDC trust in AWS. Write down what is needed and hand it to the owner.
- [x] Update `.gitignore`, `renovate.json`, `.gitleaks.toml`, and the README for GitHub
- [x] Stop and report

### Phase 4 report (2026-12-06)

Created `.github/workflows/`:

- `quality.yml`: on pull requests and pushes to `main`, plus `workflow_call` so
  the deploy workflow can reuse it. Sets up Node 24 (needed by jsii for the CDK
  tests), Python 3.15.2 via uv, then `ruff format --check`, `ruff check`,
  `uvx ty check`, `pytest` (100% coverage), and `cdk synth`.
- `security.yml`: on pull requests and pushes to `main`. Runs the same scanner
  images as the Bitbucket pipeline: gitleaks 8.30.1, trufflehog 3.100.1 (with
  `scripts/ci/trufflehog-allowlist.txt`), semgrep 1.186.0, pip-audit, and trivy
  0.76.2. Semgrep and trivy stay advisory unless the `SECURITY_ENFORCE`
  repository variable is `true`, matching the old pipeline's default.
- `deploy-prod.yml`: triggered by pushing the `prod` tag. It runs the quality
  workflow, then deploys `ApplyPromptStack` through
  `aws-actions/configure-aws-credentials@v4` with `id-token: write`.
- `deploy-identity.yml`: triggered by pushing the `identity` tag. It runs the
  quality workflow, then deploys `IdentityStack` through
  `aws-actions/configure-aws-credentials@v4` with `id-token: write`.

Deleted:

- `bitbucket-pipelines.yml`. The only deploy step that applied here was
  `ApplyPromptStack`; the other deploy steps belonged to the source repo's
  stacks. References to `bitbucket-pipelines.yml` elsewhere in the repo are
  target-repo content for the modernization worker, not CI.
- `scripts/ci/assume-oidc-role.sh` (Bitbucket-only OIDC token).
- `scripts/retag-unchanged-stacks.sh` and
  `tests/unit/test_retag_unchanged_stacks.py`, per the owner. With one stack the
  diff-gated tag-advance logic does not apply; the script is recoverable from
  git history if the project grows.

Config updates:

- `.gitignore`: removed the Bitbucket migration backup entry; added
  `.ruff_cache/` and `.DS_Store`.
- `renovate.json` and `.gitleaks.toml`: reviewed; both are already
  platform-neutral, so no change was needed.
- Node 24: `quality.yml`, `deploy-prod.yml`, and `deploy-identity.yml` now use
  Node 24; the worker image uses `node:24-bookworm-slim`; runtime docs and the
  Dockerfile assertion were updated. AWS CDK supports Node 24 (not Node 26),
  so 24 is the ceiling. The target-repo modernization floor stays Node >=22.13.
- `README.md`: new `.github/workflows/` layout, CI section, tag-based deploy
  instructions, and the one-time GitHub OIDC setup.
- `context.md`: the deploy step now pushes the `prod` or `identity` tag
  instead of the old Bitbucket `apply_prompt` tag.
- `AGENTS.md`: added GitHub Actions guidance to prefer clear, explicit jobs
  over conditional logic that switches behavior to save YAML lines.

OIDC handoff for the owner:

- `infrastructure/identity_stack.py` defines `IdentityStack`, which creates the
  `refinery-cdk-deploy` role and its tag-scoped GitHub OIDC trust. It imports
  the existing `token.actions.githubusercontent.com` provider and grants the
  role permission to assume the CDK bootstrap roles (`cdk-hnb659fds-*`).
- Deploy it once locally with
  `CDK_DEFAULT_ACCOUNT=779846793683 CDK_DEFAULT_REGION=us-east-1 uv run cdk deploy IdentityStack`.
  The trust uses GitHub's immutable subject claims
  (`repo:menge101@4584424/refinery@1486335558:...`) for the `prod` and
  `identity` tags and allows `sts:AssumeRoleWithWebIdentity` plus
  `sts:TagSession` (required by `configure-aws-credentials@v4`). If the
  repository is recreated, update `GITHUB_OWNER_ID` and
  `GITHUB_REPOSITORY_ID`. The role ARN matches `role-to-assume` in
  `.github/workflows/deploy-prod.yml` and
  `.github/workflows/deploy-identity.yml`. After the first local deploy, push
  the `identity` tag to manage the stack.
- No IAM role, OIDC provider, or trust is created by the GitHub deploy
  workflow.

| Gate | Result |
| --- | --- |
| `uv run ruff format --check .` | pass (73 files) |
| `uv run ruff check .` | pass |
| `uvx ty check` | pass |
| `uv run pytest` | pass (145 tests, 100% coverage of `lib` and `tasks`) |

The workflow files parse as YAML and are active on GitHub. The push to
`main` triggered `security` (passed) and `quality` (failed in pytest). The
failure was `test_http_invocations_returns_before_worker_finishes`: 
`handle_agent` constructs a real Secrets Manager client before reading the env
token, and on a credential-less runner that client blocks on the EC2 metadata
endpoint until timeout. The test now stubs `agent_module.boto3.client`, and
`tests/unit/test_bitbucket_client.py` covers the `fetch_secret_token` error path
directly. The full suite passes with the AWS environment variables removed and
`CI=true` (145 tests, 100% coverage). The fix was committed on `move-cleanup`
(`phase 4 update`) and pushed to `origin/move-cleanup`; it has
not been merged to `main`, so the GitHub `quality` run on `main` has not been
re-run.

Phase 4 is complete. No AWS resources were deployed and no IAM role or OIDC
trust was created.

## Phase 5 — New-account readiness (report only; do not deploy)

- [x] List what the first deploy to the new account needs: `cdk bootstrap`; Bedrock model access for the model families in `AGENT_RUNTIME_MODEL_FAMILIES` and `DEFAULT_MODEL_ID`; AgentCore availability in the region; the three secrets the stack reads (`bitbucket/agentAdminToken`, `bitbucket/agentWriteToken`, `npm/access_token`), which the stack does not create; S3 bucket-name uniqueness; and the first-deploy order (`AGENT_RUNTIME_ATTACH=False`, build and push the image with `scripts/apply-prompt-agent-image.sh`, set `AGENT_RUNTIME_IMAGE_TAG`, then `AGENT_RUNTIME_ATTACH=True`)
- [x] Run `uv run cdk synth` with placeholder credentials and report the result
- [x] Stop and report

### Phase 5 report (2026-12-06)

Read-only checks against account `779846793683`, region `us-east-1` (the
`nate-admin-development` profile). Nothing was created, changed, deployed, or
pushed by the Phase 5 checks.

- **CDK bootstrap:** already done. `CDKToolkit` is `CREATE_COMPLETE` in
  `779846793683/us-east-1`.
- **Bedrock model access:** `DEFAULT_MODEL_ID` is `amazon.nova-pro-v1:0`;
  `AGENT_RUNTIME_MODEL_FAMILIES` is `("amazon.", "anthropic.claude-haiku")`.
  `GetFoundationModelAvailability` for `amazon.nova-pro-v1:0` reports
  `agreementAvailability=AVAILABLE`, `authorizationStatus=AUTHORIZED`,
  `entitlementAvailability=AVAILABLE`, and `regionAvailability=AVAILABLE`.
  If a Claude Haiku model is used, its model access must also be enabled in the
  Bedrock console; that was not checked.
- **AgentCore availability:** `aws bedrock-agentcore-control
  list-agent-runtimes` succeeds in `us-east-1`, so the service is available in
  the region. No runtime exists yet.
- **Secrets:** all three are missing (`ResourceNotFoundException`) and the
  stack does not create them. Per the owner, they are legacy to the old
  environment and are not needed in the new one: the reference worker will not
  run against Bitbucket repos. Do not create them. (If the reference worker is
  ever run, it would need `bitbucket/agentAdminToken`,
  `bitbucket/agentWriteToken`, and `npm/access_token`; the Bitbucket secrets
  accept a plain token string or a JSON object with a `token`/`bearer_token`
  field, and the npm secret must be a JSON object with an `NPM_TOKEN` field.)
- **S3 bucket name:** `apply-prompt-runs-779846793683-us-east-1` returns 404,
  so the name is not in use. S3 names are global; if the account changes,
  update `RUNS_BUCKET_NAME` in both
  `infrastructure/apply_prompt_stack.py` and `lib/aws/apply_prompt/enqueue.py`.
- **ECR repository:** `apply-prompt-agent` does not exist. The first deploy
  creates it.
- **First-deploy order:** `AGENT_RUNTIME_ATTACH` is `False`, which is correct
  for the first deploy. After the first deploy creates the ECR repository,
  build and push the image with `AWS_PROFILE=nate-admin-development
  scripts/apply-prompt-agent-image.sh --tag <unique-tag>`, set
  `AGENT_RUNTIME_IMAGE_TAG` to that tag, set `AGENT_RUNTIME_ATTACH = True`,
  and deploy again.
- **GitHub deploy role:** `IdentityStack` creates `refinery-cdk-deploy` in
  `779846793683`. Its trust must be updated to the immutable GitHub subject
  claims and `sts:TagSession` (see the Phase 4 OIDC handoff). The existing
  `cdk-deploy-assumable-role` trusts the management account root for role
  chaining, not GitHub OIDC, so it cannot be used directly by the deploy
  workflow. Local deploys can use the `nate-admin-development` profile.

`cdk synth` with placeholder credentials (`CDK_DEFAULT_ACCOUNT=779846793683`,
`AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`/`AWS_SESSION_TOKEN` set to
`placeholder`, Node 24.23.0, CDK CLI 2.1149.0) exited 0 and produced a template
with 31 AWS resources, including
`BucketName: apply-prompt-runs-779846793683-us-east-1`. The only messages were
the unresolved AgentCore container URI validation notice and the six
unconfigured CDK feature-flag notices.

Phase 5 is complete. Nothing was deployed, created, or pushed.

## Reference

- Places that mention Python versions: `.python-version`, `pyproject.toml` (3 places), `infrastructure/apply_prompt_runtime/Dockerfile` (comment and `FROM`), the docstring in `infrastructure/apply_prompt_stack.py`, `docs/bitbucket-apply-prompt-architecture.md`, `context.md`, `tests/unit/test_apply_prompt_runtime.py`, `tests/docker/test_apply_prompt_agent_image.py`, and `uv python install` lines in the CI config.
- The `infrastructure` repo keeps working as it is. Changes made in refinery do not flow back, and changes there do not flow here.

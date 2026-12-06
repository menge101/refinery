# Copy manifest

Record of how `refinery/` was created from the `infrastructure` repo. The
layout is a 1:1 copy, so every path below is the same in both projects. Treat
`refinery/` as if it were `../refinery`.

## Copied unchanged

| Path | Notes |
| --- | --- |
| `lib/aws/apply_prompt/` | Includes `reference/` (sample pipeline and CI scripts for *target npm repos*) |
| `lib/aws/apply_prompt_runtime/` | AgentCore worker and Lambda handlers |
| `lib/aws/bitbucket/` | Bitbucket REST, credentials, git helpers. Shared with `package_bump` and `project_catalog` in the source repo; this copy is a fork |
| `lib/aws/cfn_resource_types.py`, `lib/__init__.py`, `lib/aws/__init__.py` | |
| `tasks/bitbucket/{apply_prompt,apply_prompt_debug,apply_prompt_local,review_modernize_pr}.py` | |
| `infrastructure/apply_prompt_stack.py` | See "Edited" for the Python version text |
| `scripts/apply-prompt-agent-image.sh` | Builds, verifies linux/arm64, pushes the worker image |
| `scripts/retag-unchanged-stacks.sh` | Still keyed to the infrastructure repo's stacks and Bitbucket tags |
| `scripts/ci/assume-oidc-role.sh` | Bitbucket OIDC only (`BITBUCKET_STEP_OIDC_TOKEN`) |
| `.ai/prompts/` and the empty `.ai/mcp/mcp.json` | Skills: `set_branch_protection`, `modernize_npm_library`, `merge_modernize_pr` |
| `.cursor/rules/` | `cfn-resource-types`, `do-only-what-was-asked`, `verify-test-mocks` |
| `docs/bitbucket-apply-prompt*.md` | Not rewritten during the copy; stale `bitbucket.package-bump` mentions removed in Phase 2 |
| `tests/` | Apply-prompt tests, `test_cfn_resource_types`, `test_retag_unchanged_stacks`, docker image test, `conftest.py` |
| `bitbucket-pipelines.yml`, `cdk.json`, `renovate.json`, `.gitignore` | Pipeline is verbatim apart from Python versions |

## Edited while copying

- **Cross-dependencies removed.**
  - `tests/unit/test_branch_protection.py` and `tests/unit/test_apply_prompt.py` imported Bitbucket helpers
    through `lib.aws.project_catalog.bitbucket`, a pure re-export. They now import `lib.aws.bitbucket.client`.
  - `tests/unit/test_npm_auth.py` no longer imports `lib.aws.package_bump.models`. It asserts the literal
    `npm/access_token` and `NPM_TOKEN`.
  - `tasks/__init__.py` registers only the `bitbucket` collection.
  - `tasks/bitbucket/__init__.py` no longer registers `package-bump`.
  - `infrastructure/__init__.py` is empty. The original imports the ECS cluster stacks.
  - `infrastructure/utils.py` keeps only `apply_owned_removal_policy`.
- **Python target values.** Set to `>=3.15.2` / `3.15.2` / `3.15`:
  - `.python-version`, `pyproject.toml` (`requires-python`, ruff `target-version = "py315"`, ty `python-version`).
  - `infrastructure/apply_prompt_runtime/Dockerfile` (`python:3.15-slim-bookworm`).
  - The stack docstring, `docs/bitbucket-apply-prompt-architecture.md`, the Dockerfile assertions in
    `tests/unit/test_apply_prompt_runtime.py`, and the interpreter check in
    `tests/docker/test_apply_prompt_agent_image.py`.
  - `uv python install 3.15.2` in `bitbucket-pipelines.yml`.

None of the 3.15 values has been verified here. In particular, check that the
`python:3.15-slim-bookworm` image tag exists.

## Written new

`app.py`, `pyproject.toml`, `.python-version`, `.gitleaks.toml`, `README.md`,
`AGENTS.md`, `docs/copy-manifest.md`, `docs/post-move-cleanup.md`.

- `app.py` defines only `ApplyPromptStack`. Account and region come from `CDK_DEFAULT_ACCOUNT` and `CDK_DEFAULT_REGION`.
- `pyproject.toml` depends only on `aws-cdk-lib`, `boto3`, `constructs`, and `invoke`.
  Coverage options are intentionally absent.
- `.gitleaks.toml` and `scripts/ci/trufflehog-allowlist.txt` keep only `npm-from-sm`, the fake token the copied
  tests use. Every other allowlist entry belonged to tests or code that was not copied.

## Not copied

| Item | Why |
| --- | --- |
| `deploys.py` | Only defines ECS environment stages. Nothing relevant to this stack |
| `cdk.context.json` | Cached lookups for the source account |
| `uv.lock` | Regenerate with `uv lock` after the move |
| `lib/aws/package_bump/`, `tasks/bitbucket/package_bump.py` | A different, fixed tool |
| `lib/aws/project_catalog/` and the other inventory, cost and security libraries | Unrelated |
| `.cursor/rules/ec2-linux-access.mdc`, the infrastructure-specific `AGENTS.md` sections | Unrelated (ALB, DNS, VPN) |

## Files that exist only here

`context.md` was written by the project owner. It was left as is, and several
statements in it are now stale (see the cleanup prompt).

## Verified

Importing the code and collecting the tests in this directory works with the
source repo's virtualenv (154 tests collected). The quality gates and the
test suite have not been run here, by design.

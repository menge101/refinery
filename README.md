# refinery

Apply one instruction across many Bitbucket repositories, locally or on AWS
(SNS -> Step Functions -> Bedrock AgentCore). The current use is a skilled
worker that modernizes npm libraries.

This project was extracted from another repository and is now a standalone
project. Its post-move cleanup is tracked in
[docs/post-move-todo.md](docs/post-move-todo.md) and
[docs/post-move-cleanup.md](docs/post-move-cleanup.md).

## Read first

| File | What it covers |
| --- | --- |
| [context.md](context.md) | How the tools are used day to day, the dev loop, and session rules |
| [docs/bitbucket-apply-prompt.md](docs/bitbucket-apply-prompt.md) | Commands, flags, modes, use cases |
| [docs/bitbucket-apply-prompt-architecture.md](docs/bitbucket-apply-prompt-architecture.md) | System design |
| [docs/copy-manifest.md](docs/copy-manifest.md) | What was copied, what was changed, what was left behind |
| [docs/post-move-cleanup.md](docs/post-move-cleanup.md) | Agent prompt for the post-move cleanup |
| [AGENTS.md](AGENTS.md) | Rules for coding agents |

## Layout

```text
app.py                          CDK entry point (ApplyPromptStack only)
cdk.json
pyproject.toml                  Only the dependencies this code needs
.python-version                 3.15.2
infrastructure/
  apply_prompt_stack.py         SNS, Step Functions, Lambdas, ECR, AgentCore, S3
  apply_prompt_runtime/Dockerfile   linux/arm64 worker image
  utils.py                      apply_owned_removal_policy
lib/aws/
  apply_prompt/                 Task logic, skills' workers, Bedrock, enqueue, debug
  apply_prompt_runtime/         AgentCore HTTP worker and Lambda handlers
  bitbucket/                    Bitbucket REST and git helpers
  cfn_resource_types.py         Guard against invented CloudFormation types
tasks/bitbucket/                invoke tasks: apply-prompt, -local, -debug, review-modernize-pr
scripts/
  apply-prompt-agent-image.sh   Build, verify arm64, push the worker image
  retag-unchanged-stacks.sh     Advance deploy tags when cdk diff is clean (Bitbucket tag deploys)
  ci/                           OIDC role assumption, trufflehog allowlist
.ai/prompts/                    Skills: set_branch_protection, modernize_npm_library, merge_modernize_pr
tests/                          unit tests and the opt-in docker image test
bitbucket-pipelines.yml         Current CI (to be converted to GitHub Actions)
```

## Setup

```bash
uv sync --all-groups
```

Requires Python `>=3.15.2` (see `.python-version`).

## Tasks

Run from the project root.

```bash
uv run invoke --list
uv run invoke bitbucket.apply-prompt-local --prompt .ai/prompts/modernize_npm_library --repos <slug> --preview --work-dir /tmp/modernize-run
```

| Task | Purpose |
| --- | --- |
| `bitbucket.apply-prompt-local` | One repo on this machine's Python. The inner dev loop. |
| `bitbucket.apply-prompt` | Publish one SNS job; Step Functions fans out to AgentCore. |
| `bitbucket.apply-prompt-debug` | Invoke the deployed AgentCore image for a few repos. |
| `bitbucket.review-modernize-pr` | Explain a modernization PR by URL. |

Do not pass `--apply` until you have reviewed a plan or preview. It opens real
pull requests.

## Deploy

1. `scripts/apply-prompt-agent-image.sh [--no-push] [--tag TAG]` builds and pushes the
   image. ECR tags are immutable, so every push needs a new tag.
2. Set `AGENT_RUNTIME_IMAGE_TAG` in `infrastructure/apply_prompt_stack.py` to the pushed tag.
3. `uv run cdk diff`, then `uv run cdk deploy ApplyPromptStack`.

A first deploy in a new account must set `AGENT_RUNTIME_ATTACH = False`, because
the ECR repository has to exist before an image can be pushed to it.

## Status

Post-move cleanup is in progress. Coverage is enforced at 100% over `lib` and
`tasks` via `pyproject.toml` addopts. See
[docs/post-move-todo.md](docs/post-move-todo.md).

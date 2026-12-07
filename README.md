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
app.py                          CDK entry point (IdentityStack, ApplyPromptStack)
cdk.json
pyproject.toml                  Only the dependencies this code needs
.python-version                 3.15.2
.github/workflows/
  quality.yml                   ruff, ty, pytest, cdk synth (PRs and main)
  security.yml                  gitleaks, trufflehog, semgrep, pip-audit, trivy
  deploy-prod.yml               tag `prod` -> cdk deploy ApplyPromptStack
  deploy-identity.yml           tag `identity` -> cdk deploy IdentityStack
infrastructure/
  apply_prompt_stack.py         SNS, Step Functions, Lambdas, ECR, AgentCore, S3
  identity_stack.py             GitHub OIDC deploy role for tag deploys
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
  ci/trufflehog-allowlist.txt   Values TruffleHog should ignore
.ai/prompts/                    Skills: set_branch_protection, modernize_npm_library, merge_modernize_pr
tests/                          unit tests and the opt-in docker image test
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

## Continuous integration

- `quality` runs on pull requests and pushes to `main`: ruff format/check, ty,
  pytest (100% coverage over `lib` and `tasks`), and `cdk synth`.
- `security` runs the same triggers: gitleaks, trufflehog (allowlist in
  `scripts/ci/trufflehog-allowlist.txt`), semgrep, pip-audit, and trivy.
  Semgrep and trivy are advisory unless the `SECURITY_ENFORCE` repository
  variable is `true`.
- `deploy-prod` runs on `prod`; `deploy-identity` runs on `identity`.

## Deploy

Deploys run in GitHub Actions when a deploy tag is pushed. `prod` deploys
`ApplyPromptStack`; `identity` deploys `IdentityStack`. Each deploy workflow
runs the quality gates, then `cdk deploy` for its stack through GitHub OIDC.

1. `scripts/apply-prompt-agent-image.sh [--no-push] [--tag TAG]` builds and pushes the
   image. ECR tags are immutable, so every push needs a new tag.
2. Set `AGENT_RUNTIME_IMAGE_TAG` in `infrastructure/apply_prompt_stack.py` to the pushed tag.
3. Push the deploy tag:
   ```bash
   git tag -f prod HEAD
   git push -f origin prod
   ```

A first deploy in a new account must set `AGENT_RUNTIME_ATTACH = False`, because
the ECR repository has to exist before an image can be pushed to it. Local
deploys are still possible with `uv run cdk diff` and `uv run cdk deploy
ApplyPromptStack`.

### GitHub OIDC setup (one-time)

`infrastructure/identity_stack.py` defines the `refinery-cdk-deploy` role and
its GitHub OIDC trust, scoped to the `prod` and `identity` tags in
`menge101/refinery`. It imports the existing
`token.actions.githubusercontent.com` OIDC provider and grants the role
permission to assume the CDK bootstrap roles.

The trust uses GitHub's immutable subject claims
(`repo:menge101@4584424/refinery@1486335558:...`) and allows both
`sts:AssumeRoleWithWebIdentity` and `sts:TagSession`, which
`aws-actions/configure-aws-credentials@v4` needs for session tags. If the
repository is recreated, update `GITHUB_OWNER_ID` and `GITHUB_REPOSITORY_ID`
in the identity stack.

Deploy it once from a laptop:

```bash
CDK_DEFAULT_ACCOUNT=779846793683 CDK_DEFAULT_REGION=us-east-1 uv run cdk deploy IdentityStack
```

After that, push the `identity` tag to manage it:

```bash
git tag -f identity HEAD
git push -f origin identity
```

The GitHub deploy workflows assume
`arn:aws:iam::779846793683:role/refinery-cdk-deploy`; change that ARN in
`.github/workflows/deploy-prod.yml` and
`.github/workflows/deploy-identity.yml` if you rename the role. The deploy
workflows do not create the role, the OIDC provider, or the trust.

## Status

Post-move cleanup is in progress. Coverage is enforced at 100% over `lib` and
`tasks` via `pyproject.toml` addopts. See
[docs/post-move-todo.md](docs/post-move-todo.md).

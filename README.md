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
.github/workflows/
  quality.yml                   ruff, ty, pytest, cdk synth (PRs and main)
  security.yml                  gitleaks, trufflehog, semgrep, pip-audit, trivy
  deploy.yml                    tag `apply_prompt` -> cdk deploy ApplyPromptStack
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
- `deploy` runs when the `apply_prompt` tag is pushed.

## Deploy

Deploys run in GitHub Actions when the `apply_prompt` tag is pushed. The deploy
workflow runs the quality gates, then `cdk deploy ApplyPromptStack` through
GitHub OIDC.

1. `scripts/apply-prompt-agent-image.sh [--no-push] [--tag TAG]` builds and pushes the
   image. ECR tags are immutable, so every push needs a new tag.
2. Set `AGENT_RUNTIME_IMAGE_TAG` in `infrastructure/apply_prompt_stack.py` to the pushed tag.
3. Push the deploy tag:
   ```bash
   git tag -f apply_prompt HEAD
   git push -f origin apply_prompt
   ```

A first deploy in a new account must set `AGENT_RUNTIME_ATTACH = False`, because
the ECR repository has to exist before an image can be pushed to it. Local
deploys are still possible with `uv run cdk diff` and `uv run cdk deploy
ApplyPromptStack`.

### GitHub OIDC setup (one-time)

The workflow assumes
`arn:aws:iam::779846793683:role/refinery-cdk-deploy`. Create that role in
account `779846793683`, or change the ARN in
`.github/workflows/deploy.yml`:

- OIDC provider: `token.actions.githubusercontent.com` (create it if the
  account has none).
- Trust policy: allow `sts:AssumeRoleWithWebIdentity`, with
  `token.actions.githubusercontent.com:aud = sts.amazonaws.com` and
  `token.actions.githubusercontent.com:sub = repo:<owner>/<repo>:ref:refs/tags/apply_prompt`.
- Permissions: CloudFormation, S3, IAM, Lambda, SNS, Step Functions, ECR,
  CloudWatch Logs, Secrets Manager read, Bedrock AgentCore, and `iam:PassRole`
  for the roles the stack creates, scoped to the resources it manages.

This repo does not create the role, the OIDC provider, or the trust.

## Status

Post-move cleanup is in progress. Coverage is enforced at 100% over `lib` and
`tasks` via `pyproject.toml` addopts. See
[docs/post-move-todo.md](docs/post-move-todo.md).

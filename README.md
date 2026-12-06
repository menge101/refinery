# refinery

Define, refine, and deploy skilled worker agents. The orchestration stack is
runtime-agnostic: the AgentCore runtime is a `WorkerRuntimeConfig` (container
image, environment, secrets, model access), and the job payload is a generic
list of `{id, input}` jobs. The existing Bitbucket apply-prompt worker is one
runtime configuration; new workers can be built and refined without changing
the stack.

This project was extracted from another repository and is now a standalone
project.

## Read first

| File | What it covers |
| --- | --- |
| [context.md](context.md) | How the tools are used day to day, the dev loop, and session rules |
| [docs/bitbucket-apply-prompt.md](docs/bitbucket-apply-prompt.md) | Commands, flags, modes, use cases |
| [docs/bitbucket-apply-prompt-architecture.md](docs/bitbucket-apply-prompt-architecture.md) | System design |
| [docs/copy-manifest.md](docs/copy-manifest.md) | What was copied, what was changed, what was left behind |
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
  apply_prompt_stack.py         Runtime-agnostic SNS, Step Functions, ECR, AgentCore, S3
  identity_stack.py             GitHub OIDC deploy role for tag deploys
  apply_prompt_runtime/Dockerfile   Legacy apply-prompt worker image
  worker_runtime/Dockerfile     Shared skilled-worker runtime image
  utils.py                      apply_owned_removal_policy
lib/
  refine/                       Skill loader, worker contract, local runner
  worker_runtime/               Generic job handlers, AgentCore runtime, worker registry
  aws/
    apply_prompt/               Legacy apply-prompt worker and runtime config
    apply_prompt_runtime/       Legacy AgentCore HTTP worker and Lambda handlers
    bitbucket/                  Bitbucket REST and git helpers
    cfn_resource_types.py       Guard against invented CloudFormation types
tasks/
  refine/                       invoke refine.local and refine.worker.*
  bitbucket/                    invoke tasks: apply-prompt, -local, -debug, review-modernize-pr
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
uv run invoke refine.local --skill .ai/prompts/my_task --workspace /path/to/target --work-dir /tmp/refine-my-task
```

| Task | Purpose |
| --- | --- |
| `refine.local` | Run a skill's Python worker against a local workspace and write `TRACE.txt`. |
| `refine.worker.register` | Create or replace a worker label -> runtime ARN mapping. |
| `refine.worker.show` | Show one worker registration. |
| `refine.worker.list` | List worker registrations. |
| `refine.worker.delete` | Delete a worker registration. |
| `bitbucket.apply-prompt-local` | One repo on this machine's Python. The inner dev loop. |
| `bitbucket.apply-prompt` | Publish one SNS job; Step Functions fans out to AgentCore. |
| `bitbucket.apply-prompt-debug` | Invoke the deployed AgentCore image for a few repos. |
| `bitbucket.review-modernize-pr` | Explain a modernization PR by URL. |

Do not pass `--apply` until you have reviewed a plan or preview. It opens real
pull requests.

## Refining a skill

`refine.local` is the generic inner loop for a skilled worker. A skill is a
directory with `prompt.md` and `SKILL.md`; the SKILL.md frontmatter names the
Python worker:

```markdown
---
skill: my-task
worker: lib.workers.my_task:run
---
```

The worker receives a `TaskRequest` (workspace, work directory, model id, the
loaded skill, `job_id`, `input`, `run_id`, and metadata) and returns a
`TaskResult` (status, detail, artifacts, output, and `emit`). `--input` is an
optional JSON value passed as `TaskRequest.input`. The harness writes
`TRACE.txt` next to the work directory and `EMIT.json` when the worker emits
follow-up jobs. It does not call Bitbucket, SNS, or AgentCore, so it works for
any task that can be run locally.

## Runtime contract

`ApplyPromptStack` takes a `WorkerRuntimeConfig`. The stack supplies jobs,
logging, secrets, model access, and the task-token callback; the runtime image
owns the work. Two runtimes are supported:

- The shared runtime image loads `WORKER_MODULE=module:callable` and calls the
  worker with the same `TaskRequest` used by `refine.local`. This is the fast
  path for a refined worker.
- A purpose-built image can implement the HTTP contract directly (`/ping` and
  `/invocations`) and call `SendTaskSuccess` / `SendTaskFailure` with the job
  result.

A generic job is a JSON object with `runId` and `jobs`:

```json
{
  "runId": "run-123",
  "jobs": [
    {"id": "fetch-a", "input": {"url": "https://example.test"}},
    {"id": "fetch-b", "input": {"url": "https://example.test/other"}}
  ]
}
```

The legacy `slugs` shape is still accepted for the apply-prompt worker. A job
can also name a `worker` label (or the run can set a default). The dispatch
Lambda resolves the label through the DynamoDB worker registry created by the
stack; jobs without a label use the stack's own runtime. Register a deployed
runtime with:

```bash
uv run invoke refine.worker.register --label web-fetch \
  --runtime-arn arn:aws:bedrock-agentcore:us-east-1:779846793683:runtime/<id> \
  --image-uri <ecr-image-uri> --version v1
```

Workers can emit follow-up jobs by returning
`TaskResult(emit=(EmittedJob(worker=..., input=...),))`. The shared runtime
publishes them to the jobs SNS topic with the same `runId`, a `parentJobId`, and
a hop count (default limit 10). Local `refine.local` writes the same emitted
jobs to `EMIT.json` instead of publishing.

A runtime configuration looks like:

```python
from lib.worker_runtime.config import WorkerRuntimeConfig

runtime = WorkerRuntimeConfig(
    image_repository="web-worker",
    image_tag="20261207120000",
    runtime_name="webWorker",
    image_directory=Path("infrastructure/worker_runtime"),
    environment={"WORKER_MODULE": "lib.workers.web:run"},
)
```

Pass it to `ApplyPromptStack(..., runtime_config=runtime)`. The stack creates
the ECR repository, log group, runtime, and grants only the configured secrets
and model families.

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

Coverage is enforced at 100% over `lib` and `tasks` via `pyproject.toml`
addopts.

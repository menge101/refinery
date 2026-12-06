# `bitbucket.apply-prompt`

Apply one local instruction to many Bitbucket repositories. `invoke
bitbucket.apply-prompt` resolves slugs on the laptop and publishes **one**
SNS job; Step Functions maps those slugs in AWS (stack Map concurrency 8).
`bitbucket.apply-prompt-local` runs the **current local Python** for one
repo (clone under `--work-dir`, TRACE.txt, no push unless `--apply`).
`bitbucket.apply-prompt-debug` skips SNS and invokes the **deployed**
AgentCore image for a few slugs. Iterate with local until the worker is
green; do not rebuild the image until then.
File prompts classify and edit with a single
Bedrock call per repo (`include`, `label`, `reason`, optional file edits).
Skill directories (`prompt.md` + `SKILL.md`) run a fixed worker instead of
Bedrock. There is no separate `bitbucket.inventory` task.

System design (built vs AWS/MCP target):
[bitbucket-apply-prompt-architecture.md](bitbucket-apply-prompt-architecture.md).

Do not pass `--apply` until you have reviewed a plan or preview. File prompts
open real pull requests. The branch-protection skill POSTs restrictions
instead.

## Modes

Pass **at most one** of `--preview`, `--apply`, or `--classify-only`. The
default is plan.

| Flag | Bedrock | Writes | Git / PRs |
| --- | --- | --- | --- |
| *(none)* | no | no | no; fetches `--files` and reports present vs missing |
| `--preview` | yes | proposed files plus `INCLUDE.txt` / `LABEL.txt` / `REASON.md` / `PR_TITLE.txt` / `PR_BODY.md` under `--work-dir/<slug>` | no |
| `--apply` | yes | commit on `chore/apply-<prompt-stem>` (or `--branch`) | clone, push, one PR per included repo |
| `--classify-only` | yes | `output/bitbucket-inventory/<prompt-stem>/` (or `--work-dir`) | no; does not skip on an existing open PR |

`--classify-only` uses a smaller Bedrock `maxTokens` (1024). Preview and apply
use 8192. Skills skip Bedrock in every mode.

## What the model must return

A single JSON object, no markdown fences:

```json
{
  "include": true,
  "label": "ecs-service",
  "reason": "Has an ECS deploy step in bitbucket-pipelines.yml.",
  "files": {
    "bitbucket-pipelines.yml": "image: node\n..."
  },
  "title": "ci: add standard pipeline steps",
  "commit_message": "Add standard pipeline steps.",
  "body": "Matches the shared pipeline sample."
}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `include` | no (default `true`) | `false` skips the repo: no file writes, no commit, no PR |
| `label` | no | short tag stored in the classification inventory |
| `reason` | no | why include or skip; used as skip detail when excluded |
| `files` | when including and editing | map of allowed path → **full** file contents |
| `title` / `commit_message` / `body` | no | PR title, commit message, PR body (fall back to the first prompt line) |

If `include` is omitted, the repo is treated as included. If `include` is
`false`, `files` is ignored (including paths outside `--files`). File paths
must be listed in `--files` when `include` is true.

Put the classification rule **in the prompt file**. The same prompt can also
describe the edit: “If `bitbucket-pipelines.yml` deploys to ECS, set
`include` true and rewrite the file to match the sample; otherwise set
`include` false and omit files.” For classify-only, stop after the
membership rule and leave `files` empty.

## Targeting repositories

Exactly one targeting style is required (`--repos`, `--repos-file`, or
`--all-repos`):

```bash
--repos my-service,other-service
--repos-file output/bitbucket-inventory/classify-ecs/repos.txt
--all-repos
--all-repos --limit 5
```

`--repos-file` is a text file: one slug per line, `#` comments, extra tokens
on a line ignored. That is the file `--classify-only` writes.

## Auth and AWS

Bitbucket write token, first match wins:

1. `--token`
2. `BITBUCKET_API_TOKEN`
3. Secrets Manager `--secret-id` (file prompts default
   `bitbucket/agentWriteToken`; branch-protection defaults
   `bitbucket/agentAdminToken`) and `--secret-key` (JSON key, often `token`)

REST uses `Authorization: Bearer`. Git clone/push uses Basic `x-token-auth`.

Bedrock uses the current AWS credentials (`AWS_PROFILE` / environment). The
default model is `amazon.nova-pro-v1:0`. Prompt Execution also accepts
`modelId` on the SNS job (Amazon models and Claude Haiku). The caller needs
`bedrock:InvokeModel` on the chosen model.

## Shared flags

| Flag | Purpose |
| --- | --- |
| `--prompt PATH` | local instruction file or skill directory (required) |
| `--files a.yml,b.yml` | repo paths the model may read/write (required for file prompts; omit for skills) |
| `--branch NAME` | override `chore/apply-<prompt-stem>` |
| `--model-id ID` | Bedrock model id |
| `--workspace` / `--account` | Bitbucket workspace and git author email |
| `--secret-id` / `--secret-key` / `--region` | job secret override; `--all-repos` listing uses Secrets Manager |
| `--context` / `--work-dir` / `--token` / `--max-file-bytes` | rejected (not on the SNS job) |

Skip rules (preview/apply only): an open PR on the same source branch name, or
`include: false`, or no file content change. Plan still reports an existing
open PR as skipped. Classify does not consult open PRs.

---

## Use case 1: classify only

Decide which workspace repos match a rule. No edits, no PRs. Use this when
you want a membership list (`repos.txt`) and nothing else.

Create a prompt that **only classifies** (leave `files` empty):

```text
# prompts/classify-ecs.txt
Include this repository only if bitbucket-pipelines.yml deploys a service to
Amazon ECS (ecs deploy, copilot, or aws ecs). Set include to false otherwise.
Set label to "ecs" or "not-ecs". Explain the decision in reason. Do not
change any files.
```

Dry-run first (no Bedrock): confirm the files exist.

```bash
uv run invoke bitbucket.apply-prompt \
  --prompt prompts/classify-ecs.txt \
  --files bitbucket-pipelines.yml \
  --all-repos \
  --limit 3
```

Classify the workspace (or a subset):

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt \
  --prompt prompts/classify-ecs.txt \
  --files bitbucket-pipelines.yml \
  --all-repos \
  --classify-only \
  --secret-id 'arn:aws:secretsmanager:us-east-1:779846793683:secret:bitbucket/write_token' \
  --secret-key token
```

Restrict the scan:

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt \
  --prompt prompts/classify-ecs.txt \
  --files bitbucket-pipelines.yml \
  --repos customers-service,dispatch-orchestration-service \
  --classify-only \
  --secret-id 'arn:aws:secretsmanager:us-east-1:779846793683:secret:bitbucket/write_token' \
  --secret-key token
```

Outputs (prompt stem `classify-ecs`):

```text
output/bitbucket-inventory/classify-ecs/repos.txt
output/bitbucket-inventory/classify-ecs/inventory.csv
output/bitbucket-inventory/classify-ecs/inventory.md
output/bitbucket-inventory/classify-ecs/<slug>/INCLUDE.txt
output/bitbucket-inventory/classify-ecs/<slug>/LABEL.txt
output/bitbucket-inventory/classify-ecs/<slug>/REASON.md
```

`repos.txt` for a cloud run is `s3://…/runs/<runId>/repos.txt`.

---

## Use case 2: no classification, only apply

Every listed repo should get the same edit. The prompt should say to set
`include` true (or omit it) and return full file contents.

```text
# prompts/add-steps.txt
Rewrite bitbucket-pipelines.yml so the default pipeline matches the local
sample in context. Keep existing custom steps that are not in the sample.
Set include to true for every repository. Fill title, commit_message, and
body for a pull request.
```

Plan (no Bedrock, no PRs):

```bash
uv run invoke bitbucket.apply-prompt \
  --prompt prompts/add-steps.txt \
  --files bitbucket-pipelines.yml \
  --repos customers-service,dispatch-orchestration-service
```

Preview (Bedrock in AgentCore, no PRs):

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt \
  --prompt prompts/add-steps.txt \
  --files bitbucket-pipelines.yml \
  --repos customers-service,dispatch-orchestration-service \
  --preview
```

Outcomes land under the printed `bundleUri`. Then apply:

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt \
  --prompt prompts/add-steps.txt \
  --files bitbucket-pipelines.yml \
  --repos customers-service,dispatch-orchestration-service \
  --apply
```

One PR per repo on `chore/apply-add-steps`. Re-running with the same branch
name skips repos that already have that PR open. If the model sets
`include: false`, that repo is skipped even in this mode.

---

## Use case 3: classify and then apply

One execution. The prompt contains the membership rule **and** the edit.
Each repo gets one Bedrock call: `include: false` skips it; `include: true`
applies the rest of the prompt (files, commit, PR). Same flags as use case 2;
the prompt is what differs.

```text
# prompts/add-steps-if-ecs.txt
If bitbucket-pipelines.yml deploys a service to Amazon ECS (ecs deploy,
copilot, or aws ecs), set include to true, set label to "ecs", and rewrite
the file so the default pipeline matches the local sample in context. Keep
existing custom steps that are not in the sample. Fill title, commit_message,
and body for a pull request.

If it does not deploy to ECS, set include to false, set label to "not-ecs",
explain why in reason, and omit files.
```

Plan (no Bedrock, no PRs):

```bash
uv run invoke bitbucket.apply-prompt \
  --prompt prompts/add-steps-if-ecs.txt \
  --files bitbucket-pipelines.yml \
  --all-repos \
  --limit 3
```

Preview (Bedrock in AgentCore, no PRs):

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt \
  --prompt prompts/add-steps-if-ecs.txt \
  --files bitbucket-pipelines.yml \
  --all-repos \
  --preview
```

Apply (one PR per included repo; excluded repos are skipped):

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt \
  --prompt prompts/add-steps-if-ecs.txt \
  --files bitbucket-pipelines.yml \
  --all-repos \
  --apply
```

`--classify-only` then `--repos-file … --apply` is optional if you want to
review the membership list as its own artifact before editing. It is not
required: classification already runs inside `--preview` / `--apply`.

## Use case 4: default-branch protection (skill)

Not a file edit. `--prompt` is a directory with `prompt.md` + `SKILL.md`.
`--files` is omitted. Plan/preview/apply do not call Bedrock and do not open
PRs. `--apply` POSTs branch restrictions with the admin token.

```bash
uv run invoke bitbucket.apply-prompt \
  --prompt .ai/prompts/set_branch_protection \
  --repos my-service
```

Unprotected default branches get `push` (no users/groups), `delete`, and
`force` on the default branch name. Repos that already meet those minimums
are skipped. Repos with some covering rule that is weaker than the minimums
are skipped and reported (`incomplete-protection`); they are not overwritten.

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt \
  --prompt .ai/prompts/set_branch_protection \
  --all-repos \
  --classify-only
```

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt \
  --prompt .ai/prompts/set_branch_protection \
  --all-repos \
  --apply
```

## Use case 5: modernize npm libraries (skill)

One PR per JS/TS library: tests plus a `feature-flags-client`-shaped
pipeline (OIDC `npm ci` for lint/test/audit), Node `>=22.13.0`, audit (max
8 cycles), Gitleaks/Trufflehog, Renovate, and npm tag publish. CI scripts
are copied from the AgentCore image (`lib/aws/apply_prompt/reference`,
snapshotted from `feature-flags-client`). The AgentCore ARM64 image includes
Node 22 and git, so
`npm` is on PATH after deploy. Apply fails (no PR) if `npm` is missing or
`npm install` cannot sync the lockfile. Non-JS and service repos are
skipped (`non-js` / `js-service`) for human review. Do not `--apply` until
you have classified a subset.

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt \
  --prompt .ai/prompts/modernize_npm_library \
  --all-repos \
  --classify-only
```

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt \
  --prompt .ai/prompts/modernize_npm_library \
  --repos-file output/bitbucket-inventory/modernize-npm-library/repos.txt \
  --apply
```

The worker opens `chore/apply-modernize-npm-library`. It does not merge.

## Use case 6: merge modernization PRs (skill)

After those PRs have a green pull-request pipeline, merge them. Diff paths
must stay on the allowlist. Re-run if builds are still pending.

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt \
  --prompt .ai/prompts/merge_modernize_pr \
  --repos-file output/bitbucket-inventory/modernize-npm-library/repos.txt \
  --apply
```

Humans only take `non-js`, `js-service`, `needs-human`, `pipeline-failed`,
`audit-stuck`, and `tests-red`.

## Laptop loop (current local Python)

Use this when iterating on `lib/aws/apply_prompt/modernize.py` (or a file
prompt). It clones one repo under `--work-dir/<slug>`, runs the worker in
this checkout, and writes `TRACE.txt` (Bedrock clip, dropped paths, npm
test/audit/lint, pipeline problems, stuck labels). Preview does **not**
create a remote branch, push, or open a PR.

Refuses `--all-repos` and more than one repo. `--apply` still pushes from
this laptop.

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt-local \
  --prompt .ai/prompts/modernize_npm_library \
  --repos config \
  --preview \
  --work-dir /tmp/modernize-config
```

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt-local \
  --prompt .ai/prompts/modernize_npm_library \
  --repos config \
  --preview \
  --work-dir /tmp/modernize-config \
  --model-id us.amazon.ergo-1.0
```

Read `--work-dir/config/TRACE.txt` after each run. Do not use
`apply-prompt-debug` (deployed image) until this loop is green.

## Prompt debugging (direct AgentCore)

Use this when iterating on a prompt or skill against one or a few repos.
It does **not** publish to SNS and does not start Step Functions. Each slug
is `InvokeAgentRuntime` from the laptop; the command prints the JSON the
HTTP handler returns (`accepted`, `slug`, `runId`) and does not wait for
`process_one`. Watch `/aws/apply-prompt/agent` and the runs bucket for the
job outcome. Holding `/invocations` open for the full job trips the
AgentCore gateway (502).

Refuses `--all-repos` and more than 8 slugs. Fleet runs stay on
`bitbucket.apply-prompt`.

`taskToken` is omitted so the worker does not call `SendTaskSuccess`. Push
a new AgentCore image and deploy (`AGENT_RUNTIME_ATTACH`,
`AGENT_RUNTIME_IMAGE_TAG`, git tag `apply_prompt`) before this task works
against that runtime.

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt-debug \
  --prompt .ai/prompts/modernize_npm_library \
  --repos config \
  --classify-only
```

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt-debug \
  --prompt prompts/add-steps.txt \
  --files bitbucket-pipelines.yml \
  --repos my-service \
  --preview
```

Override the runtime with `APPLY_PROMPT_AGENT_RUNTIME_ARN` if you do not
want the stack output `AgentRuntimeArn`.

## Related tasks

| Task | Role |
| --- | --- |
| `aws.package-inventory` | Scan live AWS for npm package versions (not Bitbucket) |
| `bitbucket.package-bump` | Bump a package version from that inventory and open PRs |
| `bitbucket.apply-prompt` | Open-ended prompt → classify, edit files / PRs, or run a skill |
| `bitbucket.apply-prompt-local` | In-process one-repo clone + TRACE (current local Python) |
| `bitbucket.apply-prompt-debug` | Direct AgentCore invoke for prompt development (not fleet) |
| `bitbucket.review-modernize-pr` | Laptop GET of one PR vs the modernization checklist |
| `scripts/apply-prompt-agent-image.sh` | Build, verify linux/arm64, and push the AgentCore image |

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.review-modernize-pr \
  --url https://bitbucket.org/mavenmachines/config/pull-requests/14
```

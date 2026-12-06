# Apply-prompt architecture

How `bitbucket.apply-prompt` is built today, and how it should grow into
per-repo agents on AWS that can use MCP tools.

Commands, flags, and copy-paste use cases live in
[bitbucket-apply-prompt.md](bitbucket-apply-prompt.md). This file is the
system design.

| Layer | Status |
| --- | --- |
| Laptop invoke task, sequential loop, one Bedrock JSON call per repo | **Built** (`bump`) |
| Classification in that same call (`include` / `label` / `reason`) | **Built** |
| Fan-out: SNS → Step Functions Map → AgentCore (`ApplyPromptStack`) | **Wired** (AgentCore runs `process_one`; S3 bundle load is not built) |
| Laptop `apply-prompt-debug` → AgentCore | **Built** (no SNS/Map; ≤8 slugs) |
| MCP tools on the worker | **Designed, not built** |
| Prompt directory skills (branch protection, npm-library modernize, merge) | **Built** (`.ai/prompts/set_branch_protection`, `modernize_npm_library`, `merge_modernize_pr`) |

---

## Goal

Take one local instruction and apply it across many Bitbucket repositories:
decide whether the instruction applies, optionally rewrite allowed files, and
open one pull request per included repo.

Constraints that drive the shape:

- Classification and the edit are **one decision**, not two workspace passes.
- Repos are independent. The laptop loop is sequential only because the
  current process is a `for slug in slugs` on one machine.
- `--apply` opens real PRs. Plan and preview stay the default path.
- Tokens never live in the prompt or in git.

Related: `bitbucket.package-bump` is a **fixed** bump (inventory CSV → version
→ lockfile → PR). Apply-prompt is **open-ended** (prompt → model → files).
They share Bitbucket REST/Git helpers. They are not the same task.

---

## Built: laptop orchestrator

```text
invoke bitbucket.apply-prompt
        │
        ├─ load prompt file or skill directory (prompt.md + SKILL.md)
        ├─ resolve slug list (--repos | --repos-file | --all-repos)
        └─ publish one SNS job (slug list in the message)
                │
                ▼
SNS → start Lambda → Step Functions Map → AgentCore process_one

invoke bitbucket.apply-prompt-debug
        └─ InvokeAgentRuntime per slug (no SNS / Map; wait and print)
```

`--all-repos` still lists the workspace on the laptop (Secrets Manager), then
the Map runs slugs in AWS. Map `MaxConcurrency` is 8 on this stack (Bitbucket
rate limits), not an AWS limit. `--context`, `--token`, and `--work-dir` are
local-only and rejected. A declared skill (`bitbucket.branch-protection`,
`bitbucket.modernize-npm-library`, `bitbucket.merge-modernize-pr`) returns
before the file-prompt open-PR skip. Branch-protection and merge never call
Bedrock. Modernize classifies without Bedrock; `--apply` may call Bedrock
only to add extra unit tests.

```text
                    skip if open PR on chore/apply-<stem>
                    (not in --classify-only)
                              │
                              ▼
                    GET default branch + --files
                              │
              plan ───────────┤ no Bedrock; report present/missing
                              │
                              ▼
                    Bedrock Converse (system JSON contract
                    + user: prompt, context, file bodies)
                              │
              include: false ─┤ skip (no files, no commit, no PR)
                              │
              classify-only ──┤ write INCLUDE/LABEL/REASON + repos.txt
                              │
              preview ────────┤ write proposed files under --work-dir
                              │
              apply ──────────┤ clone, commit, push, create PR
                              │
                    skip if files unchanged
```

### Modes

At most one of `--preview`, `--apply`, `--classify-only`. Default is plan.

| Mode | Bedrock | Side effect |
| --- | --- | --- |
| `plan` | no | Fetch `--files`; report present vs missing |
| `preview` | yes | Local proposed files + classification + PR title/body |
| `apply` | yes | Branch `chore/apply-<prompt-stem>`, one PR per included repo |
| `classify` | yes | Membership list only (`repos.txt` / CSV / md) |

Classify-and-apply is **`--apply` (or `--preview`) with a prompt that contains
the membership rule and the edit**. `--classify-only` is only for a membership
artifact with no edits. The branch-protection skill uses the same flags
without Bedrock: `--apply` POSTs restrictions; incomplete coverage is
reported and left unchanged.

### Model contract

One JSON object, no markdown fences:

- `include` (default true) — false skips the repo and ignores `files`
- `label`, `reason`
- `files` — allowed path → **full** contents (must be in `--files`)
- `title`, `commit_message`, `body`

The **prompt** may be markdown. The **reply** must be JSON. A `.md` prompt is
fine; do not teach the model to wrap its reply in ` ```json `.

Built-in system text asks for that JSON. Classify-only uses `maxTokens` 1024;
preview/apply use 8192. Model default: `amazon.nova-pro-v1:0`. Override
with job `modelId` (Amazon models and Claude Haiku).

### Auth (built)

Bitbucket write token, first match: `--token`, `BITBUCKET_API_TOKEN`, then
Secrets Manager (`--secret-id` / `--secret-key`). REST is `Authorization:
Bearer`. Git clone/push is Basic `x-token-auth`. Bedrock uses the caller’s AWS
credentials (`bedrock:InvokeModel`).

### Skip rules (built)

- Preview/apply: open PR whose source branch name equals this run’s branch
  (exact name, not semver). Plan also reports that skip.
- `include: false`
- No file content change after the proposal
- Classify does not consult open PRs

Idempotency is that branch name. Two workers on the same slug would race; a
fan-out must keep slugs unique.

---

## Target: one worker per repo on AWS

The laptop should start a run and read a summary. Git, Bedrock, and MCP happen
in AWS.

Stack: `ApplyPromptStack` (`infrastructure/apply_prompt_stack.py`).

```text
SNS apply-prompt-jobs  (or StartExecution)
        │
        ▼
start Lambda  (returns immediately)
        │
        ▼
Step Functions Standard Map  MaxConcurrency 8
  each item: waitForTaskToken
        │
        ▼
dispatch Lambda  InvokeAgentRuntime, do not wait
        │
        ▼
AgentCore Runtime  (one session per slug)
  POST /invocations returns 200 immediately; job runs in-process
  SendTaskSuccess → Map continues
        │
        ▼
summarize Lambda  s3://…/summary.json + repos.txt
```

The Map is inline (slug list in execution input), not Distributed Map, until
payloads need S3 item readers. `waitForTaskToken` is why Step Functions is
here: the state machine pauses with no Lambda duration while AgentCore runs.

Start a run by publishing JSON to the `apply-prompt-jobs` topic (or invoking
the start Lambda / `StartExecution` with the same object):

```json
{
  "mode": "preview",
  "slugs": ["service-a", "service-b"],
  "bundleUri": "s3://apply-prompt-runs-779846793683-us-east-1/runs/<runId>/",
  "prompt": "Protect the default branch.",
  "skill": "bitbucket.branch-protection",
  "files": "",
  "workspace": "mavenmachines",
  "modelId": "amazon.nova-pro-v1:0"
}
```

`mode` is `plan` / `preview` / `apply` / `classify`. `bundleUri` is required
on the job (S3 prefix for outcomes); the worker does not load `prompt.md`
from it yet. Inline `prompt` / `skill` / `files` / `workspace` (and optional
`secretId`, `account`, `modelId`, `branch`) are forwarded Map → dispatch →
AgentCore. Omit `modelId` to use `amazon.nova-pro-v1:0`. AgentCore may
invoke Amazon models and Claude Haiku. Outputs: stack `JobsTopicArn`, `StateMachineArn`,
`RunsBucketName`, `AgentRuntimeArn`. AgentCore runs `process_one` for the
slug and `SendTaskSuccess` with that outcome. HTTP `POST /invocations` must
return 200 as soon as `slug` and `runId` are valid; holding the connection
for `process_one` trips the AgentCore gateway (~60–90s) with 502
`RuntimeClientError`. The ARM64 image has Python 3.15, Node 22, and git so
npm-library apply can run `npm install` / `npm test` / `npm audit`. At
startup the runtime writes `~/.npmrc` from Secrets Manager
`npm/access_token` (`NPM_TOKEN`). Apply still fails if `npm` is missing or
install fails.

The stack owns ECR `apply-prompt-agent` (immutable tags, scan on push).
Pipelines does not run Docker. Two deploys:

1. `AGENT_RUNTIME_ATTACH` is false. Git tag `apply_prompt` creates the repo
   (and the SNS / Map / Lambdas). AgentCore Runtime is omitted so create
   does not fail on a missing image.
2. Build and push from a laptop, then set `AGENT_RUNTIME_ATTACH` true
   (bump `AGENT_RUNTIME_IMAGE_TAG` if it is not the tag you pushed) and
   deploy `apply_prompt` again.

```bash
AWS_PROFILE=Maven-AWS/AccountAdmin scripts/apply-prompt-agent-image.sh
```

That builds `linux/arm64` with BuildKit, checks `docker image inspect` and
`uname -m` (`aarch64`), then pushes **one** Docker schema 2 manifest
(`oci-mediatypes=false`, gzip, no attestations). Do not `docker push` a
loaded image: ECR immutable tags 400 when BuildKit/containerd PUTs an OCI
index to the same tag. `--no-push` stops after the architecture check.
Default tag is `YYYYMMDDHHMMSS` (`--tag` overrides). Do not reuse an
immutable tag (`20261203` was amd64). After a push, set
`AGENT_RUNTIME_IMAGE_TAG` to that value.

Use a unique tag (not `latest`). Create the Bitbucket deployment environment
`apply_prompt` before the first tag push. Same OIDC role as `infra`.

Amazon Q Developer / AWS Transform are not this contract (this prompt, these
slugs, this JSON).

### What each worker receives

| Input | Where it comes from |
| --- | --- |
| Slug | Map item |
| Mode (`plan` / `preview` / `apply` / `classify`) | Job bundle |
| Prompt + context | S3 object(s) for the run |
| Allowed `--files` paths | Job bundle |
| Bitbucket token | Worker IAM `GetSecretValue` on the existing write-token secret, or AgentCore Identity. **Not** the laptop, **not** the prompt |
| npm registry token | Worker IAM `GetSecretValue` on `npm/access_token`; written to `~/.npmrc` at AgentCore startup. **Not** the laptop `apply-prompt-local` path |
| Bedrock | Worker role `bedrock:InvokeModel` |
| MCP (future) | `mcp.json` in the bundle; see below |

Preview artifacts go to S3 per slug, not `/tmp` on a laptop. Classify
aggregation (`repos.txt`) is a **reduce after the Map**, not a file written
during the loop.

### Identity constraint

`BedrockAgentBoundary` (roles under `/bedrock/*`) allows Bedrock, Lambda, logs,
and S3 get. It does **not** allow `secretsmanager:GetSecretValue`. An
AgentCore role created through BedrockAdmin cannot use the current Bitbucket
secret unless the boundary grows or Bitbucket is wired through AgentCore
Identity. `ApplyPromptStack` uses the CDK `Runtime` execution role (not
`/bedrock/*`) and grants `GetSecretValue` on
`bitbucket/agentAdminToken`, `bitbucket/agentWriteToken`, and
`npm/access_token`.

### Parallelism cap

Start `MaxConcurrency` around 5–10. Bitbucket REST/Git rate limits will bind
before Fargate or AgentCore does.

---

## Target: MCP with the prompt

MCP connection data is **runtime config**. Tool schemas come from MCP
`tools/list`. The prompt only says **when** to use which tools.

Do not paste `mcp.json`, `~/.cursor/mcp.json`, or tokens into the prompt.

### Job bundle

```text
runs/<id>/
  prompt.md              # task (markdown is fine)
  context/               # today's --context samples
  mcp.json               # servers + allowlist; secret ARNs only
```

Optional YAML frontmatter on `prompt.md` may **point** at `mcp.json`. It is
not a substitute for the file, and the built task does not read frontmatter
today.

```markdown
---
mcp: mcp.json
files:
  - bitbucket-pipelines.yml
---

# Add pipeline steps if this repo deploys to ECS

Use Bitbucket search if `--files` is not enough to decide.
Set `include` false when there is no ECS deploy.
```

Example `mcp.json`:

```json
{
  "servers": [
    {
      "name": "bitbucket-investigation",
      "transport": "stdio",
      "command": "uvx",
      "args": ["bitbucket-investigation-mcp"],
      "secrets": {
        "BITBUCKET_TOKEN": "arn:aws:secretsmanager:us-east-1:779846793683:secret:bitbucket/write_token"
      }
    }
  ],
  "allow": [
    "search_repository",
    "read_repository_file",
    "list_repository_commits"
  ]
}
```

### Worker loop with MCP

1. Load prompt + `mcp.json`.
2. Start only listed servers; filter to `allow`.
3. `tools/list` → Bedrock `toolConfig` (or AgentCore Gateway / Cursor SDK
   `mcpServers`).
4. User message = task. System still requires the final JSON contract.
5. Tool loop until the model stops or returns that JSON.
6. Then the same skip / preview / clone / PR path as today.

MCP implies **multiple** model turns. The JSON object remains the **last**
message, not the only one.

If the worker is a Cursor SDK agent: pass servers **inline** on
`Agent.create` / `agent.send`. They are not persisted across resume (pass
again). Inline servers replace, they do not merge. Cloud HTTP auth is redacted
before the VM; stdio `env` is a real secret in the VM.

### Split of responsibility

| Prompt | `mcp.json` / runtime |
| --- | --- |
| If ECS, include and rewrite the pipeline | Server command or URL |
| Search the repo for `aws ecs` before deciding | Auth (ARN, OAuth, headers) |
| If search finds nothing, `include` false, omit files | Tool allowlist |

Give the job only the servers it needs. A fleet-wide MCP dump is the wrong
default.

---

## Code map (built)

| Path | Role |
| --- | --- |
| `tasks/bitbucket/apply_prompt.py` | Invoke entry (SNS job) |
| `tasks/bitbucket/apply_prompt_debug.py` | Prompt-debug invoke (direct AgentCore) |
| `lib/aws/apply_prompt/enqueue.py` | SNS job publish |
| `lib/aws/apply_prompt/debug.py` | Laptop `InvokeAgentRuntime` |
| `lib/aws/apply_prompt/execute.py` | Slug loop, `_process_repo`, `process_one` |
| `lib/aws/apply_prompt/models.py` | Modes, system prompt, branch name |
| `lib/aws/apply_prompt/prompt.py` | Load files, parse model JSON → `Proposal` |
| `lib/aws/apply_prompt/bedrock.py` | Converse |
| `lib/aws/apply_prompt/targets.py` | `--repos` / `--repos-file` / `--all-repos` |
| `lib/aws/apply_prompt/report.py` | Classify-only `repos.txt` / CSV / md |
| `lib/aws/apply_prompt/bundle.py` | Prompt file or directory + `SKILL.md` frontmatter |
| `lib/aws/apply_prompt/branch_protection.py` | Default-branch restriction assess / POST |
| `lib/aws/apply_prompt/modernize.py` | npm-library classify, tests, pipeline, audit loop, PR |
| `lib/aws/apply_prompt/merge_modernize.py` | Allowlist + commit-status merge of that PR |
| `.ai/prompts/set_branch_protection/` | Membership prompt + skill |
| `.ai/prompts/modernize_npm_library/` | One-PR library modernization skill |
| `.ai/prompts/merge_modernize_pr/` | Merge that PR when CI is green |
| `lib/aws/project_catalog/bitbucket.py` | REST Bearer + Git Basic helpers |
| `infrastructure/apply_prompt_stack.py` | SNS, SFN Map, Lambdas, AgentCore Runtime |
| `lib/aws/apply_prompt_runtime/` | start / dispatch / summarize / AgentCore `process_one` |

---

## What is explicitly out of scope until built

- `--jobs N` on the laptop
- Loading the prompt bundle from `bundleUri` (job fields are inline today)
- MCP `tools/list` loop
- Reading prompt frontmatter
- Changing `BedrockAgentBoundary` so BedrockAdmin-created AgentCore roles can
  `GetSecretValue` (this stack does not need that)
- Merging this work onto `soc2` (apply-prompt stays on `bump`)

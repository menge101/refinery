# Context: how we use the `bitbucket.apply-prompt` tools

This repo (`infrastructure`) has a family of `invoke bitbucket.*` tasks that
apply one instruction across many Bitbucket repos. Our main use is building
and refining a **skilled agentic worker**. The current worker is the npm
library modernizer. Read these before acting:

- `docs/bitbucket-apply-prompt.md` (commands, flags, use cases)
- `docs/bitbucket-apply-prompt-architecture.md` (system design)
- `AGENTS.md` and `.cursor/rules/*` (quality gates, "do only what was asked")

## What a "skill" is

A skill is a directory under `.ai/prompts/<name>/` with `prompt.md` and
`SKILL.md`. A declared skill runs a **fixed Python worker**, not a Bedrock
file-edit call. For example, `modernize_npm_library` runs
`lib/aws/apply_prompt/modernize.py`.

- **`prompt.md` is not the runtime.** It states intent and completion criteria. Behavior lives in the worker, so refining the agent means editing the worker plus tests.
- Bedrock is used only for narrow jobs, such as generating missing unit tests.

Existing skills:

| Skill dir | Skill id | What it does |
| --- | --- | --- |
| `set_branch_protection` | `bitbucket.branch-protection` | POSTs default-branch restrictions. Admin token, no Bedrock. |
| `modernize_npm_library` | `bitbucket.modernize-npm-library` | Classify, then one PR per npm library (tests, Node ≥ 22.13, pipeline scanners, Renovate, lockfile, audit loop). |
| `merge_modernize_pr` | `bitbucket.merge-modernize-pr` | Merge modernize PRs when the pipeline is green and the allowlist passes. No Bedrock. |

## The tasks and when to use each

| Task | Where it runs | Use it for |
| --- | --- | --- |
| `bitbucket.apply-prompt-local` | Your laptop's current Python, one repo (`LOCAL_MAX_SLUGS = 1`), clone under `--work-dir/<slug>`, writes `TRACE.txt`, no push unless `--apply` | **Inner dev loop.** Iterate on `modernize.py` with `--preview`. Read `TRACE.txt`. Compare against the skill goals, not TRACE-green. Patch, re-run. |
| `bitbucket.apply-prompt` | Local CLI resolves slugs, publishes **one SNS job** → Start Lambda → Step Functions Map (MaxConcurrency 8) → dispatch Lambda → AgentCore runtime → `process_one` per slug → `SendTaskSuccess` → summarize Lambda writes `summary.json` and `repos.txt` to S3 | **Fleet runs.** `--all-repos`, `--repos-file`, or `--repos`. Modes: plan (default), `--preview`, `--apply`, `--classify-only`. |
| `bitbucket.apply-prompt-debug` | Laptop calls `InvokeAgentRuntime` per slug, no SNS or Map, ≤ 8 slugs, refuses `--all-repos` | **Test the deployed image** on a few repos. Do this only after the local loop is good. |
| `bitbucket.review-modernize-pr` | Laptop, reads a PR by `--url` | **Explain a red PR.** Checklist of files, Node, scanners, labels. Not for board status. |
| `bitbucket.package-bump` | Laptop | A different, fixed tool (inventory CSV → version bump → lockfile → PR). Not open-ended. |

### Modes (pass at most one)

- no flag = **plan**: no Bedrock, no writes, reports present vs missing files.
- `--preview`: proposed files and `INCLUDE.txt` / `LABEL.txt` / `REASON.md` / `PR_*` under `--work-dir`. No git or PR.
- `--apply`: commit on `chore/apply-<prompt-stem>` and open a PR. **Never pass `--apply` until the user says so.**
- `--classify-only`: classify only, writes `output/bitbucket-inventory/<stem>/`.

### Use cases in `docs/bitbucket-apply-prompt.md`

1. Classify only, to see which repos a prompt applies to.
2. Apply to a fixed list with no classification.
3. Classify, then apply.
4. Default-branch protection (skill).
5. Modernize npm libraries (skill).
6. Merge modernization PRs (skill).

## Workflow: build and refine the worker

1. **Pick a corpus.** For npm libraries, use `output/package-inventory/mavenmachines-org.md` under `## All packages`. The package name is not always the Bitbucket slug (e.g. `geolocation` returns 404). Skip deprecation candidates unless told otherwise.
2. **Run local preview, one repo at a time:**
   `AWS_PROFILE=Maven-AWS/AccountAdmin uv run invoke bitbucket.apply-prompt-local --prompt .ai/prompts/modernize_npm_library --repos <slug> --preview --work-dir /tmp/modernize-<set> --model-id <id>`
   Run from the repo root, or `invoke` fails to spawn. Default model is `amazon.nova-pro-v1:0`.
3. **Score the clone against the skill goals** (tests, Node floor, pipeline scanners, Renovate, audit, lint). **TRACE-green does not mean success.**
   - Labels like `tests-red`, `audit-stuck`, and `lint-red` can be correct outcomes.
   - Do not "fix" pre-existing app lint or tests by rewriting application code.
4. **Patch `modernize.py` and its tests.** Keep existing tests, add only missing scanners, and never overwrite existing pipeline steps. Do not add Jest on top of an existing non-Jest runner.
5. **Re-run the whole accumulated corpus after each patch.** Every fix must not regress earlier repos.
6. **Run the quality gates before calling work done** (all must pass):
   `uv run ruff format --check .`, `uv run ruff check .`, `uvx ty check`, `uv run pytest` (100% coverage of `lib` and `tasks`).
7. **Only then** consider the AgentCore path.

Lessons from the corpus loop:

- Host Node 26 breaks mocha/yargs and eslint 8. The worker prefers nvm Node 22 (`MODERNIZE_NODE_BIN`).
- Every npm command has a timeout (test 180s, install 300s, and so on). Hangs such as Firestore-emulator tests become `tests-red`, not a stuck run.
- Retry `npm install` with `--legacy-peer-deps` on ERESOLVE.
- Skip eslint-family audit bumps.
- Run `npm run build` before `npm test` when `scripts.build` exists.
- A Bitbucket 404 is a skip (`not-found`), not a crash.

## Workflow: deploy and run on AgentCore

The stack is `ApplyPromptStack` in `infrastructure/apply_prompt_stack.py`. The runtime is an ARM64 container (Python 3.13, Node 22, git) in ECR `apply-prompt-agent`. **Ask before deploying or pushing an image.**

1. Build and push from a laptop. The ECR repo has **immutable tags**, so use a new unique tag every time:
   `AWS_PROFILE=Maven-AWS/AccountAdmin scripts/apply-prompt-agent-image.sh` (`--no-push` to stop after the arch check, `--tag` to override).
2. Set `AGENT_RUNTIME_IMAGE_TAG` in `apply_prompt_stack.py` to the pushed tag. **Do not bump it before the push**, or the deploy fails on a missing image.
3. Deploy with the git tag `apply_prompt` (Bitbucket deployment environment `apply_prompt`). Run `cdk diff` first.
4. Sanity-check on a few repos with `apply-prompt-debug`.
5. Fleet run:
   `uv run invoke bitbucket.apply-prompt --prompt .ai/prompts/modernize_npm_library --repos-file <list> --apply`
   Then read `s3://apply-prompt-runs-779846793683-us-east-1/runs/<runId>/summary.json` and `outcomes/<slug>.json`.
6. Check the Step Functions execution and CloudWatch logs (`/aws/apply-prompt/agent`).

Runtime requirements and past failures:

- **`POST /invocations` must return 200 immediately.** The job runs in a background thread, and Step Functions completes via `SendTaskSuccess`. Holding the connection returns a 502 `RuntimeClientError` from the AgentCore gateway (~60–90s).
- **Private `@mavenmachines/*` installs need npm auth.** At startup the runtime reads Secrets Manager `npm/access_token` (`NPM_TOKEN`) and writes `~/.npmrc`. The runtime role needs `GetSecretValue` on it. This must **not** run on the laptop local path.
- AWS profile `Maven-AWS/AccountAdmin`, region `us-east-1`.

## Rules for the session

- Do exactly what was asked. No extra deploys, AWS writes, commits, or PRs.
- Do not `--apply` or open PRs until the user says so.
- Do not commit unless asked.
- If the working tree is dirty, ask before editing.
- Never invent CloudFormation `AWS::` types. Use an SDK `AwsCustomResource` if there is no `Cfn*` L1.
- If something is not possible with the tools or permissions available, say so and stop. Do not substitute another approach.
- Do not revert user edits to `prompt.md`.
# Skilled worker workflow

## Purpose

Refinery is where skilled workers are defined, refined, and prepared for use. An
application should consume a worker through a versioned job contract, not by
importing the worker's source code or knowing its AgentCore runtime ARN.

A worker release is more than a prompt or model. It includes:

- `prompt.md` with intent and completion criteria;
- `SKILL.md` with the skill id and `worker: module:callable`;
- the Python worker and its tests;
- the container image and runtime configuration;
- model, environment, secrets, and IAM requirements;
- an input/output contract and a version.

The Bitbucket apply-prompt worker is one reference runtime configuration. The
workflow below applies to any worker that follows the same contract.

## Lifecycle at a glance

```text
Refinery                              AWS                                  Application
---------                             ---                                  -----------
prompt + worker + tests
        |
        | refine locally
        v
versioned worker release --------> AgentCore runtime ARN
                                         |
                                         | register label + version
                                         v
                                  DynamoDB worker registry
                                         ^
                                         | resolve label
Application --> job --> SNS --> Step Functions --> Dispatch
                                                      |
                                                      v
                                               worker executes
                                                      |
                                         outcome / artifacts / emit
                                                      |
                                                      v
                                                 S3 results
                                                      |
Application <-------------- status/result retrieval -+
```

## 1. Define and refine the worker

A skill lives in `.ai/prompts/<name>/`:

```markdown
---
skill: my-task
worker: lib.workers.my_task:run
---
```

The worker receives a `TaskRequest` and returns a `TaskResult`. The request
contains the loaded skill, workspace, work directory, model id, job/run ids,
input, and metadata. The result contains status, detail, artifacts, structured
output, and optional emitted jobs.

Use the local harness for the inner loop:

```bash
uv run invoke refine.local \
  --skill .ai/prompts/my_task \
  --workspace /path/to/representative/workspace \
  --work-dir /tmp/refine-my-task \
  --input '{"documentUri":"s3://example/input.pdf"}'
```

The harness writes `TRACE.txt` and, when the worker emits follow-up jobs,
`EMIT.json`. A green trace is not sufficient: compare the output and artifacts
with the completion criteria in the target `prompt.md`.

Refine against a corpus rather than one example:

1. Read the target prompt, skill, worker, and existing tests.
2. Select representative workspaces, including edge and failure cases.
3. Run every case and record the baseline.
4. Score output and artifacts against the prompt, not merely the exit status.
5. Patch the worker and tests.
6. Re-run the entire corpus after each change to catch regressions.
7. Run `ruff format --check`, `ruff check`, `ty check`, and `pytest`.

The `refine_worker` skill in `.ai/prompts/refine_worker/` starts this workflow.
Its worker runs one target skill/workspace case and returns the target result;
the prompt describes the iterative code-and-test loop for the person or agent
refining the worker. It does not edit code itself.

## 2. Package and deploy an immutable release

Once local refinement is complete, build the worker runtime image and deploy an
AgentCore runtime. The shared runtime loads `WORKER_MODULE=module:callable`;
purpose-built images can implement the HTTP/task-token contract directly.

Use immutable image tags and record the source revision, image URI, worker
version, and runtime ARN as one release. Keep the previous release available for
rollback. Do not build, push, or deploy without an explicit request.

`WorkerRuntimeConfig` describes the runtime image, environment, secrets, model
access, and logging. The orchestration stack supplies jobs, the registry, run
storage, and the task-token callback; the worker image owns the work.

## 3. Register an immutable release and promote it

Deployment and registration are separate operations. Registration does not
create a runtime.

After the runtime exists, register a **new immutable release label**. The
release manifest records the worker name, semantic version, runtime ARN, image
URI/digest, Git SHA, prompt/skill hash, model id, contract version, and creation
time:

```bash
uv run invoke refine.release.register \
  --worker invoice-extract \
  --version 1.0.0 \
  --runtime-arn arn:aws:bedrock-agentcore:us-east-1:779846793683:runtime/<id> \
  --image-uri <ecr-image-uri> \
  --git-sha <full-git-commit-sha> \
  --model-id amazon.nova-pro-v1:0 \
  --skill .ai/prompts/invoice_extract \
  --manifest output/releases/invoice-extract-v1-0-0.json
```

`--skill` computes the prompt/skill hash from `prompt.md` and `SKILL.md`. A
precomputed `--skill-sha256` can be supplied instead. Release labels are derived
as `<worker>-v<version>` and cannot be overwritten. `refine.worker.register` is
legacy tooling for mutable, non-release labels; it cannot overwrite a release or
alias.

The runtime image must contain the exact skill directory used to compute the
hash and set `SKILL_DIR` to it. Otherwise the runtime can accept a per-job
prompt, which is an unversioned input and breaks release reproducibility.

For a movable environment pointer, promote an alias after the candidate passes
smoke tests:

```bash
uv run invoke refine.release.promote \
  --alias invoice-extract-prod \
  --release invoice-extract-v1-0-0
```

Applications may submit either an immutable release label or an alias. At run
start, Refinery resolves each worker label once, pins the runtime ARN, release
manifest, and release model id into every job, and dispatch uses that pin for
the life of the run.
Retrying a job therefore cannot silently move it to a newer release. Unknown or
disabled labels fail; they do not fall back to another worker.

Inspect and roll back with:

```bash
uv run invoke refine.release.show --label invoice-extract-prod
uv run invoke refine.release.list
uv run invoke refine.release.rollback --alias invoice-extract-prod
```

An alias retains one previous target, so promotion and rollback are explicit
operations and old release entries remain available. Rollback affects new runs;
it does not rewrite jobs that have already been dispatched.

## 4. Submit work from an application

The application needs to know only:

- the worker label/version;
- the input schema;
- the result contract;
- a correlation id linking the run to its own business operation.

Publish a generic job message to the jobs SNS topic:

```json
{
  "runId": "01J...",
  "jobs": [
    {
      "id": "invoice-123",
      "worker": "invoice-extract-v1-0-0",
      "input": {
        "documentUri": "s3://my-application/invoices/123.pdf"
      }
    }
  ]
}
```

Generate and store `runId` in the application; publishing to SNS does not return
the orchestrator's generated id. Keep job ids unique within the run. Pass S3
references or other stable references for large inputs instead of embedding
large payloads in SNS.

Use an immutable release label when a run must be reproducible. Use an alias
only when the application intentionally wants “current production”; the alias
is resolved once at run start, so a promotion cannot change that run halfway
through.

For an application in another account or trust boundary, put an authenticated
API or event facade in front of the jobs topic rather than distributing broad
SNS permissions.

## 5. Retrieve status and results

The current runtime writes, for a generic run without a bundle prefix:

```text
s3://<runs-bucket>/runs/<runId>/outcomes/<jobId>.json
s3://<runs-bucket>/runs/<runId>/summary.json
```

An outcome contains `status`, `detail`, `output`, `artifacts`, emitted-job
references, and release provenance: `worker`, `runtimeArn`, `workerVersion`,
`workerImageUri`, `modelId`, `release`, and `parentRelease` when present. The
`release` object is the immutable manifest used for that job. For the current
implementation, an application can poll these objects. AgentCore invocation is
asynchronous; the HTTP acceptance response is not the worker result.

For a product-grade interface, add a facade with two operations:

```text
start_worker(worker, input) -> runId
get_worker_run(runId) -> pending/running/succeeded/failed + output
```

That facade can maintain a status table and publish completion events or
webhooks. Applications should not need direct knowledge of Step Functions
execution names, task tokens, or AgentCore sessions.

## 6. Handle follow-up jobs

Use `TaskResult.emit` when a worker discovers additional work dynamically:

```python
TaskResult(
    status="ok",
    emit=(EmittedJob(worker="next-worker-v1-0-0", input={"documentId": "doc-123"}),),
)
```

The shared runtime publishes emitted jobs with the same `runId`, a
`parentJobId`, the parent release for lineage, and an incremented hop count.
Local refinement writes them to `EMIT.json` instead of publishing them. Prefer
immutable release labels in `EmittedJob.worker`; if an alias is emitted, the
child run resolves that alias when the child starts.

For a fixed business process, keep the sequence in the application or an
explicit workflow. Use worker-emitted jobs for dynamic fan-out. A parent job
finishing does not prove that its children finished; track child job ids and
`parentJobId` separately.

## Versioning and refinement after deployment

A deployed release is never edited in place. Refinement produces a new
immutable release, even when only the prompt or model changes.

1. **Create a candidate.** Choose a new semantic version and build/deploy a
   separate runtime when the code or runtime configuration changes.
2. **Register once.** `refine.release.register` derives the release label and
   rejects an existing label. Keep the manifest and old runtime available.
3. **Evaluate the candidate.** Run the accumulated corpus and quality gates.
   Add production failures to that corpus before the next refinement.
4. **Promote explicitly.** After smoke tests, move an alias with
   `refine.release.promote`, or change the application's release-label
   configuration. Existing runs remain pinned; new runs use the new release.
5. **Roll back by re-pinning.** `refine.release.rollback` swaps an alias to its
   previous release. Never rebuild or overwrite the old release.

The release manifest is the unit of reproducibility:

```json
{
  "contractVersion": "1",
  "worker": "invoice-extract",
  "label": "invoice-extract-v1-0-0",
  "version": "1.0.0",
  "runtimeArn": "arn:aws:bedrock-agentcore:...:runtime/<id>",
  "imageUri": "<account>.dkr.ecr.us-east-1.amazonaws.com/worker:20261224120000",
  "imageDigest": "",
  "gitSha": "<40-or-64-character-commit>",
  "skillSha256": "<prompt-and-skill-hash>",
  "modelId": "amazon.nova-pro-v1:0",
  "createdAt": "2026-12-24T00:00:00+00:00"
}
```

Outcomes record this manifest, so a result can be tied back to the runtime,
image, source revision, prompt/skill content, and model that produced it.
Production outcomes are inputs to the next candidate's evaluation corpus; they
do not modify the running worker.

## Worker/application boundary

| Worker owns | Application owns |
| --- | --- |
| Domain-specific reasoning or transformation | Business transaction and user experience |
| Structured output and artifact references | Request authorization and validation |
| Explicit, documented external side effects | Long-term business persistence |
| Failure reporting through `TaskResult` | Idempotency, retry policy, compensation, and notifications |
| Narrowly scoped runtime permissions | Audit and access to application data |

Prefer returning output and letting the application commit business state. If a
worker must mutate an external system, document the side effect and make the
operation idempotent. Pass references and scoped credentials; do not put
secrets in job input.

## If the consumer is another agent

Expose two tools rather than one long-blocking tool:

```text
start_worker(worker, input) -> runId
get_worker_result(runId) -> status/output/artifacts
```

The agent can start a job, continue other work, and retrieve the result later.

## Operational checklist

Before an application depends on a worker:

- its input/output contract and version are documented;
- local corpus runs meet the prompt's completion criteria;
- worker tests and repository quality gates pass;
- the image and runtime are deployed and an immutable release is registered;
- the release manifest records the runtime, image, Git SHA, skill hash, model,
  and contract version;
- an alias, if used, points at the intended release and has a rollback target;
- unknown/disabled worker behavior is understood;
- `runId` uniqueness and duplicate-request handling are defined;
- result retrieval, failure handling, retries, and timeouts are implemented;
- emitted children use release labels when chaining must be reproducible;
- logs, metrics, alarms, and cost limits are in place;
- old releases and their runtimes are retained for rollback.

## What is not turnkey yet

The generic runtime, registry, local harness, and emitted-job contract exist, but
the following still need explicit implementation and verification:

- a repeatable worker image build/deploy pipeline feeding the release registry,
  including baking the exact skill directory and setting `SKILL_DIR`;
- an application-facing status/result API and completion callback;
- an end-to-end duplicate-submission/idempotency contract;
- deployed verification of a registered worker, run-start pinning, and emitted
  follow-up jobs.

Start with one thin vertical slice: publish one immutable worker, submit one
external job, retrieve its outcome, and demonstrate rollback. Then reuse that
same integration pattern for additional workers.
---
skill: refinery.refine-worker
worker: lib.workers.refine_worker:run
---

# Worker refinement case runner

Runs one target skill against the outer workspace through the local refinement
harness. It does not edit the target worker, call AWS, or publish follow-up jobs.
Use the accompanying `prompt.md` for the iterative refinement loop.

## Input

`TaskRequest.input` must be a JSON object:

```json
{
  "skill": ".ai/prompts/my_task",
  "input": {"documentUri": "s3://example/input.pdf"}
}
```

- `skill` is required. Relative paths resolve from the process working
  directory, normally the Refinery repository root.
- `input` is optional and is passed to the target as `TaskRequest.input`.
- The outer `TaskRequest.workspace` is passed to the target as its workspace.
- The outer `TaskRequest.model_id` is passed to the target.

The target must not be this `refine_worker` skill; recursive case running is
rejected.

## Execution

The worker loads the target skill, then calls `refine_local` with a target work
directory at `<outer work_dir>/target`. The target therefore gets its own
`TRACE.txt` and, when applicable, `EMIT.json`.

## Versioning and release use

A successful refinement is a candidate for a new immutable release; never edit
a deployed release in place. After the runtime is deployed separately, register
the release and, when requested, promote an alias:

```bash
uv run invoke refine.release.register \
  --worker my-task \
  --version 1.2.0 \
  --runtime-arn <runtime-arn> \
  --image-uri <image-uri> \
  --git-sha <full-git-sha> \
  --model-id amazon.nova-pro-v1:0 \
  --skill .ai/prompts/my_task \
  --manifest output/releases/my-task-v1-2-0.json

uv run invoke refine.release.promote \
  --alias my-task-prod \
  --release my-task-v1-2-0

uv run invoke refine.release.rollback --alias my-task-prod
```

Release labels are `<worker>-v<version>` and cannot be overwritten. The manifest
records the runtime, image, Git SHA, prompt/skill hash, model id, and contract
version. `refine.release.show` and `refine.release.list` inspect them.

The runtime image must contain the exact skill directory used to compute the
hash and set `SKILL_DIR` to it. If `SKILL_DIR` is absent, the shared runtime can
use a per-job prompt, which is not pinned by the release.

Applications should submit a release label for reproducible runs. An alias is a
mutable pointer for explicit promotion; the start Lambda resolves each worker
label once at run start and pins the runtime ARN, release manifest, and release
model id into every job. Retries keep that pin. `refine.worker.register` is
legacy tooling for non-release labels and cannot overwrite releases or aliases.

When a worker emits follow-up jobs, use immutable release labels in
`EmittedJob.worker` for deterministic chains. An emitted alias is resolved when
the child starts. The child outcome records the parent release for lineage.

## Result

`TaskResult.status` and `TaskResult.detail` reflect the target result. The
output contains:

```json
{
  "skill": "my-task",
  "worker": "lib.workers.my_task:run",
  "result": {
    "skill": "my-task",
    "status": "ok",
    "detail": "...",
    "trace": "/path/to/target/TRACE.txt",
    "artifacts": [],
    "output": null,
    "emit": []
  }
}
```

`TaskResult.artifacts` includes the target trace followed by target artifacts.
Target emitted jobs remain in the target result and `EMIT.json`; they are not
returned as this worker's `emit` and are never published by this skill.

Invalid input, a missing target skill, a recursive target, or a target setup
failure returns `status: failed` with a diagnostic detail.
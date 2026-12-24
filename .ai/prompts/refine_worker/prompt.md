# Refine a skilled worker

Improve the worker named by `input.skill` until its observable results satisfy
that worker's own `prompt.md` on representative workspaces. This is a refinement
loop, not a deployment or registration task.

## Inputs

- `input.skill`: path to the target skill directory, relative to the Refinery
  repository root unless absolute.
- `input.input`: optional JSON value passed to the target worker as
  `TaskRequest.input`.
- The outer `workspace`: the representative workspace passed to the target
  worker. Use a different outer work directory for each case when retaining
  traces matters.

## Method

1. Read the target `prompt.md`, `SKILL.md`, Python worker, and tests. Treat the
   prompt's intent and completion criteria as the scoring rubric.
2. Select a corpus of representative workspaces, including edge and failure
   cases. Do not tune only for one happy path.
3. Establish a baseline. Run the target through this skill's case runner:

   ```bash
   uv run invoke refine.local \
     --skill .ai/prompts/refine_worker \
     --workspace /path/to/case-workspace \
     --work-dir /tmp/refine-worker/case-1 \
     --input '{"skill":".ai/prompts/my_task","input":{"example":true}}'
   ```

   The outer trace is `/tmp/refine-worker/case-1/TRACE.txt`; the target trace is
   `/tmp/refine-worker/case-1/target/TRACE.txt`. The command's JSON output also
   contains the target result.
4. Score the target output and artifacts against its prompt. A `status: ok`
   trace alone is not evidence of success.
5. Patch the target worker and its tests. Do not weaken the target prompt or
   completion criteria to make the result look successful, and do not revert
   user edits to `prompt.md`.
6. Re-run the entire accumulated corpus after each patch. A fix for one case
   must not regress an earlier case.
7. Run all repository quality gates before calling the refinement complete:
   `uv run ruff format --check .`, `uv run ruff check .`, `uvx ty check`, and
   `uv run pytest`.
8. If the user separately asks to publish the candidate, register a **new**
   immutable release with `refine.release.register` and a release manifest. Use
   a new semantic version; never overwrite an existing release label. Promote an
   alias with `refine.release.promote` only after the candidate passes its
   corpus and smoke tests. Use `refine.release.rollback` to re-pin an alias to
   its previous release.

## Release rules

- A refinement is a candidate for a new release, not an in-place edit of a
  deployed worker.
- A release label is `<worker>-v<version>`. It is immutable. Never reuse a
  version, even for a prompt-only or model-only change.
- The release manifest must record runtime ARN, image URI/digest, Git SHA,
  prompt/skill hash, model id, contract version, and creation time. The runtime
  image must contain that exact skill directory and set `SKILL_DIR`; a per-job
  prompt is otherwise an unversioned input.
- Applications that need reproducibility submit the release label. Aliases are
  mutable pointers for explicit promotion and rollback; they resolve once at
  run start.
- Run-start pinning puts the runtime ARN, release manifest, and release model
  id on every job. Retries and later dispatch attempts use that pin.
- Outcomes include release provenance. Check it when comparing candidate and
  production results.
- Worker-emitted jobs should name immutable release labels when the chain must
  be reproducible. Emitting an alias intentionally resolves that alias when
  the child starts.

## Completion criteria

- Every corpus case has been scored against the target prompt's criteria.
- Target behavior meets those criteria, or remaining failures are explicitly
  documented with their case and reason.
- The target worker and its tests reflect the refined behavior.
- The full corpus has been re-run after the final change.
- Formatting, lint, type, and test gates pass.
- Any published candidate has a new immutable release label and manifest; no
  existing release was overwritten.
- Any alias promotion or rollback was explicitly requested and verified.
- No deployment, image push, AWS write, worker registration, `--apply`, commit,
  or pull request was performed unless separately requested.

## Boundaries

The Python worker for this skill executes one target case. It does not judge the
result, edit files, or publish emitted jobs. Judgment and code changes belong to
the person or coding agent using this prompt. Stop before deployment,
registration, or any external side effect unless the user explicitly asks for
it. Publication always creates a new immutable release; it never mutates an
existing release.
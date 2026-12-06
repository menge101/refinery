# Post-move cleanup prompt

Use this once `refinery/` has been moved out of the `infrastructure` repo into
its own repository (GitHub). Paste the prompt below into a new agent session
opened at the new project root. Do the phases in order and stop after each one
to report. Phases 0 to 2 can run on their own. Phases 3 and later change
behavior, so confirm with the user before starting each of them.

## Prompt

```text
You are cleaning up "refinery", a project that was copied out of the
`infrastructure` repo. It was copied 1:1 and only lightly edited. Nothing in it
has been run end to end since the copy.

Read first, in this order: context.md, AGENTS.md, docs/copy-manifest.md,
docs/bitbucket-apply-prompt.md, docs/bitbucket-apply-prompt-architecture.md,
.cursor/rules/*.

Rules: AGENTS.md applies. Do only what each phase asks. Do not deploy, push an
image, run any AWS write, pass --apply, open PRs, or commit unless I say so. If
the working tree is dirty, ask before editing. If something is not possible with
the tools or credentials you have, say so and stop.

Phase 0: baseline
- Confirm the Python toolchain: `uv python install 3.15.2`, then `uv lock` and
  `uv sync --all-groups`. If 3.15.2 or any dependency cannot be resolved, report it and stop.
- Run the four gates from AGENTS.md and report every failure. The copy was never run under
  3.15, so expect some. Known unverified items: the `python:3.15-slim-bookworm` image tag
  in infrastructure/apply_prompt_runtime/Dockerfile, ruff `target-version = "py315"` (preview
  warning), and tests that assert Python versions.
- Fix only what the move or the Python upgrade broke. Do not trim code yet.

Phase 1: restore coverage
- Trim first. Use `uv run pytest --cov=lib --cov=tasks --cov-report=term-missing` to find code
  that is no longer relevant. Likely candidates: unused functions in `lib/aws/bitbucket/` (it was
  shared with tools that were left behind, such as package-bump and the project catalog), and
  `scripts/retag-unchanged-stacks.sh` plus its test if they are no longer wanted (see phase 4).
  Remove dead code and its tests. Do not remove anything the skills in `.ai/prompts/` or the
  `bitbucket.*` invoke tasks reach.
- Then add the missing tests. Test doubles must match the installed library (see
  .cursor/rules/verify-test-mocks.mdc).
- Restore `--cov=lib --cov=tasks --cov-report=term-missing --cov-fail-under=100` to `addopts`
  in pyproject.toml. The gates must pass.

Phase 2: remove references to the old project
- Search for and fix: `infrastructure` repo mentions, `bitbucket.package-bump` (in
  docs/*.md, context.md, and the "package-bump@local" commit email in lib/aws/bitbucket/git.py),
  the old account id `779846793683`, the AWS profile `Maven-AWS/AccountAdmin`, the
  `source_code` tag URL and `environment=administration` tag in
  infrastructure/apply_prompt_stack.py, and "Python 3.13" in context.md.
- Hardcoded names that carry the old account: `RUNS_BUCKET_NAME` in both
  infrastructure/apply_prompt_stack.py and lib/aws/apply_prompt/enqueue.py (keep them in sync),
  and the docs and context.md examples.
- Do NOT change `lib/aws/apply_prompt/reference/` or the Bitbucket API code. Those
  describe and operate on the Bitbucket repos this tool targets, which are unchanged.
- context.md was written by the project owner. Edit only the statements that are now
  false, and list each change.

Phase 3: rename (only if I give you the new name)
- If the project, stack, or package names change, update everything together: the python
  package paths, ApplyPromptStack's id, ECR repo `apply-prompt-agent`, runtime name
  `applyPrompt2`, the runs bucket, the log group, the secret names, `AGENT_RUNTIME_*` constants,
  Dockerfile COPY paths, scripts/apply-prompt-agent-image.sh, test assertions, the `.ai` skills'
  paths, and the docs. Rename in small steps and re-run the gates after each one.

Phase 4: GitHub
- Convert bitbucket-pipelines.yml into workflows under .github/workflows/:
    quality: ruff format --check, ruff check, ty check, pytest, cdk synth
    security: gitleaks, trufflehog (with scripts/ci/trufflehog-allowlist.txt), semgrep,
              pip-audit, trivy (carry over what the Bitbucket file has)
    deploy:   `cdk deploy ApplyPromptStack` through GitHub OIDC with
              aws-actions/configure-aws-credentials (needs `permissions: id-token: write`)
- Delete scripts/ci/assume-oidc-role.sh once nothing uses it. It reads the Bitbucket-only
  BITBUCKET_STEP_OIDC_TOKEN.
- Decide with me what replaces the Bitbucket deploy git tag `apply_prompt`: a GitHub
  Environment, a tag trigger, or a manual workflow_dispatch.
- scripts/retag-unchanged-stacks.sh and tests/unit/test_retag_unchanged_stacks.py are tied
  to Bitbucket tag deploys and the old repo's stack list. Ask me whether to adapt them to
  GitHub or delete them with their test. If you delete them, update the README layout.
- Do not create the IAM role or the GitHub OIDC trust in AWS. Write down what is needed and
  hand it to me.
- Update `.gitignore`, renovate.json, .gitleaks.toml, and the README for GitHub.

Phase 5: new-account readiness (report only; do not deploy)
- List what the first deploy to the new account needs: `cdk bootstrap`; Bedrock model access for
  the model families in AGENT_RUNTIME_MODEL_FAMILIES and DEFAULT_MODEL_ID; AgentCore availability in
  the region; the three secrets the stack reads (bitbucket/agentAdminToken,
  bitbucket/agentWriteToken, npm/access_token), which the stack does not create; S3 bucket-name
  uniqueness; and the first-deploy order (AGENT_RUNTIME_ATTACH=False, build and push the image
  with scripts/apply-prompt-agent-image.sh, set AGENT_RUNTIME_IMAGE_TAG, then
  AGENT_RUNTIME_ATTACH=True).
- Run `uv run cdk synth` with placeholder credentials and report the result.

Finish each phase with: what changed, which gates passed, and what you left for me.
```

## Reference: places that mention Python versions

`.python-version`, `pyproject.toml` (3 places), `infrastructure/apply_prompt_runtime/Dockerfile`
(comment and `FROM`), the docstring in `infrastructure/apply_prompt_stack.py`,
`docs/bitbucket-apply-prompt-architecture.md`, `context.md`,
`tests/unit/test_apply_prompt_runtime.py`, `tests/docker/test_apply_prompt_agent_image.py`, and
`uv python install` lines in the CI config.

## Reference: where the source repo is not mirrored

The `infrastructure` repo keeps working as it is. Changes made in refinery do not flow
back, and changes there do not flow here.

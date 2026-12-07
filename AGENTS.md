# Agent guidelines

Read [context.md](context.md) first. It explains the tools, the dev loop, and
the session rules. Commands and design live in
[docs/bitbucket-apply-prompt.md](docs/bitbucket-apply-prompt.md) and
[docs/bitbucket-apply-prompt-architecture.md](docs/bitbucket-apply-prompt-architecture.md).

For the post-move cleanup, use [docs/post-move-cleanup.md](docs/post-move-cleanup.md).

## Quality gates

A code change is not complete until all of the following pass with a clean result:

- `uv run ruff format --check .`
- `uv run ruff check .`
- `uvx ty check`
- `uv run pytest`

Coverage is not enforced yet. Restoring `--cov` with `--cov-fail-under=100` over
`lib` and `tasks` is tracked in `docs/post-move-cleanup.md`. Do not add
coverage options to `pyproject.toml` outside that task.

Fix any failures before considering the work done. Do not leave formatting,
lint, type, or test regressions for a follow-up.

## Do only what was asked

Do exactly the requested work. Do not add extra steps, deploys, AWS writes,
commits, PRs, or "helpful" follow-ons. If a request could mean "write a tool" or
"run it now", write the tool and do not execute it until asked. If unsure
whether to do more, ask.

- Do not pass `--apply` or open PRs until the user says so.
- Ask before building or pushing an image, or deploying.

## Working tree

If the working branch is not clean (uncommitted or unstaged changes), ask for
confirmation before making further changes. Do not start editing until the user
confirms.

## CloudFormation types must be real

Do not invent CloudFormation `AWS::` types. If installed `aws-cdk-lib` has no
`Cfn*` L1 for a type, CloudFormation does not have it. Use an SDK
`AwsCustomResource`. `tests/unit/test_cfn_resource_types.py` fails when
`CfnResource(type="AWS::...")` is not a real L1.

## Mocks must match real library behavior

Test doubles must only use methods and arguments that exist on the installed
library. See `.cursor/rules/verify-test-mocks.mdc`.

## Skills

A skill is a directory under `.ai/prompts/<name>/` with `prompt.md` and
`SKILL.md`. `prompt.md` states intent and completion criteria; the behavior lives
in the Python worker (for example `lib/aws/apply_prompt/modernize.py`). Do not
revert user edits to `prompt.md`.

## GitHub Actions

Keep workflows clear and simple, even when that means more YAML. Prefer
separate jobs with explicit steps over conditional logic that switches
behavior based on the triggering ref. When a workflow should run for only one
trigger, use a separate workflow file instead of job-level `if` conditions. Do
not optimize for fewer lines at the cost of readability.

## Reference-only AgentCore worker

The existing AgentCore worker is reference material for the new direction. It
will not be run against Bitbucket code repos, so do not preserve Bitbucket
target-repo compatibility when updating shared tooling. The Bitbucket-specific
content will be removed later. The `bitbucket/*` and `npm/access_token` secrets
are legacy and are not needed in the new environment.

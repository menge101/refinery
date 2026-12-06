---
skill: bitbucket.merge-modernize-pr
secret_id: bitbucket/agentWriteToken
---

# Merge a modernization pull request

Worker skill. No Bedrock. Auth is the write token
(`bitbucket/agentWriteToken` unless `--secret-id` overrides).

Looks for an open PR from `chore/apply-modernize-npm-library` (not this
prompt's branch name). Does not clone.

## Decision

| Label | When | Apply |
| --- | --- | --- |
| `no-pr` | no open modernization PR | skip |
| `needs-human` | diff has a path outside the allowlist | skip |
| `pipeline-pending` | commit statuses missing, in progress, or stopped | skip |
| `pipeline-failed` | a commit status is FAILED | skip |
| `ready` | at least one SUCCESSFUL status, none failed/in progress, allowlist ok | merge |

`--apply` POSTs Bitbucket merge (`merge_commit`, close source branch) only
when `ready`. Re-run this skill to pick up pipelines that finish later.

Allowlist: `package.json`, lockfiles, `bitbucket-pipelines.yml`,
`renovate.json`, Jest/ESLint/tsconfig, `scripts/npm-auth.sh`, `scripts/ci/`,
`tests/`, `test/`, `__tests__/`.

Do not rewrite git history. Do not treat an LLM review as the merge gate.

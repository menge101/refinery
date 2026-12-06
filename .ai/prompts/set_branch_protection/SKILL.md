---
skill: bitbucket.branch-protection
secret_id: bitbucket/agentAdminToken
---

# Bitbucket default-branch protection

Worker skill. The apply-prompt runtime executes these steps; Bedrock is not
used. Auth is the admin token (`bitbucket/agentAdminToken` unless
`--secret-id` / `--token` overrides). Scope: `admin:repository:bitbucket`.

## 1. Default branch

`GET /2.0/repositories/{workspace}/{slug}`

Use `mainbranch.name`. Do not assume `main`.

## 2. Existing restrictions

`GET /2.0/repositories/{workspace}/{slug}/branch-restrictions`

Optional: `GET /2.0/repositories/{workspace}/{slug}/branching-model` (404 is
fine). A restriction covers the default branch when:

- `branch_match_kind` is `glob` (or omitted) and `pattern` matches the
  default branch name. Bitbucket `*` is “zero or more characters”.
- or `branch_match_kind` is `branching_model` and the model maps
  `branch_type` (`production`, `development`, …) to that same name.

## 3. Decision

| Decision | When | Apply |
| --- | --- | --- |
| unprotected | no covering restriction | POST the three rules below |
| protected | covering set includes `delete`, `force`, and `push` with no users/groups | skip |
| incomplete | covering exists but a minimum is missing | skip and report; do not PUT/overwrite |

## 4. Create (unprotected only)

`POST /2.0/repositories/{workspace}/{slug}/branch-restrictions`

Glob `pattern` = default branch name. Three bodies:

```json
{"kind": "push", "branch_match_kind": "glob", "pattern": "<default>", "users": [], "groups": []}
{"kind": "delete", "branch_match_kind": "glob", "pattern": "<default>"}
{"kind": "force", "branch_match_kind": "glob", "pattern": "<default>"}
```

Do not send `pipelines_source_branches` (Pipelines have no write access).
Do not create `restrict_merges`.

## Invoke

```bash
uv run invoke bitbucket.apply-prompt \
  --prompt .ai/prompts/set_branch_protection \
  --repos my-service
```

`--apply` posts the rules. `--classify-only` writes repos that are
unprotected. `--preview` writes `restrictions-plan.json`.

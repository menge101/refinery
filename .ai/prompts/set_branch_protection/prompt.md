# Set default-branch minimum protection

No MCP. Do not edit repository files. Do not open a pull request.

For each Bitbucket repository:

1. Read the default branch from the repository (`mainbranch.name`).
2. Read existing branch restrictions.
3. Decide:
   - **Unprotected** — nothing covers the default branch. Include it and add
     the minimum restrictions on that branch name.
   - **Protected** — something that covers the default branch already meets
     the minimums. Skip.
   - **Incomplete** — something covers the default branch but does not meet
     the minimums. Skip and report. Do not overwrite.

Coverage is broad: glob `pattern` that matches the default branch (including
`*`), and branching-model types whose mapped name is the default branch.

Minimum protections:

- Write access: None (`push` with empty users and groups)
- Deleting this branch is not allowed (`delete`)
- Rewriting branch history is not allowed (`force`)

When adding rules, also leave pipelines with no write access (do not set
`pipelines_source_branches`) and leave merge-via-pull-request as everyone
(do not add `restrict_merges`).

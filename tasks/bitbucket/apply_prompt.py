from __future__ import annotations

import invoke

from lib.aws.apply_prompt import (
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MODEL_ID,
    DEFAULT_REGION,
)
from lib.aws.apply_prompt.enqueue import enqueue


@invoke.task(name="apply-prompt")
def apply_prompt(
    _c: invoke.Context,
    prompt: str,
    files: str = "",
    context: str = "",
    repos: str = "",
    repos_file: str = "",
    all_repos: bool = False,
    limit: int = 0,
    preview: bool = False,
    apply: bool = False,
    classify_only: bool = False,
    branch: str = "",
    work_dir: str = "",
    token: str = "",
    secret_id: str = "",
    secret_key: str = "",
    region: str = DEFAULT_REGION,
    workspace: str = "",
    account: str = "",
    model_id: str = DEFAULT_MODEL_ID,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> bool:
    """
    Publish one Prompt Execution job. Step Functions maps slugs in AWS.

    Default is plan. --preview / --apply / --classify-only: pass only one.
    Resolve slugs locally (--repos, --repos-file, or --all-repos), then
    publish once to the jobs topic. Map MaxConcurrency is a stack setting
    (8), not an AWS limit.

    Skill prompts (directory with SKILL.md): --files is optional. The
    branch-protection skill uses bitbucket/agentAdminToken; modernize and
    merge use bitbucket/agentWriteToken. File prompts use the write token.
    --apply for branch-protection POSTs restrictions. Modernize --apply
    opens one PR per npm library. Merge --apply merges that PR when the
    pipeline is green. File-prompt --apply opens PRs in AgentCore.

    --token, --context, and --work-dir are not supported on this path.

    See docs/bitbucket-apply-prompt.md.

    Examples:
        invoke bitbucket.apply-prompt --prompt prompts/classify-ecs.txt \\
            --files bitbucket-pipelines.yml --all-repos --classify-only
        invoke bitbucket.apply-prompt --prompt prompts/add-steps.txt \\
            --files bitbucket-pipelines.yml --repos my-service --apply
        invoke bitbucket.apply-prompt --prompt .ai/prompts/set_branch_protection \\
            --repos my-service --apply
        invoke bitbucket.apply-prompt --prompt .ai/prompts/modernize_npm_library \\
            --repos my-lib --apply
        invoke bitbucket.apply-prompt --prompt .ai/prompts/merge_modernize_pr \\
            --repos my-lib --apply
    """
    try:
        result = enqueue(
            prompt=prompt,
            files=files,
            context=context,
            repos=repos,
            repos_file=repos_file,
            all_repos=all_repos,
            limit=limit,
            preview=preview,
            apply=apply,
            classify_only=classify_only,
            branch=branch,
            work_dir=work_dir,
            token=token,
            secret_id=secret_id,
            secret_key=secret_key,
            region=region,
            workspace=workspace,
            account=account,
            model_id=model_id,
            max_file_bytes=max_file_bytes,
        )
    except Exception as exc:
        print(f"Apply prompt failed: {exc}")
        return False
    print(
        f"Apply prompt ({result['mode']}): published {result['slugCount']} slugs "
        f"runId {result['runId']} messageId {result['messageId']}"
    )
    print(str(result["bundleUri"]))
    return True

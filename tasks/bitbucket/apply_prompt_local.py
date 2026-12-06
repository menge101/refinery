from __future__ import annotations

import json

import invoke

from lib.aws.apply_prompt import (
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MODEL_ID,
    DEFAULT_REGION,
)
from lib.aws.apply_prompt.local import local_apply_prompt


@invoke.task(name="apply-prompt-local")
def apply_prompt_local(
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
    Run current local apply-prompt Python for one repo. No AgentCore, no SNS.

    Clones under --work-dir/<slug>. Preview does not push or open a PR.
    Writes TRACE.txt next to the clone. Iterate from that trace; do not use
    apply-prompt-debug until this loop is green (debug hits the deployed image).

    Refuses --all-repos and more than one repo. --apply still pushes and opens
    a PR from this laptop checkout of the worker.

    Examples:
        invoke bitbucket.apply-prompt-local --prompt .ai/prompts/modernize_npm_library \\
            --repos config --preview --work-dir /tmp/modernize-config
        invoke bitbucket.apply-prompt-local --prompt .ai/prompts/modernize_npm_library \\
            --repos config --preview --work-dir /tmp/modernize-config \\
            --model-id us.amazon.ergo-1.0
    """
    try:
        result = local_apply_prompt(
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
        print(f"Apply prompt local failed: {exc}")
        return False
    print(json.dumps(result, indent=2, sort_keys=True))
    outcomes = result.get("outcomes")
    if not isinstance(outcomes, list) or not outcomes:
        return False
    return all(isinstance(item, dict) and str(item.get("status") or "") != "failed" for item in outcomes)

from __future__ import annotations

from pathlib import Path

from lib.aws.apply_prompt.bedrock import ConverseClient
from lib.aws.apply_prompt.execute import LOCAL_MAX_SLUGS, execute
from lib.aws.apply_prompt.log import configure_logging
from lib.aws.apply_prompt.models import (
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MODEL_ID,
    DEFAULT_REGION,
    ProgressCallback,
    RunResult,
)
from lib.aws.bitbucket.client import CommandRunner, HttpFetch, HttpPost
from lib.aws.bitbucket.credentials import ClientSession, SecretsClient


def local_apply_prompt(
    *,
    prompt: str,
    files: str = "",
    context: str = "",
    repos: str = "",
    repos_file: str | Path = "",
    all_repos: bool = False,
    limit: int = 0,
    preview: bool = False,
    apply: bool = False,
    classify_only: bool = False,
    branch: str = "",
    work_dir: str | Path = "",
    token: str = "",
    secret_id: str = "",
    secret_key: str = "",
    region: str = DEFAULT_REGION,
    workspace: str = "",
    account: str = "",
    model_id: str = DEFAULT_MODEL_ID,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    config_path: Path | None = None,
    session: ClientSession | None = None,
    secrets: SecretsClient | None = None,
    bedrock: ConverseClient | None = None,
    verbose: bool = True,
    report: ProgressCallback | None = None,
    fetch: HttpFetch | None = None,
    fetch_post: HttpPost | None = None,
    runner: CommandRunner | None = None,
) -> RunResult:
    configure_logging()
    return execute(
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
        config_path=config_path,
        session=session,
        secrets=secrets,
        bedrock=bedrock,
        verbose=verbose,
        report=report,
        fetch=fetch,
        fetch_post=fetch_post,
        runner=runner,
        local=True,
    )


__all__ = ["LOCAL_MAX_SLUGS", "local_apply_prompt"]

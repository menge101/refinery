from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Protocol
from typing import cast

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from lib.aws.apply_prompt.bundle import load_prompt_bundle, resolve_apply_prompt_secret_id
from lib.aws.apply_prompt.models import (
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MODEL_ID,
    DEFAULT_REGION,
    apply_branch_name,
    resolve_mode,
    split_repo_paths,
)
from lib.aws.apply_prompt.targets import resolve_slugs
from lib.aws.bitbucket.client import HttpFetch, bearer_headers, default_fetch
from lib.aws.bitbucket.credentials import (
    ClientSession,
    SecretsClient,
    resolve_workspace_account,
    resolve_write_token,
)
from lib.aws.bitbucket.models import DEFAULT_WORKSPACE

STACK_NAME = "ApplyPromptStack"
JOBS_TOPIC_OUTPUT = "JobsTopicArn"
RUNS_BUCKET_NAME = "apply-prompt-runs-779846793683-us-east-1"
TOPIC_ARN_ENV = "APPLY_PROMPT_JOBS_TOPIC_ARN"


class SnsClient(Protocol):
    def publish(self, **kwargs: object) -> dict[str, object]: ...


class CloudFormationClient(Protocol):
    def describe_stacks(self, **kwargs: object) -> dict[str, object]: ...


def enqueue(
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
    topic_arn: str = "",
    config_path: Path | None = None,
    session: ClientSession | None = None,
    secrets: SecretsClient | None = None,
    sns: SnsClient | None = None,
    cfn: CloudFormationClient | None = None,
    fetch: HttpFetch | None = None,
) -> dict[str, object]:
    if context.strip():
        raise RuntimeError("--context is not sent to Prompt Execution; put samples in the job bundle")
    if token.strip():
        raise RuntimeError("do not pass --token; Prompt Execution reads Secrets Manager in AWS")
    if str(work_dir).strip():
        raise RuntimeError("--work-dir is local-only; outcomes are written under bundleUri in S3")
    if max_file_bytes != DEFAULT_MAX_FILE_BYTES:
        raise RuntimeError("--max-file-bytes is not supported on the cloud path")
    mode = resolve_mode(preview=preview, apply=apply, classify_only=classify_only)
    bundle = load_prompt_bundle(Path(prompt))
    if bundle.skill_id:
        if files.strip():
            split_repo_paths(files)
    else:
        split_repo_paths(files)
    selected_workspace, selected_account = resolve_workspace_account(
        workspace=workspace,
        account=account,
        config_path=config_path,
    )
    selected_region = region.strip() or DEFAULT_REGION
    client_session = session if session is not None else cast(ClientSession, boto3.Session())
    slugs = _slugs(
        repos=repos,
        repos_file=repos_file,
        all_repos=all_repos,
        limit=limit,
        workspace=selected_workspace,
        secret_id=secret_id,
        secret_key=secret_key,
        skill_id=bundle.skill_id,
        bundle_secret_id=bundle.secret_id,
        region=selected_region,
        session=client_session,
        secrets=secrets,
        fetch=fetch,
    )
    run_id = uuid.uuid4().hex
    bundle_uri = f"s3://{RUNS_BUCKET_NAME}/runs/{run_id}/"
    job = {
        "runId": run_id,
        "mode": mode,
        "slugs": list(slugs),
        "bundleUri": bundle_uri,
        "prompt": bundle.instruction,
        "files": files.strip(),
        "skill": bundle.skill_id,
        "workspace": selected_workspace or DEFAULT_WORKSPACE,
        "secretId": secret_id.strip(),
        "secretKey": secret_key.strip(),
        "account": selected_account,
        "modelId": model_id.strip() or DEFAULT_MODEL_ID,
        "branch": apply_branch_name(bundle.source, branch),
    }
    selected_topic = topic_arn.strip() or jobs_topic_arn(
        region=selected_region,
        session=client_session,
        cfn=cfn,
    )
    sns_client = sns or cast(SnsClient, client_session.client("sns", region_name=selected_region))
    published = sns_client.publish(TopicArn=selected_topic, Message=json.dumps(job))
    return {
        "runId": run_id,
        "messageId": str(published.get("MessageId") or ""),
        "slugCount": len(slugs),
        "mode": mode,
        "bundleUri": bundle_uri,
        "topicArn": selected_topic,
    }


def jobs_topic_arn(
    *,
    region: str = DEFAULT_REGION,
    session: ClientSession | None = None,
    cfn: CloudFormationClient | None = None,
) -> str:
    return stack_output(
        JOBS_TOPIC_OUTPUT,
        env_name=TOPIC_ARN_ENV,
        region=region,
        session=session,
        cfn=cfn,
    )


def stack_output(
    output_key: str,
    *,
    env_name: str = "",
    region: str = DEFAULT_REGION,
    session: ClientSession | None = None,
    cfn: CloudFormationClient | None = None,
) -> str:
    if env_name:
        named = os.environ.get(env_name, "").strip()
        if named:
            return named
    missing = f"{STACK_NAME} {output_key} could not be read"
    client = cfn
    if client is None:
        if session is None:
            raise RuntimeError(missing)
        client = cast(CloudFormationClient, session.client("cloudformation", region_name=region))
    try:
        response = client.describe_stacks(StackName=STACK_NAME)
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(missing) from exc
    stacks = response.get("Stacks")
    if not isinstance(stacks, list) or not stacks:
        raise RuntimeError(missing)
    first = stacks[0]
    if not isinstance(first, dict):
        raise RuntimeError(missing)
    outputs = first.get("Outputs")
    if not isinstance(outputs, list):
        raise RuntimeError(missing)
    for item in outputs:
        if not isinstance(item, dict):
            continue
        if str(item.get("OutputKey") or "") == output_key:
            value = str(item.get("OutputValue") or "").strip()
            if value:
                return value
    raise RuntimeError(missing)


def _slugs(
    *,
    repos: str,
    repos_file: str | Path,
    all_repos: bool,
    limit: int,
    workspace: str,
    secret_id: str,
    secret_key: str,
    skill_id: str,
    bundle_secret_id: str,
    region: str,
    session: ClientSession,
    secrets: SecretsClient | None,
    fetch: HttpFetch | None,
) -> tuple[str, ...]:
    headers: dict[str, str] | None = None
    used_fetch = fetch
    if all_repos:
        secrets_client = secrets
        if secrets_client is None:
            secrets_client = cast(
                SecretsClient,
                session.client("secretsmanager", region_name=region),
            )
        selected_secret = resolve_apply_prompt_secret_id(
            skill_id=skill_id,
            secret_id=secret_id,
            bundle_secret_id=bundle_secret_id,
        )
        write_token = resolve_write_token(
            token="",
            secret_id=selected_secret,
            secret_key=secret_key,
            secrets=secrets_client,
        )
        headers = bearer_headers(write_token)
        used_fetch = fetch or default_fetch
    return resolve_slugs(
        repos=repos,
        repos_file=repos_file,
        all_repos=all_repos,
        limit=limit,
        workspace=workspace or DEFAULT_WORKSPACE,
        headers=headers,
        fetch=used_fetch,
    )


__all__ = [
    "JOBS_TOPIC_OUTPUT",
    "RUNS_BUCKET_NAME",
    "STACK_NAME",
    "TOPIC_ARN_ENV",
    "enqueue",
    "jobs_topic_arn",
    "stack_output",
]

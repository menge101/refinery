from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path
from typing import Protocol
from typing import cast

import boto3

from lib.aws.apply_prompt.bundle import load_prompt_bundle
from lib.aws.apply_prompt.log import configure_logging
from lib.aws.apply_prompt.enqueue import RUNS_BUCKET_NAME, stack_output
from lib.aws.apply_prompt.models import (
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MODEL_ID,
    DEFAULT_REGION,
    apply_branch_name,
    resolve_mode,
    split_repo_paths,
)
from lib.aws.apply_prompt.targets import resolve_slugs
from lib.aws.bitbucket.client import HttpFetch
from lib.aws.bitbucket.credentials import (
    ClientSession,
    resolve_workspace_account,
)
from lib.aws.bitbucket.models import DEFAULT_WORKSPACE

RUNTIME_ARN_OUTPUT = "AgentRuntimeArn"
RUNTIME_ARN_ENV = "APPLY_PROMPT_AGENT_RUNTIME_ARN"
DEBUG_MAX_SLUGS = 8
LOGGER = logging.getLogger(__name__)


class AgentCoreClient(Protocol):
    def invoke_agent_runtime(self, **kwargs: object) -> object: ...


class ReadableBody(Protocol):
    def read(self) -> object: ...


class CloudFormationClient(Protocol):
    def describe_stacks(self, **kwargs: object) -> dict[str, object]: ...


def debug_apply_prompt(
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
    runtime_arn: str = "",
    config_path: Path | None = None,
    session: ClientSession | None = None,
    agentcore: AgentCoreClient | None = None,
    cfn: CloudFormationClient | None = None,
    fetch: HttpFetch | None = None,
) -> dict[str, object]:
    configure_logging()
    if all_repos:
        raise RuntimeError("apply-prompt-debug refuses --all-repos; use bitbucket.apply-prompt for fleet runs")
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
    slugs = resolve_slugs(
        repos=repos,
        repos_file=repos_file,
        all_repos=False,
        limit=limit,
        workspace=selected_workspace or DEFAULT_WORKSPACE,
        headers=None,
        fetch=fetch,
    )
    if not slugs:
        raise RuntimeError("no repositories matched")
    if len(slugs) > DEBUG_MAX_SLUGS:
        raise RuntimeError(
            f"apply-prompt-debug allows at most {DEBUG_MAX_SLUGS} slugs; use bitbucket.apply-prompt for bulk runs"
        )
    selected_runtime = runtime_arn.strip() or agent_runtime_arn(
        region=selected_region,
        session=client_session,
        cfn=cfn,
    )
    run_id = uuid.uuid4().hex
    bundle_uri = f"s3://{RUNS_BUCKET_NAME}/runs/{run_id}/"
    selected_model = model_id.strip() or DEFAULT_MODEL_ID
    selected_branch = apply_branch_name(bundle.source, branch)
    client = agentcore or cast(AgentCoreClient, client_session.client("bedrock-agentcore", region_name=selected_region))
    LOGGER.info(
        "debug apply-prompt run_id=%s mode=%s slugs=%s runtime=%s model=%s",
        run_id,
        mode,
        slugs,
        selected_runtime,
        selected_model,
    )
    outcomes: list[dict[str, object]] = []
    for slug in slugs:
        payload = json.dumps(
            {
                "prompt": bundle.instruction,
                "metadata": {
                    "slug": slug,
                    "runId": run_id,
                    "mode": mode,
                    "bundleUri": bundle_uri,
                    "taskToken": "",
                    "files": files.strip(),
                    "skill": bundle.skill_id,
                    "workspace": selected_workspace or DEFAULT_WORKSPACE,
                    "secretId": secret_id.strip(),
                    "secretKey": secret_key.strip(),
                    "account": selected_account,
                    "modelId": selected_model,
                    "branch": selected_branch,
                },
            }
        ).encode()
        try:
            response = client.invoke_agent_runtime(
                agentRuntimeArn=selected_runtime,
                runtimeSessionId=_session_id(run_id, slug),
                payload=payload,
                contentType="application/json",
                accept="application/json",
            )
            outcomes.append(_outcome_from_invoke(response))
            LOGGER.info("debug invoke done slug=%s outcome=%s", slug, outcomes[-1])
        except Exception as exc:
            LOGGER.exception("debug invoke failed slug=%s run_id=%s", slug, run_id)
            outcomes.append(
                {
                    "slug": slug,
                    "runId": run_id,
                    "mode": mode,
                    "status": "failed",
                    "detail": str(exc),
                    "bundleUri": bundle_uri,
                }
            )
    return {
        "runId": run_id,
        "mode": mode,
        "bundleUri": bundle_uri,
        "runtimeArn": selected_runtime,
        "slugCount": len(slugs),
        "outcomes": outcomes,
    }


def agent_runtime_arn(
    *,
    region: str = DEFAULT_REGION,
    session: ClientSession | None = None,
    cfn: CloudFormationClient | None = None,
) -> str:
    return stack_output(
        RUNTIME_ARN_OUTPUT,
        env_name=RUNTIME_ARN_ENV,
        region=region,
        session=session,
        cfn=cfn,
    )


def _session_id(run_id: str, slug: str) -> str:
    raw = f"{run_id}-{slug}"
    if len(raw) >= 33:
        return raw[:256]
    return (raw + "-" + ("0" * 33))[:33]


def _outcome_from_invoke(response: object) -> dict[str, object]:
    if not isinstance(response, dict):
        raise RuntimeError("AgentCore invoke returned an unexpected result")
    body: object = response.get("response", response)
    if isinstance(body, dict):
        return {str(key): value for key, value in body.items()}
    raw: object = body
    if hasattr(body, "read"):
        raw = cast(ReadableBody, body).read()
    if isinstance(raw, bytes):
        text = raw.decode("utf-8")
    elif isinstance(raw, str):
        text = raw
    else:
        raise RuntimeError("AgentCore invoke response body is missing")
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise RuntimeError("AgentCore invoke response is not a JSON object")
    return {str(key): value for key, value in parsed.items()}


__all__ = [
    "DEBUG_MAX_SLUGS",
    "RUNTIME_ARN_ENV",
    "RUNTIME_ARN_OUTPUT",
    "agent_runtime_arn",
    "debug_apply_prompt",
]

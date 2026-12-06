from __future__ import annotations

import json
import logging
import os
from typing import Protocol, cast

import boto3

from .registry import DynamoTable, DynamoWorkerRegistry, WorkerRegistry, registry_from_env

LOGGER = logging.getLogger(__name__)


class AgentCoreClient(Protocol):
    def invoke_agent_runtime(self, **kwargs: object) -> object: ...


def handler(event: dict[str, object], context: object) -> dict[str, object]:
    return handle_dispatch(
        event,
        agentcore=cast(AgentCoreClient, boto3.client("bedrock-agentcore")),
        registry=DynamoWorkerRegistry(cast(DynamoTable, boto3.client("dynamodb"))),
    )


def handle_dispatch(
    event: dict[str, object],
    *,
    agentcore: AgentCoreClient,
    runtime_arn: str = "",
    registry: WorkerRegistry | None = None,
) -> dict[str, object]:
    job_raw = event.get("job")
    job: dict[str, object] = job_raw if isinstance(job_raw, dict) else {}
    source: dict[str, object] = job if job else event
    job_id = str(source.get("id") or source.get("slug") or "").strip()
    run_id = str(event.get("runId") or source.get("runId") or "").strip()
    task_token = str(event.get("taskToken") or source.get("taskToken") or "").strip()
    if not job_id or not run_id or not task_token:
        raise ValueError("job id, runId, and taskToken are required")
    mode = str(source.get("mode") or event.get("mode") or "task").strip() or "task"
    bundle_uri = str(source.get("bundleUri") or event.get("bundleUri") or "").strip()
    metadata = {str(key): value for key, value in source.items()}
    metadata["runId"] = run_id
    metadata["taskToken"] = task_token
    metadata.setdefault("id", job_id)
    metadata.setdefault("slug", job_id)
    model_id = str(source.get("modelId") or "").strip() or os.environ.get("MODEL_ID", "").strip()
    metadata["modelId"] = model_id
    worker_label = str(source.get("worker") or event.get("worker") or "").strip()
    metadata["worker"] = worker_label
    payload = {
        "job": source,
        "metadata": metadata,
        "taskToken": task_token,
        "slug": job_id,
        "runId": run_id,
        "mode": mode,
        "bundleUri": bundle_uri,
        "prompt": str(source.get("prompt") or ""),
        "files": str(source.get("files") or "").strip(),
        "skill": str(source.get("skill") or "").strip(),
        "workspace": str(source.get("workspace") or "").strip(),
        "secretId": str(source.get("secretId") or "").strip(),
        "secretKey": str(source.get("secretKey") or "").strip(),
        "account": str(source.get("account") or "").strip(),
        "modelId": model_id,
        "branch": str(source.get("branch") or "").strip(),
        "input": source.get("input"),
    }
    if runtime_arn.strip():
        selected_arn = runtime_arn.strip()
    elif worker_label:
        selected_arn = (registry or registry_from_env()).resolve(worker_label)
    else:
        selected_arn = os.environ["AGENT_RUNTIME_ARN"].strip()
    LOGGER.info("dispatch job=%s run_id=%s worker=%s", job_id, run_id, worker_label or "default")
    # Do not read the streaming body; Step Functions waits on the task token.
    agentcore.invoke_agent_runtime(
        agentRuntimeArn=selected_arn,
        runtimeSessionId=_session_id(run_id, job_id),
        payload=json.dumps(payload).encode(),
        contentType="application/json",
        accept="application/json",
    )
    return {
        "dispatched": True,
        "slug": job_id,
        "jobId": job_id,
        "runId": run_id,
        "worker": worker_label,
    }


def _session_id(run_id: str, job_id: str) -> str:
    raw = f"{run_id}-{job_id}"
    if len(raw) >= 33:
        return raw[:256]
    return (raw + "-" + ("0" * 33))[:33]

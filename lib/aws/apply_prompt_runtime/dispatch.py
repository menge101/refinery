from __future__ import annotations

import json
import logging
import os
from typing import Protocol
from typing import cast

import boto3

LOGGER = logging.getLogger(__name__)


class AgentCoreClient(Protocol):
    def invoke_agent_runtime(self, **kwargs: object) -> object: ...


def handler(event: dict[str, object], context: object) -> dict[str, object]:
    return handle_dispatch(
        event,
        agentcore=cast(AgentCoreClient, boto3.client("bedrock-agentcore")),
    )


def handle_dispatch(
    event: dict[str, object],
    *,
    agentcore: AgentCoreClient,
    runtime_arn: str = "",
) -> dict[str, object]:
    slug = str(event.get("slug") or "").strip()
    run_id = str(event.get("runId") or "").strip()
    mode = str(event.get("mode") or "").strip()
    bundle_uri = str(event.get("bundleUri") or "").strip()
    task_token = str(event.get("taskToken") or "").strip()
    if not slug or not run_id or not mode or not bundle_uri or not task_token:
        raise ValueError("slug, runId, mode, bundleUri, and taskToken are required")
    LOGGER.info("dispatch slug=%s run_id=%s mode=%s", slug, run_id, mode)
    selected_arn = runtime_arn.strip() or os.environ["AGENT_RUNTIME_ARN"].strip()
    prompt = str(event.get("prompt") or "")
    payload = json.dumps(
        {
            "prompt": prompt,
            "metadata": {
                "slug": slug,
                "runId": run_id,
                "mode": mode,
                "bundleUri": bundle_uri,
                "taskToken": task_token,
                "files": str(event.get("files") or "").strip(),
                "skill": str(event.get("skill") or "").strip(),
                "workspace": str(event.get("workspace") or "").strip(),
                "secretId": str(event.get("secretId") or "").strip(),
                "secretKey": str(event.get("secretKey") or "").strip(),
                "account": str(event.get("account") or "").strip(),
                "modelId": str(event.get("modelId") or "").strip() or os.environ.get("MODEL_ID", "").strip(),
                "branch": str(event.get("branch") or "").strip(),
            },
            "taskToken": task_token,
        }
    ).encode()
    LOGGER.debug("invoke AgentCore slug=%s runtime=%s", slug, selected_arn)
    # Do not read the streaming body; Step Functions waits on the task token.
    agentcore.invoke_agent_runtime(
        agentRuntimeArn=selected_arn,
        runtimeSessionId=_session_id(run_id, slug),
        payload=payload,
        contentType="application/json",
        accept="application/json",
    )
    return {"dispatched": True, "slug": slug, "runId": run_id}


def _session_id(run_id: str, slug: str) -> str:
    raw = f"{run_id}-{slug}"
    if len(raw) >= 33:
        return raw[:256]
    return (raw + "-" + ("0" * 33))[:33]

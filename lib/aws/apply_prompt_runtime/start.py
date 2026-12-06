from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Protocol
from typing import cast

import boto3

LOGGER = logging.getLogger(__name__)

ALLOWED_MODES = frozenset({"plan", "preview", "apply", "classify"})
FALLBACK_MODEL_ID = "amazon.nova-pro-v1:0"


class SfnClient(Protocol):
    def start_execution(self, **kwargs: object) -> dict[str, object]: ...


def handler(event: dict[str, object], context: object) -> dict[str, object]:
    return handle_start(event, sfn_client=cast(SfnClient, boto3.client("stepfunctions")))


def handle_start(event: dict[str, object], *, sfn_client: SfnClient, machine_arn: str = "") -> dict[str, object]:
    body = _job_body(event)
    slugs = _slugs(body.get("slugs"))
    mode = str(body.get("mode") or "plan").strip()
    if mode not in ALLOWED_MODES:
        raise ValueError(f"mode must be one of {sorted(ALLOWED_MODES)}")
    run_id = str(body.get("runId") or "").strip() or uuid.uuid4().hex
    bundle_uri = str(body.get("bundleUri") or "").strip()
    if not bundle_uri:
        raise ValueError("bundleUri is required")
    selected_arn = machine_arn.strip() or os.environ["STATE_MACHINE_ARN"].strip()
    payload = {
        "runId": run_id,
        "mode": mode,
        "slugs": list(slugs),
        "bundleUri": bundle_uri,
        "prompt": str(body.get("prompt") or ""),
        "files": str(body.get("files") or "").strip(),
        "skill": str(body.get("skill") or "").strip(),
        "workspace": str(body.get("workspace") or "").strip(),
        "secretId": str(body.get("secretId") or "").strip(),
        "secretKey": str(body.get("secretKey") or "").strip(),
        "account": str(body.get("account") or "").strip(),
        "modelId": str(body.get("modelId") or "").strip()
        or os.environ.get("MODEL_ID", "").strip()
        or FALLBACK_MODEL_ID,
        "branch": str(body.get("branch") or "").strip(),
    }
    started = sfn_client.start_execution(
        stateMachineArn=selected_arn,
        name=run_id[:80],
        input=json.dumps(payload),
    )
    execution_arn = str(started.get("executionArn") or "")
    LOGGER.info("started execution run_id=%s slugs=%s arn=%s", run_id, len(slugs), execution_arn)
    return {"runId": run_id, "executionArn": execution_arn, "slugCount": len(slugs)}


def _job_body(event: dict[str, object]) -> dict[str, object]:
    records = event.get("Records")
    if isinstance(records, list) and records:
        first = records[0]
        if not isinstance(first, dict):
            raise ValueError("SNS record is invalid")
        sns = first.get("Sns")
        if not isinstance(sns, dict):
            raise ValueError("SNS envelope is missing")
        raw = sns.get("Message")
        if isinstance(raw, dict):
            return {str(key): value for key, value in raw.items()}
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("SNS message is empty")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("SNS message must be a JSON object")
        return {str(key): value for key, value in parsed.items()}
    return event


def _slugs(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("slugs must be a non-empty list")
    slugs = tuple(dict.fromkeys(str(item).strip() for item in raw if str(item).strip()))
    if not slugs:
        raise ValueError("slugs must be a non-empty list")
    return slugs

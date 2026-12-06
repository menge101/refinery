from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Protocol, cast

import boto3

from .config import DEFAULT_MODEL_ID

LOGGER = logging.getLogger(__name__)

ALLOWED_MODES = frozenset({"plan", "preview", "apply", "classify"})
FALLBACK_MODEL_ID = DEFAULT_MODEL_ID


class SfnClient(Protocol):
    def start_execution(self, **kwargs: object) -> dict[str, object]: ...


def handler(event: dict[str, object], context: object) -> dict[str, object]:
    return handle_start(event, sfn_client=cast(SfnClient, boto3.client("stepfunctions")))


def handle_start(
    event: dict[str, object],
    *,
    sfn_client: SfnClient,
    machine_arn: str = "",
) -> dict[str, object]:
    body = _job_body(event)
    run_id = str(body.get("runId") or "").strip() or uuid.uuid4().hex
    bundle_uri = str(body.get("bundleUri") or "").strip()
    mode = str(body.get("mode") or "plan").strip() or "plan"
    worker = str(body.get("worker") or "").strip()
    model_id = str(body.get("modelId") or "").strip() or os.environ.get("MODEL_ID", "").strip() or FALLBACK_MODEL_ID
    if "jobs" in body:
        jobs = _jobs(
            body.get("jobs"),
            default_mode=mode,
            bundle_uri=bundle_uri,
            model_id=model_id,
            worker=worker,
        )
    else:
        if mode not in ALLOWED_MODES:
            raise ValueError(f"mode must be one of {sorted(ALLOWED_MODES)}")
        slugs = _slugs(body.get("slugs"))
        if not bundle_uri:
            raise ValueError("bundleUri is required")
        jobs = [
            _legacy_job(
                slug=slug,
                mode=mode,
                bundle_uri=bundle_uri,
                body=body,
                model_id=model_id,
                worker=worker,
            )
            for slug in slugs
        ]
    selected_arn = machine_arn.strip() or os.environ["STATE_MACHINE_ARN"].strip()
    payload = {
        "runId": run_id,
        "mode": mode,
        "slugs": [str(job["slug"]) for job in jobs],
        "jobs": jobs,
        "bundleUri": bundle_uri,
        "prompt": str(body.get("prompt") or ""),
        "files": str(body.get("files") or "").strip(),
        "skill": str(body.get("skill") or "").strip(),
        "workspace": str(body.get("workspace") or "").strip(),
        "secretId": str(body.get("secretId") or "").strip(),
        "secretKey": str(body.get("secretKey") or "").strip(),
        "account": str(body.get("account") or "").strip(),
        "modelId": model_id,
        "branch": str(body.get("branch") or "").strip(),
        "worker": worker,
    }
    started = sfn_client.start_execution(
        stateMachineArn=selected_arn,
        name=run_id[:80],
        input=json.dumps(payload),
    )
    execution_arn = str(started.get("executionArn") or "")
    LOGGER.info("started execution run_id=%s jobs=%s arn=%s", run_id, len(jobs), execution_arn)
    return {
        "runId": run_id,
        "executionArn": execution_arn,
        "slugCount": len(jobs),
        "jobCount": len(jobs),
    }


def _legacy_job(
    *,
    slug: str,
    mode: str,
    bundle_uri: str,
    body: dict[str, object],
    model_id: str,
    worker: str,
) -> dict[str, object]:
    return {
        "id": slug,
        "slug": slug,
        "input": None,
        "worker": worker,
        "mode": mode,
        "bundleUri": bundle_uri,
        "prompt": str(body.get("prompt") or ""),
        "files": str(body.get("files") or "").strip(),
        "skill": str(body.get("skill") or "").strip(),
        "workspace": str(body.get("workspace") or "").strip(),
        "secretId": str(body.get("secretId") or "").strip(),
        "secretKey": str(body.get("secretKey") or "").strip(),
        "account": str(body.get("account") or "").strip(),
        "modelId": str(body.get("modelId") or "").strip() or model_id,
        "branch": str(body.get("branch") or "").strip(),
        "hop": body.get("hop", 0),
    }


def _jobs(
    raw: object,
    *,
    default_mode: str,
    bundle_uri: str,
    model_id: str,
    worker: str,
) -> list[dict[str, object]]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("jobs must be a non-empty list")
    jobs: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("job must be an object")
        job_id = str(item.get("id") or item.get("slug") or "").strip()
        if not job_id:
            raise ValueError("job id is required")
        job = {str(key): value for key, value in item.items()}
        job["id"] = job_id
        job["slug"] = str(job.get("slug") or job_id)
        job["mode"] = str(job.get("mode") or default_mode).strip() or "task"
        job["bundleUri"] = str(job.get("bundleUri") or bundle_uri).strip()
        job["modelId"] = str(job.get("modelId") or "").strip() or model_id
        job["worker"] = str(job.get("worker") or worker).strip()
        job.setdefault("input", None)
        job.setdefault("hop", 0)
        jobs.append(job)
    return jobs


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

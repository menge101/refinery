from __future__ import annotations

import json
import logging
import os
from typing import Protocol, cast
from urllib.parse import urlparse

import boto3

LOGGER = logging.getLogger(__name__)


class S3Client(Protocol):
    def put_object(self, **kwargs: object) -> object: ...


def handler(event: dict[str, object], context: object) -> dict[str, object]:
    return handle_summarize(event, s3=cast(S3Client, boto3.client("s3")))


def handle_summarize(
    event: dict[str, object],
    *,
    s3: S3Client,
    bucket: str = "",
) -> dict[str, object]:
    run_id = str(event.get("runId") or "").strip()
    if not run_id:
        raise ValueError("runId is required")
    outcomes = event.get("outcomes")
    if outcomes is None:
        outcomes = []
    if not isinstance(outcomes, list):
        raise ValueError("outcomes must be a list")
    included = [
        str(item.get("slug") or item.get("id") or "") for item in outcomes if isinstance(item, dict) and _included(item)
    ]
    LOGGER.info("summarize run_id=%s outcomes=%s included=%s", run_id, len(outcomes), included)
    selected_bucket = bucket.strip() or os.environ["RUNS_BUCKET"].strip()
    prefix = _key_prefix(str(event.get("bundleUri") or ""), run_id)
    body = json.dumps(
        {
            "runId": run_id,
            "mode": str(event.get("mode") or ""),
            "planned": len(outcomes),
            "included": included,
            "outcomes": outcomes,
        }
    )
    s3.put_object(
        Bucket=selected_bucket,
        Key=f"{prefix}summary.json",
        Body=body.encode("utf-8"),
        ContentType="application/json",
    )
    s3.put_object(
        Bucket=selected_bucket,
        Key=f"{prefix}repos.txt",
        Body=("\n".join(["# included by skilled worker"] + included) + "\n").encode("utf-8"),
        ContentType="text/plain",
    )
    return {"runId": run_id, "included": len(included), "summaryKey": f"{prefix}summary.json"}


def _included(item: dict[str, object]) -> bool:
    raw = item.get("include")
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in {"true", "1", "yes"}


def _key_prefix(bundle_uri: str, run_id: str) -> str:
    parsed = urlparse(bundle_uri)
    if parsed.scheme == "s3" and parsed.path.strip("/"):
        path = parsed.path.strip("/")
        return path if path.endswith("/") else f"{path}/"
    return f"runs/{run_id}/"

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from typing import Protocol, cast
from urllib.parse import urlparse

import boto3

from lib.refine.models import EmittedJob, Skill, TaskRequest, TaskResult, Worker
from lib.refine.skill import load_skill, load_worker
from lib.worker_runtime.config import DEFAULT_MODEL_ID

LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 8080
WORKER_MODULE_ENV = "WORKER_MODULE"
SKILL_DIR_ENV = "SKILL_DIR"
SKILL_ID_ENV = "SKILL_ID"
WORKSPACE_ENV = "WORKSPACE"
WORK_DIR_ENV = "WORK_DIR"
JOBS_TOPIC_ARN_ENV = "JOBS_TOPIC_ARN"
MAX_JOB_HOPS_ENV = "MAX_JOB_HOPS"
DEFAULT_MAX_JOB_HOPS = 10
LOGGER = logging.getLogger(__name__)

_BACKGROUND_JOBS: list[threading.Thread] = []


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    block_on_close = False


class S3Client(Protocol):
    def put_object(self, **kwargs: object) -> object: ...


class SfnClient(Protocol):
    def send_task_success(self, **kwargs: object) -> object: ...

    def send_task_failure(self, **kwargs: object) -> object: ...


class SnsClient(Protocol):
    def publish(self, **kwargs: object) -> object: ...


def _configure_logging() -> None:
    level_name = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(level=level)


def handler(payload: object, context: object = None) -> dict[str, object]:
    _configure_logging()
    return handle_agent(
        payload,
        s3=cast(S3Client, boto3.client("s3")),
        sfn=cast(SfnClient, boto3.client("stepfunctions")),
        sns=cast(SnsClient, boto3.client("sns")),
        topic_arn=os.environ.get(JOBS_TOPIC_ARN_ENV, ""),
    )


def handle_agent(
    payload: object,
    *,
    s3: S3Client,
    sfn: SfnClient,
    bucket: str = "",
    worker: Worker | None = None,
    sns: SnsClient | None = None,
    topic_arn: str = "",
    max_job_hops: int | None = None,
) -> dict[str, object]:
    _configure_logging()
    body = _unwrap(payload)
    metadata_raw = body.get("metadata")
    metadata: dict[str, object] = metadata_raw if isinstance(metadata_raw, dict) else {}
    job_raw = body.get("job")
    job: dict[str, object] = job_raw if isinstance(job_raw, dict) else {}
    if not job:
        nested_job = metadata.get("job")
        if isinstance(nested_job, dict):
            job = cast(dict[str, object], nested_job)
    source: dict[str, object] = job or metadata or body
    job_id = str(source.get("id") or source.get("slug") or body.get("slug") or "").strip()
    run_id = str(body.get("runId") or metadata.get("runId") or source.get("runId") or "").strip()
    task_token = str(body.get("taskToken") or metadata.get("taskToken") or source.get("taskToken") or "").strip()
    if not job_id or not run_id:
        raise RuntimeError("job id and runId are required")
    skill_id = str(source.get("skill") or metadata.get("skill") or os.environ.get(SKILL_ID_ENV, "")).strip() or "worker"
    model_id = (
        str(source.get("modelId") or metadata.get("modelId") or os.environ.get("MODEL_ID", "")).strip()
        or DEFAULT_MODEL_ID
    )
    skill = _skill_for(skill_id, source)
    workspace = Path(str(source.get("workspace") or os.environ.get(WORKSPACE_ENV, "") or "/tmp/worker-workspace"))
    workspace.mkdir(parents=True, exist_ok=True)
    work_dir = Path(os.environ.get(WORK_DIR_ENV, "") or "/tmp/worker-runs") / run_id / job_id
    work_dir.mkdir(parents=True, exist_ok=True)
    request = TaskRequest(
        skill=skill,
        workspace=workspace,
        work_dir=work_dir,
        model_id=model_id,
        job_id=job_id,
        input=source.get("input"),
        run_id=run_id,
        metadata=source,
    )
    try:
        run = worker if worker is not None else _worker_from_env()
        result = run(request)
        if not isinstance(result, TaskResult):
            raise RuntimeError("worker must return TaskResult")
        json.dumps(result.output)
        emitted = _emit_jobs(
            result.emit,
            sns=sns,
            topic_arn=topic_arn.strip() or os.environ.get(JOBS_TOPIC_ARN_ENV, "").strip(),
            run_id=run_id,
            parent_job_id=job_id,
            hop=_job_hop(source),
            max_hops=max_job_hops if max_job_hops is not None else _max_job_hops(),
            parent_release=_release(source.get("release")),
        )
        outcome = _outcome(
            result,
            job_id=job_id,
            run_id=run_id,
            source=source,
            emitted=emitted,
            model_id=model_id,
        )
    except Exception as exc:
        LOGGER.exception("worker failed job=%s run_id=%s", job_id, run_id)
        outcome = _failed_outcome(
            job_id=job_id,
            run_id=run_id,
            source=source,
            detail=str(exc),
            model_id=model_id,
        )
    selected_bucket = bucket.strip() or os.environ.get("RUNS_BUCKET", "").strip()
    if selected_bucket:
        prefix = _key_prefix(str(source.get("bundleUri") or ""), run_id)
        s3.put_object(
            Bucket=selected_bucket,
            Key=f"{prefix}outcomes/{job_id}.json",
            Body=json.dumps(outcome).encode("utf-8"),
            ContentType="application/json",
        )
    LOGGER.info(
        "worker done job=%s run_id=%s status=%s detail=%s",
        job_id,
        run_id,
        outcome["status"],
        outcome["detail"],
    )
    if task_token:
        try:
            sfn.send_task_success(taskToken=task_token, output=json.dumps(outcome))
        except Exception as exc:
            LOGGER.exception("SendTaskSuccess failed job=%s run_id=%s", job_id, run_id)
            sfn.send_task_failure(taskToken=task_token, error="WorkerFailed", cause=str(exc)[:256])
            raise
    return outcome


def handle_http_request(
    method: str,
    path: str,
    body: bytes,
    *,
    s3: S3Client | None = None,
    sfn: SfnClient | None = None,
    sns: SnsClient | None = None,
) -> tuple[int, dict[str, object]]:
    route = path.split("?", 1)[0].rstrip("/") or "/"
    if method == "GET" and route in {"/ping", "/health"}:
        return 200, {"status": "Healthy"}
    if method == "POST" and route in {"/invocations", "/invoke"}:
        try:
            accepted = _accepted_invocation(body)
        except Exception as exc:
            LOGGER.exception("worker invocation failed")
            return 500, {"error": str(exc)[:256]}
        _start_background_job(
            body,
            s3=s3 or cast(S3Client, boto3.client("s3")),
            sfn=sfn or cast(SfnClient, boto3.client("stepfunctions")),
            sns=sns,
        )
        LOGGER.info("accepted worker invocation job=%s run_id=%s", accepted["slug"], accepted["runId"])
        return 200, accepted
    return 404, {"error": "not found"}


def serve(host: str = LISTEN_HOST, port: int = LISTEN_PORT) -> None:
    _configure_logging()
    LOGGER.info("worker runtime listening on %s:%s", host, port)
    ThreadingHTTPServer((host, port), AgentCoreHandler).serve_forever()


def wait_background_jobs(timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    for thread in list(_BACKGROUND_JOBS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        thread.join(timeout=remaining)


class AgentCoreHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self._respond(*handle_http_request("GET", self.path, b""))

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        self._respond(*handle_http_request("POST", self.path, raw))

    def log_message(self, format: str, *args: object) -> None:
        LOGGER.info("%s - %s", self.address_string(), format % args)

    def _respond(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _release(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in value.items() if isinstance(item, (str, int, float, bool)) or item is None}


def _outcome(
    result: TaskResult,
    *,
    job_id: str,
    run_id: str,
    source: dict[str, object],
    emitted: list[dict[str, str]],
    model_id: str,
) -> dict[str, object]:
    return {
        "slug": job_id,
        "runId": run_id,
        "mode": str(source.get("mode") or "task"),
        "status": result.status,
        "include": False,
        "detail": result.detail,
        "label": "",
        "reason": "",
        "repository": "",
        "pull_request": "",
        "bundleUri": str(source.get("bundleUri") or ""),
        "worker": str(source.get("worker") or ""),
        "runtimeArn": str(source.get("runtimeArn") or ""),
        "workerVersion": str(source.get("workerVersion") or ""),
        "workerImageUri": str(source.get("workerImageUri") or ""),
        "modelId": model_id,
        "release": _release(source.get("release")),
        "parentRelease": _release(source.get("parentRelease")),
        "output": result.output,
        "artifacts": list(result.artifacts),
        "emitted": emitted,
    }


def _failed_outcome(
    *,
    job_id: str,
    run_id: str,
    source: dict[str, object],
    detail: str,
    model_id: str,
) -> dict[str, object]:
    return {
        "slug": job_id,
        "runId": run_id,
        "mode": str(source.get("mode") or "task"),
        "status": "failed",
        "include": False,
        "detail": detail,
        "label": "",
        "reason": "",
        "repository": "",
        "pull_request": "",
        "bundleUri": str(source.get("bundleUri") or ""),
        "worker": str(source.get("worker") or ""),
        "runtimeArn": str(source.get("runtimeArn") or ""),
        "workerVersion": str(source.get("workerVersion") or ""),
        "workerImageUri": str(source.get("workerImageUri") or ""),
        "modelId": model_id,
        "release": _release(source.get("release")),
        "parentRelease": _release(source.get("parentRelease")),
        "output": None,
        "artifacts": [],
        "emitted": [],
    }


def _job_hop(source: dict[str, object]) -> int:
    raw = source.get("hop")
    if isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        try:
            return int(raw)
        except ValueError:
            return 0
    return 0


def _max_job_hops() -> int:
    raw = os.environ.get(MAX_JOB_HOPS_ENV, "").strip()
    if not raw:
        return DEFAULT_MAX_JOB_HOPS
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_MAX_JOB_HOPS


def _emit_jobs(
    emitted: tuple[EmittedJob, ...],
    *,
    sns: SnsClient | None,
    topic_arn: str,
    run_id: str,
    parent_job_id: str,
    hop: int,
    max_hops: int,
    parent_release: dict[str, object] | None = None,
) -> list[dict[str, str]]:
    if not emitted:
        return []
    if sns is None or not topic_arn:
        raise RuntimeError("SNS topic is required to emit jobs")
    if hop >= max_hops:
        raise RuntimeError(f"job hop limit reached: {max_hops}")
    published: list[dict[str, str]] = []
    for item in emitted:
        if not isinstance(item, EmittedJob):
            raise RuntimeError("emit entries must be EmittedJob")
        worker = item.worker.strip()
        if not worker:
            raise RuntimeError("emitted worker is required")
        job_id = item.job_id.strip() or uuid.uuid4().hex
        job: dict[str, object] = {
            "id": job_id,
            "worker": worker,
            "input": item.input,
            "parentJobId": parent_job_id,
            "hop": hop + 1,
        }
        if item.metadata:
            job["metadata"] = dict(item.metadata)
        if parent_release is not None:
            job["parentRelease"] = parent_release
        message: dict[str, object] = {
            "runId": run_id,
            "worker": worker,
            "jobs": [job],
            "parentJobId": parent_job_id,
            "hop": hop + 1,
        }
        if parent_release is not None:
            message["parentRelease"] = parent_release
        sns.publish(TopicArn=topic_arn, Message=json.dumps(message))
        published.append({"id": job_id, "worker": worker})
    return published


def _skill_for(skill_id: str, source: dict[str, object]) -> Skill:
    skill_dir = os.environ.get(SKILL_DIR_ENV, "").strip()
    if skill_dir:
        return load_skill(Path(skill_dir))
    return Skill(
        source=Path("."),
        prompt_file=Path("prompt.md"),
        skill_file=Path("SKILL.md"),
        skill_id=skill_id,
        instruction=str(source.get("prompt") or ""),
        worker=os.environ.get(WORKER_MODULE_ENV, ""),
    )


def _worker_from_env() -> Worker:
    spec = os.environ.get(WORKER_MODULE_ENV, "").strip()
    if not spec:
        raise RuntimeError(f"{WORKER_MODULE_ENV} is required")
    return load_worker(spec)


def _accepted_invocation(body: bytes) -> dict[str, object]:
    fields = _unwrap(body)
    metadata_raw = fields.get("metadata")
    metadata: dict[str, object] = metadata_raw if isinstance(metadata_raw, dict) else {}
    job_raw = fields.get("job")
    job: dict[str, object] = job_raw if isinstance(job_raw, dict) else {}
    if not job:
        nested_job = metadata.get("job")
        if isinstance(nested_job, dict):
            job = cast(dict[str, object], nested_job)
    job_id = str(job.get("id") or job.get("slug") or metadata.get("slug") or fields.get("slug") or "").strip()
    run_id = str(metadata.get("runId") or fields.get("runId") or "").strip()
    if not job_id or not run_id:
        raise RuntimeError("job id and runId are required")
    return {"accepted": True, "slug": job_id, "runId": run_id}


def _start_background_job(
    body: bytes,
    *,
    s3: S3Client,
    sfn: SfnClient,
    sns: SnsClient | None = None,
) -> threading.Thread:
    thread = threading.Thread(
        target=_run_accepted_job,
        args=(body, s3, sfn, sns),
        daemon=True,
        name="worker-job",
    )
    _BACKGROUND_JOBS.append(thread)
    thread.start()
    return thread


def _run_accepted_job(
    body: bytes,
    s3: S3Client,
    sfn: SfnClient,
    sns: SnsClient | None = None,
) -> None:
    try:
        handle_agent(
            body,
            s3=s3,
            sfn=sfn,
            sns=sns,
            topic_arn=os.environ.get(JOBS_TOPIC_ARN_ENV, ""),
        )
    except Exception:
        LOGGER.exception("background worker job failed")


def _unwrap(payload: object) -> dict[str, object]:
    current: object = payload
    if isinstance(current, (bytes, bytearray)):
        current = current.decode("utf-8")
    if isinstance(current, str):
        current = json.loads(current)
    if (
        isinstance(current, dict)
        and isinstance(current.get("input"), dict)
        and not any(key in current for key in ("job", "runId", "metadata", "taskToken", "slug"))
    ):
        current = current["input"]
    if not isinstance(current, dict):
        raise RuntimeError("payload must be a JSON object")
    return {str(key): value for key, value in current.items()}


def _key_prefix(bundle_uri: str, run_id: str) -> str:
    parsed = urlparse(bundle_uri)
    if parsed.scheme == "s3" and parsed.path.strip("/"):
        path = parsed.path.strip("/")
        return path if path.endswith("/") else f"{path}/"
    return f"runs/{run_id}/"


if __name__ == "__main__":
    serve()

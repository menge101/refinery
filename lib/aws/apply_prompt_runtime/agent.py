from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import Protocol
from typing import cast
from urllib.parse import urlparse

import boto3

from lib.aws.apply_prompt.bundle import SKILL_BRANCH_PROTECTION, resolve_apply_prompt_secret_id
from lib.aws.apply_prompt.execute import process_one
from lib.aws.apply_prompt.log import configure_logging, set_log_stream
from lib.aws.apply_prompt.models import DEFAULT_MODEL_ID, RepoOutcome
from lib.aws.apply_prompt.npm_auth import configure_npm_auth
from lib.aws.bitbucket.client import CommandRunner, HttpFetch, HttpPost
from lib.aws.bitbucket.credentials import SecretsClient, resolve_write_token

LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 8080
LOGGER = logging.getLogger(__name__)

Worker = Callable[..., RepoOutcome]
_BACKGROUND_JOBS: list[threading.Thread] = []


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    block_on_close = False


class S3Client(Protocol):
    def put_object(self, **kwargs: object) -> object: ...


class SfnClient(Protocol):
    def send_task_success(self, **kwargs: object) -> object: ...

    def send_task_failure(self, **kwargs: object) -> object: ...


def log_runtime_tools() -> None:
    LOGGER.info(
        "runtime tools npm=%s git=%s PATH=%s",
        shutil.which("npm") or "missing",
        shutil.which("git") or "missing",
        os.environ.get("PATH", ""),
    )


def handler(payload: object, context: object = None) -> dict[str, object]:
    configure_logging()
    log_runtime_tools()
    _try_configure_npm_auth()
    return handle_agent(
        payload,
        s3=cast(S3Client, boto3.client("s3")),
        sfn=cast(SfnClient, boto3.client("stepfunctions")),
        secrets=cast(SecretsClient, boto3.client("secretsmanager")),
    )


def handle_agent(
    payload: object,
    *,
    s3: S3Client,
    sfn: SfnClient,
    bucket: str = "",
    secrets: SecretsClient | None = None,
    worker: Worker | None = None,
    fetch: HttpFetch | None = None,
    fetch_post: HttpPost | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, object]:
    configure_logging()
    body = _unwrap(payload)
    prompt = body.get("prompt")
    if prompt is None:
        prompt = ""
    if not isinstance(prompt, str):
        raise RuntimeError("prompt must be a string")
    metadata = body.get("metadata")
    fields = metadata if isinstance(metadata, dict) else {}
    slug = str(fields.get("slug") or body.get("slug") or "").strip()
    run_id = str(fields.get("runId") or body.get("runId") or "").strip()
    mode = str(fields.get("mode") or body.get("mode") or "plan").strip() or "plan"
    bundle_uri = str(fields.get("bundleUri") or body.get("bundleUri") or "").strip()
    task_token = str(body.get("taskToken") or fields.get("taskToken") or "").strip()
    files = str(fields.get("files") or body.get("files") or "").strip()
    skill_id = str(fields.get("skill") or body.get("skill") or "").strip()
    workspace = str(fields.get("workspace") or body.get("workspace") or "").strip()
    account = str(fields.get("account") or body.get("account") or "").strip()
    branch = str(fields.get("branch") or body.get("branch") or "").strip()
    model_id = (
        str(fields.get("modelId") or body.get("modelId") or "").strip()
        or os.environ.get("MODEL_ID", "").strip()
        or DEFAULT_MODEL_ID
    )
    requested_secret = str(fields.get("secretId") or body.get("secretId") or "").strip()
    env_secret = (
        os.environ.get("BITBUCKET_ADMIN_SECRET_ID", "")
        if skill_id == SKILL_BRANCH_PROTECTION
        else os.environ.get("BITBUCKET_SECRET_ID", "")
    )
    secret_id = resolve_apply_prompt_secret_id(
        skill_id=skill_id,
        secret_id=requested_secret or env_secret,
    )
    secret_key = str(fields.get("secretKey") or body.get("secretKey") or "").strip()
    if slug and run_id:
        set_log_stream(f"{run_id}-{slug}")
    LOGGER.info(
        "handle_agent start slug=%s run_id=%s mode=%s skill=%s secret_id=%s model=%s",
        slug,
        run_id,
        mode,
        skill_id,
        secret_id,
        model_id,
    )
    log_runtime_tools()
    if not slug or not run_id:
        raise RuntimeError("slug and runId are required")
    secrets_client = secrets
    if secrets_client is None:
        secrets_client = cast(SecretsClient, boto3.client("secretsmanager"))
    run = worker if worker is not None else process_one
    try:
        token = resolve_write_token(token="", secret_id=secret_id, secret_key=secret_key, secrets=secrets_client)
        result = run(
            slug=slug,
            mode=mode,
            prompt=prompt,
            files=files,
            skill_id=skill_id,
            workspace=workspace,
            account=account,
            branch=branch,
            model_id=model_id,
            token=token,
            fetch=fetch,
            fetch_post=fetch_post,
            runner=runner,
        )
    except Exception as exc:
        LOGGER.exception("handle_agent worker failed slug=%s run_id=%s", slug, run_id)
        result = {
            "repository": f"{workspace}/{slug}" if workspace else slug,
            "slug": slug,
            "status": "failed",
            "detail": str(exc),
            "pull_request": "",
            "include": "",
            "label": "",
            "reason": "",
        }
    outcome: dict[str, object] = {
        "slug": result["slug"],
        "runId": run_id,
        "mode": mode,
        "status": result["status"],
        "include": result["include"],
        "detail": result["detail"],
        "label": result["label"],
        "reason": result["reason"],
        "repository": result["repository"],
        "pull_request": result["pull_request"],
        "bundleUri": bundle_uri,
    }
    selected_bucket = bucket.strip() or os.environ.get("RUNS_BUCKET", "").strip()
    if selected_bucket:
        prefix = _key_prefix(bundle_uri, run_id)
        s3.put_object(
            Bucket=selected_bucket,
            Key=f"{prefix}outcomes/{slug}.json",
            Body=json.dumps(outcome).encode("utf-8"),
            ContentType="application/json",
        )
    LOGGER.info(
        "handle_agent done slug=%s run_id=%s status=%s label=%s detail=%s",
        outcome["slug"],
        run_id,
        outcome["status"],
        outcome["label"],
        outcome["detail"],
    )
    if task_token:
        try:
            sfn.send_task_success(taskToken=task_token, output=json.dumps(outcome))
        except Exception as exc:
            LOGGER.exception("SendTaskSuccess failed slug=%s run_id=%s", slug, run_id)
            sfn.send_task_failure(taskToken=task_token, error="ApplyPromptAgentFailed", cause=str(exc)[:256])
            raise
    return outcome


def handle_http_request(
    method: str,
    path: str,
    body: bytes,
    *,
    s3: S3Client | None = None,
    sfn: SfnClient | None = None,
) -> tuple[int, dict[str, object]]:
    route = path.split("?", 1)[0].rstrip("/") or "/"
    if method == "GET" and route in {"/ping", "/health"}:
        return 200, {"status": "Healthy"}
    if method == "POST" and route in {"/invocations", "/invoke"}:
        try:
            accepted = _accepted_invocation(body)
        except Exception as exc:
            LOGGER.exception("apply-prompt AgentCore invocation failed")
            return 500, {"error": str(exc)[:256]}
        _start_background_job(
            body,
            s3=s3 or cast(S3Client, boto3.client("s3")),
            sfn=sfn or cast(SfnClient, boto3.client("stepfunctions")),
        )
        LOGGER.info("accepted AgentCore invocation slug=%s run_id=%s", accepted["slug"], accepted["runId"])
        return 200, accepted
    return 404, {"error": "not found"}


def _accepted_invocation(body: bytes) -> dict[str, object]:
    fields = _unwrap(body)
    metadata = fields.get("metadata")
    nested = metadata if isinstance(metadata, dict) else {}
    slug = str(nested.get("slug") or fields.get("slug") or "").strip()
    run_id = str(nested.get("runId") or fields.get("runId") or "").strip()
    if not slug or not run_id:
        raise RuntimeError("slug and runId are required")
    return {"accepted": True, "slug": slug, "runId": run_id}


def _start_background_job(body: bytes, *, s3: S3Client, sfn: SfnClient) -> threading.Thread:
    thread = threading.Thread(
        target=_run_accepted_job,
        args=(body, s3, sfn),
        daemon=True,
        name="apply-prompt-job",
    )
    _BACKGROUND_JOBS.append(thread)
    thread.start()
    return thread


def _run_accepted_job(body: bytes, s3: S3Client, sfn: SfnClient) -> None:
    try:
        handle_agent(body, s3=s3, sfn=sfn)
    except Exception:
        LOGGER.exception("background apply-prompt job failed")


def _try_configure_npm_auth(secrets: SecretsClient | None = None) -> None:
    try:
        configure_npm_auth(secrets=secrets or cast(SecretsClient, boto3.client("secretsmanager")))
    except Exception:
        LOGGER.exception("npm auth is not configured; private package installs will fail")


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


def serve(host: str = LISTEN_HOST, port: int = LISTEN_PORT) -> None:
    configure_logging()
    log_runtime_tools()
    _try_configure_npm_auth()
    LOGGER.info("apply-prompt agent listening on %s:%s", host, port)
    ThreadingHTTPServer((host, port), AgentCoreHandler).serve_forever()


def wait_background_jobs(timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    for thread in list(_BACKGROUND_JOBS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        thread.join(timeout=remaining)


def _unwrap(payload: object) -> dict[str, object]:
    current: object = payload
    if isinstance(current, (bytes, bytearray)):
        current = current.decode("utf-8")
    if isinstance(current, str):
        current = json.loads(current)
    if isinstance(current, dict) and "input" in current and isinstance(current["input"], dict):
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

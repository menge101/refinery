from __future__ import annotations

import ast
import json
import logging
import runpy
import subprocess as subprocess_mod
import sys
import threading
from http.server import HTTPServer
from pathlib import Path
from threading import Thread
from typing import cast
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from lib.aws.apply_prompt.bundle import (
    BRANCH_PROTECTION_SECRET_ID,
    SKILL_BRANCH_PROTECTION,
    WRITE_SECRET_ID,
)
from lib.aws.apply_prompt.execute import process_one
from lib.aws.apply_prompt.models import DEFAULT_MODEL_ID, RepoOutcome
from lib.aws.apply_prompt_runtime import handle_agent, handle_dispatch, handle_start, handle_summarize
from lib.aws.apply_prompt_runtime.agent import (
    AgentCoreHandler,
    handle_http_request,
    serve,
    wait_background_jobs,
)
import lib.aws.apply_prompt_runtime.agent as agent_module
import lib.aws.apply_prompt_runtime.dispatch as dispatch_module
import lib.aws.apply_prompt_runtime.start as start_module
import lib.aws.apply_prompt_runtime.summarize as summarize_module
from tests.unit.test_branch_protection import FakeSecrets, ProtectionFetch, RecordingPost


@pytest.fixture(autouse=True)
def isolate_npmrc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NPM_CONFIG_USERCONFIG", str(tmp_path / ".npmrc"))


class FakeSfn:
    def __init__(self, *, fail_success: bool = False) -> None:
        self.fail_success = fail_success
        self.starts: list[dict[str, object]] = []
        self.successes: list[dict[str, object]] = []
        self.failures: list[dict[str, object]] = []

    def start_execution(self, **kwargs: object) -> dict[str, object]:
        self.starts.append(dict(kwargs))
        return {"executionArn": "arn:aws:states:us-east-1:1:execution:ApplyPrompt:abc"}

    def send_task_success(self, **kwargs: object) -> dict[str, str]:
        if self.fail_success:
            raise RuntimeError("token rejected")
        self.successes.append(dict(kwargs))
        return {}

    def send_task_failure(self, **kwargs: object) -> dict[str, str]:
        self.failures.append(dict(kwargs))
        return {}


class FakeAgentCore:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def invoke_agent_runtime(self, **kwargs: object) -> dict[str, str]:
        self.calls.append(dict(kwargs))
        return {"status": "ok"}


class FakeS3:
    def __init__(self) -> None:
        self.puts: list[dict[str, object]] = []

    def put_object(self, **kwargs: object) -> dict[str, str]:
        self.puts.append(dict(kwargs))
        return {}


def _planned_worker(**kwargs: object) -> RepoOutcome:
    slug = str(kwargs.get("slug") or "")
    return {
        "repository": f"ws/{slug}",
        "slug": slug,
        "status": "planned",
        "detail": "ok",
        "pull_request": "",
        "include": "true",
        "label": "",
        "reason": "",
    }


def test_start_from_sns_and_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    sfn = FakeSfn()
    started = handle_start(
        {
            "Records": [
                {
                    "Sns": {
                        "Message": json.dumps(
                            {
                                "mode": "preview",
                                "slugs": ["alpha", " beta ", "alpha"],
                                "bundleUri": "s3://bucket/runs/one/",
                            }
                        )
                    }
                }
            ]
        },
        sfn_client=sfn,
        machine_arn="arn:sm",
    )
    assert started["slugCount"] == 2
    payload = json.loads(cast(str, sfn.starts[0]["input"]))
    assert payload["slugs"] == ["alpha", "beta"]
    assert payload["runId"]
    assert payload["prompt"] == ""
    assert payload["skill"] == ""
    assert payload["files"] == ""
    assert payload["modelId"] == DEFAULT_MODEL_ID
    assert start_module.FALLBACK_MODEL_ID == DEFAULT_MODEL_ID
    chosen = handle_start(
        {
            "mode": "plan",
            "slugs": ["chosen"],
            "bundleUri": "s3://b/r/",
            "modelId": "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        },
        sfn_client=sfn,
        machine_arn="arn:sm",
    )
    assert chosen["slugCount"] == 1
    assert json.loads(cast(str, sfn.starts[-1]["input"]))["modelId"] == "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    monkeypatch.setenv("MODEL_ID", "us.anthropic.claude-haiku-4-5-20251001-v1:0")
    env_model = handle_start(
        {"mode": "plan", "slugs": ["env"], "bundleUri": "s3://b/r/"},
        sfn_client=sfn,
        machine_arn="arn:sm",
    )
    assert env_model["slugCount"] == 1
    assert json.loads(cast(str, sfn.starts[-1]["input"]))["modelId"] == "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    monkeypatch.delenv("MODEL_ID", raising=False)
    direct = handle_start(
        {"runId": "fixed", "mode": "apply", "slugs": ["gamma"], "bundleUri": "s3://b/r/"},
        sfn_client=sfn,
        machine_arn="arn:sm",
    )
    assert direct["runId"] == "fixed"
    nested = handle_start(
        {"Records": [{"Sns": {"Message": {"mode": "plan", "slugs": ["z"], "bundleUri": "s3://b/z"}}}]},
        sfn_client=sfn,
        machine_arn="arn:sm",
    )
    assert nested["slugCount"] == 1
    empty_records = handle_start(
        {"Records": [], "mode": "plan", "slugs": ["solo"], "bundleUri": "s3://b/x"},
        sfn_client=sfn,
        machine_arn="arn:sm",
    )
    assert empty_records["slugCount"] == 1
    with pytest.raises(ValueError, match="mode"):
        handle_start(
            {"mode": "nope", "slugs": ["a"], "bundleUri": "s3://b/x"},
            sfn_client=sfn,
            machine_arn="arn:sm",
        )
    with pytest.raises(ValueError, match="bundleUri"):
        handle_start({"slugs": ["a"], "mode": "plan"}, sfn_client=sfn, machine_arn="arn:sm")
    with pytest.raises(ValueError, match="slugs"):
        handle_start({"mode": "plan", "bundleUri": "s3://b/x", "slugs": []}, sfn_client=sfn, machine_arn="arn:sm")
    with pytest.raises(ValueError, match="slugs"):
        handle_start({"mode": "plan", "bundleUri": "s3://b/x", "slugs": ["  "]}, sfn_client=sfn, machine_arn="arn:sm")
    with pytest.raises(ValueError, match="SNS envelope"):
        handle_start({"Records": [{"Sns": "nope"}]}, sfn_client=sfn, machine_arn="arn:sm")
    with pytest.raises(ValueError, match="SNS record"):
        handle_start({"Records": ["x"]}, sfn_client=sfn, machine_arn="arn:sm")
    with pytest.raises(ValueError, match="SNS message is empty"):
        handle_start({"Records": [{"Sns": {"Message": ""}}]}, sfn_client=sfn, machine_arn="arn:sm")
    with pytest.raises(ValueError, match="SNS message is empty"):
        handle_start({"Records": [{"Sns": {"Message": "  "}}]}, sfn_client=sfn, machine_arn="arn:sm")
    with pytest.raises(ValueError, match="JSON object"):
        handle_start({"Records": [{"Sns": {"Message": "[]"}}]}, sfn_client=sfn, machine_arn="arn:sm")
    monkeypatch.setenv("STATE_MACHINE_ARN", "arn:from-env")
    enved = handle_start(
        {"mode": "classify", "slugs": ["z"], "bundleUri": "s3://b/z"},
        sfn_client=sfn,
    )
    assert sfn.starts[-1]["stateMachineArn"] == "arn:from-env"
    assert enved["slugCount"] == 1


def test_dispatch_invokes_runtime_without_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeAgentCore()
    result = handle_dispatch(
        {
            "slug": "my-service",
            "runId": "run1",
            "mode": "preview",
            "bundleUri": "s3://bucket/runs/run1/",
            "taskToken": "tok",
        },
        agentcore=client,
        runtime_arn="arn:runtime",
    )
    assert result["dispatched"] is True
    call = client.calls[0]
    assert call["agentRuntimeArn"] == "arn:runtime"
    session = str(call["runtimeSessionId"])
    assert len(session) >= 33
    payload = json.loads(cast(bytes, call["payload"]).decode("utf-8"))
    assert payload["prompt"] == ""
    assert payload["metadata"]["slug"] == "my-service"
    assert payload["metadata"]["skill"] == ""
    assert payload["metadata"]["modelId"] == ""
    handle_dispatch(
        {
            "slug": "with-model",
            "runId": "run1",
            "mode": "preview",
            "bundleUri": "s3://bucket/runs/run1/",
            "taskToken": "tok",
            "modelId": "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        },
        agentcore=client,
        runtime_arn="arn:runtime",
    )
    with_model = json.loads(cast(bytes, client.calls[-1]["payload"]).decode("utf-8"))
    assert with_model["metadata"]["modelId"] == "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    monkeypatch.setenv("MODEL_ID", DEFAULT_MODEL_ID)
    handle_dispatch(
        {
            "slug": "env-model",
            "runId": "run1",
            "mode": "preview",
            "bundleUri": "s3://bucket/runs/run1/",
            "taskToken": "tok",
        },
        agentcore=client,
        runtime_arn="arn:runtime",
    )
    env_model = json.loads(cast(bytes, client.calls[-1]["payload"]).decode("utf-8"))
    assert env_model["metadata"]["modelId"] == DEFAULT_MODEL_ID
    monkeypatch.delenv("MODEL_ID", raising=False)
    with pytest.raises(ValueError, match="required"):
        handle_dispatch({"slug": "x"}, agentcore=client, runtime_arn="arn:runtime")
    monkeypatch.setenv("AGENT_RUNTIME_ARN", "arn:env-runtime")
    handle_dispatch(
        {
            "slug": "s",
            "runId": "r",
            "mode": "plan",
            "bundleUri": "s3://b/r/",
            "taskToken": "t",
            "prompt": "Protect the default branch.",
            "skill": SKILL_BRANCH_PROTECTION,
            "workspace": "mavenmachines",
        },
        agentcore=client,
    )
    forwarded = json.loads(cast(bytes, client.calls[-1]["payload"]).decode("utf-8"))
    assert forwarded["prompt"] == "Protect the default branch."
    assert forwarded["metadata"]["skill"] == SKILL_BRANCH_PROTECTION
    assert forwarded["metadata"]["workspace"] == "mavenmachines"
    handle_dispatch(
        {
            "slug": "s2",
            "runId": "r2",
            "mode": "plan",
            "bundleUri": "s3://b/r/",
            "taskToken": "t",
        },
        agentcore=client,
    )
    assert len(str(client.calls[-1]["runtimeSessionId"])) == 33
    handle_dispatch(
        {
            "slug": "a" * 200,
            "runId": "b" * 200,
            "mode": "plan",
            "bundleUri": "s3://b/r/",
            "taskToken": "t",
        },
        agentcore=client,
        runtime_arn="arn:runtime",
    )
    assert len(str(client.calls[-1]["runtimeSessionId"])) == 256


def test_summarize_writes_summary_and_repos(monkeypatch: pytest.MonkeyPatch) -> None:
    s3 = FakeS3()
    result = handle_summarize(
        {
            "runId": "run9",
            "mode": "classify",
            "bundleUri": "s3://bucket/runs/run9",
            "outcomes": [
                {"slug": "keep", "include": "true"},
                {"slug": "also", "include": True},
                {"slug": "drop", "include": "false"},
                "ignored",
            ],
        },
        s3=s3,
        bucket="bucket",
    )
    assert result["included"] == 2
    assert result["summaryKey"] == "runs/run9/summary.json"
    repos = next(item for item in s3.puts if str(item["Key"]).endswith("repos.txt"))
    assert b"keep" in cast(bytes, repos["Body"])
    fallback = handle_summarize({"runId": "z", "outcomes": None}, s3=s3, bucket="bucket")
    assert fallback["summaryKey"] == "runs/z/summary.json"
    with pytest.raises(ValueError, match="runId"):
        handle_summarize({}, s3=s3, bucket="bucket")
    with pytest.raises(ValueError, match="outcomes"):
        handle_summarize({"runId": "x", "outcomes": {}}, s3=s3, bucket="bucket")
    monkeypatch.setenv("RUNS_BUCKET", "env-bucket")
    handle_summarize({"runId": "env", "outcomes": []}, s3=s3)
    assert s3.puts[-1]["Bucket"] == "env-bucket"


def test_agent_callback_and_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    s3 = FakeS3()
    sfn = FakeSfn()
    secrets = FakeSecrets()
    payload = {
        "prompt": "apply-prompt",
        "metadata": {
            "slug": "svc",
            "runId": "run2",
            "mode": "apply",
            "bundleUri": "s3://bucket/runs/run2/",
            "taskToken": "tok-1",
        },
    }
    monkeypatch.setenv("RUNS_BUCKET", "bucket")
    monkeypatch.delenv("BITBUCKET_SECRET_ID", raising=False)
    monkeypatch.delenv("BITBUCKET_ADMIN_SECRET_ID", raising=False)
    seen: list[str] = []

    def _capture_model(**kwargs: object) -> RepoOutcome:
        seen.append(str(kwargs.get("model_id") or ""))
        return _planned_worker(**kwargs)

    result = handle_agent(payload, s3=s3, sfn=sfn, secrets=secrets, worker=_capture_model)
    assert seen[-1] == DEFAULT_MODEL_ID
    assert secrets.calls[-1] == WRITE_SECRET_ID
    monkeypatch.setenv("MODEL_ID", "us.anthropic.claude-haiku-4-5-20251001-v1:0")
    env_agent = handle_agent(payload, s3=s3, sfn=sfn, secrets=secrets, worker=_capture_model)
    assert env_agent["slug"] == "svc"
    assert seen[-1] == "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    monkeypatch.delenv("MODEL_ID", raising=False)
    haiku = handle_agent(
        {
            **payload,
            "metadata": {**cast(dict[str, object], payload["metadata"]), "modelId": "us.anthropic.claude-haiku-4-5"},
        },
        s3=s3,
        sfn=sfn,
        secrets=secrets,
        worker=_capture_model,
    )
    assert haiku["slug"] == "svc"
    assert seen[-1] == "us.anthropic.claude-haiku-4-5"
    admin = handle_agent(
        payload,
        s3=s3,
        sfn=sfn,
        secrets=FakeSecrets('{"email":"dev@example.com","token":"admin-tok"}'),
        worker=_planned_worker,
    )
    assert admin["status"] == "planned"
    assert result["slug"] == "svc"
    assert result["status"] == "planned"
    assert sfn.successes
    assert any("outcomes/svc.json" in str(item["Key"]) for item in s3.puts)
    wrapped = handle_agent(
        json.dumps({"input": payload}),
        s3=s3,
        sfn=sfn,
        bucket="bucket",
        secrets=secrets,
        worker=_planned_worker,
    )
    assert wrapped["slug"] == "svc"
    binary = handle_agent(
        json.dumps(payload).encode(),
        s3=s3,
        sfn=sfn,
        bucket="bucket",
        secrets=secrets,
        worker=_planned_worker,
    )
    assert binary["runId"] == "run2"
    skipped = handle_agent(payload, s3=s3, sfn=sfn, bucket=" ", secrets=secrets, worker=_planned_worker)
    assert skipped["slug"] == "svc"
    omitted_prompt = handle_agent(
        {"metadata": {"slug": "svc", "runId": "run2", "mode": "plan", "taskToken": "t"}},
        s3=s3,
        sfn=sfn,
        secrets=secrets,
        worker=_planned_worker,
    )
    assert omitted_prompt["slug"] == "svc"
    with pytest.raises(RuntimeError, match="prompt must be a string"):
        handle_agent(
            {"prompt": 1, "taskToken": "t", "metadata": {"slug": "s", "runId": "r"}},
            s3=s3,
            sfn=sfn,
            secrets=secrets,
            worker=_planned_worker,
        )
    with pytest.raises(RuntimeError, match="JSON object"):
        handle_agent([], s3=s3, sfn=sfn, secrets=secrets, worker=_planned_worker)
    with pytest.raises(RuntimeError, match="required"):
        handle_agent({"prompt": "x"}, s3=s3, sfn=sfn, secrets=secrets, worker=_planned_worker)
    failing = FakeSfn(fail_success=True)
    with pytest.raises(RuntimeError, match="token rejected"):
        handle_agent(payload, s3=s3, sfn=failing, bucket="bucket", secrets=secrets, worker=_planned_worker)
    assert failing.failures
    monkeypatch.delenv("RUNS_BUCKET", raising=False)
    no_bucket = handle_agent(payload, s3=s3, sfn=sfn, secrets=secrets, worker=_planned_worker)
    assert no_bucket["slug"] == "svc"
    debug_sfn = FakeSfn()
    debug_payload = {
        "prompt": "apply-prompt",
        "metadata": {"slug": "svc", "runId": "r", "mode": "plan", "bundleUri": "s3://b/r/"},
    }
    debug_run = handle_agent(
        debug_payload,
        s3=s3,
        sfn=debug_sfn,
        bucket="bucket",
        secrets=secrets,
        worker=_planned_worker,
    )
    assert debug_run["slug"] == "svc"
    assert debug_sfn.successes == []
    assert debug_sfn.failures == []

    def _boom(**kwargs: object) -> RepoOutcome:
        raise RuntimeError("worker boom")

    crashed = handle_agent(payload, s3=s3, sfn=sfn, secrets=secrets, worker=_boom)
    assert crashed["status"] == "failed"
    assert "worker boom" in crashed["detail"]


def test_agent_http_routes(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    s3 = FakeS3()
    sfn = FakeSfn()

    class FakeBoto:
        def client(self, name: str) -> object:
            if name == "s3":
                return s3
            if name == "secretsmanager":
                return FakeSecrets()
            return sfn

    monkeypatch.setattr(agent_module, "process_one", _planned_worker)
    monkeypatch.setattr(agent_module, "boto3", FakeBoto())
    status, ping = handle_http_request("GET", "/ping", b"", s3=s3, sfn=sfn)
    assert status == 200
    assert ping["status"] == "Healthy"
    health, _body = handle_http_request("GET", "/health?x=1", b"", s3=s3, sfn=sfn)
    assert health == 200
    missing, not_found = handle_http_request("GET", "/nope", b"", s3=s3, sfn=sfn)
    assert missing == 404
    assert not_found["error"] == "not found"
    payload = json.dumps(
        {
            "prompt": "apply-prompt",
            "metadata": {"slug": "svc", "runId": "r", "taskToken": "t"},
        }
    ).encode()
    ok, outcome = handle_http_request("POST", "/invocations", payload, s3=s3, sfn=sfn)
    assert ok == 200
    assert outcome == {"accepted": True, "slug": "svc", "runId": "r"}
    wait_background_jobs()
    assert sfn.successes
    with caplog.at_level(logging.ERROR, logger="lib.aws.apply_prompt_runtime.agent"):
        failed, error = handle_http_request("POST", "/invoke", b"{}", s3=s3, sfn=sfn)
    assert failed == 500
    assert "slug and runId are required" in str(error["error"])
    assert "apply-prompt AgentCore invocation failed" in caplog.text
    assert "slug and runId are required" in caplog.text
    created, accepted = handle_http_request("POST", "/invocations", payload)
    assert created == 200
    assert accepted["accepted"] is True
    wait_background_jobs()


def test_http_invocations_returns_before_worker_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    s3 = FakeS3()
    sfn = FakeSfn()
    started = threading.Event()
    release = threading.Event()
    monkeypatch.setenv("BITBUCKET_API_TOKEN", "test-token")
    monkeypatch.setattr(agent_module.boto3, "client", lambda *args, **kwargs: FakeSecrets())

    def slow_worker(**kwargs: object) -> RepoOutcome:
        started.set()
        assert release.wait(timeout=2)
        return _planned_worker(**kwargs)

    monkeypatch.setattr(agent_module, "process_one", slow_worker)
    payload = json.dumps(
        {
            "prompt": "apply-prompt",
            "metadata": {"slug": "svc", "runId": "r", "taskToken": "t"},
        }
    ).encode()
    ok, outcome = handle_http_request("POST", "/invocations", payload, s3=s3, sfn=sfn)
    assert ok == 200
    assert outcome["accepted"] is True
    assert not sfn.successes
    assert started.wait(timeout=2)
    release.set()
    wait_background_jobs()
    assert sfn.successes


def test_background_job_logs_handle_agent_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    s3 = FakeS3()
    sfn = FakeSfn(fail_success=True)
    monkeypatch.setattr(agent_module, "process_one", _planned_worker)
    payload = json.dumps(
        {
            "prompt": "apply-prompt",
            "metadata": {"slug": "svc", "runId": "r", "taskToken": "t"},
        }
    ).encode()
    with caplog.at_level(logging.ERROR, logger="lib.aws.apply_prompt_runtime.agent"):
        ok, _outcome = handle_http_request("POST", "/invocations", payload, s3=s3, sfn=sfn)
        wait_background_jobs()
    assert ok == 200
    assert "background apply-prompt job failed" in caplog.text


def test_try_configure_npm_auth_writes_and_swallows_errors(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    npmrc = tmp_path / ".npmrc"
    secrets = FakeSecrets('{"NPM_TOKEN":"npm-from-sm"}')  # gitleaks:allow trufflehog:ignore
    agent_module._try_configure_npm_auth(secrets=secrets)
    assert "//registry.npmjs.org/:_authToken=npm-from-sm" in npmrc.read_text(encoding="utf-8")
    assert secrets.calls == ["npm/access_token"]

    class BoomSecrets:
        def get_secret_value(self, **kwargs: object) -> dict:
            raise RuntimeError("denied")

    with caplog.at_level(logging.ERROR, logger="lib.aws.apply_prompt_runtime.agent"):
        agent_module._try_configure_npm_auth(secrets=BoomSecrets())
    assert "npm auth is not configured" in caplog.text


def test_wait_background_jobs_times_out() -> None:
    blocker = threading.Event()
    threads = [threading.Thread(target=blocker.wait, daemon=True) for _ in range(2)]
    for thread in threads:
        agent_module._BACKGROUND_JOBS.append(thread)
        thread.start()
    wait_background_jobs(timeout=0.01)
    assert all(thread.is_alive() for thread in threads)
    blocker.set()
    for thread in threads:
        thread.join(timeout=1)


def test_agent_http_server(monkeypatch: pytest.MonkeyPatch) -> None:
    s3 = FakeS3()
    sfn = FakeSfn()

    class FakeBoto:
        def client(self, name: str) -> object:
            if name == "s3":
                return s3
            if name == "secretsmanager":
                return FakeSecrets()
            return sfn

    monkeypatch.setattr(agent_module, "process_one", _planned_worker)
    monkeypatch.setattr(agent_module, "boto3", FakeBoto())
    server = HTTPServer(("127.0.0.1", 0), AgentCoreHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = int(server.server_address[1])
    try:
        with urlopen(f"http://127.0.0.1:{port}/ping") as ping:
            assert ping.status == 200
        request = Request(
            f"http://127.0.0.1:{port}/invocations",
            data=json.dumps(
                {"prompt": "apply-prompt", "metadata": {"slug": "svc", "runId": "r", "taskToken": "t"}}
            ).encode(),
            method="POST",
        )
        with urlopen(request) as invoked:
            body = json.loads(invoked.read().decode())
            assert body["accepted"] is True
            assert body["slug"] == "svc"
        wait_background_jobs()
        empty = Request(f"http://127.0.0.1:{port}/invocations", data=b"", method="POST")
        with pytest.raises(HTTPError) as missing:
            urlopen(empty)
        assert missing.value.code == 500
        with pytest.raises(HTTPError) as unknown:
            urlopen(f"http://127.0.0.1:{port}/missing")
        assert unknown.value.code == 404
    finally:
        server.shutdown()
        thread.join(timeout=2)


def test_agent_module_main(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    class FakeServer:
        def __init__(self, address: object, handler: object) -> None:
            seen.append((address, handler))

        def serve_forever(self) -> None:
            return

    monkeypatch.setattr("http.server.HTTPServer", FakeServer)
    monkeypatch.setattr("boto3.client", lambda *_args, **_kwargs: FakeSecrets())
    monkeypatch.setattr("lib.aws.apply_prompt.npm_auth.configure_npm_auth", lambda **kwargs: True)
    runpy.run_path(agent_module.__file__, run_name="__main__")
    assert seen


def test_serve_starts_http_server(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[object, object]] = []

    class FakeServer:
        def __init__(self, address: tuple[str, int], handler: object) -> None:
            seen.append((address, handler))

        def serve_forever(self) -> None:
            return

    monkeypatch.setattr(agent_module, "ThreadingHTTPServer", FakeServer)
    monkeypatch.setattr(agent_module, "_try_configure_npm_auth", lambda secrets=None: None)
    serve("127.0.0.1", 9999)
    assert seen == [(("127.0.0.1", 9999), AgentCoreHandler)]


def test_lambda_handlers_bind_boto(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeBoto:
        def client(self, name: str) -> object:
            if name == "stepfunctions":
                return FakeSfn()
            if name == "s3":
                return FakeS3()
            if name == "secretsmanager":
                return FakeSecrets()
            return FakeAgentCore()

    monkeypatch.setattr(agent_module, "process_one", _planned_worker)
    monkeypatch.setattr(start_module, "boto3", FakeBoto())
    monkeypatch.setattr(dispatch_module, "boto3", FakeBoto())
    monkeypatch.setattr(summarize_module, "boto3", FakeBoto())
    monkeypatch.setattr(agent_module, "boto3", FakeBoto())
    monkeypatch.setenv("STATE_MACHINE_ARN", "arn:sm")
    monkeypatch.setenv("AGENT_RUNTIME_ARN", "arn:rt")
    monkeypatch.setenv("RUNS_BUCKET", "bucket")
    assert (
        start_module.handler(
            {"mode": "plan", "slugs": ["a"], "bundleUri": "s3://b/r/"},
            None,
        )["slugCount"]
        == 1
    )
    assert (
        dispatch_module.handler(
            {
                "slug": "a",
                "runId": "r",
                "mode": "plan",
                "bundleUri": "s3://b/r/",
                "taskToken": "t",
            },
            None,
        )["dispatched"]
        is True
    )
    assert summarize_module.handler({"runId": "r", "outcomes": []}, None)["runId"] == "r"
    assert (
        agent_module.handler(
            {"prompt": "apply-prompt", "metadata": {"slug": "a", "runId": "r", "taskToken": "t"}},
            None,
        )["slug"]
        == "a"
    )


def test_start_forwards_job_fields() -> None:
    sfn = FakeSfn()
    handle_start(
        {
            "mode": "plan",
            "slugs": ["my-service"],
            "bundleUri": "s3://b/r/",
            "prompt": "Protect the default branch.",
            "skill": SKILL_BRANCH_PROTECTION,
            "workspace": "mavenmachines",
            "files": "bitbucket-pipelines.yml",
        },
        sfn_client=sfn,
        machine_arn="arn:sm",
    )
    payload = json.loads(cast(str, sfn.starts[0]["input"]))
    assert payload["skill"] == SKILL_BRANCH_PROTECTION
    assert payload["workspace"] == "mavenmachines"
    assert payload["prompt"] == "Protect the default branch."
    assert payload["files"] == "bitbucket-pipelines.yml"


def test_agent_runs_process_one(monkeypatch: pytest.MonkeyPatch) -> None:
    s3 = FakeS3()
    sfn = FakeSfn()
    secrets = FakeSecrets()
    monkeypatch.setenv("BITBUCKET_SECRET_ID", WRITE_SECRET_ID)
    result = handle_agent(
        {
            "prompt": "Protect the default branch.",
            "metadata": {
                "slug": "my-service",
                "runId": "run9",
                "mode": "plan",
                "bundleUri": "s3://bucket/runs/run9/",
                "taskToken": "tok",
                "skill": SKILL_BRANCH_PROTECTION,
                "workspace": "mavenmachines",
            },
        },
        s3=s3,
        sfn=sfn,
        bucket="bucket",
        secrets=secrets,
        worker=process_one,
        fetch=ProtectionFetch(),
        fetch_post=RecordingPost(),
    )
    assert result["status"] == "planned"
    assert result["include"] == "true"
    assert result["slug"] == "my-service"
    assert secrets.calls[-1] == BRANCH_PROTECTION_SECRET_ID

    def boom(**kwargs: object) -> RepoOutcome:
        raise RuntimeError("worker exploded")

    failed = handle_agent(
        {
            "prompt": "x",
            "metadata": {"slug": "svc", "runId": "r", "mode": "plan", "taskToken": "t", "bundleUri": "s3://b/r/"},
        },
        s3=s3,
        sfn=sfn,
        secrets=secrets,
        worker=boom,
    )
    assert failed["status"] == "failed"
    assert "worker exploded" in str(failed["detail"])
    missing_key = handle_agent(
        {
            "prompt": "x",
            "metadata": {"slug": "svc", "runId": "r", "mode": "plan", "taskToken": "t", "bundleUri": "s3://b/r/"},
        },
        s3=s3,
        sfn=sfn,
        secrets=FakeSecrets('{"a":"1","b":"2"}'),
        worker=boom,
    )
    assert missing_key["status"] == "failed"
    assert "secret-key" in str(missing_key["detail"])
    assert sfn.successes


def test_agent_runtime_dockerfile_has_python_node_and_git() -> None:
    from infrastructure.apply_prompt_stack import (
        LIB_DIR,
        agent_runtime_dockerfile_text,
        agent_runtime_image_build_command,
        agent_runtime_image_uri,
    )
    from lib.aws.apply_prompt.runtime_config import (
        AGENT_RUNTIME_DEPS,
        AGENT_RUNTIME_IMAGE_REPOSITORY,
        AGENT_RUNTIME_IMAGE_TAG,
        AGENT_RUNTIME_LIB_PACKAGES,
        APPLY_PROMPT_RUNTIME_CONFIG,
    )

    image_dir = APPLY_PROMPT_RUNTIME_CONFIG.image_directory
    dockerfile = image_dir / "Dockerfile"
    assert dockerfile.is_file()
    assert dockerfile.parent == image_dir
    text = agent_runtime_dockerfile_text(runtime=APPLY_PROMPT_RUNTIME_CONFIG)
    assert "python:3.15" in text
    assert "node:24" in text
    assert "git" in text
    assert "EXPOSE 8080" in text
    assert 'CMD ["python", "agent.py"]' in text
    for dep in AGENT_RUNTIME_DEPS:
        assert dep in text
    for name in AGENT_RUNTIME_LIB_PACKAGES:
        assert f"/aws/{name}" in text
    for extra in ("project_catalog", "package_bump", "package_inventory", "efficiency_metrics"):
        assert extra not in text
    assert APPLY_PROMPT_RUNTIME_CONFIG.platform == "linux/arm64"
    assert "linux/arm64" in text
    with pytest.raises(ValueError, match="tag is required"):
        agent_runtime_image_build_command(" ", runtime=APPLY_PROMPT_RUNTIME_CONFIG)
    command = agent_runtime_image_build_command(
        "apply-prompt-agent:pytest",
        runtime=APPLY_PROMPT_RUNTIME_CONFIG,
    )
    assert command[:5] == [
        "docker",
        "buildx",
        "build",
        "--platform",
        APPLY_PROMPT_RUNTIME_CONFIG.platform,
    ]
    assert "--provenance=false" in command
    assert "--sbom=false" in command
    assert "--load" in command
    assert command[-5:] == [
        "--build-context",
        f"src={LIB_DIR}",
        "-t",
        "apply-prompt-agent:pytest",
        str(image_dir),
    ]
    assert AGENT_RUNTIME_IMAGE_REPOSITORY == "apply-prompt-agent"
    assert AGENT_RUNTIME_IMAGE_TAG != "latest"
    uri = agent_runtime_image_uri(
        account="779846793683",
        region="us-east-1",
        runtime=APPLY_PROMPT_RUNTIME_CONFIG,
    )
    assert uri.endswith(f"/{AGENT_RUNTIME_IMAGE_REPOSITORY}:{AGENT_RUNTIME_IMAGE_TAG}")
    assert uri.startswith("779846793683.dkr.ecr.us-east-1.amazonaws.com/")
    with pytest.raises(ValueError, match="must not be latest"):
        agent_runtime_image_uri(
            account="779846793683",
            region="us-east-1",
            tag="latest",
            runtime=APPLY_PROMPT_RUNTIME_CONFIG,
        )
    with pytest.raises(ValueError, match="must not be latest"):
        agent_runtime_image_uri(
            account="779846793683",
            region="us-east-1",
            tag=" ",
            runtime=APPLY_PROMPT_RUNTIME_CONFIG,
        )
    with pytest.raises(ValueError, match="account and region"):
        agent_runtime_image_uri(
            account=" ",
            region="us-east-1",
            tag="v1",
            runtime=APPLY_PROMPT_RUNTIME_CONFIG,
        )


BANNED_RUNTIME_IMPORTS = (
    "lib.aws.project_catalog",
    "lib.aws.package_bump",
    "lib.aws.package_inventory",
    "lib.aws.efficiency_metrics",
)


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_apply_prompt_runtime_import_graph_excludes_catalog() -> None:
    roots = (
        Path("lib/aws/apply_prompt"),
        Path("lib/aws/apply_prompt_runtime"),
        Path("lib/aws/bitbucket"),
    )
    for root in roots:
        for path in root.rglob("*.py"):
            for module in _imported_modules(path):
                for banned in BANNED_RUNTIME_IMPORTS:
                    assert module != banned
                    assert not module.startswith(f"{banned}.")


def test_process_one_import_does_not_load_catalog() -> None:
    script = (
        "import sys\n"
        "from lib.aws.apply_prompt.execute import process_one\n"
        "banned = [name for name in sys.modules if name.startswith("
        "('lib.aws.project_catalog', 'lib.aws.package_bump', "
        "'lib.aws.package_inventory', 'lib.aws.efficiency_metrics'))]\n"
        "assert not banned, banned\n"
        "assert process_one is not None\n"
    )
    completed = subprocess_mod.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr

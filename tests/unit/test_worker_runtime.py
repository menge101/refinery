from __future__ import annotations

import json
from typing import cast

import pytest

import lib.worker_runtime.dispatch as dispatch_module
import lib.worker_runtime.start as start_module
import lib.worker_runtime.summarize as summarize_module
from lib.worker_runtime.dispatch import handle_dispatch
from lib.worker_runtime.start import handle_start
from lib.worker_runtime.summarize import handle_summarize


class FakeSfn:
    def __init__(self) -> None:
        self.starts: list[dict[str, object]] = []

    def start_execution(self, **kwargs: object) -> dict[str, object]:
        self.starts.append(kwargs)
        return {"executionArn": "arn:execution"}


class FakeAgentCore:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def invoke_agent_runtime(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        return {}


class FakeS3:
    def __init__(self) -> None:
        self.puts: list[dict[str, object]] = []

    def put_object(self, **kwargs: object) -> object:
        self.puts.append(kwargs)
        return {}


def test_start_legacy_slugs_builds_jobs() -> None:
    sfn = FakeSfn()
    result = handle_start(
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
    assert result["slugCount"] == 2
    assert result["jobCount"] == 2
    payload = json.loads(cast(str, sfn.starts[0]["input"]))
    assert payload["slugs"] == ["alpha", "beta"]
    assert [job["id"] for job in payload["jobs"]] == ["alpha", "beta"]
    assert payload["jobs"][0]["input"] is None
    assert payload["jobs"][0]["mode"] == "preview"
    assert payload["jobs"][0]["bundleUri"] == "s3://bucket/runs/one/"
    assert payload["modelId"] == start_module.DEFAULT_MODEL_ID


def test_start_generic_jobs_preserves_input() -> None:
    sfn = FakeSfn()
    result = handle_start(
        {
            "runId": "run1",
            "worker": "default-worker",
            "jobs": [
                {"id": "fetch", "input": {"url": "https://example.test"}},
                {"slug": "second", "input": [1, 2], "mode": "apply", "worker": "other"},
            ],
            "modelId": "model",
        },
        sfn_client=sfn,
        machine_arn="arn:sm",
    )
    assert result["jobCount"] == 2
    payload = json.loads(cast(str, sfn.starts[0]["input"]))
    assert payload["worker"] == "default-worker"
    assert payload["slugs"] == ["fetch", "second"]
    assert payload["jobs"][0]["id"] == "fetch"
    assert payload["jobs"][0]["worker"] == "default-worker"
    assert payload["jobs"][0]["input"] == {"url": "https://example.test"}
    assert payload["jobs"][0]["mode"] == "plan"
    assert payload["jobs"][1]["slug"] == "second"
    assert payload["jobs"][1]["worker"] == "other"
    assert payload["jobs"][1]["mode"] == "apply"
    assert payload["jobs"][1]["modelId"] == "model"


def test_start_jobs_validation() -> None:
    sfn = FakeSfn()
    with pytest.raises(ValueError, match="jobs"):
        handle_start({"jobs": []}, sfn_client=sfn, machine_arn="arn:sm")
    with pytest.raises(ValueError, match="jobs"):
        handle_start({"jobs": "nope"}, sfn_client=sfn, machine_arn="arn:sm")
    with pytest.raises(ValueError, match="job must be an object"):
        handle_start({"jobs": ["x"]}, sfn_client=sfn, machine_arn="arn:sm")
    with pytest.raises(ValueError, match="job id"):
        handle_start({"jobs": [{"input": {}}]}, sfn_client=sfn, machine_arn="arn:sm")


def test_start_legacy_validation_and_sns_errors() -> None:
    sfn = FakeSfn()
    with pytest.raises(ValueError, match="mode"):
        handle_start(
            {"mode": "nope", "slugs": ["a"], "bundleUri": "s3://b/x"},
            sfn_client=sfn,
            machine_arn="arn:sm",
        )
    with pytest.raises(ValueError, match="bundleUri"):
        handle_start({"slugs": ["a"], "mode": "plan"}, sfn_client=sfn, machine_arn="arn:sm")
    with pytest.raises(ValueError, match="slugs"):
        handle_start(
            {"mode": "plan", "bundleUri": "s3://b/x", "slugs": []},
            sfn_client=sfn,
            machine_arn="arn:sm",
        )
    with pytest.raises(ValueError, match="slugs"):
        handle_start(
            {"mode": "plan", "bundleUri": "s3://b/x", "slugs": ["  "]},
            sfn_client=sfn,
            machine_arn="arn:sm",
        )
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
    with pytest.raises(ValueError, match="SNS message is empty"):
        handle_start({"Records": [{"Sns": {"Message": 3}}]}, sfn_client=sfn, machine_arn="arn:sm")
    direct = handle_start(
        {"Records": [{"Sns": {"Message": {"mode": "plan", "slugs": ["d"], "bundleUri": "s3://b/d"}}}]},
        sfn_client=sfn,
        machine_arn="arn:sm",
    )
    assert direct["slugCount"] == 1


def test_start_uses_env_machine_and_model(monkeypatch: pytest.MonkeyPatch) -> None:
    sfn = FakeSfn()
    monkeypatch.setenv("STATE_MACHINE_ARN", "arn:from-env")
    monkeypatch.setenv("MODEL_ID", "env-model")
    result = handle_start(
        {"mode": "classify", "slugs": ["z"], "bundleUri": "s3://b/z"},
        sfn_client=sfn,
    )
    assert sfn.starts[-1]["stateMachineArn"] == "arn:from-env"
    assert result["slugCount"] == 1
    payload = json.loads(cast(str, sfn.starts[-1]["input"]))
    assert payload["modelId"] == "env-model"


def test_start_handler_uses_boto3(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeSfn()
    monkeypatch.setenv("STATE_MACHINE_ARN", "arn:from-env")
    monkeypatch.setattr(start_module.boto3, "client", lambda _name: client)
    result = start_module.handler(
        {"mode": "plan", "slugs": ["a"], "bundleUri": "s3://b/r"},
        object(),
    )
    assert result["slugCount"] == 1


def test_dispatch_generic_job() -> None:
    client = FakeAgentCore()
    result = handle_dispatch(
        {
            "job": {"id": "fetch", "input": {"url": "https://example.test"}, "skill": "web"},
            "runId": "run1",
            "taskToken": "tok",
        },
        agentcore=client,
        runtime_arn="arn:runtime",
    )
    assert result == {
        "dispatched": True,
        "slug": "fetch",
        "jobId": "fetch",
        "runId": "run1",
        "worker": "",
    }
    call = client.calls[0]
    assert call["agentRuntimeArn"] == "arn:runtime"
    assert len(str(call["runtimeSessionId"])) >= 33
    payload = json.loads(cast(bytes, call["payload"]).decode())
    assert payload["job"]["input"] == {"url": "https://example.test"}
    assert payload["metadata"]["runId"] == "run1"
    assert payload["metadata"]["taskToken"] == "tok"
    assert payload["metadata"]["id"] == "fetch"
    assert payload["metadata"]["slug"] == "fetch"
    assert payload["slug"] == "fetch"
    assert payload["mode"] == "task"
    assert payload["input"] == {"url": "https://example.test"}


def test_dispatch_legacy_event_and_env_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeAgentCore()
    monkeypatch.setenv("AGENT_RUNTIME_ARN", "arn:env-runtime")
    monkeypatch.setenv("MODEL_ID", "env-model")
    result = handle_dispatch(
        {
            "slug": "svc",
            "runId": "run1",
            "mode": "preview",
            "bundleUri": "s3://bucket/runs/run1/",
            "taskToken": "tok",
            "prompt": "do it",
        },
        agentcore=client,
    )
    assert result["slug"] == "svc"
    payload = json.loads(cast(bytes, client.calls[0]["payload"]).decode())
    assert payload["metadata"]["slug"] == "svc"
    assert payload["metadata"]["modelId"] == "env-model"
    assert payload["prompt"] == "do it"
    assert client.calls[0]["agentRuntimeArn"] == "arn:env-runtime"
    long_id = "a" * 200
    handle_dispatch(
        {"slug": long_id, "runId": "b" * 200, "taskToken": "t"},
        agentcore=client,
        runtime_arn="arn:runtime",
    )
    assert len(str(client.calls[-1]["runtimeSessionId"])) == 256


class FakeRegistry:
    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping = mapping
        self.calls: list[str] = []

    def resolve(self, worker: str) -> str:
        self.calls.append(worker)
        return self.mapping[worker]


def test_dispatch_uses_worker_registry() -> None:
    client = FakeAgentCore()
    registry = FakeRegistry({"web": "arn:web"})
    result = handle_dispatch(
        {
            "job": {"id": "j", "worker": "web"},
            "runId": "r",
            "taskToken": "t",
        },
        agentcore=client,
        registry=registry,
    )
    assert result["worker"] == "web"
    assert registry.calls == ["web"]
    assert client.calls[0]["agentRuntimeArn"] == "arn:web"
    assert json.loads(cast(bytes, client.calls[0]["payload"]).decode())["metadata"]["worker"] == "web"


def test_dispatch_unknown_worker_fails() -> None:
    client = FakeAgentCore()
    with pytest.raises(KeyError):
        handle_dispatch(
            {"job": {"id": "j", "worker": "missing"}, "runId": "r", "taskToken": "t"},
            agentcore=client,
            registry=FakeRegistry({}),
        )


def test_dispatch_requires_ids() -> None:
    client = FakeAgentCore()
    with pytest.raises(ValueError, match="required"):
        handle_dispatch({"slug": "x"}, agentcore=client, runtime_arn="arn:runtime")


def test_dispatch_handler_uses_boto3(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeAgentCore()
    monkeypatch.setenv("AGENT_RUNTIME_ARN", "arn:env-runtime")
    monkeypatch.setattr(dispatch_module.boto3, "client", lambda _name: client)
    result = dispatch_module.handler(
        {"slug": "svc", "runId": "r", "taskToken": "t"},
        object(),
    )
    assert result["dispatched"] is True


def test_summarize_writes_summary_and_repos(monkeypatch: pytest.MonkeyPatch) -> None:
    s3 = FakeS3()
    result = handle_summarize(
        {
            "runId": "run9",
            "bundleUri": "s3://bucket/runs/run9",
            "outcomes": [
                {"slug": "a", "include": True},
                {"id": "b", "include": "yes"},
                {"slug": "c", "include": False},
            ],
        },
        s3=s3,
        bucket="bucket",
    )
    assert result == {"runId": "run9", "included": 2, "summaryKey": "runs/run9/summary.json"}
    summary = json.loads(cast(bytes, s3.puts[0]["Body"]).decode())
    assert summary["included"] == ["a", "b"]
    assert s3.puts[1]["Key"] == "runs/run9/repos.txt"
    assert b"# included by skilled worker" in cast(bytes, s3.puts[1]["Body"])


def test_summarize_validation_and_env_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    s3 = FakeS3()
    monkeypatch.setenv("RUNS_BUCKET", "env-bucket")
    result = handle_summarize({"runId": "z", "outcomes": None}, s3=s3)
    assert result["summaryKey"] == "runs/z/summary.json"
    with pytest.raises(ValueError, match="runId"):
        handle_summarize({}, s3=s3, bucket="bucket")
    with pytest.raises(ValueError, match="outcomes"):
        handle_summarize({"runId": "x", "outcomes": {}}, s3=s3, bucket="bucket")


def test_summarize_handler_uses_boto3(monkeypatch: pytest.MonkeyPatch) -> None:
    s3 = FakeS3()
    monkeypatch.setenv("RUNS_BUCKET", "env-bucket")
    monkeypatch.setattr(summarize_module.boto3, "client", lambda _name: s3)
    result = summarize_module.handler({"runId": "r", "outcomes": []}, object())
    assert result["runId"] == "r"

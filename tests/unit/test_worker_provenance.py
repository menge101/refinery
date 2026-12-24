from __future__ import annotations

import json
from typing import cast

from lib.refine.models import EmittedJob, TaskRequest, TaskResult
from lib.worker_runtime.agent import handle_agent
from lib.worker_runtime.dispatch import handle_dispatch
from lib.worker_runtime.registry import WorkerRegistry
from tests.unit.test_worker_releases import IMAGE_URI, RUNTIME_ARN, make_release


class FakeAgentCore:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def invoke_agent_runtime(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        return {}


class FailingRegistry:
    def resolve(self, worker: str) -> str:
        raise AssertionError("pinned jobs must not resolve the registry")


class FakeS3:
    def __init__(self) -> None:
        self.puts: list[dict[str, object]] = []

    def put_object(self, **kwargs: object) -> object:
        self.puts.append(kwargs)
        return {}


class FakeSfn:
    def __init__(self) -> None:
        self.successes: list[dict[str, object]] = []
        self.failures: list[dict[str, object]] = []

    def send_task_success(self, **kwargs: object) -> object:
        self.successes.append(kwargs)
        return {}

    def send_task_failure(self, **kwargs: object) -> object:
        self.failures.append(kwargs)
        return {}


class FakeSns:
    def __init__(self) -> None:
        self.publishes: list[dict[str, object]] = []

    def publish(self, **kwargs: object) -> object:
        self.publishes.append(kwargs)
        return {}


class FakeWorker:
    def __init__(self, result: object) -> None:
        self.result = result

    def __call__(self, _request: TaskRequest) -> TaskResult:
        if isinstance(self.result, Exception):
            raise self.result
        return cast(TaskResult, self.result)


def _release_payload() -> dict[str, object]:
    release = make_release()
    payload = release.to_manifest()
    payload["notPrimitive"] = {"nested": True}
    return payload


def test_dispatch_uses_pinned_runtime_and_release() -> None:
    release = _release_payload()
    client = FakeAgentCore()
    registry: WorkerRegistry = FailingRegistry()

    result = handle_dispatch(
        {
            "job": {
                "id": "j",
                "worker": "invoice-prod",
                "runtimeArn": RUNTIME_ARN,
                "workerVersion": "1.2.3",
                "workerImageUri": IMAGE_URI,
                "release": release,
            },
            "runId": "r",
            "taskToken": "t",
        },
        agentcore=client,
        registry=registry,
    )

    assert result["runtimeArn"] == RUNTIME_ARN
    assert result["version"] == "1.2.3"
    result_release = result["release"]
    assert isinstance(result_release, dict)
    assert result_release["label"] == "invoice-extract-v1.2.3"
    assert "notPrimitive" not in result_release
    assert client.calls[0]["agentRuntimeArn"] == RUNTIME_ARN
    payload = json.loads(cast(bytes, client.calls[0]["payload"]).decode())
    assert payload["runtimeArn"] == RUNTIME_ARN
    assert payload["worker"] == "invoice-prod"
    assert payload["release"]["label"] == "invoice-extract-v1.2.3"
    assert payload["release"]["gitSha"] == "a" * 40
    assert "notPrimitive" not in payload["release"]
    assert payload["metadata"]["runtimeArn"] == RUNTIME_ARN
    assert payload["metadata"]["workerVersion"] == "1.2.3"
    assert payload["metadata"]["workerImageUri"] == IMAGE_URI


def test_dispatch_release_without_worker_label_is_recorded() -> None:
    release = make_release().to_manifest()
    client = FakeAgentCore()
    result = handle_dispatch(
        {
            "job": {"id": "j", "runtimeArn": RUNTIME_ARN, "release": release},
            "runId": "r",
            "taskToken": "t",
        },
        agentcore=client,
    )
    assert result["worker"] == ""
    assert result["release"] == release
    assert "runtimeArn" not in result


def test_outcome_contains_release_provenance_and_parent_release() -> None:
    release = make_release()
    parent = make_release(worker="parent", version="1.0.0").to_manifest()
    s3 = FakeS3()
    sfn = FakeSfn()
    sns = FakeSns()
    worker = FakeWorker(
        TaskResult(
            status="ok",
            detail="done",
            output={"answer": 1},
            emit=(EmittedJob(worker="child-v1-0-0", input={"x": 1}, job_id="child"),),
        )
    )
    outcome = handle_agent(
        {
            "job": {
                "id": "j",
                "worker": "invoice-prod",
                "runtimeArn": release.runtime_arn,
                "workerVersion": release.version,
                "workerImageUri": release.image_uri,
                "modelId": release.model_id,
                "release": release.to_manifest(),
                "parentRelease": parent,
            },
            "runId": "r",
            "taskToken": "t",
        },
        s3=s3,
        sfn=sfn,
        sns=sns,
        topic_arn="arn:topic",
        bucket="bucket",
        worker=worker,
    )

    assert outcome["worker"] == "invoice-prod"
    assert outcome["runtimeArn"] == release.runtime_arn
    assert outcome["workerVersion"] == release.version
    assert outcome["workerImageUri"] == release.image_uri
    assert outcome["modelId"] == release.model_id
    assert outcome["release"] == release.to_manifest()
    assert outcome["parentRelease"] == parent
    stored = json.loads(cast(bytes, s3.puts[0]["Body"]).decode())
    assert stored["release"]["label"] == release.label
    message = json.loads(cast(str, sns.publishes[0]["Message"]))
    assert message["parentRelease"] == release.to_manifest()
    assert message["jobs"][0]["parentRelease"] == release.to_manifest()


def test_failed_outcome_keeps_release_provenance() -> None:
    release = make_release()
    sfn = FakeSfn()
    outcome = handle_agent(
        {
            "job": {
                "id": "j",
                "worker": release.label,
                "runtimeArn": release.runtime_arn,
                "workerVersion": release.version,
                "workerImageUri": release.image_uri,
                "modelId": release.model_id,
                "release": release.to_manifest(),
            },
            "runId": "r",
        },
        s3=FakeS3(),
        sfn=sfn,
        worker=FakeWorker(RuntimeError("boom")),
    )

    assert outcome["status"] == "failed"
    assert outcome["worker"] == release.label
    assert outcome["runtimeArn"] == release.runtime_arn
    assert outcome["workerVersion"] == release.version
    assert outcome["workerImageUri"] == release.image_uri
    assert outcome["modelId"] == release.model_id
    assert outcome["release"] == release.to_manifest()
    assert outcome["parentRelease"] is None

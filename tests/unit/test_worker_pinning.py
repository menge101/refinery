from __future__ import annotations

import json
from typing import cast

import pytest

import lib.worker_runtime.start as start_module
from lib.worker_runtime.registry import WorkerRegistration
from lib.worker_runtime.start import handle_start
from tests.unit.test_worker_releases import RUNTIME_ARN, make_release


class FakeSfn:
    def __init__(self) -> None:
        self.starts: list[dict[str, object]] = []

    def start_execution(self, **kwargs: object) -> dict[str, object]:
        self.starts.append(kwargs)
        return {"executionArn": "arn:execution"}


class FakeLookup:
    def __init__(self, mapping: dict[str, WorkerRegistration]) -> None:
        self.mapping = mapping
        self.calls: list[str] = []

    def get(self, worker: str) -> WorkerRegistration:
        self.calls.append(worker)
        return self.mapping[worker]


def _payload(sfn: FakeSfn) -> dict[str, object]:
    return json.loads(cast(str, sfn.starts[0]["input"]))


def _job(sfn: FakeSfn) -> dict[str, object]:
    jobs = _payload(sfn)["jobs"]
    assert isinstance(jobs, list)
    job = jobs[0]
    assert isinstance(job, dict)
    return job


def _release_field(job: dict[str, object], key: str) -> object:
    release = job["release"]
    assert isinstance(release, dict)
    return release[key]


def test_start_pins_release_and_strips_caller_supplied_pins() -> None:
    release = make_release()
    registration = WorkerRegistration(
        worker="invoice-prod",
        runtime_arn=release.runtime_arn,
        image_uri=release.image_uri,
        version=release.version,
        kind="alias",
        release=release,
        target_label=release.label,
    )
    lookup = FakeLookup({"invoice-prod": registration})
    sfn = FakeSfn()

    handle_start(
        {
            "runId": "run1",
            "jobs": [
                {
                    "id": "extract",
                    "worker": "invoice-prod",
                    "runtimeArn": "arn:aws:bedrock-agentcore:us-east-1:779846793683:runtime/evil",
                    "release": {"label": "spoofed"},
                    "workerVersion": "spoofed",
                    "workerImageUri": "spoofed",
                    "workerName": "spoofed",
                    "releaseLabel": "spoofed",
                    "modelId": "spoofed",
                }
            ],
        },
        sfn_client=sfn,
        machine_arn="arn:sm",
        registry=lookup,
    )

    job = _job(sfn)
    assert lookup.calls == ["invoice-prod"]
    assert job["runtimeArn"] == release.runtime_arn
    assert job["workerVersion"] == release.version
    assert job["workerImageUri"] == release.image_uri
    assert job["workerName"] == release.worker
    assert job["releaseLabel"] == release.label
    assert job["modelId"] == release.model_id
    assert _release_field(job, "label") == release.label
    assert _release_field(job, "gitSha") == release.git_sha


def test_start_pins_legacy_registration_without_release() -> None:
    lookup = FakeLookup(
        {
            "web": WorkerRegistration(
                worker="web",
                runtime_arn="arn:web",
                version="v1",
                image_uri="image",
            )
        }
    )
    sfn = FakeSfn()
    handle_start(
        {"runId": "r", "jobs": [{"id": "j", "worker": "web"}]},
        sfn_client=sfn,
        machine_arn="arn:sm",
        registry=lookup,
    )
    job = _job(sfn)
    assert job["runtimeArn"] == "arn:web"
    assert job["workerVersion"] == "v1"
    assert job["workerImageUri"] == "image"
    assert "release" not in job


def test_start_pins_default_runtime_for_unlabelled_jobs() -> None:
    sfn = FakeSfn()
    handle_start(
        {"runId": "r", "jobs": [{"id": "j"}]},
        sfn_client=sfn,
        machine_arn="arn:sm",
        default_runtime_arn=RUNTIME_ARN,
    )
    assert _job(sfn)["runtimeArn"] == RUNTIME_ARN


def test_start_without_registry_strips_pins_but_keeps_worker() -> None:
    sfn = FakeSfn()
    handle_start(
        {
            "runId": "r",
            "jobs": [
                {
                    "id": "j",
                    "worker": "web",
                    "runtimeArn": "arn:spoofed",
                    "release": {"label": "spoofed"},
                    "releaseLabel": "spoofed",
                    "workerVersion": "spoofed",
                    "workerImageUri": "spoofed",
                    "workerName": "spoofed",
                }
            ],
        },
        sfn_client=sfn,
        machine_arn="arn:sm",
    )
    job = _job(sfn)
    assert job["worker"] == "web"
    assert "runtimeArn" not in job
    assert "release" not in job
    assert "releaseLabel" not in job
    assert "workerVersion" not in job
    assert "workerImageUri" not in job
    assert "workerName" not in job


def test_start_uses_environment_default_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_RUNTIME_ARN", RUNTIME_ARN)
    sfn = FakeSfn()
    handle_start(
        {"runId": "r", "jobs": [{"id": "j"}]},
        sfn_client=sfn,
        machine_arn="arn:sm",
    )
    assert _job(sfn)["runtimeArn"] == RUNTIME_ARN


def test_start_handler_resolves_worker_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    release = make_release()
    registration = WorkerRegistration(
        worker=release.label,
        runtime_arn=release.runtime_arn,
        version=release.version,
        image_uri=release.image_uri,
        kind="release",
        release=release,
    )
    lookup = FakeLookup({release.label: registration})
    sfn = FakeSfn()
    monkeypatch.setattr(start_module, "registry_from_env", lambda: lookup)
    monkeypatch.setattr(start_module.boto3, "client", lambda _name: sfn)
    monkeypatch.setenv("STATE_MACHINE_ARN", "arn:sm")

    result = start_module.handler(
        {"runId": "r", "jobs": [{"id": "j", "worker": release.label}]},
        object(),
    )

    assert result["jobCount"] == 1
    job = _job(sfn)
    assert job["runtimeArn"] == release.runtime_arn
    assert _release_field(job, "label") == release.label


def test_start_handler_skips_registry_without_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    sfn = FakeSfn()

    def unexpected_registry() -> object:
        raise AssertionError("registry should not be created")

    monkeypatch.setattr(start_module, "registry_from_env", unexpected_registry)
    monkeypatch.setattr(start_module.boto3, "client", lambda _name: sfn)
    monkeypatch.setenv("STATE_MACHINE_ARN", "arn:sm")

    start_module.handler({"runId": "r", "jobs": [{"id": "j"}]}, object())
    start_module.handler(
        {"runId": "r", "mode": "plan", "slugs": ["a"], "bundleUri": "s3://b/r"},
        object(),
    )
    assert len(sfn.starts) == 2


def test_start_handler_top_level_worker_uses_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    registration = WorkerRegistration(worker="web", runtime_arn=RUNTIME_ARN)
    lookup = FakeLookup({"web": registration})
    sfn = FakeSfn()
    monkeypatch.setattr(start_module, "registry_from_env", lambda: lookup)
    monkeypatch.setattr(start_module.boto3, "client", lambda _name: sfn)
    monkeypatch.setenv("STATE_MACHINE_ARN", "arn:sm")

    start_module.handler(
        {"runId": "r", "worker": "web", "jobs": [{"id": "j"}]},
        object(),
    )
    assert _job(sfn)["runtimeArn"] == RUNTIME_ARN


def test_start_unknown_worker_fails_before_execution() -> None:
    sfn = FakeSfn()
    with pytest.raises(KeyError):
        handle_start(
            {"runId": "r", "jobs": [{"id": "j", "worker": "missing"}]},
            sfn_client=sfn,
            machine_arn="arn:sm",
            registry=FakeLookup({}),
        )
    assert not sfn.starts


def test_start_resolves_each_worker_label_once() -> None:
    registration = WorkerRegistration(worker="web", runtime_arn=RUNTIME_ARN)
    lookup = FakeLookup({"web": registration})
    sfn = FakeSfn()
    handle_start(
        {
            "runId": "r",
            "jobs": [
                {"id": "a", "worker": "web"},
                {"id": "b", "worker": "web"},
            ],
        },
        sfn_client=sfn,
        machine_arn="arn:sm",
        registry=lookup,
    )
    assert lookup.calls == ["web"]
    jobs = _payload(sfn)["jobs"]
    assert isinstance(jobs, list)
    assert [job["runtimeArn"] for job in jobs if isinstance(job, dict)] == [RUNTIME_ARN, RUNTIME_ARN]

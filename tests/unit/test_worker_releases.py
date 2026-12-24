from __future__ import annotations

import json
from pathlib import Path

import pytest

import lib.worker_runtime.registry as registry_module
from lib.worker_runtime.releases import (
    ALIAS_KIND,
    RELEASE_KIND,
    ReleaseValidationError,
    WorkerRelease,
    create_release,
    release_from_item,
    release_label,
    release_manifest_json,
    skill_sha256,
    write_release_manifest,
)
from lib.worker_runtime.registry import (
    DynamoWorkerRegistry,
    WorkerRegistryError,
    delete_worker,
    get_release,
    get_worker,
    list_releases,
    list_workers,
    promote_alias,
    put_release,
    put_worker,
    rollback_alias,
)
from tests.unit.test_worker_registry import FakeTable

RUNTIME_ARN = "arn:aws:bedrock-agentcore:us-east-1:779846793683:runtime/abc123"
IMAGE_URI = "779846793683.dkr.ecr.us-east-1.amazonaws.com/worker:20261224120000"
GIT_SHA = "a" * 40
SKILL_SHA = "b" * 64
MODEL_ID = "amazon.nova-pro-v1:0"


def make_release(**overrides: object) -> WorkerRelease:
    values: dict[str, object] = {
        "worker": "invoice-extract",
        "version": "1.2.3",
        "runtime_arn": RUNTIME_ARN,
        "image_uri": IMAGE_URI,
        "git_sha": GIT_SHA,
        "skill_sha256": SKILL_SHA,
        "model_id": MODEL_ID,
        "created_at": "2026-12-24T00:00:00+00:00",
    }
    values.update(overrides)
    return create_release(
        worker=str(values["worker"]),
        version=str(values["version"]),
        runtime_arn=str(values["runtime_arn"]),
        image_uri=str(values["image_uri"]),
        git_sha=str(values["git_sha"]),
        skill_sha256=str(values["skill_sha256"]),
        model_id=str(values["model_id"]),
        contract_version=str(values.get("contract_version", "1")),
        image_digest=str(values.get("image_digest", "")),
        created_at=str(values["created_at"]),
    )


def test_release_label_manifest_and_item_round_trip() -> None:
    release = make_release()
    assert release.label == "invoice-extract-v1.2.3"
    assert release.release_id == "invoice-extract:1.2.3"
    manifest = release.to_manifest()
    assert manifest["label"] == release.label
    assert manifest["runtimeArn"] == RUNTIME_ARN
    assert json.loads(release_manifest_json(release))["gitSha"] == GIT_SHA

    item = release.to_item()
    assert item["worker"] == release.label
    assert item["kind"] == RELEASE_KIND
    assert item["immutable"] is True
    loaded = release_from_item(item)
    assert loaded == release


def test_release_label_helper_validates() -> None:
    assert release_label("web", "1.0.0") == "web-v1.0.0"
    with pytest.raises(ReleaseValidationError, match="worker name"):
        release_label("Bad", "1.0.0")
    with pytest.raises(ReleaseValidationError, match="version"):
        release_label("web", "v1")


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"worker": "Bad"}, "worker name"),
        ({"version": "1.0"}, "version"),
        ({"version": "01.0.0"}, "version"),
        ({"runtime_arn": "arn:runtime"}, "runtime ARN"),
        ({"image_uri": "repo/image"}, "non-latest tag"),
        ({"image_uri": "repo/image:latest"}, "non-latest tag"),
        ({"image_uri": "repo/image:bad tag"}, "whitespace"),
        ({"image_uri": "repo/image@sha256:bad"}, "image digest"),
        ({"git_sha": "abc"}, "git SHA"),
        ({"skill_sha256": "xyz"}, "skill SHA-256"),
        ({"model_id": " "}, "model id"),
        ({"contract_version": " "}, "contract version"),
        ({"contract_version": "two words"}, "contract version"),
        ({"image_digest": "sha256:bad"}, "image digest"),
        (
            {"image_uri": "repo/image@sha256:" + "c" * 64, "image_digest": "sha256:" + "d" * 64},
            "does not match",
        ),
    ],
)
def test_release_validation(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(ReleaseValidationError, match=message):
        make_release(**overrides)


def test_release_digest_uri_and_image_digest() -> None:
    digest = "sha256:" + "c" * 64
    release = make_release(image_uri=f"repo/image@{digest}")
    assert release.image_digest == digest

    matching = make_release(image_digest=digest)
    assert matching.image_digest == digest


def test_skill_hash_is_deterministic_and_content_sensitive(tmp_path: Path) -> None:
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "prompt.md").write_text("one", encoding="utf-8")
    (skill / "SKILL.md").write_text("two", encoding="utf-8")
    first = skill_sha256(skill)
    assert first == skill_sha256(skill)
    (skill / "prompt.md").write_text("changed", encoding="utf-8")
    assert skill_sha256(skill) != first

    with pytest.raises(ReleaseValidationError, match="must be a directory"):
        skill_sha256(tmp_path / "missing")
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ReleaseValidationError, match="missing prompt.md"):
        skill_sha256(empty)


def test_release_from_item_rejects_legacy_and_tampered_labels() -> None:
    assert release_from_item({"worker": "legacy"}) is None
    item = make_release().to_item()
    item["releaseLabel"] = "other-v9.9.9"
    with pytest.raises(ReleaseValidationError, match="label does not match"):
        release_from_item(item)
    item = make_release().to_item()
    item["createdAt"] = ""
    with pytest.raises(ReleaseValidationError, match="created at"):
        release_from_item(item)


def test_write_release_manifest(tmp_path: Path) -> None:
    release = make_release()
    destination = tmp_path / "nested" / "release.json"
    write_release_manifest(destination, release)
    assert json.loads(destination.read_text(encoding="utf-8"))["label"] == release.label


def test_put_release_is_immutable() -> None:
    table = FakeTable()
    release = make_release()
    assert put_release(table, release=release, table_name="t") == release
    assert get_release(table, label=release.label, table_name="t") == release
    with pytest.raises(WorkerRegistryError, match="already exists"):
        put_release(table, release=release, table_name="t")
    with pytest.raises(WorkerRegistryError, match="immutable"):
        put_worker(table, worker=release.label, runtime_arn="arn:other", table_name="t")
    with pytest.raises(WorkerRegistryError, match="retained"):
        delete_worker(table, worker=release.label, table_name="t")


def test_put_release_rejects_invalid_manifest() -> None:
    table = FakeTable()
    invalid = WorkerRelease(
        worker="web",
        version="1.0.0",
        runtime_arn=RUNTIME_ARN,
        image_uri=IMAGE_URI,
        git_sha=GIT_SHA,
        skill_sha256=SKILL_SHA,
        model_id=MODEL_ID,
        created_at="",
    )
    with pytest.raises(WorkerRegistryError, match="created at"):
        put_release(table, release=invalid, table_name="t")


def test_put_release_rejects_reader_returning_none(monkeypatch: pytest.MonkeyPatch) -> None:
    table = FakeTable()
    monkeypatch.setattr(registry_module, "release_from_item", lambda _item: None)
    with pytest.raises(WorkerRegistryError, match="invalid release"):
        put_release(table, release=make_release(), table_name="t")


def test_get_release_rejects_legacy_and_missing() -> None:
    table = FakeTable()
    put_worker(table, worker="web", runtime_arn="arn:web", table_name="t")
    with pytest.raises(WorkerRegistryError, match="not an immutable release"):
        get_release(table, label="web", table_name="t")
    with pytest.raises(WorkerRegistryError, match="unknown worker"):
        get_release(table, label="missing", table_name="t")


def test_alias_promotion_and_rollback() -> None:
    table = FakeTable()
    first = make_release(version="1.0.0")
    second = make_release(version="1.1.0")
    put_release(table, release=first, table_name="t")
    put_release(table, release=second, table_name="t")
    registry = DynamoWorkerRegistry(table, table_name="t")

    promoted = promote_alias(table, alias="invoice-prod", release_label=first.label, table_name="t")
    assert promoted.kind == ALIAS_KIND
    assert promoted.release == first
    assert registry.resolve("invoice-prod") == first.runtime_arn

    promoted = promote_alias(table, alias="invoice-prod", release_label=second.label, table_name="t")
    assert promoted.previous_target_label == first.label
    assert registry.resolve("invoice-prod") == second.runtime_arn

    rolled_back = rollback_alias(table, alias="invoice-prod", table_name="t")
    assert rolled_back.release == first
    assert rolled_back.previous_target_label == second.label
    assert registry.resolve("invoice-prod") == first.runtime_arn

    rolled_forward = rollback_alias(table, alias="invoice-prod", table_name="t")
    assert rolled_forward.release == second


def test_alias_resolution_and_listing() -> None:
    table = FakeTable()
    release = make_release()
    put_release(table, release=release, table_name="t")
    promote_alias(table, alias="invoice-prod", release_label=release.label, table_name="t")

    registration = get_worker(table, worker="invoice-prod", table_name="t")
    assert registration.release == release
    payload = registration.to_dict()
    release_payload = payload["release"]
    assert isinstance(release_payload, dict)
    assert release_payload["label"] == release.label
    assert [item.label for item in list_releases(table, table_name="t")] == [release.label]
    workers = {item.worker: item for item in list_workers(table, table_name="t")}
    assert workers["invoice-prod"].kind == ALIAS_KIND
    assert workers["invoice-prod"].target_label == release.label


def test_alias_rejects_invalid_targets_and_names() -> None:
    table = FakeTable()
    release = make_release()
    put_release(table, release=release, table_name="t")
    put_worker(table, worker="legacy", runtime_arn="arn:legacy", table_name="t")

    with pytest.raises(WorkerRegistryError, match="unknown release"):
        promote_alias(table, alias="prod", release_label="missing", table_name="t")
    with pytest.raises(WorkerRegistryError, match="not an immutable release"):
        promote_alias(table, alias="prod", release_label="legacy", table_name="t")
    with pytest.raises(ReleaseValidationError, match="alias"):
        promote_alias(table, alias=release.label, release_label=release.label, table_name="t")
    with pytest.raises(WorkerRegistryError, match="alias label is already in use"):
        promote_alias(table, alias="legacy", release_label=release.label, table_name="t")
    with pytest.raises(ReleaseValidationError, match="alias"):
        promote_alias(table, alias="Bad", release_label=release.label, table_name="t")


def test_alias_rejects_disabled_release() -> None:
    table = FakeTable()
    release = make_release()
    put_release(table, release=release, table_name="t")
    table.items[release.label]["enabled"] = False
    with pytest.raises(WorkerRegistryError, match="disabled"):
        promote_alias(table, alias="prod", release_label=release.label, table_name="t")


def test_alias_with_missing_or_invalid_target() -> None:
    table = FakeTable()
    release = make_release()
    put_release(table, release=release, table_name="t")
    promote_alias(table, alias="prod", release_label=release.label, table_name="t")
    del table.items[release.label]
    with pytest.raises(WorkerRegistryError, match="unknown release"):
        get_worker(table, worker="prod", table_name="t")

    table = FakeTable(
        [
            {"worker": "prod", "kind": ALIAS_KIND, "runtimeArn": "arn:a"},
            {"worker": "legacy", "kind": "legacy", "runtimeArn": "arn:l"},
        ]
    )
    with pytest.raises(WorkerRegistryError, match="no target release"):
        get_worker(table, worker="prod", table_name="t")

    table = FakeTable(
        [
            {"worker": "prod", "kind": ALIAS_KIND, "targetLabel": "legacy", "runtimeArn": "arn:a"},
            {"worker": "legacy", "kind": "legacy", "runtimeArn": "arn:l"},
        ]
    )
    with pytest.raises(WorkerRegistryError, match="not an immutable release"):
        get_worker(table, worker="prod", table_name="t")


def test_rollback_requires_alias_and_previous_release() -> None:
    table = FakeTable()
    release = make_release()
    put_release(table, release=release, table_name="t")
    put_worker(table, worker="legacy", runtime_arn="arn:legacy", table_name="t")
    promote_alias(table, alias="prod", release_label=release.label, table_name="t")

    with pytest.raises(WorkerRegistryError, match="unknown worker"):
        rollback_alias(table, alias="missing", table_name="t")
    with pytest.raises(WorkerRegistryError, match="not an alias"):
        rollback_alias(table, alias="legacy", table_name="t")
    with pytest.raises(WorkerRegistryError, match="no previous release"):
        rollback_alias(table, alias="prod", table_name="t")


def test_registry_rejects_invalid_release_item() -> None:
    table = FakeTable(
        [
            {
                "worker": "bad-v1.0.0",
                "kind": RELEASE_KIND,
                "workerName": "bad",
                "createdAt": "2026-12-24T00:00:00+00:00",
            }
        ]
    )
    with pytest.raises(WorkerRegistryError, match="version"):
        get_worker(table, worker="bad-v1.0.0", table_name="t")
    with pytest.raises(WorkerRegistryError, match="version"):
        list_releases(table, table_name="t")


def test_list_releases_ignores_aliases_and_legacy() -> None:
    table = FakeTable()
    release = make_release()
    put_release(table, release=release, table_name="t")
    put_worker(table, worker="legacy", runtime_arn="arn:legacy", table_name="t")
    promote_alias(table, alias="prod", release_label=release.label, table_name="t")
    assert [item.label for item in list_releases(table, table_name="t")] == [release.label]


def test_registration_rejects_release_reader_returning_none(monkeypatch: pytest.MonkeyPatch) -> None:
    table = FakeTable([{"worker": "web-v1.0.0", "kind": RELEASE_KIND}])
    monkeypatch.setattr(registry_module, "release_from_item", lambda _item: None)
    with pytest.raises(WorkerRegistryError, match="invalid release"):
        get_worker(table, worker="web-v1.0.0", table_name="t")

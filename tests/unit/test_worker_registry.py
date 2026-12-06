from __future__ import annotations

import pytest

import lib.worker_runtime.registry as registry_module
from lib.worker_runtime.registry import (
    DEFAULT_WORKER_REGISTRY_TABLE,
    DynamoWorkerRegistry,
    WorkerRegistryError,
    delete_worker,
    get_worker,
    list_workers,
    put_worker,
    registry_from_env,
    worker_registry_table_name,
)


class FakeTable:
    def __init__(
        self,
        items: list[dict[str, object]] | None = None,
        *,
        pages: list[dict[str, object]] | None = None,
    ) -> None:
        self.items = {str(item["worker"]): item for item in (items or [])}
        self.pages = pages or []
        self.calls: list[tuple[str, dict[str, object]]] = []

    def get_item(self, **kwargs: object) -> dict:
        self.calls.append(("get", kwargs))
        key = kwargs.get("Key")
        worker = key.get("worker") if isinstance(key, dict) else ""
        item = self.items.get(str(worker))
        return {"Item": item} if item is not None else {}

    def put_item(self, **kwargs: object) -> dict:
        self.calls.append(("put", kwargs))
        item = kwargs.get("Item")
        assert isinstance(item, dict)
        self.items[str(item["worker"])] = item
        return {}

    def delete_item(self, **kwargs: object) -> dict:
        self.calls.append(("delete", kwargs))
        key = kwargs.get("Key")
        worker = key.get("worker") if isinstance(key, dict) else ""
        self.items.pop(str(worker), None)
        return {}

    def scan(self, **kwargs: object) -> dict:
        self.calls.append(("scan", kwargs))
        if not self.pages:
            return {"Items": list(self.items.values())}
        start = kwargs.get("ExclusiveStartKey")
        index = int(start.get("page", 0)) if isinstance(start, dict) else 0
        return self.pages[index]


def test_worker_registry_table_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WORKER_REGISTRY_TABLE", raising=False)
    assert worker_registry_table_name() == DEFAULT_WORKER_REGISTRY_TABLE
    monkeypatch.setenv("WORKER_REGISTRY_TABLE", "env-table")
    assert worker_registry_table_name() == "env-table"
    assert worker_registry_table_name("explicit") == "explicit"


def test_registry_resolves_and_caches() -> None:
    table = FakeTable([{"worker": "web", "runtimeArn": "arn:web", "enabled": True}])
    now = [100.0]
    registry = DynamoWorkerRegistry(table, table_name="t", ttl_seconds=10, clock=lambda: now[0])

    assert registry.resolve("web") == "arn:web"
    assert registry.resolve("web") == "arn:web"
    assert len([call for call in table.calls if call[0] == "get"]) == 1

    now[0] = 200.0
    assert registry.resolve("web") == "arn:web"
    assert len([call for call in table.calls if call[0] == "get"]) == 2

    registry.clear_cache()
    assert registry.resolve("web") == "arn:web"
    assert len([call for call in table.calls if call[0] == "get"]) == 3


def test_registry_rejects_unknown_disabled_and_empty() -> None:
    registry = DynamoWorkerRegistry(FakeTable(), table_name="t")
    with pytest.raises(WorkerRegistryError, match="label is required"):
        registry.resolve(" ")
    with pytest.raises(WorkerRegistryError, match="unknown worker"):
        registry.resolve("missing")

    disabled = DynamoWorkerRegistry(
        FakeTable([{"worker": "off", "runtimeArn": "arn:off", "enabled": False}]),
        table_name="t",
    )
    with pytest.raises(WorkerRegistryError, match="disabled"):
        disabled.resolve("off")

    string_disabled = DynamoWorkerRegistry(
        FakeTable([{"worker": "off", "runtimeArn": "arn:off", "enabled": "false"}]),
        table_name="t",
    )
    with pytest.raises(WorkerRegistryError, match="disabled"):
        string_disabled.resolve("off")

    no_arn = DynamoWorkerRegistry(
        FakeTable([{"worker": "empty", "runtimeArn": ""}]),
        table_name="t",
    )
    with pytest.raises(WorkerRegistryError, match="no runtime ARN"):
        no_arn.resolve("empty")


def test_get_put_delete_and_list_workers() -> None:
    table = FakeTable()
    registration = put_worker(
        table,
        worker="web",
        runtime_arn="arn:web",
        image_uri="image",
        version="v1",
        description="Web worker",
        updated_at="2026-01-01T00:00:00+00:00",
        table_name="t",
    )
    assert registration.worker == "web"
    assert get_worker(table, worker="web", table_name="t").runtime_arn == "arn:web"
    assert [item.worker for item in list_workers(table, table_name="t")] == ["web"]
    delete_worker(table, worker="web", table_name="t")
    with pytest.raises(WorkerRegistryError, match="unknown worker"):
        get_worker(table, worker="web", table_name="t")


def test_put_and_delete_require_names() -> None:
    table = FakeTable()
    with pytest.raises(WorkerRegistryError, match="label is required"):
        put_worker(table, worker=" ", runtime_arn="arn", table_name="t")
    with pytest.raises(WorkerRegistryError, match="runtime ARN is required"):
        put_worker(table, worker="web", runtime_arn=" ", table_name="t")
    with pytest.raises(WorkerRegistryError, match="label is required"):
        get_worker(table, worker=" ", table_name="t")
    with pytest.raises(WorkerRegistryError, match="label is required"):
        delete_worker(table, worker=" ", table_name="t")


def test_list_workers_paginates_and_sorts() -> None:
    table = FakeTable(
        pages=[
            {"Items": [{"worker": "b", "runtimeArn": "arn:b"}], "LastEvaluatedKey": {"page": 1}},
            {"Items": [{"worker": "a", "runtimeArn": "arn:a"}, "not-a-dict"]},
        ]
    )
    workers = list_workers(table, table_name="t")
    assert [worker.worker for worker in workers] == ["a", "b"]


def test_list_workers_stops_on_invalid_last_key() -> None:
    table = FakeTable(pages=[{"Items": [], "LastEvaluatedKey": "bad"}])
    assert list_workers(table, table_name="t") == []


def test_registry_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    table = FakeTable([{"worker": "web", "runtimeArn": "arn:web"}])
    monkeypatch.setattr(registry_module.boto3, "client", lambda _name: table)
    registry = registry_from_env()
    assert registry.resolve("web") == "arn:web"

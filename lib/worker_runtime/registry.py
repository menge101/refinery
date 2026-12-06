from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime, UTC
from typing import Callable, Protocol, cast

import boto3

from .config import DEFAULT_WORKER_REGISTRY_TABLE, WORKER_REGISTRY_TABLE_ENV

REGISTRY_TABLE_ENV = WORKER_REGISTRY_TABLE_ENV


class WorkerRegistryError(RuntimeError):
    pass


@dataclass(frozen=True)
class WorkerRegistration:
    worker: str
    runtime_arn: str
    image_uri: str = ""
    version: str = ""
    description: str = ""
    enabled: bool = True
    updated_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "worker": self.worker,
            "runtimeArn": self.runtime_arn,
            "imageUri": self.image_uri,
            "version": self.version,
            "description": self.description,
            "enabled": self.enabled,
            "updatedAt": self.updated_at,
        }


class DynamoTable(Protocol):
    def get_item(self, **kwargs: object) -> dict: ...

    def put_item(self, **kwargs: object) -> dict: ...

    def delete_item(self, **kwargs: object) -> dict: ...

    def scan(self, **kwargs: object) -> dict: ...


class WorkerRegistry(Protocol):
    def resolve(self, worker: str) -> str: ...


def worker_registry_table_name(explicit: str = "") -> str:
    return explicit.strip() or os.environ.get(REGISTRY_TABLE_ENV, "").strip() or DEFAULT_WORKER_REGISTRY_TABLE


def _registration_from_item(item: dict[str, object], *, worker: str = "") -> WorkerRegistration:
    raw_enabled = item.get("enabled", True)
    if isinstance(raw_enabled, bool):
        enabled = raw_enabled
    else:
        enabled = str(raw_enabled).strip().lower() not in {"false", "0", "no"}
    return WorkerRegistration(
        worker=str(item.get("worker") or worker),
        runtime_arn=str(item.get("runtimeArn") or ""),
        image_uri=str(item.get("imageUri") or ""),
        version=str(item.get("version") or ""),
        description=str(item.get("description") or ""),
        enabled=enabled,
        updated_at=str(item.get("updatedAt") or ""),
    )


class DynamoWorkerRegistry:
    def __init__(
        self,
        table: DynamoTable,
        *,
        table_name: str = "",
        ttl_seconds: float = 30.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.table = table
        self.table_name = worker_registry_table_name(table_name)
        self.ttl_seconds = ttl_seconds
        self._clock = clock or time.monotonic
        self._cache: dict[str, tuple[float, WorkerRegistration]] = {}

    def get(self, worker: str) -> WorkerRegistration:
        name = worker.strip()
        if not name:
            raise WorkerRegistryError("worker label is required")
        cached = self._cache.get(name)
        now = self._clock()
        if cached is not None and cached[0] > now:
            return cached[1]
        response = self.table.get_item(TableName=self.table_name, Key={"worker": name})
        item = response.get("Item")
        if not isinstance(item, dict):
            raise WorkerRegistryError(f"unknown worker: {name}")
        registration = _registration_from_item(item, worker=name)
        if not registration.enabled:
            raise WorkerRegistryError(f"worker is disabled: {name}")
        if not registration.runtime_arn:
            raise WorkerRegistryError(f"worker has no runtime ARN: {name}")
        self._cache[name] = (now + self.ttl_seconds, registration)
        return registration

    def resolve(self, worker: str) -> str:
        return self.get(worker).runtime_arn

    def clear_cache(self) -> None:
        self._cache.clear()


def get_worker(
    table: DynamoTable,
    *,
    worker: str,
    table_name: str = "",
) -> WorkerRegistration:
    name = worker.strip()
    if not name:
        raise WorkerRegistryError("worker label is required")
    response = table.get_item(
        TableName=worker_registry_table_name(table_name),
        Key={"worker": name},
    )
    item = response.get("Item")
    if not isinstance(item, dict):
        raise WorkerRegistryError(f"unknown worker: {name}")
    return _registration_from_item(item, worker=name)


def put_worker(
    table: DynamoTable,
    *,
    worker: str,
    runtime_arn: str,
    image_uri: str = "",
    version: str = "",
    description: str = "",
    enabled: bool = True,
    updated_at: str = "",
    table_name: str = "",
) -> WorkerRegistration:
    name = worker.strip()
    arn = runtime_arn.strip()
    if not name:
        raise WorkerRegistryError("worker label is required")
    if not arn:
        raise WorkerRegistryError("runtime ARN is required")
    registration = WorkerRegistration(
        worker=name,
        runtime_arn=arn,
        image_uri=image_uri.strip(),
        version=version.strip(),
        description=description.strip(),
        enabled=enabled,
        updated_at=updated_at.strip() or datetime.now(UTC).isoformat(),
    )
    table.put_item(
        TableName=worker_registry_table_name(table_name),
        Item=registration.to_dict(),
    )
    return registration


def delete_worker(
    table: DynamoTable,
    *,
    worker: str,
    table_name: str = "",
) -> None:
    name = worker.strip()
    if not name:
        raise WorkerRegistryError("worker label is required")
    table.delete_item(
        TableName=worker_registry_table_name(table_name),
        Key={"worker": name},
    )


def list_workers(
    table: DynamoTable,
    *,
    table_name: str = "",
) -> list[WorkerRegistration]:
    selected = worker_registry_table_name(table_name)
    workers: list[WorkerRegistration] = []
    request: dict[str, object] = {"TableName": selected}
    while True:
        response = table.scan(**request)
        items = response.get("Items")
        if isinstance(items, list):
            workers.extend(_registration_from_item(item) for item in items if isinstance(item, dict))
        last_key = response.get("LastEvaluatedKey")
        if not isinstance(last_key, dict) or not last_key:
            break
        request["ExclusiveStartKey"] = last_key
    return sorted(workers, key=lambda item: item.worker)


def registry_from_env() -> DynamoWorkerRegistry:
    return DynamoWorkerRegistry(cast(DynamoTable, boto3.client("dynamodb")))


__all__ = [
    "DEFAULT_WORKER_REGISTRY_TABLE",
    "REGISTRY_TABLE_ENV",
    "DynamoWorkerRegistry",
    "DynamoTable",
    "WorkerRegistration",
    "WorkerRegistry",
    "WorkerRegistryError",
    "delete_worker",
    "get_worker",
    "list_workers",
    "put_worker",
    "registry_from_env",
    "worker_registry_table_name",
]

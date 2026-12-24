from __future__ import annotations

import os
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Callable, Protocol, cast

import boto3

from .config import DEFAULT_WORKER_REGISTRY_TABLE, WORKER_REGISTRY_TABLE_ENV
from .releases import (
    ALIAS_KIND,
    LEGACY_KIND,
    RELEASE_KIND,
    ReleaseValidationError,
    WorkerRelease,
    release_from_item,
    validate_alias_name,
)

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
    kind: str = LEGACY_KIND
    release: WorkerRelease | None = None
    target_label: str = ""
    previous_target_label: str = ""

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "worker": self.worker,
            "runtimeArn": self.runtime_arn,
            "imageUri": self.image_uri,
            "version": self.version,
            "description": self.description,
            "enabled": self.enabled,
            "updatedAt": self.updated_at,
        }
        if self.kind != LEGACY_KIND:
            payload["kind"] = self.kind
        if self.target_label:
            payload["targetLabel"] = self.target_label
        if self.previous_target_label:
            payload["previousTargetLabel"] = self.previous_target_label
        if self.release is not None:
            payload["release"] = self.release.to_manifest()
        return payload

    def to_item(self) -> dict[str, object]:
        if self.release is None:
            return {
                "worker": self.worker,
                "runtimeArn": self.runtime_arn,
                "imageUri": self.image_uri,
                "version": self.version,
                "description": self.description,
                "enabled": self.enabled,
                "updatedAt": self.updated_at,
                "kind": self.kind,
            }
        item = self.release.to_item()
        item.update(
            {
                "worker": self.worker,
                "kind": self.kind,
                "description": self.description,
                "enabled": self.enabled,
                "updatedAt": self.updated_at,
                "immutable": self.kind == RELEASE_KIND,
                "targetLabel": self.target_label,
                "previousTargetLabel": self.previous_target_label,
            }
        )
        return item


class DynamoTable(Protocol):
    def get_item(self, **kwargs: object) -> dict: ...

    def put_item(self, **kwargs: object) -> dict: ...

    def delete_item(self, **kwargs: object) -> dict: ...

    def scan(self, **kwargs: object) -> dict: ...


class WorkerRegistry(Protocol):
    def resolve(self, worker: str) -> str: ...


class WorkerLookup(Protocol):
    def get(self, worker: str) -> WorkerRegistration: ...


def worker_registry_table_name(explicit: str = "") -> str:
    return explicit.strip() or os.environ.get(REGISTRY_TABLE_ENV, "").strip() or DEFAULT_WORKER_REGISTRY_TABLE


def _enabled(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in {"false", "0", "no"}


def _registration_from_item(item: dict[str, object], *, worker: str = "") -> WorkerRegistration:
    kind = str(item.get("kind") or LEGACY_KIND)
    release: WorkerRelease | None = None
    if kind == RELEASE_KIND:
        try:
            release = release_from_item(item)
        except ReleaseValidationError as exc:
            raise WorkerRegistryError(str(exc)) from exc
        if release is None:
            raise WorkerRegistryError(f"invalid release: {worker or item.get('worker')}")
    return WorkerRegistration(
        worker=str(item.get("worker") or worker),
        runtime_arn=str(item.get("runtimeArn") or ""),
        image_uri=str(item.get("imageUri") or ""),
        version=str(item.get("version") or ""),
        description=str(item.get("description") or ""),
        enabled=_enabled(item.get("enabled", True)),
        updated_at=str(item.get("updatedAt") or ""),
        kind=kind,
        release=release,
        target_label=str(item.get("targetLabel") or ""),
        previous_target_label=str(item.get("previousTargetLabel") or ""),
    )


def _get_item(table: DynamoTable, worker: str, table_name: str) -> dict[str, object] | None:
    response = table.get_item(TableName=worker_registry_table_name(table_name), Key={"worker": worker})
    item = response.get("Item")
    return item if isinstance(item, dict) else None


def _resolve_registration(
    table: DynamoTable,
    *,
    worker: str,
    table_name: str = "",
) -> WorkerRegistration | None:
    item = _get_item(table, worker, table_name)
    if item is None:
        return None
    registration = _registration_from_item(item, worker=worker)
    if registration.kind != ALIAS_KIND:
        return registration
    target_label = registration.target_label
    if not target_label:
        raise WorkerRegistryError(f"alias has no target release: {worker}")
    target_item = _get_item(table, target_label, table_name)
    if target_item is None:
        raise WorkerRegistryError(f"unknown release: {target_label}")
    target = _registration_from_item(target_item, worker=target_label)
    if target.kind != RELEASE_KIND or target.release is None:
        raise WorkerRegistryError(f"alias target is not an immutable release: {target_label}")
    return WorkerRegistration(
        worker=worker,
        runtime_arn=target.runtime_arn,
        image_uri=target.image_uri,
        version=target.version,
        description=registration.description,
        enabled=registration.enabled and target.enabled,
        updated_at=registration.updated_at,
        kind=ALIAS_KIND,
        release=target.release,
        target_label=target_label,
        previous_target_label=registration.previous_target_label,
    )


def _scan_items(table: DynamoTable, *, table_name: str = "") -> Iterator[dict[str, object]]:
    request: dict[str, object] = {"TableName": worker_registry_table_name(table_name)}
    while True:
        response = table.scan(**request)
        items = response.get("Items")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    yield item
        last_key = response.get("LastEvaluatedKey")
        if not isinstance(last_key, dict) or not last_key:
            break
        request["ExclusiveStartKey"] = last_key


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
        registration = _resolve_registration(self.table, worker=name, table_name=self.table_name)
        if registration is None:
            raise WorkerRegistryError(f"unknown worker: {name}")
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
    registration = _resolve_registration(table, worker=name, table_name=table_name)
    if registration is None:
        raise WorkerRegistryError(f"unknown worker: {name}")
    return registration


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
    """Create or replace a legacy mutable worker label.

    Release and alias labels are managed by ``put_release`` and
    ``promote_alias`` and cannot be overwritten here.
    """
    name = worker.strip()
    arn = runtime_arn.strip()
    if not name:
        raise WorkerRegistryError("worker label is required")
    if not arn:
        raise WorkerRegistryError("runtime ARN is required")
    existing = _get_item(table, name, table_name)
    if existing is not None and str(existing.get("kind") or LEGACY_KIND) in {RELEASE_KIND, ALIAS_KIND}:
        raise WorkerRegistryError(f"worker label is immutable: {name}")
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
        Item=registration.to_item(),
        ConditionExpression=(
            "attribute_not_exists(worker) OR attribute_not_exists(kind) OR (kind <> :release AND kind <> :alias)"
        ),
        ExpressionAttributeValues={":release": RELEASE_KIND, ":alias": ALIAS_KIND},
    )
    return registration


def delete_worker(
    table: DynamoTable,
    *,
    worker: str,
    table_name: str = "",
) -> None:
    """Delete a legacy mutable worker label.

    Immutable releases and aliases are retained so existing runs remain
    reproducible and rollback targets stay available.
    """
    name = worker.strip()
    if not name:
        raise WorkerRegistryError("worker label is required")
    existing = _get_item(table, name, table_name)
    if existing is not None and str(existing.get("kind") or LEGACY_KIND) in {RELEASE_KIND, ALIAS_KIND}:
        raise WorkerRegistryError(f"worker label is retained: {name}")
    table.delete_item(
        TableName=worker_registry_table_name(table_name),
        Key={"worker": name},
        ConditionExpression=(
            "attribute_not_exists(worker) OR attribute_not_exists(kind) OR (kind <> :release AND kind <> :alias)"
        ),
        ExpressionAttributeValues={":release": RELEASE_KIND, ":alias": ALIAS_KIND},
    )


def put_release(
    table: DynamoTable,
    *,
    release: WorkerRelease,
    table_name: str = "",
) -> WorkerRelease:
    """Create an immutable release label, failing if it already exists."""
    try:
        label = release.label
        validated = release_from_item(release.to_item())
    except ReleaseValidationError as exc:
        raise WorkerRegistryError(str(exc)) from exc
    if validated is None:
        raise WorkerRegistryError(f"invalid release: {label}")
    if _get_item(table, label, table_name) is not None:
        raise WorkerRegistryError(f"release already exists: {label}")
    table.put_item(
        TableName=worker_registry_table_name(table_name),
        Item=validated.to_item(),
        ConditionExpression="attribute_not_exists(worker)",
    )
    return validated


def get_release(
    table: DynamoTable,
    *,
    label: str,
    table_name: str = "",
) -> WorkerRelease:
    registration = get_worker(table, worker=label, table_name=table_name)
    if registration.kind != RELEASE_KIND or registration.release is None:
        raise WorkerRegistryError(f"not an immutable release: {label}")
    return registration.release


def promote_alias(
    table: DynamoTable,
    *,
    alias: str,
    release_label: str,
    table_name: str = "",
) -> WorkerRegistration:
    """Point a mutable alias at an immutable release, retaining one prior target."""
    alias_name = validate_alias_name(alias)
    target_item = _get_item(table, release_label, table_name)
    if target_item is None:
        raise WorkerRegistryError(f"unknown release: {release_label}")
    target = _registration_from_item(target_item, worker=release_label)
    if target.kind != RELEASE_KIND or target.release is None:
        raise WorkerRegistryError(f"not an immutable release: {release_label}")
    if not target.enabled:
        raise WorkerRegistryError(f"worker is disabled: {release_label}")

    existing_item = _get_item(table, alias_name, table_name)
    previous = ""
    condition = "attribute_not_exists(worker)"
    values: dict[str, object] | None = None
    if existing_item is not None:
        existing = _registration_from_item(existing_item, worker=alias_name)
        if existing.kind != ALIAS_KIND:
            raise WorkerRegistryError(f"alias label is already in use: {alias_name}")
        previous = existing.previous_target_label if existing.target_label == release_label else existing.target_label
        condition = "kind = :alias AND targetLabel = :current"
        values = {":alias": ALIAS_KIND, ":current": existing.target_label}

    registration = WorkerRegistration(
        worker=alias_name,
        runtime_arn=target.runtime_arn,
        image_uri=target.image_uri,
        version=target.version,
        enabled=True,
        updated_at=datetime.now(UTC).isoformat(),
        kind=ALIAS_KIND,
        release=target.release,
        target_label=release_label,
        previous_target_label=previous,
    )
    request: dict[str, object] = {
        "TableName": worker_registry_table_name(table_name),
        "Item": registration.to_item(),
        "ConditionExpression": condition,
    }
    if values is not None:
        request["ExpressionAttributeValues"] = values
    table.put_item(**request)
    return registration


def rollback_alias(
    table: DynamoTable,
    *,
    alias: str,
    table_name: str = "",
) -> WorkerRegistration:
    """Swap an alias back to its previous immutable release."""
    alias_name = validate_alias_name(alias)
    item = _get_item(table, alias_name, table_name)
    if item is None:
        raise WorkerRegistryError(f"unknown worker: {alias_name}")
    existing = _registration_from_item(item, worker=alias_name)
    if existing.kind != ALIAS_KIND:
        raise WorkerRegistryError(f"not an alias: {alias_name}")
    if not existing.previous_target_label:
        raise WorkerRegistryError(f"alias has no previous release: {alias_name}")
    return promote_alias(
        table,
        alias=alias_name,
        release_label=existing.previous_target_label,
        table_name=table_name,
    )


def list_workers(
    table: DynamoTable,
    *,
    table_name: str = "",
) -> list[WorkerRegistration]:
    workers = [_registration_from_item(item) for item in _scan_items(table, table_name=table_name)]
    return sorted(workers, key=lambda item: item.worker)


def list_releases(
    table: DynamoTable,
    *,
    table_name: str = "",
) -> list[WorkerRelease]:
    releases: list[WorkerRelease] = []
    for item in _scan_items(table, table_name=table_name):
        if str(item.get("kind") or LEGACY_KIND) != RELEASE_KIND:
            continue
        try:
            release = release_from_item(item)
        except ReleaseValidationError as exc:
            raise WorkerRegistryError(str(exc)) from exc
        if release is not None:
            releases.append(release)
    return sorted(releases, key=lambda item: (item.worker, item.version))


def registry_from_env() -> DynamoWorkerRegistry:
    return DynamoWorkerRegistry(cast(DynamoTable, boto3.client("dynamodb")))


__all__ = [
    "DEFAULT_WORKER_REGISTRY_TABLE",
    "REGISTRY_TABLE_ENV",
    "DynamoWorkerRegistry",
    "DynamoTable",
    "WorkerLookup",
    "WorkerRegistration",
    "WorkerRegistry",
    "WorkerRegistryError",
    "delete_worker",
    "get_release",
    "get_worker",
    "list_releases",
    "list_workers",
    "promote_alias",
    "put_release",
    "put_worker",
    "registry_from_env",
    "rollback_alias",
    "worker_registry_table_name",
]

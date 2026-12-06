from __future__ import annotations

import json
from typing import cast

import boto3
import invoke
from invoke import Collection, Task

from lib.worker_runtime.registry import (
    DynamoTable,
    delete_worker,
    get_worker,
    list_workers,
    put_worker,
)


def _table() -> DynamoTable:
    return boto3.client("dynamodb")


@invoke.task(name="register")
def register(
    _c: object,
    label: str,
    runtime_arn: str,
    image_uri: str = "",
    version: str = "",
    description: str = "",
    enabled: bool = True,
    table: str = "",
) -> bool:
    """Create or replace a worker label -> runtime ARN mapping."""
    try:
        registration = put_worker(
            _table(),
            worker=label,
            runtime_arn=runtime_arn,
            image_uri=image_uri,
            version=version,
            description=description,
            enabled=enabled,
            table_name=table,
        )
    except Exception as exc:
        print(f"Worker registration failed: {exc}")
        return False
    print(json.dumps(registration.to_dict(), indent=2, sort_keys=True))
    return True


@invoke.task(name="show")
def show(_c: object, label: str, table: str = "") -> bool:
    """Show one worker registration."""
    try:
        registration = get_worker(_table(), worker=label, table_name=table)
    except Exception as exc:
        print(f"Worker lookup failed: {exc}")
        return False
    print(json.dumps(registration.to_dict(), indent=2, sort_keys=True))
    return True


@invoke.task(name="list")
def list_workers_task(_c: object, table: str = "") -> bool:
    """List worker registrations."""
    try:
        workers = list_workers(_table(), table_name=table)
    except Exception as exc:
        print(f"Worker list failed: {exc}")
        return False
    print(json.dumps([worker.to_dict() for worker in workers], indent=2, sort_keys=True))
    return True


@invoke.task(name="delete")
def delete(_c: object, label: str, table: str = "") -> bool:
    """Delete a worker registration."""
    try:
        delete_worker(_table(), worker=label, table_name=table)
    except Exception as exc:
        print(f"Worker delete failed: {exc}")
        return False
    print(json.dumps({"deleted": label}, indent=2, sort_keys=True))
    return True


worker_tasks = Collection("worker")
worker_tasks.add_task(cast(Task, register))
worker_tasks.add_task(cast(Task, show))
worker_tasks.add_task(cast(Task, list_workers_task))
worker_tasks.add_task(cast(Task, delete))

__all__ = ["worker_tasks"]

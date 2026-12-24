from __future__ import annotations

import json
from typing import cast

import boto3
import invoke
from invoke import Collection, Task

from lib.worker_runtime.registry import (
    DynamoTable,
    get_worker,
    list_releases,
    promote_alias,
    put_release,
    rollback_alias,
)
from lib.worker_runtime.releases import (
    RELEASE_CONTRACT_VERSION,
    create_release,
    release_manifest_json,
    skill_sha256 as compute_skill_sha256,
    write_release_manifest,
)


def _table() -> DynamoTable:
    return cast(DynamoTable, boto3.client("dynamodb"))


def _skill_digest(skill: str, provided: str) -> str:
    if skill.strip():
        computed = compute_skill_sha256(skill)
        if provided.strip() and provided.strip() != computed:
            raise ValueError("skill SHA-256 does not match the skill directory")
        return computed
    if not provided.strip():
        raise ValueError("skill or skill_sha256 is required")
    return provided.strip()


@invoke.task(name="register")
def register(
    _c: object,
    worker: str,
    version: str,
    runtime_arn: str,
    image_uri: str,
    git_sha: str,
    model_id: str,
    skill: str = "",
    skill_sha256: str = "",
    image_digest: str = "",
    contract_version: str = RELEASE_CONTRACT_VERSION,
    created_at: str = "",
    manifest: str = "",
    table: str = "",
) -> bool:
    """Register an immutable worker release label."""
    try:
        digest = _skill_digest(skill, skill_sha256)
        release = create_release(
            worker=worker,
            version=version,
            runtime_arn=runtime_arn,
            image_uri=image_uri,
            git_sha=git_sha,
            skill_sha256=digest,
            model_id=model_id,
            contract_version=contract_version,
            image_digest=image_digest,
            created_at=created_at,
        )
        if manifest.strip():
            write_release_manifest(manifest, release)
        put_release(_table(), release=release, table_name=table)
    except Exception as exc:
        print(f"Worker release failed: {exc}")
        return False
    print(release_manifest_json(release), end="")
    return True


@invoke.task(name="promote")
def promote(_c: object, alias: str, release: str, table: str = "") -> bool:
    """Point a mutable alias at an immutable release."""
    try:
        registration = promote_alias(
            _table(),
            alias=alias,
            release_label=release,
            table_name=table,
        )
    except Exception as exc:
        print(f"Worker promotion failed: {exc}")
        return False
    print(json.dumps(registration.to_dict(), indent=2, sort_keys=True))
    return True


@invoke.task(name="rollback")
def rollback(_c: object, alias: str, table: str = "") -> bool:
    """Swap an alias back to its previous immutable release."""
    try:
        registration = rollback_alias(_table(), alias=alias, table_name=table)
    except Exception as exc:
        print(f"Worker rollback failed: {exc}")
        return False
    print(json.dumps(registration.to_dict(), indent=2, sort_keys=True))
    return True


@invoke.task(name="list")
def list_releases_task(_c: object, table: str = "") -> bool:
    """List immutable worker releases."""
    try:
        releases = list_releases(_table(), table_name=table)
    except Exception as exc:
        print(f"Worker release list failed: {exc}")
        return False
    print(json.dumps([release.to_manifest() for release in releases], indent=2, sort_keys=True))
    return True


@invoke.task(name="show")
def show(_c: object, label: str, table: str = "") -> bool:
    """Show a release, alias, or legacy worker registration."""
    try:
        registration = get_worker(_table(), worker=label, table_name=table)
    except Exception as exc:
        print(f"Worker release lookup failed: {exc}")
        return False
    print(json.dumps(registration.to_dict(), indent=2, sort_keys=True))
    return True


release_tasks = Collection("release")
release_tasks.add_task(cast(Task, register))
release_tasks.add_task(cast(Task, promote))
release_tasks.add_task(cast(Task, rollback))
release_tasks.add_task(cast(Task, list_releases_task))
release_tasks.add_task(cast(Task, show))


__all__ = ["release_tasks"]

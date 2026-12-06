from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from lib.refine.models import DEFAULT_MODEL_ID

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
LIB_DIR = REPO_ROOT / "lib"
INFRASTRUCTURE_DIR = REPO_ROOT / "infrastructure"
DEFAULT_WORKER_REGISTRY_TABLE = "refinery-worker-registry"
WORKER_REGISTRY_TABLE_ENV = "WORKER_REGISTRY_TABLE"


@dataclass(frozen=True)
class WorkerRuntimeConfig:
    image_repository: str
    image_tag: str
    runtime_name: str
    image_directory: Path
    environment: Mapping[str, str] = field(default_factory=dict)
    secret_names: tuple[str, ...] = ()
    model_families: tuple[str, ...] = ()
    log_group_name: str = "/aws/worker/agent"
    log_level: str = "INFO"
    platform: str = "linux/arm64"
    lib_packages: tuple[str, ...] = ()
    deps: tuple[str, ...] = ()


DEFAULT_WORKER_RUNTIME = WorkerRuntimeConfig(
    image_repository="skilled-worker-agent",
    image_tag="20261204100400",
    runtime_name="skilledWorker",
    image_directory=INFRASTRUCTURE_DIR / "worker_runtime",
)


__all__ = [
    "DEFAULT_WORKER_REGISTRY_TABLE",
    "WORKER_REGISTRY_TABLE_ENV",
    "DEFAULT_MODEL_ID",
    "DEFAULT_WORKER_RUNTIME",
    "INFRASTRUCTURE_DIR",
    "LIB_DIR",
    "REPO_ROOT",
    "WorkerRuntimeConfig",
]

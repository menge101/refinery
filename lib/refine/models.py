from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping

DEFAULT_MODEL_ID = "amazon.nova-pro-v1:0"


@dataclass(frozen=True)
class Skill:
    source: Path
    prompt_file: Path
    skill_file: Path
    skill_id: str
    instruction: str
    worker: str


@dataclass(frozen=True)
class TaskRequest:
    skill: Skill
    workspace: Path
    work_dir: Path
    model_id: str
    job_id: str = ""
    input: object = None
    run_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class TaskResult:
    status: str
    detail: str = ""
    artifacts: tuple[str, ...] = field(default_factory=tuple)
    output: object = None
    emit: tuple[EmittedJob, ...] = ()


@dataclass(frozen=True)
class EmittedJob:
    worker: str
    input: object = None
    job_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)


Worker = Callable[[TaskRequest], TaskResult]

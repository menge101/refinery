from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Callable

from .models import DEFAULT_MODEL_ID, TaskRequest, TaskResult, Worker
from .skill import load_skill, load_worker
from .text import DEFAULT_MAX_FILE_BYTES

TRACE_NAME = "TRACE.txt"
EMIT_NAME = "EMIT.json"


def _trace_text(
    *,
    skill_id: str,
    worker: str,
    workspace: Path,
    status: str,
    detail: str,
    artifacts: tuple[str, ...],
) -> str:
    lines = [
        f"skill: {skill_id}",
        f"worker: {worker}",
        f"workspace: {workspace}",
        f"status: {status}",
        f"detail: {detail}",
    ]
    if artifacts:
        lines.append("artifacts:")
        lines.extend(f"  - {artifact}" for artifact in artifacts)
    return "\n".join(lines) + "\n"


def refine_local(
    *,
    skill: str | Path,
    workspace: str | Path,
    work_dir: str | Path = "",
    model_id: str = DEFAULT_MODEL_ID,
    input: object = None,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES,
    worker_loader: Callable[[str], Worker] = load_worker,
) -> dict[str, object]:
    loaded = load_skill(Path(skill), max_bytes=max_bytes)
    target = Path(workspace).expanduser()
    if not target.is_dir():
        raise RuntimeError(f"workspace is not a directory: {target}")
    target = target.resolve()
    work = Path(work_dir).expanduser() if work_dir else Path("output") / "refine" / loaded.skill_id
    work.mkdir(parents=True, exist_ok=True)
    trace_file = work / TRACE_NAME
    request = TaskRequest(
        skill=loaded,
        workspace=target,
        work_dir=work,
        model_id=model_id,
        job_id=loaded.skill_id,
        input=input,
        run_id="local",
        metadata={},
    )
    try:
        worker = worker_loader(loaded.worker)
        result = worker(request)
        if not isinstance(result, TaskResult):
            raise RuntimeError("worker must return TaskResult")
        emitted = [asdict(item) for item in result.emit]
        json.dumps(emitted)
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        trace_file.write_text(
            _trace_text(
                skill_id=loaded.skill_id,
                worker=loaded.worker,
                workspace=target,
                status="failed",
                detail=detail,
                artifacts=(),
            ),
            encoding="utf-8",
        )
        return {
            "skill": loaded.skill_id,
            "status": "failed",
            "detail": detail,
            "trace": str(trace_file),
            "artifacts": [],
            "output": None,
            "emit": [],
        }
    trace_file.write_text(
        _trace_text(
            skill_id=loaded.skill_id,
            worker=loaded.worker,
            workspace=target,
            status=result.status,
            detail=result.detail,
            artifacts=result.artifacts,
        ),
        encoding="utf-8",
    )
    if emitted:
        (work / EMIT_NAME).write_text(json.dumps(emitted, indent=2) + "\n", encoding="utf-8")
    return {
        "skill": loaded.skill_id,
        "status": result.status,
        "detail": result.detail,
        "trace": str(trace_file),
        "artifacts": list(result.artifacts),
        "output": result.output,
        "emit": emitted,
    }


__all__ = ["EMIT_NAME", "TRACE_NAME", "refine_local"]

from __future__ import annotations

from pathlib import Path
from typing import cast

from lib.refine.models import TaskRequest, TaskResult
from lib.refine.runner import refine_local
from lib.refine.skill import load_skill

TARGET_WORK_DIR = "target"


def _failed(detail: str) -> TaskResult:
    return TaskResult(status="failed", detail=detail)


def _input_object(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    return cast(dict[str, object], value)


def _target_skill_path(payload: dict[str, object]) -> str:
    raw = payload.get("skill")
    return raw.strip() if isinstance(raw, str) else ""


def _artifacts(result: dict[str, object]) -> tuple[str, ...]:
    artifacts: list[str] = []
    trace = result.get("trace")
    if trace:
        artifacts.append(str(trace))
    target_artifacts = result.get("artifacts")
    if isinstance(target_artifacts, list):
        artifacts.extend(str(item) for item in target_artifacts)
    return tuple(artifacts)


def run(request: TaskRequest) -> TaskResult:
    """Run one target skill/workspace refinement case."""
    payload = _input_object(request.input)
    if payload is None:
        return _failed("input must be an object with a target 'skill'")
    raw_skill = _target_skill_path(payload)
    if not raw_skill:
        return _failed("input.skill is required")

    try:
        target_path = Path(raw_skill).expanduser()
        if target_path.resolve() == request.skill.source.resolve():
            return _failed("target skill must differ from refine_worker")
        target_skill = load_skill(target_path)
        if target_skill.skill_id == request.skill.skill_id:
            return _failed("target skill must differ from refine_worker")
        result = refine_local(
            skill=target_path,
            workspace=request.workspace,
            work_dir=request.work_dir / TARGET_WORK_DIR,
            model_id=request.model_id,
            input=payload.get("input"),
        )
    except Exception as exc:
        return _failed(f"{type(exc).__name__}: {exc}")

    status = str(result.get("status") or "failed")
    detail = str(result.get("detail") or "")
    return TaskResult(
        status=status,
        detail=f"{target_skill.skill_id}: {detail}" if detail else target_skill.skill_id,
        artifacts=_artifacts(result),
        output={
            "skill": target_skill.skill_id,
            "worker": target_skill.worker,
            "result": result,
        },
    )


__all__ = ["TARGET_WORK_DIR", "run"]

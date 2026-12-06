from __future__ import annotations

from lib.refine.models import EmittedJob, TaskRequest, TaskResult

NOT_CALLABLE = 42


def ok(request: TaskRequest) -> TaskResult:
    return TaskResult(
        status="ok",
        detail=f"ran {request.skill.skill_id}",
        artifacts=(str(request.workspace),),
    )


def emitting(request: TaskRequest) -> TaskResult:
    return TaskResult(
        status="ok",
        detail="emitted",
        output={"next": request.input},
        emit=(EmittedJob(worker="next-worker", input=request.input, job_id="next-job"),),
    )


def fail(_request: TaskRequest) -> TaskResult:
    raise RuntimeError("boom")


def wrong(_request: TaskRequest) -> object:
    return "not a TaskResult"

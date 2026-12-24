from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.refine.models import Skill, TaskRequest, TaskResult
from lib.workers.refine_worker import run


def quiet(_request: TaskRequest) -> TaskResult:
    return TaskResult(status="ok")


def _write_skill(
    path: Path,
    *,
    skill_id: str = "demo",
    worker: str = "tests.unit.refine_test_workers:ok",
) -> Path:
    path.mkdir()
    (path / "prompt.md").write_text(
        f"---\nskill: {skill_id}\n---\nDo the thing.\n",
        encoding="utf-8",
    )
    (path / "SKILL.md").write_text(
        f"---\nskill: {skill_id}\nworker: {worker}\n---\nWorker notes.\n",
        encoding="utf-8",
    )
    return path


def _request(
    tmp_path: Path,
    value: object,
    *,
    source: Path | None = None,
) -> TaskRequest:
    outer = source or (tmp_path / "refine_worker")
    outer.mkdir(exist_ok=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    work_dir = tmp_path / "work"
    work_dir.mkdir(exist_ok=True)
    skill = Skill(
        source=outer,
        prompt_file=outer / "prompt.md",
        skill_file=outer / "SKILL.md",
        skill_id="refinery.refine-worker",
        instruction="",
        worker="lib.workers.refine_worker:run",
    )
    return TaskRequest(
        skill=skill,
        workspace=workspace,
        work_dir=work_dir,
        model_id="model",
        job_id="case-1",
        input=value,
        run_id="run-1",
    )


def test_run_executes_target_skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_skill(tmp_path / "target_skill")
    monkeypatch.chdir(tmp_path)

    result = run(_request(tmp_path, {"skill": "target_skill", "input": {"url": "https://example.test"}}))

    assert result.status == "ok"
    assert result.detail == "demo: ran demo"
    assert result.emit == ()
    assert result.artifacts[0].endswith("target/TRACE.txt")
    assert Path(result.artifacts[0]).is_file()
    output = result.output
    assert isinstance(output, dict)
    assert output["skill"] == "demo"
    assert output["worker"] == "tests.unit.refine_test_workers:ok"
    target_result = output["result"]
    assert isinstance(target_result, dict)
    assert target_result["status"] == "ok"
    assert target_result["skill"] == "demo"


def test_run_returns_target_emissions_without_reemitting(tmp_path: Path) -> None:
    target = _write_skill(
        tmp_path / "target_skill",
        worker="tests.unit.refine_test_workers:emitting",
    )

    result = run(_request(tmp_path, {"skill": str(target), "input": {"url": "https://example.test"}}))

    assert result.status == "ok"
    assert result.emit == ()
    output = result.output
    assert isinstance(output, dict)
    target_result = output["result"]
    assert isinstance(target_result, dict)
    assert target_result["emit"] == [
        {
            "worker": "next-worker",
            "input": {"url": "https://example.test"},
            "job_id": "next-job",
            "metadata": {},
        }
    ]
    emitted = json.loads((tmp_path / "work" / "target" / "EMIT.json").read_text(encoding="utf-8"))
    assert emitted[0]["worker"] == "next-worker"


def test_run_preserves_target_failure(tmp_path: Path) -> None:
    target = _write_skill(tmp_path / "target_skill", worker="tests.unit.refine_test_workers:fail")

    result = run(_request(tmp_path, {"skill": str(target)}))

    assert result.status == "failed"
    assert "RuntimeError: boom" in result.detail
    assert result.artifacts[0].endswith("target/TRACE.txt")


def test_run_uses_skill_id_when_target_detail_is_empty(tmp_path: Path) -> None:
    target = _write_skill(
        tmp_path / "target_skill",
        worker="tests.unit.test_refine_worker:quiet",
    )

    result = run(_request(tmp_path, {"skill": str(target)}))

    assert result.status == "ok"
    assert result.detail == "demo"


@pytest.mark.parametrize("value", [None, "skill", []])
def test_run_requires_an_input_object(tmp_path: Path, value: object) -> None:
    result = run(_request(tmp_path, value))

    assert result.status == "failed"
    assert result.detail == "input must be an object with a target 'skill'"


@pytest.mark.parametrize("skill", [None, "", "   ", 42])
def test_run_requires_a_target_skill(tmp_path: Path, skill: object) -> None:
    result = run(_request(tmp_path, {"skill": skill}))

    assert result.status == "failed"
    assert result.detail == "input.skill is required"


def test_run_rejects_the_current_skill_as_target(tmp_path: Path) -> None:
    target = _write_skill(tmp_path / "target_skill", skill_id="refinery.refine-worker")
    request = _request(tmp_path, {"skill": str(target)}, source=target)

    result = run(request)

    assert result.status == "failed"
    assert result.detail == "target skill must differ from refine_worker"


def test_run_rejects_a_different_path_with_the_same_skill_id(tmp_path: Path) -> None:
    target = _write_skill(tmp_path / "target_skill", skill_id="refinery.refine-worker")

    result = run(_request(tmp_path, {"skill": str(target)}))

    assert result.status == "failed"
    assert result.detail == "target skill must differ from refine_worker"


def test_run_reports_target_setup_failure(tmp_path: Path) -> None:
    result = run(_request(tmp_path, {"skill": str(tmp_path / "missing")}))

    assert result.status == "failed"
    assert "RuntimeError: skill must be a directory" in result.detail


def test_run_requires_a_target_workspace(tmp_path: Path) -> None:
    target = _write_skill(tmp_path / "target_skill")
    request = _request(tmp_path, {"skill": str(target)})
    request = TaskRequest(
        skill=request.skill,
        workspace=tmp_path / "missing-workspace",
        work_dir=request.work_dir,
        model_id=request.model_id,
        job_id=request.job_id,
        input=request.input,
        run_id=request.run_id,
    )

    result = run(request)

    assert result.status == "failed"
    assert "RuntimeError: workspace is not a directory" in result.detail

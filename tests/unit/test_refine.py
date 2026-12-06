from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.refine.runner import EMIT_NAME, TRACE_NAME, refine_local
from lib.refine.skill import load_skill, load_worker
from lib.refine.models import Worker
from lib.refine.text import load_text_file, parse_frontmatter


def test_load_text_file_errors(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="missing"):
        load_text_file(tmp_path / "missing", label="prompt")
    big = tmp_path / "big.txt"
    big.write_text("abcdef", encoding="utf-8")
    with pytest.raises(RuntimeError, match="larger than"):
        load_text_file(big, label="prompt", max_bytes=3)
    binary = tmp_path / "binary.txt"
    binary.write_bytes(b"a\x00b")
    with pytest.raises(RuntimeError, match="binary"):
        load_text_file(binary, label="prompt")


def test_parse_frontmatter_variants() -> None:
    assert parse_frontmatter("plain\n") == ({}, "plain\n")
    assert parse_frontmatter("---\nno closing") == ({}, "---\nno closing")
    fields, body = parse_frontmatter("---\n# comment\n\nkey: value\ninvalid\nquoted: 'x'\n---\nbody\n")
    assert fields == {"key": "value", "quoted": "x"}
    assert body == "body\n"


def _skill(
    tmp_path: Path,
    *,
    worker: str = "tests.unit.refine_test_workers:ok",
    prompt_worker: str = "",
    skill_worker: str | None = None,
    skill_id: str = "demo",
) -> Path:
    skill_dir = tmp_path / "skill"
    skill_dir.mkdir()
    prompt_lines = ["---"]
    if skill_id:
        prompt_lines.append(f"skill: {skill_id}")
    if prompt_worker:
        prompt_lines.append(f"worker: {prompt_worker}")
    prompt_lines.extend(["---", "Do the thing.", ""])
    (skill_dir / "prompt.md").write_text("\n".join(prompt_lines), encoding="utf-8")
    skill_lines = ["---"]
    if skill_id:
        skill_lines.append(f"skill: {skill_id}")
    selected_worker = worker if skill_worker is None else skill_worker
    if selected_worker:
        skill_lines.append(f"worker: {selected_worker}")
    skill_lines.extend(["---", "Worker notes.", ""])
    (skill_dir / "SKILL.md").write_text("\n".join(skill_lines), encoding="utf-8")
    return skill_dir


def test_load_skill_reads_prompt_and_worker(tmp_path: Path) -> None:
    skill = load_skill(_skill(tmp_path))
    assert skill.skill_id == "demo"
    assert skill.worker == "tests.unit.refine_test_workers:ok"
    assert skill.instruction == "Do the thing.\n"
    assert skill.prompt_file.name == "prompt.md"
    assert skill.skill_file.name == "SKILL.md"


def test_load_skill_falls_back_to_prompt_worker_and_directory_id(tmp_path: Path) -> None:
    skill_dir = _skill(
        tmp_path,
        worker="",
        prompt_worker="tests.unit.refine_test_workers:ok",
        skill_worker="",
        skill_id="",
    )
    skill = load_skill(skill_dir)
    assert skill.skill_id == "skill"
    assert skill.worker == "tests.unit.refine_test_workers:ok"


def test_load_skill_requires_directory_prompt_skill_and_worker(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="must be a directory"):
        load_skill(tmp_path / "missing")

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(RuntimeError, match="prompt is missing"):
        load_skill(empty)

    prompt_only = tmp_path / "prompt-only"
    prompt_only.mkdir()
    (prompt_only / "prompt.md").write_text("Do it\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="skill is missing"):
        load_skill(prompt_only)

    with pytest.raises(RuntimeError, match="must set worker"):
        load_skill(_skill(tmp_path, worker="", skill_worker=""))


def test_load_worker_resolves_callable() -> None:
    worker = load_worker("tests.unit.refine_test_workers:ok")
    assert callable(worker)


def test_load_worker_rejects_bad_specs() -> None:
    with pytest.raises(RuntimeError, match="module:callable"):
        load_worker("nope")
    with pytest.raises(RuntimeError, match="module:callable"):
        load_worker(":run")
    with pytest.raises(RuntimeError, match="module:callable"):
        load_worker("module:")
    with pytest.raises(RuntimeError, match="could not be imported"):
        load_worker("no_such_module_xyz:run")
    with pytest.raises(RuntimeError, match="not callable"):
        load_worker("tests.unit.refine_test_workers:missing")
    with pytest.raises(RuntimeError, match="not callable"):
        load_worker("tests.unit.refine_test_workers:NOT_CALLABLE")


def test_refine_local_runs_worker_and_writes_trace(tmp_path: Path) -> None:
    skill_dir = _skill(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    work_dir = tmp_path / "work"

    result = refine_local(skill=skill_dir, workspace=workspace, work_dir=work_dir)

    assert result["status"] == "ok"
    assert result["skill"] == "demo"
    assert result["detail"] == "ran demo"
    assert result["artifacts"] == [str(workspace.resolve())]
    assert result["output"] is None
    trace = work_dir / TRACE_NAME
    assert result["trace"] == str(trace)
    body = trace.read_text(encoding="utf-8")
    assert "skill: demo" in body
    assert "worker: tests.unit.refine_test_workers:ok" in body
    assert f"workspace: {workspace.resolve()}" in body
    assert "status: ok" in body
    assert "artifacts:" in body


def test_refine_local_writes_emitted_jobs(tmp_path: Path) -> None:
    skill_dir = _skill(tmp_path, worker="tests.unit.refine_test_workers:emitting")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    work_dir = tmp_path / "work"

    result = refine_local(
        skill=skill_dir,
        workspace=workspace,
        work_dir=work_dir,
        input={"url": "https://example.test"},
    )

    assert result["status"] == "ok"
    assert result["emit"] == [
        {"worker": "next-worker", "input": {"url": "https://example.test"}, "job_id": "next-job", "metadata": {}}
    ]
    emitted = json.loads((work_dir / EMIT_NAME).read_text(encoding="utf-8"))
    assert emitted[0]["worker"] == "next-worker"


def test_refine_local_defaults_work_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skill_dir = _skill(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(tmp_path)

    result = refine_local(skill=skill_dir, workspace=workspace)

    assert result["trace"] == str(Path("output") / "refine" / "demo" / TRACE_NAME)
    assert (tmp_path / "output" / "refine" / "demo" / TRACE_NAME).is_file()


def test_refine_local_requires_workspace(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="workspace is not a directory"):
        refine_local(skill=_skill(tmp_path), workspace=tmp_path / "missing")


def test_refine_local_records_worker_failure(tmp_path: Path) -> None:
    skill_dir = _skill(tmp_path, worker="tests.unit.refine_test_workers:fail")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    work_dir = tmp_path / "work"

    result = refine_local(skill=skill_dir, workspace=workspace, work_dir=work_dir)

    assert result["status"] == "failed"
    assert "RuntimeError: boom" in str(result["detail"])
    assert "status: failed" in (work_dir / TRACE_NAME).read_text(encoding="utf-8")


def test_refine_local_rejects_non_task_result(tmp_path: Path) -> None:
    skill_dir = _skill(tmp_path, worker="tests.unit.refine_test_workers:wrong")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    work_dir = tmp_path / "work"

    result = refine_local(skill=skill_dir, workspace=workspace, work_dir=work_dir)

    assert result["status"] == "failed"
    assert "worker must return TaskResult" in str(result["detail"])


def test_refine_local_records_worker_loader_failure(tmp_path: Path) -> None:
    skill_dir = _skill(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    work_dir = tmp_path / "work"

    def broken_loader(_spec: str) -> Worker:
        raise RuntimeError("no worker")

    result = refine_local(
        skill=skill_dir,
        workspace=workspace,
        work_dir=work_dir,
        worker_loader=broken_loader,
    )

    assert result["status"] == "failed"
    assert "RuntimeError: no worker" in str(result["detail"])

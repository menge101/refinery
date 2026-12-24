from __future__ import annotations

import importlib
import json
from pathlib import Path

import invoke

from lib.worker_runtime.registry import get_worker, put_release
from lib.worker_runtime.releases import create_release
from tests.unit.test_worker_registry import FakeTable
from tests.unit.test_worker_releases import (
    GIT_SHA,
    IMAGE_URI,
    MODEL_ID,
    RUNTIME_ARN,
    SKILL_SHA,
    make_release,
)

release_module = importlib.import_module("tasks.refine.release")


def _skill(tmp_path: Path) -> Path:
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "prompt.md").write_text("prompt", encoding="utf-8")
    (skill / "SKILL.md").write_text("---\nskill: demo\nworker: lib.workers.demo:run\n---\n", encoding="utf-8")
    return skill


def _register(tmp_path: Path, *, table: FakeTable, monkeypatch, **overrides: object) -> bool:
    monkeypatch.setattr(release_module, "_table", lambda: table)
    values: dict[str, object] = {
        "worker": "web",
        "version": "1.0.0",
        "runtime_arn": RUNTIME_ARN,
        "image_uri": IMAGE_URI,
        "git_sha": GIT_SHA,
        "model_id": MODEL_ID,
        "skill_sha256": SKILL_SHA,
        "table": "t",
    }
    values.update(overrides)
    return release_module.register(invoke.Context(), **values)  # type: ignore[arg-type]


def test_release_tasks_are_registered() -> None:
    from tasks import ns

    assert "release" in ns.collections["refine"].collections
    assert set(ns.collections["refine"].collections["release"].tasks) == {
        "register",
        "promote",
        "rollback",
        "list",
        "show",
    }


def test_register_computes_skill_hash_and_writes_manifest(tmp_path: Path, monkeypatch, capsys) -> None:
    table = FakeTable()
    monkeypatch.setattr(release_module, "_table", lambda: table)
    skill = _skill(tmp_path)
    manifest = tmp_path / "manifests" / "release.json"

    assert (
        release_module.register(
            invoke.Context(),
            worker="web",
            version="1.2.3",
            runtime_arn=RUNTIME_ARN,
            image_uri=IMAGE_URI,
            git_sha=GIT_SHA,
            model_id=MODEL_ID,
            skill=str(skill),
            manifest=str(manifest),
            table="t",
        )
        is True
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["label"] == "web-v1.2.3"
    assert payload["skillSha256"] == release_module.compute_skill_sha256(skill)
    assert json.loads(manifest.read_text(encoding="utf-8"))["label"] == "web-v1.2.3"
    assert table.items["web-v1.2.3"]["kind"] == "release"


def test_register_uses_provided_skill_hash(tmp_path: Path, monkeypatch, capsys) -> None:
    table = FakeTable()
    assert _register(tmp_path, table=table, monkeypatch=monkeypatch) is True
    assert json.loads(capsys.readouterr().out)["skillSha256"] == SKILL_SHA


def test_register_rejects_missing_or_mismatched_skill_hash(tmp_path: Path, monkeypatch, capsys) -> None:
    table = FakeTable()
    assert _register(tmp_path, table=table, monkeypatch=monkeypatch, skill_sha256="") is False
    assert "skill or skill_sha256 is required" in capsys.readouterr().out

    skill = _skill(tmp_path)
    assert (
        _register(
            tmp_path,
            table=table,
            monkeypatch=monkeypatch,
            skill=str(skill),
            skill_sha256="0" * 64,
        )
        is False
    )
    assert "does not match" in capsys.readouterr().out


def test_register_rejects_duplicate_release(tmp_path: Path, monkeypatch, capsys) -> None:
    table = FakeTable()
    assert _register(tmp_path, table=table, monkeypatch=monkeypatch) is True
    capsys.readouterr()
    assert _register(tmp_path, table=table, monkeypatch=monkeypatch) is False
    assert "already exists" in capsys.readouterr().out


def test_promote_show_list_and_rollback_tasks(tmp_path: Path, monkeypatch, capsys) -> None:
    table = FakeTable()
    first = make_release(worker="web", version="1.0.0")
    second = make_release(worker="web", version="1.1.0")
    put_release(table, release=first, table_name="t")
    put_release(table, release=second, table_name="t")
    monkeypatch.setattr(release_module, "_table", lambda: table)

    assert release_module.promote(invoke.Context(), alias="web-prod", release=first.label, table="t") is True
    assert json.loads(capsys.readouterr().out)["release"]["label"] == first.label
    assert release_module.promote(invoke.Context(), alias="web-prod", release=second.label, table="t") is True
    capsys.readouterr()

    assert release_module.show(invoke.Context(), label="web-prod", table="t") is True
    assert json.loads(capsys.readouterr().out)["release"]["label"] == second.label

    assert release_module.list_releases_task(invoke.Context(), table="t") is True
    assert [item["label"] for item in json.loads(capsys.readouterr().out)] == [first.label, second.label]

    assert release_module.rollback(invoke.Context(), alias="web-prod", table="t") is True
    assert json.loads(capsys.readouterr().out)["release"]["label"] == first.label


def test_release_task_failures(tmp_path: Path, monkeypatch, capsys) -> None:
    table = FakeTable()
    monkeypatch.setattr(release_module, "_table", lambda: table)
    assert release_module.promote(invoke.Context(), alias="prod", release="missing", table="t") is False
    assert "Worker promotion failed" in capsys.readouterr().out

    assert release_module.rollback(invoke.Context(), alias="missing", table="t") is False
    assert "Worker rollback failed" in capsys.readouterr().out

    assert release_module.show(invoke.Context(), label="missing", table="t") is False
    assert "Worker release lookup failed" in capsys.readouterr().out

    def broken() -> object:
        raise RuntimeError("no table")

    monkeypatch.setattr(release_module, "_table", broken)
    assert release_module.list_releases_task(invoke.Context(), table="t") is False
    assert "Worker release list failed" in capsys.readouterr().out


def test_release_task_uses_create_release_defaults(tmp_path: Path, monkeypatch, capsys) -> None:
    table = FakeTable()
    release = create_release(
        worker="web",
        version="2.0.0",
        runtime_arn=RUNTIME_ARN,
        image_uri=IMAGE_URI,
        git_sha=GIT_SHA,
        skill_sha256=SKILL_SHA,
        model_id=MODEL_ID,
    )
    put_release(table, release=release, table_name="t")
    assert get_worker(table, worker=release.label, table_name="t").release == release


def test_table_factory(monkeypatch) -> None:
    table = FakeTable()
    monkeypatch.setattr(release_module.boto3, "client", lambda _name: table)
    assert release_module._table() is table

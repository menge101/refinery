from __future__ import annotations

import importlib
import json

import invoke

from tests.unit.test_worker_registry import FakeTable

worker_module = importlib.import_module("tasks.refine.worker")


def test_worker_tasks_are_registered() -> None:
    from tasks import ns

    assert "worker" in ns.collections["refine"].collections
    assert set(ns.collections["refine"].collections["worker"].tasks) == {
        "register",
        "show",
        "list",
        "delete",
    }


def test_register_and_show(monkeypatch, capsys) -> None:
    table = FakeTable()
    monkeypatch.setattr(worker_module, "_table", lambda: table)

    assert (
        worker_module.register(
            invoke.Context(),
            label="web",
            runtime_arn="arn:web",
            image_uri="image",
            version="v1",
            description="Web worker",
            table="t",
        )
        is True
    )
    assert json.loads(capsys.readouterr().out)["worker"] == "web"

    assert worker_module.show(invoke.Context(), label="web", table="t") is True
    assert json.loads(capsys.readouterr().out)["runtimeArn"] == "arn:web"


def test_register_failure(monkeypatch, capsys) -> None:
    monkeypatch.setattr(worker_module, "_table", lambda: FakeTable())
    assert worker_module.register(invoke.Context(), label=" ", runtime_arn="arn") is False
    assert "Worker registration failed" in capsys.readouterr().out


def test_show_missing(monkeypatch, capsys) -> None:
    monkeypatch.setattr(worker_module, "_table", lambda: FakeTable())
    assert worker_module.show(invoke.Context(), label="missing") is False
    assert "Worker lookup failed" in capsys.readouterr().out


def test_list_workers(monkeypatch, capsys) -> None:
    table = FakeTable([{"worker": "web", "runtimeArn": "arn:web"}])
    monkeypatch.setattr(worker_module, "_table", lambda: table)
    assert worker_module.list_workers_task(invoke.Context(), table="t") is True
    assert json.loads(capsys.readouterr().out)[0]["worker"] == "web"


def test_list_failure(monkeypatch, capsys) -> None:
    def broken(_name: str) -> object:
        raise RuntimeError("no table")

    monkeypatch.setattr(worker_module.boto3, "client", broken)
    assert worker_module.list_workers_task(invoke.Context(), table="t") is False
    assert "Worker list failed" in capsys.readouterr().out


def test_delete_worker(monkeypatch, capsys) -> None:
    table = FakeTable([{"worker": "web", "runtimeArn": "arn:web"}])
    monkeypatch.setattr(worker_module, "_table", lambda: table)
    assert worker_module.delete(invoke.Context(), label="web", table="t") is True
    assert json.loads(capsys.readouterr().out) == {"deleted": "web"}


def test_delete_failure(monkeypatch, capsys) -> None:
    monkeypatch.setattr(worker_module, "_table", lambda: FakeTable())
    assert worker_module.delete(invoke.Context(), label=" ", table="t") is False
    assert "Worker delete failed" in capsys.readouterr().out

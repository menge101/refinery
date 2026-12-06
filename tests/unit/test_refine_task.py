from __future__ import annotations

import importlib
import json

import invoke

local_module = importlib.import_module("tasks.refine.local")


def test_refine_task_is_registered() -> None:
    from tasks import ns

    assert "local" in ns.collections["refine"].tasks


def test_refine_task_prints_result_and_returns_status(
    monkeypatch,
    capsys,
) -> None:
    calls: list[dict[str, object]] = []

    def fake_refine_local(**kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {"skill": "demo", "status": "ok", "detail": "done", "trace": "TRACE.txt", "artifacts": []}

    monkeypatch.setattr(local_module, "refine_local", fake_refine_local)

    assert local_module.local(invoke.Context(), skill="demo", workspace="/tmp/work") is True
    assert calls[0]["skill"] == "demo"
    assert calls[0]["workspace"] == "/tmp/work"
    printed = json.loads(capsys.readouterr().out)
    assert printed["status"] == "ok"


def test_refine_task_returns_false_for_failed_status(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        local_module,
        "refine_local",
        lambda **_kwargs: {"skill": "demo", "status": "failed", "detail": "boom"},
    )

    assert local_module.local(invoke.Context(), skill="demo", workspace="/tmp/work") is False
    assert "boom" in capsys.readouterr().out


def test_refine_task_returns_false_on_exception(monkeypatch, capsys) -> None:
    def broken(**_kwargs: object) -> dict[str, object]:
        raise RuntimeError("nope")

    monkeypatch.setattr(local_module, "refine_local", broken)

    assert local_module.local(invoke.Context(), skill="demo", workspace="/tmp/work") is False
    assert "Refine local failed: nope" in capsys.readouterr().out

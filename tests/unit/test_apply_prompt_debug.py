from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import invoke
import pytest

from lib.aws.apply_prompt.debug import (
    DEBUG_MAX_SLUGS,
    RUNTIME_ARN_ENV,
    RUNTIME_ARN_OUTPUT,
    agent_runtime_arn,
    debug_apply_prompt,
)
from lib.aws.apply_prompt.debug import _outcome_from_invoke, _session_id
from tests.unit.test_apply_prompt import FakeCfn, FakeSession, _prompt
import tasks.bitbucket.apply_prompt_debug as debug_task_module


class _Stream:
    def __init__(self, payload: object) -> None:
        self.payload = payload

    def read(self) -> object:
        return self.payload


class FakeDebugAgentCore:
    def __init__(self, responses: list[object] | None = None, error: Exception | None = None) -> None:
        self.responses = responses or []
        self.error = error
        self.calls: list[dict[str, object]] = []

    def invoke_agent_runtime(self, **kwargs: object) -> object:
        self.calls.append(dict(kwargs))
        if self.error is not None:
            raise self.error
        if self.responses:
            return self.responses.pop(0)
        payload = json.loads(cast(bytes, kwargs["payload"]).decode("utf-8"))
        slug = str(payload["metadata"]["slug"])
        return {"response": json.dumps({"slug": slug, "status": "planned"}).encode()}


def test_debug_invokes_agentcore_and_prints(tmp_path: Path, mocker, capsys) -> None:
    from tasks import ns

    assert "apply-prompt-debug" in ns.collections["bitbucket"].tasks
    prompt = _prompt(tmp_path)
    agent = FakeDebugAgentCore()
    mocker.patch("lib.aws.apply_prompt.debug.uuid.uuid4", return_value=type("U", (), {"hex": "debugrun"})())
    result = debug_apply_prompt(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="alpha,beta",
        workspace="mavenmachines",
        session=FakeSession(),
        agentcore=agent,
        runtime_arn="arn:runtime",
    )
    assert result["runId"] == "debugrun"
    assert result["slugCount"] == 2
    assert result["runtimeArn"] == "arn:runtime"
    assert [item["slug"] for item in cast(list[dict[str, object]], result["outcomes"])] == ["alpha", "beta"]
    body = json.loads(cast(bytes, agent.calls[0]["payload"]).decode("utf-8"))
    assert body["metadata"]["taskToken"] == ""
    assert body["metadata"]["skill"] == ""
    assert len(str(agent.calls[0]["runtimeSessionId"])) >= 33

    run = mocker.patch(
        "tasks.bitbucket.apply_prompt_debug.debug_apply_prompt",
        return_value={
            "mode": "preview",
            "runId": "debugrun",
            "slugCount": 1,
            "bundleUri": "s3://bucket/runs/debugrun/",
            "runtimeArn": "arn:runtime",
            "outcomes": [{"slug": "alpha", "status": "previewed"}],
        },
    )
    assert (
        debug_task_module.apply_prompt_debug(
            invoke.Context(),
            prompt=str(prompt),
            files="bitbucket-pipelines.yml",
            repos="alpha",
            preview=True,
        )
        is True
    )
    run.assert_called_once()
    printed = capsys.readouterr().out
    assert "previewed" in printed
    run.return_value = {**run.return_value, "outcomes": [{"slug": "alpha", "status": "failed"}]}
    assert (
        debug_task_module.apply_prompt_debug(invoke.Context(), prompt=str(prompt), files="a.yml", repos="alpha")
        is False
    )
    run.side_effect = RuntimeError("nope")
    assert debug_task_module.apply_prompt_debug(invoke.Context(), prompt=str(prompt), files="a.yml", repos="alpha") is (
        False
    )
    assert "failed" in capsys.readouterr().out
    run.side_effect = None
    run.return_value = {"outcomes": []}
    assert debug_task_module.apply_prompt_debug(invoke.Context(), prompt=str(prompt), files="a.yml", repos="alpha") is (
        False
    )


def test_debug_refuses_fleet_and_local_flags(tmp_path: Path) -> None:
    prompt = _prompt(tmp_path)
    agent = FakeDebugAgentCore()
    with pytest.raises(RuntimeError, match="refuses --all-repos"):
        debug_apply_prompt(prompt=str(prompt), files="a.yml", all_repos=True, agentcore=agent, runtime_arn="arn:r")
    too_many = ",".join(f"repo{index}" for index in range(DEBUG_MAX_SLUGS + 1))
    with pytest.raises(RuntimeError, match="at most"):
        debug_apply_prompt(
            prompt=str(prompt),
            files="a.yml",
            repos=too_many,
            agentcore=agent,
            runtime_arn="arn:r",
            session=FakeSession(),
        )
    with pytest.raises(RuntimeError, match="--context"):
        debug_apply_prompt(prompt=str(prompt), files="a.yml", repos="x", context="notes.md", runtime_arn="arn:r")
    with pytest.raises(RuntimeError, match="--token"):
        debug_apply_prompt(prompt=str(prompt), files="a.yml", repos="x", token="tok", runtime_arn="arn:r")
    with pytest.raises(RuntimeError, match="--work-dir"):
        debug_apply_prompt(prompt=str(prompt), files="a.yml", repos="x", work_dir="/tmp/x", runtime_arn="arn:r")
    with pytest.raises(RuntimeError, match="--max-file-bytes"):
        debug_apply_prompt(prompt=str(prompt), files="a.yml", repos="x", max_file_bytes=1, runtime_arn="arn:r")


def test_debug_invoke_errors_and_runtime_arn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = _prompt(tmp_path)
    agent = FakeDebugAgentCore(error=RuntimeError("invoke failed"))
    result = debug_apply_prompt(
        prompt=str(prompt),
        files="a.yml",
        repos="solo",
        session=FakeSession(),
        agentcore=agent,
        runtime_arn="arn:runtime",
    )
    assert cast(list[dict[str, object]], result["outcomes"])[0]["status"] == "failed"

    monkeypatch.setenv(RUNTIME_ARN_ENV, "arn:from-env")
    assert agent_runtime_arn() == "arn:from-env"
    monkeypatch.delenv(RUNTIME_ARN_ENV, raising=False)
    cfn = FakeCfn({"Stacks": [{"Outputs": [{"OutputKey": RUNTIME_ARN_OUTPUT, "OutputValue": "arn:from-cfn"}]}]})
    assert agent_runtime_arn(cfn=cfn) == "arn:from-cfn"

    skill_dir = Path(__file__).resolve().parents[2] / ".ai" / "prompts" / "set_branch_protection"
    skill = debug_apply_prompt(
        prompt=str(skill_dir),
        files="",
        repos="my-service",
        classify_only=True,
        session=FakeSession(),
        agentcore=FakeDebugAgentCore(),
        runtime_arn="arn:runtime",
    )
    assert skill["mode"] == "classify"
    with_files = debug_apply_prompt(
        prompt=str(skill_dir),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        session=FakeSession(),
        agentcore=FakeDebugAgentCore(),
        runtime_arn="arn:runtime",
    )
    assert with_files["slugCount"] == 1

    class AgentSession:
        def client(self, *args: object, **kwargs: object) -> object:
            return FakeDebugAgentCore()

    via_session = debug_apply_prompt(
        prompt=str(prompt),
        files="a.yml",
        repos="solo",
        session=AgentSession(),
        runtime_arn="arn:runtime",
    )
    assert via_session["slugCount"] == 1


def test_debug_session_default_and_empty_slugs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = _prompt(tmp_path)

    class AgentSession:
        def client(self, *args: object, **kwargs: object) -> object:
            return FakeDebugAgentCore()

    monkeypatch.setattr("lib.aws.apply_prompt.debug.boto3.Session", lambda: AgentSession())
    result = debug_apply_prompt(prompt=str(prompt), files="a.yml", repos="solo", runtime_arn="arn:runtime")
    assert result["slugCount"] == 1
    monkeypatch.setattr("lib.aws.apply_prompt.debug.resolve_slugs", lambda **kwargs: ())
    with pytest.raises(RuntimeError, match="no repositories matched"):
        debug_apply_prompt(prompt=str(prompt), files="a.yml", repos="solo", runtime_arn="arn:runtime")


def test_debug_outcome_parsing_and_session_id() -> None:
    assert _outcome_from_invoke({"slug": "x", "status": "planned"})["slug"] == "x"
    assert _outcome_from_invoke({"response": json.dumps({"slug": "y"}).encode()})["slug"] == "y"
    assert _outcome_from_invoke({"response": json.dumps({"slug": "z"})})["slug"] == "z"
    assert _outcome_from_invoke({"response": _Stream(json.dumps({"slug": "s"}).encode())})["slug"] == "s"
    assert _outcome_from_invoke({"response": _Stream(json.dumps({"slug": "t"}))})["slug"] == "t"
    with pytest.raises(RuntimeError, match="unexpected result"):
        _outcome_from_invoke("nope")
    with pytest.raises(RuntimeError, match="not a JSON object"):
        _outcome_from_invoke({"response": "[]"})
    with pytest.raises(RuntimeError, match="missing"):
        _outcome_from_invoke({"response": None})
    short = _session_id("r", "s")
    assert len(short) == 33
    long_id = _session_id("run" + ("x" * 40), "slug" + ("y" * 40))
    assert 33 <= len(long_id) <= 256

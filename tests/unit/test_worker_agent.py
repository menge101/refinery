from __future__ import annotations

import http.client
import json
import runpy
import threading
from http.server import HTTPServer
from pathlib import Path
from typing import cast

import pytest

import lib.worker_runtime.agent as agent_module
from lib.refine.models import EmittedJob, TaskRequest, TaskResult
from lib.worker_runtime.agent import (
    AgentCoreHandler,
    handle_agent,
    handle_http_request,
    serve,
    wait_background_jobs,
)


class FakeS3:
    def __init__(self) -> None:
        self.puts: list[dict[str, object]] = []

    def put_object(self, **kwargs: object) -> object:
        self.puts.append(kwargs)
        return {}


class FakeSfn:
    def __init__(self, *, fail_success: bool = False) -> None:
        self.fail_success = fail_success
        self.successes: list[dict[str, object]] = []
        self.failures: list[dict[str, object]] = []

    def send_task_success(self, **kwargs: object) -> object:
        if self.fail_success:
            raise RuntimeError("token rejected")
        self.successes.append(kwargs)
        return {}

    def send_task_failure(self, **kwargs: object) -> object:
        self.failures.append(kwargs)
        return {}


class FakeSns:
    def __init__(self) -> None:
        self.publishes: list[dict[str, object]] = []

    def publish(self, **kwargs: object) -> object:
        self.publishes.append(kwargs)
        return {}


class FakeWorker:
    def __init__(self, result: object) -> None:
        self.result = result
        self.requests: list[TaskRequest] = []

    def __call__(self, request: TaskRequest) -> TaskResult:
        self.requests.append(request)
        if isinstance(self.result, Exception):
            raise self.result
        return cast(TaskResult, self.result)


def test_handle_agent_runs_worker_and_writes_outcome(tmp_path: Path) -> None:
    s3 = FakeS3()
    sfn = FakeSfn()
    worker = FakeWorker(TaskResult(status="ok", detail="done", artifacts=("a",), output={"answer": 1}))
    payload = {
        "job": {
            "id": "fetch",
            "input": {"url": "https://example.test"},
            "skill": "demo",
            "mode": "task",
            "bundleUri": "s3://bucket/runs/r/",
            "modelId": "model",
            "workspace": str(tmp_path / "workspace"),
        },
        "runId": "r",
        "taskToken": "tok",
    }

    outcome = handle_agent(payload, s3=s3, sfn=sfn, bucket="bucket", worker=worker)

    assert outcome["slug"] == "fetch"
    assert outcome["status"] == "ok"
    assert outcome["output"] == {"answer": 1}
    assert outcome["artifacts"] == ["a"]
    request = worker.requests[0]
    assert request.job_id == "fetch"
    assert request.run_id == "r"
    assert request.input == {"url": "https://example.test"}
    assert request.skill.skill_id == "demo"
    assert request.model_id == "model"
    assert request.workspace == tmp_path / "workspace"
    assert request.work_dir == Path("/tmp/worker-runs/r/fetch")
    assert s3.puts[0]["Bucket"] == "bucket"
    assert s3.puts[0]["Key"] == "runs/r/outcomes/fetch.json"
    assert json.loads(cast_bytes(s3.puts[0]["Body"]))["output"] == {"answer": 1}
    assert json.loads(str(sfn.successes[0]["output"]))["status"] == "ok"


def test_handle_agent_emits_follow_up_jobs() -> None:
    sns = FakeSns()
    worker = FakeWorker(
        TaskResult(
            status="ok",
            emit=(
                EmittedJob(
                    worker="next-worker",
                    input={"url": "https://example.test"},
                    job_id="next-id",
                    metadata={"source": "test"},
                ),
            ),
        )
    )

    outcome = handle_agent(
        {"job": {"id": "j", "hop": 1}, "runId": "r", "taskToken": "t"},
        s3=FakeS3(),
        sfn=FakeSfn(),
        sns=sns,
        topic_arn="arn:topic",
        worker=worker,
    )

    assert outcome["emitted"] == [{"id": "next-id", "worker": "next-worker"}]
    message = json.loads(cast(str, sns.publishes[0]["Message"]))
    assert message["runId"] == "r"
    assert message["worker"] == "next-worker"
    assert message["parentJobId"] == "j"
    assert message["hop"] == 2
    assert message["jobs"][0]["input"] == {"url": "https://example.test"}
    assert message["jobs"][0]["metadata"] == {"source": "test"}


def test_handle_agent_emits_generated_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_JOB_HOPS", "not-a-number")
    sns = FakeSns()
    worker = FakeWorker(TaskResult(status="ok", emit=(EmittedJob(worker="next", input="payload"),)))

    outcome = handle_agent(
        {"job": {"id": "j", "hop": "bad"}, "runId": "r"},
        s3=FakeS3(),
        sfn=FakeSfn(),
        sns=sns,
        topic_arn="arn:topic",
        worker=worker,
    )

    emitted = outcome["emitted"]
    assert isinstance(emitted, list)
    assert len(str(emitted[0]["id"])) == 32
    message = json.loads(cast(str, sns.publishes[0]["Message"]))
    assert message["hop"] == 1
    assert message["jobs"][0]["input"] == "payload"


def test_handle_agent_emit_requires_topic() -> None:
    worker = FakeWorker(TaskResult(status="ok", emit=(EmittedJob(worker="next"),)))
    outcome = handle_agent(
        {"job": {"id": "j"}, "runId": "r"},
        s3=FakeS3(),
        sfn=FakeSfn(),
        sns=FakeSns(),
        worker=worker,
    )
    assert outcome["status"] == "failed"
    assert "SNS topic is required" in str(outcome["detail"])


def test_handle_agent_emit_rejects_bad_entries() -> None:
    sns = FakeSns()
    empty_worker = FakeWorker(TaskResult(status="ok", emit=(EmittedJob(worker=" "),)))
    outcome = handle_agent(
        {"job": {"id": "j"}, "runId": "r"},
        s3=FakeS3(),
        sfn=FakeSfn(),
        sns=sns,
        topic_arn="arn:topic",
        worker=empty_worker,
    )
    assert outcome["status"] == "failed"
    assert "emitted worker is required" in str(outcome["detail"])

    bad_entry = FakeWorker(TaskResult(status="ok", emit=cast(tuple[EmittedJob, ...], ("bad",))))
    outcome = handle_agent(
        {"job": {"id": "j"}, "runId": "r"},
        s3=FakeS3(),
        sfn=FakeSfn(),
        sns=sns,
        topic_arn="arn:topic",
        worker=bad_entry,
    )
    assert outcome["status"] == "failed"
    assert "EmittedJob" in str(outcome["detail"])


def test_handle_agent_emit_respects_hop_limit() -> None:
    sns = FakeSns()
    worker = FakeWorker(TaskResult(status="ok", emit=(EmittedJob(worker="next"),)))
    outcome = handle_agent(
        {"job": {"id": "j", "hop": 10}, "runId": "r"},
        s3=FakeS3(),
        sfn=FakeSfn(),
        sns=sns,
        topic_arn="arn:topic",
        worker=worker,
    )
    assert outcome["status"] == "failed"
    assert "hop limit" in str(outcome["detail"])
    assert not sns.publishes


def test_handle_agent_uses_metadata_and_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WORKER_MODULE", "tests.unit.refine_test_workers:ok")
    monkeypatch.setenv("SKILL_ID", "env-skill")
    monkeypatch.setenv("MODEL_ID", "env-model")
    monkeypatch.setenv("WORKSPACE", str(tmp_path / "env-workspace"))
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "env-work"))
    s3 = FakeS3()
    sfn = FakeSfn()
    payload = {
        "metadata": {
            "slug": "legacy",
            "runId": "run",
            "taskToken": "tok",
            "prompt": "do it",
        }
    }

    outcome = handle_agent(payload, s3=s3, sfn=sfn, bucket="bucket")

    assert outcome["slug"] == "legacy"
    assert outcome["status"] == "ok"
    assert s3.puts[0]["Key"] == "runs/run/outcomes/legacy.json"
    assert sfn.successes
    assert (tmp_path / "env-work" / "run" / "legacy").is_dir()


def test_handle_agent_requires_ids() -> None:
    with pytest.raises(RuntimeError, match="job id and runId"):
        handle_agent({"runId": "r"}, s3=FakeS3(), sfn=FakeSfn())
    with pytest.raises(RuntimeError, match="job id and runId"):
        handle_agent({"job": {"id": "j"}}, s3=FakeS3(), sfn=FakeSfn())


def test_handle_agent_records_worker_failures(tmp_path: Path) -> None:
    s3 = FakeS3()
    sfn = FakeSfn()
    worker = FakeWorker(RuntimeError("boom"))

    outcome = handle_agent(
        {"job": {"id": "j"}, "runId": "r", "taskToken": "t"},
        s3=s3,
        sfn=sfn,
        bucket="bucket",
        worker=worker,
    )

    assert outcome["status"] == "failed"
    assert "boom" in str(outcome["detail"])
    assert sfn.successes
    assert s3.puts[0]["Key"] == "runs/r/outcomes/j.json"


def test_handle_agent_rejects_non_task_result() -> None:
    outcome = handle_agent(
        {"job": {"id": "j"}, "runId": "r"},
        s3=FakeS3(),
        sfn=FakeSfn(),
        worker=FakeWorker("nope"),
    )
    assert outcome["status"] == "failed"
    assert "worker must return TaskResult" in str(outcome["detail"])


def test_handle_agent_rejects_non_json_output() -> None:
    outcome = handle_agent(
        {"job": {"id": "j"}, "runId": "r"},
        s3=FakeS3(),
        sfn=FakeSfn(),
        worker=FakeWorker(TaskResult(status="ok", output=object())),
    )
    assert outcome["status"] == "failed"


def test_handle_agent_without_task_token_or_bucket(tmp_path: Path) -> None:
    s3 = FakeS3()
    sfn = FakeSfn()
    outcome = handle_agent(
        {"job": {"id": "j"}, "runId": "r"},
        s3=s3,
        sfn=sfn,
        worker=FakeWorker(TaskResult(status="ok")),
    )
    assert outcome["status"] == "ok"
    assert not s3.puts
    assert not sfn.successes


def test_handle_agent_sends_failure_when_callback_fails() -> None:
    sfn = FakeSfn(fail_success=True)
    with pytest.raises(RuntimeError, match="token rejected"):
        handle_agent(
            {"job": {"id": "j"}, "runId": "r", "taskToken": "t"},
            s3=FakeS3(),
            sfn=sfn,
            worker=FakeWorker(TaskResult(status="ok")),
        )
    assert sfn.failures


def test_handle_agent_uses_skill_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_dir = tmp_path / "skill"
    skill_dir.mkdir()
    (skill_dir / "prompt.md").write_text("Do it\n", encoding="utf-8")
    (skill_dir / "SKILL.md").write_text(
        "---\nskill: from-dir\nworker: tests.unit.refine_test_workers:ok\n---\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SKILL_DIR", str(skill_dir))
    worker = FakeWorker(TaskResult(status="ok"))

    handle_agent(
        {"job": {"id": "j"}, "runId": "r"},
        s3=FakeS3(),
        sfn=FakeSfn(),
        worker=worker,
    )

    request = worker.requests[0]
    assert request.skill.skill_id == "from-dir"
    assert request.skill.instruction == "Do it\n"


def test_handle_agent_requires_worker_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WORKER_MODULE", raising=False)
    outcome = handle_agent(
        {"job": {"id": "j"}, "runId": "r"},
        s3=FakeS3(),
        sfn=FakeSfn(),
    )
    assert outcome["status"] == "failed"
    assert "WORKER_MODULE is required" in str(outcome["detail"])


def test_handle_http_request_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKER_MODULE", "tests.unit.refine_test_workers:ok")
    status, body = handle_http_request("GET", "/ping?x=1", b"", s3=FakeS3(), sfn=FakeSfn())
    assert status == 200
    assert body == {"status": "Healthy"}
    status, body = handle_http_request("POST", "/invocations", b"not json", s3=FakeS3(), sfn=FakeSfn())
    assert status == 500
    assert "error" in body
    status, body = handle_http_request("GET", "/nope", b"", s3=FakeS3(), sfn=FakeSfn())
    assert status == 404


def test_handle_http_request_accepts_job_and_runs_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKER_MODULE", "tests.unit.refine_test_workers:ok")
    sfn = FakeSfn()
    status, body = handle_http_request(
        "POST",
        "/invocations",
        json.dumps({"job": {"id": "j"}, "runId": "r", "taskToken": "t"}).encode(),
        s3=FakeS3(),
        sfn=sfn,
    )
    assert status == 200
    assert body == {"accepted": True, "slug": "j", "runId": "r"}
    wait_background_jobs()
    assert sfn.successes


def test_handle_http_request_accepts_metadata_job() -> None:
    sfn = FakeSfn()
    status, body = handle_http_request(
        "POST",
        "/invoke",
        json.dumps({"metadata": {"job": {"id": "nested"}, "runId": "r"}}).encode(),
        s3=FakeS3(),
        sfn=sfn,
    )
    assert status == 200
    assert body == {"accepted": True, "slug": "nested", "runId": "r"}
    wait_background_jobs()


def test_handler_uses_boto3_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKER_MODULE", "tests.unit.refine_test_workers:ok")
    s3 = FakeS3()
    sfn = FakeSfn()
    monkeypatch.setattr(agent_module.boto3, "client", lambda name: s3 if name == "s3" else sfn)

    outcome = agent_module.handler({"job": {"id": "j"}, "runId": "r", "taskToken": "t"})

    assert outcome["status"] == "ok"
    assert sfn.successes


def test_serve_starts_http_server(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeServer:
        def __init__(self, address: tuple[str, int], handler: object) -> None:
            self.address = address
            self.handler = handler

        def serve_forever(self) -> None:
            return None

    monkeypatch.setattr(agent_module, "ThreadingHTTPServer", FakeServer)
    serve("127.0.0.1", 9999)


def test_wait_background_jobs_handles_timeouts() -> None:
    class FakeThread:
        def __init__(self) -> None:
            self.timeouts: list[float] = []

        def join(self, timeout: float) -> None:
            self.timeouts.append(timeout)

    thread = FakeThread()
    agent_module._BACKGROUND_JOBS.append(cast(threading.Thread, thread))
    try:
        wait_background_jobs(timeout=1)
        assert thread.timeouts
        thread.timeouts.clear()
        wait_background_jobs(timeout=0)
        assert not thread.timeouts
    finally:
        agent_module._BACKGROUND_JOBS.clear()


def test_agent_http_handler_responds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        agent_module,
        "handle_http_request",
        lambda method, path, body: (200, {"method": method, "path": path}),
    )
    server = HTTPServer(("127.0.0.1", 0), AgentCoreHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
        connection.request("GET", "/ping")
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read())["method"] == "GET"
        connection.request("POST", "/invocations", body=b"{}", headers={"Content-Length": "2"})
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read())["path"] == "/invocations"
        connection.close()
    finally:
        server.shutdown()
        thread.join(timeout=2)


def test_unwrap_variants() -> None:
    assert agent_module._unwrap(b'{"job": {"id": "j"}, "runId": "r"}') == {
        "job": {"id": "j"},
        "runId": "r",
    }
    assert agent_module._unwrap('{"input": {"job": {"id": "j"}, "runId": "r"}}') == {
        "job": {"id": "j"},
        "runId": "r",
    }
    assert agent_module._unwrap({"input": {"url": "x"}, "runId": "r"}) == {
        "input": {"url": "x"},
        "runId": "r",
    }
    with pytest.raises(RuntimeError, match="payload must be a JSON object"):
        agent_module._unwrap("[]")


def test_accepted_invocation_requires_ids() -> None:
    with pytest.raises(RuntimeError, match="job id and runId"):
        agent_module._accepted_invocation(b'{"job": {}}')


def test_run_accepted_job_logs_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise RuntimeError("boom")

    monkeypatch.setattr(agent_module, "handle_agent", broken)
    agent_module._run_accepted_job(b"{}", FakeS3(), FakeSfn())


def test_agent_module_main(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeServer:
        def __init__(self, address: tuple[str, int], handler: object) -> None:
            self.address = address
            self.handler = handler

        def serve_forever(self) -> None:
            return None

    monkeypatch.setattr("http.server.HTTPServer", FakeServer)
    runpy.run_path(agent_module.__file__, run_name="__main__")


def test_key_prefix_variants() -> None:
    assert agent_module._key_prefix("s3://bucket/custom/path", "r") == "custom/path/"
    assert agent_module._key_prefix("s3://bucket", "r") == "runs/r/"
    assert agent_module._key_prefix("", "r") == "runs/r/"


def test_job_hop_boolean() -> None:
    assert agent_module._job_hop({"hop": True}) == 1


def cast_bytes(value: object) -> bytes:
    assert isinstance(value, bytes)
    return value

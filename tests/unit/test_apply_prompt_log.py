from __future__ import annotations

import logging
import subprocess

import pytest

from lib.aws.apply_prompt import log as log_module
from lib.aws.apply_prompt.log import (
    CloudWatchLogsHandler,
    clip_text,
    configure_logging,
    reset_logging_for_tests,
    set_log_stream,
)
from lib.aws.apply_prompt.modernize import _command_output


class FakeLogs:
    def __init__(
        self,
        *,
        create_error: Exception | None = None,
        put_error: Exception | None = None,
        put_response: object = None,
    ) -> None:
        self.streams: list[dict[str, object]] = []
        self.events: list[dict[str, object]] = []
        self.create_error = create_error
        self.put_error = put_error
        self.put_response = {"nextSequenceToken": "1"} if put_response is None else put_response

    def create_log_stream(self, **kwargs: object) -> object:
        if self.create_error is not None:
            raise self.create_error
        self.streams.append(dict(kwargs))
        return {}

    def put_log_events(self, **kwargs: object) -> object:
        if self.put_error is not None:
            raise self.put_error
        self.events.append(dict(kwargs))
        return self.put_response


class _CodedError(Exception):
    def __init__(self, message: str, response: object = None) -> None:
        super().__init__(message)
        self.response = response


@pytest.fixture(autouse=True)
def _reset_logging() -> object:
    reset_logging_for_tests()
    yield
    reset_logging_for_tests()


def test_clip_text_and_command_output() -> None:
    assert clip_text("  ok  ") == "ok"
    clipped = clip_text("a" * 40, limit=20)
    assert clipped.endswith("\n...[truncated]")
    assert "err" in _command_output(subprocess.CompletedProcess(args=[], returncode=1, stdout="out", stderr="err"))
    assert _command_output(subprocess.CompletedProcess(args=[], returncode=0, stdout="out", stderr="")) == "out"
    assert _command_output(subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")) == ""


def test_configure_logging_sends_events_to_cloudwatch(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLogs()
    logger = configure_logging(logs_client=fake, log_group="/aws/apply-prompt/agent", log_stream="run-config")
    configure_logging(logs_client=fake, log_group="/aws/apply-prompt/agent", log_stream="ignored")
    assert sum(isinstance(handler, CloudWatchLogsHandler) for handler in logger.handlers) == 1
    logger.info("hello from apply-prompt")
    assert fake.streams[0]["logStreamName"] == "run-config"
    assert "hello from apply-prompt" in str(fake.events[0]["logEvents"])
    logger.info("second")
    assert fake.events[1]["sequenceToken"] == "1"
    set_log_stream("")
    set_log_stream("run-config")
    set_log_stream("run-other")
    logger.debug("after stream change")
    assert fake.streams[-1]["logStreamName"] == "run-other"


def test_configure_logging_skips_cloudwatch_in_pytest() -> None:
    logger = configure_logging()
    assert not any(isinstance(handler, CloudWatchLogsHandler) for handler in logger.handlers)


def test_configure_logging_uses_default_client_outside_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLogs()
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(log_module, "_default_logs_client", lambda: fake)
    monkeypatch.setenv("APPLY_PROMPT_LOG_LEVEL", "INFO")
    logger = configure_logging()
    assert any(isinstance(handler, CloudWatchLogsHandler) for handler in logger.handlers)
    logger.info("outside tests")
    assert fake.events


def test_unknown_level_defaults_to_debug(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = configure_logging(level="not-a-level", logs_client=FakeLogs())
    assert logger.level == logging.DEBUG
    reset_logging_for_tests()
    monkeypatch.setenv("APPLY_PROMPT_LOG_STREAM", "from-env")
    env_logs = FakeLogs()
    configure_logging(logs_client=env_logs)
    logging.getLogger("lib.aws").info("env stream")
    assert env_logs.streams[0]["logStreamName"] == "from-env"
    reset_logging_for_tests()
    monkeypatch.delenv("APPLY_PROMPT_LOG_STREAM", raising=False)
    pid_logs = FakeLogs()
    configure_logging(logs_client=pid_logs, log_stream=" ")
    logging.getLogger("lib.aws").info("pid stream")
    assert str(pid_logs.streams[0]["logStreamName"]).startswith("agent-")


def test_cloudwatch_handler_tolerates_existing_stream_and_put_failures() -> None:
    exists = FakeLogs(create_error=_CodedError("dup", {"Error": {"Code": "ResourceAlreadyExistsException"}}))
    handler = CloudWatchLogsHandler("/aws/apply-prompt/agent", "s", exists)
    handler.emit(logging.LogRecord("lib.aws", logging.INFO, __file__, 1, "kept", (), None))
    assert exists.events
    already = FakeLogs(create_error=RuntimeError("stream already exists"))
    CloudWatchLogsHandler("/aws/apply-prompt/agent", "s", already).emit(
        logging.LogRecord("lib.aws", logging.INFO, __file__, 1, "kept", (), None)
    )
    named = FakeLogs(create_error=RuntimeError("ResourceAlreadyExistsException"))
    CloudWatchLogsHandler("/aws/apply-prompt/agent", "s", named).emit(
        logging.LogRecord("lib.aws", logging.INFO, __file__, 1, "kept", (), None)
    )
    broken_create = FakeLogs(create_error=RuntimeError("access denied"))
    CloudWatchLogsHandler("/aws/apply-prompt/agent", "s", broken_create).emit(
        logging.LogRecord("lib.aws", logging.INFO, __file__, 1, "lost", (), None)
    )
    assert broken_create.events == []
    broken_put = FakeLogs(put_error=RuntimeError("throttled"), put_response=["not-a-dict"])
    CloudWatchLogsHandler("/aws/apply-prompt/agent", "s", broken_put).emit(
        logging.LogRecord("lib.aws", logging.INFO, __file__, 1, "lost", (), None)
    )
    odd = FakeLogs(put_response=["not-a-dict"])
    CloudWatchLogsHandler("/aws/apply-prompt/agent", "s", odd).emit(
        logging.LogRecord("lib.aws", logging.INFO, __file__, 1, "ok", (), None)
    )
    empty_token = FakeLogs(put_response={"nextSequenceToken": ""})
    CloudWatchLogsHandler("/aws/apply-prompt/agent", "s", empty_token).emit(
        logging.LogRecord("lib.aws", logging.INFO, __file__, 1, "ok", (), None)
    )


def test_already_exists_error_shapes() -> None:
    assert log_module._already_exists(_CodedError("x", {"Error": {"Code": "ResourceAlreadyExistsException"}}))
    assert log_module._already_exists(_CodedError("ResourceAlreadyExistsException", {"Error": "nope"}))
    assert log_module._already_exists(_CodedError("already exists", "not-a-dict"))
    assert not log_module._already_exists(_CodedError("denied", {"Error": {}}))


def test_default_logs_client_uses_boto3(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLogs()

    def _client(name: str) -> FakeLogs:
        assert name == "logs"
        return fake

    monkeypatch.setattr("boto3.client", _client)
    assert log_module._default_logs_client() is fake

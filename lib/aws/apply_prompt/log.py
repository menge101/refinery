from __future__ import annotations

import logging
import os
import sys
from typing import Protocol
from typing import cast

LOG_GROUP_NAME = "/aws/apply-prompt/agent"
LOG_GROUP_ENV = "APPLY_PROMPT_LOG_GROUP"
LOG_LEVEL_ENV = "APPLY_PROMPT_LOG_LEVEL"
LOG_STREAM_ENV = "APPLY_PROMPT_LOG_STREAM"
DEFAULT_LOG_LEVEL = "DEBUG"
PACKAGE_LOGGER = "lib.aws"
MAX_EVENT_CHARS = 16_384
_CONFIGURED = False


class LogsClient(Protocol):
    def create_log_stream(self, **kwargs: object) -> object: ...

    def put_log_events(self, **kwargs: object) -> object: ...


def clip_text(text: str, limit: int = MAX_EVENT_CHARS) -> str:
    body = text.strip()
    if len(body) <= limit:
        return body
    return body[: limit - 15] + "\n...[truncated]"


def configure_logging(
    *,
    logs_client: LogsClient | None = None,
    log_group: str = "",
    log_stream: str = "",
    level: str = "",
) -> logging.Logger:
    global _CONFIGURED
    logger = logging.getLogger(PACKAGE_LOGGER)
    selected_level = _level(level or os.environ.get(LOG_LEVEL_ENV, "") or DEFAULT_LOG_LEVEL)
    logger.setLevel(selected_level)
    in_tests = "PYTEST_CURRENT_TEST" in os.environ
    if not _CONFIGURED:
        if not in_tests:
            handler = logging.StreamHandler(sys.stderr)
            handler.setFormatter(_formatter())
            handler.setLevel(selected_level)
            logger.addHandler(handler)
            logger.propagate = False
        _CONFIGURED = True
    group = log_group.strip() or os.environ.get(LOG_GROUP_ENV, "").strip() or LOG_GROUP_NAME
    if logs_client is not None or (group and not in_tests):
        _attach_cloudwatch(
            logger,
            group=group,
            stream=log_stream.strip() or os.environ.get(LOG_STREAM_ENV, "").strip(),
            client=logs_client,
            level=selected_level,
        )
    return logger


def set_log_stream(stream: str) -> None:
    name = stream.strip()
    if not name:
        return
    logger = logging.getLogger(PACKAGE_LOGGER)
    for handler in logger.handlers:
        if isinstance(handler, CloudWatchLogsHandler) and handler.stream != name:
            handler.stream = name
            handler._ready = False
            handler._sequence = None


def reset_logging_for_tests() -> None:
    global _CONFIGURED
    logger = logging.getLogger(PACKAGE_LOGGER)
    logger.handlers.clear()
    logger.propagate = True
    _CONFIGURED = False


def _attach_cloudwatch(
    logger: logging.Logger,
    *,
    group: str,
    stream: str,
    client: LogsClient | None,
    level: int,
) -> None:
    if any(isinstance(handler, CloudWatchLogsHandler) for handler in logger.handlers):
        return
    selected_client = client if client is not None else _default_logs_client()
    handler = CloudWatchLogsHandler(
        group,
        stream or f"agent-{os.getpid()}",
        selected_client,
    )
    handler.setFormatter(_formatter())
    handler.setLevel(level)
    logger.addHandler(handler)


def _default_logs_client() -> LogsClient:
    import boto3

    return cast(LogsClient, boto3.client("logs"))


def _level(name: str) -> int:
    return logging.getLevelNamesMapping().get(name.strip().upper(), logging.DEBUG)


def _formatter() -> logging.Formatter:
    return logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")


class CloudWatchLogsHandler(logging.Handler):
    def __init__(self, group: str, stream: str, client: LogsClient) -> None:
        super().__init__()
        self.group = group
        self.stream = stream
        self.client = client
        self._sequence: str | None = None
        self._ready = False

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._ensure_stream()
            kwargs: dict[str, object] = {
                "logGroupName": self.group,
                "logStreamName": self.stream,
                "logEvents": [
                    {
                        "timestamp": int(record.created * 1000),
                        "message": clip_text(self.format(record)),
                    }
                ],
            }
            if self._sequence:
                kwargs["sequenceToken"] = self._sequence
            response = self.client.put_log_events(**kwargs)
            token = None
            if isinstance(response, dict):
                token = response.get("nextSequenceToken")
            if isinstance(token, str) and token:
                self._sequence = token
        except Exception:
            self.handleError(record)

    def _ensure_stream(self) -> None:
        if self._ready:
            return
        try:
            self.client.create_log_stream(logGroupName=self.group, logStreamName=self.stream)
        except Exception as exc:
            if not _already_exists(exc):
                raise
        self._ready = True


def _already_exists(exc: BaseException) -> bool:
    payload = getattr(exc, "response", None)
    code = ""
    if isinstance(payload, dict):
        error = payload.get("Error")
        if isinstance(error, dict):
            code = str(error.get("Code") or "")
    text = str(exc)
    return (
        code == "ResourceAlreadyExistsException"
        or "ResourceAlreadyExistsException" in text
        or "already exists" in text.lower()
    )


__all__ = [
    "DEFAULT_LOG_LEVEL",
    "LOG_GROUP_ENV",
    "LOG_GROUP_NAME",
    "LOG_LEVEL_ENV",
    "CloudWatchLogsHandler",
    "clip_text",
    "configure_logging",
    "reset_logging_for_tests",
    "set_log_stream",
]

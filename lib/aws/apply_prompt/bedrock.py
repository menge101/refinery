from __future__ import annotations

import logging
from typing import Literal, Protocol, cast

from botocore.exceptions import BotoCoreError, ClientError

from lib.aws.apply_prompt.models import DEFAULT_MODEL_ID, EDIT_MAX_TOKENS, SYSTEM_PROMPT
from lib.aws.apply_prompt.prompt import Proposal, parse_model_json, proposal_from_payload


LOGGER = logging.getLogger(__name__)


def _converse_error(exc: BaseException) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        meta = response.get("Error")
        if isinstance(meta, dict):
            code = str(meta.get("Code") or "").strip()
            message = str(meta.get("Message") or "").strip()
            if code and message:
                return f"{code} {message}"
            return code or message or str(exc)
    return str(exc)


class ConverseClient(Protocol):
    def converse(self, **kwargs: object) -> object: ...


def message_text(payload: dict[str, object]) -> str:
    output = payload.get("output")
    if not isinstance(output, dict):
        raise RuntimeError("Bedrock response is missing output")
    message = output.get("message")
    if not isinstance(message, dict):
        raise RuntimeError("Bedrock response is missing message")
    content = message.get("content")
    if not isinstance(content, list):
        raise RuntimeError("Bedrock response is missing content")
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("reasoningContent") is not None:
            continue
        kind = str(item.get("type") or "").lower()
        if kind in {"reasoning", "thinking"}:
            continue
        text = item.get("text")
        if isinstance(text, str) and text:
            parts.append(text)
    if not parts:
        raise RuntimeError("Bedrock response has no text")
    return "".join(parts)


def generate_proposal(
    client: ConverseClient,
    *,
    user_message: str,
    allowed: tuple[str, ...],
    fallback_title: str,
    model_id: str = DEFAULT_MODEL_ID,
    max_tokens: int = EDIT_MAX_TOKENS,
    unknown_paths: Literal["raise", "ignore"] = "raise",
    raw_sink: list[str] | None = None,
) -> Proposal:
    try:
        response = client.converse(
            modelId=model_id.strip() or DEFAULT_MODEL_ID,
            system=[{"text": SYSTEM_PROMPT}],
            messages=[{"role": "user", "content": [{"text": user_message}]}],
            inferenceConfig={"maxTokens": max_tokens, "temperature": 0},
        )
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"Bedrock converse failed: {_converse_error(exc)}") from exc
    if not isinstance(response, dict):
        raise RuntimeError("Bedrock converse returned an unexpected result")
    raw = message_text(cast(dict[str, object], response))
    if raw_sink is not None:
        raw_sink.append(raw)
    payload = parse_model_json(raw)
    files = payload.get("files")
    if unknown_paths == "ignore" and isinstance(files, dict):
        extra = [str(path) for path in files if str(path) not in allowed]
        if extra:
            LOGGER.info("ignoring files outside allowlist: %s", extra)
    return proposal_from_payload(
        payload,
        allowed=allowed,
        fallback_title=fallback_title,
        unknown_paths=unknown_paths,
    )

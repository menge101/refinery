from __future__ import annotations

import json
from pathlib import Path
from typing import Literal, NamedTuple

from lib.aws.apply_prompt.models import DEFAULT_MAX_FILE_BYTES, split_csv


class Proposal(NamedTuple):
    include: bool
    label: str
    reason: str
    files: dict[str, str]
    title: str
    commit: str
    body: str


def load_text_file(path: Path, *, label: str, max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> str:
    if not path.is_file():
        raise RuntimeError(f"{label} is missing: {path}")
    data = path.read_bytes()
    if len(data) > max_bytes:
        raise RuntimeError(f"{label} is larger than {max_bytes} bytes: {path}")
    if b"\x00" in data:
        raise RuntimeError(f"{label} is binary: {path}")
    return data.decode("utf-8")


def load_context_files(raw: str, *, max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> tuple[tuple[str, str], ...]:
    loaded: list[tuple[str, str]] = []
    for item in split_csv(raw):
        path = Path(item)
        loaded.append((path.name, load_text_file(path, label="context file", max_bytes=max_bytes)))
    return tuple(loaded)


def build_user_message(
    *,
    prompt: str,
    context: tuple[tuple[str, str], ...],
    repository: str,
    files: dict[str, str | None],
) -> str:
    lines = ["# Instruction", prompt.rstrip(), ""]
    if context:
        lines.append("# Local context")
        for name, body in context:
            lines.append(f"## {name}")
            lines.append(body.rstrip())
            lines.append("")
    lines.append(f"# Repository {repository}")
    for path, body in files.items():
        if body is None:
            lines.append(f"## {path} (missing)")
            lines.append("")
            continue
        lines.append(f"## {path}")
        lines.append(body.rstrip())
        lines.append("")
    lines.append("# Allowed paths")
    lines.append(", ".join(files))
    return "\n".join(lines).rstrip() + "\n"


def parse_model_json(raw: str) -> dict[str, object]:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    payload = _load_json_object(text)
    if payload is not None:
        return payload
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            found, _end = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        assert isinstance(found, dict)
        return found
    raise RuntimeError("Bedrock response is not valid JSON")


def _load_json_object(text: str) -> dict[str, object] | None:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        raise RuntimeError("Bedrock JSON must be an object")
    return payload


def proposal_from_payload(
    payload: dict[str, object],
    *,
    allowed: tuple[str, ...],
    fallback_title: str,
    unknown_paths: Literal["raise", "ignore"] = "raise",
) -> Proposal:
    include = _optional_bool(payload.get("include"), default=True)
    label = _optional_string(payload.get("label"))
    reason = _optional_string(payload.get("reason"))
    title = _optional_string(payload.get("title")) or fallback_title
    commit = _optional_string(payload.get("commit_message")) or title
    body = _optional_string(payload.get("body")) or title
    if not include:
        return Proposal(
            include=False,
            label=label,
            reason=reason,
            files={},
            title=title,
            commit=commit,
            body=body,
        )
    raw_files = payload.get("files", {})
    if raw_files is None:
        raw_files = {}
    if not isinstance(raw_files, dict):
        raise RuntimeError("Bedrock JSON files must be an object")
    allowed_set = set(allowed)
    files: dict[str, str] = {}
    for raw_path, body_text in raw_files.items():
        path = str(raw_path).strip().replace("\\", "/")
        if path not in allowed_set:
            if unknown_paths == "ignore":
                continue
            raise RuntimeError(f"Bedrock returned a file outside --files: {path}")
        if not isinstance(body_text, str):
            raise RuntimeError(f"Bedrock file contents must be a string: {path}")
        if "\x00" in body_text:
            raise RuntimeError(f"Bedrock file contents are binary: {path}")
        files[path] = body_text
    return Proposal(
        include=True,
        label=label,
        reason=reason,
        files=files,
        title=title,
        commit=commit,
        body=body,
    )


def _optional_string(value: object) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def _optional_bool(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "yes", "1", "include"}:
            return True
        if text in {"false", "no", "0", "skip", "exclude"}:
            return False
    raise RuntimeError("Bedrock JSON include must be a boolean")


__all__ = [
    "Proposal",
    "build_user_message",
    "load_context_files",
    "load_text_file",
    "parse_model_json",
    "proposal_from_payload",
]

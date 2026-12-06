from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Protocol

from botocore.exceptions import BotoCoreError, ClientError

from lib.aws.bitbucket.client import load_bitbucket_config
from lib.aws.bitbucket.models import DEFAULT_SECRET_ID, DEFAULT_WORKSPACE

TOKEN_SECRET_KEYS = ("token", "bearer_token")


class SecretsClient(Protocol):
    def get_secret_value(self, **kwargs: object) -> dict: ...


class ClientSession(Protocol):
    def client(self, *args: object, **kwargs: object) -> object: ...


def resolve_workspace_account(
    *,
    workspace: str = "",
    account: str = "",
    config_path: Path | None = None,
) -> tuple[str, str]:
    config: dict[str, object] = {}
    try:
        config = load_bitbucket_config(config_path)
    except FileNotFoundError:
        config = {}
    selected_workspace = workspace.strip()
    if not selected_workspace:
        values = config.get("workspaces")
        if isinstance(values, list) and values:
            selected_workspace = str(values[0])
        else:
            selected_workspace = DEFAULT_WORKSPACE
    selected_account = account.strip() or str(config.get("apiTokenKeychainAccount") or "")
    return selected_workspace, selected_account


def token_from_secret_string(
    raw: str,
    key: str = "",
    *,
    label: str = "Bitbucket token",
    key_flag: str = "--secret-key",
) -> str:
    text = raw.strip()
    if not text:
        raise RuntimeError(f"{label} secret is empty")
    if not text.startswith(("{", "[", '"')):
        return text
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        if text.startswith('"'):
            return text
        raise RuntimeError(f"{label} secret is not valid JSON") from exc
    if isinstance(payload, str) and payload.strip():
        return payload.strip()
    if not isinstance(payload, dict):
        raise RuntimeError(f"{label} secret JSON must be an object or string")
    if key:
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            raise RuntimeError(f"{label} secret is missing the requested string field")
        return value.strip()
    for preferred in TOKEN_SECRET_KEYS:
        value = payload.get(preferred)
        if isinstance(value, str) and value.strip():
            return value.strip()
    strings = [value.strip() for value in payload.values() if isinstance(value, str) and value.strip()]
    if len(strings) == 1:
        return strings[0]
    raise RuntimeError(f"{label} secret is a JSON object; pass {key_flag}")


def fetch_secret_token(
    secrets: SecretsClient,
    secret_id: str,
    secret_key: str = "",
    *,
    label: str = "Bitbucket token",
    key_flag: str = "--secret-key",
) -> str:
    try:
        response = secrets.get_secret_value(SecretId=secret_id)
    except (ClientError, BotoCoreError) as exc:
        raise RuntimeError(f"{label} secret could not be read") from exc
    return token_from_secret_string(
        str(response.get("SecretString") or ""),
        secret_key,
        label=label,
        key_flag=key_flag,
    )


def resolve_write_token(
    *,
    token: str = "",
    secret_id: str = DEFAULT_SECRET_ID,
    secret_key: str = "",
    secrets: SecretsClient | None = None,
) -> str:
    pasted = token.strip() or os.environ.get("BITBUCKET_API_TOKEN", "").strip()
    if pasted:
        return pasted
    if secrets is None:
        raise RuntimeError("Bitbucket write token is required")
    return fetch_secret_token(secrets, secret_id.strip() or DEFAULT_SECRET_ID, secret_key.strip())


__all__ = [
    "ClientSession",
    "SecretsClient",
    "TOKEN_SECRET_KEYS",
    "fetch_secret_token",
    "resolve_workspace_account",
    "resolve_write_token",
    "token_from_secret_string",
]

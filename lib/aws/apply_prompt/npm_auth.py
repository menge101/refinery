from __future__ import annotations

import logging
import os
from pathlib import Path

from lib.aws.bitbucket.credentials import SecretsClient, fetch_secret_token

LOGGER = logging.getLogger(__name__)
NPM_TOKEN_SECRET_ID = "npm/access_token"
NPM_TOKEN_SECRET_KEY = "NPM_TOKEN"
_AUTH_PREFIX = "//registry.npmjs.org/:_authToken="


def npmrc_path() -> Path:
    override = os.environ.get("NPM_CONFIG_USERCONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".npmrc"


def write_npmrc_auth(token: str, path: Path | None = None) -> Path:
    selected = path if path is not None else npmrc_path()
    selected.parent.mkdir(parents=True, exist_ok=True)
    existing = selected.read_text(encoding="utf-8") if selected.is_file() else ""
    lines = [line for line in existing.splitlines() if not line.strip().startswith(_AUTH_PREFIX.rstrip("="))]
    lines.append(f"{_AUTH_PREFIX}{token.strip()}")
    tmp = selected.with_name(f"{selected.name}.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(selected)
    return selected


def configure_npm_auth(
    *,
    secrets: SecretsClient,
    secret_id: str = "",
    path: Path | None = None,
) -> bool:
    selected = secret_id.strip() or os.environ.get("NPM_TOKEN_SECRET_ID", "").strip() or NPM_TOKEN_SECRET_ID
    token = fetch_secret_token(
        secrets,
        selected,
        NPM_TOKEN_SECRET_KEY,
        label="npm token",
        key_flag="NPM_TOKEN",
    )
    write_npmrc_auth(token, path)
    LOGGER.info("configured npm auth from %s", selected)
    return True


__all__ = [
    "NPM_TOKEN_SECRET_ID",
    "NPM_TOKEN_SECRET_KEY",
    "configure_npm_auth",
    "npmrc_path",
    "write_npmrc_auth",
]

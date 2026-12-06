from __future__ import annotations

from pathlib import Path

import pytest

from lib.aws.apply_prompt.npm_auth import (
    NPM_TOKEN_SECRET_ID,
    NPM_TOKEN_SECRET_KEY,
    configure_npm_auth,
    npmrc_path,
    write_npmrc_auth,
)
from tests.unit.test_branch_protection import FakeSecrets


def test_npm_secret_defaults() -> None:
    assert NPM_TOKEN_SECRET_ID == "npm/access_token"
    assert NPM_TOKEN_SECRET_KEY == "NPM_TOKEN"


def test_npmrc_path_uses_userconfig_then_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NPM_CONFIG_USERCONFIG", str(tmp_path / "custom.npmrc"))
    assert npmrc_path() == tmp_path / "custom.npmrc"
    monkeypatch.delenv("NPM_CONFIG_USERCONFIG", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert npmrc_path() == tmp_path / ".npmrc"


def test_write_npmrc_auth_replaces_token_and_keeps_other_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "nested" / ".npmrc"
    write_npmrc_auth("seed", path)
    path.write_text("registry=https://registry.npmjs.org/\n//registry.npmjs.org/:_authToken=old\n", encoding="utf-8")
    written = write_npmrc_auth("new-token", path)
    assert written == path
    text = path.read_text(encoding="utf-8")
    assert "registry=https://registry.npmjs.org/" in text
    assert "//registry.npmjs.org/:_authToken=new-token" in text
    assert "old" not in text
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    monkeypatch.setenv("NPM_CONFIG_USERCONFIG", str(tmp_path / "user.npmrc"))
    defaulted = write_npmrc_auth("default-token")
    assert defaulted.read_text(encoding="utf-8") == "//registry.npmjs.org/:_authToken=default-token\n"


def test_configure_npm_auth_reads_secret_and_env_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / ".npmrc"
    secrets = FakeSecrets('{"NPM_TOKEN":"npm-from-sm"}')  # gitleaks:allow trufflehog:ignore
    assert configure_npm_auth(secrets=secrets, path=path) is True
    assert secrets.calls == ["npm/access_token"]
    assert path.read_text(encoding="utf-8") == "//registry.npmjs.org/:_authToken=npm-from-sm\n"

    monkeypatch.setenv("NPM_TOKEN_SECRET_ID", "custom/npm")
    custom = FakeSecrets('{"NPM_TOKEN":"from-env-id"}')  # gitleaks:allow trufflehog:ignore
    configure_npm_auth(secrets=custom, path=path)
    assert custom.calls == ["custom/npm"]
    configure_npm_auth(secrets=FakeSecrets('{"NPM_TOKEN":"explicit"}'), secret_id="explicit/id", path=path)
    assert path.read_text(encoding="utf-8").endswith("_authToken=explicit\n")

from __future__ import annotations

import io
import json
import subprocess
from email.message import Message
from pathlib import Path
from typing import cast
from urllib.error import HTTPError, URLError

import pytest
from botocore.exceptions import ClientError

import lib.aws.bitbucket.client as client_module
from lib.aws.bitbucket.client import (
    CommandRunner,
    _json_payload,
    _open_request,
    basic_headers,
    bearer_headers,
    create_branch,
    default_fetch,
    default_post,
    find_open_pullrequest,
    load_bitbucket_config,
    read_repository_file,
    ref_target_hash,
    repository_default_branch,
)
from lib.aws.bitbucket.credentials import (
    fetch_secret_token,
    resolve_workspace_account,
    resolve_write_token,
    token_from_secret_string,
)
from lib.aws.bitbucket.git import run_command, stage_and_commit


class FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self) -> bytes:
        return self.body


def test_open_request_success(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_urlopen(request: object, timeout: int) -> FakeResponse:
        seen["request"] = request
        seen["timeout"] = timeout
        return FakeResponse(200, b"hello")

    monkeypatch.setattr(client_module, "urlopen", fake_urlopen)
    request = client_module.Request("https://example.test")
    assert _open_request(request) == (200, "hello")
    assert seen == {"request": request, "timeout": 30}


def test_open_request_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: object, timeout: int) -> FakeResponse:
        raise HTTPError("https://example.test", 404, "missing", Message(), io.BytesIO(b"not found"))

    monkeypatch.setattr(client_module, "urlopen", fake_urlopen)
    assert _open_request(client_module.Request("https://example.test")) == (404, "not found")


def test_open_request_url_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: object, timeout: int) -> FakeResponse:
        raise URLError("down")

    monkeypatch.setattr(client_module, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="Bitbucket API request failed"):
        _open_request(client_module.Request("https://example.test"))


def test_default_fetch_and_post(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[object] = []

    def fake_open(request: object) -> tuple[int, str]:
        requests.append(request)
        return 200, "ok"

    monkeypatch.setattr(client_module, "_open_request", fake_open)
    assert default_fetch("https://example.test", {"X-Test": "1"}) == (200, "ok")
    assert default_post("https://example.test", {"X-Test": "1"}, '{"a": 1}') == (200, "ok")
    post = requests[1]
    assert isinstance(post, client_module.Request)
    assert post.method == "POST"
    assert post.data == b'{"a": 1}'


def test_default_fetch_logs_error_status(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_open(request: object) -> tuple[int, str]:
        return 500, "x" * 600

    monkeypatch.setattr(client_module, "_open_request", fake_open)
    assert default_fetch("https://example.test", {}) == (500, "x" * 600)


def test_load_bitbucket_config(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"workspaces": ["ws"]}), encoding="utf-8")
    assert load_bitbucket_config(path) == {"workspaces": ["ws"]}


def test_load_bitbucket_config_rejects_non_object(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(RuntimeError, match="must be an object"):
        load_bitbucket_config(path)


def test_auth_headers_require_values() -> None:
    with pytest.raises(RuntimeError, match="account is required"):
        basic_headers("", "token")
    with pytest.raises(RuntimeError, match="token is required"):
        bearer_headers("  ")


def test_json_payload_rejects_unauthorized() -> None:
    with pytest.raises(RuntimeError, match="401"):
        _json_payload(401, "")


def test_json_payload_rejects_non_object() -> None:
    with pytest.raises(RuntimeError, match="non-object"):
        _json_payload(200, "[]")


def test_read_repository_file_errors() -> None:
    def unauthorized(url: str, headers: dict[str, str]) -> tuple[int, str]:
        return 401, ""

    def failed(url: str, headers: dict[str, str]) -> tuple[int, str]:
        return 500, ""

    with pytest.raises(RuntimeError, match="401"):
        read_repository_file("ws", "slug", "path", revision="main", headers={}, fetch=unauthorized)
    with pytest.raises(RuntimeError, match="500"):
        read_repository_file("ws", "slug", "path", revision="main", headers={}, fetch=failed)


def test_repository_default_branch_fallback() -> None:
    assert repository_default_branch({}) == "main"


def test_ref_target_hash_fallback() -> None:
    assert ref_target_hash({}) == ""


def test_create_branch_returns_existing_on_conflict() -> None:
    existing = {"name": "feature", "target": {"hash": "abc"}}

    def post(url: str, headers: dict[str, str], body: str) -> tuple[int, str]:
        return 409, "{}"

    def fetch(url: str, headers: dict[str, str]) -> tuple[int, str]:
        return 200, json.dumps(existing)

    assert create_branch("ws", "slug", "feature", "abc", {}, fetch_post=post, fetch=fetch) == existing


def test_find_open_pullrequest_skips_malformed_entries() -> None:
    values = [
        {"source": "bad"},
        {"source": {"branch": "bad"}},
        {"source": {"branch": {"name": "other"}}},
        {"source": {"branch": {"name": "wanted"}}},
    ]

    def fetch(url: str, headers: dict[str, str]) -> tuple[int, str]:
        return 200, json.dumps({"values": values})

    assert find_open_pullrequest("ws", "slug", "wanted", {}, fetch=fetch) == values[3]
    assert find_open_pullrequest("ws", "slug", "missing", {}, fetch=fetch) is None


def test_resolve_workspace_account_uses_config_workspace(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"workspaces": ["configured"], "apiTokenKeychainAccount": "acct"}),
        encoding="utf-8",
    )
    assert resolve_workspace_account(config_path=path) == ("configured", "acct")


def test_token_from_secret_string_branches() -> None:
    with pytest.raises(RuntimeError, match="empty"):
        token_from_secret_string("  ")
    assert token_from_secret_string('"unterminated') == '"unterminated'
    with pytest.raises(RuntimeError, match="not valid JSON"):
        token_from_secret_string("{broken")
    assert token_from_secret_string('"plain"') == "plain"
    with pytest.raises(RuntimeError, match="must be an object"):
        token_from_secret_string('["a"]')
    with pytest.raises(RuntimeError, match="missing the requested"):
        token_from_secret_string('{"other": "x"}', "token")
    assert token_from_secret_string('{"only": "value"}') == "value"


class FailingSecrets:
    def get_secret_value(self, **kwargs: object) -> dict:
        raise ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "missing"}},
            "GetSecretValue",
        )


def test_fetch_secret_token_wraps_client_errors() -> None:
    with pytest.raises(RuntimeError, match="secret could not be read"):
        fetch_secret_token(FailingSecrets(), "missing")


def test_resolve_write_token_requires_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BITBUCKET_API_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="write token is required"):
        resolve_write_token()


def test_run_command_rejects_unexpected_runner_result() -> None:
    class Wrong:
        pass

    def wrong_runner(*args: object, **kwargs: object) -> object:
        return Wrong()

    with pytest.raises(RuntimeError, match="unexpected result"):
        run_command(cast(CommandRunner, wrong_runner), ["git", "status"])


def test_stage_and_commit_skips_missing_paths(tmp_path: Path) -> None:
    def runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError("runner should not be called")

    assert (
        stage_and_commit(
            tmp_path,
            [tmp_path / "missing"],
            message="message",
            account="",
            runner=runner,
        )
        is False
    )

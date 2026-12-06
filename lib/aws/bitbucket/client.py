from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from lib.aws.bitbucket.models import DEFAULT_WORKSPACE

LOGGER = logging.getLogger(__name__)


DEFAULT_CONFIG_PATH = Path.home() / ".config/bitbucket-investigation/config.json"
API_ROOT = "https://api.bitbucket.org/2.0"


class HttpFetch(Protocol):
    def __call__(self, url: str, headers: dict[str, str], /) -> tuple[int, str]: ...


class HttpPost(Protocol):
    def __call__(self, url: str, headers: dict[str, str], body: str, /) -> tuple[int, str]: ...


class CommandRunner(Protocol):
    def __call__(self, *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]: ...


def _open_request(request: Request) -> tuple[int, str]:
    try:
        with urlopen(request, timeout=30) as response:
            return int(response.status), response.read().decode("utf-8", errors="replace")
    except HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        return int(error.code), body
    except URLError as error:
        raise RuntimeError(f"Bitbucket API request failed: {error.reason}") from error


def default_fetch(url: str, headers: dict[str, str]) -> tuple[int, str]:
    LOGGER.debug("GET %s", url)
    status, body = _open_request(Request(url, headers=headers))
    _log_http("GET", url, status, body)
    return status, body


def default_post(url: str, headers: dict[str, str], body: str) -> tuple[int, str]:
    LOGGER.debug("POST %s", url)
    status, response = _open_request(Request(url, data=body.encode("utf-8"), headers=headers, method="POST"))
    _log_http("POST", url, status, response)
    return status, response


def _log_http(method: str, url: str, status: int, body: str) -> None:
    snippet = body.replace("\n", " ")[:500]
    if status >= 400:
        LOGGER.error("%s %s -> %s %s", method, url, status, snippet)
    else:
        LOGGER.debug("%s %s -> %s", method, url, status)


def read_keychain_token(
    service: str,
    account: str,
    *,
    runner: CommandRunner | None = None,
) -> str:
    run = runner or subprocess.run
    completed = run(
        ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError("Bitbucket API token Keychain item is missing")
    token = completed.stdout.strip()
    if not token:
        raise RuntimeError("Bitbucket API token Keychain item is empty")
    return token


def load_bitbucket_config(path: Path | None = None) -> dict[str, object]:
    config_path = path or DEFAULT_CONFIG_PATH
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise RuntimeError(f"Bitbucket configuration at {config_path} must be an object")
    return raw


def resolve_credentials(
    *,
    token: str = "",
    config_path: Path | None = None,
    runner: CommandRunner | None = None,
) -> tuple[str, str, str]:
    token = token.strip() or os.environ.get("BITBUCKET_API_TOKEN", "").strip()
    if token:
        config = {}
        try:
            config = load_bitbucket_config(config_path)
        except FileNotFoundError:
            config = {}
        workspace_values = config.get("workspaces")
        workspace = DEFAULT_WORKSPACE
        if isinstance(workspace_values, list) and workspace_values:
            workspace = str(workspace_values[0])
        account = str(config.get("apiTokenKeychainAccount") or "")
        return token.strip(), workspace, account

    config = load_bitbucket_config(config_path)
    workspaces = config.get("workspaces")
    if not isinstance(workspaces, list) or not workspaces:
        raise RuntimeError("Bitbucket configuration.workspaces must contain a workspace")
    service = str(config.get("apiTokenKeychainService") or "")
    account = str(config.get("apiTokenKeychainAccount") or "")
    if not service or not account:
        raise RuntimeError("Bitbucket configuration must set apiTokenKeychainService and apiTokenKeychainAccount")
    return read_keychain_token(service, account, runner=runner), str(workspaces[0]), account


def basic_headers(account: str, token: str) -> dict[str, str]:
    if not account:
        raise RuntimeError("a Bitbucket API-token account is required for Basic authentication")
    encoded = base64.b64encode(f"{account}:{token}".encode()).decode("ascii")
    return {"Authorization": f"Basic {encoded}", "Accept": "application/json"}


def bearer_headers(token: str) -> dict[str, str]:
    value = token.strip()
    if not value:
        raise RuntimeError("a Bitbucket token is required for Bearer authentication")
    return {"Authorization": f"Bearer {value}", "Accept": "application/json"}


def _json_payload(status: int, body: str) -> dict[str, object]:
    if status == 401:
        raise RuntimeError("Bitbucket API request failed (401)")
    if status >= 400:
        raise RuntimeError(f"Bitbucket API request failed ({status})")
    payload = json.loads(body) if body else {}
    if not isinstance(payload, dict):
        raise RuntimeError("Bitbucket API returned a non-object JSON payload")
    return payload


def fetch_json(
    url: str,
    headers: dict[str, str],
    *,
    fetch: HttpFetch = default_fetch,
) -> dict[str, object]:
    status, body = fetch(url, headers)
    return _json_payload(status, body)


def post_json(
    url: str,
    headers: dict[str, str],
    payload: dict[str, object],
    *,
    fetch_post: HttpPost = default_post,
) -> dict[str, object]:
    post_headers = dict(headers)
    post_headers["Content-Type"] = "application/json"
    status, body = fetch_post(url, post_headers, json.dumps(payload))
    return _json_payload(status, body)


def list_repositories(
    workspace: str,
    headers: dict[str, str],
    *,
    fetch: HttpFetch = default_fetch,
) -> list[dict[str, object]]:
    url: str | None = f"{API_ROOT}/repositories/{workspace}?pagelen=100"
    repositories: list[dict[str, object]] = []
    while url:
        payload = fetch_json(url, headers, fetch=fetch)
        values = payload.get("values")
        if isinstance(values, list):
            repositories.extend(item for item in values if isinstance(item, dict))
        next_url = payload.get("next")
        url = str(next_url) if isinstance(next_url, str) and next_url else None
    return repositories


def list_repository_src(
    workspace: str,
    slug: str,
    path: str,
    *,
    revision: str,
    headers: dict[str, str],
    fetch: HttpFetch = default_fetch,
    max_pages: int = 8,
) -> list[dict[str, object]]:
    encoded_path = "/".join(part for part in path.split("/") if part)
    url: str | None = f"{API_ROOT}/repositories/{workspace}/{slug}/src/{revision}/{encoded_path}"
    if not url.endswith("/"):
        url = f"{url}/"
    entries: list[dict[str, object]] = []
    pages = 0
    while url and pages < max_pages:
        payload = fetch_json(url, headers, fetch=fetch)
        values = payload.get("values")
        if isinstance(values, list):
            entries.extend(item for item in values if isinstance(item, dict))
        next_url = payload.get("next")
        url = str(next_url) if isinstance(next_url, str) and next_url else None
        pages += 1
    return entries


def read_repository_file(
    workspace: str,
    slug: str,
    path: str,
    *,
    revision: str,
    headers: dict[str, str],
    fetch: HttpFetch = default_fetch,
) -> str | None:
    file_headers = dict(headers)
    file_headers.pop("Accept", None)
    encoded_path = "/".join(part for part in path.split("/") if part)
    url = f"{API_ROOT}/repositories/{workspace}/{slug}/src/{revision}/{encoded_path}"
    status, body = fetch(url, file_headers)
    if status == 404:
        return None
    if status == 401:
        raise RuntimeError("Bitbucket API request failed (401)")
    if status >= 400:
        raise RuntimeError(f"Bitbucket API request failed ({status})")
    return body


def repository_default_branch(repository: dict[str, object], fallback: str = "main") -> str:
    mainbranch = repository.get("mainbranch")
    if isinstance(mainbranch, dict):
        name = mainbranch.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return fallback


def get_repository(
    workspace: str,
    slug: str,
    headers: dict[str, str],
    *,
    fetch: HttpFetch = default_fetch,
) -> dict[str, object]:
    url = f"{API_ROOT}/repositories/{workspace}/{slug}"
    return fetch_json(url, headers, fetch=fetch)


def get_branch(
    workspace: str,
    slug: str,
    name: str,
    headers: dict[str, str],
    *,
    fetch: HttpFetch = default_fetch,
) -> dict[str, object] | None:
    encoded = quote(name, safe="")
    url = f"{API_ROOT}/repositories/{workspace}/{slug}/refs/branches/{encoded}"
    status, body = fetch(url, headers)
    if status == 404:
        return None
    return _json_payload(status, body)


def ref_target_hash(payload: dict[str, object]) -> str:
    target = payload.get("target")
    if isinstance(target, dict):
        hashed = target.get("hash")
        if isinstance(hashed, str) and hashed.strip():
            return hashed.strip()
    return ""


def create_branch(
    workspace: str,
    slug: str,
    name: str,
    target_hash: str,
    headers: dict[str, str],
    *,
    fetch_post: HttpPost = default_post,
    fetch: HttpFetch = default_fetch,
) -> dict[str, object]:
    url = f"{API_ROOT}/repositories/{workspace}/{slug}/refs/branches"
    post_headers = dict(headers)
    post_headers["Content-Type"] = "application/json"
    payload = {"name": name, "target": {"hash": target_hash}}
    status, body = fetch_post(url, post_headers, json.dumps(payload))
    if status in {400, 409}:
        existing = get_branch(workspace, slug, name, headers, fetch=fetch)
        if existing is not None:
            return existing
    return _json_payload(status, body)


def list_pullrequests(
    workspace: str,
    slug: str,
    headers: dict[str, str],
    *,
    state: str = "OPEN",
    fetch: HttpFetch = default_fetch,
) -> list[dict[str, object]]:
    url: str | None = f"{API_ROOT}/repositories/{workspace}/{slug}/pullrequests?state={quote(state)}&pagelen=50"
    return _paginate_values(url, headers, fetch=fetch)


def find_open_pullrequest(
    workspace: str,
    slug: str,
    source_branch: str,
    headers: dict[str, str],
    *,
    fetch: HttpFetch = default_fetch,
) -> dict[str, object] | None:
    for item in list_pullrequests(workspace, slug, headers, fetch=fetch):
        source = item.get("source")
        if not isinstance(source, dict):
            continue
        branch = source.get("branch")
        if not isinstance(branch, dict):
            continue
        name = branch.get("name")
        if name == source_branch:
            return item
    return None


def get_pullrequest(
    workspace: str,
    slug: str,
    pullrequest: str,
    headers: dict[str, str],
    *,
    fetch: HttpFetch = default_fetch,
) -> dict[str, object]:
    encoded = quote(str(pullrequest).strip(), safe="")
    url = f"{API_ROOT}/repositories/{workspace}/{slug}/pullrequests/{encoded}"
    return fetch_json(url, headers, fetch=fetch)


def pullrequest_html_url(payload: dict[str, object]) -> str:
    links = payload.get("links")
    if isinstance(links, dict):
        html = links.get("html")
        if isinstance(html, dict):
            href = html.get("href")
            if isinstance(href, str) and href.strip():
                return href.strip()
    return ""


def create_pullrequest(
    workspace: str,
    slug: str,
    *,
    title: str,
    description: str,
    source_branch: str,
    destination_branch: str,
    headers: dict[str, str],
    fetch_post: HttpPost = default_post,
    close_source_branch: bool = True,
) -> dict[str, object]:
    url = f"{API_ROOT}/repositories/{workspace}/{slug}/pullrequests"
    payload: dict[str, object] = {
        "title": title,
        "description": description,
        "source": {"branch": {"name": source_branch}},
        "destination": {"branch": {"name": destination_branch}},
        "close_source_branch": close_source_branch,
    }
    return post_json(url, headers, payload, fetch_post=fetch_post)


def pullrequest_id(payload: dict[str, object]) -> str:
    raw = payload.get("id")
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return ""


def pullrequest_source_commit(payload: dict[str, object]) -> str:
    source = payload.get("source")
    if not isinstance(source, dict):
        return ""
    commit = source.get("commit")
    if isinstance(commit, dict):
        hashed = commit.get("hash")
        if isinstance(hashed, str) and hashed.strip():
            return hashed.strip()
    if isinstance(commit, str) and commit.strip():
        return commit.strip()
    return ""


def pullrequest_destination_commit(payload: dict[str, object]) -> str:
    destination = payload.get("destination")
    if not isinstance(destination, dict):
        return ""
    commit = destination.get("commit")
    if isinstance(commit, dict):
        hashed = commit.get("hash")
        if isinstance(hashed, str) and hashed.strip():
            return hashed.strip()
    if isinstance(commit, str) and commit.strip():
        return commit.strip()
    return ""


def pullrequest_destination_branch(payload: dict[str, object]) -> str:
    destination = payload.get("destination")
    if not isinstance(destination, dict):
        return ""
    branch = destination.get("branch")
    if not isinstance(branch, dict):
        return ""
    name = branch.get("name")
    return name.strip() if isinstance(name, str) else ""


def list_pullrequest_diffstat(
    workspace: str,
    slug: str,
    pullrequest: str,
    headers: dict[str, str],
    *,
    fetch: HttpFetch = default_fetch,
) -> list[dict[str, object]]:
    encoded = quote(str(pullrequest).strip(), safe="")
    url: str | None = f"{API_ROOT}/repositories/{workspace}/{slug}/pullrequests/{encoded}/diffstat?pagelen=100"
    return _paginate_values(url, headers, fetch=fetch)


def list_commit_statuses(
    workspace: str,
    slug: str,
    commit: str,
    headers: dict[str, str],
    *,
    fetch: HttpFetch = default_fetch,
) -> list[dict[str, object]]:
    encoded = quote(commit.strip(), safe="")
    url: str | None = f"{API_ROOT}/repositories/{workspace}/{slug}/commit/{encoded}/statuses?pagelen=100"
    return _paginate_values(url, headers, fetch=fetch)


def merge_pullrequest(
    workspace: str,
    slug: str,
    pullrequest: str,
    headers: dict[str, str],
    *,
    fetch_post: HttpPost = default_post,
    close_source_branch: bool = True,
    merge_strategy: str = "merge_commit",
    message: str = "",
) -> dict[str, object]:
    encoded = quote(str(pullrequest).strip(), safe="")
    url = f"{API_ROOT}/repositories/{workspace}/{slug}/pullrequests/{encoded}/merge"
    payload: dict[str, object] = {
        "close_source_branch": close_source_branch,
        "merge_strategy": merge_strategy,
    }
    if message.strip():
        payload["message"] = message.strip()
    return post_json(url, headers, payload, fetch_post=fetch_post)


def _paginate_values(
    url: str | None,
    headers: dict[str, str],
    *,
    fetch: HttpFetch,
) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    current = url
    while current:
        payload = fetch_json(current, headers, fetch=fetch)
        values = payload.get("values")
        if isinstance(values, list):
            items.extend(item for item in values if isinstance(item, dict))
        next_url = payload.get("next")
        current = str(next_url) if isinstance(next_url, str) and next_url else None
    return items


def list_branch_restrictions(
    workspace: str,
    slug: str,
    headers: dict[str, str],
    *,
    fetch: HttpFetch = default_fetch,
) -> list[dict[str, object]]:
    url: str | None = f"{API_ROOT}/repositories/{workspace}/{slug}/branch-restrictions?pagelen=50"
    return _paginate_values(url, headers, fetch=fetch)


def get_branching_model(
    workspace: str,
    slug: str,
    headers: dict[str, str],
    *,
    fetch: HttpFetch = default_fetch,
) -> dict[str, object] | None:
    url = f"{API_ROOT}/repositories/{workspace}/{slug}/branching-model"
    status, body = fetch(url, headers)
    if status == 404:
        return None
    return _json_payload(status, body)


def create_branch_restriction(
    workspace: str,
    slug: str,
    payload: dict[str, object],
    headers: dict[str, str],
    *,
    fetch_post: HttpPost = default_post,
) -> dict[str, object]:
    url = f"{API_ROOT}/repositories/{workspace}/{slug}/branch-restrictions"
    return post_json(url, headers, payload, fetch_post=fetch_post)

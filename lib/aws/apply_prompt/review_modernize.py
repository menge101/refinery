from __future__ import annotations

import json
import re
from typing import Literal, NamedTuple, cast

import boto3

from lib.aws.apply_prompt.bundle import WRITE_SECRET_ID
from lib.aws.apply_prompt.merge_modernize import blocked_diff_paths, diffstat_paths
from lib.aws.apply_prompt.models import DEFAULT_REGION
from lib.aws.apply_prompt.modernize import (
    LOCKFILES,
    _is_test_path,
    _test_file_is_functional,
    node_meets_floor,
    pipeline_minimum_problems,
)
from lib.aws.bitbucket.client import (
    HttpFetch,
    default_fetch,
    get_pullrequest,
    list_pullrequest_diffstat,
    pullrequest_destination_branch,
    pullrequest_destination_commit,
    pullrequest_html_url,
    pullrequest_source_commit,
    read_repository_file,
)
from lib.aws.bitbucket.credentials import (
    ClientSession,
    SecretsClient,
    resolve_write_token,
)

Status = Literal["pass", "fail", "warn", "skip"]
STUCK_LABELS = ("needs-human", "audit-stuck", "tests-red")
_PR_URL = re.compile(
    r"(?:https?://)?(?:www\.)?bitbucket\.org/(?P<workspace>[^/]+)/(?P<slug>[^/]+)/pull-requests/(?P<id>\d+)",
    re.I,
)


class ParsedPullRequest(NamedTuple):
    workspace: str
    slug: str
    pullrequest_id: str


class ReviewCheck(NamedTuple):
    name: str
    status: Status
    detail: str


class ReviewResult(NamedTuple):
    workspace: str
    slug: str
    pullrequest_id: str
    title: str
    url: str
    checks: tuple[ReviewCheck, ...]

    @property
    def ok(self) -> bool:
        return all(check.status != "fail" for check in self.checks)


def parse_pullrequest_url(url: str) -> ParsedPullRequest:
    match = _PR_URL.search(url.strip())
    if match is None:
        raise RuntimeError("expected a Bitbucket pull-request URL (.../workspace/slug/pull-requests/id)")
    return ParsedPullRequest(match.group("workspace"), match.group("slug"), match.group("id"))


def format_review(result: ReviewResult) -> str:
    lines = [f"{result.slug}#{result.pullrequest_id} {result.title}".rstrip(), result.url]
    for check in result.checks:
        lines.append(f"{check.status.upper()} {check.name}: {check.detail}")
    lines.append("RESULT: PASS" if result.ok else "RESULT: FAIL")
    return "\n".join(lines) + "\n"


def review_modernize_pr(
    *,
    url: str,
    token: str = "",
    secret_id: str = "",
    secret_key: str = "",
    region: str = DEFAULT_REGION,
    session: ClientSession | None = None,
    secrets: SecretsClient | None = None,
    fetch: HttpFetch | None = None,
) -> ReviewResult:
    parsed = parse_pullrequest_url(url)
    used_fetch = fetch or default_fetch
    secrets_client = secrets
    if secrets_client is None and not token.strip():
        client_session = session or boto3.Session()
        secrets_client = cast(
            SecretsClient,
            client_session.client("secretsmanager", region_name=region.strip() or DEFAULT_REGION),
        )
    write_token = resolve_write_token(
        token=token,
        secret_id=secret_id.strip() or WRITE_SECRET_ID,
        secret_key=secret_key,
        secrets=secrets_client,
    )
    headers = {"Authorization": f"Bearer {write_token}", "Accept": "application/json"}
    pullrequest = get_pullrequest(parsed.workspace, parsed.slug, parsed.pullrequest_id, headers, fetch=used_fetch)
    source = pullrequest_source_commit(pullrequest)
    dest = pullrequest_destination_commit(pullrequest) or pullrequest_destination_branch(pullrequest)
    if not source:
        raise RuntimeError("pull request is missing a source commit")
    if not dest:
        raise RuntimeError("pull request is missing a destination commit or branch")
    entries = list_pullrequest_diffstat(parsed.workspace, parsed.slug, parsed.pullrequest_id, headers, fetch=used_fetch)
    paths = diffstat_paths(entries)
    title = str(pullrequest.get("title") or "").strip()
    description = str(pullrequest.get("description") or "")
    checks = _score(
        workspace=parsed.workspace,
        slug=parsed.slug,
        headers=headers,
        fetch=used_fetch,
        source=source,
        dest=dest,
        paths=paths,
        title=title,
        description=description,
    )
    return ReviewResult(
        workspace=parsed.workspace,
        slug=parsed.slug,
        pullrequest_id=parsed.pullrequest_id,
        title=title,
        url=pullrequest_html_url(pullrequest) or url.strip(),
        checks=checks,
    )


def _score(
    *,
    workspace: str,
    slug: str,
    headers: dict[str, str],
    fetch: HttpFetch,
    source: str,
    dest: str,
    paths: tuple[str, ...],
    title: str,
    description: str,
) -> tuple[ReviewCheck, ...]:
    source_pkg = _read(workspace, slug, "package.json", source, headers, fetch)
    dest_pipeline = _read(workspace, slug, "bitbucket-pipelines.yml", dest, headers, fetch)
    source_pipeline = _read(workspace, slug, "bitbucket-pipelines.yml", source, headers, fetch)
    return (
        _check_tests(workspace, slug, headers, fetch, source, paths),
        _check_node(source_pkg),
        _check_pipeline(paths, dest_pipeline, source_pipeline),
        _check_lockfile(paths),
        _check_full_job(paths),
        _check_labels(title, description),
        _check_allowlist(paths),
    )


def _check_tests(
    workspace: str,
    slug: str,
    headers: dict[str, str],
    fetch: HttpFetch,
    source: str,
    paths: tuple[str, ...],
) -> ReviewCheck:
    tests = tuple(path for path in paths if _is_test_path(path))
    if not tests:
        return ReviewCheck("functional_tests", "skip", "no test files in the diff")
    hollow: list[str] = []
    functional = 0
    for path in tests:
        body = _read(workspace, slug, path, source, headers, fetch)
        if body is None:
            hollow.append(f"{path} (missing on source)")
            continue
        if _test_file_is_functional(body):
            functional += 1
        else:
            hollow.append(path)
    if hollow:
        return ReviewCheck("functional_tests", "fail", "empty or non-functional tests: " + ", ".join(hollow))
    return ReviewCheck("functional_tests", "pass", f"{functional} functional test file(s)")


def _check_node(package_json: str | None) -> ReviewCheck:
    if package_json is None:
        return ReviewCheck("node_floor", "fail", "package.json missing on the PR branch")
    try:
        payload = json.loads(package_json)
    except json.JSONDecodeError:
        return ReviewCheck("node_floor", "fail", "package.json is not valid JSON")
    if not isinstance(payload, dict):
        return ReviewCheck("node_floor", "fail", "package.json is not an object")
    engines = payload.get("engines")
    node = str(engines.get("node") or "") if isinstance(engines, dict) else ""
    if node_meets_floor(node):
        return ReviewCheck("node_floor", "pass", f"engines.node {node}")
    return ReviewCheck("node_floor", "fail", f"engines.node {node or '(missing)'} is below 22.13")


def _check_pipeline(paths: tuple[str, ...], dest: str | None, source: str | None) -> ReviewCheck:
    if "bitbucket-pipelines.yml" not in paths:
        return ReviewCheck("pipeline_minimum", "skip", "pipeline not in the diff")
    if dest is None:
        return ReviewCheck("pipeline_minimum", "pass", "no destination pipeline to preserve")
    if source is None:
        return ReviewCheck("pipeline_minimum", "fail", "pipeline removed on the PR branch")
    problems = pipeline_minimum_problems(dest, source)
    if problems:
        return ReviewCheck("pipeline_minimum", "fail", "; ".join(problems))
    return ReviewCheck("pipeline_minimum", "pass", "existing steps and pins kept")


def _check_lockfile(paths: tuple[str, ...]) -> ReviewCheck:
    if "package.json" not in paths:
        return ReviewCheck("lockfile", "skip", "package.json not in the diff")
    if any(_is_lockfile(path) for path in paths):
        return ReviewCheck("lockfile", "warn", "lockfile changed; cannot prove npm install vs hand-edit")
    return ReviewCheck("lockfile", "fail", "package.json changed without a lockfile")


def _check_full_job(paths: tuple[str, ...]) -> ReviewCheck:
    tests = any(_is_test_path(path) for path in paths)
    pipeline = "bitbucket-pipelines.yml" in paths
    if tests or pipeline:
        return ReviewCheck("full_job", "pass", "diff includes tests and/or pipeline, not a subset bump")
    return ReviewCheck("full_job", "fail", "no tests or pipeline in the diff (looks like a subset PR)")


def _check_labels(title: str, description: str) -> ReviewCheck:
    haystack = f"{title}\n{description}".lower()
    found = tuple(label for label in STUCK_LABELS if label in haystack)
    if found:
        return ReviewCheck("human_labels", "warn", "stuck labels: " + ", ".join(found))
    return ReviewCheck("human_labels", "skip", "no stuck labels in title or body")


def _check_allowlist(paths: tuple[str, ...]) -> ReviewCheck:
    blocked = blocked_diff_paths(paths)
    if blocked:
        return ReviewCheck("allowlist", "fail", "paths outside allowlist: " + ", ".join(blocked))
    return ReviewCheck("allowlist", "pass", "all changed paths are on the allowlist")


def _read(
    workspace: str,
    slug: str,
    path: str,
    revision: str,
    headers: dict[str, str],
    fetch: HttpFetch,
) -> str | None:
    return read_repository_file(workspace, slug, path, revision=revision, headers=headers, fetch=fetch)


def _is_lockfile(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name in LOCKFILES


__all__ = [
    "ParsedPullRequest",
    "ReviewCheck",
    "ReviewResult",
    "format_review",
    "parse_pullrequest_url",
    "review_modernize_pr",
]

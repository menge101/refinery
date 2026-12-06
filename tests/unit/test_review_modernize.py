from __future__ import annotations

import json

import invoke
import pytest

from lib.aws.apply_prompt.modernize import (
    _is_test_path,
    _semgrep_broadened,
    _step_names,
    _stripped_digests,
)
from lib.aws.apply_prompt.review_modernize import (
    ReviewCheck,
    ReviewResult,
    _is_lockfile,
    format_review,
    parse_pullrequest_url,
    review_modernize_pr,
)
from lib.aws.bitbucket.client import (
    get_pullrequest,
    pullrequest_destination_branch,
    pullrequest_destination_commit,
)
import tasks.bitbucket.review_modernize_pr as review_task_module

URL = "https://bitbucket.org/mavenmachines/config/pull-requests/14"
SRC = "srcsha"
DEST = "destsha"
FUNCTIONAL = "const {resolve} = require('../src/index');\ntest('resolve', () => { expect(resolve()).toBe(1); });\n"
HOLLOW = "test('resolve', () => { // Mock and test });\n"
PACKAGE_OK = json.dumps({"name": "config", "engines": {"node": ">=22.13.0"}})
DEST_PIPELINE = """image: node:22-bookworm@sha256:abcdef123456
pipelines:
  default:
    - step:
        name: Node 14
        image: node:14
        script:
          - echo node14
    - step:
        name: Semgrep
        script:
          - semgrep scan --config p/javascript src/
    - step:
        name: Gitleaks
        script:
          - git-leaks detect
    - step:
        name: Trufflehog
        script:
          - trufflehog filesystem .
"""
SOURCE_PIPELINE = DEST_PIPELINE


class FakeSecrets:
    def get_secret_value(self, **kwargs: object) -> dict:
        return {"SecretString": "sm-token"}


class FakeSession:
    def client(self, *args: object, **kwargs: object) -> object:
        return FakeSecrets()


class ReviewFetch:
    def __init__(
        self,
        *,
        pr: dict[str, object] | None = None,
        diffstat: list[dict[str, object]] | None = None,
        files: dict[str, str | None] | None = None,
    ) -> None:
        self.pr = pr if pr is not None else _pr()
        self.diffstat = diffstat if diffstat is not None else _diffstat()
        self.files = files if files is not None else _files()
        self.urls: list[str] = []

    def __call__(self, url: str, headers: dict[str, str], /) -> tuple[int, str]:
        self.urls.append(url)
        if "/diffstat" in url:
            return 200, json.dumps({"values": self.diffstat, "next": None})
        if "/src/" in url:
            suffix = url.split("/src/", 1)[1]
            if suffix not in self.files:
                return 404, ""
            body = self.files[suffix]
            if body is None:
                return 404, ""
            return 200, body
        if "/pullrequests/" in url:
            return 200, json.dumps(self.pr)
        return 404, ""


def _pr(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": 14,
        "title": "chore: modernize config",
        "description": "full modernization",
        "source": {"commit": {"hash": SRC}},
        "destination": {"commit": {"hash": DEST}, "branch": {"name": "master"}},
        "links": {"html": {"href": URL}},
    }
    payload.update(overrides)
    return payload


def _diffstat(*paths: str) -> list[dict[str, object]]:
    chosen = paths or ("package.json", "package-lock.json", "bitbucket-pipelines.yml", "tests/index.test.js")
    return [{"new": {"path": path}} for path in chosen]


def _files(
    *,
    source_pkg: str | None = PACKAGE_OK,
    source_pipeline: str | None = SOURCE_PIPELINE,
    dest_pipeline: str | None = DEST_PIPELINE,
    tests: dict[str, str | None] | None = None,
) -> dict[str, str | None]:
    mapping: dict[str, str | None] = {
        f"{SRC}/package.json": source_pkg,
        f"{SRC}/bitbucket-pipelines.yml": source_pipeline,
        f"{DEST}/bitbucket-pipelines.yml": dest_pipeline,
        f"{SRC}/tests/index.test.js": FUNCTIONAL if tests is None else None,
    }
    if tests is None:
        mapping[f"{SRC}/tests/index.test.js"] = FUNCTIONAL
    else:
        for path, body in tests.items():
            mapping[f"{SRC}/{path}"] = body
    return mapping


def _review(*, fetch: ReviewFetch | None = None) -> ReviewResult:
    return review_modernize_pr(url=URL, token="tok", fetch=fetch or ReviewFetch())


def _status(result: ReviewResult, name: str) -> ReviewCheck:
    return next(check for check in result.checks if check.name == name)


def test_parse_and_client_helpers() -> None:
    parsed = parse_pullrequest_url("https://www.bitbucket.org/mavenmachines/config/pull-requests/14")
    assert parsed == ("mavenmachines", "config", "14")
    assert parse_pullrequest_url("bitbucket.org/ws/slug/pull-requests/9").slug == "slug"
    with pytest.raises(RuntimeError, match="pull-request URL"):
        parse_pullrequest_url("https://example.com/not-a-pr")
    assert pullrequest_destination_commit({"destination": {"commit": {"hash": "abc"}}}) == "abc"
    assert pullrequest_destination_commit({"destination": {"commit": "abc"}}) == "abc"
    assert pullrequest_destination_commit({"destination": {"commit": {"hash": 1}}}) == ""
    assert pullrequest_destination_commit({"destination": {"commit": {"hash": "  "}}}) == ""
    assert pullrequest_destination_commit({"destination": {"commit": ""}}) == ""
    assert pullrequest_destination_commit({"destination": {}}) == ""
    assert pullrequest_destination_commit({}) == ""
    assert pullrequest_destination_branch({"destination": {"branch": {"name": " master "}}}) == "master"
    assert pullrequest_destination_branch({"destination": {"branch": {"name": 1}}}) == ""
    assert pullrequest_destination_branch({"destination": {"branch": "master"}}) == ""
    assert pullrequest_destination_branch({}) == ""
    fetch = ReviewFetch()
    payload = get_pullrequest("mavenmachines", "config", "14", {"Authorization": "Bearer t"}, fetch=fetch)
    assert payload["id"] == 14
    assert any(url.endswith("/pullrequests/14") for url in fetch.urls)


def test_path_and_pipeline_helpers() -> None:
    assert _is_test_path("tests/a.test.js")
    assert _is_test_path("test/a.test.ts")
    assert _is_test_path("__tests__/a.js")
    assert _is_test_path("lib/foo.test.ts")
    assert _is_test_path("lib/foo.test.js")
    assert _is_test_path("lib/foo.test.tsx")
    assert _is_test_path("lib/foo.spec.ts")
    assert _is_test_path("lib/foo.spec.js")
    assert not _is_test_path("src/index.js")
    assert _is_lockfile("package-lock.json")
    assert _is_lockfile("nested/yarn.lock")
    assert not _is_lockfile("package.json")
    dest = "image: node:22-bookworm@sha256:abc\nimage: python:3@sha256:def\nimage: gone@sha256:fff\n"
    source = "image: node:22-bookworm@sha256:abc\nimage: python:3\n"
    assert _stripped_digests(dest, source) == ("python:3",)
    dest_cmd = "script:\n  - semgrep scan --config p/javascript src/\n"
    source_dot = "script:\n  - semgrep scan --config p/javascript .\n"
    assert _semgrep_broadened(dest_cmd, source_dot) is True
    assert _semgrep_broadened(source_dot, source_dot) is False
    assert _semgrep_broadened(dest_cmd, dest_cmd) is False
    assert "Node 14" in _step_names("    name: Node 14\n    name: 'Semgrep'\n")


def test_happy_path_warns_lockfile_and_passes() -> None:
    result = _review()
    assert result.ok is True
    assert result.workspace == "mavenmachines"
    assert result.slug == "config"
    assert result.pullrequest_id == "14"
    assert _status(result, "functional_tests").status == "pass"
    assert _status(result, "node_floor").status == "pass"
    assert _status(result, "pipeline_minimum").status == "pass"
    assert _status(result, "lockfile").status == "warn"
    assert _status(result, "full_job").status == "pass"
    assert _status(result, "human_labels").status == "skip"
    assert _status(result, "allowlist").status == "pass"
    rendered = format_review(result)
    assert "RESULT: PASS" in rendered
    assert "WARN lockfile" in rendered


def test_review_reads_secret_and_destination_branch(mocker) -> None:
    session = FakeSession()
    patched = mocker.patch("lib.aws.apply_prompt.review_modernize.boto3.Session", return_value=session)
    pr = _pr(destination={"commit": {}, "branch": {"name": "master"}}, links={})
    files = _files()
    files["master/bitbucket-pipelines.yml"] = DEST_PIPELINE
    fetch = ReviewFetch(pr=pr, files=files)
    result = review_modernize_pr(url=URL, region="", secret_id="", fetch=fetch)
    assert result.url == URL
    assert result.ok is True
    patched.assert_called_once()


def test_review_missing_commits() -> None:
    with pytest.raises(RuntimeError, match="source commit"):
        review_modernize_pr(url=URL, token="t", fetch=ReviewFetch(pr=_pr(source={})))
    with pytest.raises(RuntimeError, match="destination commit"):
        review_modernize_pr(url=URL, token="t", fetch=ReviewFetch(pr=_pr(destination={})))


def test_check_failures() -> None:
    hollow = _review(
        fetch=ReviewFetch(
            diffstat=_diffstat("tests/index.test.js", "bitbucket-pipelines.yml"),
            files=_files(tests={"tests/index.test.js": HOLLOW}),
        )
    )
    assert _status(hollow, "functional_tests").status == "fail"
    assert hollow.ok is False
    assert "RESULT: FAIL" in format_review(hollow)

    missing_test = _review(
        fetch=ReviewFetch(
            diffstat=_diffstat("tests/missing.test.js"),
            files=_files(tests={"tests/missing.test.js": None}),
        )
    )
    assert "missing on source" in _status(missing_test, "functional_tests").detail

    no_tests = _review(fetch=ReviewFetch(diffstat=_diffstat("package.json", "package-lock.json")))
    assert _status(no_tests, "functional_tests").status == "skip"
    assert _status(no_tests, "pipeline_minimum").status == "skip"
    assert _status(no_tests, "full_job").status == "fail"

    assert _status(_review(fetch=ReviewFetch(files=_files(source_pkg=None))), "node_floor").status == "fail"
    assert _status(_review(fetch=ReviewFetch(files=_files(source_pkg="{"))), "node_floor").status == "fail"
    assert _status(_review(fetch=ReviewFetch(files=_files(source_pkg="[]"))), "node_floor").status == "fail"
    missing_engine = _review(fetch=ReviewFetch(files=_files(source_pkg=json.dumps({"name": "x"}))))
    assert _status(missing_engine, "node_floor").status == "fail"
    old_node = _review(fetch=ReviewFetch(files=_files(source_pkg=json.dumps({"engines": {"node": "18"}}))))
    assert _status(old_node, "node_floor").status == "fail"
    engines_str = _review(fetch=ReviewFetch(files=_files(source_pkg=json.dumps({"engines": "node"}))))
    assert _status(engines_str, "node_floor").status == "fail"
    empty_title = _review(fetch=ReviewFetch(pr=_pr(title="")))
    assert empty_title.title == ""

    no_pkg = _review(fetch=ReviewFetch(diffstat=_diffstat("tests/index.test.js")))
    assert _status(no_pkg, "lockfile").status == "skip"

    no_lock = _review(fetch=ReviewFetch(diffstat=_diffstat("package.json", "tests/index.test.js")))
    assert _status(no_lock, "lockfile").status == "fail"

    blocked = _review(fetch=ReviewFetch(diffstat=_diffstat("src/index.js", "tests/index.test.js")))
    assert _status(blocked, "allowlist").status == "fail"

    labels = _review(fetch=ReviewFetch(pr=_pr(title="needs-human", description="audit-stuck and tests-red")))
    assert _status(labels, "human_labels").status == "warn"
    assert "needs-human" in _status(labels, "human_labels").detail


def test_pipeline_checks() -> None:
    dest_only = _review(
        fetch=ReviewFetch(
            diffstat=_diffstat("bitbucket-pipelines.yml", "tests/index.test.js"),
            files=_files(dest_pipeline=None),
        )
    )
    assert _status(dest_only, "pipeline_minimum").status == "pass"

    removed = _review(
        fetch=ReviewFetch(
            diffstat=_diffstat("bitbucket-pipelines.yml", "tests/index.test.js"),
            files=_files(source_pipeline=None),
        )
    )
    assert _status(removed, "pipeline_minimum").status == "fail"
    assert "removed" in _status(removed, "pipeline_minimum").detail

    bad_source = (
        "image: node:22-bookworm\n"
        "pipelines:\n"
        "  default:\n"
        "    - step:\n"
        "        name: Semgrep\n"
        "        script:\n"
        "          - semgrep scan --config p/javascript .\n"
    )
    broken = _review(
        fetch=ReviewFetch(
            diffstat=_diffstat("bitbucket-pipelines.yml", "tests/index.test.js"),
            files=_files(source_pipeline=bad_source),
        )
    )
    detail = _status(broken, "pipeline_minimum").detail
    assert _status(broken, "pipeline_minimum").status == "fail"
    assert "stripped digest" in detail
    assert "semgrep" in detail
    assert "dropped scanners" in detail
    assert "removed steps" in detail
    assert "Node 14" in detail


def test_invoke_task(mocker, capsys) -> None:
    from tasks import ns

    assert "review-modernize-pr" in ns.collections["bitbucket"].tasks
    passing = ReviewResult(
        workspace="mavenmachines",
        slug="config",
        pullrequest_id="14",
        title="ok",
        url=URL,
        checks=(ReviewCheck("lockfile", "warn", "cannot prove"),),
    )
    run = mocker.patch("tasks.bitbucket.review_modernize_pr.review_modernize_pr", return_value=passing)
    assert review_task_module.review_modernize_pr_task(invoke.Context(), url=URL) is True
    run.assert_called_once()
    assert "RESULT: PASS" in capsys.readouterr().out
    run.return_value = ReviewResult(
        workspace="mavenmachines",
        slug="config",
        pullrequest_id="14",
        title="bad",
        url=URL,
        checks=(ReviewCheck("node_floor", "fail", "too old"),),
    )
    assert review_task_module.review_modernize_pr_task(invoke.Context(), url=URL) is False
    assert "RESULT: FAIL" in capsys.readouterr().out
    run.side_effect = RuntimeError("nope")
    assert review_task_module.review_modernize_pr_task(invoke.Context(), url=URL) is False
    assert "Review modernize PR failed: nope" in capsys.readouterr().out

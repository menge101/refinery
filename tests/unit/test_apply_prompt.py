from __future__ import annotations

import json
import subprocess
from pathlib import Path

import invoke
import pytest
from botocore.exceptions import ClientError

from lib.aws.apply_prompt.bedrock import _converse_error, generate_proposal, message_text
from lib.aws.apply_prompt.bundle import SKILL_BRANCH_PROTECTION, WRITE_SECRET_ID
from lib.aws.apply_prompt.enqueue import (
    JOBS_TOPIC_OUTPUT,
    RUNS_BUCKET_NAME,
    STACK_NAME,
    TOPIC_ARN_ENV,
    enqueue,
    jobs_topic_arn,
)
from lib.aws.apply_prompt.execute import _process_repo, execute, process_one
from lib.aws.apply_prompt.models import (
    CLASSIFY_MAX_TOKENS,
    EDIT_MAX_TOKENS,
    apply_branch_name,
    inventory_stem,
    normalize_repo_path,
    resolve_mode,
    split_repo_paths,
)
from lib.aws.apply_prompt.prompt import (
    build_user_message,
    load_context_files,
    load_text_file,
    parse_model_json,
    proposal_from_payload,
)
from lib.aws.apply_prompt.report import write_classify_outputs
from lib.aws.apply_prompt.targets import resolve_slugs, slugs_from_repos_file
from lib.aws.bitbucket.client import HttpFetch, HttpPost
import tasks.bitbucket.apply_prompt as apply_prompt_module


PIPELINE = "image: node\npipelines:\n  default: []\n"
PROPOSAL = json.dumps(
    {
        "files": {"bitbucket-pipelines.yml": "image: node\npipelines:\n  default:\n    - step: {}\n"},
        "title": "ci: add steps",
        "commit_message": "Add standard steps",
        "body": "Adds the standard pipeline steps.",
    }
)


def _done(code: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=stdout, stderr=stderr)


def _error() -> ClientError:
    return ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "Converse")


class FakeSecrets:
    def __init__(self, value: str = "sm-token") -> None:
        self.value = value
        self.calls: list[str] = []

    def get_secret_value(self, **kwargs: object) -> dict:
        self.calls.append(str(kwargs.get("SecretId") or ""))
        return {"SecretString": self.value}


class FakeBedrock:
    def __init__(
        self,
        text: str = PROPOSAL,
        error: Exception | None = None,
        payload: object | None = None,
        texts: list[str] | None = None,
    ) -> None:
        self.text = text
        self.error = error
        self.payload = payload
        self.texts = texts
        self.calls: list[dict[str, object]] = []

    def converse(self, **kwargs: object) -> dict:
        if self.error is not None:
            raise self.error
        self.calls.append(dict(kwargs))
        if self.payload is not None:
            if not isinstance(self.payload, dict):
                raise TypeError("payload")
            return self.payload
        text = self.texts[len(self.calls) - 1] if self.texts is not None else self.text
        return {"output": {"message": {"content": [{"text": text}]}}}


class FakeSession:
    def __init__(self, secrets: FakeSecrets | None = None, bedrock: FakeBedrock | None = None) -> None:
        self.secrets = secrets or FakeSecrets()
        self.bedrock = bedrock or FakeBedrock()
        self.names: list[str] = []

    def client(self, *args: object, **kwargs: object) -> object:
        name = str(args[0]) if args else ""
        self.names.append(name)
        if name == "bedrock-runtime":
            return self.bedrock
        return self.secrets


class FakeRunner:
    def __init__(self, files: dict[str, str] | None = None, *, fail: str = "", status: str = " M file\n") -> None:
        self.files = files or {}
        self.fail = fail
        self.status = status
        self.calls: list[list[str]] = []

    def __call__(self, *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raw = args[0] if args else kwargs.get("args")
        cmd = [str(item) for item in raw] if isinstance(raw, list) else []
        self.calls.append(cmd)
        joined = " ".join(cmd)
        if self.fail and self.fail in joined:
            return _done(1, stderr="boom")
        if "clone" in cmd:
            dest = Path(cmd[-1])
            dest.mkdir(parents=True, exist_ok=True)
            for relative, content in self.files.items():
                path = dest / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            return _done()
        if "status" in cmd:
            return _done(0, stdout=self.status)
        return _done()


class FakeFetch:
    def __init__(
        self,
        *,
        slug: str = "my-service",
        pipeline: str | None = PIPELINE,
        prs: list[dict[str, object]] | None = None,
        listed: list[str] | None = None,
        default_hash: bool = True,
    ) -> None:
        self.slug = slug
        self.pipeline = pipeline
        self.prs = prs if prs is not None else []
        self.listed = listed
        self.default_hash = default_hash

    def __call__(self, url: str, headers: dict[str, str], /) -> tuple[int, str]:
        assert headers.get("Authorization", "").startswith("Bearer ")
        if "/pullrequests" in url:
            return 200, json.dumps({"values": self.prs})
        if "/src/" in url:
            if "bitbucket-pipelines.yml" in url:
                if self.pipeline is None:
                    return 404, ""
                return 200, self.pipeline
            return 404, ""
        if "/refs/branches/" in url:
            if url.endswith("/master"):
                if not self.default_hash:
                    return 404, ""
                return 200, json.dumps({"name": "master", "target": {"hash": "abc123"}})
            return 200, json.dumps({"name": "chore/apply-add-steps"})
        if "pagelen=100" in url:
            names = self.listed if self.listed is not None else [self.slug, ""]
            return 200, json.dumps({"values": [{"slug": name} for name in names], "next": None})
        if "/repositories/" in url:
            return 200, json.dumps({"mainbranch": {"name": "master"}, "slug": self.slug})
        return 200, "{}"


def _fetch(
    *,
    slug: str = "my-service",
    pipeline: str | None = PIPELINE,
    prs: list[dict[str, object]] | None = None,
    listed: list[str] | None = None,
    default_hash: bool = True,
) -> HttpFetch:
    return FakeFetch(slug=slug, pipeline=pipeline, prs=prs, listed=listed, default_hash=default_hash)


class FakePost:
    def __call__(self, url: str, headers: dict[str, str], body: str, /) -> tuple[int, str]:
        if url.endswith("/refs/branches"):
            return 201, json.dumps({"name": "chore/apply-add-steps"})
        if url.endswith("/pullrequests"):
            return 201, json.dumps({"links": {"html": {"href": "https://bitbucket.org/pr/9"}}})
        return 201, "{}"


def _post() -> HttpPost:
    return FakePost()


def _prompt(tmp_path: Path, name: str = "add-steps.txt", text: str = "Add the standard pipeline steps.\n") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_models_prompt_and_targets(tmp_path: Path) -> None:
    assert resolve_mode(preview=False, apply=False) == "plan"
    assert resolve_mode(preview=True, apply=False) == "preview"
    assert resolve_mode(preview=False, apply=True) == "apply"
    assert resolve_mode(classify_only=True) == "classify"
    with pytest.raises(ValueError, match="only one"):
        resolve_mode(preview=True, apply=True)
    with pytest.raises(ValueError, match="only one"):
        resolve_mode(apply=True, classify_only=True)
    with pytest.raises(ValueError, match="only one"):
        resolve_mode(preview=True, classify_only=True)
    prompt = _prompt(tmp_path)
    assert apply_branch_name(prompt) == "chore/apply-add-steps"
    assert inventory_stem(prompt) == "add-steps"
    assert apply_branch_name(prompt, " custom/branch ") == "custom/branch"
    weird = tmp_path / "...txt"
    weird.write_text("x", encoding="utf-8")
    assert apply_branch_name(weird).startswith("chore/apply-")
    assert inventory_stem(weird) == "txt"
    blank = tmp_path / "---"
    blank.write_text("x", encoding="utf-8")
    assert inventory_stem(blank) == "prompt"
    assert split_repo_paths(" bitbucket-pipelines.yml , other.yml ") == (
        "bitbucket-pipelines.yml",
        "other.yml",
    )
    with pytest.raises(ValueError, match="--files is required"):
        split_repo_paths(" , ")
    with pytest.raises(ValueError, match="invalid repository path"):
        normalize_repo_path("../secret")
    with pytest.raises(ValueError, match="invalid repository path"):
        normalize_repo_path("/abs.yml")

    with pytest.raises(RuntimeError, match="prompt is missing"):
        load_text_file(tmp_path / "nope.txt", label="prompt")
    huge = tmp_path / "huge.txt"
    huge.write_bytes(b"a" * 20)
    with pytest.raises(RuntimeError, match="larger than"):
        load_text_file(huge, label="prompt", max_bytes=5)
    binary = tmp_path / "bin.txt"
    binary.write_bytes(b"a\x00b")
    with pytest.raises(RuntimeError, match="binary"):
        load_text_file(binary, label="prompt")
    ctx = tmp_path / "steps.yml"
    ctx.write_text("step: {}\n", encoding="utf-8")
    loaded = load_context_files(str(ctx))
    assert loaded[0][0] == "steps.yml"
    message = build_user_message(
        prompt="Do it",
        context=loaded,
        repository="mavenmachines/my-service",
        files={"bitbucket-pipelines.yml": PIPELINE, "missing.yml": None},
    )
    assert "(missing)" in message
    assert "Local context" in message
    assert parse_model_json('```json\n{"files": {}}\n```') == {"files": {}}
    assert parse_model_json('prefix {"files": {"a.yml": "x"}} trailing') == {"files": {"a.yml": "x"}}
    assert parse_model_json('thinking {not json} {"ok": true}') == {"ok": True}
    with pytest.raises(RuntimeError, match="not valid JSON"):
        parse_model_json("{")
    with pytest.raises(RuntimeError, match="must be an object"):
        parse_model_json("[]")
    empty = proposal_from_payload(
        {"files": None, "title": "", "commit_message": 1, "body": None},
        allowed=("bitbucket-pipelines.yml",),
        fallback_title="fallback",
    )
    assert empty.files == {}
    assert empty.include is True
    assert empty.title == empty.commit == empty.body == "fallback"
    skipped = proposal_from_payload(
        {
            "include": False,
            "label": "skip",
            "reason": "not ecs",
            "files": {"other.yml": "x"},
        },
        allowed=("a.yml",),
        fallback_title="t",
    )
    assert skipped.include is False
    assert skipped.files == {}
    assert skipped.label == "skip"
    assert skipped.reason == "not ecs"
    for raw, expected in (
        (True, True),
        (False, False),
        ("true", True),
        ("yes", True),
        ("1", True),
        ("include", True),
        ("false", False),
        ("no", False),
        ("0", False),
        ("skip", False),
        ("exclude", False),
    ):
        parsed = proposal_from_payload({"include": raw}, allowed=("a.yml",), fallback_title="t")
        assert parsed.include is expected
    with pytest.raises(RuntimeError, match="include must be a boolean"):
        proposal_from_payload({"include": "maybe"}, allowed=("a.yml",), fallback_title="t")
    with pytest.raises(RuntimeError, match="include must be a boolean"):
        proposal_from_payload({"include": 2}, allowed=("a.yml",), fallback_title="t")
    with pytest.raises(RuntimeError, match="include must be a boolean"):
        proposal_from_payload({"include": ""}, allowed=("a.yml",), fallback_title="t")
    with pytest.raises(RuntimeError, match="files must be an object"):
        proposal_from_payload({"files": []}, allowed=("a.yml",), fallback_title="t")
    with pytest.raises(RuntimeError, match="outside --files"):
        proposal_from_payload({"files": {"other.yml": "x"}}, allowed=("a.yml",), fallback_title="t")
    ignored = proposal_from_payload(
        {"files": {"other.yml": "x", "a.yml": "ok"}},
        allowed=("a.yml",),
        fallback_title="t",
        unknown_paths="ignore",
    )
    assert ignored.files == {"a.yml": "ok"}
    with pytest.raises(RuntimeError, match="must be a string"):
        proposal_from_payload({"files": {"a.yml": 1}}, allowed=("a.yml",), fallback_title="t")
    with pytest.raises(RuntimeError, match="are binary"):
        proposal_from_payload({"files": {"a.yml": "a\x00b"}}, allowed=("a.yml",), fallback_title="t")

    missing_repos = tmp_path / "missing-repos.txt"
    with pytest.raises(RuntimeError, match="repos file is missing"):
        slugs_from_repos_file(missing_repos)
    repos_file = tmp_path / "repos.txt"
    repos_file.write_text("# comment\n\nalpha\nbeta extra\n", encoding="utf-8")
    assert slugs_from_repos_file(repos_file) == ("alpha", "beta")
    with pytest.raises(RuntimeError, match="pass --repos"):
        resolve_slugs()
    with pytest.raises(RuntimeError, match="requires Bitbucket"):
        resolve_slugs(all_repos=True)
    combined = resolve_slugs(repos="alpha,beta", repos_file=repos_file, limit=2)
    assert combined == ("alpha", "beta")


def test_bedrock_message_parsing() -> None:
    with pytest.raises(RuntimeError, match="missing output"):
        message_text({})
    with pytest.raises(RuntimeError, match="missing message"):
        message_text({"output": {}})
    with pytest.raises(RuntimeError, match="missing content"):
        message_text({"output": {"message": {}}})
    with pytest.raises(RuntimeError, match="missing content"):
        message_text({"output": {"message": {"content": "nope"}}})
    with pytest.raises(RuntimeError, match="has no text"):
        message_text({"output": {"message": {"content": [{"text": ""}]}}})
    assert message_text({"output": {"message": {"content": [{"text": "a"}, "x", {"text": "b"}]}}}) == "ab"
    assert (
        message_text(
            {
                "output": {
                    "message": {
                        "content": [
                            {"reasoningContent": {"text": "think"}},
                            {"type": "reasoning", "text": "nope"},
                            {"text": '{"files": {}}'},
                        ]
                    }
                }
            }
        )
        == '{"files": {}}'
    )
    with pytest.raises(RuntimeError, match="converse failed"):
        generate_proposal(FakeBedrock(error=_error()), user_message="u", allowed=("a.yml",), fallback_title="t")
    assert "AccessDenied" in _converse_error(_error())
    assert _converse_error(RuntimeError("plain")) == "plain"

    class Shaped(Exception):
        def __init__(self, response: object) -> None:
            super().__init__("shaped")
            self.response = response

    assert _converse_error(Shaped({"Error": "nope"})) == "shaped"
    assert _converse_error(Shaped({"Error": {"Code": "X"}})) == "X"
    assert _converse_error(Shaped({"Error": {"Message": "m"}})) == "m"
    assert _converse_error(Shaped({"Error": {}})) == "shaped"

    class BadBedrock:
        def converse(self, **kwargs: object) -> object:
            return "nope"

    with pytest.raises(RuntimeError, match="unexpected result"):
        generate_proposal(
            BadBedrock(),
            user_message="u",
            allowed=("a.yml",),
            fallback_title="t",
        )
    proposal = generate_proposal(
        FakeBedrock(text=PROPOSAL),
        user_message="u",
        allowed=("bitbucket-pipelines.yml",),
        fallback_title="t",
        model_id="",
    )
    assert proposal.title == "ci: add steps"
    assert proposal.include is True
    assert "default:" in proposal.files["bitbucket-pipelines.yml"]


def test_process_one_plan_and_failures(tmp_path: Path) -> None:
    planned = process_one(
        slug="my-service",
        mode="plan",
        prompt="Add steps.",
        files="bitbucket-pipelines.yml",
        token="tok",
        fetch=_fetch(),
        fetch_post=_post(),
    )
    assert planned["status"] == "planned"
    assert planned["slug"] == "my-service"
    previewed = process_one(
        slug="my-service",
        mode="preview",
        prompt="Add steps.",
        files="bitbucket-pipelines.yml",
        token="tok",
        fetch=_fetch(),
        fetch_post=_post(),
        session=FakeSession(),
        work_root=tmp_path / "one-preview",
        persist=True,
    )
    assert previewed["status"] == "previewed"
    missing_files = process_one(slug="my-service", prompt="Add steps.", token="tok")
    assert missing_files["status"] == "failed"
    assert "--files is required" in missing_files["detail"]
    bad_mode = process_one(slug="my-service", mode="nope", files="bitbucket-pipelines.yml", token="tok")
    assert bad_mode["status"] == "failed"
    unknown = process_one(
        slug="my-service",
        skill_id="nope",
        token="tok",
        fetch=_fetch(),
        fetch_post=_post(),
    )
    assert unknown["status"] == "failed"
    assert "unknown apply-prompt skill" in unknown["detail"]


def test_execute_plan_preview_apply(tmp_path: Path, capsys, mocker) -> None:
    prompt = _prompt(tmp_path)
    ctx = tmp_path / "steps.yml"
    ctx.write_text("script: echo hi\n", encoding="utf-8")
    work = tmp_path / "work"
    messages: list[str] = []
    planned = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        context=str(ctx),
        repos="my-service",
        token="tok",
        account="user@example.com",
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
        report=messages.append,
    )
    assert planned["mode"] == "plan"
    assert planned["outcomes"][0]["status"] == "planned"
    assert "1 present, 0 missing" in planned["outcomes"][0]["detail"]
    assert messages[0].startswith("plan:")

    silent = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        token="tok",
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
    )
    assert silent["planned"] == 1

    execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        token="tok",
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=True,
    )
    assert "plan:" in capsys.readouterr().out

    previewed = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        context=str(ctx),
        repos="my-service",
        preview=True,
        work_dir=work,
        token="tok",
        account="user@example.com",
        bedrock=FakeBedrock(),
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
    )
    assert previewed["outcomes"][0]["status"] == "previewed"
    assert previewed["outcomes"][0]["include"] == "true"
    assert (work / "my-service" / "bitbucket-pipelines.yml").is_file()
    assert (work / "my-service" / "INCLUDE.txt").read_text(encoding="utf-8") == "true\n"
    assert "ci: add steps" in (work / "my-service" / "PR_TITLE.txt").read_text(encoding="utf-8")

    ephemeral = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        preview=True,
        token="tok",
        bedrock=FakeBedrock(),
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
    )
    assert ephemeral["outcomes"][0]["status"] == "previewed"

    applied = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        apply=True,
        work_dir=tmp_path / "apply-work",
        token="tok",
        account="user@example.com",
        bedrock=FakeBedrock(),
        runner=FakeRunner({"bitbucket-pipelines.yml": PIPELINE}),
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=True,
    )
    assert applied["applied"] == 1
    assert applied["pull_requests"] == ["https://bitbucket.org/pr/9"]
    assert "https://bitbucket.org/pr/9" in capsys.readouterr().out


def test_execute_skips_failures_and_clients(tmp_path: Path, mocker) -> None:
    prompt = _prompt(tmp_path)
    existing: list[dict[str, object]] = [
        {
            "source": {"branch": {"name": "chore/apply-add-steps"}},
            "links": {"html": {"href": "https://bitbucket.org/pr/existing"}},
        }
    ]
    skipped = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        apply=True,
        token="tok",
        bedrock=FakeBedrock(),
        fetch=_fetch(prs=existing),
        fetch_post=_post(),
        verbose=False,
    )
    assert skipped["skipped"] == 1
    assert skipped["outcomes"][0]["pull_request"] == "https://bitbucket.org/pr/existing"

    same = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        apply=True,
        token="tok",
        bedrock=FakeBedrock(text=json.dumps({"files": {"bitbucket-pipelines.yml": PIPELINE}})),
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
    )
    assert same["outcomes"][0]["detail"] == "no file changes"

    missing = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        token="tok",
        fetch=_fetch(pipeline=None),
        fetch_post=_post(),
        verbose=False,
    )
    assert "1 missing" in missing["outcomes"][0]["detail"]

    failed = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        apply=True,
        work_dir=tmp_path / "fail-work",
        token="tok",
        bedrock=FakeBedrock(),
        runner=FakeRunner(fail="clone"),
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
    )
    assert failed["failed"] == 1

    no_commit = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        apply=True,
        work_dir=tmp_path / "no-commit",
        token="tok",
        bedrock=FakeBedrock(),
        runner=FakeRunner({"bitbucket-pipelines.yml": PIPELINE}, status=""),
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
    )
    assert no_commit["outcomes"][0]["status"] == "skipped"

    listed = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        all_repos=True,
        limit=1,
        token="tok",
        fetch=_fetch(listed=["", "keep-me", "drop-me"]),
        fetch_post=_post(),
        verbose=False,
    )
    assert listed["outcomes"][0]["slug"] == "keep-me"

    oversized = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        token="tok",
        max_file_bytes=4,
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
    )
    assert oversized["failed"] == 1

    with pytest.raises(ValueError, match="only one"):
        execute(
            prompt=str(prompt),
            files="bitbucket-pipelines.yml",
            repos="my-service",
            preview=True,
            apply=True,
            token="tok",
        )
    with pytest.raises(ValueError, match="only one"):
        execute(
            prompt=str(prompt),
            files="bitbucket-pipelines.yml",
            repos="my-service",
            classify_only=True,
            apply=True,
            token="tok",
        )

    mocker.patch.dict("os.environ", {"BITBUCKET_API_TOKEN": ""}, clear=False)
    session = FakeSession()
    execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        apply=True,
        work_dir=tmp_path / "session-work",
        account="user@example.com",
        session=session,
        region="",
        runner=FakeRunner({"bitbucket-pipelines.yml": PIPELINE}, status=""),
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
    )
    assert "secretsmanager" in session.names
    assert "bedrock-runtime" in session.names
    assert session.secrets.calls == [WRITE_SECRET_ID]

    mocker.patch("lib.aws.apply_prompt.execute.boto3.Session", return_value=FakeSession())
    mocker.patch("lib.aws.apply_prompt.execute.subprocess.run", FakeRunner(status=""))
    execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        apply=True,
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
    )

    no_hash = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        apply=True,
        work_dir=tmp_path / "no-hash",
        token="tok",
        bedrock=FakeBedrock(),
        runner=FakeRunner({"bitbucket-pipelines.yml": PIPELINE}),
        fetch=_fetch(default_hash=False),
        fetch_post=_post(),
        verbose=False,
    )
    assert no_hash["applied"] == 1

    unnamed = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        apply=True,
        work_dir=tmp_path / "unnamed",
        token="tok",
        bedrock=FakeBedrock(),
        runner=FakeRunner({"bitbucket-pipelines.yml": PIPELINE}, status=""),
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
    )
    assert unnamed["outcomes"][0]["status"] in {"skipped", "failed", "applied"}

    with pytest.raises(RuntimeError, match="Bedrock client is required"):
        _process_repo(
            workspace="mavenmachines",
            slug="my-service",
            mode="preview",
            paths=("bitbucket-pipelines.yml",),
            prompt="x",
            context=(),
            branch="chore/apply-x",
            fallback_title="t",
            model_id="m",
            max_bytes=10_000,
            work_root=tmp_path / "need-bedrock",
            persist=True,
            account="a",
            token="tok",
            headers={"Authorization": "Bearer tok", "Accept": "application/json"},
            runner=FakeRunner(),
            fetch=_fetch(),
            fetch_post=_post(),
            bedrock=None,
        )


class FakeSns:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def publish(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(dict(kwargs))
        return {"MessageId": "mid-1"}


class FakeCfn:
    def __init__(self, payload: object | None = None, error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[dict[str, object]] = []

    def describe_stacks(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(dict(kwargs))
        if self.error is not None:
            raise self.error
        if not isinstance(self.payload, dict):
            return {"Stacks": []}
        return self.payload


def test_apply_prompt_task(tmp_path: Path, mocker, capsys) -> None:
    from tasks import ns

    assert "apply-prompt" in ns.collections["bitbucket"].tasks
    prompt = tmp_path / "p.txt"
    prompt.write_text("edit files\n", encoding="utf-8")
    run = mocker.patch(
        "tasks.bitbucket.apply_prompt.enqueue",
        return_value={
            "mode": "plan",
            "runId": "abc",
            "messageId": "mid",
            "slugCount": 1,
            "bundleUri": "s3://bucket/runs/abc/",
            "topicArn": "arn:topic",
        },
    )
    assert (
        apply_prompt_module.apply_prompt(
            invoke.Context(),
            prompt=str(prompt),
            files="bitbucket-pipelines.yml",
            repos="my-service",
        )
        is True
    )
    run.assert_called_once()
    out = capsys.readouterr().out
    assert "plan" in out
    assert "abc" in out
    assert "s3://bucket/runs/abc/" in out
    run.return_value = {**run.return_value, "mode": "apply"}
    assert apply_prompt_module.apply_prompt(invoke.Context(), prompt=str(prompt), files="a.yml") is True
    assert "apply" in capsys.readouterr().out
    assert apply_prompt_module.apply_prompt(
        invoke.Context(),
        prompt=str(prompt),
        files="a.yml",
        classify_only=True,
    )
    assert run.call_args.kwargs["classify_only"] is True
    run.side_effect = RuntimeError("nope")
    assert apply_prompt_module.apply_prompt(invoke.Context(), prompt=str(prompt), files="a.yml") is False
    assert "failed" in capsys.readouterr().out


def test_enqueue_publishes_one_job(tmp_path: Path, mocker) -> None:
    prompt = _prompt(tmp_path)
    sns = FakeSns()
    mocker.patch("lib.aws.apply_prompt.enqueue.uuid.uuid4", return_value=type("U", (), {"hex": "run1"})())
    result = enqueue(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="alpha, beta, alpha",
        workspace="mavenmachines",
        classify_only=True,
        model_id="",
        sns=sns,
        topic_arn="arn:topic",
        session=FakeSession(),
    )
    assert result["runId"] == "run1"
    assert result["slugCount"] == 2
    assert result["mode"] == "classify"
    assert result["bundleUri"] == f"s3://{RUNS_BUCKET_NAME}/runs/run1/"
    body = json.loads(str(sns.calls[0]["Message"]))
    assert body["slugs"] == ["alpha", "beta"]
    assert body["skill"] == ""
    assert body["files"] == "bitbucket-pipelines.yml"
    assert body["modelId"] == "amazon.nova-pro-v1:0"
    assert body["branch"] == "chore/apply-add-steps"
    assert sns.calls[0]["TopicArn"] == "arn:topic"

    skill_dir = Path(__file__).resolve().parents[2] / ".ai" / "prompts" / "set_branch_protection"
    skill = enqueue(
        prompt=str(skill_dir),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        apply=True,
        secret_id="bitbucket/agentAdminToken",
        sns=sns,
        topic_arn="arn:topic",
        session=FakeSession(),
    )
    skill_body = json.loads(str(sns.calls[-1]["Message"]))
    assert skill["mode"] == "apply"
    assert skill_body["skill"] == SKILL_BRANCH_PROTECTION
    assert "Protect" in skill_body["prompt"]
    assert skill_body["secretId"] == "bitbucket/agentAdminToken"
    assert skill_body["branch"] == "chore/apply-set-branch-protection"

    listed = enqueue(
        prompt=str(skill_dir),
        all_repos=True,
        limit=1,
        secrets=FakeSecrets(),
        fetch=_fetch(listed=["one", "two"]),
        sns=sns,
        topic_arn="arn:topic",
        session=FakeSession(),
    )
    assert json.loads(str(sns.calls[-1]["Message"]))["slugs"] == ["one"]
    assert listed["slugCount"] == 1

    listed_session = FakeSession()
    enqueue(
        prompt=str(skill_dir),
        all_repos=True,
        limit=1,
        fetch=_fetch(listed=["solo"]),
        sns=sns,
        topic_arn="arn:topic",
        session=listed_session,
    )
    assert "secretsmanager" in listed_session.names

    with pytest.raises(RuntimeError, match="--context"):
        enqueue(prompt=str(prompt), files="a.yml", repos="x", context="notes.md", sns=sns, topic_arn="arn:t")
    with pytest.raises(RuntimeError, match="--token"):
        enqueue(prompt=str(prompt), files="a.yml", repos="x", token="tok", sns=sns, topic_arn="arn:t")
    with pytest.raises(RuntimeError, match="--work-dir"):
        enqueue(prompt=str(prompt), files="a.yml", repos="x", work_dir="/tmp/x", sns=sns, topic_arn="arn:t")
    with pytest.raises(RuntimeError, match="--max-file-bytes"):
        enqueue(
            prompt=str(prompt),
            files="a.yml",
            repos="x",
            max_file_bytes=1,
            sns=sns,
            topic_arn="arn:t",
        )


def test_jobs_topic_arn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOPIC_ARN_ENV, "arn:from-env")
    assert jobs_topic_arn() == "arn:from-env"
    monkeypatch.delenv(TOPIC_ARN_ENV, raising=False)
    ok = FakeCfn(
        {
            "Stacks": [
                {
                    "Outputs": [
                        "skip",
                        {"OutputKey": "Other", "OutputValue": "x"},
                        {"OutputKey": JOBS_TOPIC_OUTPUT, "OutputValue": "  "},
                        {"OutputKey": JOBS_TOPIC_OUTPUT, "OutputValue": "arn:from-cfn"},
                    ]
                }
            ]
        }
    )
    assert jobs_topic_arn(cfn=ok) == "arn:from-cfn"
    assert ok.calls[0]["StackName"] == STACK_NAME
    with pytest.raises(RuntimeError, match=JOBS_TOPIC_OUTPUT):
        jobs_topic_arn(cfn=FakeCfn(error=ClientError({"Error": {"Code": "X", "Message": "m"}}, "DescribeStacks")))
    with pytest.raises(RuntimeError, match=JOBS_TOPIC_OUTPUT):
        jobs_topic_arn(cfn=FakeCfn({"Stacks": []}))
    with pytest.raises(RuntimeError, match=JOBS_TOPIC_OUTPUT):
        jobs_topic_arn(cfn=FakeCfn({"Stacks": ["nope"]}))
    with pytest.raises(RuntimeError, match=JOBS_TOPIC_OUTPUT):
        jobs_topic_arn(cfn=FakeCfn({"Stacks": [{}]}))
    with pytest.raises(RuntimeError, match=JOBS_TOPIC_OUTPUT):
        jobs_topic_arn(cfn=FakeCfn({"Stacks": [{"Outputs": {}}]}))
    with pytest.raises(RuntimeError, match=JOBS_TOPIC_OUTPUT):
        jobs_topic_arn(cfn=FakeCfn({"Stacks": [{"Outputs": [{"OutputKey": "Other", "OutputValue": "x"}]}]}))
    with pytest.raises(RuntimeError, match=JOBS_TOPIC_OUTPUT):
        jobs_topic_arn(cfn=FakeCfn({}))

    class CfnSession:
        def client(self, *args: object, **kwargs: object) -> FakeCfn:
            return FakeCfn(
                {"Stacks": [{"Outputs": [{"OutputKey": JOBS_TOPIC_OUTPUT, "OutputValue": "arn:via-session"}]}]}
            )

    assert jobs_topic_arn(session=CfnSession()) == "arn:via-session"
    with pytest.raises(RuntimeError, match=JOBS_TOPIC_OUTPUT):
        jobs_topic_arn()


def test_enqueue_resolves_topic_and_session(tmp_path: Path, mocker, monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = _prompt(tmp_path)
    sns = FakeSns()
    session = FakeSession()
    monkeypatch.setenv(TOPIC_ARN_ENV, "arn:env-topic")
    mocker.patch("lib.aws.apply_prompt.enqueue.boto3.Session", return_value=session)
    mocker.patch("lib.aws.apply_prompt.enqueue.uuid.uuid4", return_value=type("U", (), {"hex": "run2"})())
    result = enqueue(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        sns=sns,
        region="",
    )
    assert result["topicArn"] == "arn:env-topic"
    assert result["runId"] == "run2"
    monkeypatch.delenv(TOPIC_ARN_ENV, raising=False)
    cfn = FakeCfn({"Stacks": [{"Outputs": [{"OutputKey": JOBS_TOPIC_OUTPUT, "OutputValue": "arn:stack"}]}]})
    again = enqueue(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        sns=sns,
        cfn=cfn,
        session=session,
    )
    assert again["topicArn"] == "arn:stack"


def test_classify_only_and_include_skip(tmp_path: Path, mocker) -> None:
    prompt = _prompt(tmp_path, name="classify-ecs.txt")
    included_json = json.dumps({"include": True, "label": "ecs", "reason": "has ecs deploy", "files": {}})
    excluded_json = json.dumps({"include": False, "label": "skip", "reason": "no ecs", "files": {"other.yml": "x"}})
    work = tmp_path / "classify"
    bedrock = FakeBedrock(texts=[included_json, excluded_json])
    classified = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="keep-me,drop-me",
        classify_only=True,
        work_dir=work,
        token="tok",
        bedrock=bedrock,
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
    )
    assert classified["mode"] == "classify"
    assert classified["included"] == 1
    assert classified["skipped"] == 1
    assert classified["outcomes"][0]["status"] == "included"
    assert classified["outcomes"][1]["status"] == "skipped"
    assert (work / "repos.txt").read_text(encoding="utf-8").splitlines()[1] == "keep-me"
    assert "has ecs deploy" in (work / "inventory.md").read_text(encoding="utf-8")
    assert (work / "keep-me" / "INCLUDE.txt").read_text(encoding="utf-8") == "true\n"
    assert (work / "drop-me" / "INCLUDE.txt").read_text(encoding="utf-8") == "false\n"
    classify_config = bedrock.calls[0]["inferenceConfig"]
    assert isinstance(classify_config, dict)
    assert classify_config["maxTokens"] == CLASSIFY_MAX_TOKENS

    existing: list[dict[str, object]] = [
        {
            "source": {"branch": {"name": "chore/apply-classify-ecs"}},
            "links": {"html": {"href": "https://bitbucket.org/pr/existing"}},
        }
    ]
    still = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="keep-me",
        classify_only=True,
        work_dir=tmp_path / "classify-pr",
        token="tok",
        bedrock=FakeBedrock(text=included_json),
        fetch=_fetch(prs=existing),
        fetch_post=_post(),
        verbose=False,
    )
    assert still["outcomes"][0]["status"] == "included"

    mocker.patch("lib.aws.apply_prompt.execute.DEFAULT_CLASSIFY_DIR", str(tmp_path / "inv"))
    defaulted = execute(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="keep-me",
        classify_only=True,
        token="tok",
        bedrock=FakeBedrock(text=included_json),
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=True,
    )
    assert defaulted["included"] == 1
    assert (tmp_path / "inv" / "classify-ecs" / "repos.txt").is_file()

    runner = FakeRunner({"bitbucket-pipelines.yml": PIPELINE})
    skipped = execute(
        prompt=str(_prompt(tmp_path)),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        apply=True,
        work_dir=tmp_path / "skip-apply",
        token="tok",
        account="user@example.com",
        bedrock=FakeBedrock(text=excluded_json),
        runner=runner,
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
    )
    assert skipped["skipped"] == 1
    assert skipped["applied"] == 0
    assert skipped["included"] == 0
    assert skipped["outcomes"][0]["detail"] == "no ecs"
    assert not any("clone" in call for call in runner.calls)

    preview_bedrock = FakeBedrock()
    execute(
        prompt=str(_prompt(tmp_path)),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        preview=True,
        work_dir=tmp_path / "preview-tokens",
        token="tok",
        bedrock=preview_bedrock,
        fetch=_fetch(),
        fetch_post=_post(),
        verbose=False,
    )
    preview_config = preview_bedrock.calls[0]["inferenceConfig"]
    assert isinstance(preview_config, dict)
    assert preview_config["maxTokens"] == EDIT_MAX_TOKENS

    ephemeral = _process_repo(
        workspace="mavenmachines",
        slug="my-service",
        mode="classify",
        paths=("bitbucket-pipelines.yml",),
        prompt="x",
        context=(),
        branch="chore/apply-x",
        fallback_title="t",
        model_id="m",
        max_bytes=10_000,
        work_root=tmp_path / "ephemeral-classify",
        persist=False,
        account="a",
        token="tok",
        headers={"Authorization": "Bearer tok", "Accept": "application/json"},
        runner=FakeRunner(),
        fetch=_fetch(),
        fetch_post=_post(),
        bedrock=FakeBedrock(text=included_json),
    )
    assert ephemeral["status"] == "included"
    assert ephemeral["detail"] == "has ecs deploy"
    assert not (tmp_path / "ephemeral-classify" / "my-service" / "INCLUDE.txt").exists()

    included_blank = _process_repo(
        workspace="mavenmachines",
        slug="my-service",
        mode="classify",
        paths=("bitbucket-pipelines.yml",),
        prompt="x",
        context=(),
        branch="chore/apply-x",
        fallback_title="t",
        model_id="m",
        max_bytes=10_000,
        work_root=tmp_path / "blank-include",
        persist=True,
        account="a",
        token="tok",
        headers={"Authorization": "Bearer tok", "Accept": "application/json"},
        runner=FakeRunner(),
        fetch=_fetch(),
        fetch_post=_post(),
        bedrock=FakeBedrock(text=json.dumps({"include": True})),
    )
    assert included_blank["status"] == "included"
    assert included_blank["detail"] == "included"
    assert (tmp_path / "blank-include" / "my-service" / "LABEL.txt").read_text(encoding="utf-8") == "\n"

    excluded_ephemeral = _process_repo(
        workspace="mavenmachines",
        slug="my-service",
        mode="classify",
        paths=("bitbucket-pipelines.yml",),
        prompt="x",
        context=(),
        branch="chore/apply-x",
        fallback_title="t",
        model_id="m",
        max_bytes=10_000,
        work_root=tmp_path / "ephemeral-exclude",
        persist=False,
        account="a",
        token="tok",
        headers={"Authorization": "Bearer tok", "Accept": "application/json"},
        runner=FakeRunner(),
        fetch=_fetch(),
        fetch_post=_post(),
        bedrock=FakeBedrock(text=json.dumps({"include": False})),
    )
    assert excluded_ephemeral["status"] == "skipped"
    assert excluded_ephemeral["detail"] == "excluded by classifier"

    report_dir = tmp_path / "report"
    write_classify_outputs(
        report_dir,
        [
            {
                "repository": "ws/a",
                "slug": "a",
                "status": "included",
                "detail": "yes",
                "pull_request": "",
                "include": "true",
                "label": "ecs",
                "reason": "has | pipe",
            },
            {
                "repository": "ws/b",
                "slug": "b",
                "status": "skipped",
                "detail": "no",
                "pull_request": "",
                "include": "false",
                "label": "skip",
                "reason": "no",
            },
        ],
    )
    repos = (report_dir / "repos.txt").read_text(encoding="utf-8")
    assert "\na\n" in repos
    assert "b" not in repos.splitlines()
    assert "has \\| pipe" in (report_dir / "inventory.md").read_text(encoding="utf-8")
    assert "true" in (report_dir / "inventory.csv").read_text(encoding="utf-8")

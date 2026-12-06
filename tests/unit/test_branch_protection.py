from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.aws.apply_prompt.branch_protection import (
    assess_protection,
    glob_matches,
    planned_restriction_payloads,
    proposal_for,
    restriction_covers_branch,
    status_for,
    write_preview,
)
from lib.aws.apply_prompt.bundle import (
    BRANCH_PROTECTION_SECRET_ID,
    SKILL_BRANCH_PROTECTION,
    WRITE_SECRET_ID,
    load_prompt_bundle,
    parse_frontmatter,
    resolve_apply_prompt_secret_id,
    skill_uses_bedrock,
)
from lib.aws.apply_prompt.execute import execute
from lib.aws.apply_prompt.models import inventory_stem
from lib.aws.bitbucket.client import (
    HttpFetch,
    HttpPost,
    create_branch_restriction,
    get_branching_model,
    list_branch_restrictions,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class FakeSecrets:
    def __init__(self, value: str = "sm-token") -> None:
        self.value = value
        self.calls: list[str] = []

    def get_secret_value(self, **kwargs: object) -> dict:
        self.calls.append(str(kwargs.get("SecretId") or ""))
        return {"SecretString": self.value}


class ProtectionFetch:
    def __init__(
        self,
        *,
        restrictions: list[dict[str, object]] | None = None,
        default_branch: str = "main",
        model: dict[str, object] | None = None,
        pages: list[list[dict[str, object]]] | None = None,
        slug: str = "my-service",
    ) -> None:
        self.restrictions = restrictions if restrictions is not None else []
        self.default_branch = default_branch
        self.model = model
        self.pages = pages
        self.slug = slug

    def __call__(self, url: str, headers: dict[str, str], /) -> tuple[int, str]:
        if "/branch-restrictions" in url:
            if self.pages is not None:
                if "page=2" in url:
                    return 200, json.dumps({"values": self.pages[1], "next": None})
                return 200, json.dumps(
                    {
                        "values": self.pages[0],
                        "next": "https://api.bitbucket.org/2.0/repositories/ws/my-service/branch-restrictions?page=2",
                    }
                )
            return 200, json.dumps({"values": self.restrictions, "next": None})
        if url.endswith("/branching-model"):
            if self.model is None:
                return 404, ""
            return 200, json.dumps(self.model)
        if "pagelen=100" in url:
            return 200, json.dumps({"values": [{"slug": self.slug}], "next": None})
        if "/repositories/" in url:
            return 200, json.dumps({"mainbranch": {"name": self.default_branch}, "slug": self.slug})
        return 200, "{}"


class RecordingPost:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def __call__(self, url: str, headers: dict[str, str], body: str, /) -> tuple[int, str]:
        payload = json.loads(body) if body else {}
        self.calls.append((url, payload if isinstance(payload, dict) else {}))
        return 201, "{}"


def _prompt_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "set_branch_protection"
    directory.mkdir()
    (directory / "prompt.md").write_text("Protect the default branch.\n", encoding="utf-8")
    (directory / "SKILL.md").write_text(
        "---\nskill: bitbucket.branch-protection\nsecret_id: bitbucket/agentAdminToken\n---\nHow.\n",
        encoding="utf-8",
    )
    return directory


def test_glob_and_coverage() -> None:
    assert glob_matches("*", "main")
    assert glob_matches("main", "main")
    assert glob_matches("foo*", "foobar")
    assert not glob_matches("foo*", "barfoo")
    assert not glob_matches("", "main")
    assert restriction_covers_branch({"pattern": "*"}, default_branch="main", model=None)
    assert restriction_covers_branch(
        {"branch_match_kind": "branching_model", "branch_type": "production"},
        default_branch="main",
        model={"production": {"name": "main"}},
    )
    assert restriction_covers_branch(
        {"branch_match_kind": "branching_model", "branch_type": "development"},
        default_branch="develop",
        model={"development": {"branch": {"name": "develop"}}},
    )
    assert not restriction_covers_branch(
        {"branch_match_kind": "branching_model", "branch_type": "production"},
        default_branch="main",
        model=None,
    )
    assert restriction_covers_branch(
        {"branch_match_kind": "glob", "pattern": "main"},
        default_branch="main",
        model=None,
    )
    assert not restriction_covers_branch(
        {"branch_match_kind": "branching_model", "branch_type": ""},
        default_branch="main",
        model={"production": {"name": "main"}},
    )
    assert not restriction_covers_branch(
        {"branch_match_kind": "branching_model", "branch_type": "production"},
        default_branch="main",
        model={"production": "main"},
    )
    assert not restriction_covers_branch(
        {"branch_match_kind": "branching_model", "branch_type": "production"},
        default_branch="main",
        model={"production": {"branch": "main"}},
    )
    assert not restriction_covers_branch(
        {"branch_match_kind": "branching_model", "branch_type": "production"},
        default_branch="main",
        model={"production": {"branch": {"name": 1}}},
    )


def test_assessment_decisions() -> None:
    unprotected = assess_protection(default_branch="main", restrictions=[], model=None)
    assert unprotected.decision == "unprotected"
    assert proposal_for(unprotected).include is True
    assert status_for("apply", "unprotected") == "applied"
    protected = assess_protection(
        default_branch="main",
        restrictions=[
            {"kind": "push", "pattern": "*", "users": [], "groups": []},
            {"kind": "delete", "pattern": "main"},
            {"kind": "force", "pattern": "main"},
        ],
        model=None,
    )
    assert protected.decision == "protected"
    assert proposal_for(protected).include is False
    incomplete = assess_protection(
        default_branch="main",
        restrictions=[{"kind": "push", "pattern": "main", "users": [{"uuid": "x"}], "groups": []}],
        model=None,
    )
    assert incomplete.decision == "incomplete"
    assert "missing" in incomplete.reason
    assert status_for("plan", "incomplete") == "planned"
    assert status_for("apply", "incomplete") == "skipped"
    assert status_for("preview", "protected") == "skipped"
    assert status_for("classify", "protected") == "skipped"
    unnamed_push = assess_protection(
        default_branch="main",
        restrictions=[
            {"kind": "push", "pattern": "main"},
            {"kind": "delete", "pattern": "main"},
            {"kind": "force", "pattern": "main"},
        ],
        model=None,
    )
    assert unnamed_push.decision == "protected"
    grouped = assess_protection(
        default_branch="main",
        restrictions=[{"kind": "push", "pattern": "main", "users": [], "groups": [{"slug": "eng"}]}],
        model=None,
    )
    assert grouped.decision == "incomplete"
    payloads = planned_restriction_payloads("main")
    assert [item["kind"] for item in payloads] == ["push", "delete", "force"]
    assert payloads[0]["users"] == []


def test_bundle_and_frontmatter(tmp_path: Path) -> None:
    assert parse_frontmatter("hello") == ({}, "hello")
    assert parse_frontmatter("---\nno-end") == ({}, "---\nno-end")
    fields, body = parse_frontmatter("---\nskill: x\n# c\n\nsecret_id: 'y'\n---\nBody\n")
    assert fields == {"skill": "x", "secret_id": "y"}
    assert body == "Body\n"
    directory = _prompt_dir(tmp_path)
    bundle = load_prompt_bundle(directory)
    assert bundle.skill_id == SKILL_BRANCH_PROTECTION
    assert bundle.secret_id == BRANCH_PROTECTION_SECRET_ID
    assert "Protect" in bundle.instruction
    assert inventory_stem(directory) == "set-branch-protection"
    file_bundle = load_prompt_bundle(directory / "prompt.md")
    assert file_bundle.skill_id == SKILL_BRANCH_PROTECTION
    lone = tmp_path / "plain.txt"
    lone.write_text("Edit files.\n", encoding="utf-8")
    assert load_prompt_bundle(lone).skill_id == ""
    assert resolve_apply_prompt_secret_id() == WRITE_SECRET_ID
    assert resolve_apply_prompt_secret_id(skill_id=SKILL_BRANCH_PROTECTION) == BRANCH_PROTECTION_SECRET_ID
    assert resolve_apply_prompt_secret_id(skill_id=SKILL_BRANCH_PROTECTION, secret_id="bitbucket/custom") == (
        "bitbucket/custom"
    )
    repo_bundle = load_prompt_bundle(REPO_ROOT / ".ai" / "prompts" / "set_branch_protection")
    assert repo_bundle.skill_id == SKILL_BRANCH_PROTECTION
    assert skill_uses_bedrock(SKILL_BRANCH_PROTECTION, "apply") is False
    missing = tmp_path / "empty-skill"
    missing.mkdir()
    with pytest.raises(RuntimeError, match="prompt is missing"):
        load_prompt_bundle(missing)


def test_unknown_skill(tmp_path: Path) -> None:
    directory = tmp_path / "other"
    directory.mkdir()
    (directory / "prompt.md").write_text("x\n", encoding="utf-8")
    (directory / "SKILL.md").write_text("---\nskill: nope\n---\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="unknown apply-prompt skill"):
        load_prompt_bundle(directory)


def test_bitbucket_restriction_helpers() -> None:
    fetch: HttpFetch = ProtectionFetch(
        pages=[[{"kind": "delete", "pattern": "main"}], [{"kind": "force", "pattern": "main"}]],
        model={"production": {"name": "main"}},
    )
    listed = list_branch_restrictions("ws", "my-service", {"Authorization": "Bearer t"}, fetch=fetch)
    assert len(listed) == 2
    model = get_branching_model("ws", "my-service", {"Authorization": "Bearer t"}, fetch=fetch)
    assert model is not None
    missing = get_branching_model(
        "ws",
        "my-service",
        {"Authorization": "Bearer t"},
        fetch=ProtectionFetch(),
    )
    assert missing is None
    post: HttpPost = RecordingPost()
    create_branch_restriction(
        "ws",
        "my-service",
        {"kind": "delete", "pattern": "main"},
        {"Authorization": "Bearer t"},
        fetch_post=post,
    )
    assert post.calls[0][0].endswith("/branch-restrictions")

    def empty_values(url: str, headers: dict[str, str], /) -> tuple[int, str]:
        return 200, json.dumps({"values": "nope", "next": 1})

    def mixed_values(url: str, headers: dict[str, str], /) -> tuple[int, str]:
        return 200, json.dumps({"values": [{"kind": "delete", "pattern": "main"}, "nope"], "next": None})

    assert list_branch_restrictions("ws", "my-service", {"Authorization": "Bearer t"}, fetch=empty_values) == []
    assert len(list_branch_restrictions("ws", "my-service", {"Authorization": "Bearer t"}, fetch=mixed_values)) == 1


def test_execute_branch_protection(tmp_path: Path) -> None:
    directory = _prompt_dir(tmp_path)
    secrets = FakeSecrets()
    planned = execute(
        prompt=str(directory),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        secrets=secrets,
        fetch=ProtectionFetch(),
        fetch_post=RecordingPost(),
        verbose=False,
    )
    assert planned["outcomes"][0]["status"] == "planned"
    assert planned["outcomes"][0]["include"] == "true"
    assert secrets.calls == [BRANCH_PROTECTION_SECRET_ID]

    work = tmp_path / "work"
    previewed = execute(
        prompt=str(directory),
        repos="my-service",
        preview=True,
        work_dir=work,
        token="tok",
        fetch=ProtectionFetch(),
        fetch_post=RecordingPost(),
        verbose=False,
    )
    assert previewed["outcomes"][0]["status"] == "previewed"
    assert (work / "my-service" / "restrictions-plan.json").is_file()

    post = RecordingPost()
    applied = execute(
        prompt=str(directory),
        repos="my-service",
        apply=True,
        token="tok",
        fetch=ProtectionFetch(),
        fetch_post=post,
        verbose=False,
    )
    assert applied["outcomes"][0]["status"] == "applied"
    assert [item[1]["kind"] for item in post.calls] == ["push", "delete", "force"]

    classified = execute(
        prompt=str(directory),
        repos="my-service",
        classify_only=True,
        work_dir=tmp_path / "inv",
        token="tok",
        fetch=ProtectionFetch(),
        fetch_post=RecordingPost(),
        verbose=False,
    )
    assert classified["included"] == 1
    assert (tmp_path / "inv" / "repos.txt").read_text(encoding="utf-8").count("my-service") == 1

    bare = tmp_path / "bare-skill"
    bare.mkdir()
    (bare / "prompt.md").write_text("Protect the default branch.\n", encoding="utf-8")
    (bare / "SKILL.md").write_text("---\nskill: bitbucket.branch-protection\n---\n", encoding="utf-8")
    bare_secrets = FakeSecrets()
    execute(
        prompt=str(bare),
        repos="my-service",
        secrets=bare_secrets,
        work_dir=tmp_path / "plan-out",
        fetch=ProtectionFetch(),
        fetch_post=RecordingPost(),
        verbose=False,
    )
    assert bare_secrets.calls == [BRANCH_PROTECTION_SECRET_ID]
    assert (tmp_path / "plan-out" / "my-service" / "INCLUDE.txt").read_text(encoding="utf-8") == "true\n"


def test_execute_requires_files_without_skill(tmp_path: Path) -> None:
    prompt = tmp_path / "edit.txt"
    prompt.write_text("edit\n", encoding="utf-8")
    with pytest.raises(ValueError, match="--files is required"):
        execute(prompt=str(prompt), repos="my-service", token="tok", verbose=False)


def test_execute_skips_protected_and_incomplete() -> None:
    directory_parent = REPO_ROOT / ".ai" / "prompts" / "set_branch_protection"
    protected = execute(
        prompt=str(directory_parent),
        repos="my-service",
        apply=True,
        token="tok",
        fetch=ProtectionFetch(
            restrictions=[
                {"kind": "push", "pattern": "*", "users": [], "groups": []},
                {"kind": "delete", "pattern": "main"},
                {"kind": "force", "pattern": "main"},
            ]
        ),
        fetch_post=RecordingPost(),
        verbose=False,
    )
    assert protected["outcomes"][0]["status"] == "skipped"
    assert protected["outcomes"][0]["include"] == "false"
    assert protected["outcomes"][0]["label"] == "protected"

    post = RecordingPost()
    incomplete = execute(
        prompt=str(directory_parent),
        repos="my-service",
        apply=True,
        token="tok",
        fetch=ProtectionFetch(restrictions=[{"kind": "delete", "pattern": "*"}]),
        fetch_post=post,
        verbose=False,
    )
    assert incomplete["outcomes"][0]["status"] == "skipped"
    assert incomplete["outcomes"][0]["label"] == "incomplete-protection"
    assert post.calls == []


def test_write_preview(tmp_path: Path) -> None:
    assessment = assess_protection(default_branch="main", restrictions=[], model=None)
    write_preview(tmp_path, assessment)
    payload = json.loads((tmp_path / "restrictions-plan.json").read_text(encoding="utf-8"))
    assert payload["decision"] == "unprotected"
    assert len(payload["payloads"]) == 3
    protected = assess_protection(
        default_branch="main",
        restrictions=[
            {"kind": "push", "pattern": "main", "users": [], "groups": []},
            {"kind": "delete", "pattern": "main"},
            {"kind": "force", "pattern": "main"},
        ],
        model=None,
    )
    write_preview(tmp_path / "protected", protected)
    skipped = json.loads((tmp_path / "protected" / "restrictions-plan.json").read_text(encoding="utf-8"))
    assert skipped["payloads"] == []

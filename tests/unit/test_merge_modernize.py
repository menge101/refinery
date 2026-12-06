from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from lib.aws.apply_prompt.bundle import SKILL_MERGE_MODERNIZE, load_prompt_bundle, skill_uses_bedrock
from lib.aws.apply_prompt.execute import execute, process_one
from lib.aws.apply_prompt.merge_modernize import (
    assess_merge,
    blocked_diff_paths,
    commit_build_state,
    diffstat_paths,
    process_merge_modernize,
    proposal_for,
    status_for,
    write_preview,
)
from lib.aws.apply_prompt.modernize import MODERNIZE_BRANCH
from lib.aws.bitbucket.client import (
    list_commit_statuses,
    list_pullrequest_diffstat,
    merge_pullrequest,
    pullrequest_id,
    pullrequest_source_commit,
)
from tests.unit.test_branch_protection import RecordingPost

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPT_DIR = REPO_ROOT / ".ai" / "prompts" / "merge_modernize_pr"

GREEN_PR: dict[str, object] = {
    "id": 12,
    "source": {"branch": {"name": MODERNIZE_BRANCH}, "commit": {"hash": "abc123"}},
    "links": {"html": {"href": "https://bitbucket.org/pr/12"}},
}


class MergeFetch:
    def __init__(
        self,
        *,
        prs: list[dict[str, object]] | None = None,
        diffstat: list[dict[str, object]] | None = None,
        statuses: list[dict[str, object]] | None = None,
        pages: bool = False,
        slug: str = "my-lib",
    ) -> None:
        self.prs = prs if prs is not None else []
        self.diffstat = diffstat if diffstat is not None else [{"new": {"path": "package.json"}}]
        self.statuses = statuses if statuses is not None else [{"state": "SUCCESSFUL"}]
        self.pages = pages
        self.slug = slug

    def __call__(self, url: str, headers: dict[str, str], /) -> tuple[int, str]:
        if "/diffstat" in url:
            if self.pages and "page=2" not in url:
                return 200, json.dumps(
                    {
                        "values": self.diffstat[:1],
                        "next": url + "&page=2",
                    }
                )
            return 200, json.dumps({"values": self.diffstat if not self.pages else self.diffstat[1:], "next": None})
        if "/statuses" in url:
            return 200, json.dumps({"values": self.statuses, "next": None})
        if "/pullrequests" in url:
            return 200, json.dumps({"values": self.prs, "next": None})
        if "/repositories/" in url:
            return 200, json.dumps({"mainbranch": {"name": "master"}, "slug": self.slug})
        return 200, "{}"


def test_payload_helpers() -> None:
    assert pullrequest_id({"id": 12}) == "12"
    assert pullrequest_id({"id": "12"}) == "12"
    assert pullrequest_id({}) == ""
    assert pullrequest_source_commit({"source": {"commit": {"hash": "abc"}}}) == "abc"
    assert pullrequest_source_commit({"source": {"commit": "abc"}}) == "abc"
    assert pullrequest_source_commit({"source": {}}) == ""
    assert pullrequest_source_commit({}) == ""
    paths = diffstat_paths(
        [
            {"new": {"path": "package.json"}},
            {"old": {"path": "package.json"}},
            {"new": None},
            {"old": {"path": "src/secret.ts"}},
        ]
    )
    assert paths == ("package.json", "src/secret.ts")
    assert blocked_diff_paths(paths) == ("src/secret.ts",)
    assert commit_build_state([]) == "pending"
    assert commit_build_state([{"state": "SUCCESSFUL"}]) == "green"
    assert commit_build_state([{"status": {"state": "SUCCESSFUL"}}]) == "green"
    assert commit_build_state([{"state": "FAILED"}]) == "red"
    assert commit_build_state([{"state": "INPROGRESS"}]) == "pending"
    assert commit_build_state([{"state": "STOPPED"}]) == "pending"
    assert commit_build_state([{"state": "UNKNOWN"}]) == "pending"
    assert commit_build_state([{"state": "SUCCESSFUL"}, {"state": "INPROGRESS"}]) == "pending"


def test_assess_and_status() -> None:
    none = assess_merge(pullrequest=None)
    assert none.decision == "no-pr"
    assert proposal_for(none).include is False
    assert status_for("plan", "no-pr") == "planned"
    assert status_for("apply", "no-pr") == "skipped"
    human = assess_merge(
        pullrequest=GREEN_PR,
        diffstat=[{"new": {"path": "src/index.ts"}}],
        statuses=[{"state": "SUCCESSFUL"}],
    )
    assert human.decision == "needs-human"
    assert status_for("classify", "needs-human") == "included"
    assert status_for("preview", "needs-human") == "previewed"
    assert status_for("apply", "needs-human") == "skipped"
    assert status_for("plan", "needs-human") == "planned"
    pending = assess_merge(pullrequest=GREEN_PR, diffstat=[{"new": {"path": "package.json"}}], statuses=[])
    assert pending.decision == "pipeline-pending"
    failed = assess_merge(
        pullrequest=GREEN_PR,
        diffstat=[{"new": {"path": "package.json"}}],
        statuses=[{"state": "FAILED"}],
    )
    assert failed.decision == "pipeline-failed"
    ready = assess_merge(
        pullrequest=GREEN_PR,
        diffstat=[{"new": {"path": "tests/package.test.ts"}}],
        statuses=[{"state": "SUCCESSFUL"}],
    )
    assert ready.decision == "ready"
    assert status_for("plan", "ready") == "planned"
    assert status_for("classify", "ready") == "included"
    assert status_for("preview", "ready") == "previewed"
    assert status_for("apply", "ready") == "applied"


def test_client_diffstat_statuses_merge() -> None:
    fetch = MergeFetch(
        diffstat=cast(list[dict[str, object]], [{"new": {"path": "package.json"}}, "nope"]),
        pages=True,
    )
    entries = list_pullrequest_diffstat("ws", "my-lib", "12", {"Authorization": "Bearer t"}, fetch=fetch)
    assert any(item.get("new") == {"path": "package.json"} for item in entries)
    statuses = list_commit_statuses("ws", "my-lib", "abc", {"Authorization": "Bearer t"}, fetch=fetch)
    assert statuses[0]["state"] == "SUCCESSFUL"
    post = RecordingPost()
    merged = merge_pullrequest("ws", "my-lib", "12", {"Authorization": "Bearer t"}, fetch_post=post, message="go")
    assert post.calls[0][0].endswith("/merge")
    assert post.calls[0][1]["message"] == "go"
    assert merged == {}
    merge_pullrequest("ws", "my-lib", "12", {"Authorization": "Bearer t"}, fetch_post=post)


def test_process_merge_modes(tmp_path: Path) -> None:
    assert load_prompt_bundle(PROMPT_DIR).skill_id == SKILL_MERGE_MODERNIZE
    assert skill_uses_bedrock(SKILL_MERGE_MODERNIZE, "apply") is False
    none = process_one(
        slug="my-lib",
        mode="plan",
        skill_id=SKILL_MERGE_MODERNIZE,
        token="tok",
        fetch=MergeFetch(prs=[]),
        fetch_post=RecordingPost(),
        work_root=tmp_path / "none",
        persist=True,
    )
    assert none["status"] == "planned"
    assert none["include"] == "false"

    classified = execute(
        prompt=str(PROMPT_DIR),
        repos="my-lib",
        classify_only=True,
        work_dir=tmp_path / "inv",
        token="tok",
        fetch=MergeFetch(prs=[GREEN_PR]),
        fetch_post=RecordingPost(),
        verbose=False,
    )
    assert classified["included"] == 1
    assert classified["outcomes"][0]["label"] == "ready"

    previewed = process_merge_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="preview",
        work_root=tmp_path / "prev",
        persist=True,
        headers={"Authorization": "Bearer tok"},
        fetch=MergeFetch(prs=[GREEN_PR]),
        fetch_post=RecordingPost(),
    )
    assert previewed["status"] == "previewed"
    assert (tmp_path / "prev" / "my-lib" / "merge-plan.txt").is_file()
    write_preview(tmp_path / "hand", assess_merge(pullrequest=None))

    post = RecordingPost()
    applied = execute(
        prompt=str(PROMPT_DIR),
        repos="my-lib",
        apply=True,
        token="tok",
        fetch=MergeFetch(prs=[GREEN_PR]),
        fetch_post=post,
        verbose=False,
    )
    assert applied["applied"] == 1
    assert post.calls[0][0].endswith("/12/merge")

    pending = process_one(
        slug="my-lib",
        mode="apply",
        skill_id=SKILL_MERGE_MODERNIZE,
        token="tok",
        fetch=MergeFetch(prs=[GREEN_PR], statuses=[]),
        fetch_post=RecordingPost(),
        work_root=tmp_path / "pend",
        persist=True,
    )
    assert pending["status"] == "skipped"
    assert pending["label"] == "pipeline-pending"

    nameless = dict(GREEN_PR)
    nameless["id"] = ""
    nameless["source"] = {"branch": {"name": MODERNIZE_BRANCH}}
    no_id = process_one(
        slug="my-lib",
        mode="apply",
        skill_id=SKILL_MERGE_MODERNIZE,
        token="tok",
        fetch=MergeFetch(prs=[nameless], statuses=[{"state": "SUCCESSFUL"}]),
        fetch_post=RecordingPost(),
        work_root=tmp_path / "noid",
        persist=True,
    )
    assert no_id["status"] == "skipped"

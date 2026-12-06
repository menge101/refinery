from __future__ import annotations

import logging
from pathlib import Path
from typing import Literal, NamedTuple

from lib.aws.apply_prompt.models import Mode, RepoOutcome
from lib.aws.apply_prompt.modernize import MODERNIZE_BRANCH, path_is_allowed
from lib.aws.apply_prompt.prompt import Proposal
from lib.aws.bitbucket.client import (
    HttpFetch,
    HttpPost,
    find_open_pullrequest,
    get_repository,
    list_commit_statuses,
    list_pullrequest_diffstat,
    merge_pullrequest,
    pullrequest_html_url,
    pullrequest_id,
    pullrequest_source_commit,
)

LOGGER = logging.getLogger(__name__)
Decision = Literal["no-pr", "ready", "pipeline-pending", "pipeline-failed", "needs-human"]
BuildState = Literal["green", "red", "pending"]


class MergeAssessment(NamedTuple):
    decision: Decision
    reason: str
    pull_request: str = ""
    pullrequest_id: str = ""
    blocked_paths: tuple[str, ...] = ()


def diffstat_paths(entries: list[dict[str, object]]) -> tuple[str, ...]:
    paths: list[str] = []
    seen: set[str] = set()
    for item in entries:
        for key in ("old", "new"):
            node = item.get(key)
            if not isinstance(node, dict):
                continue
            path = str(node.get("path") or "").strip().replace("\\", "/")
            if path and path not in seen:
                seen.add(path)
                paths.append(path)
    return tuple(paths)


def blocked_diff_paths(paths: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(path for path in paths if not path_is_allowed(path))


def commit_build_state(statuses: list[dict[str, object]]) -> BuildState:
    states: list[str] = []
    for item in statuses:
        raw = item.get("state")
        if not isinstance(raw, str) or not raw.strip():
            nested = item.get("status")
            if isinstance(nested, dict):
                raw = nested.get("state")
        if isinstance(raw, str) and raw.strip():
            states.append(raw.strip().upper())
    if not states:
        return "pending"
    if any(state == "FAILED" for state in states):
        return "red"
    if any(state in {"INPROGRESS", "STOPPED"} for state in states):
        return "pending"
    if any(state == "SUCCESSFUL" for state in states):
        return "green"
    return "pending"


def assess_merge(
    *,
    pullrequest: dict[str, object] | None,
    diffstat: list[dict[str, object]] | None = None,
    statuses: list[dict[str, object]] | None = None,
) -> MergeAssessment:
    if pullrequest is None:
        return MergeAssessment("no-pr", "no open modernization pull request")
    html = pullrequest_html_url(pullrequest)
    pr_id = pullrequest_id(pullrequest)
    paths = diffstat_paths(diffstat or [])
    blocked = blocked_diff_paths(paths)
    if blocked:
        return MergeAssessment(
            "needs-human",
            "diff includes paths outside the modernization allowlist: " + ", ".join(blocked),
            html,
            pr_id,
            blocked,
        )
    build = commit_build_state(statuses or [])
    if build == "green":
        return MergeAssessment("ready", "pipeline is green and diff stays on the allowlist", html, pr_id)
    if build == "red":
        return MergeAssessment("pipeline-failed", "Bitbucket build failed on the modernization PR", html, pr_id)
    return MergeAssessment("pipeline-pending", "Bitbucket build has not succeeded yet", html, pr_id)


def proposal_for(assessment: MergeAssessment) -> Proposal:
    include = assessment.decision != "no-pr"
    return Proposal(
        include=include,
        label=assessment.decision,
        reason=assessment.reason,
        files={},
        title="",
        commit="",
        body="",
    )


def status_for(mode: Mode, decision: Decision) -> str:
    if decision == "ready":
        if mode == "plan":
            return "planned"
        if mode == "classify":
            return "included"
        if mode == "preview":
            return "previewed"
        return "applied"
    if decision == "no-pr":
        if mode == "plan":
            return "planned"
        return "skipped"
    if mode == "plan":
        return "planned"
    if mode == "classify":
        return "included"
    if mode == "preview":
        return "previewed"
    return "skipped"


def write_preview(directory: Path, assessment: MergeAssessment) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    lines = [
        f"decision: {assessment.decision}",
        f"reason: {assessment.reason}",
        f"pull_request: {assessment.pull_request}",
        f"blocked: {', '.join(assessment.blocked_paths)}",
        "",
    ]
    (directory / "merge-plan.txt").write_text("\n".join(lines), encoding="utf-8")


def process_merge_modernize(
    *,
    workspace: str,
    slug: str,
    mode: Mode,
    work_root: Path,
    persist: bool,
    headers: dict[str, str],
    fetch: HttpFetch,
    fetch_post: HttpPost,
) -> RepoOutcome:
    repository = f"{workspace}/{slug}"
    LOGGER.info("merge-modernize start repository=%s mode=%s", repository, mode)
    get_repository(workspace, slug, headers, fetch=fetch)
    existing = find_open_pullrequest(workspace, slug, MODERNIZE_BRANCH, headers, fetch=fetch)
    diffstat: list[dict[str, object]] = []
    statuses: list[dict[str, object]] = []
    if existing is not None:
        pr_id = pullrequest_id(existing)
        if pr_id:
            diffstat = list_pullrequest_diffstat(workspace, slug, pr_id, headers, fetch=fetch)
        commit = pullrequest_source_commit(existing)
        if commit:
            statuses = list_commit_statuses(workspace, slug, commit, headers, fetch=fetch)
    assessment = assess_merge(pullrequest=existing, diffstat=diffstat, statuses=statuses)
    LOGGER.info(
        "merge-modernize %s decision=%s reason=%s",
        repository,
        assessment.decision,
        assessment.reason,
    )
    proposal = proposal_for(assessment)
    dest = work_root / slug
    if persist or mode in {"preview", "classify"}:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "INCLUDE.txt").write_text(("true" if proposal.include else "false") + "\n", encoding="utf-8")
        (dest / "LABEL.txt").write_text(proposal.label + "\n", encoding="utf-8")
        (dest / "REASON.md").write_text(proposal.reason + "\n", encoding="utf-8")
    if mode == "preview":
        write_preview(dest, assessment)
    if mode == "apply" and assessment.decision == "ready" and assessment.pullrequest_id:
        merge_pullrequest(
            workspace,
            slug,
            assessment.pullrequest_id,
            headers,
            fetch_post=fetch_post,
            message="Merge modernization PR after green pipeline.",
        )
    return {
        "repository": repository,
        "slug": slug,
        "status": status_for(mode, assessment.decision),
        "detail": assessment.reason,
        "pull_request": assessment.pull_request,
        "include": "true" if proposal.include else "false",
        "label": proposal.label,
        "reason": proposal.reason,
    }


__all__ = [
    "MergeAssessment",
    "assess_merge",
    "blocked_diff_paths",
    "commit_build_state",
    "diffstat_paths",
    "process_merge_modernize",
    "proposal_for",
    "status_for",
    "write_preview",
]

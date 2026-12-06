from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Literal, NamedTuple

from lib.aws.apply_prompt.models import Mode
from lib.aws.apply_prompt.prompt import Proposal
from lib.aws.bitbucket.client import (
    HttpFetch,
    HttpPost,
    create_branch_restriction,
    get_branching_model,
    list_branch_restrictions,
)

LOGGER = logging.getLogger(__name__)
MINIMUM_KINDS = frozenset({"push", "delete", "force"})
Decision = Literal["unprotected", "protected", "incomplete"]


class ProtectionAssessment(NamedTuple):
    default_branch: str
    decision: Decision
    covering: tuple[dict[str, object], ...]
    missing_kinds: tuple[str, ...]
    reason: str


def glob_matches(pattern: str, name: str) -> bool:
    if not pattern.strip():
        return False
    escaped = re.escape(pattern).replace(r"\*", ".*")
    return re.fullmatch(escaped, name) is not None


def restriction_covers_branch(
    restriction: dict[str, object],
    *,
    default_branch: str,
    model: dict[str, object] | None,
) -> bool:
    match_kind = str(restriction.get("branch_match_kind") or "glob").strip() or "glob"
    if match_kind == "branching_model":
        branch_type = str(restriction.get("branch_type") or "").strip()
        mapped = _model_branch_name(model, branch_type)
        return bool(mapped) and mapped == default_branch
    pattern = str(restriction.get("pattern") or "").strip()
    return glob_matches(pattern, default_branch)


def push_denies_all(restriction: dict[str, object]) -> bool:
    return not _principals(restriction.get("users")) and not _principals(restriction.get("groups"))


def assess_protection(
    *,
    default_branch: str,
    restrictions: list[dict[str, object]],
    model: dict[str, object] | None,
) -> ProtectionAssessment:
    covering = tuple(
        item for item in restrictions if restriction_covers_branch(item, default_branch=default_branch, model=model)
    )
    if not covering:
        return ProtectionAssessment(
            default_branch=default_branch,
            decision="unprotected",
            covering=(),
            missing_kinds=tuple(sorted(MINIMUM_KINDS)),
            reason=f"default branch {default_branch} has no covering restriction",
        )
    present: set[str] = set()
    for item in covering:
        kind = str(item.get("kind") or "").strip()
        if kind == "push":
            if push_denies_all(item):
                present.add("push")
            continue
        if kind in MINIMUM_KINDS:
            present.add(kind)
    missing = tuple(sorted(MINIMUM_KINDS - present))
    if missing:
        have = ",".join(sorted(present)) or "none"
        return ProtectionAssessment(
            default_branch=default_branch,
            decision="incomplete",
            covering=covering,
            missing_kinds=missing,
            reason=(
                f"default branch {default_branch} is covered but does not meet "
                f"minimums (have {have}; missing {','.join(missing)})"
            ),
        )
    return ProtectionAssessment(
        default_branch=default_branch,
        decision="protected",
        covering=covering,
        missing_kinds=(),
        reason=f"default branch {default_branch} already meets minimum protections",
    )


def planned_restriction_payloads(default_branch: str) -> tuple[dict[str, object], ...]:
    pattern = default_branch
    return (
        {
            "kind": "push",
            "branch_match_kind": "glob",
            "pattern": pattern,
            "users": [],
            "groups": [],
        },
        {"kind": "delete", "branch_match_kind": "glob", "pattern": pattern},
        {"kind": "force", "branch_match_kind": "glob", "pattern": pattern},
    )


def proposal_for(assessment: ProtectionAssessment) -> Proposal:
    include = assessment.decision == "unprotected"
    label = {
        "unprotected": "unprotected",
        "protected": "protected",
        "incomplete": "incomplete-protection",
    }[assessment.decision]
    return Proposal(
        include=include,
        label=label,
        reason=assessment.reason,
        files={},
        title="",
        commit="",
        body="",
    )


def load_assessment(
    *,
    workspace: str,
    slug: str,
    default_branch: str,
    headers: dict[str, str],
    fetch: HttpFetch,
) -> ProtectionAssessment:
    LOGGER.info("branch-protection assess %s/%s default=%s", workspace, slug, default_branch)
    restrictions = list_branch_restrictions(workspace, slug, headers, fetch=fetch)
    model = get_branching_model(workspace, slug, headers, fetch=fetch)
    assessment = assess_protection(default_branch=default_branch, restrictions=restrictions, model=model)
    LOGGER.info(
        "branch-protection %s/%s decision=%s reason=%s",
        workspace,
        slug,
        assessment.decision,
        assessment.reason,
    )
    return assessment


def apply_unprotected(
    *,
    workspace: str,
    slug: str,
    default_branch: str,
    headers: dict[str, str],
    fetch_post: HttpPost,
) -> None:
    LOGGER.info("branch-protection apply restrictions on %s/%s (%s)", workspace, slug, default_branch)
    for payload in planned_restriction_payloads(default_branch):
        LOGGER.debug("create restriction kind=%s", payload.get("kind"))
        create_branch_restriction(workspace, slug, payload, headers, fetch_post=fetch_post)


def write_preview(directory: Path, assessment: ProtectionAssessment) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    body = {
        "default_branch": assessment.default_branch,
        "decision": assessment.decision,
        "reason": assessment.reason,
        "missing_kinds": list(assessment.missing_kinds),
        "payloads": list(planned_restriction_payloads(assessment.default_branch))
        if assessment.decision == "unprotected"
        else [],
    }
    (directory / "restrictions-plan.json").write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")


def status_for(mode: Mode, decision: Decision) -> str:
    if decision == "unprotected":
        if mode == "plan":
            return "planned"
        if mode == "classify":
            return "included"
        if mode == "preview":
            return "previewed"
        return "applied"
    if mode == "plan":
        return "planned"
    return "skipped"


def _model_branch_name(model: dict[str, object] | None, branch_type: str) -> str:
    if model is None or not branch_type:
        return ""
    node = model.get(branch_type)
    if not isinstance(node, dict):
        return ""
    name = node.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    branch = node.get("branch")
    if isinstance(branch, dict):
        nested = branch.get("name")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    return ""


def _principals(raw: object) -> tuple[object, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(item for item in raw if item)


__all__ = [
    "MINIMUM_KINDS",
    "ProtectionAssessment",
    "apply_unprotected",
    "assess_protection",
    "glob_matches",
    "load_assessment",
    "planned_restriction_payloads",
    "proposal_for",
    "push_denies_all",
    "restriction_covers_branch",
    "status_for",
    "write_preview",
]

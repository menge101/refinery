from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

from lib.aws.apply_prompt.models import DEFAULT_MAX_FILE_BYTES
from lib.aws.apply_prompt.prompt import load_text_file

SKILL_BRANCH_PROTECTION = "bitbucket.branch-protection"
SKILL_MODERNIZE_NPM = "bitbucket.modernize-npm-library"
SKILL_MERGE_MODERNIZE = "bitbucket.merge-modernize-pr"
KNOWN_SKILLS = frozenset({SKILL_BRANCH_PROTECTION, SKILL_MODERNIZE_NPM, SKILL_MERGE_MODERNIZE})
SKILLS_WITHOUT_BEDROCK = frozenset({SKILL_BRANCH_PROTECTION, SKILL_MERGE_MODERNIZE})
BRANCH_PROTECTION_SECRET_ID = "bitbucket/agentAdminToken"
WRITE_SECRET_ID = "bitbucket/agentWriteToken"


def resolve_apply_prompt_secret_id(
    *,
    skill_id: str = "",
    secret_id: str = "",
    bundle_secret_id: str = "",
) -> str:
    selected = secret_id.strip()
    if selected:
        return selected
    if skill_id.strip() == SKILL_BRANCH_PROTECTION:
        return bundle_secret_id.strip() or BRANCH_PROTECTION_SECRET_ID
    return WRITE_SECRET_ID


def skill_uses_bedrock(skill_id: str, mode: str) -> bool:
    if mode == "plan":
        return False
    if skill_id in SKILLS_WITHOUT_BEDROCK:
        return False
    if skill_id == SKILL_MODERNIZE_NPM:
        return mode == "apply"
    return mode != "plan"


class PromptBundle(NamedTuple):
    source: Path
    prompt_file: Path
    instruction: str
    skill_id: str
    secret_id: str


def load_prompt_bundle(path: Path, *, max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> PromptBundle:
    if path.is_dir():
        prompt_file = path / "prompt.md"
        skill_file = path / "SKILL.md"
        source = path
    else:
        prompt_file = path
        skill_file = path.parent / "SKILL.md"
        source = path
    instruction = load_text_file(prompt_file, label="prompt", max_bytes=max_bytes)
    fields, body = parse_frontmatter(instruction)
    skill_id = fields.get("skill", "")
    secret_id = fields.get("secret_id", "")
    if skill_file.is_file():
        skill_text = load_text_file(skill_file, label="skill", max_bytes=max_bytes)
        skill_fields, _skill_body = parse_frontmatter(skill_text)
        skill_id = skill_fields.get("skill", "") or skill_id
        secret_id = skill_fields.get("secret_id", "") or secret_id
    if skill_id and skill_id not in KNOWN_SKILLS:
        raise RuntimeError(f"unknown apply-prompt skill: {skill_id}")
    return PromptBundle(
        source=source,
        prompt_file=prompt_file,
        instruction=body if fields else instruction,
        skill_id=skill_id,
        secret_id=secret_id,
    )


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---"):
        return {}, text
    rest = text[3:]
    if rest.startswith("\n"):
        rest = rest[1:]
    marker = "\n---"
    end = rest.find(marker)
    if end < 0:
        return {}, text
    raw = rest[:end]
    body = rest[end + len(marker) :].lstrip("\n")
    fields: dict[str, str] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        fields[key.strip()] = value.strip().strip("'\"")
    return fields, body


__all__ = [
    "BRANCH_PROTECTION_SECRET_ID",
    "KNOWN_SKILLS",
    "PromptBundle",
    "SKILL_BRANCH_PROTECTION",
    "SKILL_MERGE_MODERNIZE",
    "SKILL_MODERNIZE_NPM",
    "SKILLS_WITHOUT_BEDROCK",
    "WRITE_SECRET_ID",
    "load_prompt_bundle",
    "parse_frontmatter",
    "resolve_apply_prompt_secret_id",
    "skill_uses_bedrock",
]

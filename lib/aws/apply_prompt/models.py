from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Literal, TypedDict

from lib.aws.bitbucket.models import DEFAULT_REGION, DEFAULT_SECRET_ID

ProgressCallback = Callable[[str], None]
Mode = Literal["plan", "preview", "apply", "classify"]

DEFAULT_MODEL_ID = "amazon.nova-pro-v1:0"
DEFAULT_MAX_FILE_BYTES = 256_000
DEFAULT_CLASSIFY_DIR = "output/bitbucket-inventory"
CLASSIFY_MAX_TOKENS = 1024
EDIT_MAX_TOKENS = 8192
TEST_MAX_TOKENS = 8_192
ERGO_TEST_MAX_TOKENS = 16_384
SYSTEM_PROMPT = (
    "You classify a repository and may edit its files. Reply with a single JSON "
    "object and no markdown: "
    '{"include": true, "label": "...", "reason": "...", '
    '"files": {"path": "full file contents"}, "title": "...", '
    '"commit_message": "...", "body": "..."}. '
    "Set include to false when the instruction does not apply to this "
    "repository; then omit files. Set include to true when it applies. "
    "When only classifying, leave files empty. "
    "When editing, only include files you changed. Paths must be from the allowed list. "
    "If a listed file is missing, you may create it. "
    "Do not wrap the JSON in code fences."
)


class RepoOutcome(TypedDict):
    repository: str
    slug: str
    status: str
    detail: str
    pull_request: str
    include: str
    label: str
    reason: str


class RunResult(TypedDict):
    mode: Mode
    prompt: str
    branch: str
    planned: int
    applied: int
    skipped: int
    failed: int
    included: int
    pull_requests: list[str]
    outcomes: list[RepoOutcome]


def resolve_mode(*, preview: bool = False, apply: bool = False, classify_only: bool = False) -> Mode:
    flags = (preview, apply, classify_only)
    if sum(1 for flag in flags if flag) > 1:
        raise ValueError("pass only one of --preview, --apply, or --classify-only")
    if apply:
        return "apply"
    if preview:
        return "preview"
    if classify_only:
        return "classify"
    return "plan"


def apply_branch_name(prompt: Path, branch: str = "") -> str:
    selected = branch.strip()
    if selected:
        return selected
    return f"chore/apply-{inventory_stem(prompt)}"


def split_csv(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def normalize_repo_path(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    if not text or text.startswith("/") or ".." in Path(text).parts:
        raise ValueError(f"invalid repository path: {raw}")
    return text


def split_repo_paths(raw: str) -> tuple[str, ...]:
    paths = tuple(normalize_repo_path(item) for item in split_csv(raw))
    if not paths:
        raise ValueError("--files is required")
    return paths


def inventory_stem(prompt: Path) -> str:
    raw = prompt.name if prompt.is_dir() else prompt.stem
    stem = re.sub(r"[^A-Za-z0-9]+", "-", raw).strip("-").lower() or "prompt"
    return stem


__all__ = [
    "CLASSIFY_MAX_TOKENS",
    "DEFAULT_CLASSIFY_DIR",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MODEL_ID",
    "DEFAULT_REGION",
    "DEFAULT_SECRET_ID",
    "EDIT_MAX_TOKENS",
    "ERGO_TEST_MAX_TOKENS",
    "TEST_MAX_TOKENS",
    "SYSTEM_PROMPT",
    "Mode",
    "ProgressCallback",
    "RepoOutcome",
    "RunResult",
    "apply_branch_name",
    "inventory_stem",
    "normalize_repo_path",
    "resolve_mode",
    "split_csv",
    "split_repo_paths",
]

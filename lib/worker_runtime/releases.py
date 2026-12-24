from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

RELEASE_CONTRACT_VERSION = "1"
RELEASE_KIND = "release"
ALIAS_KIND = "alias"
LEGACY_KIND = "legacy"

_WORKER_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_VERSION = re.compile(
    r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_GIT_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_IMAGE_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_RUNTIME_ARN = re.compile(r"arn:[^:\s]+:bedrock-agentcore:[^:\s]+:\d{12}:runtime/\S+")


class ReleaseValidationError(ValueError):
    """Raised when a worker release is incomplete or not immutable."""


def _required(value: object, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ReleaseValidationError(f"{label} is required")
    return text


def validate_worker_name(worker: str) -> str:
    name = _required(worker, "worker name")
    if not _WORKER_NAME.fullmatch(name):
        raise ReleaseValidationError("worker name must use lowercase letters, digits, and hyphens")
    return name


def validate_alias_name(alias: str) -> str:
    name = _required(alias, "alias")
    if not _WORKER_NAME.fullmatch(name):
        raise ReleaseValidationError("alias must use lowercase letters, digits, and hyphens")
    return name


def validate_version(version: str) -> str:
    selected = _required(version, "version")
    if not _VERSION.fullmatch(selected):
        raise ReleaseValidationError("version must be MAJOR.MINOR.PATCH with an optional pre-release")
    return selected


def release_label(worker: str, version: str) -> str:
    return f"{validate_worker_name(worker)}-v{validate_version(version)}"


def _validate_runtime_arn(runtime_arn: str) -> str:
    selected = _required(runtime_arn, "runtime ARN")
    if not _RUNTIME_ARN.fullmatch(selected):
        raise ReleaseValidationError("runtime ARN must be an AgentCore runtime ARN")
    return selected


def _validate_image_uri(image_uri: str) -> str:
    selected = _required(image_uri, "image URI")
    if any(character.isspace() for character in selected):
        raise ReleaseValidationError("image URI must not contain whitespace")
    if "@" in selected:
        digest = selected.rsplit("@", 1)[1]
        if not _IMAGE_DIGEST.fullmatch(digest):
            raise ReleaseValidationError("image digest must be sha256:<64 lowercase hex characters>")
        return selected
    final_component = selected.rsplit("/", 1)[-1]
    if ":" not in final_component:
        raise ReleaseValidationError("image URI must include a non-latest tag or a sha256 digest")
    tag = final_component.rsplit(":", 1)[1]
    if not _IMAGE_TAG.fullmatch(tag) or tag == "latest":
        raise ReleaseValidationError("image URI must include a non-latest tag or a sha256 digest")
    return selected


def _validate_git_sha(git_sha: str) -> str:
    selected = _required(git_sha, "git SHA").lower()
    if not _GIT_SHA.fullmatch(selected):
        raise ReleaseValidationError("git SHA must be a full 40 or 64 character hexadecimal commit id")
    return selected


def _validate_sha256(value: str, label: str) -> str:
    selected = _required(value, label).lower()
    if not _SHA256.fullmatch(selected):
        raise ReleaseValidationError(f"{label} must be 64 lowercase hexadecimal characters")
    return selected


def _validate_contract_version(contract_version: str) -> str:
    selected = _required(contract_version, "contract version")
    if len(selected) > 32 or any(character.isspace() for character in selected):
        raise ReleaseValidationError("contract version must be a short non-whitespace value")
    return selected


def skill_sha256(skill_dir: str | Path) -> str:
    """Hash the skill's prompt and SKILL.md with unambiguous framing."""
    root = Path(skill_dir)
    if not root.is_dir():
        raise ReleaseValidationError(f"skill must be a directory: {root}")
    digest = hashlib.sha256()
    for name in ("prompt.md", "SKILL.md"):
        path = root / name
        if not path.is_file():
            raise ReleaseValidationError(f"skill is missing {name}: {path}")
        body = path.read_bytes()
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(len(body).to_bytes(8, "big"))
        digest.update(body)
    return digest.hexdigest()


@dataclass(frozen=True)
class WorkerRelease:
    """An immutable worker release manifest."""

    worker: str
    version: str
    runtime_arn: str
    image_uri: str
    git_sha: str
    skill_sha256: str
    model_id: str
    contract_version: str = RELEASE_CONTRACT_VERSION
    image_digest: str = ""
    created_at: str = ""

    @property
    def label(self) -> str:
        return release_label(self.worker, self.version)

    @property
    def release_id(self) -> str:
        return f"{self.worker}:{self.version}"

    def to_manifest(self) -> dict[str, object]:
        return {
            "contractVersion": self.contract_version,
            "worker": self.worker,
            "label": self.label,
            "version": self.version,
            "runtimeArn": self.runtime_arn,
            "imageUri": self.image_uri,
            "imageDigest": self.image_digest,
            "gitSha": self.git_sha,
            "skillSha256": self.skill_sha256,
            "modelId": self.model_id,
            "createdAt": self.created_at,
        }

    def to_item(self) -> dict[str, object]:
        return {
            "worker": self.label,
            "workerName": self.worker,
            "releaseLabel": self.label,
            "kind": RELEASE_KIND,
            "runtimeArn": self.runtime_arn,
            "imageUri": self.image_uri,
            "imageDigest": self.image_digest,
            "version": self.version,
            "gitSha": self.git_sha,
            "skillSha256": self.skill_sha256,
            "modelId": self.model_id,
            "contractVersion": self.contract_version,
            "createdAt": self.created_at,
            "updatedAt": self.created_at,
            "enabled": True,
            "immutable": True,
        }


def create_release(
    *,
    worker: str,
    version: str,
    runtime_arn: str,
    image_uri: str,
    git_sha: str,
    skill_sha256: str,
    model_id: str,
    contract_version: str = RELEASE_CONTRACT_VERSION,
    image_digest: str = "",
    created_at: str = "",
) -> WorkerRelease:
    """Validate and create an immutable release manifest."""
    selected_worker = validate_worker_name(worker)
    selected_version = validate_version(version)
    selected_image = _validate_image_uri(image_uri)
    selected_digest = image_digest.strip()
    if selected_digest and not _IMAGE_DIGEST.fullmatch(selected_digest):
        raise ReleaseValidationError("image digest must be sha256:<64 lowercase hex characters>")
    uri_digest = selected_image.rsplit("@", 1)[1] if "@" in selected_image else ""
    if selected_digest and uri_digest and selected_digest != uri_digest:
        raise ReleaseValidationError("image digest does not match image URI")
    if uri_digest:
        selected_digest = uri_digest
    selected_created = created_at.strip() or datetime.now(UTC).isoformat()
    return WorkerRelease(
        worker=selected_worker,
        version=selected_version,
        runtime_arn=_validate_runtime_arn(runtime_arn),
        image_uri=selected_image,
        git_sha=_validate_git_sha(git_sha),
        skill_sha256=_validate_sha256(skill_sha256, "skill SHA-256"),
        model_id=_required(model_id, "model id"),
        contract_version=_validate_contract_version(contract_version),
        image_digest=selected_digest,
        created_at=_required(selected_created, "created at"),
    )


def release_from_item(item: dict[str, object]) -> WorkerRelease | None:
    """Read a release item; return None for legacy or alias items."""
    if str(item.get("kind") or LEGACY_KIND) != RELEASE_KIND:
        return None
    created_at = str(item.get("createdAt") or "").strip()
    if not created_at:
        raise ReleaseValidationError("created at is required")
    release = create_release(
        worker=str(item.get("workerName") or ""),
        version=str(item.get("version") or ""),
        runtime_arn=str(item.get("runtimeArn") or ""),
        image_uri=str(item.get("imageUri") or ""),
        git_sha=str(item.get("gitSha") or ""),
        skill_sha256=str(item.get("skillSha256") or ""),
        model_id=str(item.get("modelId") or ""),
        contract_version=str(item.get("contractVersion") or ""),
        image_digest=str(item.get("imageDigest") or ""),
        created_at=created_at,
    )
    stored_label = str(item.get("releaseLabel") or item.get("worker") or "")
    if stored_label != release.label:
        raise ReleaseValidationError("release label does not match worker and version")
    return release


def release_manifest_json(release: WorkerRelease) -> str:
    return json.dumps(release.to_manifest(), indent=2, sort_keys=True) + "\n"


def write_release_manifest(path: str | Path, release: WorkerRelease) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(release_manifest_json(release), encoding="utf-8")


__all__ = [
    "ALIAS_KIND",
    "LEGACY_KIND",
    "RELEASE_CONTRACT_VERSION",
    "RELEASE_KIND",
    "ReleaseValidationError",
    "WorkerRelease",
    "create_release",
    "release_from_item",
    "release_label",
    "release_manifest_json",
    "skill_sha256",
    "validate_alias_name",
    "validate_version",
    "validate_worker_name",
    "write_release_manifest",
]

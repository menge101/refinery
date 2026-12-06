from __future__ import annotations

from lib.aws.apply_prompt.log import DEFAULT_LOG_LEVEL, LOG_GROUP_NAME
from lib.aws.apply_prompt.models import DEFAULT_MODEL_ID
from lib.aws.apply_prompt.npm_auth import NPM_TOKEN_SECRET_ID
from lib.worker_runtime.config import INFRASTRUCTURE_DIR, WorkerRuntimeConfig

BITBUCKET_ADMIN_SECRET_NAME = "bitbucket/agentAdminToken"
BITBUCKET_WRITE_SECRET_NAME = "bitbucket/agentWriteToken"
BITBUCKET_SECRET_NAME = BITBUCKET_WRITE_SECRET_NAME
NPM_TOKEN_SECRET_NAME = NPM_TOKEN_SECRET_ID
AGENT_RUNTIME_DEPS = ("boto3>=1.43.41",)
AGENT_RUNTIME_LIB_PACKAGES = (
    "apply_prompt",
    "apply_prompt_runtime",
    "bitbucket",
)
AGENT_RUNTIME_MODEL_FAMILIES = ("amazon.", "anthropic.claude-haiku")

APPLY_PROMPT_RUNTIME_CONFIG = WorkerRuntimeConfig(
    image_repository="apply-prompt-agent",
    image_tag="20261204100400",
    runtime_name="applyPrompt2",
    image_directory=INFRASTRUCTURE_DIR / "apply_prompt_runtime",
    environment={
        "BITBUCKET_SECRET_ID": BITBUCKET_WRITE_SECRET_NAME,
        "BITBUCKET_ADMIN_SECRET_ID": BITBUCKET_ADMIN_SECRET_NAME,
        "NPM_TOKEN_SECRET_ID": NPM_TOKEN_SECRET_NAME,
        "APPLY_PROMPT_LOG_GROUP": LOG_GROUP_NAME,
        "APPLY_PROMPT_LOG_LEVEL": DEFAULT_LOG_LEVEL,
    },
    secret_names=(
        BITBUCKET_ADMIN_SECRET_NAME,
        BITBUCKET_WRITE_SECRET_NAME,
        NPM_TOKEN_SECRET_NAME,
    ),
    model_families=AGENT_RUNTIME_MODEL_FAMILIES,
    log_group_name=LOG_GROUP_NAME,
    log_level=DEFAULT_LOG_LEVEL,
    lib_packages=AGENT_RUNTIME_LIB_PACKAGES,
    deps=AGENT_RUNTIME_DEPS,
)

AGENT_RUNTIME_IMAGE_REPOSITORY = APPLY_PROMPT_RUNTIME_CONFIG.image_repository
AGENT_RUNTIME_IMAGE_TAG = APPLY_PROMPT_RUNTIME_CONFIG.image_tag
AGENT_RUNTIME_NAME = APPLY_PROMPT_RUNTIME_CONFIG.runtime_name

__all__ = [
    "AGENT_RUNTIME_DEPS",
    "AGENT_RUNTIME_IMAGE_REPOSITORY",
    "AGENT_RUNTIME_IMAGE_TAG",
    "AGENT_RUNTIME_LIB_PACKAGES",
    "AGENT_RUNTIME_MODEL_FAMILIES",
    "AGENT_RUNTIME_NAME",
    "APPLY_PROMPT_RUNTIME_CONFIG",
    "BITBUCKET_ADMIN_SECRET_NAME",
    "BITBUCKET_SECRET_NAME",
    "BITBUCKET_WRITE_SECRET_NAME",
    "DEFAULT_MODEL_ID",
    "NPM_TOKEN_SECRET_NAME",
]

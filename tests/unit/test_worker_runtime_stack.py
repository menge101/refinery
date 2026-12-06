from __future__ import annotations

from pathlib import Path

import aws_cdk as core
import aws_cdk.assertions as assertions

from infrastructure.apply_prompt_stack import (
    ApplyPromptStack,
    agent_runtime_dockerfile_text,
    agent_runtime_image_build_command,
    agent_runtime_image_uri,
)
from lib.worker_runtime.config import DEFAULT_WORKER_RUNTIME, WorkerRuntimeConfig

ACCOUNT = "779846793683"


def _custom_runtime() -> WorkerRuntimeConfig:
    return WorkerRuntimeConfig(
        image_repository="custom-worker",
        image_tag="v1",
        runtime_name="customWorker",
        image_directory=Path("/tmp/worker-image"),
        environment={"WORKER_MODULE": "lib.workers.web:run"},
        secret_names=(),
        model_families=(),
        log_group_name="/aws/custom/worker",
        log_level="DEBUG",
    )


def _template(runtime: WorkerRuntimeConfig) -> assertions.Template:
    app = core.App()
    return assertions.Template.from_stack(
        ApplyPromptStack(
            app,
            "WorkerStack",
            runtime_config=runtime,
            attach_agent_runtime=True,
            env=core.Environment(account=ACCOUNT, region="us-east-1"),
        )
    )


def test_stack_uses_runtime_config() -> None:
    template = _template(_custom_runtime())
    template.has_resource_properties(
        "AWS::ECR::Repository",
        {"RepositoryName": "custom-worker"},
    )
    template.has_resource_properties(
        "AWS::BedrockAgentCore::Runtime",
        {"AgentRuntimeName": "customWorker"},
    )
    template.has_resource_properties(
        "AWS::Logs::LogGroup",
        {"LogGroupName": "/aws/custom/worker"},
    )
    rendered = str(template.find_resources("AWS::BedrockAgentCore::Runtime"))
    assert "WORKER_MODULE" in rendered
    assert "lib.workers.web:run" in rendered
    assert "LOG_GROUP" in rendered
    assert "/aws/custom/worker" in rendered
    policies = str(template.find_resources("AWS::IAM::Policy"))
    assert "secretsmanager:GetSecretValue" not in policies
    assert "bedrock:InvokeModel" not in policies


def test_stack_defaults_to_generic_runtime() -> None:
    template = _template(DEFAULT_WORKER_RUNTIME)
    template.has_resource_properties(
        "AWS::ECR::Repository",
        {"RepositoryName": DEFAULT_WORKER_RUNTIME.image_repository},
    )
    template.has_resource_properties(
        "AWS::BedrockAgentCore::Runtime",
        {"AgentRuntimeName": DEFAULT_WORKER_RUNTIME.runtime_name},
    )


def test_runtime_helpers_use_default_config() -> None:
    assert "python:3.15" in agent_runtime_dockerfile_text()
    command = agent_runtime_image_build_command("worker:v1")
    assert command[-1] == str(DEFAULT_WORKER_RUNTIME.image_directory)
    uri = agent_runtime_image_uri(account=ACCOUNT, region="us-east-1")
    assert DEFAULT_WORKER_RUNTIME.image_repository in uri
    assert DEFAULT_WORKER_RUNTIME.image_tag in uri

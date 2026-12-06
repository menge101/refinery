from functools import cache

import aws_cdk as core
import aws_cdk.assertions as assertions
import pytest

from infrastructure.apply_prompt_stack import (
    AGENT_RUNTIME_ATTACH,
    DEFAULT_MAX_CONCURRENCY,
    RUNS_BUCKET_NAME,
    ApplyPromptStack,
)
from lib.aws.apply_prompt.log import DEFAULT_LOG_LEVEL, LOG_GROUP_ENV, LOG_GROUP_NAME, LOG_LEVEL_ENV
from lib.aws.apply_prompt.models import DEFAULT_MODEL_ID
from lib.aws.apply_prompt.runtime_config import (
    AGENT_RUNTIME_IMAGE_REPOSITORY,
    AGENT_RUNTIME_IMAGE_TAG,
    AGENT_RUNTIME_MODEL_FAMILIES,
    AGENT_RUNTIME_NAME,
    APPLY_PROMPT_RUNTIME_CONFIG,
    BITBUCKET_ADMIN_SECRET_NAME,
    BITBUCKET_SECRET_NAME,
    BITBUCKET_WRITE_SECRET_NAME,
    NPM_TOKEN_SECRET_NAME,
)

ACCOUNT = "779846793683"


def _stack(
    *,
    runs_bucket_name: str = RUNS_BUCKET_NAME,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    attach_agent_runtime: bool = True,
) -> ApplyPromptStack:
    app = core.App()
    return ApplyPromptStack(
        app,
        "ApplyPromptStack",
        runs_bucket_name=runs_bucket_name,
        max_concurrency=max_concurrency,
        attach_agent_runtime=attach_agent_runtime,
        runtime_config=APPLY_PROMPT_RUNTIME_CONFIG,
        env=core.Environment(account=ACCOUNT, region="us-east-1"),
    )


@cache
def _template() -> assertions.Template:
    return assertions.Template.from_stack(_stack())


def test_stack_wires_topic_machine_runtime_and_bucket() -> None:
    template = _template()
    template.resource_count_is("AWS::SNS::Topic", 1)
    template.resource_count_is("AWS::StepFunctions::StateMachine", 1)
    template.resource_count_is("AWS::BedrockAgentCore::Runtime", 1)
    template.resource_count_is("AWS::ECR::Repository", 1)
    template.resource_count_is("AWS::DynamoDB::Table", 1)
    template.resource_count_is("AWS::Lambda::Function", 4)
    template.has_resource_properties("AWS::S3::Bucket", {"BucketName": RUNS_BUCKET_NAME})
    template.has_resource_properties(
        "AWS::ECR::Repository",
        {
            "RepositoryName": AGENT_RUNTIME_IMAGE_REPOSITORY,
            "ImageScanningConfiguration": {"ScanOnPush": True},
            "ImageTagMutability": "IMMUTABLE",
        },
    )
    template.has_output("RunsBucketName", {"Value": RUNS_BUCKET_NAME})
    template.has_output("WorkerRegistryTableName", assertions.Match.any_value())
    template.has_output("JobsTopicArn", assertions.Match.any_value())
    template.has_output("StateMachineArn", assertions.Match.any_value())
    template.has_output("AgentRuntimeArn", assertions.Match.any_value())
    template.has_output("AgentLogGroupName", {"Value": LOG_GROUP_NAME})
    template.has_output("AgentRepositoryUri", assertions.Match.any_value())
    template.has_output("AgentImageUri", assertions.Match.any_value())
    assert AGENT_RUNTIME_IMAGE_TAG in str(template.find_outputs("AgentImageUri"))
    assert AGENT_RUNTIME_ATTACH is False
    template.resource_count_is("AWS::Logs::LogGroup", 2)
    template.has_resource_properties("AWS::Logs::LogGroup", {"LogGroupName": LOG_GROUP_NAME})


def test_bucket_is_private_encrypted_versioned_and_destroyed() -> None:
    buckets = _template().find_resources("AWS::S3::Bucket")
    body = next(iter(buckets.values()))
    props = body["Properties"]
    assert body.get("DeletionPolicy", "Delete") == "Delete"
    assert props["PublicAccessBlockConfiguration"]["RestrictPublicBuckets"] is True
    assert (
        props["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]["ServerSideEncryptionByDefault"][
            "SSEAlgorithm"
        ]
        == "AES256"
    )
    assert props["VersioningConfiguration"] == {"Status": "Enabled"}


def test_state_machine_uses_map_and_task_token() -> None:
    machine = next(iter(_template().find_resources("AWS::StepFunctions::StateMachine").values()))
    definition = machine["Properties"]["DefinitionString"]
    text = definition if isinstance(definition, str) else str(definition)
    assert "waitForTaskToken" in text
    assert "PerRepo" in text
    assert "skill" in text
    assert "prompt" in text
    assert (
        f'"MaxConcurrency":{DEFAULT_MAX_CONCURRENCY}' in text or f'"MaxConcurrency": {DEFAULT_MAX_CONCURRENCY}' in text
    )


def test_dispatch_lambda_timeout_covers_agentcore_invoke() -> None:
    functions = _template().find_resources("AWS::Lambda::Function")
    dispatch = next(
        body for body in functions.values() if body["Properties"]["Handler"] == "worker_runtime.dispatch.handler"
    )
    assert dispatch["Properties"]["Timeout"] == 900


def test_runtime_uses_http_container_and_callback_permissions() -> None:
    template = _template()
    runtime = next(iter(template.find_resources("AWS::BedrockAgentCore::Runtime").values()))
    props = runtime["Properties"]
    assert props["AgentRuntimeName"] == AGENT_RUNTIME_NAME
    assert AGENT_RUNTIME_NAME != "applyPrompt"
    assert props["ProtocolConfiguration"] == "HTTP"
    artifact = props["AgentRuntimeArtifact"]
    assert "ContainerConfiguration" in artifact
    assert "ContainerUri" in artifact["ContainerConfiguration"]
    assert "CodeConfiguration" not in artifact
    assert "PYTHON_3_13" not in str(artifact)
    rendered_artifact = str(artifact)
    assert "AgentImageRepo" in rendered_artifact
    assert AGENT_RUNTIME_IMAGE_TAG in rendered_artifact
    assert AGENT_RUNTIME_IMAGE_TAG != "latest"
    policies = template.find_resources("AWS::IAM::Policy")
    rendered = str(policies)
    assert "states:SendTaskSuccess" in rendered
    assert "bedrock-agentcore:InvokeAgentRuntime" in rendered
    assert "secretsmanager:GetSecretValue" in rendered
    assert "dynamodb:GetItem" in rendered
    assert "sns:Publish" in rendered
    assert BITBUCKET_SECRET_NAME in rendered
    assert BITBUCKET_ADMIN_SECRET_NAME in rendered
    assert BITBUCKET_WRITE_SECRET_NAME in rendered
    assert NPM_TOKEN_SECRET_NAME in rendered
    assert "agent_tokens" not in rendered
    assert DEFAULT_MODEL_ID == "amazon.nova-pro-v1:0"
    assert AGENT_RUNTIME_MODEL_FAMILIES == ("amazon.", "anthropic.claude-haiku")
    assert "foundation-model/amazon.*" in rendered
    assert "inference-profile/*amazon.*" in rendered
    assert "foundation-model/anthropic.claude-haiku*" in rendered
    assert "inference-profile/*anthropic.claude-haiku*" in rendered
    assert "foundation-model/anthropic.claude-sonnet" not in rendered
    runtime_env = str(template.find_resources("AWS::BedrockAgentCore::Runtime"))
    assert DEFAULT_MODEL_ID in runtime_env
    assert "BITBUCKET_ADMIN_SECRET_ID" in runtime_env
    assert BITBUCKET_ADMIN_SECRET_NAME in runtime_env
    assert BITBUCKET_WRITE_SECRET_NAME in runtime_env
    assert "NPM_TOKEN_SECRET_ID" in runtime_env
    assert NPM_TOKEN_SECRET_NAME in runtime_env
    assert LOG_GROUP_ENV in runtime_env
    assert LOG_LEVEL_ENV in runtime_env
    assert LOG_GROUP_NAME in runtime_env
    assert DEFAULT_LOG_LEVEL in runtime_env
    assert "JOBS_TOPIC_ARN" in runtime_env
    assert "WORKER_REGISTRY_TABLE" in str(template.find_resources("AWS::Lambda::Function"))
    assert "logs:PutLogEvents" in rendered
    assert "ecr:BatchGetImage" in rendered or "ecr:GetDownloadUrlForLayer" in rendered
    lambdas = str(template.find_resources("AWS::Lambda::Function"))
    assert DEFAULT_MODEL_ID in lambdas


def test_first_deploy_creates_repo_without_runtime() -> None:
    template = assertions.Template.from_stack(_stack(attach_agent_runtime=False))
    template.resource_count_is("AWS::ECR::Repository", 1)
    template.resource_count_is("AWS::BedrockAgentCore::Runtime", 0)
    template.has_output("AgentRepositoryUri", assertions.Match.any_value())
    template.has_output("AgentImageUri", assertions.Match.any_value())
    assert "AgentRuntimeArn" not in template.find_outputs("*")


def test_owned_resources_use_destroy_deletion_policy() -> None:
    template = _template()
    retained = [
        logical_id
        for logical_id, body in template.to_json()["Resources"].items()
        if body.get("DeletionPolicy") == "Retain" or body.get("UpdateReplacePolicy") == "Retain"
    ]
    assert retained == []
    ecr_repo = next(iter(template.find_resources("AWS::ECR::Repository").values()))
    assert ecr_repo["Properties"].get("EmptyOnDelete") is True


def test_rejects_empty_names_and_concurrency() -> None:
    with pytest.raises(ValueError, match="runs_bucket_name"):
        _stack(runs_bucket_name=" ")
    with pytest.raises(ValueError, match="max_concurrency"):
        _stack(max_concurrency=0)
    with pytest.raises(ValueError, match="worker_registry_table_name"):
        app = core.App()
        ApplyPromptStack(
            app,
            "ApplyPromptStackEmptyRegistry",
            worker_registry_table_name=" ",
            runtime_config=APPLY_PROMPT_RUNTIME_CONFIG,
            env=core.Environment(account=ACCOUNT, region="us-east-1"),
        )

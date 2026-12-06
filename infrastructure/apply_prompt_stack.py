"""Step Functions fan-out for bitbucket.apply-prompt via AgentCore.

SNS job message → start Lambda → Standard workflow Map (waitForTaskToken) →
dispatch Lambda InvokeAgentRuntime (does not wait for the agent) → AgentCore
calls SendTaskSuccess → summarize Lambda writes S3 summary.

Does not create Bitbucket or npm token secrets. Grants AgentCore
``GetSecretValue`` on ``bitbucket/agentAdminToken`` (branch-protection),
``bitbucket/agentWriteToken`` (file prompts), and ``npm/access_token``
(private npm installs). ``BITBUCKET_SECRET_ID`` is the write token;
``BITBUCKET_ADMIN_SECRET_ID`` is the admin token; ``NPM_TOKEN_SECRET_ID``
is the npm registry token.
AgentCore runs an ARM64 container (Python 3.15, Node 22, git) with
``apply_prompt``, ``apply_prompt_runtime``, ``bitbucket``, and
``AGENT_RUNTIME_DEPS``, and runs ``process_one`` for each Map slug. The stack
owns ECR ``apply-prompt-agent``. First deploy creates the repo with
``AGENT_RUNTIME_ATTACH`` false. Build and push the image from a laptop, set
``AGENT_RUNTIME_ATTACH`` true (and bump ``AGENT_RUNTIME_IMAGE_TAG``), then
deploy again. Pipelines does not run Docker. Start the state machine by
publishing JSON to the jobs topic (prompt/skill/files are job fields; S3
bundle load is not in this slice).
"""

from __future__ import annotations

from pathlib import Path
from typing import cast

from aws_cdk import CfnOutput, Duration, Environment, RemovalPolicy, Stack, Tags
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_ecr as ecr
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as lambda_events
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as sfn_tasks
from constructs import Construct

from lib.aws.apply_prompt.log import DEFAULT_LOG_LEVEL, LOG_GROUP_ENV, LOG_GROUP_NAME, LOG_LEVEL_ENV
from lib.aws.apply_prompt.models import DEFAULT_MODEL_ID
from lib.aws.apply_prompt.npm_auth import NPM_TOKEN_SECRET_ID

from .utils import apply_owned_removal_policy

REPO_ROOT = Path(__file__).resolve().parent.parent
LIB_DIR = REPO_ROOT / "lib"
HANDLERS_DIR = LIB_DIR / "aws" / "apply_prompt_runtime"
AGENT_RUNTIME_IMAGE_DIR = Path(__file__).resolve().parent / "apply_prompt_runtime"
AGENT_RUNTIME_DOCKERFILE = AGENT_RUNTIME_IMAGE_DIR / "Dockerfile"
AGENT_RUNTIME_PLATFORM = "linux/arm64"
AGENT_RUNTIME_IMAGE_REPOSITORY = "apply-prompt-agent"
# Unique in the account/region. Bump if a prior runtime is stuck DELETING.
AGENT_RUNTIME_NAME = "applyPrompt2"
# Unique tag of the image already in ECR. Bump after each local push; never "latest".
AGENT_RUNTIME_IMAGE_TAG = "20261204100400"
# False until the repo exists and that tag has been pushed; then True.
AGENT_RUNTIME_ATTACH = True
RUNS_BUCKET_NAME = "apply-prompt-runs-779846793683-us-east-1"
BITBUCKET_ADMIN_SECRET_NAME = "bitbucket/agentAdminToken"
BITBUCKET_WRITE_SECRET_NAME = "bitbucket/agentWriteToken"
BITBUCKET_SECRET_NAME = BITBUCKET_WRITE_SECRET_NAME
NPM_TOKEN_SECRET_NAME = NPM_TOKEN_SECRET_ID
# Map fan-out for this stack only (Bitbucket rate limits). Not an AWS Map cap.
DEFAULT_MAX_CONCURRENCY = 8
AGENT_RUNTIME_DEPS: tuple[str, ...] = ("boto3>=1.43.41",)
AGENT_RUNTIME_MODEL_FAMILIES: tuple[str, ...] = ("amazon.", "anthropic.claude-haiku")
AGENT_RUNTIME_LIB_PACKAGES: tuple[str, ...] = (
    "apply_prompt",
    "apply_prompt_runtime",
    "bitbucket",
)
JOB_PATHS = (
    "prompt",
    "files",
    "skill",
    "workspace",
    "secretId",
    "secretKey",
    "account",
    "modelId",
    "branch",
)


def agent_runtime_dockerfile_text() -> str:
    return AGENT_RUNTIME_DOCKERFILE.read_text(encoding="utf-8")


def agent_runtime_image_build_command(tag: str) -> list[str]:
    name = tag.strip()
    if not name:
        raise ValueError("tag is required")
    return [
        "docker",
        "buildx",
        "build",
        "--platform",
        AGENT_RUNTIME_PLATFORM,
        "--provenance=false",
        "--sbom=false",
        "--load",
        "--build-context",
        f"src={LIB_DIR}",
        "-t",
        name,
        str(AGENT_RUNTIME_IMAGE_DIR),
    ]


def agent_runtime_image_uri(*, account: str, region: str, tag: str | None = None) -> str:
    selected = _require_image_tag(AGENT_RUNTIME_IMAGE_TAG if tag is None else tag)
    acct = account.strip()
    selected_region = region.strip()
    if not acct or not selected_region:
        raise ValueError("account and region are required")
    return f"{acct}.dkr.ecr.{selected_region}.amazonaws.com/{AGENT_RUNTIME_IMAGE_REPOSITORY}:{selected}"


def _require_image_tag(tag: str) -> str:
    selected = tag.strip()
    if not selected or selected == "latest":
        raise ValueError("image tag is required and must not be latest")
    return selected


def _job_json_paths() -> dict[str, object]:
    return {key: sfn.JsonPath.string_at(f"$.{key}") for key in JOB_PATHS}


class ApplyPromptStack(Stack):
    """Orchestration + AgentCore runtime for per-repo apply-prompt jobs."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        runs_bucket_name: str = RUNS_BUCKET_NAME,
        bitbucket_secret_name: str = BITBUCKET_SECRET_NAME,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        model_id: str = DEFAULT_MODEL_ID,
        attach_agent_runtime: bool | None = None,
        env: Environment | None = None,
    ) -> None:
        super().__init__(scope, construct_id, env=env)
        bucket_name = runs_bucket_name.strip()
        secret_name = bitbucket_secret_name.strip()
        selected_model = model_id.strip() or DEFAULT_MODEL_ID
        if not bucket_name:
            raise ValueError("runs_bucket_name is required")
        if not secret_name:
            raise ValueError("bitbucket_secret_name is required")
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        image_tag = _require_image_tag(AGENT_RUNTIME_IMAGE_TAG)
        attach = AGENT_RUNTIME_ATTACH if attach_agent_runtime is None else attach_agent_runtime

        self.runs_bucket = s3.Bucket(
            self,
            "Runs",
            bucket_name=bucket_name,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
            versioned=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
            lifecycle_rules=[
                s3.LifecycleRule(abort_incomplete_multipart_upload_after=Duration.days(7)),
            ],
        )
        Tags.of(self.runs_bucket).add("purpose", "apply-prompt-runs")

        secret = secretsmanager.Secret.from_secret_name_v2(self, "BitbucketToken", secret_name)

        handler_code = lambda_.Code.from_asset(str(HANDLERS_DIR))
        start_fn = lambda_.Function(
            self,
            "StartFn",
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="start.handler",
            code=handler_code,
            timeout=Duration.minutes(1),
            description="SNS/direct start of the apply-prompt state machine",
        )
        dispatch_fn = lambda_.Function(
            self,
            "DispatchFn",
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="dispatch.handler",
            code=handler_code,
            timeout=Duration.minutes(15),
            description="InvokeAgentRuntime for one repo; SDK waits until AgentCore returns",
        )
        summarize_fn = lambda_.Function(
            self,
            "SummarizeFn",
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="summarize.handler",
            code=handler_code,
            timeout=Duration.minutes(2),
            description="Write apply-prompt run summary and repos.txt to S3",
        )
        self.runs_bucket.grant_read_write(summarize_fn)
        summarize_fn.add_environment("RUNS_BUCKET", self.runs_bucket.bucket_name)

        dispatch_task = sfn_tasks.LambdaInvoke(
            self,
            "DispatchAgent",
            lambda_function=cast(lambda_.IFunction, dispatch_fn),
            integration_pattern=sfn.IntegrationPattern.WAIT_FOR_TASK_TOKEN,
            payload=sfn.TaskInput.from_object(
                {
                    "taskToken": sfn.JsonPath.task_token,
                    "slug": sfn.JsonPath.string_at("$.slug"),
                    "runId": sfn.JsonPath.string_at("$.runId"),
                    "mode": sfn.JsonPath.string_at("$.mode"),
                    "bundleUri": sfn.JsonPath.string_at("$.bundleUri"),
                    **_job_json_paths(),
                }
            ),
            heartbeat_timeout=sfn.Timeout.duration(Duration.minutes(15)),
            task_timeout=sfn.Timeout.duration(Duration.hours(2)),
            retry_on_service_exceptions=False,
        )
        per_repo = sfn.Map(
            self,
            "PerRepo",
            items_path=sfn.JsonPath.string_at("$.slugs"),
            max_concurrency=max_concurrency,
            result_path="$.outcomes",
            item_selector={
                "slug": sfn.JsonPath.string_at("$$.Map.Item.Value"),
                "runId": sfn.JsonPath.string_at("$.runId"),
                "mode": sfn.JsonPath.string_at("$.mode"),
                "bundleUri": sfn.JsonPath.string_at("$.bundleUri"),
                **_job_json_paths(),
            },
        )
        per_repo.item_processor(dispatch_task)
        summarize_task = sfn_tasks.LambdaInvoke(
            self,
            "Summarize",
            lambda_function=cast(lambda_.IFunction, summarize_fn),
            payload=sfn.TaskInput.from_object(
                {
                    "runId": sfn.JsonPath.string_at("$.runId"),
                    "mode": sfn.JsonPath.string_at("$.mode"),
                    "bundleUri": sfn.JsonPath.string_at("$.bundleUri"),
                    "outcomes": sfn.JsonPath.object_at("$.outcomes"),
                }
            ),
            payload_response_only=True,
        )
        definition = per_repo.next(summarize_task).next(sfn.Succeed(self, "Done"))
        log_group = logs.LogGroup(
            self,
            "MachineLogs",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.state_machine = sfn.StateMachine(
            self,
            "Machine",
            definition_body=sfn.DefinitionBody.from_chainable(definition),
            state_machine_type=sfn.StateMachineType.STANDARD,
            tracing_enabled=True,
            logs=sfn.LogOptions(
                destination=log_group,
                level=sfn.LogLevel.ALL,
                include_execution_data=True,
            ),
        )
        start_fn.add_environment("STATE_MACHINE_ARN", self.state_machine.state_machine_arn)
        start_fn.add_environment("MODEL_ID", selected_model)
        dispatch_fn.add_environment("MODEL_ID", selected_model)
        self.state_machine.grant_start_execution(start_fn)

        self.agent_image_repo = ecr.Repository(
            self,
            "AgentImageRepo",
            repository_name=AGENT_RUNTIME_IMAGE_REPOSITORY,
            image_scan_on_push=True,
            image_tag_mutability=ecr.TagMutability.IMMUTABLE,
            empty_on_delete=True,
            removal_policy=RemovalPolicy.DESTROY,
        )
        agent_logs = logs.LogGroup(
            self,
            "AgentLogs",
            log_group_name=LOG_GROUP_NAME,
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.agent_runtime: agentcore.Runtime | None = None
        agent_runtime_arn: str | None = None
        if attach:
            runtime = self._attach_agent_runtime(
                image_tag=image_tag,
                dispatch_fn=dispatch_fn,
                secret=secret,
                secret_name=secret_name,
                selected_model=selected_model,
                agent_logs=agent_logs,
            )
            self.agent_runtime = runtime
            agent_runtime_arn = runtime.agent_runtime_arn

        self.jobs_topic = sns.Topic(self, "Jobs", display_name="apply-prompt-jobs")
        start_fn.add_event_source(lambda_events.SnsEventSource(cast(sns.ITopic, self.jobs_topic)))
        self.jobs_topic.add_to_resource_policy(
            iam.PolicyStatement(
                sid="DenyInsecureSns",
                effect=iam.Effect.DENY,
                principals=[cast(iam.IPrincipal, iam.AnyPrincipal())],
                actions=["sns:Publish"],
                resources=[self.jobs_topic.topic_arn],
                conditions={"Bool": {"aws:SecureTransport": "false"}},
            )
        )
        self.jobs_topic.add_to_resource_policy(
            iam.PolicyStatement(
                sid="AllowAccountPublish",
                effect=iam.Effect.ALLOW,
                principals=[cast(iam.IPrincipal, iam.AccountPrincipal(self.account))],
                actions=["sns:Publish"],
                resources=[self.jobs_topic.topic_arn],
            )
        )

        apply_owned_removal_policy(self, RemovalPolicy.DESTROY)

        Tags.of(self).add("environment", "administration")
        Tags.of(self).add("source_code", "https://bitbucket.org/mavenmachines/infrastructure")
        Tags.of(self).add("source_language", "python")
        Tags.of(self).add("purpose", "apply-prompt Step Functions orchestration")

        CfnOutput(self, "JobsTopicArn", value=self.jobs_topic.topic_arn)
        CfnOutput(self, "StateMachineArn", value=self.state_machine.state_machine_arn)
        CfnOutput(self, "RunsBucketName", value=bucket_name)
        CfnOutput(self, "AgentLogGroupName", value=LOG_GROUP_NAME)
        CfnOutput(self, "AgentRepositoryUri", value=self.agent_image_repo.repository_uri)
        CfnOutput(
            self,
            "AgentImageUri",
            value=f"{self.agent_image_repo.repository_uri}:{image_tag}",
        )
        if agent_runtime_arn is not None:
            CfnOutput(self, "AgentRuntimeArn", value=agent_runtime_arn)

    def _attach_agent_runtime(
        self,
        *,
        image_tag: str,
        dispatch_fn: lambda_.Function,
        secret: secretsmanager.ISecret,
        secret_name: str,
        selected_model: str,
        agent_logs: logs.LogGroup,
    ) -> agentcore.Runtime:
        artifact = agentcore.AgentRuntimeArtifact.from_ecr_repository(self.agent_image_repo, image_tag)
        runtime = agentcore.Runtime(
            self,
            "AgentRuntime2",
            runtime_name=AGENT_RUNTIME_NAME,
            description="Per-repo apply-prompt worker (task-token callback)",
            agent_runtime_artifact=artifact,
            network_configuration=agentcore.RuntimeNetworkConfiguration.using_public_network(),
            protocol_configuration=agentcore.ProtocolType.HTTP,
            environment_variables={
                "RUNS_BUCKET": self.runs_bucket.bucket_name,
                "BITBUCKET_SECRET_ID": secret_name,
                "BITBUCKET_ADMIN_SECRET_ID": BITBUCKET_ADMIN_SECRET_NAME,
                "NPM_TOKEN_SECRET_ID": NPM_TOKEN_SECRET_NAME,
                "MODEL_ID": selected_model,
                LOG_GROUP_ENV: LOG_GROUP_NAME,
                LOG_LEVEL_ENV: DEFAULT_LOG_LEVEL,
            },
        )
        dispatch_fn.add_environment("AGENT_RUNTIME_ARN", runtime.agent_runtime_arn)
        runtime.grant_invoke(dispatch_fn)
        self.runs_bucket.grant_read_write(runtime.role)
        agent_logs.grant_write(runtime.role)
        self.agent_image_repo.grant_pull(runtime.role)
        secret.grant_read(runtime.role)
        for construct_id, extra_name in (
            ("BitbucketAdminToken", BITBUCKET_ADMIN_SECRET_NAME),
            ("BitbucketWriteToken", BITBUCKET_WRITE_SECRET_NAME),
            ("NpmAccessToken", NPM_TOKEN_SECRET_NAME),
        ):
            if extra_name == secret_name:
                continue
            extra = secretsmanager.Secret.from_secret_name_v2(self, construct_id, extra_name)
            extra.grant_read(runtime.role)
        runtime.add_to_role_policy(
            iam.PolicyStatement(
                sid="SendTaskCallback",
                actions=["states:SendTaskSuccess", "states:SendTaskFailure", "states:SendTaskHeartbeat"],
                resources=["*"],
            )
        )
        model_resources: list[str] = []
        for family in AGENT_RUNTIME_MODEL_FAMILIES:
            model_resources.append(f"arn:aws:bedrock:*::foundation-model/{family}*")
            model_resources.append(f"arn:aws:bedrock:*:{self.account}:inference-profile/*{family}*")
        runtime.add_to_role_policy(
            iam.PolicyStatement(
                sid="InvokeApplyPromptModel",
                actions=[
                    "bedrock:InvokeModel",
                    "bedrock:InvokeModelWithResponseStream",
                    "bedrock:CountTokens",
                    "bedrock:GetInferenceProfile",
                ],
                resources=model_resources,
            )
        )
        return runtime


__all__ = [
    "AGENT_RUNTIME_DEPS",
    "AGENT_RUNTIME_DOCKERFILE",
    "AGENT_RUNTIME_IMAGE_DIR",
    "AGENT_RUNTIME_ATTACH",
    "AGENT_RUNTIME_NAME",
    "AGENT_RUNTIME_IMAGE_REPOSITORY",
    "AGENT_RUNTIME_IMAGE_TAG",
    "AGENT_RUNTIME_LIB_PACKAGES",
    "AGENT_RUNTIME_PLATFORM",
    "AGENT_RUNTIME_MODEL_FAMILIES",
    "DEFAULT_MODEL_ID",
    "BITBUCKET_ADMIN_SECRET_NAME",
    "BITBUCKET_SECRET_NAME",
    "BITBUCKET_WRITE_SECRET_NAME",
    "NPM_TOKEN_SECRET_NAME",
    "DEFAULT_MAX_CONCURRENCY",
    "RUNS_BUCKET_NAME",
    "ApplyPromptStack",
    "agent_runtime_dockerfile_text",
    "agent_runtime_image_build_command",
    "agent_runtime_image_uri",
]

"""Step Functions fan-out for skilled worker jobs via AgentCore.

SNS job message -> start Lambda -> Standard workflow Map (waitForTaskToken) ->
dispatch Lambda InvokeAgentRuntime (does not wait for the worker) -> AgentCore
calls SendTaskSuccess -> summarize Lambda writes S3 summary.

The stack is runtime-agnostic. A ``WorkerRuntimeConfig`` selects the container
image, runtime name, environment, secrets, and model access. The image owns the
work; the stack only supplies jobs and collects results. The existing
apply-prompt worker is one runtime configuration, not a stack requirement.
"""

from __future__ import annotations

from typing import cast

from aws_cdk import CfnOutput, Duration, Environment, RemovalPolicy, Stack, Tags
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_ecr as ecr
from aws_cdk import aws_dynamodb as dynamodb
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

from lib.worker_runtime.config import (
    DEFAULT_MODEL_ID,
    DEFAULT_WORKER_REGISTRY_TABLE,
    DEFAULT_WORKER_RUNTIME,
    LIB_DIR,
    WorkerRuntimeConfig,
)

from .utils import apply_owned_removal_policy

HANDLERS_DIR = LIB_DIR / "worker_runtime"
RUNS_BUCKET_NAME = "apply-prompt-runs-779846793683-us-east-1"
DEFAULT_MAX_CONCURRENCY = 8
AGENT_RUNTIME_IMAGE_REPOSITORY = DEFAULT_WORKER_RUNTIME.image_repository
AGENT_RUNTIME_IMAGE_TAG = DEFAULT_WORKER_RUNTIME.image_tag
AGENT_RUNTIME_NAME = DEFAULT_WORKER_RUNTIME.runtime_name
AGENT_RUNTIME_PLATFORM = DEFAULT_WORKER_RUNTIME.platform
AGENT_RUNTIME_IMAGE_DIR = DEFAULT_WORKER_RUNTIME.image_directory
AGENT_RUNTIME_DOCKERFILE = AGENT_RUNTIME_IMAGE_DIR / "Dockerfile"
# False until the runtime image exists in ECR; flip after the first push.
AGENT_RUNTIME_ATTACH = False


def agent_runtime_dockerfile_text(runtime: WorkerRuntimeConfig | None = None) -> str:
    selected = runtime or DEFAULT_WORKER_RUNTIME
    return (selected.image_directory / "Dockerfile").read_text(encoding="utf-8")


def agent_runtime_image_build_command(
    tag: str,
    runtime: WorkerRuntimeConfig | None = None,
) -> list[str]:
    selected = runtime or DEFAULT_WORKER_RUNTIME
    name = tag.strip()
    if not name:
        raise ValueError("tag is required")
    return [
        "docker",
        "buildx",
        "build",
        "--platform",
        selected.platform,
        "--provenance=false",
        "--sbom=false",
        "--load",
        "--build-context",
        f"src={LIB_DIR}",
        "-t",
        name,
        str(selected.image_directory),
    ]


def agent_runtime_image_uri(
    *,
    account: str,
    region: str,
    tag: str | None = None,
    runtime: WorkerRuntimeConfig | None = None,
) -> str:
    selected = runtime or DEFAULT_WORKER_RUNTIME
    image_tag = _require_image_tag(selected.image_tag if tag is None else tag)
    acct = account.strip()
    selected_region = region.strip()
    if not acct or not selected_region:
        raise ValueError("account and region are required")
    return f"{acct}.dkr.ecr.{selected_region}.amazonaws.com/{selected.image_repository}:{image_tag}"


def _require_image_tag(tag: str) -> str:
    selected = tag.strip()
    if not selected or selected == "latest":
        raise ValueError("image tag is required and must not be latest")
    return selected


def _job_fields() -> dict[str, object]:
    return {
        "slug": sfn.JsonPath.string_at("$.job.slug"),
        "mode": sfn.JsonPath.string_at("$.job.mode"),
        "bundleUri": sfn.JsonPath.string_at("$.job.bundleUri"),
        "prompt": sfn.JsonPath.string_at("$.job.prompt"),
        "files": sfn.JsonPath.string_at("$.job.files"),
        "skill": sfn.JsonPath.string_at("$.job.skill"),
        "workspace": sfn.JsonPath.string_at("$.job.workspace"),
        "secretId": sfn.JsonPath.string_at("$.job.secretId"),
        "secretKey": sfn.JsonPath.string_at("$.job.secretKey"),
        "account": sfn.JsonPath.string_at("$.job.account"),
        "modelId": sfn.JsonPath.string_at("$.job.modelId"),
        "branch": sfn.JsonPath.string_at("$.job.branch"),
        "input": sfn.JsonPath.object_at("$.job.input"),
    }


class ApplyPromptStack(Stack):
    """Job orchestration plus a configurable AgentCore worker runtime."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        runs_bucket_name: str = RUNS_BUCKET_NAME,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        model_id: str = DEFAULT_MODEL_ID,
        attach_agent_runtime: bool | None = None,
        runtime_config: WorkerRuntimeConfig | None = None,
        worker_registry_table_name: str = DEFAULT_WORKER_REGISTRY_TABLE,
        env: Environment | None = None,
    ) -> None:
        super().__init__(scope, construct_id, env=env)
        self.runtime_config = runtime_config or DEFAULT_WORKER_RUNTIME
        bucket_name = runs_bucket_name.strip()
        selected_model = model_id.strip() or DEFAULT_MODEL_ID
        if not bucket_name:
            raise ValueError("runs_bucket_name is required")
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        registry_table_name = worker_registry_table_name.strip()
        if not registry_table_name:
            raise ValueError("worker_registry_table_name is required")
        image_tag = _require_image_tag(self.runtime_config.image_tag)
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
        Tags.of(self.runs_bucket).add("purpose", "worker-runs")

        self.worker_registry = dynamodb.Table(
            self,
            "WorkerRegistry",
            table_name=registry_table_name,
            partition_key=dynamodb.Attribute(name="worker", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.jobs_topic = sns.Topic(self, "Jobs", display_name="skilled-worker-jobs")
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

        handler_code = lambda_.Code.from_asset(str(LIB_DIR))
        start_fn = lambda_.Function(
            self,
            "StartFn",
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="worker_runtime.start.handler",
            code=handler_code,
            timeout=Duration.minutes(1),
            description="SNS/direct start of the worker state machine",
        )
        dispatch_fn = lambda_.Function(
            self,
            "DispatchFn",
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="worker_runtime.dispatch.handler",
            code=handler_code,
            timeout=Duration.minutes(15),
            description="InvokeAgentRuntime for one job; the runtime completes the task token",
        )
        summarize_fn = lambda_.Function(
            self,
            "SummarizeFn",
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="worker_runtime.summarize.handler",
            code=handler_code,
            timeout=Duration.minutes(2),
            description="Write worker run summary and included ids to S3",
        )
        self.runs_bucket.grant_read_write(summarize_fn)
        summarize_fn.add_environment("RUNS_BUCKET", self.runs_bucket.bucket_name)
        self.worker_registry.grant_read_data(dispatch_fn)
        self.worker_registry.grant_read_data(start_fn)
        dispatch_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock-agentcore:InvokeAgentRuntime"],
                resources=[
                    self.format_arn(
                        service="bedrock-agentcore",
                        resource="runtime",
                        resource_name="*",
                    )
                ],
            )
        )

        dispatch_task = sfn_tasks.LambdaInvoke(
            self,
            "DispatchAgent",
            lambda_function=cast(lambda_.IFunction, dispatch_fn),
            integration_pattern=sfn.IntegrationPattern.WAIT_FOR_TASK_TOKEN,
            payload=sfn.TaskInput.from_object(
                {
                    "taskToken": sfn.JsonPath.task_token,
                    "job": sfn.JsonPath.object_at("$.job"),
                    "runId": sfn.JsonPath.string_at("$.runId"),
                }
            ),
            heartbeat_timeout=sfn.Timeout.duration(Duration.minutes(15)),
            task_timeout=sfn.Timeout.duration(Duration.hours(2)),
            retry_on_service_exceptions=False,
        )
        per_repo = sfn.Map(
            self,
            "PerRepo",
            items_path="$.jobs",
            max_concurrency=max_concurrency,
            result_path="$.outcomes",
            item_selector={
                "job": sfn.JsonPath.object_at("$$.Map.Item.Value"),
                "runId": sfn.JsonPath.string_at("$.runId"),
                "taskToken": sfn.JsonPath.task_token,
                **_job_fields(),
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
        start_fn.add_environment("WORKER_REGISTRY_TABLE", self.worker_registry.table_name)
        dispatch_fn.add_environment("MODEL_ID", selected_model)
        dispatch_fn.add_environment("WORKER_REGISTRY_TABLE", self.worker_registry.table_name)
        dispatch_fn.add_environment("JOBS_TOPIC_ARN", self.jobs_topic.topic_arn)
        self.state_machine.grant_start_execution(start_fn)

        self.agent_image_repo = ecr.Repository(
            self,
            "AgentImageRepo",
            repository_name=self.runtime_config.image_repository,
            image_scan_on_push=True,
            image_tag_mutability=ecr.TagMutability.IMMUTABLE,
            empty_on_delete=True,
            removal_policy=RemovalPolicy.DESTROY,
        )
        agent_logs = logs.LogGroup(
            self,
            "AgentLogs",
            log_group_name=self.runtime_config.log_group_name,
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.agent_runtime: agentcore.Runtime | None = None
        agent_runtime_arn: str | None = None
        if attach:
            runtime = self._attach_agent_runtime(
                image_tag=image_tag,
                dispatch_fn=dispatch_fn,
                selected_model=selected_model,
                agent_logs=agent_logs,
            )
            self.agent_runtime = runtime
            agent_runtime_arn = runtime.agent_runtime_arn
            start_fn.add_environment("AGENT_RUNTIME_ARN", agent_runtime_arn)

        start_fn.add_event_source(lambda_events.SnsEventSource(cast(sns.ITopic, self.jobs_topic)))

        apply_owned_removal_policy(self, RemovalPolicy.DESTROY)

        Tags.of(self).add("source_code", "TBD")
        Tags.of(self).add("source_language", "python")
        Tags.of(self).add("purpose", "skilled-worker Step Functions orchestration")

        CfnOutput(self, "JobsTopicArn", value=self.jobs_topic.topic_arn)
        CfnOutput(self, "StateMachineArn", value=self.state_machine.state_machine_arn)
        CfnOutput(self, "RunsBucketName", value=bucket_name)
        CfnOutput(self, "AgentLogGroupName", value=self.runtime_config.log_group_name)
        CfnOutput(self, "WorkerRegistryTableName", value=self.worker_registry.table_name)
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
        selected_model: str,
        agent_logs: logs.LogGroup,
    ) -> agentcore.Runtime:
        artifact = agentcore.AgentRuntimeArtifact.from_ecr_repository(self.agent_image_repo, image_tag)
        environment = {
            "RUNS_BUCKET": self.runs_bucket.bucket_name,
            "MODEL_ID": selected_model,
            "LOG_GROUP": self.runtime_config.log_group_name,
            "LOG_LEVEL": self.runtime_config.log_level,
            "JOBS_TOPIC_ARN": self.jobs_topic.topic_arn,
        }
        environment.update(self.runtime_config.environment)
        runtime = agentcore.Runtime(
            self,
            "AgentRuntime2",
            runtime_name=self.runtime_config.runtime_name,
            description="Skilled worker runtime (task-token callback)",
            agent_runtime_artifact=artifact,
            network_configuration=agentcore.RuntimeNetworkConfiguration.using_public_network(),
            protocol_configuration=agentcore.ProtocolType.HTTP,
            environment_variables=environment,
        )
        dispatch_fn.add_environment("AGENT_RUNTIME_ARN", runtime.agent_runtime_arn)
        runtime.grant_invoke(dispatch_fn)
        self.runs_bucket.grant_read_write(runtime.role)
        agent_logs.grant_write(runtime.role)
        self.agent_image_repo.grant_pull(runtime.role)
        self.jobs_topic.grant_publish(runtime.role)
        for index, secret_name in enumerate(self.runtime_config.secret_names):
            secret = secretsmanager.Secret.from_secret_name_v2(self, f"WorkerSecret{index}", secret_name)
            secret.grant_read(runtime.role)
        runtime.add_to_role_policy(
            iam.PolicyStatement(
                sid="SendTaskCallback",
                actions=["states:SendTaskSuccess", "states:SendTaskFailure", "states:SendTaskHeartbeat"],
                resources=["*"],
            )
        )
        if self.runtime_config.model_families:
            model_resources: list[str] = []
            for family in self.runtime_config.model_families:
                model_resources.append(f"arn:aws:bedrock:*::foundation-model/{family}*")
                model_resources.append(f"arn:aws:bedrock:*:{self.account}:inference-profile/*{family}*")
            runtime.add_to_role_policy(
                iam.PolicyStatement(
                    sid="InvokeWorkerModel",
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
    "AGENT_RUNTIME_ATTACH",
    "AGENT_RUNTIME_DOCKERFILE",
    "AGENT_RUNTIME_IMAGE_DIR",
    "AGENT_RUNTIME_IMAGE_REPOSITORY",
    "AGENT_RUNTIME_IMAGE_TAG",
    "AGENT_RUNTIME_NAME",
    "AGENT_RUNTIME_PLATFORM",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_MODEL_ID",
    "RUNS_BUCKET_NAME",
    "ApplyPromptStack",
    "agent_runtime_dockerfile_text",
    "agent_runtime_image_build_command",
    "agent_runtime_image_uri",
]

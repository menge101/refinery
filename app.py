#!/usr/bin/env python3
"""CDK entry point for refinery.

Deploys ``IdentityStack`` (GitHub OIDC deploy role) and ``ApplyPromptStack``
(SNS -> Step Functions -> AgentCore). The target account and region come from
the active AWS credentials (``CDK_DEFAULT_ACCOUNT`` / ``CDK_DEFAULT_REGION``).
Region falls back to ``us-east-1``, which the runs bucket name and Bedrock model
ids assume.
"""

import os

import aws_cdk as cdk

from infrastructure.apply_prompt_stack import ApplyPromptStack
from infrastructure.identity_stack import IdentityStack
from lib.aws.apply_prompt.runtime_config import APPLY_PROMPT_RUNTIME_CONFIG

DEFAULT_REGION = "us-east-1"

app = cdk.App()
env = cdk.Environment(
    account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
    region=os.environ.get("CDK_DEFAULT_REGION") or DEFAULT_REGION,
)

IdentityStack(app, "IdentityStack", env=env)
ApplyPromptStack(
    app,
    "ApplyPromptStack",
    runtime_config=APPLY_PROMPT_RUNTIME_CONFIG,
    env=env,
)

app.synth()

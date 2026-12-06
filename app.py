#!/usr/bin/env python3
"""CDK entry point for refinery.

Deploys the single ``ApplyPromptStack`` (SNS -> Step Functions -> AgentCore).
The target account and region come from the active AWS credentials
(``CDK_DEFAULT_ACCOUNT`` / ``CDK_DEFAULT_REGION``). Region falls back to
``us-east-1``, which the runs bucket name and Bedrock model ids assume.
"""

import os

import aws_cdk as cdk

from infrastructure.apply_prompt_stack import ApplyPromptStack

DEFAULT_REGION = "us-east-1"

app = cdk.App()

ApplyPromptStack(
    app,
    "ApplyPromptStack",
    env=cdk.Environment(
        account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=os.environ.get("CDK_DEFAULT_REGION") or DEFAULT_REGION,
    ),
)

app.synth()

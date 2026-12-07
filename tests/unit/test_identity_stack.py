from functools import cache

import aws_cdk as core
import aws_cdk.assertions as assertions

from infrastructure.identity_stack import (
    DEPLOY_ROLE_NAME,
    DEPLOY_TAGS,
    GITHUB_REPOSITORY_IMMUTABLE,
    IdentityStack,
)

ACCOUNT = "779846793683"


@cache
def _template() -> assertions.Template:
    app = core.App()
    return assertions.Template.from_stack(
        IdentityStack(
            app,
            "IdentityStack",
            env=core.Environment(account=ACCOUNT, region="us-east-1"),
        )
    )


def test_identity_stack_creates_deploy_role() -> None:
    template = _template()
    template.resource_count_is("AWS::IAM::Role", 1)
    template.has_resource_properties("AWS::IAM::Role", {"RoleName": DEPLOY_ROLE_NAME})
    template.has_output("DeployRoleArn", assertions.Match.any_value())


def test_deploy_role_trusts_github_tag() -> None:
    _template().has_resource_properties(
        "AWS::IAM::Role",
        {
            "AssumeRolePolicyDocument": {
                "Statement": assertions.Match.array_with(
                    [
                        {
                            "Action": "sts:AssumeRoleWithWebIdentity",
                            "Condition": {
                                "StringEquals": {
                                    "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                                    "token.actions.githubusercontent.com:sub": [
                                        f"repo:{GITHUB_REPOSITORY_IMMUTABLE}:ref:refs/tags/{tag}" for tag in DEPLOY_TAGS
                                    ],
                                }
                            },
                            "Effect": "Allow",
                            "Principal": {"Federated": assertions.Match.any_value()},
                        }
                    ]
                )
            }
        },
    )


def test_deploy_role_allows_session_tagging() -> None:
    _template().has_resource_properties(
        "AWS::IAM::Role",
        {
            "AssumeRolePolicyDocument": {
                "Statement": assertions.Match.array_with(
                    [
                        assertions.Match.object_like(
                            {
                                "Action": "sts:TagSession",
                                "Effect": "Allow",
                                "Principal": {"Federated": assertions.Match.any_value()},
                            }
                        )
                    ]
                )
            }
        },
    )


def test_deploy_role_can_assume_bootstrap_roles() -> None:
    _template().has_resource_properties(
        "AWS::IAM::Policy",
        {
            "PolicyDocument": {
                "Statement": [
                    {
                        "Action": "sts:AssumeRole",
                        "Effect": "Allow",
                        "Resource": assertions.Match.any_value(),
                        "Sid": "AssumeCdkBootstrapRoles",
                    }
                ]
            }
        },
    )

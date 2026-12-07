from __future__ import annotations

from typing import cast

from aws_cdk import CfnOutput, Environment, Stack
from aws_cdk import aws_iam as iam
from constructs import Construct

GITHUB_OIDC_HOST = "token.actions.githubusercontent.com"
GITHUB_REPOSITORY = "menge101/refinery"
DEPLOY_TAG = "prod"
IDENTITY_DEPLOY_TAG = "identity"
DEPLOY_TAGS = (DEPLOY_TAG, IDENTITY_DEPLOY_TAG)
DEPLOY_ROLE_NAME = "refinery-cdk-deploy"
CDK_BOOTSTRAP_QUALIFIER = "hnb659fds"


class IdentityStack(Stack):
    """GitHub Actions OIDC deploy role for the ``apply_prompt`` tag.

    The OIDC provider already exists in the account and is imported. The role
    trusts only the ``prod`` and ``identity`` tags in ``menge101/refinery`` and
    delegates deployment to the CDK bootstrap roles.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        env: Environment | None = None,
    ) -> None:
        super().__init__(scope, construct_id, env=env)

        provider_arn = self.format_arn(
            service="iam",
            region="",
            resource="oidc-provider",
            resource_name=GITHUB_OIDC_HOST,
        )
        provider = iam.OpenIdConnectProvider.from_open_id_connect_provider_arn(
            self,
            "GitHubOidc",
            provider_arn,
        )
        role = iam.Role(
            self,
            "GitHubDeployRole",
            role_name=DEPLOY_ROLE_NAME,
            description=f"GitHub Actions deploy role for {GITHUB_REPOSITORY} tag {DEPLOY_TAG}",
            assumed_by=cast(
                iam.IPrincipal,
                iam.WebIdentityPrincipal(
                    provider.open_id_connect_provider_arn,
                    conditions={
                        "StringEquals": {
                            f"{GITHUB_OIDC_HOST}:aud": "sts.amazonaws.com",
                            f"{GITHUB_OIDC_HOST}:sub": [
                                f"repo:{GITHUB_REPOSITORY}:ref:refs/tags/{tag}" for tag in DEPLOY_TAGS
                            ],
                        }
                    },
                ),
            ),
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="AssumeCdkBootstrapRoles",
                actions=["sts:AssumeRole"],
                resources=[
                    self.format_arn(
                        service="iam",
                        region="",
                        resource="role",
                        resource_name=f"cdk-{CDK_BOOTSTRAP_QUALIFIER}-*",
                    )
                ],
            )
        )
        CfnOutput(self, "DeployRoleArn", value=role.role_arn)

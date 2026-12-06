from collections.abc import Collection

from aws_cdk import CfnResource, RemovalPolicy
from constructs import Construct


def apply_owned_removal_policy(
    construct: Construct,
    policy: RemovalPolicy,
    *,
    skip_path_ids: Collection[str] = (),
) -> None:
    """Apply DeletionPolicy/UpdateReplacePolicy to Cfn resources under construct.

    skip_path_ids are construct ids in the node path that keep CDK defaults.
    """
    skipped = frozenset(path_id for path_id in skip_path_ids if path_id)
    for node in construct.node.find_all():
        path_ids = {part for part in node.node.path.split("/") if part}
        if skipped and skipped.intersection(path_ids):
            continue
        if isinstance(node, CfnResource):
            node.apply_removal_policy(policy)

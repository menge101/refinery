"""Verify CloudFormation resource types against installed aws-cdk-lib L1s.

Do not emit ``AWS::Service::Type`` via ``CfnResource`` unless that type
exists as a CDK L1 (``Cfn*``). If there is no L1, CloudFormation does not
have the type — use an SDK custom resource. This is how
``AWS::Organizations::DelegatedAdministrator`` and
``AWS::GuardDuty::OrganizationConfiguration`` failed deploy.
"""

from __future__ import annotations

import ast
import importlib
import pkgutil
from collections.abc import Iterable
from functools import cache
from pathlib import Path

import aws_cdk

INFRASTRUCTURE_DIR = Path(__file__).resolve().parents[2] / "infrastructure"


@cache
def cdk_cfn_resource_types() -> frozenset[str]:
    """``AWS::Service::Type`` names that have a CDK L1 in this environment."""
    found: set[str] = set()
    for module_info in pkgutil.iter_modules(aws_cdk.__path__):
        if not module_info.name.startswith("aws_"):
            continue
        module = importlib.import_module(f"aws_cdk.{module_info.name}")
        for attr in dir(module):
            if not attr.startswith("Cfn") or attr.endswith("Props"):
                continue
            resource_type = getattr(getattr(module, attr), "CFN_RESOURCE_TYPE_NAME", None)
            if isinstance(resource_type, str) and resource_type.startswith("AWS::"):
                found.add(resource_type)
    if not found:
        raise RuntimeError("aws-cdk-lib exposed no Cfn L1 resource types")
    return frozenset(found)


def cfn_resource_type_literals(source: str) -> tuple[str, ...]:
    """Return ``type=`` string literals on ``CfnResource(...)`` calls."""
    tree = ast.parse(source)
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_cfn_resource = (isinstance(func, ast.Name) and func.id == "CfnResource") or (
            isinstance(func, ast.Attribute) and func.attr == "CfnResource"
        )
        if not is_cfn_resource:
            continue
        for keyword in node.keywords:
            if keyword.arg != "type":
                continue
            value = keyword.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                found.append(value.value)
    return tuple(found)


def unknown_cfn_resource_types(types: Iterable[str], known: Iterable[str] | None = None) -> tuple[str, ...]:
    catalog = frozenset(known) if known is not None else cdk_cfn_resource_types()
    return tuple(sorted({item for item in types if item.startswith("AWS::") and item not in catalog}))


def scan_infrastructure_cfn_resource_types(root: Path | None = None) -> dict[str, tuple[str, ...]]:
    """Map relative paths to unknown ``CfnResource`` AWS types."""
    base = root or INFRASTRUCTURE_DIR
    unknown: dict[str, tuple[str, ...]] = {}
    known = cdk_cfn_resource_types()
    for path in sorted(base.rglob("*.py")):
        invented = unknown_cfn_resource_types(cfn_resource_type_literals(path.read_text(encoding="utf-8")), known)
        if invented:
            unknown[str(path.relative_to(base))] = invented
    return unknown

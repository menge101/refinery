from __future__ import annotations

import pytest

from lib.aws.cfn_resource_types import (
    INFRASTRUCTURE_DIR,
    cdk_cfn_resource_types,
    cfn_resource_type_literals,
    scan_infrastructure_cfn_resource_types,
    unknown_cfn_resource_types,
)

INVENTED_TYPES = (
    "AWS::Organizations::DelegatedAdministrator",
    "AWS::GuardDuty::OrganizationConfiguration",
)


def test_cdk_catalog_includes_real_types_and_excludes_invented() -> None:
    known = cdk_cfn_resource_types()
    assert "AWS::GuardDuty::Detector" in known
    assert "AWS::IAM::Role" in known
    for invented in INVENTED_TYPES:
        assert invented not in known


def test_cfn_resource_type_literals_reads_calls_not_comments() -> None:
    source = """
from aws_cdk import CfnResource
# There is no AWS::Organizations::DelegatedAdministrator type.
CfnResource(self, "x", type="AWS::GuardDuty::OrganizationConfiguration")
aws_cdk.CfnResource(self, "y", type="AWS::IAM::Role")
"""
    assert cfn_resource_type_literals(source) == (
        "AWS::GuardDuty::OrganizationConfiguration",
        "AWS::IAM::Role",
    )


def test_unknown_cfn_resource_types_filters_to_invented_aws_types() -> None:
    known = {"AWS::IAM::Role"}
    assert unknown_cfn_resource_types(
        (
            "AWS::IAM::Role",
            "AWS::GuardDuty::OrganizationConfiguration",
            "Custom::AWS",
        ),
        known,
    ) == ("AWS::GuardDuty::OrganizationConfiguration",)


def test_unknown_cfn_resource_types_uses_cdk_catalog_when_known_omitted() -> None:
    assert unknown_cfn_resource_types(("AWS::IAM::Role", *INVENTED_TYPES)) == tuple(sorted(INVENTED_TYPES))


def test_infrastructure_cfn_resource_calls_use_real_types() -> None:
    unknown = scan_infrastructure_cfn_resource_types()
    assert unknown == {}
    assert INFRASTRUCTURE_DIR.is_dir()


def test_scan_reports_invented_type_in_temp_tree(tmp_path) -> None:
    (tmp_path / "fake.py").write_text(
        'from aws_cdk import CfnResource\nCfnResource(self, "x", type="AWS::GuardDuty::OrganizationConfiguration")\n',
        encoding="utf-8",
    )
    unknown = scan_infrastructure_cfn_resource_types(tmp_path)
    assert unknown == {"fake.py": ("AWS::GuardDuty::OrganizationConfiguration",)}


def test_cfn_resource_literals_ignore_non_type_kwargs() -> None:
    source = 'CfnResource(self, "x", properties={"Foo": "bar"})\nnot_cfn(type="AWS::IAM::Role")\n'
    assert cfn_resource_type_literals(source) == ()


def test_cdk_catalog_raises_when_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    cdk_cfn_resource_types.cache_clear()
    monkeypatch.setattr("lib.aws.cfn_resource_types.pkgutil.iter_modules", lambda _path: iter(()))
    try:
        with pytest.raises(RuntimeError, match="no Cfn L1"):
            cdk_cfn_resource_types()
    finally:
        cdk_cfn_resource_types.cache_clear()

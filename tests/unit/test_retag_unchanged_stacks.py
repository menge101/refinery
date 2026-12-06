from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "retag-unchanged-stacks.sh"
PIPELINE_PATH = REPO_ROOT / "bitbucket-pipelines.yml"
PIPELINE_TAG = re.compile(r"^    '(?P<name>[^']+)':\s*$")
FAKE_CDK = r"""#!/usr/bin/env python3
import os
import sys

stacks = [line for line in os.environ.get("FAKE_CDK_STACKS", "").splitlines() if line]
changed = {line for line in os.environ.get("FAKE_CDK_CHANGED", "").splitlines() if line}
errored = {line for line in os.environ.get("FAKE_CDK_ERROR", "").splitlines() if line}
args = sys.argv[1:]
if args == ["ls"]:
    print("\n".join(stacks))
    raise SystemExit(0)
if args[:1] == ["diff"] and "--fail" in args:
    stack = args[-1]
    if " (" in stack:
        print(f"No stacks match the name(s) {stack}", file=sys.stderr)
        raise SystemExit(1)
    if stack in errored:
        print("Unable to resolve AWS account", file=sys.stderr)
        raise SystemExit(1)
    if stack in changed:
        print(f"Stack {stack}")
        print("Resources")
        print("[+] AWS::SNS::Topic Foo")
        raise SystemExit(1)
    print(f"Stack {stack}")
    print("There were no differences")
    raise SystemExit(0)
print(f"unexpected cdk argv: {args}", file=sys.stderr)
raise SystemExit(2)
"""
FAKE_GIT = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

state_path = Path(os.environ["FAKE_GIT_STATE"])


def load() -> dict:
    return json.loads(state_path.read_text(encoding="utf-8"))


def save(state: dict) -> None:
    state_path.write_text(json.dumps(state), encoding="utf-8")


def main(args: list[str]) -> int:
    state = load()
    if args == ["rev-parse", "--show-toplevel"]:
        print(state["toplevel"])
        return 0
    if args == ["status", "--porcelain"]:
        print(state.get("porcelain", ""), end="")
        return 0
    if args == ["fetch", "origin", "main"]:
        return 0
    if args == ["fetch", "origin", "--force", "--tags"]:
        state["tags"] = dict(state["remote_tags"])
        save(state)
        return 0
    if args == ["rev-parse", "HEAD"]:
        print(state["head"])
        return 0
    if args == ["rev-parse", "refs/remotes/origin/main"]:
        print(state["origin_main"])
        return 0
    if len(args) == 4 and args[:3] == ["rev-parse", "-q", "--verify"] and args[3].startswith("refs/tags/"):
        sha = state["tags"].get(args[3].removeprefix("refs/tags/"))
        if not sha:
            return 1
        print(sha)
        return 0
    if len(args) == 2 and args[0] == "rev-parse" and args[1].startswith("refs/tags/"):
        sha = state["tags"].get(args[1].removeprefix("refs/tags/"))
        if not sha:
            return 128
        print(sha)
        return 0
    if len(args) == 4 and args[:2] == ["tag", "-f"]:
        state["tags"][args[2]] = args[3]
        save(state)
        return 0
    if len(args) == 4 and args[:3] == ["push", "--force", "origin"] and args[3].startswith("refs/tags/"):
        tag = args[3].removeprefix("refs/tags/")
        state["remote_tags"][tag] = state["tags"][tag]
        save(state)
        return 0
    print(f"unexpected git argv: {args}", file=sys.stderr)
    return 2


raise SystemExit(main(sys.argv[1:]))
"""
CASE_ARM = re.compile(r'^\s+(\S+)\) echo "([^"]+)" ;;$')
OLD = "a" * 40
HEAD = "b" * 40
ALL_STACKS = (
    "dev/ecs-cluster",
    "qa/ecs-cluster",
    "staging/ecs-cluster",
    "prod/ecs-cluster",
    "middleware/vpc",
    "middleware/ecs-cluster",
    "InfrastructureStack",
    "IdentityAccessStack",
    "AlexDesktopUserStack",
    "NetworkingStack",
    "RegionalInfrastructure-779846793683-us-east-1",
    "DefaultVpc-779846793683-us-east-1",
    "OrgInfraManagement",
    "OrgInfraSecurity-us-east-1",
    "DrataEvidenceStack",
    "ApplyPromptStack",
)
STACK_TAG_CASES = (
    ("dev/ecs-cluster", "dev"),
    ("qa/ecs-cluster", "qa"),
    ("staging/ecs-cluster", "staging"),
    ("prod/ecs-cluster", "prod"),
    ("middleware/vpc", "middleware"),
    ("middleware/ecs-cluster", "middleware"),
    ("InfrastructureStack", "infra"),
    ("IdentityAccessStack", "identity"),
    ("AlexDesktopUserStack", "alex_desktop_user"),
    ("ApplyPromptStack", "apply_prompt"),
    ("NetworkingStack", "network"),
    ("RegionalInfrastructure-779846793683-us-east-1", "maven-us-east-1"),
    ("DefaultVpc-779846793683-us-east-1", "default-vpc-779846793683-UE1"),
    ("OrgInfraManagement", "org_security"),
    ("OrgInfraSecurity-us-east-1", "org_security"),
)


@dataclass(frozen=True)
class GitHarness:
    work: Path
    state_path: Path
    old: str
    head: str
    fake_cdk: Path
    fake_git: Path


def pipeline_deploy_tags() -> set[str]:
    found: set[str] = set()
    lines = PIPELINE_PATH.read_text(encoding="utf-8").splitlines()
    start = lines.index("  tags:")
    for line in lines[start + 1 :]:
        if line and not line.startswith(" ") and not line.startswith("#"):
            break
        match = PIPELINE_TAG.match(line)
        if match:
            found.add(match.group("name"))
    if not found:
        raise AssertionError("pipelines.tags had no tag keys")
    return found


def script_tag_mapping() -> dict[str, str]:
    mapping: dict[str, str] = {}
    in_fn = False
    for line in SCRIPT.read_text(encoding="utf-8").splitlines():
        if line.startswith("tag_for_stack()"):
            in_fn = True
            continue
        if in_fn and line == "}":
            break
        if not in_fn:
            continue
        match = CASE_ARM.match(line)
        if match:
            mapping[match.group(1)] = match.group(2)
    if not mapping:
        raise AssertionError("tag_for_stack case arms were not found")
    return mapping


def write_executable(path: Path, contents: str) -> Path:
    path.write_text(contents, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def load_state(harness: GitHarness) -> dict[str, Any]:
    return json.loads(harness.state_path.read_text(encoding="utf-8"))


def save_state(harness: GitHarness, state: Mapping[str, Any]) -> None:
    harness.state_path.write_text(json.dumps(state), encoding="utf-8")


def tag_sha(harness: GitHarness, tag: str) -> str:
    return str(load_state(harness)["tags"][tag])


def remote_tag_sha(harness: GitHarness, tag: str) -> str:
    return str(load_state(harness)["remote_tags"][tag])


def build_harness(tmp_path: Path, tags: tuple[str, ...] = ("dev", "infra", "identity", "middleware")) -> GitHarness:
    work = tmp_path / "work"
    work.mkdir()
    state_path = tmp_path / "git-state.json"
    state_path.write_text(
        json.dumps(
            {
                "toplevel": str(work),
                "head": HEAD,
                "origin_main": HEAD,
                "porcelain": "",
                "tags": {tag: OLD for tag in tags},
                "remote_tags": {tag: OLD for tag in tags},
            }
        ),
        encoding="utf-8",
    )
    return GitHarness(
        work=work,
        state_path=state_path,
        old=OLD,
        head=HEAD,
        fake_cdk=write_executable(tmp_path / "fake-cdk", FAKE_CDK),
        fake_git=write_executable(tmp_path / "fake-git", FAKE_GIT),
    )


def run_script(
    harness: GitHarness,
    *args: str,
    stacks: tuple[str, ...] = ("InfrastructureStack", "IdentityAccessStack"),
    changed: tuple[str, ...] = (),
    errored: tuple[str, ...] = (),
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "CDK_BIN": str(harness.fake_cdk),
            "GIT_BIN": str(harness.fake_git),
            "FAKE_GIT_STATE": str(harness.state_path),
            "FAKE_CDK_STACKS": "\n".join(stacks),
            "FAKE_CDK_CHANGED": "\n".join(changed),
            "FAKE_CDK_ERROR": "\n".join(errored),
        }
    )
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        cwd=harness.work,
        text=True,
        capture_output=True,
        env=env,
    )


def source_fn(*args: str) -> subprocess.CompletedProcess[str]:
    body = "source " + shlex.quote(str(SCRIPT)) + " && " + " ".join(shlex.quote(part) for part in args)
    return subprocess.run(["bash", "-c", body], text=True, capture_output=True)


def test_script_is_executable() -> None:
    assert SCRIPT.is_file()
    assert SCRIPT.stat().st_mode & stat.S_IXUSR


def test_mapping_covers_every_pipeline_tag() -> None:
    mapped_tags = set(script_tag_mapping().values())
    assert mapped_tags == pipeline_deploy_tags()


@pytest.mark.parametrize(("stack", "tag"), STACK_TAG_CASES)
def test_tag_for_stack_maps_known_stacks(stack: str, tag: str) -> None:
    result = source_fn("tag_for_stack", stack)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == tag


def test_tag_for_stack_rejects_unknown_stack() -> None:
    result = source_fn("tag_for_stack", "UnknownStack")
    assert result.returncode == 1
    assert result.stdout.strip() == ""


@pytest.mark.parametrize(
    ("raw", "stack_id"),
    [
        ("dev/ecs-cluster (dev-ecs-cluster)", "dev/ecs-cluster"),
        ("middleware/vpc (middleware-vpc)", "middleware/vpc"),
        ("InfrastructureStack", "InfrastructureStack"),
    ],
)
def test_normalize_stack_id_strips_cfn_display_name(raw: str, stack_id: str) -> None:
    result = source_fn("normalize_stack_id", raw)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == stack_id


def test_help_and_unknown_argument() -> None:
    help_result = subprocess.run(["bash", str(SCRIPT), "--help"], text=True, capture_output=True)
    assert help_result.returncode == 0
    assert "--dry-run" in help_result.stdout
    unknown = subprocess.run(["bash", str(SCRIPT), "--explode"], text=True, capture_output=True)
    assert unknown.returncode == 1
    assert "unknown argument: --explode" in unknown.stderr


def test_aborts_when_head_is_not_origin_main(tmp_path: Path) -> None:
    harness = build_harness(tmp_path)
    state = load_state(harness)
    state["head"] = harness.old
    save_state(harness, state)
    result = run_script(harness)
    assert result.returncode == 1
    assert "HEAD is not the tip of origin/main" in result.stderr
    assert tag_sha(harness, "infra") == harness.old


def test_aborts_when_worktree_is_dirty(tmp_path: Path) -> None:
    harness = build_harness(tmp_path)
    state = load_state(harness)
    state["porcelain"] = "?? dirty\n"
    save_state(harness, state)
    result = run_script(harness)
    assert result.returncode == 1
    assert "working tree is not clean" in result.stderr
    assert tag_sha(harness, "infra") == harness.old


def test_aborts_when_cdk_ls_is_empty(tmp_path: Path) -> None:
    harness = build_harness(tmp_path)
    result = run_script(harness, stacks=())
    assert result.returncode == 1
    assert "cdk ls returned no stacks" in result.stderr
    assert tag_sha(harness, "infra") == harness.old


def test_skips_stacks_with_no_deploy_tag(tmp_path: Path) -> None:
    harness = build_harness(tmp_path)
    result = run_script(harness, stacks=("DrataEvidenceStack", "InfrastructureStack"))
    assert result.returncode == 0, result.stderr
    assert "warning: stacks with no deploy tag in bitbucket-pipelines.yml (skipped):" in result.stderr
    assert "DrataEvidenceStack" in result.stderr
    assert "Stacks with no deploy tag (skipped):" in result.stdout
    assert "DrataEvidenceStack" in result.stdout
    assert "cdk diff DrataEvidenceStack" not in result.stdout
    assert tag_sha(harness, "infra") == harness.head


def test_aborts_when_diff_errors_and_does_not_move_tags(tmp_path: Path) -> None:
    harness = build_harness(tmp_path)
    result = run_script(
        harness,
        stacks=("InfrastructureStack", "IdentityAccessStack"),
        errored=("IdentityAccessStack",),
    )
    assert result.returncode == 1
    assert "cdk diff failed for:" in result.stderr
    assert "IdentityAccessStack" in result.stderr
    assert "No tags were updated." in result.stderr
    assert tag_sha(harness, "infra") == harness.old
    assert tag_sha(harness, "identity") == harness.old


def test_advances_unchanged_tags_and_lists_changed_stacks(tmp_path: Path) -> None:
    harness = build_harness(tmp_path)
    result = run_script(
        harness,
        stacks=("InfrastructureStack", "IdentityAccessStack", "dev/ecs-cluster"),
        changed=("IdentityAccessStack",),
    )
    assert result.returncode == 2
    assert tag_sha(harness, "infra") == harness.head
    assert tag_sha(harness, "dev") == harness.head
    assert tag_sha(harness, "identity") == harness.old
    assert "IdentityAccessStack  [identity]" in result.stdout
    assert "Tags left in place (stack would change):" in result.stdout
    assert "Stacks that would introduce a change:" in result.stdout
    assert remote_tag_sha(harness, "infra") == harness.old


def test_middleware_tag_stays_when_one_stack_changes(tmp_path: Path) -> None:
    harness = build_harness(tmp_path)
    result = run_script(
        harness,
        stacks=("middleware/vpc", "middleware/ecs-cluster", "InfrastructureStack"),
        changed=("middleware/ecs-cluster",),
    )
    assert result.returncode == 2
    assert tag_sha(harness, "middleware") == harness.old
    assert tag_sha(harness, "infra") == harness.head
    assert "middleware/ecs-cluster  [middleware]" in result.stdout
    assert "middleware/vpc" not in result.stdout.split("Stacks that would introduce a change:")[1]


def test_already_current_tag_is_not_rewritten(tmp_path: Path) -> None:
    harness = build_harness(tmp_path)
    state = load_state(harness)
    state["tags"]["infra"] = harness.head
    state["remote_tags"]["infra"] = harness.head
    save_state(harness, state)
    result = run_script(harness, stacks=("InfrastructureStack",))
    assert result.returncode == 0
    assert "Tags already at HEAD:" in result.stdout
    assert "infra" in result.stdout
    assert "moved tag infra" not in result.stdout
    assert tag_sha(harness, "infra") == harness.head


def test_dry_run_does_not_move_or_push_tags(tmp_path: Path) -> None:
    harness = build_harness(tmp_path)
    result = run_script(harness, "--dry-run", "--push", stacks=("InfrastructureStack",))
    assert result.returncode == 0
    assert "dry-run: would move tag infra" in result.stdout
    assert tag_sha(harness, "infra") == harness.old
    assert remote_tag_sha(harness, "infra") == harness.old


def test_push_updates_remote_tag(tmp_path: Path) -> None:
    harness = build_harness(tmp_path)
    result = run_script(harness, "--push", stacks=("InfrastructureStack",))
    assert result.returncode == 0, result.stderr
    assert tag_sha(harness, "infra") == harness.head
    assert remote_tag_sha(harness, "infra") == harness.head
    assert "force-pushing tag infra" in result.stdout


def test_cdk_ls_display_names_are_diffed_by_id(tmp_path: Path) -> None:
    harness = build_harness(tmp_path)
    result = run_script(
        harness,
        stacks=(
            "dev/ecs-cluster (dev-ecs-cluster)",
            "middleware/vpc (middleware-vpc)",
            "InfrastructureStack",
        ),
        changed=("dev/ecs-cluster",),
    )
    assert result.returncode == 2, result.stderr
    assert tag_sha(harness, "dev") == harness.old
    assert tag_sha(harness, "middleware") == harness.head
    assert tag_sha(harness, "infra") == harness.head
    assert "dev/ecs-cluster  [dev]" in result.stdout
    assert "dev/ecs-cluster (dev-ecs-cluster)" not in result.stderr
    assert "No stacks match" not in result.stdout
    assert "cdk diff failed for:" not in result.stderr


def test_all_known_stacks_unchanged_advances_every_tag(tmp_path: Path) -> None:
    tags = tuple(sorted(set(script_tag_mapping().values())))
    harness = build_harness(tmp_path, tags=tags)
    result = run_script(harness, stacks=ALL_STACKS)
    assert result.returncode == 0, result.stderr
    assert "DrataEvidenceStack" in result.stderr
    assert "Stacks with no deploy tag (skipped):" in result.stdout
    for tag in tags:
        assert tag_sha(harness, tag) == harness.head
    assert "Stacks that would introduce a change:" in result.stdout
    assert "(none)" in result.stdout

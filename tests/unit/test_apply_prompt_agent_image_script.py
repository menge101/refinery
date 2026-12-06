from __future__ import annotations

import json
import os
import stat
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import cast

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "apply-prompt-agent-image.sh"

FAKE_DOCKER = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

log = Path(os.environ["FAKE_DOCKER_LOG"])
stdin = sys.stdin.read()
existing = log.read_text(encoding="utf-8") if log.is_file() else ""
log.write_text(existing + json.dumps({"args": sys.argv[1:], "stdin": stdin}) + "\n", encoding="utf-8")
args = sys.argv[1:]
if args[:2] == ["image", "inspect"]:
    print(os.environ.get("FAKE_DOCKER_ARCH", "linux/arm64"))
    raise SystemExit(0)
if args[:1] == ["run"]:
    print(os.environ.get("FAKE_DOCKER_UNAME", "aarch64"))
    raise SystemExit(0)
if args[:2] == ["buildx", "imagetools"]:
    print(
        os.environ.get(
            "FAKE_DOCKER_INSPECT",
            "Name:      example.dkr.ecr.us-east-1.amazonaws.com/apply-prompt-agent:tag\n"
            "MediaType: application/vnd.docker.distribution.manifest.v2+json\n"
            "Digest:    sha256:deadbeef\n",
        )
    )
    raise SystemExit(0)
if args[:1] == ["login"] or args[:2] == ["buildx", "build"]:
    raise SystemExit(0)
print(f"unexpected docker argv: {args}", file=sys.stderr)
raise SystemExit(2)
"""

FAKE_AWS = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

log = Path(os.environ["FAKE_AWS_LOG"])
existing = log.read_text(encoding="utf-8") if log.is_file() else ""
log.write_text(existing + json.dumps({"args": sys.argv[1:]}) + "\n", encoding="utf-8")
args = sys.argv[1:]
if args[:2] == ["sts", "get-caller-identity"]:
    print(os.environ.get("FAKE_AWS_ACCOUNT", "779846793683"))
    raise SystemExit(0)
if args[:2] == ["ecr", "get-login-password"]:
    print("ecr-password")
    raise SystemExit(0)
if args[:2] == ["ecr", "describe-images"]:
    mode = os.environ.get("FAKE_ECR_TAG", "missing")
    if mode == "exists":
        print("{}")
        raise SystemExit(0)
    if mode == "norepo":
        print("An error occurred (RepositoryNotFoundException)", file=sys.stderr)
        raise SystemExit(1)
    if mode == "other":
        print("An error occurred (AccessDeniedException)", file=sys.stderr)
        raise SystemExit(1)
    print("An error occurred (ImageNotFoundException)", file=sys.stderr)
    raise SystemExit(254)
print(f"unexpected aws argv: {args}", file=sys.stderr)
raise SystemExit(2)
"""


def write_executable(path: Path, contents: str) -> Path:
    path.write_text(contents, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def load_json_lines(path: Path) -> list[dict[str, object]]:
    if not path.is_file() or not path.read_text(encoding="utf-8").strip():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def call_args(call: dict[str, object]) -> list[str]:
    return [str(item) for item in cast(list[object], call["args"])]


def run_script(
    tmp_path: Path,
    *args: str,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    docker_log = tmp_path / "docker.log"
    aws_log = tmp_path / "aws.log"
    env = os.environ.copy()
    env.update(
        {
            "DOCKER_BIN": str(write_executable(tmp_path / "fake-docker", FAKE_DOCKER)),
            "AWS_BIN": str(write_executable(tmp_path / "fake-aws", FAKE_AWS)),
            "FAKE_DOCKER_LOG": str(docker_log),
            "FAKE_AWS_LOG": str(aws_log),
        }
    )
    if extra_env:
        env.update(extra_env)
    return subprocess.run(["sh", str(SCRIPT), *args], cwd=tmp_path, text=True, capture_output=True, env=env)


def test_script_is_posix_shell() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh")
    assert SCRIPT.stat().st_mode & stat.S_IXUSR


def test_help_and_tag_validation(tmp_path: Path) -> None:
    help_run = run_script(tmp_path, "--help")
    assert help_run.returncode == 0
    assert "YYYYMMDDHHMMSS" in help_run.stdout
    latest = run_script(tmp_path, "--tag", "latest")
    assert latest.returncode != 0
    assert "must not be latest" in latest.stderr


def test_no_push_builds_and_skips_aws(tmp_path: Path) -> None:
    completed = run_script(tmp_path, "--tag", "20261203c", "--no-push")
    assert completed.returncode == 0, completed.stderr
    assert "not pushed" in completed.stdout
    docker_calls = load_json_lines(tmp_path / "docker.log")
    first = call_args(docker_calls[0])
    assert first[:2] == ["buildx", "build"]
    assert "--provenance=false" in first
    assert "--load" in first
    assert not (tmp_path / "aws.log").exists()
    assert not any("login" in call_args(call) for call in docker_calls)


def test_push_uses_single_docker_manifest(tmp_path: Path) -> None:
    completed = run_script(tmp_path, "--tag", "20261203c", "--account", "779846793683")
    assert completed.returncode == 0, completed.stderr
    assert "pushed" in completed.stdout
    docker_calls = load_json_lines(tmp_path / "docker.log")
    login = next(call for call in docker_calls if call_args(call)[:1] == ["login"])
    assert "--password-stdin" in call_args(login)
    assert "ecr-password" in str(login["stdin"])
    push = [
        call_args(call)
        for call in docker_calls
        if call_args(call)[:2] == ["buildx", "build"] and "--load" not in call_args(call)
    ]
    assert len(push) == 1
    output = next(item for item in push[0] if item.startswith("type=image,"))
    assert "push=true" in output
    assert "oci-mediatypes=false" in output
    assert "compression=gzip" in output
    assert "force-compression=true" in output
    assert not any(call_args(call)[:1] == ["push"] for call in docker_calls)
    assert not any(call_args(call)[:1] == ["tag"] for call in docker_calls)


def test_default_tag_is_yyyymmddhhmmss(tmp_path: Path) -> None:
    completed = run_script(tmp_path, "--account", "779846793683")
    assert completed.returncode == 0, completed.stderr
    aws_calls = load_json_lines(tmp_path / "aws.log")
    describe = next(call_args(call) for call in aws_calls if call_args(call)[:2] == ["ecr", "describe-images"])
    image_tag = next(item.removeprefix("imageTag=") for item in describe if item.startswith("imageTag="))
    assert len(image_tag) == 14
    assert image_tag.isdigit()
    assert f":{image_tag}" in completed.stdout


def test_push_refuses_existing_and_missing_repo(tmp_path: Path) -> None:
    exists = run_script(tmp_path, "--tag", "20261203b", "--account", "1", extra_env={"FAKE_ECR_TAG": "exists"})
    assert exists.returncode != 0
    assert "already exists" in exists.stderr
    missing = run_script(tmp_path, "--tag", "20261203c", "--account", "1", extra_env={"FAKE_ECR_TAG": "norepo"})
    assert missing.returncode != 0
    assert "does not exist" in missing.stderr
    other = run_script(tmp_path, "--tag", "20261203c", "--account", "1", extra_env={"FAKE_ECR_TAG": "other"})
    assert other.returncode != 0
    assert "could not check ECR tag" in other.stderr


def test_rejects_wrong_architecture(tmp_path: Path) -> None:
    amd = run_script(tmp_path, "--tag", "v1", "--no-push", extra_env={"FAKE_DOCKER_ARCH": "linux/amd64"})
    assert amd.returncode != 0
    assert "not linux/arm64" in amd.stderr
    uname = run_script(tmp_path, "--tag", "v1", "--no-push", extra_env={"FAKE_DOCKER_UNAME": "x86_64"})
    assert uname.returncode != 0
    assert "aarch64" in uname.stderr


def test_unknown_argument(tmp_path: Path) -> None:
    completed = run_script(tmp_path, "--wat")
    assert completed.returncode != 0
    assert "unknown argument" in completed.stderr


def test_equals_flags_and_sts_account(tmp_path: Path) -> None:
    completed = run_script(tmp_path, "--tag=20261203c", "--region=us-east-1")
    assert completed.returncode == 0, completed.stderr
    aws_calls = load_json_lines(tmp_path / "aws.log")
    assert any(call_args(call)[:2] == ["sts", "get-caller-identity"] for call in aws_calls)


def test_missing_flag_values_and_unknown_arch(tmp_path: Path) -> None:
    assert "requires a value" in run_script(tmp_path, "--tag").stderr
    assert "requires a value" in run_script(tmp_path, "--region").stderr
    assert "requires a value" in run_script(tmp_path, "--account").stderr
    garbage = run_script(tmp_path, "--tag", "v1", "--no-push", extra_env={"FAKE_DOCKER_ARCH": "windows"})
    assert garbage.returncode != 0
    assert "not linux/arm64" in garbage.stderr


def test_missing_docker_bin(tmp_path: Path) -> None:
    completed = run_script(tmp_path, "--tag", "v1", "--no-push", extra_env={"DOCKER_BIN": str(tmp_path / "missing")})
    assert completed.returncode != 0
    assert "not executable" in completed.stderr
    path_miss = run_script(tmp_path, "--tag", "v1", "--no-push", extra_env={"DOCKER_BIN": "no-such-docker-cmd"})
    assert path_miss.returncode != 0
    assert "not found on PATH" in path_miss.stderr
    aws_miss = run_script(tmp_path, "--tag", "v1", extra_env={"AWS_BIN": "no-such-aws-cmd"})
    assert aws_miss.returncode != 0
    assert "not found on PATH" in aws_miss.stderr
    empty_region = run_script(tmp_path, "--tag", "v1", "--region=")
    assert empty_region.returncode != 0
    assert "--region is required" in empty_region.stderr


def test_sts_empty_and_pushed_amd64_manifest(tmp_path: Path) -> None:
    empty = run_script(tmp_path, "--tag", "v1", extra_env={"FAKE_AWS_ACCOUNT": ""})
    assert empty.returncode != 0
    assert "could not resolve AWS account id" in empty.stderr
    amd = run_script(
        tmp_path,
        "--tag",
        "v1",
        "--account",
        "1",
        extra_env={"FAKE_DOCKER_INSPECT": "Platform: linux/amd64\n"},
    )
    assert amd.returncode != 0
    assert "not linux/arm64" in amd.stderr
    listed = run_script(
        tmp_path,
        "--tag",
        "v2",
        "--account",
        "1",
        extra_env={"FAKE_DOCKER_INSPECT": "MediaType: application/vnd.oci.image.index.v1+json\n"},
    )
    assert listed.returncode != 0
    assert "manifest list/index" in listed.stderr
    unknown = run_script(
        tmp_path,
        "--tag",
        "v3",
        "--account",
        "1",
        extra_env={"FAKE_DOCKER_INSPECT": "Name: example\n"},
    )
    assert unknown.returncode != 0
    assert "could not confirm linux/arm64" in unknown.stderr
    ok_list = run_script(
        tmp_path,
        "--tag",
        "v4",
        "--account",
        "1",
        extra_env={"FAKE_DOCKER_INSPECT": "Platform: linux/arm64\n"},
    )
    assert ok_list.returncode == 0, ok_list.stderr

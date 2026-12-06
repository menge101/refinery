"""Build and run the apply-prompt AgentCore image.

Excluded from default pytest / CI (needs Docker, ARM64, and image pulls).

    uv run pytest -m docker -n0 --no-cov

Then ``scripts/apply-prompt-agent-image.sh``, set
``AGENT_RUNTIME_ATTACH`` true, and bump ``AGENT_RUNTIME_IMAGE_TAG`` before
the second ``apply_prompt`` deploy. Do not reuse an immutable tag.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request

import pytest

from infrastructure.apply_prompt_stack import agent_runtime_image_build_command
from lib.aws.apply_prompt.runtime_config import APPLY_PROMPT_RUNTIME_CONFIG

pytestmark = pytest.mark.docker

IMAGE_TAG = "apply-prompt-agent:pytest"
# AgentCore injects a region. Dummy keys skip IMDS so local ping does not hang.
RUNTIME_ENV = (
    "-e",
    "AWS_DEFAULT_REGION=us-east-1",
    "-e",
    "AWS_REGION=us-east-1",
    "-e",
    "AWS_ACCESS_KEY_ID=testing",
    "-e",
    "AWS_SECRET_ACCESS_KEY=testing",
    "-e",
    "AWS_EC2_METADATA_DISABLED=true",
)
SMOKE_SCRIPT = """
set -eu
python -c 'import sys; assert sys.version_info[:2] == (3, 15), sys.version'
node -e 'const p=process.versions.node.split(".").map(Number); if (p[0]<22||(p[0]===22&&p[1]<13)) process.exit(1)'
test "$(uname -m)" = aarch64
command -v npm >/dev/null
command -v git >/dev/null
command -v node >/dev/null
python -c 'import shutil; assert shutil.which("npm"); assert shutil.which("git"); assert shutil.which("node")'
python -c 'from lib.aws.apply_prompt_runtime.agent import LISTEN_PORT, handle_http_request; assert LISTEN_PORT == 8080'
python -c 'from lib.aws.apply_prompt.execute import process_one'
git --version
npm --version
workdir=$(mktemp -d)
git -C "$workdir" init
git -C "$workdir" -c user.email=pytest@local -c user.name=pytest commit --allow-empty -m ok
pkg=$(mktemp -d)
printf '%s\\n' '{"name":"apply-prompt-smoke","version":"1.0.0","private":true}' > "$pkg/package.json"
cd "$pkg"
npm install --ignore-scripts --no-audit --no-fund
"""


def _run(args: list[str], *, timeout: int = 60, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    completed = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=merged, check=False)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise AssertionError(f"{args} failed ({completed.returncode}): {detail}")
    return completed


@pytest.fixture(scope="module")
def agent_image() -> str:
    try:
        _run(["docker", "info"], timeout=20)
    except FileNotFoundError:
        pytest.skip("docker is not installed")
    except AssertionError as exc:
        pytest.skip(str(exc))
    _run(
        agent_runtime_image_build_command(IMAGE_TAG, runtime=APPLY_PROMPT_RUNTIME_CONFIG),
        timeout=600,
        env={"DOCKER_BUILDKIT": "1", "BUILDX_NO_DEFAULT_ATTESTATIONS": "1"},
    )
    return IMAGE_TAG


def test_image_has_python_node_git_and_can_use_them(agent_image: str) -> None:
    completed = _run(
        ["docker", "run", "--rm", "--platform", "linux/arm64", agent_image, "sh", "-c", SMOKE_SCRIPT],
        timeout=180,
    )
    output = f"{completed.stdout}\n{completed.stderr}"
    assert "git version" in output


def test_image_serves_agentcore_http_contract(agent_image: str) -> None:
    container = _run(
        [
            "docker",
            "run",
            "-d",
            "--platform",
            "linux/arm64",
            "-p",
            "127.0.0.1:0:8080",
            *RUNTIME_ENV,
            agent_image,
        ]
    ).stdout.strip()
    try:
        port = _run(
            [
                "docker",
                "inspect",
                "-f",
                '{{(index (index .NetworkSettings.Ports "8080/tcp") 0).HostPort}}',
                container,
            ]
        ).stdout.strip()
        assert port.isdigit(), port
        ping = _wait_json(f"http://127.0.0.1:{port}/ping")
        assert ping == {"status": "Healthy"}
        missing = _post_json(f"http://127.0.0.1:{port}/invocations", {})
        assert missing[0] == 500
        assert "slug" in str(missing[1].get("error", ""))
        wrapped = _post_json(f"http://127.0.0.1:{port}/invocations", {"input": {"prompt": ""}})
        assert wrapped[0] == 500
        assert "runId" in str(wrapped[1].get("error", ""))
    except Exception as exc:
        logs = subprocess.run(["docker", "logs", container], capture_output=True, text=True, check=False)
        raise AssertionError(f"{exc}\n{(logs.stdout or '') + (logs.stderr or '')}") from exc
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, check=False)


def _wait_json(url: str, *, attempts: int = 60) -> dict[str, object]:
    last = ""
    for _ in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if isinstance(payload, dict):
                return {str(key): value for key, value in payload.items()}
            last = repr(payload)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            last = str(exc)
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {url}: {last}")


def _post_json(url: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
            return response.status, _as_object(payload)
    except urllib.error.HTTPError as exc:
        payload = json.loads(exc.read().decode("utf-8"))
        return exc.code, _as_object(payload)


def _as_object(payload: object) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise AssertionError(f"expected JSON object, got {payload!r}")
    return {str(key): value for key, value in payload.items()}

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from lib.aws.bitbucket.client import CommandRunner, basic_headers

LOGGER = logging.getLogger(__name__)

GIT_HTTP_USER = "x-token-auth"


def git_extra_header(token: str) -> str:
    auth = basic_headers(GIT_HTTP_USER, token)["Authorization"]
    return f"http.extraHeader=Authorization: {auth}"


def redact_args(args: list[str]) -> str:
    redacted: list[str] = []
    skip_next = False
    for item in args:
        if skip_next:
            skip_next = False
            if item.startswith("http.extraHeader="):
                redacted.append("http.extraHeader=***")
            else:
                redacted.append(item)
            continue
        if item == "-c":
            redacted.append(item)
            skip_next = True
            continue
        redacted.append(item)
    return " ".join(redacted)


def run_command(
    runner: CommandRunner,
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> str:
    LOGGER.debug("run %s cwd=%s", redact_args(args), cwd)
    completed = runner(
        args,
        capture_output=True,
        text=True,
        check=False,
        cwd=str(cwd) if cwd else None,
        env=env,
    )
    if not isinstance(completed, subprocess.CompletedProcess):
        raise RuntimeError("command runner returned an unexpected result")
    if completed.returncode != 0:
        stderr = str(completed.stderr or completed.stdout or "").strip()
        LOGGER.error("command failed (%s): %s", redact_args(args), stderr)
        raise RuntimeError(f"command failed ({redact_args(args)}): {stderr}")
    stdout = str(completed.stdout or "")
    if stdout.strip():
        LOGGER.debug("command ok (%s): %s", redact_args(args), stdout.strip())
    return stdout


def clone_repository(
    workspace: str,
    slug: str,
    dest: Path,
    *,
    branch: str,
    token: str,
    runner: CommandRunner,
) -> Path:
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    url = f"https://bitbucket.org/{workspace}/{slug}.git"
    header = git_extra_header(token)
    run_command(
        runner,
        ["git", "-c", header, "clone", "--depth", "1", "--branch", branch, url, str(dest)],
    )
    return dest


def checkout_branch(repo: Path, name: str, runner: CommandRunner) -> None:
    run_command(runner, ["git", "checkout", "-B", name], cwd=repo)


def stage_and_commit(
    repo: Path,
    paths: list[Path],
    *,
    message: str,
    account: str,
    runner: CommandRunner,
) -> bool:
    relative = [str(path.relative_to(repo)) for path in paths if path.exists()]
    if not relative:
        return False
    run_command(runner, ["git", "add", "--", *relative], cwd=repo)
    status = run_command(runner, ["git", "status", "--porcelain", "--", *relative], cwd=repo)
    if not status.strip():
        return False
    email = account.strip() or "package-bump@local"
    run_command(
        runner,
        [
            "git",
            "-c",
            f"user.name={email}",
            "-c",
            f"user.email={email}",
            "commit",
            "-m",
            message,
        ],
        cwd=repo,
    )
    return True


def push_branch(
    repo: Path,
    branch: str,
    *,
    token: str,
    runner: CommandRunner,
) -> None:
    header = git_extra_header(token)
    run_command(
        runner,
        ["git", "-c", header, "push", "-u", "origin", f"HEAD:{branch}"],
        cwd=repo,
    )


def clone_branch_name(created: dict[str, object] | None, requested: str, default_branch: str) -> str:
    if created is None:
        return default_branch
    name = created.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return requested


__all__ = [
    "GIT_HTTP_USER",
    "checkout_branch",
    "clone_branch_name",
    "clone_repository",
    "git_extra_header",
    "push_branch",
    "redact_args",
    "run_command",
    "stage_and_commit",
]

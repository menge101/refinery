from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import cast

import boto3

from lib.aws.apply_prompt.bedrock import ConverseClient, generate_proposal
from lib.aws.apply_prompt.branch_protection import (
    apply_unprotected,
    load_assessment,
    proposal_for,
    status_for,
    write_preview,
)
from lib.aws.apply_prompt.bundle import (
    KNOWN_SKILLS,
    SKILL_BRANCH_PROTECTION,
    SKILL_MERGE_MODERNIZE,
    SKILL_MODERNIZE_NPM,
    load_prompt_bundle,
    resolve_apply_prompt_secret_id,
    skill_uses_bedrock,
)
from lib.aws.apply_prompt.merge_modernize import process_merge_modernize
from lib.aws.apply_prompt.modernize import process_modernize
from lib.aws.apply_prompt.models import (
    CLASSIFY_MAX_TOKENS,
    DEFAULT_CLASSIFY_DIR,
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MODEL_ID,
    DEFAULT_REGION,
    EDIT_MAX_TOKENS,
    Mode,
    ProgressCallback,
    RepoOutcome,
    RunResult,
    apply_branch_name,
    inventory_stem,
    resolve_mode,
    split_repo_paths,
)
from lib.aws.apply_prompt.prompt import Proposal, build_user_message, load_context_files
from lib.aws.apply_prompt.report import write_classify_outputs
from lib.aws.apply_prompt.targets import resolve_slugs
from lib.aws.bitbucket.client import (
    CommandRunner,
    HttpFetch,
    HttpPost,
    bearer_headers,
    create_branch,
    create_pullrequest,
    default_fetch,
    default_post,
    find_open_pullrequest,
    get_branch,
    get_repository,
    pullrequest_html_url,
    read_repository_file,
    ref_target_hash,
    repository_default_branch,
)
from lib.aws.bitbucket.credentials import (
    ClientSession,
    SecretsClient,
    resolve_workspace_account,
    resolve_write_token,
)
from lib.aws.bitbucket.git import (
    checkout_branch,
    clone_branch_name,
    clone_repository,
    push_branch,
    stage_and_commit,
)
from lib.aws.bitbucket.models import DEFAULT_WORKSPACE

LOGGER = logging.getLogger(__name__)
LOCAL_MAX_SLUGS = 1


def _emit(report: ProgressCallback | None, verbose: bool, message: str) -> None:
    if report is not None:
        report(message)
    elif verbose:
        print(message, flush=True)


def _outcome(
    repository: str,
    slug: str,
    status: str,
    detail: str,
    pull_request: str = "",
    *,
    include: str = "",
    label: str = "",
    reason: str = "",
) -> RepoOutcome:
    return {
        "repository": repository,
        "slug": slug,
        "status": status,
        "detail": detail,
        "pull_request": pull_request,
        "include": include,
        "label": label,
        "reason": reason,
    }


def _classified(
    repository: str,
    slug: str,
    status: str,
    detail: str,
    proposal: Proposal,
    pull_request: str = "",
) -> RepoOutcome:
    return _outcome(
        repository,
        slug,
        status,
        detail,
        pull_request,
        include="true" if proposal.include else "false",
        label=proposal.label,
        reason=proposal.reason,
    )


def _write_classification(directory: Path, proposal: Proposal) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "INCLUDE.txt").write_text(("true" if proposal.include else "false") + "\n", encoding="utf-8")
    (directory / "LABEL.txt").write_text(proposal.label + "\n", encoding="utf-8")
    (directory / "REASON.md").write_text(proposal.reason + "\n", encoding="utf-8")


def _fetch_files(
    workspace: str,
    slug: str,
    paths: tuple[str, ...],
    *,
    revision: str,
    headers: dict[str, str],
    fetch: HttpFetch,
    max_bytes: int,
) -> dict[str, str | None]:
    files: dict[str, str | None] = {}
    for path in paths:
        body = read_repository_file(workspace, slug, path, revision=revision, headers=headers, fetch=fetch)
        if body is not None and len(body.encode("utf-8")) > max_bytes:
            raise RuntimeError(f"{path} is larger than {max_bytes} bytes")
        files[path] = body
    return files


def _write_files(repo: Path, files: dict[str, str]) -> list[Path]:
    written: list[Path] = []
    for relative, body in files.items():
        dest = repo / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body, encoding="utf-8")
        written.append(dest)
    return written


def _process_branch_protection(
    *,
    workspace: str,
    slug: str,
    mode: Mode,
    work_root: Path,
    persist: bool,
    headers: dict[str, str],
    fetch: HttpFetch,
    fetch_post: HttpPost,
) -> RepoOutcome:
    repository = f"{workspace}/{slug}"
    info = get_repository(workspace, slug, headers, fetch=fetch)
    default_branch = repository_default_branch(info)
    assessment = load_assessment(
        workspace=workspace,
        slug=slug,
        default_branch=default_branch,
        headers=headers,
        fetch=fetch,
    )
    proposal = proposal_for(assessment)
    status = status_for(mode, assessment.decision)
    if persist or mode in {"preview", "classify"}:
        _write_classification(work_root / slug, proposal)
    if mode == "preview":
        write_preview(work_root / slug, assessment)
    if mode == "apply" and assessment.decision == "unprotected":
        apply_unprotected(
            workspace=workspace,
            slug=slug,
            default_branch=default_branch,
            headers=headers,
            fetch_post=fetch_post,
        )
    return _classified(repository, slug, status, assessment.reason, proposal)


def _process_repo(
    *,
    workspace: str,
    slug: str,
    mode: Mode,
    paths: tuple[str, ...],
    prompt: str,
    context: tuple[tuple[str, str], ...],
    branch: str,
    fallback_title: str,
    model_id: str,
    max_bytes: int,
    work_root: Path,
    persist: bool,
    account: str,
    token: str,
    headers: dict[str, str],
    runner: CommandRunner,
    fetch: HttpFetch,
    fetch_post: HttpPost,
    bedrock: ConverseClient | None,
    skill_id: str = "",
    local: bool = False,
) -> RepoOutcome:
    LOGGER.debug("dispatch skill=%s mode=%s slug=%s", skill_id or "file-prompt", mode, slug)
    if skill_id == SKILL_BRANCH_PROTECTION:
        return _process_branch_protection(
            workspace=workspace,
            slug=slug,
            mode=mode,
            work_root=work_root,
            persist=persist,
            headers=headers,
            fetch=fetch,
            fetch_post=fetch_post,
        )
    if skill_id == SKILL_MODERNIZE_NPM:
        return process_modernize(
            workspace=workspace,
            slug=slug,
            mode=mode,
            work_root=work_root,
            persist=persist,
            branch=branch,
            account=account,
            token=token,
            headers=headers,
            runner=runner,
            fetch=fetch,
            fetch_post=fetch_post,
            bedrock=bedrock,
            model_id=model_id,
            local=local,
        )
    if skill_id == SKILL_MERGE_MODERNIZE:
        return process_merge_modernize(
            workspace=workspace,
            slug=slug,
            mode=mode,
            work_root=work_root,
            persist=persist,
            headers=headers,
            fetch=fetch,
            fetch_post=fetch_post,
        )
    repository = f"{workspace}/{slug}"
    if mode != "classify":
        existing = find_open_pullrequest(workspace, slug, branch, headers, fetch=fetch)
        if existing is not None:
            return _outcome(
                repository,
                slug,
                "skipped",
                "open pull request already exists",
                pullrequest_html_url(existing),
            )
    info = get_repository(workspace, slug, headers, fetch=fetch)
    default_branch = repository_default_branch(info)
    current = _fetch_files(
        workspace,
        slug,
        paths,
        revision=default_branch,
        headers=headers,
        fetch=fetch,
        max_bytes=max_bytes,
    )
    present = sum(1 for body in current.values() if body is not None)
    missing = len(paths) - present
    if mode == "plan":
        return _outcome(repository, slug, "planned", f"{present} present, {missing} missing")

    if bedrock is None:
        raise RuntimeError("Bedrock client is required")
    user_message = build_user_message(
        prompt=prompt,
        context=context,
        repository=repository,
        files=current,
    )
    proposal = generate_proposal(
        bedrock,
        user_message=user_message,
        allowed=paths,
        fallback_title=fallback_title,
        model_id=model_id,
        max_tokens=CLASSIFY_MAX_TOKENS if mode == "classify" else EDIT_MAX_TOKENS,
    )
    if not proposal.include:
        detail = proposal.reason or "excluded by classifier"
        if persist:
            _write_classification(work_root / slug, proposal)
        return _classified(repository, slug, "skipped", detail, proposal)
    if mode == "classify":
        detail = proposal.reason or "included"
        if persist:
            _write_classification(work_root / slug, proposal)
        return _classified(repository, slug, "included", detail, proposal)

    changed = {path: content for path, content in proposal.files.items() if current.get(path) != content}
    if mode == "preview":
        preview_dir = work_root / slug
        preview_dir.mkdir(parents=True, exist_ok=True)
        _write_classification(preview_dir, proposal)
        _write_files(preview_dir, proposal.files)
        (preview_dir / "PR_TITLE.txt").write_text(proposal.title + "\n", encoding="utf-8")
        (preview_dir / "PR_BODY.md").write_text(proposal.body + "\n", encoding="utf-8")
        detail = f"{len(changed)} changed, {missing} missing before edit"
        if persist:
            detail = f"{detail}; wrote {preview_dir}"
        return _classified(repository, slug, "previewed", detail, proposal)

    if not changed:
        return _classified(repository, slug, "skipped", "no file changes", proposal)

    default_ref = get_branch(workspace, slug, default_branch, headers, fetch=fetch)
    target_hash = ref_target_hash(default_ref) if default_ref is not None else ""
    created: dict[str, object] | None = None
    dest = work_root / slug
    try:
        if target_hash:
            created = create_branch(
                workspace,
                slug,
                branch,
                target_hash,
                headers,
                fetch_post=fetch_post,
                fetch=fetch,
            )
        clone_from = clone_branch_name(created, branch, default_branch)
        clone_repository(workspace, slug, dest, branch=clone_from, token=token, runner=runner)
        checkout_branch(dest, branch, runner)
        written = _write_files(dest, changed)
        committed = stage_and_commit(dest, written, message=proposal.commit + "\n", account=account, runner=runner)
        if not committed:
            return _classified(repository, slug, "skipped", "no file changes", proposal)
        push_branch(dest, branch, token=token, runner=runner)
        created_pr = create_pullrequest(
            workspace,
            slug,
            title=proposal.title,
            description=proposal.body,
            source_branch=branch,
            destination_branch=default_branch,
            headers=headers,
            fetch_post=fetch_post,
        )
        return _classified(
            repository,
            slug,
            "applied",
            "opened pull request",
            proposal,
            pullrequest_html_url(created_pr),
        )
    finally:
        if dest.exists() and not persist:
            shutil.rmtree(dest, ignore_errors=True)


def process_one(
    *,
    slug: str,
    mode: Mode | str = "plan",
    prompt: str = "",
    files: str = "",
    skill_id: str = "",
    workspace: str = "",
    account: str = "",
    branch: str = "",
    model_id: str = DEFAULT_MODEL_ID,
    token: str,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    work_root: Path | None = None,
    persist: bool = False,
    context: tuple[tuple[str, str], ...] = (),
    fetch: HttpFetch | None = None,
    fetch_post: HttpPost | None = None,
    runner: CommandRunner | None = None,
    bedrock: ConverseClient | None = None,
    session: ClientSession | None = None,
    region: str = DEFAULT_REGION,
    local: bool = False,
) -> RepoOutcome:
    selected_workspace = workspace.strip() or DEFAULT_WORKSPACE
    cleanup = False
    workdir = work_root
    LOGGER.info(
        "process_one start workspace=%s slug=%s mode=%s skill=%s",
        selected_workspace,
        slug,
        mode,
        skill_id,
    )
    try:
        selected_mode = str(mode).strip()
        if selected_mode not in {"plan", "preview", "apply", "classify"}:
            raise ValueError("mode must be plan, preview, apply, or classify")
        resolved_mode = selected_mode
        selected_skill = skill_id.strip()
        if selected_skill and selected_skill not in KNOWN_SKILLS:
            raise RuntimeError(f"unknown apply-prompt skill: {selected_skill}")
        if selected_skill:
            allowed = split_repo_paths(files) if files.strip() else ()
        else:
            allowed = split_repo_paths(files)
        selected_account = account.strip()
        branch_name = branch.strip() or "chore/apply-prompt"
        fallback_title = prompt.splitlines()[0].strip() if prompt.strip() else branch_name
        used_fetch = fetch or default_fetch
        used_post = fetch_post or default_post
        bedrock_client = bedrock
        if (local or skill_uses_bedrock(selected_skill, resolved_mode)) and bedrock_client is None:
            client_session = session or boto3.Session()
            bedrock_client = cast(
                ConverseClient,
                client_session.client("bedrock-runtime", region_name=region or DEFAULT_REGION),
            )
        command_runner: CommandRunner = runner if runner is not None else cast(CommandRunner, subprocess.run)
        if workdir is None:
            workdir = Path(tempfile.mkdtemp(prefix="apply-prompt-"))
            cleanup = not persist
        else:
            workdir.mkdir(parents=True, exist_ok=True)
        LOGGER.debug("process_one workdir=%s persist=%s cleanup=%s", workdir, persist, cleanup)
        outcome = _process_repo(
            workspace=selected_workspace,
            slug=slug,
            mode=resolved_mode,
            paths=allowed,
            prompt=prompt,
            context=context,
            branch=branch_name,
            fallback_title=fallback_title,
            model_id=model_id.strip() or DEFAULT_MODEL_ID,
            max_bytes=max_file_bytes,
            work_root=workdir,
            persist=persist,
            account=selected_account,
            token=token,
            headers=bearer_headers(token),
            runner=command_runner,
            fetch=used_fetch,
            fetch_post=used_post,
            bedrock=bedrock_client,
            skill_id=selected_skill,
            local=local,
        )
        log = LOGGER.error if outcome["status"] == "failed" else LOGGER.info
        log(
            "process_one done slug=%s status=%s label=%s detail=%s",
            outcome["slug"],
            outcome["status"],
            outcome["label"],
            outcome["detail"],
        )
        return outcome
    except Exception as exc:
        LOGGER.exception("process_one failed workspace=%s slug=%s", selected_workspace, slug)
        return _outcome(f"{selected_workspace}/{slug}", slug, "failed", str(exc))
    finally:
        if cleanup and workdir is not None:
            shutil.rmtree(workdir, ignore_errors=True)


def execute(
    *,
    prompt: str,
    files: str = "",
    context: str = "",
    repos: str = "",
    repos_file: str | Path = "",
    all_repos: bool = False,
    limit: int = 0,
    preview: bool = False,
    apply: bool = False,
    classify_only: bool = False,
    branch: str = "",
    work_dir: str | Path = "",
    token: str = "",
    secret_id: str = "",
    secret_key: str = "",
    region: str = DEFAULT_REGION,
    workspace: str = "",
    account: str = "",
    model_id: str = DEFAULT_MODEL_ID,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    config_path: Path | None = None,
    session: ClientSession | None = None,
    secrets: SecretsClient | None = None,
    bedrock: ConverseClient | None = None,
    verbose: bool = True,
    report: ProgressCallback | None = None,
    fetch: HttpFetch | None = None,
    fetch_post: HttpPost | None = None,
    runner: CommandRunner | None = None,
    local: bool = False,
) -> RunResult:
    mode = resolve_mode(preview=preview, apply=apply, classify_only=classify_only)
    if local:
        if all_repos:
            raise RuntimeError("apply-prompt-local refuses --all-repos")
        if not str(work_dir).strip():
            raise RuntimeError("--work-dir is required for apply-prompt-local")
    prompt_path = Path(prompt)
    bundle = load_prompt_bundle(prompt_path)
    instruction = bundle.instruction
    skill_id = bundle.skill_id
    if skill_id:
        if files.strip():
            split_repo_paths(files)
    else:
        split_repo_paths(files)
    loaded_context = load_context_files(context, max_bytes=max_file_bytes)
    selected_workspace, selected_account = resolve_workspace_account(
        workspace=workspace,
        account=account,
        config_path=config_path,
    )
    used_fetch = fetch or default_fetch
    used_post = fetch_post or default_post
    secrets_client = secrets
    if secrets_client is None and not token.strip():
        client_session = session or boto3.Session()
        secrets_client = cast(
            SecretsClient,
            client_session.client("secretsmanager", region_name=region or DEFAULT_REGION),
        )
    selected_secret = resolve_apply_prompt_secret_id(
        skill_id=skill_id,
        secret_id=secret_id,
        bundle_secret_id=bundle.secret_id,
    )
    write_token = resolve_write_token(
        token=token,
        secret_id=selected_secret,
        secret_key=secret_key,
        secrets=secrets_client,
    )
    headers = bearer_headers(write_token)
    slugs = resolve_slugs(
        repos=repos,
        repos_file=repos_file,
        all_repos=all_repos,
        limit=limit,
        workspace=selected_workspace or DEFAULT_WORKSPACE,
        headers=headers,
        fetch=used_fetch,
    )
    if local and len(slugs) > LOCAL_MAX_SLUGS:
        raise RuntimeError(f"apply-prompt-local accepts at most {LOCAL_MAX_SLUGS} repo; got {len(slugs)}")
    branch_name = apply_branch_name(bundle.source, branch)
    bedrock_client = bedrock
    if (local or skill_uses_bedrock(skill_id, mode)) and bedrock_client is None:
        client_session = session or boto3.Session()
        bedrock_client = cast(
            ConverseClient,
            client_session.client("bedrock-runtime", region_name=region or DEFAULT_REGION),
        )
    command_runner: CommandRunner = runner if runner is not None else cast(CommandRunner, subprocess.run)
    persist = Path(work_dir) if str(work_dir).strip() else None
    if persist is None and mode == "classify":
        persist = Path(DEFAULT_CLASSIFY_DIR) / inventory_stem(bundle.source)
    if persist is not None:
        persist.mkdir(parents=True, exist_ok=True)
        work_root = persist
        cleanup = False
    else:
        work_root = Path(tempfile.mkdtemp(prefix="apply-prompt-"))
        cleanup = True

    def emit(message: str) -> None:
        _emit(report, verbose, message)

    emit(f"{mode}: {len(slugs)} repos, branch {branch_name}")
    outcomes: list[RepoOutcome] = []
    try:
        for slug in slugs:
            result = process_one(
                slug=slug,
                mode=mode,
                prompt=instruction,
                files=files,
                skill_id=skill_id,
                workspace=selected_workspace or DEFAULT_WORKSPACE,
                account=selected_account,
                branch=branch_name,
                model_id=model_id,
                token=write_token,
                max_file_bytes=max_file_bytes,
                work_root=work_root,
                persist=persist is not None,
                context=loaded_context,
                fetch=used_fetch,
                fetch_post=used_post,
                runner=command_runner,
                bedrock=bedrock_client,
                session=session,
                region=region,
                local=local,
            )
            outcomes.append(result)
            emit(f"{result['repository']}: {result['status']} {result['detail']}")
            if result["pull_request"]:
                emit(result["pull_request"])
    finally:
        if cleanup:
            shutil.rmtree(work_root, ignore_errors=True)

    if mode == "classify":
        repos_path = write_classify_outputs(work_root, outcomes)
        emit(f"wrote {repos_path}")
    applied = sum(1 for item in outcomes if item["status"] == "applied")
    skipped = sum(1 for item in outcomes if item["status"] == "skipped")
    failed = sum(1 for item in outcomes if item["status"] == "failed")
    included = sum(1 for item in outcomes if item["include"] == "true")
    pull_requests = [item["pull_request"] for item in outcomes if item["pull_request"]]
    return {
        "mode": mode,
        "prompt": str(prompt_path),
        "branch": branch_name,
        "planned": len(slugs),
        "applied": applied,
        "skipped": skipped,
        "failed": failed,
        "included": included,
        "pull_requests": pull_requests,
        "outcomes": outcomes,
    }

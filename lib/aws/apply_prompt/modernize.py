from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, NamedTuple

from lib.aws.apply_prompt.bedrock import ConverseClient, generate_proposal
from lib.aws.apply_prompt.log import clip_text
from lib.aws.apply_prompt.models import ERGO_TEST_MAX_TOKENS, TEST_MAX_TOKENS, Mode, RepoOutcome
from lib.aws.apply_prompt.prompt import Proposal, build_user_message
from lib.aws.bitbucket.client import (
    CommandRunner,
    HttpFetch,
    HttpPost,
    create_branch,
    create_pullrequest,
    find_open_pullrequest,
    get_branch,
    get_repository,
    pullrequest_html_url,
    read_repository_file,
    ref_target_hash,
    repository_default_branch,
)
from lib.aws.bitbucket.git import (
    checkout_branch,
    clone_branch_name,
    clone_repository,
    push_branch,
    stage_and_commit,
)

LOGGER = logging.getLogger(__name__)
NODE_FLOOR = (22, 13)
NODE_ENGINE = ">=22.13.0"
AUDIT_MAX_CYCLES = 8
TEST_MAX_CYCLES = 5
EVAL_MAX_CYCLES = 5
NPM_TIMEOUT_RC = 124
NPM_DEFAULT_TIMEOUT = 180
NPM_TIMEOUTS: dict[tuple[str, ...], int] = {
    ("test",): 180,
    ("run", "lint"): 120,
    ("run", "build"): 180,
    ("install",): 300,
    ("audit", "--json"): 120,
}
SKIP_AUDIT_BUMP_NAMES = frozenset({"eslint"})
SKIP_AUDIT_BUMP_PREFIXES = (
    "@eslint/",
    "eslint-config-",
    "eslint-plugin-",
    "@typescript-eslint/",
)
SOURCE_FILE_LIMIT = 8
SOURCE_CHAR_LIMIT = 12_000
MODERNIZE_BRANCH = "chore/apply-modernize-npm-library"
REFERENCE_ROOT = Path(__file__).resolve().parent / "reference"
BREW_NODE22_BIN = Path("/opt/homebrew/opt/node@22/bin")
REFERENCE_SCRIPT_PATHS = (
    "scripts/npm-auth.sh",
    "scripts/ci/assume-npm-ci-role.sh",
    "scripts/ci/export-npm-token-from-secrets.sh",
    "scripts/ci/assert-tag-matches-package-version.sh",
    "scripts/ci/assert-version-unpublished.sh",
)
Kind = Literal["npm-library", "js-service", "non-js", "already-modern"]
SERVICE_MARKERS = (
    "aws ecs",
    "ecs deploy",
    "copilot svc",
    "copilot deploy",
    "kubectl ",
    "helm upgrade",
    "sam deploy",
    "elasticbeanstalk",
    "serverless deploy",
)
SKIP_SOURCE_DIRS = {".git", "node_modules", "dist", "coverage", "build", ".next"}
SKIP_SOURCE_TREE = SKIP_SOURCE_DIRS | {"test", "tests", "__tests__", "spec"}
SKIP_SOURCE_NAMES = frozenset(
    {
        "eslint.config.js",
        "eslint.config.mjs",
        "eslint.config.cjs",
        "jest.config.js",
        "jest.config.ts",
        "jest.config.cjs",
        "jest.config.mjs",
        "jest.config.json",
        ".dependency-cruiser.js",
        ".dependency-cruiser.cjs",
        ".dependency-cruiser.json",
        "prettier.config.js",
        "prettier.config.cjs",
        "prettier.config.mjs",
        "babel.config.js",
        "babel.config.cjs",
        "webpack.config.js",
        "vite.config.js",
        "vite.config.ts",
        "tsconfig.json",
        "tsconfig.eslint.json",
    }
)
SOURCE_SUFFIXES = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}
LOCKFILES = ("package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock")
TEST_GLOBS = (
    "tests/**/*.test.*",
    "tests/**/*.spec.*",
    "test/**/*.test.*",
    "test/**/*.spec.*",
    "**/__tests__/**",
    "**/*.test.ts",
    "**/*.test.js",
    "**/*.spec.ts",
    "**/*.spec.js",
    "test/**/*.js",
    "test/**/*.ts",
    "tests/**/*.js",
    "tests/**/*.ts",
)
_ASSERTION = re.compile(r"\b(?:expect|assert(?:\.\w+)?)\s*\(")
_MODULE_SPECIFIER = re.compile(r"""(?:from\s+|require\s*\(\s*)['"]([^'"]+)['"]""", re.I)
_DIGEST_IMAGE = re.compile(r"image:\s*(\S+?)@sha256:[0-9a-fA-F]+", re.I)
_SEMGREP_CMD = re.compile(r"semgrep scan[^\n]+", re.I)
_SEMGREP_DOT = re.compile(r"p/javascript\s+\.(?:\s|$)", re.I)
_STEP_NAME = re.compile(r"(?m)^\s+name:\s+['\"]?([^'\"\n]+?)['\"]?\s*$")
_NODE14 = re.compile(r"\bnode\s*:?\s*14\b|\bnode14\b", re.I)

TEST_INSTRUCTION = """Add functional unit tests for this library's public API.

Each test must import the library under test (never package.json) and assert
observed vs expected return values, thrown errors, or mock-call arguments with
expect(...). Mock network, AWS, and third-party SDKs; do not hit live services.
Use Jest. Use ts-jest when the repo is TypeScript.

Do not change production or runtime code to make tests pass.
Do not return empty tests, comment-only bodies, it.todo, test.todo, or placeholders.
Coverage percentage is not the goal.

If npm-test.stderr is present, fix those compile or runtime failures. Do not
rewrite the same file with the same contents.

TypeScript tests must typecheck. Do not construct incomplete objects that fail
the type checker; fill every required field or use a type assertion (`as Type`).

Write tests only at allowed paths (tests/<stem>.test.ts or tests/<stem>.test.js).
Do not return package-lock.json or any other lockfile; npm install generates those.
Return a single JSON object { "files": { "path": "full file contents" } }.
Python owns retry loops; do not reloop in this reply.
"""


class ModernizeTrace:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def note(self, message: str) -> None:
        self.lines.append(message.rstrip())
        first = message.splitlines()[0] if message else ""
        LOGGER.info("modernize %s", first)

    def write(self, dest: Path) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        body = "\n".join(self.lines)
        if body:
            body += "\n"
        (dest / "TRACE.txt").write_text(body, encoding="utf-8")


class Classification(NamedTuple):
    kind: Kind
    include: bool
    reason: str
    stuck: tuple[str, ...] = ()


def resolve_modernize_branch(branch: str) -> str:
    selected = branch.strip()
    if not selected or selected == "chore/apply-prompt":
        return MODERNIZE_BRANCH
    return selected


def node_meets_floor(spec: str, floor: tuple[int, int] = NODE_FLOOR) -> bool:
    match = re.search(r"(\d+)(?:\.(\d+))?", spec)
    if match is None:
        return False
    major = int(match.group(1))
    minor = int(match.group(2) or "0")
    return (major, minor) >= floor


def classify_manifest(
    *,
    package_json: str | None,
    pipeline: str | None,
    renovate: str | None = None,
) -> Classification:
    if package_json is None:
        return Classification("non-js", False, "no package.json")
    try:
        manifest = json.loads(package_json)
    except json.JSONDecodeError:
        return Classification("non-js", False, "package.json is not valid JSON")
    if not isinstance(manifest, dict):
        return Classification("non-js", False, "package.json is not an object")
    pipeline_text = pipeline or ""
    lowered = pipeline_text.lower()
    if any(marker in lowered for marker in SERVICE_MARKERS):
        return Classification("js-service", False, "package.json is present but the pipeline deploys a service")
    if _already_modern(manifest, pipeline_text, renovate):
        return Classification("already-modern", False, "npm library already has tests, Node 22.13, and pipeline checks")
    return Classification("npm-library", True, "published or standalone JS/TS library")


def proposal_for(classification: Classification) -> Proposal:
    return Proposal(
        include=classification.include,
        label=classification.kind,
        reason=classification.reason,
        files={},
        title="chore: modernize npm library (node 22.13, tests, pipeline)",
        commit="Modernize npm library: tests, Node 22.13, and Bitbucket pipeline.",
        body=_pr_body(classification),
    )


def status_for(mode: Mode, classification: Classification) -> str:
    if classification.include:
        if mode == "plan":
            return "planned"
        if mode == "classify":
            return "included"
        if mode == "preview":
            return "previewed"
        return "applied"
    if mode == "plan":
        return "planned"
    return "skipped"


def planned_files(
    *,
    package_json: str,
    pipeline: str | None,
    renovate: str | None,
    scripts: dict[str, str] | None = None,
) -> dict[str, str]:
    parsed = json.loads(package_json)
    if not isinstance(parsed, dict):
        raise RuntimeError("package.json is not an object")
    updated = _prepare_manifest({str(key): value for key, value in parsed.items()})
    typescript = _is_typescript(updated)
    files: dict[str, str] = {
        "package.json": json.dumps(updated, indent=2) + "\n",
    }
    if _should_add_jest(updated):
        files["jest.config.cjs"] = jest_config(typescript=typescript)
        files[f"tests/package.test.{'ts' if typescript else 'js'}"] = smoke_test()
    if renovate is None:
        files["renovate.json"] = RENOVATE_JSON
    planned_pipeline = merge_library_pipeline(pipeline)
    if planned_pipeline is not None:
        files["bitbucket-pipelines.yml"] = planned_pipeline
        if scripts and "scripts/ci/" in planned_pipeline:
            files.update(scripts)
    return files


def load_reference_scripts(*, root: Path | None = None) -> dict[str, str]:
    base = root if root is not None else REFERENCE_ROOT
    LOGGER.info("loading reference scripts from %s", base)
    files: dict[str, str] = {}
    for path in REFERENCE_SCRIPT_PATHS:
        source = base / path
        LOGGER.debug("read reference %s", source)
        if not source.is_file():
            raise RuntimeError(f"reference scripts are missing {path}")
        body = source.read_text(encoding="utf-8")
        files[path] = body if body.endswith("\n") else f"{body}\n"
    LOGGER.info("loaded %s reference scripts from %s", len(files), base)
    return files


def library_pipeline_yaml() -> str:
    return LIBRARY_PIPELINE


def jest_config(*, typescript: bool) -> str:
    if typescript:
        return (
            "module.exports = {\n"
            '  preset: "ts-jest",\n'
            '  testEnvironment: "node",\n'
            '  testMatch: ["**/tests/**/*.test.ts"],\n'
            '  modulePathIgnorePatterns: ["dist", "coverage"],\n'
            "};\n"
        )
    return (
        "module.exports = {\n"
        '  testEnvironment: "node",\n'
        '  testMatch: ["**/tests/**/*.test.js"],\n'
        '  modulePathIgnorePatterns: ["dist", "coverage"],\n'
        "};\n"
    )


def smoke_test() -> str:
    return (
        'describe("package", () => {\n'
        '  it("declares a name", () => {\n'
        '    expect(require("../package.json").name).toBeTruthy();\n'
        "  });\n"
        "});\n"
    )


def recommended_bumps(audit: Mapping[str, object]) -> dict[str, str]:
    bumps: dict[str, str] = {}
    vulns = audit.get("vulnerabilities")
    if not isinstance(vulns, dict):
        return bumps
    for name, meta in vulns.items():
        if not isinstance(meta, dict):
            continue
        fix = meta.get("fixAvailable")
        if not isinstance(fix, dict):
            continue
        package = str(fix.get("name") or name).strip()
        version = str(fix.get("version") or "").strip()
        if package and version and not _skip_audit_bump(package):
            bumps[package] = version
    return bumps


def _skip_audit_bump(package: str) -> bool:
    name = package.strip().lower()
    if name in SKIP_AUDIT_BUMP_NAMES:
        return True
    return any(name.startswith(prefix) for prefix in SKIP_AUDIT_BUMP_PREFIXES)


def audit_is_clean(audit: Mapping[str, object]) -> bool:
    metadata = audit.get("metadata")
    if isinstance(metadata, dict):
        vulns = metadata.get("vulnerabilities")
        if isinstance(vulns, dict):
            total = 0
            for key in ("info", "low", "moderate", "high", "critical"):
                raw = vulns.get(key) or 0
                total += int(raw) if isinstance(raw, (int, str)) and str(raw).isdigit() else 0
            return total == 0
    vulns = audit.get("vulnerabilities")
    return isinstance(vulns, dict) and not vulns


def diff_paths_allowed(paths: tuple[str, ...]) -> tuple[str, ...]:
    blocked = tuple(path for path in paths if path and not path_is_allowed(path))
    return blocked


def path_is_allowed(path: str) -> bool:
    text = path.strip().replace("\\", "/")
    if not text or text.startswith("/") or ".." in Path(text).parts:
        return False
    if text in ALLOWED_EXACT:
        return True
    return any(text.startswith(prefix) for prefix in ALLOWED_PREFIXES)


def apply_manifest_bumps(manifest: dict[str, object], bumps: Mapping[str, str]) -> bool:
    changed = False
    for field in ("dependencies", "devDependencies", "optionalDependencies"):
        block = manifest.get(field)
        if not isinstance(block, dict):
            continue
        for name, version in bumps.items():
            if name in block and str(block.get(name) or "") != version:
                block[name] = version
                changed = True
    return changed


def process_modernize(
    *,
    workspace: str,
    slug: str,
    mode: Mode,
    work_root: Path,
    persist: bool,
    branch: str,
    account: str,
    token: str,
    headers: dict[str, str],
    runner: CommandRunner,
    fetch: HttpFetch,
    fetch_post: HttpPost,
    bedrock: ConverseClient | None,
    model_id: str,
    local: bool = False,
) -> RepoOutcome:
    repository = f"{workspace}/{slug}"
    dest = work_root / slug
    trace = ModernizeTrace()
    try:
        return _process_modernize(
            workspace=workspace,
            slug=slug,
            mode=mode,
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
            repository=repository,
            dest=dest,
            trace=trace,
        )
    finally:
        if dest.exists() or persist or local:
            trace.write(dest)


def _process_modernize(
    *,
    workspace: str,
    slug: str,
    mode: Mode,
    persist: bool,
    branch: str,
    account: str,
    token: str,
    headers: dict[str, str],
    runner: CommandRunner,
    fetch: HttpFetch,
    fetch_post: HttpPost,
    bedrock: ConverseClient | None,
    model_id: str,
    local: bool,
    repository: str,
    dest: Path,
    trace: ModernizeTrace,
) -> RepoOutcome:
    try:
        info = get_repository(workspace, slug, headers, fetch=fetch)
    except RuntimeError as exc:
        if "(404)" not in str(exc):
            raise
        trace.note(f"repository not found: {repository}")
        proposal = Proposal(
            include=False,
            label="not-found",
            reason="Bitbucket repository does not exist",
            files={},
            title="",
            commit="",
            body="Bitbucket repository does not exist\n",
        )
        if persist or mode in {"preview", "classify"} or local:
            _write_classification(dest, proposal)
        return _classified(
            repository,
            slug,
            "skipped",
            "Bitbucket repository does not exist",
            proposal,
        )
    default_branch = repository_default_branch(info)
    package_json = read_repository_file(
        workspace, slug, "package.json", revision=default_branch, headers=headers, fetch=fetch
    )
    pipeline = read_repository_file(
        workspace,
        slug,
        "bitbucket-pipelines.yml",
        revision=default_branch,
        headers=headers,
        fetch=fetch,
    )
    renovate = read_repository_file(
        workspace, slug, "renovate.json", revision=default_branch, headers=headers, fetch=fetch
    )
    classification = classify_manifest(package_json=package_json, pipeline=pipeline, renovate=renovate)
    trace.note(
        f"kind={classification.kind} include={classification.include} "
        f"reason={classification.reason} mode={mode} local={local}"
    )
    LOGGER.info(
        "modernize %s mode=%s kind=%s include=%s reason=%s local=%s",
        repository,
        mode,
        classification.kind,
        classification.include,
        classification.reason,
        local,
    )
    proposal = proposal_for(classification)
    if persist or mode in {"preview", "classify"} or local:
        _write_classification(dest, proposal)
    if not classification.include:
        return _classified(repository, slug, status_for(mode, classification), classification.reason, proposal)
    if mode == "classify":
        return _classified(repository, slug, "included", classification.reason, proposal)
    if mode == "plan":
        return _classified(repository, slug, "planned", classification.reason, proposal)

    scripts: dict[str, str] = {}
    if not (pipeline and _pipeline_complete(pipeline)):
        scripts = load_reference_scripts()
    files = planned_files(
        package_json=package_json or "{}",
        pipeline=pipeline,
        renovate=renovate,
        scripts=scripts,
    )
    if mode == "preview" and not local:
        _write_files(dest, files)
        (dest / "PR_TITLE.txt").write_text(proposal.title + "\n", encoding="utf-8")
        (dest / "PR_BODY.md").write_text(proposal.body + "\n", encoding="utf-8")
        return _classified(repository, slug, "previewed", f"{len(files)} planned files", proposal)

    selected_branch = resolve_modernize_branch(branch)
    if not (local and mode == "preview"):
        existing = find_open_pullrequest(workspace, slug, selected_branch, headers, fetch=fetch)
        if existing is not None:
            return _classified(
                repository,
                slug,
                "skipped",
                "open pull request already exists",
                proposal,
                pullrequest_html_url(existing),
            )
    default_ref = get_branch(workspace, slug, default_branch, headers, fetch=fetch)
    target_hash = ref_target_hash(default_ref) if default_ref is not None else ""
    created: dict[str, object] | None = None
    if local and mode == "preview":
        clone_from = default_branch
    else:
        if target_hash:
            created = create_branch(
                workspace,
                slug,
                selected_branch,
                target_hash,
                headers,
                fetch_post=fetch_post,
                fetch=fetch,
            )
        clone_from = clone_branch_name(created, selected_branch, default_branch)
    clone_repository(workspace, slug, dest, branch=clone_from, token=token, runner=runner)
    checkout_branch(dest, selected_branch, runner)
    stuck, written, command_log = _apply_to_clone(
        dest,
        files,
        runner=runner,
        bedrock=bedrock,
        model_id=model_id,
        repository=repository,
        trace=trace,
    )
    if stuck:
        reason = _reason_with_stuck(classification.reason, stuck)
        if command_log:
            reason = f"{reason}: {clip_text(command_log, 2000)}"
        proposal = proposal._replace(
            label=_label_with_stuck(classification.kind, stuck),
            reason=reason,
            body=_pr_body(classification, stuck=stuck),
        )
        if persist or local:
            _write_classification(dest, proposal)
    if any(label in stuck for label in ("npm-not-in-runtime", "npm-install-failed")):
        return _classified(repository, slug, "failed", proposal.reason, proposal)
    (dest / "PR_TITLE.txt").write_text(proposal.title + "\n", encoding="utf-8")
    (dest / "PR_BODY.md").write_text(proposal.body + "\n", encoding="utf-8")
    if local and mode == "preview":
        detail = f"{len(written)} files in {dest}"
        if stuck:
            detail = f"{detail}; stuck {','.join(stuck)}"
        return _classified(repository, slug, "previewed", detail, proposal)
    committed = stage_and_commit(dest, written, message=proposal.commit + "\n", account=account, runner=runner)
    if not committed:
        return _classified(repository, slug, "skipped", "no file changes", proposal)
    push_branch(dest, selected_branch, token=token, runner=runner)
    created_pr = create_pullrequest(
        workspace,
        slug,
        title=proposal.title,
        description=proposal.body,
        source_branch=selected_branch,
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


def _apply_to_clone(
    dest: Path,
    planned: dict[str, str],
    *,
    runner: CommandRunner,
    bedrock: ConverseClient | None,
    model_id: str,
    repository: str,
    trace: ModernizeTrace | None = None,
) -> tuple[tuple[str, ...], list[Path], str]:
    tracer = trace or ModernizeTrace()
    stuck: list[str] = []
    original_pipeline = _file_text(dest / "bitbucket-pipelines.yml")
    files = dict(planned)
    keep_existing_tests = _has_real_tests(dest)
    if keep_existing_tests:
        files = {path: body for path, body in files.items() if not path.startswith("tests/")}
        files.pop("jest.config.cjs", None)
        tracer.note("skip generate_tests: existing functional tests")
        generated: dict[str, str] = {}
    else:
        generated = _generate_tests(dest, bedrock=bedrock, model_id=model_id, repository=repository, trace=tracer)
    files = _without_hollow_tests(files)
    files.update(generated)
    tracer.note(f"writing files: {sorted(files)}")
    LOGGER.debug("modernize writing %s files under %s", len(files), dest)
    written = _write_files(dest, files)
    written = _discard_hollow_tests(dest, written)
    node_bin = _preferred_node_bin()
    if node_bin is not None:
        tracer.note(f"using node from {node_bin}")
    npm = shutil.which("npm")
    LOGGER.info("npm on PATH: %s", npm or "missing")
    if npm is None:
        tracer.note("npm missing on PATH")
        stuck.append("npm-not-in-runtime")
        return tuple(stuck), [], ""
    synced, output = _sync_lockfile(dest, runner)
    tracer.note(f"npm install ok={synced}\n{clip_text(output, 4000)}")
    if not synced:
        stuck.append("npm-install-failed")
        return tuple(stuck), [], output
    written.extend(_lockfile_paths(dest))
    if _has_build_script(dest):
        built = _run_npm(dest, runner, ["run", "build"])
        tracer.note(f"npm run build rc={built.returncode}\n{clip_text(_command_output(built), 4000)}")
    else:
        tracer.note("no scripts.build; skipped npm run build")
    eval_ok = False
    last_test_ok = False
    last_failure = ""
    for cycle in range(EVAL_MAX_CYCLES):
        tracer.note(f"eval cycle {cycle + 1}/{EVAL_MAX_CYCLES}")
        written = _discard_hollow_tests(dest, written)
        updated_pipeline = _file_text(dest / "bitbucket-pipelines.yml") or ""
        problems = pipeline_minimum_problems(original_pipeline or "", updated_pipeline)
        if problems:
            tracer.note("pipeline_minimum_problems: " + "; ".join(problems))
        repaired = _repair_pipeline(dest, original_pipeline)
        if repaired is not None:
            tracer.note("repaired bitbucket-pipelines.yml")
            written.append(repaired)
        result = _run_npm(dest, runner, ["test"])
        last_failure = _command_output(result)
        tracer.note(f"npm test rc={result.returncode}\n{clip_text(last_failure, 4000)}")
        last_test_ok = result.returncode == 0 and _has_real_tests(dest)
        pipeline_ok = _pipeline_eval_ok(dest, original_pipeline)
        if last_test_ok and pipeline_ok:
            eval_ok = True
            break
        if result.returncode == NPM_TIMEOUT_RC:
            tracer.note("npm test timed out; skipping further eval cycles")
            break
        if keep_existing_tests:
            if pipeline_ok:
                break
            continue
        extra = _generate_tests(
            dest,
            bedrock=bedrock,
            model_id=model_id,
            repository=repository,
            trace=tracer,
            last_failure=last_failure,
        )
        if extra:
            written.extend(_write_files(dest, extra))
            continue
        if pipeline_ok:
            break
    if not eval_ok:
        if not last_test_ok:
            stuck.append("tests-red")
        if not _pipeline_eval_ok(dest, original_pipeline):
            stuck.append("needs-human")
    audit_stuck = _audit_loop(dest, runner)
    if audit_stuck:
        stuck.append("audit-stuck")
        tracer.note("audit-stuck")
    else:
        tracer.note("audit clean")
    if _has_lint_script(dest):
        lint = _run_npm(dest, runner, ["run", "lint"])
        tracer.note(f"npm run lint rc={lint.returncode}\n{clip_text(_command_output(lint), 4000)}")
        if lint.returncode != 0:
            stuck.append("lint-red")
    else:
        tracer.note("no scripts.lint; skipped npm run lint")
    written.extend(_lockfile_paths(dest))
    tracer.note(f"stuck={stuck} written={[str(path) for path in written]}")
    LOGGER.info("modernize apply stuck=%s written=%s", stuck, [str(path) for path in written])
    return tuple(stuck), written, output


def _test_max_tokens(model_id: str) -> int:
    if "ergo" in model_id.lower():
        return ERGO_TEST_MAX_TOKENS
    return TEST_MAX_TOKENS


def _allowed_test_paths(sources: list[Path]) -> tuple[str, ...]:
    paths: list[str] = []
    for source in sources:
        paths.append(f"tests/{source.stem}.test.ts")
        paths.append(f"tests/{source.stem}.test.js")
    return tuple(paths)


def _generate_tests(
    dest: Path,
    *,
    bedrock: ConverseClient | None,
    model_id: str,
    repository: str,
    trace: ModernizeTrace | None = None,
    last_failure: str = "",
) -> dict[str, str]:
    tracer = trace or ModernizeTrace()
    if bedrock is None:
        tracer.note("generate_tests: bedrock client missing")
        return {}
    sources = _source_files(dest)
    if not sources:
        tracer.note("generate_tests: no source files")
        return {}
    allowed = _allowed_test_paths(sources)
    tracer.note(
        "generate_tests sources="
        + ",".join(path.relative_to(dest).as_posix() for path in sources)
        + f" allowed={list(allowed)}"
    )
    current = {path: (dest / path).read_text(encoding="utf-8") if (dest / path).is_file() else None for path in allowed}
    context = tuple((str(path.relative_to(dest)), _clip(path.read_text(encoding="utf-8"))) for path in sources)
    if last_failure.strip():
        context = (*context, ("npm-test.stderr", _clip(last_failure)))
        tracer.note("generate_tests last_failure:\n" + clip_text(last_failure, 2000))
    raw_sink: list[str] = []
    try:
        proposal = generate_proposal(
            bedrock,
            user_message=build_user_message(
                prompt=TEST_INSTRUCTION,
                context=context,
                repository=repository,
                files=current,
            ),
            allowed=allowed,
            fallback_title="tests",
            model_id=model_id,
            max_tokens=_test_max_tokens(model_id),
            unknown_paths="ignore",
            raw_sink=raw_sink,
        )
    except RuntimeError as exc:
        tracer.note(f"generate_tests RuntimeError: {exc}")
        if raw_sink:
            tracer.note("generate_tests raw:\n" + clip_text(raw_sink[0], 8000))
        return {}
    if raw_sink:
        tracer.note("generate_tests raw:\n" + clip_text(raw_sink[0], 8000))
        payload = _parse_json(raw_sink[0])
        files = payload.get("files") if payload is not None else None
        if isinstance(files, dict):
            extra = [str(path) for path in files if str(path) not in allowed]
            if extra:
                tracer.note(f"generate_tests extra paths ignored: {extra}")
    kept: dict[str, str] = {}
    dropped: list[str] = []
    for path, body in proposal.files.items():
        if not body.strip():
            dropped.append(f"{path}: empty")
            continue
        if not _test_file_is_functional(body):
            dropped.append(f"{path}: hollow")
            continue
        kept[path] = body
    tracer.note(f"generate_tests kept={list(kept)} dropped={dropped}")
    return kept


def _audit_loop(dest: Path, runner: CommandRunner) -> bool:
    manifest_path = dest / "package.json"
    for _cycle in range(AUDIT_MAX_CYCLES):
        result = _run_npm(dest, runner, ["audit", "--json"])
        payload = _parse_json(result.stdout)
        if payload is not None and audit_is_clean(payload):
            return False
        bumps = recommended_bumps(payload) if payload is not None else {}
        if not bumps:
            return True
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not apply_manifest_bumps(raw, bumps):
            return True
        raw.pop("overrides", None)
        manifest_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        synced, _output = _sync_lockfile(dest, runner)
        if not synced:
            return True
    result = _run_npm(dest, runner, ["audit", "--json"])
    payload = _parse_json(result.stdout)
    return payload is None or not audit_is_clean(payload)


def _sync_lockfile(dest: Path, runner: CommandRunner) -> tuple[bool, str]:
    install = ["install", "--ignore-scripts", "--no-audit", "--no-fund"]
    result = _run_npm(dest, runner, install)
    output = _command_output(result)
    if result.returncode != 0 and "ERESOLVE" in output:
        LOGGER.warning("npm install ERESOLVE; retrying with --legacy-peer-deps")
        result = _run_npm(dest, runner, [*install, "--legacy-peer-deps"])
        output = _command_output(result)
    if result.returncode != 0:
        LOGGER.error("npm install failed rc=%s output=%s", result.returncode, output)
        return False, output
    LOGGER.debug("npm install succeeded output=%s", output)
    return True, output


def _command_output(result: subprocess.CompletedProcess[str]) -> str:
    stderr = str(result.stderr or "").strip()
    stdout = str(result.stdout or "").strip()
    if stderr and stdout:
        return clip_text(f"{stderr}\n{stdout}")
    return clip_text(stderr or stdout)


def _lockfile_paths(dest: Path) -> list[Path]:
    found: list[Path] = []
    for name in LOCKFILES:
        lock = dest / name
        if lock.is_file():
            found.append(lock)
    return found


def _parse_node_version(spec: str) -> tuple[int, int] | None:
    match = re.search(r"(\d+)(?:\.(\d+))?", spec)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2) or "0")


def _host_node_version() -> tuple[int, int] | None:
    node = shutil.which("node")
    if node is None:
        return None
    try:
        completed = subprocess.run([node, "-v"], capture_output=True, text=True, check=False, timeout=5)
    except OSError:
        return None
    return _parse_node_version(f"{completed.stdout} {completed.stderr}")


def _host_node_is_ok() -> bool:
    version = _host_node_version()
    return version is not None and version[0] == NODE_FLOOR[0] and version[1] >= NODE_FLOOR[1]


def _discover_node22_bin() -> Path | None:
    found: list[tuple[tuple[int, int], Path]] = []
    nvm = Path.home() / ".nvm" / "versions" / "node"
    if nvm.is_dir():
        for child in nvm.iterdir():
            version = _parse_node_version(child.name)
            bin_dir = child / "bin"
            if (
                version is not None
                and version[0] == NODE_FLOOR[0]
                and version >= NODE_FLOOR
                and (bin_dir / "node").is_file()
                and (bin_dir / "npm").is_file()
            ):
                found.append((version, bin_dir))
    if (BREW_NODE22_BIN / "node").is_file() and (BREW_NODE22_BIN / "npm").is_file():
        found.append(((22, 99), BREW_NODE22_BIN))
    if not found:
        return None
    return max(found, key=lambda item: item[0])[1]


def _preferred_node_bin() -> Path | None:
    override = os.environ.get("MODERNIZE_NODE_BIN", "").strip()
    if override:
        path = Path(override).expanduser()
        if path.is_file():
            path = path.parent
        if path.is_dir() and (path / "npm").is_file():
            return path
        return None
    if _host_node_is_ok():
        return None
    return _discover_node22_bin()


def _npm_env() -> dict[str, str]:
    env = os.environ.copy()
    bin_dir = _preferred_node_bin()
    if bin_dir is not None:
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    return env


def _npm_timeout(args: list[str]) -> int:
    for prefix, seconds in NPM_TIMEOUTS.items():
        if tuple(args[: len(prefix)]) == prefix:
            return seconds
    return NPM_DEFAULT_TIMEOUT


def _captured_text(raw: str | bytes | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw


def _timeout_result(exc: subprocess.TimeoutExpired, args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    stdout = _captured_text(exc.stdout if exc.stdout is not None else exc.output)
    stderr = _captured_text(exc.stderr)
    note = f"npm timed out after {timeout}s"
    LOGGER.error("npm %s %s", " ".join(args), note)
    return subprocess.CompletedProcess(
        ["npm", *args],
        NPM_TIMEOUT_RC,
        stdout,
        f"{stderr}\n{note}\n".lstrip(),
    )


def _run_npm(dest: Path, runner: CommandRunner, args: list[str]) -> subprocess.CompletedProcess[str]:
    LOGGER.debug("npm %s cwd=%s", " ".join(args), dest)
    timeout = _npm_timeout(args)
    try:
        completed = runner(
            ["npm", *args],
            capture_output=True,
            text=True,
            check=False,
            cwd=str(dest),
            env=_npm_env(),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return _timeout_result(exc, args, timeout)
    if not isinstance(completed, subprocess.CompletedProcess):
        raise RuntimeError("command runner returned an unexpected result")
    output = _command_output(completed)
    if completed.returncode == 0:
        LOGGER.debug("npm %s rc=0 output=%s", " ".join(args), output)
    else:
        LOGGER.error("npm %s rc=%s output=%s", " ".join(args), completed.returncode, output)
    return completed


def _prepare_manifest(manifest: dict[str, object]) -> dict[str, object]:
    copied = json.loads(json.dumps(manifest))
    raw = copied if isinstance(copied, dict) else dict(manifest)
    updated: dict[str, object] = {str(key): value for key, value in raw.items()}
    updated.pop("overrides", None)
    engines = updated.get("engines")
    if not isinstance(engines, dict):
        engines = {}
        updated["engines"] = engines
    current = str(engines.get("node") or "")
    if not node_meets_floor(current):
        engines["node"] = NODE_ENGINE
    scripts = updated.get("scripts")
    if not isinstance(scripts, dict):
        scripts = {}
        updated["scripts"] = scripts
    test_script = str(scripts.get("test") or "")
    keep_runner = _keeps_non_jest_runner(test_script)
    if not test_script or "no test specified" in test_script:
        scripts["test"] = "jest --runInBand"
    if "prepublishOnly" not in scripts and str(scripts.get("build") or "").strip():
        scripts["prepublishOnly"] = "npm run build"
    if "files" not in updated and _publishes_dist(updated):
        updated["files"] = ["dist"]
    publish = updated.get("publishConfig")
    if not isinstance(publish, dict):
        updated["publishConfig"] = {"access": "restricted"}
    if keep_runner:
        return updated
    dev = updated.get("devDependencies")
    if not isinstance(dev, dict):
        dev = {}
        updated["devDependencies"] = dev
    typescript = _is_typescript(updated)
    if "jest" not in dev:
        dev["jest"] = "^29.7.0"
    if typescript:
        if "ts-jest" not in dev:
            dev["ts-jest"] = "^29.2.5"
        if "@types/jest" not in dev:
            dev["@types/jest"] = "^29.5.14"
    return updated


def _already_modern(manifest: dict[str, object], pipeline: str, renovate: str | None) -> bool:
    engines = manifest.get("engines")
    node = str(engines.get("node") or "") if isinstance(engines, dict) else ""
    scripts = manifest.get("scripts")
    test_script = str(scripts.get("test") or "") if isinstance(scripts, dict) else ""
    return (
        node_meets_floor(node)
        and bool(test_script)
        and "no test specified" not in test_script
        and _pipeline_complete(pipeline)
        and renovate is not None
    )


def _pipeline_complete(pipeline: str) -> bool:
    present = _present_scanners(pipeline)
    return _has_npm_test(pipeline) and "gitleaks" in present and "trufflehog" in present


def _has_npm_test(pipeline: str) -> bool:
    return "npm test" in pipeline.lower()


def _present_scanners(pipeline: str) -> frozenset[str]:
    return frozenset(name for name, pattern in SCANNER_PATTERNS.items() if pattern.search(pipeline))


def _missing_scanners(pipeline: str) -> tuple[str, ...]:
    present = _present_scanners(pipeline)
    return tuple(name for name in SCANNER_IDS if name not in present)


def merge_library_pipeline(existing: str | None) -> str | None:
    if existing is None or not existing.strip():
        return LIBRARY_PIPELINE
    if _pipeline_complete(existing):
        return None
    if _split_pipelines(existing) is None:
        if _must_preserve_pipeline(existing):
            missing = _missing_scanners(existing)
            if not missing:
                return None
            LOGGER.info("preserving pinned pipeline; adding scanners without rewrite")
            return _merge_scanners_without_pipelines_key(existing, missing)
        return LIBRARY_PIPELINE
    missing = _missing_scanners(existing)
    if not missing:
        return None
    LOGGER.info("keeping existing pipeline steps; adding missing scanners: %s", ",".join(missing))
    return _add_scanner_steps(existing, missing)


def pipeline_minimum_problems(original: str, updated: str) -> tuple[str, ...]:
    if not original.strip():
        return ()
    if not updated.strip():
        return ("pipeline removed on the PR branch",)
    problems: list[str] = []
    for image in _stripped_digests(original, updated):
        problems.append(f"stripped digest pin on {image}")
    if _semgrep_broadened(original, updated):
        problems.append("replaced a specific semgrep path list with '.'")
    dest_scanners = _present_scanners(original)
    source_scanners = _present_scanners(updated)
    missing = tuple(name for name in dest_scanners if name not in source_scanners)
    if missing:
        problems.append("dropped scanners: " + ", ".join(missing))
    removed = sorted(_step_names(original) - _step_names(updated))
    if removed:
        problems.append("removed steps: " + ", ".join(removed))
    if _NODE14.search(original) and not _NODE14.search(updated):
        problems.append("removed a Node 14 step")
    return tuple(problems)


def _must_preserve_pipeline(existing: str) -> bool:
    if re.search(r"@sha256:[0-9a-fA-F]+", existing, re.I):
        return True
    if _NODE14.search(existing):
        return True
    commands = _SEMGREP_CMD.findall(existing)
    return bool(commands) and any(_SEMGREP_DOT.search(cmd) is None for cmd in commands)


def _merge_scanners_without_pipelines_key(existing: str, missing: tuple[str, ...]) -> str:
    steps_yaml = "".join(SCANNER_STEP_YAML[name] for name in missing)
    refs = "\n".join(f"    {SCANNER_REFS[name]}" for name in missing)
    return _ensure_newline(
        existing.rstrip() + "\n\ndefinitions:\n  steps:\n" + steps_yaml + "pipelines:\n  default:\n" + refs + "\n"
    )


def _is_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (
        path.startswith(("tests/", "test/", "__tests__/"))
        or name.endswith(".test.ts")
        or name.endswith(".test.js")
        or name.endswith(".test.tsx")
        or name.endswith(".spec.ts")
        or name.endswith(".spec.js")
    )


def _without_hollow_tests(files: dict[str, str]) -> dict[str, str]:
    return {path: body for path, body in files.items() if not _is_test_path(path) or _test_file_is_functional(body)}


def _file_text(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def _discard_hollow_tests(dest: Path, written: list[Path]) -> list[Path]:
    kept: list[Path] = []
    for path in written:
        if not path.is_file():
            continue
        relative = path.relative_to(dest).as_posix()
        if _is_test_path(relative) and not _test_file_is_functional(path.read_text(encoding="utf-8")):
            LOGGER.info("discarding hollow test %s", relative)
            path.unlink()
            continue
        kept.append(path)
    return kept


def _pipeline_eval_ok(dest: Path, original: str | None) -> bool:
    if original is None or not original.strip():
        return True
    updated = _file_text(dest / "bitbucket-pipelines.yml") or ""
    return not pipeline_minimum_problems(original, updated)


def _repair_pipeline(dest: Path, original: str | None) -> Path | None:
    if original is None or not original.strip():
        return None
    path = dest / "bitbucket-pipelines.yml"
    updated = _file_text(path) or ""
    if not pipeline_minimum_problems(original, updated):
        return None
    repaired = merge_library_pipeline(original)
    body = original if repaired is None else repaired
    if repaired is not None and pipeline_minimum_problems(original, repaired):
        LOGGER.warning("pipeline merge failed checklist; keeping original")
        body = original
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_ensure_newline(body), encoding="utf-8")
    return path


def _stripped_digests(dest: str, source: str) -> tuple[str, ...]:
    found: list[str] = []
    for match in _DIGEST_IMAGE.finditer(dest):
        image = match.group(1)
        if re.search(rf"image:\s*{re.escape(image)}@sha256:", source, re.I):
            continue
        if re.search(rf"image:\s*{re.escape(image)}(?:\s|$)", source, re.I | re.M):
            found.append(image)
    return tuple(found)


def _semgrep_broadened(dest: str, source: str) -> bool:
    dest_cmds = _SEMGREP_CMD.findall(dest)
    source_cmds = _SEMGREP_CMD.findall(source)
    dest_specific = any(_SEMGREP_DOT.search(cmd) is None for cmd in dest_cmds)
    source_dot = any(_SEMGREP_DOT.search(cmd) is not None for cmd in source_cmds)
    return dest_specific and source_dot


def _step_names(text: str) -> set[str]:
    return {match.group(1).strip() for match in _STEP_NAME.finditer(text)}


def _split_pipelines(text: str) -> tuple[str, str] | None:
    match = re.search(r"^pipelines:", text, re.M)
    if match is None:
        return None
    return text[: match.start()], text[match.start() :]


def _add_scanner_steps(existing: str, missing: tuple[str, ...]) -> str:
    split = _split_pipelines(existing)
    if split is None:
        return LIBRARY_PIPELINE
    head, tail = split
    steps_yaml = "".join(SCANNER_STEP_YAML[name] for name in missing)
    refs = tuple(SCANNER_REFS[name] for name in missing)
    combined = _with_scanner_definitions(head, steps_yaml).rstrip() + "\n"
    return _ensure_newline(_append_default_steps(combined + tail, refs))


def _with_scanner_definitions(head: str, steps_yaml: str) -> str:
    body = head.rstrip()
    if re.search(r"^definitions:\s*$", body, re.M):
        if re.search(r"^\s+steps:\s*$", body, re.M):
            return f"{body}\n{steps_yaml}"
        return f"{body}\n  steps:\n{steps_yaml}"
    if body:
        return f"{body}\n\ndefinitions:\n  steps:\n{steps_yaml}"
    return f"definitions:\n  steps:\n{steps_yaml}"


def _append_default_steps(text: str, refs: tuple[str, ...]) -> str:
    lines = text.splitlines()
    default_i: int | None = None
    default_indent = 0
    for index, line in enumerate(lines):
        match = re.match(r"^(\s*)default:\s*$", line)
        if match is None:
            continue
        default_i = index
        default_indent = len(match.group(1))
        break
    if default_i is None:
        pipelines_i = next((index for index, line in enumerate(lines) if line.startswith("pipelines:")), 0)
        insert_at = pipelines_i + 1
        block = ["  default:", *[f"    {ref}" for ref in refs]]
        return "\n".join([*lines[:insert_at], *block, *lines[insert_at:]])
    insert_at = len(lines)
    item_indent = "    "
    for index in range(default_i + 1, len(lines)):
        raw = lines[index]
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent <= default_indent:
            insert_at = index
            break
        dashed = re.match(r"^(\s+)-\s", raw)
        if dashed:
            item_indent = dashed.group(1)
    block = [f"{item_indent}{ref}" for ref in refs]
    return "\n".join([*lines[:insert_at], *block, *lines[insert_at:]])


def _ensure_newline(text: str) -> str:
    return text if text.endswith("\n") else f"{text}\n"


def _is_typescript(manifest: Mapping[str, object]) -> bool:
    for field in ("main", "types", "typings", "module"):
        value = str(manifest.get(field) or "")
        if value.endswith(".ts") or value.endswith(".d.ts"):
            return True
    dev = manifest.get("devDependencies")
    if isinstance(dev, dict) and "typescript" in dev:
        return True
    deps = manifest.get("dependencies")
    return isinstance(deps, dict) and "typescript" in deps


def _package_script(dest: Path, name: str) -> str:
    path = dest / "package.json"
    if not path.is_file():
        return ""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return ""
    scripts = raw.get("scripts") if isinstance(raw, dict) else None
    if not isinstance(scripts, dict):
        return ""
    return str(scripts.get(name) or "").strip()


def _has_lint_script(dest: Path) -> bool:
    return bool(_package_script(dest, "lint"))


def _has_build_script(dest: Path) -> bool:
    return bool(_package_script(dest, "build"))


def _has_real_tests(repo: Path) -> bool:
    for pattern in TEST_GLOBS:
        for path in repo.glob(pattern):
            if not path.is_file() or not SKIP_SOURCE_DIRS.isdisjoint(path.parts):
                continue
            if _test_file_is_functional(path.read_text(encoding="utf-8")):
                return True
    return False


def _test_file_is_functional(text: str) -> bool:
    if _ASSERTION.search(text) is None:
        return False
    for specifier in _MODULE_SPECIFIER.findall(text):
        lowered = specifier.strip().lower().rsplit("/", 1)[-1]
        if lowered != "package.json":
            return True
    return False


def _keeps_non_jest_runner(test_script: str) -> bool:
    text = test_script.strip()
    if not text or "no test specified" in text:
        return False
    return "jest" not in text.lower()


def _should_add_jest(manifest: Mapping[str, object]) -> bool:
    scripts = manifest.get("scripts")
    test_script = str(scripts.get("test") or "") if isinstance(scripts, dict) else ""
    return not _keeps_non_jest_runner(test_script)


def _publishes_dist(manifest: Mapping[str, object]) -> bool:
    for field in ("main", "module", "types", "typings"):
        value = str(manifest.get(field) or "").replace("\\", "/").lstrip("./")
        if value == "dist" or value.startswith("dist/"):
            return True
    return False


def _is_tool_config(path: Path) -> bool:
    name = path.name
    if name.startswith("."):
        return True
    if name in SKIP_SOURCE_NAMES:
        return True
    return (
        name.endswith(".test.ts") or name.endswith(".test.js") or name.endswith(".spec.ts") or name.endswith(".spec.js")
    )


def _source_files(repo: Path) -> list[Path]:
    found: list[Path] = []
    for path in sorted(repo.rglob("*")):
        if not path.is_file() or path.suffix not in SOURCE_SUFFIXES:
            continue
        relative = path.relative_to(repo)
        if not SKIP_SOURCE_TREE.isdisjoint(relative.parts):
            continue
        if _is_tool_config(path):
            continue
        found.append(path)
        if len(found) >= SOURCE_FILE_LIMIT:
            break
    return found


def _clip(text: str) -> str:
    if len(text) <= SOURCE_CHAR_LIMIT:
        return text
    return text[:SOURCE_CHAR_LIMIT] + "\n"


def _parse_json(raw: str) -> dict[str, object] | None:
    text = raw.strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            payload = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
    return payload if isinstance(payload, dict) else None


def _label_with_stuck(kind: str, stuck: tuple[str, ...]) -> str:
    if not stuck:
        return kind
    return f"{kind}:{','.join(stuck)}"


def _reason_with_stuck(reason: str, stuck: tuple[str, ...]) -> str:
    if not stuck:
        return reason
    return f"{reason} ({', '.join(stuck)})"


def _classified(
    repository: str,
    slug: str,
    status: str,
    detail: str,
    proposal: Proposal,
    pull_request: str = "",
) -> RepoOutcome:
    return {
        "repository": repository,
        "slug": slug,
        "status": status,
        "detail": detail,
        "pull_request": pull_request,
        "include": "true" if proposal.include else "false",
        "label": proposal.label,
        "reason": proposal.reason,
    }


def _write_classification(directory: Path, proposal: Proposal) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "INCLUDE.txt").write_text(("true" if proposal.include else "false") + "\n", encoding="utf-8")
    (directory / "LABEL.txt").write_text(proposal.label + "\n", encoding="utf-8")
    (directory / "REASON.md").write_text(proposal.reason + "\n", encoding="utf-8")


def _write_files(repo: Path, files: dict[str, str]) -> list[Path]:
    written: list[Path] = []
    for relative, body in files.items():
        dest = repo / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body, encoding="utf-8")
        written.append(dest)
    return written


def _pr_body(classification: Classification, stuck: tuple[str, ...] = ()) -> str:
    lines = [
        "One modernization PR for this npm library:",
        "",
        "- Unit tests (Jest) and a pipeline that runs `npm test` on pull requests",
        "- `engines.node` at least 22.13.0",
        "- Default-branch scanners (npm audit, Trivy, Gitleaks, Trufflehog) and Renovate",
        "- Tag publish pipeline for npm libraries",
        "",
        classification.reason,
    ]
    if stuck:
        lines.extend(["", "Stuck labels (human review): " + ", ".join(stuck)])
    return "\n".join(lines) + "\n"


SCANNER_IDS = ("semgrep", "gitleaks", "trufflehog")
SCANNER_PATTERNS = {
    "semgrep": re.compile(r"\bsemgrep\b", re.I),
    "gitleaks": re.compile(r"\bgit[-_]?leaks\b", re.I),
    "trufflehog": re.compile(r"\btrufflehog\b", re.I),
}
SCANNER_REFS = {
    "semgrep": "- step: *semgrep",
    "gitleaks": "- step: *gitleaks",
    "trufflehog": "- step: *trufflehog",
}
SCANNER_STEP_YAML = {
    "semgrep": (
        "    - step: &semgrep\n"
        "        name: Semgrep\n"
        "        image: semgrep/semgrep:1.186.0\n"
        "        script:\n"
        "          - semgrep scan --metrics=off --error --config p/javascript .\n"
    ),
    "gitleaks": (
        "    - step: &gitleaks\n"
        "        name: Gitleaks\n"
        "        image: ghcr.io/gitleaks/gitleaks:v8.30.1\n"
        "        clone:\n"
        "          depth: full\n"
        "        script:\n"
        '          - gitleaks git . --log-opts="--all" --redact --exit-code 1\n'
    ),
    "trufflehog": (
        "    - step: &trufflehog\n"
        "        name: Trufflehog\n"
        "        image: trufflesecurity/trufflehog:3.100.1\n"
        "        clone:\n"
        "          depth: full\n"
        "        script:\n"
        "          - trufflehog git file://. --results=verified --fail\n"
    ),
}

ALLOWED_EXACT = frozenset(
    {
        "package.json",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bitbucket-pipelines.yml",
        "renovate.json",
        "eslint.config.js",
        "eslint.config.mjs",
        "eslint.config.cjs",
        ".eslintrc.js",
        ".eslintrc.cjs",
        ".eslintrc.json",
        "tsconfig.json",
        "tsconfig.eslint.json",
        "jest.config.js",
        "jest.config.ts",
        "jest.config.cjs",
        "jest.config.mjs",
        "jest.config.json",
        ".npmignore",
        "scripts/npm-auth.sh",
    }
)
ALLOWED_PREFIXES = ("tests/", "test/", "__tests__/", "scripts/ci/")

RENOVATE_JSON = (
    json.dumps(
        {"$schema": "https://docs.renovatebot.com/renovate-schema.json", "extends": ["config:recommended"]}, indent=2
    )
    + "\n"
)

LIBRARY_PIPELINE = """image: node:22-bookworm

definitions:
  caches:
    trivy: /root/.cache/trivy
  steps:
    - step: &lint
        name: Lint
        oidc: true
        caches:
          - node
        script:
          - apt-get update -qq
          - apt-get install -y --no-install-recommends awscli ca-certificates jq
          - rm -rf /var/lib/apt/lists/*
          - export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-east-1}"
          - chmod +x scripts/npm-auth.sh scripts/ci/*.sh
          - source scripts/ci/assume-npm-ci-role.sh
          - source scripts/ci/export-npm-token-from-secrets.sh
          - npm ci
          - npm run lint
    - step: &semgrep
        name: Semgrep
        image: semgrep/semgrep:1.186.0
        script:
          - semgrep scan --metrics=off --error --config p/javascript .
    - step: &npm_audit
        name: npm audit
        oidc: true
        caches:
          - node
        script:
          - apt-get update -qq
          - apt-get install -y --no-install-recommends awscli ca-certificates jq
          - rm -rf /var/lib/apt/lists/*
          - export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-east-1}"
          - chmod +x scripts/npm-auth.sh scripts/ci/*.sh
          - source scripts/ci/assume-npm-ci-role.sh
          - source scripts/ci/export-npm-token-from-secrets.sh
          - npm ci
          - npm audit --audit-level=high
    - step: &trivy
        name: Trivy
        image: aquasec/trivy:0.76.2
        caches:
          - trivy
        script:
          - trivy fs --exit-code 1 --severity HIGH,CRITICAL --ignore-unfixed --scanners vuln --skip-dirs node_modules .
    - step: &test
        name: Test
        oidc: true
        caches:
          - node
        script:
          - apt-get update -qq
          - apt-get install -y --no-install-recommends awscli ca-certificates jq
          - rm -rf /var/lib/apt/lists/*
          - export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-east-1}"
          - chmod +x scripts/npm-auth.sh scripts/ci/*.sh
          - source scripts/ci/assume-npm-ci-role.sh
          - source scripts/ci/export-npm-token-from-secrets.sh
          - npm ci
          - npm test
    - step: &gitleaks
        name: Gitleaks
        image: ghcr.io/gitleaks/gitleaks:v8.30.1
        clone:
          depth: full
        script:
          - gitleaks git . --log-opts="--all" --redact --exit-code 1
    - step: &trufflehog
        name: Trufflehog
        image: trufflesecurity/trufflehog:3.100.1
        clone:
          depth: full
        script:
          - trufflehog git file://. --results=verified --fail
    - step: &version_gate
        name: Require unpublished package version
        oidc: true
        script:
          - apt-get update -qq
          - apt-get install -y --no-install-recommends awscli ca-certificates jq
          - rm -rf /var/lib/apt/lists/*
          - export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-east-1}"
          - chmod +x scripts/npm-auth.sh scripts/ci/*.sh
          - scripts/ci/assert-tag-matches-package-version.sh
          - source scripts/ci/assume-npm-ci-role.sh
          - source scripts/ci/export-npm-token-from-secrets.sh
          - scripts/ci/assert-version-unpublished.sh
    - step: &publish
        name: Publish package to npm
        oidc: true
        deployment: pkg-release
        caches:
          - node
        script:
          - apt-get update -qq
          - apt-get install -y --no-install-recommends awscli ca-certificates jq
          - rm -rf /var/lib/apt/lists/*
          - export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-east-1}"
          - chmod +x scripts/npm-auth.sh scripts/ci/*.sh
          - scripts/ci/assert-tag-matches-package-version.sh
          - source scripts/ci/assume-npm-ci-role.sh
          - source scripts/ci/export-npm-token-from-secrets.sh
          - scripts/ci/assert-version-unpublished.sh
          - npm ci
          - npm publish

pipelines:
  default:
    - &checks
      parallel:
        fail-fast: false
        steps:
          - step: *lint
          - step: *semgrep
          - step: *npm_audit
          - step: *trivy
          - step: *test
          - step: *gitleaks
          - step: *trufflehog
  pull-requests:
    "**":
      - parallel:
          fail-fast: true
          steps:
            - step: *lint
            - step: *semgrep
            - step: *npm_audit
            - step: *trivy
            - step: *test
  branches:
    develop:
      - *checks
    master:
      - *checks
  tags:
    "*.*.*":
      - step: *version_gate
      - parallel:
          fail-fast: true
          steps:
            - step: *lint
            - step: *semgrep
            - step: *npm_audit
            - step: *trivy
            - step: *test
      - step: *publish
"""


__all__ = [
    "AUDIT_MAX_CYCLES",
    "ALLOWED_EXACT",
    "ALLOWED_PREFIXES",
    "Classification",
    "MODERNIZE_BRANCH",
    "NODE_ENGINE",
    "REFERENCE_ROOT",
    "REFERENCE_SCRIPT_PATHS",
    "EVAL_MAX_CYCLES",
    "NPM_TIMEOUT_RC",
    "TEST_MAX_CYCLES",
    "apply_manifest_bumps",
    "audit_is_clean",
    "classify_manifest",
    "diff_paths_allowed",
    "jest_config",
    "library_pipeline_yaml",
    "load_reference_scripts",
    "merge_library_pipeline",
    "node_meets_floor",
    "path_is_allowed",
    "pipeline_minimum_problems",
    "planned_files",
    "process_modernize",
    "proposal_for",
    "recommended_bumps",
    "resolve_modernize_branch",
    "smoke_test",
    "status_for",
]

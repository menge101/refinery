from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import cast

import pytest

from lib.aws.bitbucket.client import CommandRunner

from lib.aws.apply_prompt.bundle import (
    SKILL_MODERNIZE_NPM,
    WRITE_SECRET_ID,
    load_prompt_bundle,
    resolve_apply_prompt_secret_id,
    skill_uses_bedrock,
)
from lib.aws.apply_prompt.execute import execute, process_one
from lib.aws.apply_prompt.models import ERGO_TEST_MAX_TOKENS, TEST_MAX_TOKENS
from lib.aws.apply_prompt.modernize import (
    AUDIT_MAX_CYCLES,
    EVAL_MAX_CYCLES,
    Classification,
    MODERNIZE_BRANCH,
    ModernizeTrace,
    NODE_ENGINE,
    NPM_TIMEOUT_RC,
    REFERENCE_SCRIPT_PATHS,
    apply_manifest_bumps,
    audit_is_clean,
    classify_manifest,
    diff_paths_allowed,
    jest_config,
    library_pipeline_yaml,
    load_reference_scripts,
    merge_library_pipeline,
    node_meets_floor,
    path_is_allowed,
    pipeline_minimum_problems,
    planned_files,
    process_modernize,
    proposal_for,
    recommended_bumps,
    resolve_modernize_branch,
    smoke_test,
    status_for,
)
from lib.aws.apply_prompt.modernize import (
    _add_scanner_steps,
    _append_default_steps,
    _apply_to_clone,
    _audit_loop,
    _clip,
    _discard_hollow_tests,
    _discover_node22_bin,
    _ensure_newline,
    _file_text,
    _generate_tests,
    _has_build_script,
    _has_lint_script,
    _has_real_tests,
    _host_node_is_ok,
    _host_node_version,
    _must_preserve_pipeline,
    _npm_env,
    _npm_timeout,
    _parse_node_version,
    _pipeline_eval_ok,
    _preferred_node_bin,
    _repair_pipeline,
    _label_with_stuck,
    _missing_scanners,
    _parse_json,
    _reason_with_stuck,
    _run_npm,
    _source_files,
    _sync_lockfile,
    _test_file_is_functional,
    _test_max_tokens,
    _with_scanner_definitions,
)
from tests.unit.test_apply_prompt import FakeBedrock, FakeRunner
from tests.unit.test_branch_protection import RecordingPost

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPT_DIR = REPO_ROOT / ".ai" / "prompts" / "modernize_npm_library"
PACKAGE = json.dumps({"name": "@maven/lib", "version": "1.0.0", "main": "dist/index.js"})
TS_PACKAGE = json.dumps(
    {
        "name": "@maven/lib",
        "version": "1.0.0",
        "types": "dist/index.d.ts",
        "devDependencies": {"typescript": "^5.7.2"},
    }
)


def _done(code: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["npm"], code, stdout, stderr)


class ModernizeFetch:
    def __init__(
        self,
        *,
        package: str | None = PACKAGE,
        pipeline: str | None = "image: node\n",
        renovate: str | None = None,
        prs: list[dict[str, object]] | None = None,
        default_hash: bool = True,
        slug: str = "my-lib",
        missing_repo: bool = False,
        repo_status: int = 200,
    ) -> None:
        self.package = package
        self.pipeline = pipeline
        self.renovate = renovate
        self.prs = prs if prs is not None else []
        self.default_hash = default_hash
        self.slug = slug
        self.missing_repo = missing_repo
        self.repo_status = repo_status

    def __call__(self, url: str, headers: dict[str, str], /) -> tuple[int, str]:
        if "/repositories/" in url and "/src/" not in url and "/pullrequests" not in url:
            if self.missing_repo:
                return 404, '{"type":"error"}'
            if self.repo_status >= 400:
                return self.repo_status, '{"type":"error"}'
        if "/pullrequests" in url:
            return 200, json.dumps({"values": self.prs, "next": None})
        if "/src/" in url:
            if url.rstrip("/").endswith("package.json"):
                return (200, self.package) if self.package is not None else (404, "")
            if "bitbucket-pipelines.yml" in url:
                return (200, self.pipeline) if self.pipeline is not None else (404, "")
            if url.rstrip("/").endswith("renovate.json"):
                return (200, self.renovate) if self.renovate is not None else (404, "")
            return 404, ""
        if "/refs/branches/" in url:
            if url.endswith("/master"):
                if not self.default_hash:
                    return 404, ""
                return 200, json.dumps({"name": "master", "target": {"hash": "abc123"}})
            return 200, json.dumps({"name": MODERNIZE_BRANCH})
        if "/repositories/" in url:
            return 200, json.dumps({"mainbranch": {"name": "master"}, "slug": self.slug})
        return 200, "{}"


class NpmRunner(FakeRunner):
    def __init__(
        self,
        files: dict[str, str] | None = None,
        *,
        fail: str = "",
        status: str = " M file\n",
        which_npm: bool = True,
        audit_payloads: list[str] | None = None,
        test_codes: list[int] | None = None,
        install_code: int = 0,
        install_codes: list[int] | None = None,
        lint_code: int = 0,
    ) -> None:
        super().__init__(files, fail=fail, status=status)
        self.which_npm = which_npm
        self.audit_payloads = audit_payloads or [
            json.dumps(
                {"metadata": {"vulnerabilities": {"info": 0, "low": 0, "moderate": 0, "high": 0, "critical": 0}}}
            )
        ]
        self.test_codes = test_codes or [0]
        self.install_codes = install_codes if install_codes is not None else [install_code]
        self.lint_code = lint_code
        self.audit_i = 0
        self.test_i = 0
        self.install_i = 0
        self.npm_cmds: list[list[str]] = []

    def __call__(self, *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raw = args[0] if args else kwargs.get("args")
        cmd = [str(item) for item in raw] if isinstance(raw, list) else []
        if cmd and cmd[0] == "npm":
            self.npm_cmds.append(cmd)
            cwd = Path(str(kwargs.get("cwd") or "."))
            if "audit" in cmd:
                payload = self.audit_payloads[min(self.audit_i, len(self.audit_payloads) - 1)]
                self.audit_i += 1
                return _done(1 if "critical" in payload or 'high":1' in payload else 0, stdout=payload)
            if "test" in cmd:
                code = self.test_codes[min(self.test_i, len(self.test_codes) - 1)]
                self.test_i += 1
                return _done(code, stderr="fail" if code else "ok")
            if "install" in cmd:
                code = self.install_codes[min(self.install_i, len(self.install_codes) - 1)]
                self.install_i += 1
                if code == 0:
                    (cwd / "package-lock.json").write_text("{}\n", encoding="utf-8")
                return _done(code, stderr="install")
            if "lint" in cmd:
                return _done(self.lint_code, stderr="lint")
            return _done()
        return super().__call__(*args, **kwargs)


def test_node_floor_and_classify() -> None:
    assert node_meets_floor(">=22.13.0")
    assert node_meets_floor(">=24")
    assert not node_meets_floor(">=22.12")
    assert not node_meets_floor(">=22")
    assert not node_meets_floor("")
    assert classify_manifest(package_json=None, pipeline=None).kind == "non-js"
    assert classify_manifest(package_json="{nope", pipeline=None).kind == "non-js"
    assert classify_manifest(package_json="[]", pipeline=None).kind == "non-js"
    service = classify_manifest(package_json=PACKAGE, pipeline="script: aws ecs deploy\n")
    assert service.kind == "js-service"
    assert service.include is False
    modern = classify_manifest(
        package_json=json.dumps(
            {
                "name": "lib",
                "engines": {"node": ">=22.13.0"},
                "scripts": {"test": "jest"},
            }
        ),
        pipeline="npm test\ngitleaks\ntrufflehog\n",
        renovate="{}",
    )
    assert modern.kind == "already-modern"
    lib = classify_manifest(package_json=PACKAGE, pipeline="image: node\n")
    assert lib == Classification("npm-library", True, "published or standalone JS/TS library")
    assert proposal_for(lib).include is True
    assert status_for("plan", lib) == "planned"
    assert status_for("classify", lib) == "included"
    assert status_for("preview", lib) == "previewed"
    assert status_for("apply", lib) == "applied"
    assert status_for("plan", service) == "planned"
    assert status_for("apply", service) == "skipped"


def test_planned_files_and_allowlist() -> None:
    files = planned_files(package_json=PACKAGE, pipeline="image: node\n", renovate=None)
    assert "bitbucket-pipelines.yml" in files
    assert "renovate.json" in files
    assert "tests/package.test.js" in files
    assert NODE_ENGINE in files["package.json"]
    yaml = library_pipeline_yaml()
    assert "npm test" in yaml
    assert "trivy: /root/.cache/trivy" in yaml
    assert "oidc: true" in yaml
    assert "source scripts/ci/assume-npm-ci-role.sh" in yaml
    assert "source scripts/ci/export-npm-token-from-secrets.sh" in yaml
    assert "npm run lint" in yaml
    assert "if npm run | grep" not in yaml
    with_scripts = planned_files(
        package_json=PACKAGE,
        pipeline="image: node\n",
        renovate=None,
        scripts={"scripts/npm-auth.sh": "#!/bin/bash\n"},
    )
    assert with_scripts["scripts/npm-auth.sh"].startswith("#!")
    ts = planned_files(package_json=TS_PACKAGE, pipeline=None, renovate="{}")
    assert "tests/package.test.ts" in ts
    assert "preset" in jest_config(typescript=True)
    assert "testMatch" in jest_config(typescript=False)
    assert "toBeTruthy" in smoke_test()
    complete = planned_files(
        package_json=PACKAGE,
        pipeline="npm test\ngitleaks\ntrufflehog\n",
        renovate=None,
        scripts={"scripts/npm-auth.sh": "#!/bin/bash\n"},
    )
    assert "bitbucket-pipelines.yml" not in complete
    assert "scripts/npm-auth.sh" not in complete
    assert path_is_allowed("tests/foo.test.ts")
    assert path_is_allowed("package.json")
    assert not path_is_allowed("../secret")
    assert not path_is_allowed("/abs")
    assert not path_is_allowed("src/index.ts")
    assert diff_paths_allowed(("package.json", "src/index.ts")) == ("src/index.ts",)


PINNED_SEMGREP = (
    "image: node:14\n"
    "\n"
    "pipelines:\n"
    "  default:\n"
    "    - step:\n"
    "        name: Test node14\n"
    "        image: node:14\n"
    "        script:\n"
    "          - npm test\n"
    "    - step:\n"
    "        name: Semgrep\n"
    "        image: semgrep/semgrep:1.186.0"
    "@sha256:6e1b04340e60e910fbb4ddbf3c857ab0918f064417ad5ac530014ccb3cf8c8f1\n"
    "        script:\n"
    "          - semgrep scan --metrics=off --error --config p/javascript "
    "index.js register.js bin src\n"
)


def test_pipeline_keeps_existing_steps_and_skips_present_scanners() -> None:
    merged = merge_library_pipeline(PINNED_SEMGREP)
    assert merged is not None
    assert "Test node14" in merged
    assert "@sha256:6e1b04340e60e910fbb4ddbf3c857ab0918f064417ad5ac530014ccb3cf8c8f1" in merged
    assert "index.js register.js bin src" in merged
    assert merged.count("semgrep scan") == 1
    assert "image: semgrep/semgrep:1.186.0\n" not in merged
    assert "gitleaks" in merged
    assert "trufflehog" in merged
    files = planned_files(
        package_json=PACKAGE,
        pipeline=PINNED_SEMGREP,
        renovate=None,
        scripts={"scripts/npm-auth.sh": "#!/bin/bash\n"},
    )
    assert files["bitbucket-pipelines.yml"] == merged
    assert "scripts/npm-auth.sh" not in files
    assert merge_library_pipeline(None) == library_pipeline_yaml()
    assert merge_library_pipeline("   \n") == library_pipeline_yaml()
    assert merge_library_pipeline("image: node\n") == library_pipeline_yaml()
    scanners_only = "pipelines:\n  default:\n    - step: {script: [semgrep, git-leaks, trufflehog]}\n"
    assert merge_library_pipeline(scanners_only) is None
    assert _missing_scanners(scanners_only) == ()
    assert merge_library_pipeline("npm test\ngitleaks\ntrufflehog\n") is None
    assert _add_scanner_steps("image: node\n", ("semgrep",)) == library_pipeline_yaml()
    assert _ensure_newline("x") == "x\n"
    assert _ensure_newline("x\n") == "x\n"
    assert "steps:" in _with_scanner_definitions("", "    - step: &semgrep\n")
    with_defs = _with_scanner_definitions("definitions:\n  caches:\n    node: node_modules\n", "    - step: &semgrep\n")
    assert "caches:" in with_defs
    assert "steps:" in with_defs
    with_steps = _with_scanner_definitions("definitions:\n  steps:\n    - step: &lint\n", "    - step: &semgrep\n")
    assert "&lint" in with_steps
    assert "&semgrep" in with_steps
    no_default = _append_default_steps(
        "image: node\npipelines:\n  tags:\n    '*.*.*':\n      - step: *publish\n", ("- step: *gitleaks",)
    )
    assert "default:" in no_default
    assert "*gitleaks" in no_default
    assert "default:" in _append_default_steps("image: node", ("- step: *x",))
    parallel = _append_default_steps(
        "pipelines:\n  default:\n    - &checks\n      parallel:\n        fail-fast: false\n",
        ("- step: *gitleaks",),
    )
    assert "parallel:" in parallel
    assert "*gitleaks" in parallel
    commented = _append_default_steps(
        "pipelines:\n  default:\n\n    # keep\n    - step: *lint\n  pull-requests:\n    '**': []\n",
        ("- step: *gitleaks",),
    )
    assert "# keep" in commented
    assert "*gitleaks" in commented
    assert commented.index("*gitleaks") < commented.index("pull-requests:")
    sibling_comment = _append_default_steps(
        "pipelines:\n  default:\n    - step: *lint\n  # Semver tags\n  tags:\n    '*.*.*':\n      - step: *publish\n",
        ("- step: *gitleaks",),
    )
    assert sibling_comment.index("*gitleaks") < sibling_comment.index("# Semver tags")
    assert sibling_comment.index("*gitleaks") < sibling_comment.index("tags:")
    pinned_no_key = "image: semgrep/semgrep:1.186.0@sha256:abc123def\n"
    preserved = merge_library_pipeline(pinned_no_key)
    assert preserved is not None
    assert "@sha256:abc123def" in preserved
    assert "gitleaks" in preserved
    node14_only = merge_library_pipeline("image: node:14\n")
    assert node14_only is not None
    assert "node:14" in node14_only
    assert _must_preserve_pipeline("semgrep scan --config p/javascript src/\n") is True
    assert _must_preserve_pipeline("image: node\n") is False
    scanners_no_test = "image: x@sha256:abc\nsemgrep\ngit-leaks\ntrufflehog\n"
    assert merge_library_pipeline(scanners_no_test) is None
    assert pipeline_minimum_problems("", "image: node\n") == ()
    assert pipeline_minimum_problems("image: node\n", "") == ("pipeline removed on the PR branch",)
    stripped = pipeline_minimum_problems(PINNED_SEMGREP, library_pipeline_yaml())
    assert any("stripped digest" in item for item in stripped)
    assert any("semgrep" in item for item in stripped)
    assert any("Node 14" in item for item in stripped)
    assert EVAL_MAX_CYCLES == 5


def test_self_eval_repairs_pipeline_and_discards_hollow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/bin/npm")
    dest = tmp_path / "clone"
    dest.mkdir()
    (dest / "src").mkdir()
    (dest / "src" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
    (dest / "bitbucket-pipelines.yml").write_text(PINNED_SEMGREP, encoding="utf-8")
    (dest / "package.json").write_text(PACKAGE, encoding="utf-8")
    good = "const lib = require('../src/index');\ntest('lib', () => { expect(lib).toBe(1); });\n"
    stuck, written, _output = _apply_to_clone(
        dest,
        {
            "package.json": PACKAGE,
            "bitbucket-pipelines.yml": library_pipeline_yaml(),
            "tests/package.test.js": smoke_test(),
        },
        runner=NpmRunner(),
        bedrock=FakeBedrock(text=json.dumps({"files": {"tests/index.test.ts": good}})),
        model_id="m",
        repository="ws/lib",
    )
    pipeline = (dest / "bitbucket-pipelines.yml").read_text(encoding="utf-8")
    assert "@sha256:" in pipeline
    assert "Test node14" in pipeline
    assert "index.js register.js bin src" in pipeline
    assert not (dest / "tests" / "package.test.js").is_file()
    assert (dest / "tests" / "index.test.ts").is_file()
    assert "tests-red" not in stuck
    assert written
    empty = tmp_path / "missing.yml"
    assert _file_text(empty) is None
    assert _pipeline_eval_ok(tmp_path / "no-pipeline", PINNED_SEMGREP) is False
    assert _pipeline_eval_ok(dest, None) is True
    assert _pipeline_eval_ok(dest, "  ") is True
    assert _repair_pipeline(dest, None) is None
    assert _repair_pipeline(dest, PINNED_SEMGREP) is None
    monkeypatch.setattr(
        "lib.aws.apply_prompt.modernize.merge_library_pipeline",
        lambda existing: library_pipeline_yaml(),
    )
    (dest / "bitbucket-pipelines.yml").write_text(library_pipeline_yaml(), encoding="utf-8")
    restored = _repair_pipeline(dest, PINNED_SEMGREP)
    assert restored is not None
    assert "@sha256:" in dest.joinpath("bitbucket-pipelines.yml").read_text(encoding="utf-8")
    ghost = dest / "tests" / "gone.test.js"
    hollow = dest / "tests" / "hollow.test.js"
    hollow.write_text("test('x', () => {});\n", encoding="utf-8")
    kept = _discard_hollow_tests(dest, [ghost, hollow, dest / "tests" / "index.test.ts"])
    assert dest / "tests" / "index.test.ts" in kept
    assert not hollow.is_file()
    monkeypatch.setattr("lib.aws.apply_prompt.modernize._pipeline_eval_ok", lambda *args, **kwargs: False)
    labeled = _apply_to_clone(
        dest,
        {"package.json": PACKAGE, "bitbucket-pipelines.yml": library_pipeline_yaml()},
        runner=NpmRunner(),
        bedrock=None,
        model_id="m",
        repository="ws/lib",
    )
    assert "needs-human" in labeled[0]


def test_apply_keeps_mocha_specs_and_skips_jest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/bin/npm")
    dest = tmp_path / "mocha-clone"
    dest.mkdir()
    (dest / "src").mkdir()
    (dest / "test").mkdir()
    (dest / "src" / "index.ts").write_text("export const n = 1;\n", encoding="utf-8")
    (dest / "test" / "index.spec.ts").write_text(
        "import { n } from '../src/index';\nimport { expect } from 'chai';\n"
        "it('n', () => { expect(n).to.equal(1); });\n",
        encoding="utf-8",
    )
    pkg = json.dumps(
        {
            "name": "lib",
            "main": "index.js",
            "scripts": {"test": "mocha --config .mocharc.json"},
            "devDependencies": {"mocha": "^11", "chai": "^4", "typescript": "^5"},
        }
    )
    (dest / "package.json").write_text(pkg, encoding="utf-8")
    planned = planned_files(package_json=pkg, pipeline=None, renovate=None)
    bedrock = FakeBedrock(
        text=json.dumps(
            {
                "files": {
                    "tests/index.test.ts": (
                        "import { n } from '../src/index';\ntest('n', () => { expect(n).toBe(1); });\n"
                    )
                }
            }
        )
    )
    stuck, _written, _output = _apply_to_clone(
        dest,
        planned,
        runner=NpmRunner(),
        bedrock=bedrock,
        model_id="m",
        repository="ws/lib",
    )
    assert bedrock.calls == []
    assert not (dest / "jest.config.cjs").is_file()
    assert not (dest / "tests" / "index.test.ts").is_file()
    assert (dest / "test" / "index.spec.ts").is_file()
    manifest = json.loads((dest / "package.json").read_text(encoding="utf-8"))
    assert "jest" not in manifest.get("devDependencies", {})
    assert "tests-red" not in stuck
    red = tmp_path / "mocha-red"
    red.mkdir()
    (red / "src").mkdir()
    (red / "test").mkdir()
    (red / "src" / "index.ts").write_text("export const n = 1;\n", encoding="utf-8")
    (red / "test" / "index.spec.ts").write_text(
        "import { n } from '../src/index';\nimport { expect } from 'chai';\n"
        "it('n', () => { expect(n).to.equal(1); });\n",
        encoding="utf-8",
    )
    (red / "package.json").write_text(pkg, encoding="utf-8")
    red_bedrock = FakeBedrock(text=json.dumps({"files": {"tests/index.test.ts": "nope"}}))
    red_stuck, _red_written, _red_output = _apply_to_clone(
        red,
        planned,
        runner=NpmRunner(test_codes=[1]),
        bedrock=red_bedrock,
        model_id="m",
        repository="ws/lib",
    )
    assert red_bedrock.calls == []
    assert "tests-red" in red_stuck
    mocha_js = tmp_path / "mocha-js"
    mocha_js.mkdir()
    (mocha_js / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
    (mocha_js / "test" / "express").mkdir(parents=True)
    (mocha_js / "test" / "express" / "expressServer.js").write_text(
        "const { expect } = require('chai');\n"
        "const lib = require('../../index');\n"
        "it('exports', () => { expect(lib).to.equal(1); });\n",
        encoding="utf-8",
    )
    assert _has_real_tests(mocha_js) is True


def test_sync_lockfile_retries_eresolve(tmp_path: Path) -> None:
    dest = tmp_path / "eresolve"
    dest.mkdir()
    calls: list[list[str]] = []

    def runner(args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        cmd = [str(item) for item in args] if isinstance(args, list) else []
        calls.append(cmd)
        if "--legacy-peer-deps" in cmd:
            (dest / "package-lock.json").write_text("{}\n", encoding="utf-8")
            return _done(0, stderr="ok")
        return _done(1, stderr="npm error code ERESOLVE\n")

    ok, output = _sync_lockfile(dest, cast(CommandRunner, runner))
    assert ok is True
    assert "ok" in output
    assert any("--legacy-peer-deps" in call for call in calls)
    stuck_dest = tmp_path / "eresolve-stuck"
    stuck_dest.mkdir()

    def always_eresolve(args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return _done(1, stderr="npm error code ERESOLVE\n")

    stuck_ok, stuck_output = _sync_lockfile(stuck_dest, cast(CommandRunner, always_eresolve))
    assert stuck_ok is False
    assert "ERESOLVE" in stuck_output


def test_prefers_node_22_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _parse_node_version("") is None
    assert _parse_node_version("v22.13.1") == (22, 13)
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: None)
    assert _host_node_version() is None
    assert _host_node_is_ok() is False
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/bin/node")
    monkeypatch.setattr(
        "lib.aws.apply_prompt.modernize.subprocess.run",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("nope")),
    )
    assert _host_node_version() is None
    monkeypatch.setattr(
        "lib.aws.apply_prompt.modernize.subprocess.run",
        lambda *args, **kwargs: _done(0, stdout="v22.13.1\n"),
    )
    assert _host_node_is_ok() is True
    monkeypatch.delenv("MODERNIZE_NODE_BIN", raising=False)
    assert _preferred_node_bin() is None
    missing = tmp_path / "missing-bin"
    missing.mkdir()
    monkeypatch.setenv("MODERNIZE_NODE_BIN", str(missing))
    assert _preferred_node_bin() is None
    node_file = tmp_path / "node22" / "node"
    node_file.parent.mkdir()
    node_file.write_text("", encoding="utf-8")
    (node_file.parent / "npm").write_text("", encoding="utf-8")
    monkeypatch.setenv("MODERNIZE_NODE_BIN", str(node_file))
    assert _preferred_node_bin() == node_file.parent
    env = _npm_env()
    assert str(node_file.parent) in env["PATH"]
    home = tmp_path / "home"
    nvm = home / ".nvm" / "versions" / "node" / "v22.13.1" / "bin"
    nvm.mkdir(parents=True)
    (nvm / "node").write_text("", encoding="utf-8")
    (nvm / "npm").write_text("", encoding="utf-8")
    old = home / ".nvm" / "versions" / "node" / "v20.20.2" / "bin"
    old.mkdir(parents=True)
    (old / "node").write_text("", encoding="utf-8")
    (old / "npm").write_text("", encoding="utf-8")
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.Path.home", lambda *_args: home)
    brew = tmp_path / "brew"
    brew.mkdir()
    (brew / "node").write_text("", encoding="utf-8")
    (brew / "npm").write_text("", encoding="utf-8")
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.BREW_NODE22_BIN", brew)
    monkeypatch.delenv("MODERNIZE_NODE_BIN", raising=False)
    monkeypatch.setattr("lib.aws.apply_prompt.modernize._host_node_is_ok", lambda: False)
    discovered = _discover_node22_bin()
    assert discovered == brew
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.BREW_NODE22_BIN", tmp_path / "no-brew")
    assert _discover_node22_bin() == nvm
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.Path.home", lambda *_args: empty_home)
    assert _discover_node22_bin() is None
    monkeypatch.setattr("lib.aws.apply_prompt.modernize._preferred_node_bin", lambda: node_file.parent)
    dest = tmp_path / "node-clone"
    dest.mkdir()
    (dest / "src").mkdir()
    (dest / "src" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
    (dest / "package.json").write_text(PACKAGE, encoding="utf-8")
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/bin/npm")
    tracer = ModernizeTrace()
    _apply_to_clone(
        dest,
        {"package.json": PACKAGE},
        runner=NpmRunner(),
        bedrock=None,
        model_id="m",
        repository="ws/lib",
        trace=tracer,
    )
    assert any("using node from" in line for line in tracer.lines)


def test_missing_bitbucket_repo_is_skipped(tmp_path: Path) -> None:
    result = process_modernize(
        workspace="mavenmachines",
        slug="geolocation",
        mode="preview",
        work_root=tmp_path / "missing",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=NpmRunner(),
        fetch=ModernizeFetch(missing_repo=True, slug="geolocation"),
        fetch_post=RecordingPost(),
        bedrock=None,
        model_id="",
        local=True,
    )
    assert result["status"] == "skipped"
    assert result["label"] == "not-found"
    dest = tmp_path / "missing" / "geolocation"
    assert "repository not found" in dest.joinpath("TRACE.txt").read_text(encoding="utf-8")
    with pytest.raises(RuntimeError, match="500"):
        process_modernize(
            workspace="mavenmachines",
            slug="geolocation",
            mode="preview",
            work_root=tmp_path / "boom",
            persist=True,
            branch="",
            account="user@example.com",
            token="tok",
            headers={"Authorization": "Bearer tok"},
            runner=NpmRunner(),
            fetch=ModernizeFetch(repo_status=500, slug="geolocation"),
            fetch_post=RecordingPost(),
            bedrock=None,
            model_id="",
            local=True,
        )


def test_audit_helpers() -> None:
    assert audit_is_clean(
        {"metadata": {"vulnerabilities": {"info": 0, "low": 0, "moderate": 0, "high": 0, "critical": 0}}}
    )
    assert audit_is_clean({"metadata": {"vulnerabilities": {"high": "0"}}})
    assert not audit_is_clean({"metadata": {"vulnerabilities": {"high": 1}}})
    assert audit_is_clean({"vulnerabilities": {}})
    assert not audit_is_clean({})
    assert recommended_bumps({}) == {}
    assert recommended_bumps({"vulnerabilities": "nope"}) == {}
    assert recommended_bumps({"vulnerabilities": {"left-pad": "nope"}}) == {}
    assert recommended_bumps({"vulnerabilities": {"left-pad": {"fixAvailable": True}}}) == {}
    assert recommended_bumps(
        {"vulnerabilities": {"left-pad": {"fixAvailable": {"name": "left-pad", "version": "1.3.0"}}}}
    ) == {"left-pad": "1.3.0"}
    assert recommended_bumps(
        {
            "vulnerabilities": {
                "eslint": {"fixAvailable": {"name": "eslint", "version": "10.16.0"}},
                "@eslint/js": {"fixAvailable": {"name": "@eslint/js", "version": "9.0.0"}},
                "eslint-config-airbnb": {"fixAvailable": {"name": "eslint-config-airbnb", "version": "19.0.4"}},
                "eslint-plugin-import": {"fixAvailable": {"name": "eslint-plugin-import", "version": "2.31.0"}},
                "@typescript-eslint/parser": {
                    "fixAvailable": {"name": "@typescript-eslint/parser", "version": "8.0.0"}
                },
                "left-pad": {"fixAvailable": {"name": "left-pad", "version": "1.3.0"}},
            }
        }
    ) == {"left-pad": "1.3.0"}
    manifest: dict[str, object] = {"dependencies": {"left-pad": "1.0.0"}, "optionalDependencies": {"left-pad": "1.0.0"}}
    assert apply_manifest_bumps(manifest, {"left-pad": "1.3.0"}) is True
    assert apply_manifest_bumps(manifest, {"left-pad": "1.3.0"}) is False
    assert apply_manifest_bumps({"devDependencies": {}}, {"left-pad": "1.3.0"}) is False


def test_skill_bundle_and_bedrock_flag() -> None:
    bundle = load_prompt_bundle(PROMPT_DIR)
    assert bundle.skill_id == SKILL_MODERNIZE_NPM
    assert resolve_apply_prompt_secret_id(skill_id=bundle.skill_id) == WRITE_SECRET_ID
    assert skill_uses_bedrock(SKILL_MODERNIZE_NPM, "classify") is False
    assert skill_uses_bedrock(SKILL_MODERNIZE_NPM, "apply") is True
    assert skill_uses_bedrock("", "preview") is True
    assert skill_uses_bedrock("", "plan") is False


def test_process_modernize_plan_classify_preview(tmp_path: Path) -> None:
    fetch = ModernizeFetch()
    planned = process_one(
        slug="my-lib",
        mode="plan",
        skill_id=SKILL_MODERNIZE_NPM,
        token="tok",
        fetch=fetch,
        fetch_post=RecordingPost(),
        work_root=tmp_path / "plan",
        persist=True,
    )
    assert planned["status"] == "planned"
    assert planned["include"] == "true"
    classified = execute(
        prompt=str(PROMPT_DIR),
        repos="my-lib",
        classify_only=True,
        work_dir=tmp_path / "inv",
        token="tok",
        fetch=fetch,
        fetch_post=RecordingPost(),
        verbose=False,
    )
    assert classified["included"] == 1
    previewed = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="preview",
        work_root=tmp_path / "prev",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=NpmRunner(),
        fetch=fetch,
        fetch_post=RecordingPost(),
        bedrock=None,
        model_id="",
    )
    assert previewed["status"] == "previewed"
    assert (tmp_path / "prev" / "my-lib" / "package.json").is_file()
    assert (tmp_path / "prev" / "my-lib" / "scripts" / "npm-auth.sh").is_file()
    assert (tmp_path / "prev" / "my-lib" / "scripts" / "ci" / "assume-npm-ci-role.sh").is_file()
    skipped = process_one(
        slug="my-lib",
        mode="classify",
        skill_id=SKILL_MODERNIZE_NPM,
        token="tok",
        fetch=ModernizeFetch(package=None),
        fetch_post=RecordingPost(),
        work_root=tmp_path / "skip",
        persist=True,
    )
    assert skipped["label"] == "non-js"
    assert skipped["include"] == "false"


def test_process_modernize_apply_and_skips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/usr/bin/npm" if name == "npm" else None
    )
    existing: list[dict[str, object]] = [
        {
            "id": 9,
            "source": {"branch": {"name": MODERNIZE_BRANCH}},
            "links": {"html": {"href": "https://bitbucket.org/pr/existing"}},
        }
    ]
    skipped = process_one(
        slug="my-lib",
        mode="apply",
        skill_id=SKILL_MODERNIZE_NPM,
        token="tok",
        fetch=ModernizeFetch(prs=existing),
        fetch_post=RecordingPost(),
        runner=NpmRunner({"package.json": PACKAGE}),
        work_root=tmp_path / "open",
        persist=True,
        bedrock=FakeBedrock(text=json.dumps({"files": {}})),
    )
    assert skipped["status"] == "skipped"
    assert skipped["pull_request"].endswith("/pr/existing")

    runner = NpmRunner({"package.json": PACKAGE, "src/index.js": "module.exports = 1;\n"})
    applied = execute(
        prompt=str(PROMPT_DIR),
        repos="my-lib",
        apply=True,
        work_dir=tmp_path / "apply",
        token="tok",
        account="user@example.com",
        fetch=ModernizeFetch(
            prs=[
                {
                    "id": 10,
                    "title": "chore: bump node to 22",
                    "source": {"branch": {"name": "chore/node-22"}},
                },
                {
                    "id": 11,
                    "title": "Update lodash to 4.17.21",
                    "source": {"branch": {"name": "dep/lodash"}},
                },
            ]
        ),
        fetch_post=RecordingPost(),
        runner=runner,
        bedrock=FakeBedrock(text=json.dumps({"files": {"tests/index.test.ts": "   \n"}})),
        verbose=False,
    )
    assert applied["applied"] == 1

    no_commit = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "nocommit",
        persist=True,
        branch=MODERNIZE_BRANCH,
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=NpmRunner({"package.json": PACKAGE}, status=""),
        fetch=ModernizeFetch(default_hash=False),
        fetch_post=RecordingPost(),
        bedrock=None,
        model_id="",
    )
    assert no_commit["status"] == "skipped"


def test_apply_without_npm_and_existing_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: None)
    runner = NpmRunner(
        {
            "package.json": PACKAGE,
            "tests/existing.test.js": "test('ok', () => {});\n",
        }
    )
    applied = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "nonpm",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=runner,
        fetch=ModernizeFetch(),
        fetch_post=RecordingPost(),
        bedrock=FakeBedrock(error=RuntimeError("nope")),
        model_id="amazon.nova-pro-v1:0",
    )
    assert applied["status"] == "failed"
    assert "npm-not-in-runtime" in applied["label"]


def test_apply_fails_when_npm_install_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/bin/npm")
    result = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "install-fail-first",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=NpmRunner({"package.json": PACKAGE}, install_code=1),
        fetch=ModernizeFetch(),
        fetch_post=RecordingPost(),
        bedrock=None,
        model_id="",
    )
    assert result["status"] == "failed"
    assert "npm-install-failed" in result["label"]
    assert "install" in result["reason"]


def test_eval_stops_after_npm_test_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/bin/npm")

    class TimeoutRunner(NpmRunner):
        def __call__(self, *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            raw = args[0] if args else kwargs.get("args")
            cmd = [str(item) for item in raw] if isinstance(raw, list) else []
            if cmd[:2] == ["npm", "test"]:
                self.test_i += 1
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=180, stderr="waiting on emulator")
            return super().__call__(*args, **kwargs)

    runner = TimeoutRunner(
        {
            "package.json": PACKAGE,
            "src/index.ts": "export const n = 1;\n",
            "tests/existing.test.js": "test('ok', () => { expect(1).toBe(1); });\n",
        }
    )
    result = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "timeout-eval",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=runner,
        fetch=ModernizeFetch(),
        fetch_post=RecordingPost(),
        bedrock=FakeBedrock(error=RuntimeError("should not generate after timeout")),
        model_id="amazon.nova-pro-v1:0",
    )
    assert runner.test_i == 1
    assert "tests-red" in result["label"]


def test_audit_and_test_loops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/bin/npm")
    dirty = json.dumps(
        {
            "metadata": {"vulnerabilities": {"high": 1}},
            "vulnerabilities": {"left-pad": {"fixAvailable": {"name": "left-pad", "version": "1.3.0"}}},
        }
    )
    clean = json.dumps(
        {"metadata": {"vulnerabilities": {"info": 0, "low": 0, "moderate": 0, "high": 0, "critical": 0}}}
    )
    pkg = json.dumps({"name": "lib", "dependencies": {"left-pad": "1.0.0"}})
    runner = NpmRunner(
        {"package.json": pkg, "src/index.ts": "export const n = 1;\n"},
        audit_payloads=[dirty, clean],
        test_codes=[1, 0],
    )
    applied = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "loops",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=runner,
        fetch=ModernizeFetch(package=pkg),
        fetch_post=RecordingPost(),
        bedrock=FakeBedrock(text=json.dumps({"files": {"tests/index.test.ts": "test('n', () => {});\n"}})),
        model_id="",
    )
    assert applied["status"] == "applied"

    stuck_runner = NpmRunner(
        {"package.json": PACKAGE},
        audit_payloads=[json.dumps({"metadata": {"vulnerabilities": {"high": 1}}})],
        test_codes=[1],
        install_code=0,
    )
    stuck = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "stuck",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=stuck_runner,
        fetch=ModernizeFetch(),
        fetch_post=RecordingPost(),
        bedrock=None,
        model_id="",
    )
    assert "tests-red" in stuck["label"]
    assert "audit-stuck" in stuck["label"]


def test_audit_max_cycles_and_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/bin/npm")
    dirty = json.dumps(
        {
            "metadata": {"vulnerabilities": {"high": 1}},
            "vulnerabilities": {"left-pad": {"fixAvailable": {"name": "left-pad", "version": "1.3.0"}}},
        }
    )
    pkg = json.dumps({"name": "lib", "dependencies": {"left-pad": "1.0.0"}, "overrides": {"left-pad": "1.0.0"}})
    runner = NpmRunner(
        {"package.json": pkg, "package-lock.json": "{}"},
        audit_payloads=[dirty] * (AUDIT_MAX_CYCLES + 1),
    )
    result = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "max",
        persist=False,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=runner,
        fetch=ModernizeFetch(package=pkg),
        fetch_post=RecordingPost(),
        bedrock=None,
        model_id="",
    )
    assert result["status"] == "applied"
    repo = tmp_path / "src-repo"
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "index.js").write_text("1", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "a.ts").write_text("x" * 20_000, encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "a.test.ts").write_text("test('a', () => {});\n", encoding="utf-8")
    assert _has_real_tests(repo) is False
    (repo / "tests" / "a.test.ts").write_text(
        "const lib = require('../src/a');\ntest('a', () => { expect(lib).toBeTruthy(); });\n",
        encoding="utf-8",
    )
    assert _has_real_tests(repo) is True
    sources = _source_files(repo)
    assert sources and "node_modules" not in sources[0].parts
    assert _clip("short") == "short"
    assert len(_clip("x" * 20_000)) < 20_000
    assert _parse_json("") is None
    assert _parse_json("[1]") is None
    assert _parse_json("not json") is None
    assert _parse_json('noise {"a": 1} trailing') == {"a": 1}
    with pytest.raises(RuntimeError, match="unexpected"):
        _run_npm(repo, cast(CommandRunner, lambda *a, **k: "nope"), ["test"])
    assert _npm_timeout(["test"]) == 180
    assert _npm_timeout(["run", "lint"]) == 120
    assert _npm_timeout(["run", "build"]) == 180
    assert _npm_timeout(["outdated"]) == 180
    assert _npm_timeout(["install", "--ignore-scripts"]) == 300
    assert _npm_timeout(["audit", "--json"]) == 120

    seen: dict[str, object] = {}

    def timeout_runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen["timeout"] = kwargs.get("timeout")
        raise subprocess.TimeoutExpired(
            cmd=["npm", "test"],
            timeout=180,
            output="still running",
            stderr="waiting on emulator",
        )

    timed_out = _run_npm(repo, cast(CommandRunner, timeout_runner), ["test"])
    assert seen["timeout"] == 180
    assert timed_out.returncode == NPM_TIMEOUT_RC
    assert "timed out after 180s" in timed_out.stderr
    assert "waiting on emulator" in timed_out.stderr

    def bytes_timeout(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["npm", "test"], timeout=180, output=b"out", stderr=b"err")

    timed_bytes = _run_npm(repo, cast(CommandRunner, bytes_timeout), ["test"])
    assert timed_bytes.returncode == NPM_TIMEOUT_RC
    assert "out" in timed_bytes.stdout
    assert "err" in timed_bytes.stderr

    def empty_timeout(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["npm", "test"], timeout=180)

    timed_empty = _run_npm(repo, cast(CommandRunner, empty_timeout), ["test"])
    assert timed_empty.returncode == NPM_TIMEOUT_RC
    assert "timed out after 180s" in timed_empty.stderr


def test_prepare_manifest_keeps_existing(tmp_path: Path) -> None:
    files = planned_files(
        package_json=json.dumps(
            {
                "name": "lib",
                "engines": {"node": ">=24.0.0"},
                "scripts": {"test": "jest", "build": "tsc", "prepublishOnly": "npm run build"},
                "files": ["dist"],
                "publishConfig": {"access": "restricted"},
                "devDependencies": {"jest": "^29.7.0", "typescript": "^5"},
            }
        ),
        pipeline=None,
        renovate=None,
    )
    manifest = json.loads(files["package.json"])
    assert manifest["engines"]["node"] == ">=24.0.0"
    assert manifest["scripts"]["prepublishOnly"] == "npm run build"
    assert "ts-jest" in manifest["devDependencies"]
    added = planned_files(
        package_json=json.dumps(
            {
                "name": "lib",
                "main": "src/index.ts",
                "scripts": {"build": "tsc"},
                "dependencies": {"typescript": "^5"},
            }
        ),
        pipeline=None,
        renovate=None,
    )
    added_manifest = json.loads(added["package.json"])
    assert added_manifest["scripts"]["prepublishOnly"] == "npm run build"
    assert added_manifest["publishConfig"]["access"] == "restricted"
    assert "files" not in added_manifest
    listed = planned_files(
        package_json=json.dumps({"name": "lib", "engines": ["node"], "scripts": ["test"]}),
        pipeline=None,
        renovate=None,
    )
    listed_manifest = json.loads(listed["package.json"])
    assert listed_manifest["engines"]["node"] == NODE_ENGINE
    assert listed_manifest["scripts"]["test"] == "jest --runInBand"
    mocha_pkg = json.dumps(
        {
            "name": "lib",
            "main": "index.js",
            "scripts": {"test": "NODE_ENV=test nyc mocha --config config/.mocharc.json"},
            "devDependencies": {"mocha": "^11", "chai": "^4", "typescript": "^5"},
        }
    )
    mocha_files = planned_files(package_json=mocha_pkg, pipeline=None, renovate=None)
    mocha_manifest = json.loads(mocha_files["package.json"])
    assert mocha_manifest["scripts"]["test"].startswith("NODE_ENV=test nyc mocha")
    assert "jest" not in mocha_manifest.get("devDependencies", {})
    assert "jest.config.cjs" not in mocha_files
    assert "files" not in mocha_manifest
    with pytest.raises(RuntimeError, match="not an object"):
        planned_files(package_json="[]", pipeline=None, renovate=None)
    assert resolve_modernize_branch("") == MODERNIZE_BRANCH
    assert resolve_modernize_branch("chore/apply-prompt") == MODERNIZE_BRANCH
    assert resolve_modernize_branch("custom/branch") == "custom/branch"
    assert _label_with_stuck("npm-library", ()) == "npm-library"
    assert _reason_with_stuck("ok", ()) == "ok"
    assert _parse_json("{not json}") is None
    crowded = tmp_path / "many"
    crowded.mkdir()
    for index in range(9):
        (crowded / f"f{index}.ts").write_text("export {};\n", encoding="utf-8")
    assert len(_source_files(crowded)) == 8
    nested = tmp_path / "mods"
    (nested / "node_modules").mkdir(parents=True)
    (nested / "node_modules" / "x.test.js").write_text("test('x', () => {});\n", encoding="utf-8")
    assert _has_real_tests(nested) is False
    hollow_dir = tmp_path / "hollow"
    (hollow_dir / "tests" / "nested").mkdir(parents=True)
    (hollow_dir / "__tests__").mkdir()
    (hollow_dir / "__tests__" / "dir").mkdir()
    (hollow_dir / "tests" / "empty.test.ts").write_text(
        "test('resolve', () => {\n  // Mock and test resolve function\n});\n",
        encoding="utf-8",
    )
    assert _has_real_tests(hollow_dir) is False
    mocha = tmp_path / "mocha-specs"
    (mocha / "src").mkdir(parents=True)
    (mocha / "test").mkdir()
    (mocha / "src" / "index.ts").write_text("export const n = 1;\n", encoding="utf-8")
    (mocha / "test" / "index.spec.ts").write_text(
        "import { n } from '../src/index';\nimport { expect } from 'chai';\n"
        "it('n', () => { expect(n).to.equal(1); });\n",
        encoding="utf-8",
    )
    assert _has_real_tests(mocha) is True
    tools = tmp_path / "tool-configs"
    (tools / "src").mkdir(parents=True)
    (tools / "src" / "index.ts").write_text("export {};\n", encoding="utf-8")
    (tools / "eslint.config.mjs").write_text("export default [];\n", encoding="utf-8")
    (tools / ".dependency-cruiser.js").write_text("module.exports = {};\n", encoding="utf-8")
    (tools / "jest.config.cjs").write_text("module.exports = {};\n", encoding="utf-8")
    tool_names = {path.name for path in _source_files(tools)}
    assert tool_names == {"index.ts"}
    assert _test_file_is_functional("test('n', () => {});\n") is False
    assert _test_file_is_functional("it.todo('later');\n") is False
    assert _test_file_is_functional("expect(require('../package.json').name).toBeTruthy();\n") is False
    assert (
        _test_file_is_functional(
            "const {resolve} = require('../src');\ntest('r', () => { expect(resolve()).toBe(1); });\n"
        )
        is True
    )
    assert (
        _test_file_is_functional(
            "import {resolve} from '../src/index';\ntest('r', () => { expect(resolve()).toBe(1); });\n"
        )
        is True
    )
    lock_repo = tmp_path / "locks"
    lock_repo.mkdir()
    (lock_repo / "package.json").write_text(
        json.dumps({"name": "lib", "dependencies": {"left-pad": "1.0.0"}}),
        encoding="utf-8",
    )
    (lock_repo / "yarn.lock").write_text("\n", encoding="utf-8")
    dirty = json.dumps(
        {
            "metadata": {"vulnerabilities": {"high": 1}},
            "vulnerabilities": {"left-pad": {"fixAvailable": {"name": "left-pad", "version": "1.3.0"}}},
        }
    )
    clean = json.dumps(
        {"metadata": {"vulnerabilities": {"info": 0, "low": 0, "moderate": 0, "high": 0, "critical": 0}}}
    )
    runner = NpmRunner(audit_payloads=[dirty, clean])
    assert _audit_loop(lock_repo, runner) is False
    assert (lock_repo / "yarn.lock").exists()
    assert (lock_repo / "package-lock.json").exists()


def test_generate_tests_bedrock_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/bin/npm")
    result = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "bedrock-err",
        persist=True,
        branch="custom/modernize",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=NpmRunner({"package.json": PACKAGE, "src/index.js": "module.exports = 1;\n"}),
        fetch=ModernizeFetch(),
        fetch_post=RecordingPost(),
        bedrock=FakeBedrock(error=RuntimeError("nope")),
        model_id="",
    )
    assert result["status"] == "applied"
    dest = tmp_path / "gen"
    dest.mkdir()
    (dest / "src").mkdir()
    (dest / "src" / "index.js").write_text("module.exports = { resolve: () => 1 };\n", encoding="utf-8")
    hollow = json.dumps(
        {"files": {"tests/index.test.ts": "test('resolve', () => {\n  // Mock and test resolve function\n});\n"}}
    )
    assert _generate_tests(dest, bedrock=FakeBedrock(text=hollow), model_id="m", repository="ws/lib") == {}
    good = "const {resolve} = require('../src/index');\ntest('resolve', () => { expect(resolve()).toBe(1); });\n"
    ts_bedrock = FakeBedrock(text=json.dumps({"files": {"tests/index.test.ts": good}}))
    generated = _generate_tests(
        dest,
        bedrock=ts_bedrock,
        model_id="m",
        repository="ws/lib",
    )
    assert generated["tests/index.test.ts"] == good
    test_config = ts_bedrock.calls[0]["inferenceConfig"]
    assert isinstance(test_config, dict)
    assert test_config["maxTokens"] == TEST_MAX_TOKENS
    assert _test_max_tokens("amazon.nova-pro-v1:0") == TEST_MAX_TOKENS
    assert _test_max_tokens("us.amazon.ergo-1.0") == ERGO_TEST_MAX_TOKENS
    ergo_bedrock = FakeBedrock(text=json.dumps({"files": {"tests/index.test.ts": good}}))
    _generate_tests(dest, bedrock=ergo_bedrock, model_id="us.amazon.ergo-1.0", repository="ws/lib")
    ergo_config = ergo_bedrock.calls[0]["inferenceConfig"]
    assert isinstance(ergo_config, dict)
    assert ergo_config["maxTokens"] == ERGO_TEST_MAX_TOKENS
    js_body = "const {resolve} = require('../src/index');\ntest('resolve', () => { expect(resolve()).toBe(1); });\n"
    js_generated = _generate_tests(
        dest,
        bedrock=FakeBedrock(text=json.dumps({"files": {"tests/index.test.js": js_body, "src/hack.js": "nope"}})),
        model_id="m",
        repository="ws/lib",
    )
    assert js_generated == {"tests/index.test.js": js_body}
    mixed = "thinking {not json}\n" + json.dumps({"files": {"tests/index.test.ts": good}}) + "\n"
    mixed_generated = _generate_tests(
        dest,
        bedrock=FakeBedrock(text=mixed),
        model_id="m",
        repository="ws/lib",
    )
    assert mixed_generated["tests/index.test.ts"] == good
    failure_bedrock = FakeBedrock(text=json.dumps({"files": {"tests/index.test.ts": good}}))
    _generate_tests(
        dest,
        bedrock=failure_bedrock,
        model_id="m",
        repository="ws/lib",
        last_failure="error TS2304: Cannot find name 'expect'.",
    )
    failure_messages = failure_bedrock.calls[0]["messages"]
    assert isinstance(failure_messages, list)
    first = failure_messages[0]
    assert isinstance(first, dict)
    content = first.get("content")
    assert isinstance(content, list)
    block = content[0]
    assert isinstance(block, dict)
    failure_text = str(block.get("text") or "")
    assert "npm-test.stderr" in failure_text
    assert "Cannot find name 'expect'" in failure_text
    hollow_apply = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "hollow-apply",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=NpmRunner({"package.json": PACKAGE, "src/index.js": "module.exports = 1;\n"}),
        fetch=ModernizeFetch(),
        fetch_post=RecordingPost(),
        bedrock=FakeBedrock(text=hollow),
        model_id="",
    )
    assert hollow_apply["status"] == "applied"
    assert "tests-red" in hollow_apply["label"]
    recovered = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "recovered",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=NpmRunner({"package.json": PACKAGE, "src/index.js": "module.exports = 1;\n"}),
        fetch=ModernizeFetch(),
        fetch_post=RecordingPost(),
        bedrock=FakeBedrock(texts=[hollow, json.dumps({"files": {"tests/index.test.ts": good}})]),
        model_id="",
    )
    assert recovered["status"] == "applied"
    assert "tests-red" not in recovered["label"]
    already = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "already-tests",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=NpmRunner(
            {
                "package.json": PACKAGE,
                "src/index.js": "module.exports = 1;\n",
                "jest.config.cjs": "module.exports = {};\n",
                "tests/existing.test.js": (
                    "const lib = require('../src/index');\ntest('lib', () => { expect(lib).toBe(1); });\n"
                ),
            }
        ),
        fetch=ModernizeFetch(),
        fetch_post=RecordingPost(),
        bedrock=FakeBedrock(text=json.dumps({"files": {}})),
        model_id="",
    )
    assert already["status"] == "applied"
    assert "tests-red" not in already["label"]


def test_audit_loop_exhausts_cycles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.AUDIT_MAX_CYCLES", 1)
    repo = tmp_path / "exhaust"
    repo.mkdir()
    (repo / "package.json").write_text(
        json.dumps({"name": "lib", "dependencies": {"left-pad": "1.0.0"}}),
        encoding="utf-8",
    )
    dirty = json.dumps(
        {
            "metadata": {"vulnerabilities": {"high": 1}},
            "vulnerabilities": {"left-pad": {"fixAvailable": {"name": "left-pad", "version": "1.3.0"}}},
        }
    )
    runner = NpmRunner(audit_payloads=[dirty, "not-json"])
    assert _audit_loop(repo, runner) is True


def test_audit_install_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/bin/npm")
    dirty = json.dumps(
        {
            "metadata": {"vulnerabilities": {"high": 1}},
            "vulnerabilities": {"left-pad": {"fixAvailable": {"version": "1.3.0"}}},
        }
    )
    pkg = json.dumps({"name": "lib", "dependencies": {"left-pad": "1.0.0"}})
    result = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "install-fail",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=NpmRunner({"package.json": pkg}, audit_payloads=[dirty], install_codes=[0, 1]),
        fetch=ModernizeFetch(package=pkg),
        fetch_post=RecordingPost(),
        bedrock=FakeBedrock(text=json.dumps({"files": {"tests/missing.test.ts": "nope"}})),
        model_id="",
    )
    assert "audit-stuck" in result["label"]


def test_load_reference_scripts(tmp_path: Path) -> None:
    files = load_reference_scripts()
    assert set(files) == set(REFERENCE_SCRIPT_PATHS)
    assert files["scripts/npm-auth.sh"].startswith("#!")
    assert "assume-role-with-web-identity" in files["scripts/ci/assume-npm-ci-role.sh"]
    with pytest.raises(RuntimeError, match="missing scripts/"):
        load_reference_scripts(root=tmp_path)


def test_has_lint_script_and_lint_red(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/bin/npm")
    dest = tmp_path / "lint-check"
    dest.mkdir()
    assert _has_lint_script(dest) is False
    assert _has_build_script(dest) is False
    (dest / "package.json").write_text("{nope", encoding="utf-8")
    assert _has_lint_script(dest) is False
    assert _has_build_script(dest) is False
    (dest / "package.json").write_text("[]\n", encoding="utf-8")
    assert _has_lint_script(dest) is False
    assert _has_build_script(dest) is False
    pkg = json.dumps({"name": "lib", "scripts": {"lint": "eslint ."}})
    (dest / "package.json").write_text(pkg, encoding="utf-8")
    assert _has_lint_script(dest) is True
    good = "const {resolve} = require('../src/index');\ntest('resolve', () => { expect(resolve()).toBe(1); });\n"
    result = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "lint-red",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=NpmRunner(
            {"package.json": pkg, "src/index.js": "module.exports = 1;\n"},
            lint_code=1,
        ),
        fetch=ModernizeFetch(package=pkg),
        fetch_post=RecordingPost(),
        bedrock=FakeBedrock(text=json.dumps({"files": {"tests/index.test.js": good}})),
        model_id="",
    )
    assert result["status"] == "applied"
    assert "lint-red" in result["label"]


def test_runs_build_before_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/bin/npm")
    pkg = json.dumps(
        {
            "name": "lib",
            "scripts": {"build": "tsc", "test": "jest"},
        }
    )
    good = "const {resolve} = require('../src/index');\ntest('resolve', () => { expect(resolve()).toBe(1); });\n"
    runner = NpmRunner(
        {
            "package.json": pkg,
            "src/index.js": "module.exports = 1;\n",
            "tests/index.test.js": good,
        }
    )
    process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="apply",
        work_root=tmp_path / "build-first",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=runner,
        fetch=ModernizeFetch(package=pkg),
        fetch_post=RecordingPost(),
        bedrock=FakeBedrock(error=RuntimeError("should not generate")),
        model_id="amazon.nova-pro-v1:0",
    )
    assert ["npm", "run", "build"] in runner.npm_cmds
    assert runner.npm_cmds.index(["npm", "run", "build"]) < runner.npm_cmds.index(["npm", "test"])


def test_process_modernize_local_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lib.aws.apply_prompt.modernize.shutil.which", lambda name: "/bin/npm")
    post = RecordingPost()
    existing: list[dict[str, object]] = [
        {
            "id": 9,
            "source": {"branch": {"name": MODERNIZE_BRANCH}},
            "links": {"html": {"href": "https://bitbucket.org/pr/existing"}},
        }
    ]
    good = "const {resolve} = require('../src/index');\ntest('resolve', () => { expect(resolve()).toBe(1); });\n"
    result = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="preview",
        work_root=tmp_path / "local-prev",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=NpmRunner({"package.json": PACKAGE, "src/index.js": "module.exports = 1;\n"}),
        fetch=ModernizeFetch(prs=existing),
        fetch_post=post,
        bedrock=FakeBedrock(text=json.dumps({"files": {"tests/index.test.js": good}})),
        model_id="",
        local=True,
    )
    assert result["status"] == "previewed"
    assert post.calls == []
    dest = tmp_path / "local-prev" / "my-lib"
    assert (dest / "TRACE.txt").is_file()
    trace = (dest / "TRACE.txt").read_text(encoding="utf-8")
    assert "local=True" in trace
    assert "generate_tests" in trace
    assert (dest / "tests" / "index.test.js").is_file()
    stuck_preview = process_modernize(
        workspace="mavenmachines",
        slug="my-lib",
        mode="preview",
        work_root=tmp_path / "local-stuck",
        persist=True,
        branch="",
        account="user@example.com",
        token="tok",
        headers={"Authorization": "Bearer tok"},
        runner=NpmRunner({"package.json": PACKAGE, "src/index.js": "module.exports = 1;\n"}),
        fetch=ModernizeFetch(),
        fetch_post=RecordingPost(),
        bedrock=None,
        model_id="",
        local=True,
    )
    assert stuck_preview["status"] == "previewed"
    assert "stuck" in stuck_preview["detail"]
    assert _generate_tests(dest, bedrock=FakeBedrock(text="not json {"), model_id="m", repository="ws/lib") == {}
    empty = tmp_path / "no-src"
    empty.mkdir()
    assert _generate_tests(empty, bedrock=FakeBedrock(), model_id="m", repository="ws/lib") == {}
    assert _generate_tests(dest, bedrock=None, model_id="m", repository="ws/lib") == {}

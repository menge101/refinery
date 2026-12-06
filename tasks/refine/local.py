from __future__ import annotations

import json

import invoke

from lib.refine.models import DEFAULT_MODEL_ID
from lib.refine.runner import refine_local
from lib.refine.text import DEFAULT_MAX_FILE_BYTES


@invoke.task(name="local")
def local(
    _c: invoke.Context,
    skill: str,
    workspace: str,
    work_dir: str = "",
    model_id: str = DEFAULT_MODEL_ID,
    input: str = "",
    max_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> bool:
    """
    Run a skill worker against a local workspace and write TRACE.txt.

    The skill directory must contain prompt.md and SKILL.md. SKILL.md (or
    prompt.md) sets `worker: module:callable`; the worker receives a
    TaskRequest and returns a TaskResult. No Bitbucket, SNS, or AgentCore
    calls are made.

    --input is an optional JSON value passed to the worker as TaskRequest.input.

    Examples:
        invoke refine.local --skill .ai/prompts/my_task --workspace /path/to/target
        invoke refine.local --skill .ai/prompts/my_task --workspace /path/to/target \
            --work-dir /tmp/refine-my-task --input '{"url": "https://example.test"}'
    """
    try:
        parsed_input = json.loads(input) if input.strip() else None
        result = refine_local(
            skill=skill,
            workspace=workspace,
            work_dir=work_dir,
            model_id=model_id,
            input=parsed_input,
            max_bytes=max_bytes,
        )
    except Exception as exc:
        print(f"Refine local failed: {exc}")
        return False
    print(json.dumps(result, indent=2, sort_keys=True))
    return str(result.get("status") or "") not in {"failed", "error"}

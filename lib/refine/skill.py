from __future__ import annotations

import importlib
from pathlib import Path
from typing import cast

from .models import Skill, Worker
from .text import DEFAULT_MAX_FILE_BYTES, load_text_file, parse_frontmatter


def load_skill(path: Path, *, max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> Skill:
    source = Path(path)
    if not source.is_dir():
        raise RuntimeError(f"skill must be a directory: {source}")
    prompt_file = source / "prompt.md"
    skill_file = source / "SKILL.md"
    prompt_text = load_text_file(prompt_file, label="prompt", max_bytes=max_bytes)
    skill_text = load_text_file(skill_file, label="skill", max_bytes=max_bytes)
    prompt_fields, prompt_body = parse_frontmatter(prompt_text)
    skill_fields, _skill_body = parse_frontmatter(skill_text)
    skill_id = skill_fields.get("skill") or prompt_fields.get("skill") or source.name
    worker = skill_fields.get("worker") or prompt_fields.get("worker") or ""
    if not worker:
        raise RuntimeError(f"skill {source} must set worker in SKILL.md")
    return Skill(
        source=source,
        prompt_file=prompt_file,
        skill_file=skill_file,
        skill_id=skill_id,
        instruction=prompt_body if prompt_fields else prompt_text,
        worker=worker,
    )


def load_worker(spec: str) -> Worker:
    module_name, separator, attribute = spec.partition(":")
    if not separator or not module_name.strip() or not attribute.strip():
        raise RuntimeError(f"worker must be 'module:callable': {spec}")
    try:
        module = importlib.import_module(module_name.strip())
    except Exception as exc:
        raise RuntimeError(f"worker module could not be imported: {module_name.strip()}") from exc
    worker = getattr(module, attribute.strip(), None)
    if not callable(worker):
        raise RuntimeError(f"worker is not callable: {spec}")
    return cast(Worker, worker)


__all__ = ["load_skill", "load_worker"]

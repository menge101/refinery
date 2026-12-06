from __future__ import annotations

from pathlib import Path

DEFAULT_MAX_FILE_BYTES = 256_000


def load_text_file(path: Path, *, label: str, max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> str:
    if not path.is_file():
        raise RuntimeError(f"{label} is missing: {path}")
    data = path.read_bytes()
    if len(data) > max_bytes:
        raise RuntimeError(f"{label} is larger than {max_bytes} bytes: {path}")
    if b"\x00" in data:
        raise RuntimeError(f"{label} is binary: {path}")
    return data.decode("utf-8")


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---"):
        return {}, text
    rest = text[3:]
    if rest.startswith("\n"):
        rest = rest[1:]
    marker = "\n---"
    end = rest.find(marker)
    if end < 0:
        return {}, text
    raw = rest[:end]
    body = rest[end + len(marker) :].lstrip("\n")
    fields: dict[str, str] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        fields[key.strip()] = value.strip().strip("'\"")
    return fields, body


__all__ = ["DEFAULT_MAX_FILE_BYTES", "load_text_file", "parse_frontmatter"]

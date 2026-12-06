from __future__ import annotations

from pathlib import Path

from lib.aws.apply_prompt.models import split_csv
from lib.aws.bitbucket.client import HttpFetch, list_repositories


def slugs_from_repos_file(path: Path) -> tuple[str, ...]:
    if not path.is_file():
        raise RuntimeError(f"repos file is missing: {path}")
    slugs: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        slugs.append(line.split()[0])
    return tuple(slugs)


def workspace_slugs(
    workspace: str,
    headers: dict[str, str],
    *,
    fetch: HttpFetch,
) -> tuple[str, ...]:
    slugs: list[str] = []
    for repository in list_repositories(workspace, headers, fetch=fetch):
        slug = str(repository.get("slug") or "").strip()
        if slug:
            slugs.append(slug)
    return tuple(slugs)


def resolve_slugs(
    *,
    repos: str = "",
    repos_file: str | Path = "",
    all_repos: bool = False,
    limit: int = 0,
    workspace: str = "",
    headers: dict[str, str] | None = None,
    fetch: HttpFetch | None = None,
) -> tuple[str, ...]:
    ordered: list[str] = []
    seen: set[str] = set()

    def add(values: tuple[str, ...]) -> None:
        for slug in values:
            if slug not in seen:
                seen.add(slug)
                ordered.append(slug)

    add(split_csv(repos))
    file_path = Path(str(repos_file).strip()) if str(repos_file).strip() else None
    if file_path is not None:
        add(slugs_from_repos_file(file_path))
    if all_repos:
        if headers is None or fetch is None:
            raise RuntimeError("--all-repos requires Bitbucket credentials")
        add(workspace_slugs(workspace, headers, fetch=fetch))
    if not ordered:
        raise RuntimeError("pass --repos, --repos-file, or --all-repos")
    if limit > 0:
        return tuple(ordered[:limit])
    return tuple(ordered)

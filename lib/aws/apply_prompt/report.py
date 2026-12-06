from __future__ import annotations

import csv
from pathlib import Path

from lib.aws.apply_prompt.models import RepoOutcome

CSV_COLUMNS = ("repository", "slug", "include", "label", "reason", "status", "detail")


def write_classify_outputs(directory: Path, outcomes: list[RepoOutcome]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    included = [item["slug"] for item in outcomes if item["include"] == "true"]
    repos_path = directory / "repos.txt"
    lines = ["# included by bitbucket.apply-prompt --classify-only"]
    lines.extend(included)
    repos_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    csv_path = directory / "inventory.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(CSV_COLUMNS))
        writer.writeheader()
        for item in outcomes:
            writer.writerow(
                {
                    "repository": item["repository"],
                    "slug": item["slug"],
                    "include": item["include"],
                    "label": item["label"],
                    "reason": item["reason"],
                    "status": item["status"],
                    "detail": item["detail"],
                }
            )
    md_lines = [
        "# Apply-prompt classification",
        "",
        f"Included: **{len(included)}**. Total: **{len(outcomes)}**.",
        "",
        "| repository | include | label | reason | status |",
        "| --- | --- | --- | --- | --- |",
    ]
    for item in outcomes:
        reason = item["reason"].replace("|", "\\|")
        md_lines.append(f"| {item['repository']} | {item['include']} | {item['label']} | {reason} | {item['status']} |")
    (directory / "inventory.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return repos_path


__all__ = ["CSV_COLUMNS", "write_classify_outputs"]

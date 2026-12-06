from __future__ import annotations

import invoke

from lib.aws.apply_prompt.models import DEFAULT_REGION
from lib.aws.apply_prompt.review_modernize import format_review, review_modernize_pr


@invoke.task(name="review-modernize-pr")
def review_modernize_pr_task(
    _c: invoke.Context,
    url: str,
    token: str = "",
    secret_id: str = "",
    secret_key: str = "",
    region: str = DEFAULT_REGION,
) -> bool:
    """
    Score a Bitbucket PR against the npm-library modernization checklist.

    Laptop-only GET. Does not clone, open PRs, or call AgentCore.

    Examples:
        invoke bitbucket.review-modernize-pr \\
            --url https://bitbucket.org/mavenmachines/config/pull-requests/14
    """
    try:
        result = review_modernize_pr(
            url=url,
            token=token,
            secret_id=secret_id,
            secret_key=secret_key,
            region=region,
        )
    except Exception as exc:
        print(f"Review modernize PR failed: {exc}")
        return False
    print(format_review(result), end="")
    return result.ok

from __future__ import annotations

from pathlib import Path
from typing import cast

import invoke
import pytest

from lib.aws.apply_prompt.execute import process_one
from lib.aws.apply_prompt.local import LOCAL_MAX_SLUGS, local_apply_prompt
from tests.unit.test_apply_prompt import FakePost, FakeSession, _fetch, _prompt
import tasks.bitbucket.apply_prompt_local as local_task_module


def test_local_apply_prompt_plan_and_guards(tmp_path: Path, mocker, capsys) -> None:
    from tasks import ns

    assert "apply-prompt-local" in ns.collections["bitbucket"].tasks
    prompt = _prompt(tmp_path)
    with pytest.raises(RuntimeError, match="refuses --all-repos"):
        local_apply_prompt(
            prompt=str(prompt),
            files="bitbucket-pipelines.yml",
            all_repos=True,
            work_dir=tmp_path / "work",
            token="tok",
        )
    with pytest.raises(RuntimeError, match="--work-dir is required"):
        local_apply_prompt(
            prompt=str(prompt),
            files="bitbucket-pipelines.yml",
            repos="my-service",
            token="tok",
        )
    with pytest.raises(RuntimeError, match="at most"):
        local_apply_prompt(
            prompt=str(prompt),
            files="bitbucket-pipelines.yml",
            repos="alpha,beta",
            work_dir=tmp_path / "work",
            token="tok",
            fetch=_fetch(),
            fetch_post=FakePost(),
            session=FakeSession(),
            verbose=False,
        )
    assert LOCAL_MAX_SLUGS == 1
    result = local_apply_prompt(
        prompt=str(prompt),
        files="bitbucket-pipelines.yml",
        repos="my-service",
        work_dir=tmp_path / "work",
        token="tok",
        fetch=_fetch(),
        fetch_post=FakePost(),
        session=FakeSession(),
        verbose=False,
    )
    assert result["mode"] == "plan"
    assert len(cast(list[object], result["outcomes"])) == 1
    one = process_one(
        slug="my-service",
        mode="plan",
        prompt="Add steps.",
        files="bitbucket-pipelines.yml",
        token="tok",
        local=True,
        session=FakeSession(),
        fetch=_fetch(),
        fetch_post=FakePost(),
        work_root=tmp_path / "one",
        persist=True,
    )
    assert one["status"] == "planned"

    run = mocker.patch(
        "tasks.bitbucket.apply_prompt_local.local_apply_prompt",
        return_value={
            "mode": "preview",
            "prompt": str(prompt),
            "branch": "chore/apply-add-steps",
            "planned": 1,
            "applied": 0,
            "skipped": 0,
            "failed": 0,
            "included": 1,
            "pull_requests": [],
            "outcomes": [{"slug": "alpha", "status": "previewed"}],
        },
    )
    assert (
        local_task_module.apply_prompt_local(
            invoke.Context(),
            prompt=str(prompt),
            files="bitbucket-pipelines.yml",
            repos="alpha",
            preview=True,
            work_dir=str(tmp_path / "work"),
        )
        is True
    )
    run.assert_called_once()
    printed = capsys.readouterr().out
    assert "previewed" in printed
    run.return_value = {**run.return_value, "outcomes": [{"slug": "alpha", "status": "failed"}]}
    assert (
        local_task_module.apply_prompt_local(
            invoke.Context(),
            prompt=str(prompt),
            files="a.yml",
            repos="alpha",
            work_dir=str(tmp_path / "work"),
        )
        is False
    )
    run.side_effect = RuntimeError("nope")
    assert (
        local_task_module.apply_prompt_local(
            invoke.Context(),
            prompt=str(prompt),
            files="a.yml",
            repos="alpha",
            work_dir=str(tmp_path / "work"),
        )
        is False
    )
    assert "failed" in capsys.readouterr().out
    run.side_effect = None
    run.return_value = {"outcomes": []}
    assert (
        local_task_module.apply_prompt_local(
            invoke.Context(),
            prompt=str(prompt),
            files="a.yml",
            repos="alpha",
            work_dir=str(tmp_path / "work"),
        )
        is False
    )

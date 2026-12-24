from __future__ import annotations

from typing import cast

from invoke import Collection, Task

from .local import local as local_task
from .release import release_tasks
from .worker import worker_tasks

refine_tasks = Collection("refine")
refine_tasks.add_task(cast(Task, local_task))
refine_tasks.add_collection(worker_tasks)
refine_tasks.add_collection(release_tasks)

__all__ = ["refine_tasks"]

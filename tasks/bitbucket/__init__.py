from invoke import Collection, Task
from typing import cast

from .apply_prompt import apply_prompt as apply_prompt_task
from .apply_prompt_debug import apply_prompt_debug as apply_prompt_debug_task
from .apply_prompt_local import apply_prompt_local as apply_prompt_local_task
from .review_modernize_pr import review_modernize_pr_task


bitbucket_tasks = Collection("bitbucket")
bitbucket_tasks.add_task(cast(Task, apply_prompt_task))
bitbucket_tasks.add_task(cast(Task, apply_prompt_debug_task))
bitbucket_tasks.add_task(cast(Task, apply_prompt_local_task))
bitbucket_tasks.add_task(cast(Task, review_modernize_pr_task))

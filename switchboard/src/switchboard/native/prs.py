"""The PRs a native task's session opened (091 Task 3 owns this module).

091 Task 4 placeholder: only `URL` and `record`, the two names `service.park`
calls. Task 3's version replaces this file at merge."""

import re
from typing import Any

from switchboard.native import store
from switchboard.prwatch import store as prwatch_store

URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")


# 091 Task 4: placeholder body, Task 3 owns this function
async def record(manager: Any, run_id: str, url: str) -> "store.NativePr | None":
    """Record the PR `url` for the run's task and start its watch; None: not a
    PR URL, or already recorded."""
    m = URL.fullmatch(url)
    if m is None:
        return None
    core = manager.core
    slug, number = m.group(1), int(m.group(2))
    task_id = core.get_run(run_id).task_id
    if store.pr_for(core, slug, number) is not None:
        return None
    with core.tx():
        pr = store.add_pr_tx(
            core, task_id, slug=slug, number=number, url=url,
            role="implementation", draft=False,
        )  # fmt: skip
        prwatch_store.start_watch_tx(
            core.conn, slug=slug, number=number, url=url, task_id=task_id,
            origin="delivery", now=core.clock(),
            settings=manager.config.settings.pr_watch,
        )  # fmt: skip
    return pr

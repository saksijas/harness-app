"""What follows a merged PR (P2 Task 9 fills this in; controller ruling R3).

The poller calls `on_merged` once, after the pass that saw the PR merged has
stopped the watch and committed. Until Task 9 it does nothing.
"""

from datetime import datetime

from switchboard.core.service import Core
from switchboard.prwatch.store import WatchRow


async def on_merged(core: Core, watch: WatchRow, *, now: datetime) -> list[str]:
    return []

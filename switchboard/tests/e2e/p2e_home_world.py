"""P2e Task 5: Home's browser world (web-ui/e2e/p2e.spec.ts). Test server only.

On top of P2e Task 4's ten task states (tests/e2e/p2e_tasks.py: a plan gate
and a stalled build need you; corrections are moving; a merge is done) this
adds what Home's other questions need:

- "Ready: invoice export": a delivery whose PR #43 is watched, checks passed
  (Home's Ready row);
- a usage reading on claude-a, so the capacity strip shows "% left".

Written with raw SQL in the shapes the writers store, as p2e_tasks does.
Nothing kicks the engine.
"""

from datetime import UTC, datetime, timedelta

from switchboard.core import account_state
from switchboard.core.service import Core
from tests.e2e.p2e_tasks import BRIEF, _Seed
from tests.workflow_fixtures import create_history_task  # 031 Task 14

READY_TITLE = "Ready: invoice export"


def seed(core: Core) -> dict[str, str]:
    tid = create_history_task(core, READY_TITLE, "app", body=BRIEF).id
    with core.tx():
        core.conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))
        s = _Seed(core, "p2e_home_ready")
        wf = s.workflow(tid, "delivered", cycles=0)
        url = s.delivered(tid, wf, 43)
        s.watch(tid, url, 43, checks_json='[["unit", "pass"], ["lint", "pass"]]')
    resets = datetime.now(UTC) + timedelta(hours=2)
    account_state.record_usage(
        core, "claude-a", [account_state.UsageWindow("session", 46, resets)]
    )
    return {"ready": tid}

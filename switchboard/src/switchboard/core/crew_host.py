"""Whether Switchboard hosts crew's tick now (088 R3; the controls are T15).

One kv row, `crew_platform.host_state`: `running` (also when unset),
`paused` or `stopped`. The tick job (`jobs/crew_platform_jobs.tick`) runs
crew's `agent --tick --apply` only while it is `running`.
"""

from typing import Literal, cast

from switchboard.core.service import Core

KV = "crew_platform.host_state"
STATES = ("running", "paused", "stopped")
State = Literal["running", "paused", "stopped"]


def state(core: Core) -> State:
    value = core.get_kv(KV) or "running"
    # an unknown value never runs the tick
    return cast(State, value) if value in STATES else "stopped"

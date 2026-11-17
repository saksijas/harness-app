"""Whether Switchboard hosts crew's tick now (088 R3), and the operator's
controls over it (088 T15).

One kv row, `crew_platform.host_state`: `running` (also when unset),
`paused` or `stopped`. The tick job (`jobs/crew_platform_jobs.tick`) runs
crew's `agent --tick --apply` only while it is `running`.

- `pause`: the tick runs nothing more; live loops keep running.
- `stop_now`: every live loop is stopped with code `off`, then the host is
  `stopped`.
- `resume`: the tick runs again. Resume relaunches nothing itself: crew's
  tick decides each loop from crew's own records (contract §3.4). A loop
  stopped here was stopped outside crew, so crew's record of it still reads
  live; the tick keeps it (`keep`, its heartbeat says `no session`) and
  never restarts it. The person brings it back (crew's `stop`/`start`, or a
  `fleet` change).

Each control records a `crew.host` event on `crew_host`/`host` with who
(`by`) and from where (`via`).
"""

from typing import TYPE_CHECKING, Literal, cast

from switchboard.core.service import Core

if TYPE_CHECKING:
    from switchboard.core.runs import RunManager

KV = "crew_platform.host_state"
STATES = ("running", "paused", "stopped")
State = Literal["running", "paused", "stopped"]
SUBJECT = ("crew_host", "host")  # 088 T15
LIVE = ("requested", "starting", "busy", "idle", "waiting")  # 088 T15


def state(core: Core) -> State:
    value = core.get_kv(KV) or "running"
    # an unknown value never runs the tick
    return cast(State, value) if value in STATES else "stopped"


# 088 T15
def _set(core: Core, to: State, action: str, by: str, via: str, **data: object) -> None:
    before = state(core)
    with core.tx():
        core.set_kv_tx(KV, to)
        core._event(
            *SUBJECT, "crew.host", action=action, state=to, previous=before,
            by=by, via=via, **data,
        )  # fmt: skip


def pause(core: Core, by: str = "operator", via: str = "web") -> State:
    """The tick runs nothing more. A stopped host stays stopped."""
    to: State = "stopped" if state(core) == "stopped" else "paused"
    _set(core, to, "pause", by, via)
    return to


async def stop_now(
    core: Core, manager: "RunManager", by: str = "operator", via: str = "web"
) -> list[str]:
    """Stop every live loop with code `off` and mark the host `stopped`;
    returns the names of the loops stopped. The host is marked first, so a
    tick that starts meanwhile runs nothing."""
    from switchboard.core import crew_loops

    live = [r for r in crew_loops.list_rows(core) if r["status"] in LIVE]
    _set(core, "stopped", "stop", by, via, loops=[r["name"] for r in live])
    for row in live:
        crew_loops.request_stop(core, row["id"], "off")
    await crew_loops.pump(manager)  # the daemon's pump takes any it skips
    return [r["name"] for r in live]


def resume(core: Core, by: str = "operator", via: str = "web") -> State:
    """The tick runs again; loops come back only by crew's own rules."""
    _set(core, "running", "resume", by, via)
    return "running"


# end 088 T15

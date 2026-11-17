"""Whether Switchboard hosts crew's tick now (088 R3), and the operator's
controls over it (088 T15).

One kv row, `crew_platform.host_state`: `running` (also when unset),
`paused` or `stopped`. The tick job (`jobs/crew_platform_jobs.tick`) runs
crew's `agent --tick --apply` only while it is `running`.

- `pause`: the tick runs nothing more; live loops keep running.
- `stop_now`: every live loop is stopped with code `off`, then the host is
  `stopped`.
- `resume`: the tick runs again. Resume relaunches nothing itself: crew's
  tick decides each loop from crew's own records (contract §3.4).

# 088 T15 fix 1: Stop now stops each loop the way crew's own tick applies a
# stop (`apply_stop`): the session first (here the loop's run; the tick's
# `claude stop` reaches the same request through the shim), then crew's own
# record writer, run as crew's CLI `stop LOOP --person P --code off` with
# Switchboard's CREW_STATE_DIR (`CrewPlatform.run`). So crew's record reads
# `off` and its roster line is crew's `stopped · ... (off)`. Switchboard never
# writes crew's record files. A person's `off` is held by crew's tick ("never
# restarted without the person", `restart_action`), and crew has no command
# that lifts it: Resume reopens the tick only, and each loop comes back when
# the person starts it again. A failed crew stop does not undo Stop now: the
# host stays `stopped` and the failure is a `crew.host.recorded` event.
# end 088 T15 fix 1

Each control records a `crew.host` event on `crew_host`/`host` with who
(`by`) and from where (`via`).
"""

from typing import TYPE_CHECKING, Any, Literal, cast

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
    core: Core,
    manager: "RunManager",
    by: str = "operator",
    via: str = "web",
    platform: Any = None,  # 088 T15 fix 1: crew.py (tests pass a fake)
) -> list[str]:
    """Stop every live loop with code `off` and mark the host `stopped`;
    returns the names of the loops stopped. The host is marked first, so a
    tick that starts meanwhile runs nothing (and the pump launches nothing)."""
    from switchboard.core import crew_loops

    live = [r for r in crew_loops.list_rows(core) if r["status"] in LIVE]
    _set(core, "stopped", "stop", by, via, loops=[r["name"] for r in live])
    # 088 T15 fix 1: the sessions first, then crew's record (apply_stop's order)
    reqs = {r["name"]: crew_loops.request_stop(core, r["id"], "off") for r in live}
    done = await crew_loops.settle(manager, list(reqs.values()), STOP_WAIT_S)
    person = manager.config.settings.crew_platform.person
    for name, req in reqs.items():
        if done.get(req) != "stopped":
            line, code = f"not recorded: the stop is {done.get(req) or 'pending'}", -1
        elif not person:
            line, code = "not recorded: crew_platform.person is not set", -1
        else:
            code, line = await _crew_stop(platform, manager.config, name, person)
        core.record_event(
            *SUBJECT, "crew.host.recorded", loop=name, exit=code, line=line,
            by=by, via=via,
        )  # fmt: skip
    # end 088 T15 fix 1
    return [r["name"] for r in live]


# 088 T15 fix 1
STOP_WAIT_S = 60.0


def _platform(config: Any) -> Any:
    from switchboard.jobs.crew_platform_jobs import build_platform

    return build_platform(config)


async def _crew_stop(
    platform: Any, config: Any, name: str, person: str
) -> tuple[int, str]:
    """crew's own `stop NAME --person P --code off` (crew.py `main` -> `stop`,
    the writer `apply_stop` calls): (exit, its first output line)."""
    from switchboard.core.crew_platform import CrewPlatformError

    try:
        plat = platform or _platform(config)
        code, out, _err = await plat.run(
            "stop", name, "--person", person, "--code", "off"
        )
    except CrewPlatformError as exc:
        return exc.code, exc.reason
    except Exception as exc:  # a crew that cannot run never undoes Stop now
        return -1, f"error: {exc}"[:300]
    return code, (out.strip().splitlines() or [""])[0][:300]


# end 088 T15 fix 1


def resume(core: Core, by: str = "operator", via: str = "web") -> State:
    """The tick runs again; loops come back only by crew's own rules."""
    _set(core, "running", "resume", by, via)
    return "running"


# end 088 T15

"""The crew view's stored state (088 T17): what crew last said about the
fleet and about this host's loops, and the loop stops Switchboard reports.

Crew runs only in `refresh` (the refresh job, every `refresh_minutes`),
through the bridge: `status-fleet` (crew's `status --fleet` read) and `loops`
(crew's role, ceiling and record per policy loop). Each answer is kept in
kv; the desk's reads and the orchestrator's read tools read kv and the
database only, never crew, git or gh.

A loop stop is a `crew.loop.stopped` event on `crew_loop`/<fleet name>:
- from crew's own record (source `crew`): a record whose `stopped_at` moved
  since the last read. The first read after a start only seeds.
- from the run (source `run`, `crew_loops.pump`): a crew loop's run that
  failed, which crew could not record.
An error or host stop (`attention.crew_stop_interrupts`) is an Interrupt
for the operator and wakes the orchestrator (`crew_loop_stopped`); a park,
a rotation, a limit or an `off` is only the event.
"""

import asyncio
import json
import logging
import weakref
from typing import Any

from switchboard import attention
from switchboard.core.crew_platform import (
    CrewPlatformError,
    FleetDoc,
    LoopsDoc,
)
from switchboard.core.service import Core

log = logging.getLogger(__name__)

FLEET_KV = "crew_platform.fleet"
LOOPS_KV = "crew_platform.loops_info"
SUBJECT = "crew_loop"
STOPPED = "crew.loop.stopped"
WAKE = "crew_loop_stopped"  # RunManager listener kind (the orchestrator's)
_LOCKS: "weakref.WeakKeyDictionary[Core, asyncio.Lock]" = weakref.WeakKeyDictionary()


def policy_loops(config: Any) -> dict[str, str]:
    """crew's policy loops for this host: local key -> skill path (the
    policy `crew-loop policy` writes)."""
    from switchboard.crew_loop_cli import policy

    [(_host, entry)] = policy(config, host="-")["hosts"].items()
    return {k: str(v["skill"]) for k, v in entry["loops"].items()}


def fleet_name(person: str, key: str) -> str:
    return f"{person.lower()}-{key}"


def local_key(person: str, name: str) -> str:
    head = f"{person.lower()}-"
    return name[len(head) :] if name.lower().startswith(head) else name


def refreshing(core: Core) -> bool:
    lock = _LOCKS.get(core)
    return lock is not None and lock.locked()


# --- the stored reads -----------------------------------------------------------


def _load(core: Core, key: str) -> dict[str, Any]:
    raw = core.get_kv(key)
    try:
        got = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def fleet(core: Core) -> tuple[FleetDoc | None, str | None, str | None, str | None]:
    """(doc, as_of, stale_since, stale_reason): the last good read, when it
    was taken, and since when and why the reads after it failed."""
    got = _load(core, FLEET_KV)
    doc = FleetDoc.model_validate(got["doc"]) if got.get("doc") else None
    return doc, got.get("at"), got.get("stale_since"), got.get("reason")


def loops_info(core: Core) -> LoopsDoc | None:
    got = _load(core, LOOPS_KV)
    return LoopsDoc.model_validate(got["doc"]) if got.get("doc") else None


def _save(core: Core, key: str, value: dict[str, Any]) -> None:
    with core.tx():
        core.set_kv_tx(key, json.dumps(value, sort_keys=True))


def _failed(core: Core, key: str, reason: str) -> None:
    got = _load(core, key)
    got.setdefault("stale_since", core.now())
    got["reason"] = reason[:500]
    _save(core, key, got)


# --- refresh --------------------------------------------------------------------


async def refresh(core: Core, config: Any, platform: Any, manager: Any = None) -> None:
    """One read of crew's loops and fleet, stored. A failed read keeps the
    last good one (with `stale_since` and the reason)."""
    cp = config.settings.crew_platform
    lock = _LOCKS.setdefault(core, asyncio.Lock())
    if lock.locked():
        return
    async with lock:
        if cp.person:
            await _refresh_loops(core, config, platform, manager)
        try:
            doc = await platform.fleet()
        except CrewPlatformError as exc:
            _failed(core, FLEET_KV, exc.reason)
        except Exception as exc:
            log.exception("crew status-fleet failed")
            _failed(core, FLEET_KV, f"{type(exc).__name__}: {exc}")
        else:
            _save(
                core, FLEET_KV, {"at": core.now(), "doc": doc.model_dump(by_alias=True)}
            )


async def _refresh_loops(core: Core, config: Any, platform: Any, manager: Any) -> None:
    person = config.settings.crew_platform.person
    before = loops_info(core)
    try:
        doc = await platform.loops(person, policy_loops(config))
    except CrewPlatformError as exc:
        _failed(core, LOOPS_KV, exc.reason)
        return
    except Exception as exc:
        log.exception("crew loops failed")
        _failed(core, LOOPS_KV, f"{type(exc).__name__}: {exc}")
        return
    _save(core, LOOPS_KV, {"at": core.now(), "doc": doc.model_dump()})
    if before is None:
        return  # the first read seeds: old stops are not news
    for key, now in doc.loops.items():
        rec = now.record
        if rec is None or not rec.stopped_at:
            continue
        old = before.loops.get(key)
        was = old.record.stopped_at if old is not None and old.record else None
        if was == rec.stopped_at:
            continue
        await loop_stopped(
            core, manager, now.name, rec.code, source="crew", at=rec.stopped_at
        )


# --- stops ----------------------------------------------------------------------


async def loop_stopped(
    core: Core,
    manager: Any,
    name: str,
    code: str | None,
    *,
    source: str,
    at: str | None = None,
    run_id: str | None = None,
) -> None:
    """Record a loop's stop; an error or host stop is an Interrupt and wakes
    the orchestrator."""
    core.record_event(
        SUBJECT, name, STOPPED, code=code, source=source, stopped_at=at, run_id=run_id
    )
    if not attention.crew_stop_interrupts(code):
        return
    from switchboard.jobs.crew_platform_jobs import _message
    from switchboard.prwatch import notices

    key = f"crew:stopped:{name}:{at or core.now()}"
    text = f"Crew loop {name} stopped: {code}. Open the Crew desk."
    mid = _message(core, text, attention.Event(STOPPED, key, None, core.clock()))
    notices.post(core, mid)
    if manager is not None:
        await manager._notify(WAKE, {"loop": name, "code": code, "source": source})


# --- what the orchestrator and the desk read --------------------------------------


def ticks(
    core: Core, limit: int, keys: dict[str, str] | None = None, loop: str | None = None
) -> list[dict[str, Any]]:
    """The newest `crew.tick` events, newest first. With `keys` ({fleet name:
    crew key}, `loop_keys`) each line carries the loop it names (089); with
    `loop` too, only that loop's lines, from the newest `LOOP_SCAN` lines."""
    from switchboard.jobs.crew_platform_jobs import TICK_SUBJECT

    wanted = _wanted(keys or {})  # 089
    rows = core.conn.execute(
        "SELECT at, data_json FROM events WHERE subject_type = ? AND subject_id = ?"
        " AND kind = 'crew.tick' ORDER BY id DESC LIMIT ?",
        (*TICK_SUBJECT, limit if loop is None else max(limit, LOOP_SCAN)),
    ).fetchall()
    out = []
    for r in rows:
        data = json.loads(r["data_json"])
        line = data.get("line") or ""
        named = named_loop(line, wanted)  # 089
        if loop is not None and named != loop:
            continue
        out.append(
            {"at": r["at"], "tick": data.get("tick"), "step": data.get("step"),
             "line": line, "loop": named}
        )  # fmt: skip
        if len(out) == limit:
            break
    return out


NEXT_SCAN = 500  # tick lines read for the loops' next steps
LOOP_SCAN = 2000  # 089: tick lines read for one loop's ticks


# 089: the loops a tick line can name, and the one it names
def loop_keys(core: Core, config: Any) -> dict[str, str]:
    """{fleet name: crew key} of this host's loops: the policy's, then every
    other loop Switchboard ran, by name (database and config only)."""
    person = config.settings.crew_platform.person or ""
    policy = policy_loops(config) if person else {}
    keys = {fleet_name(person, k): k for k in policy}
    ran = core.conn.execute("SELECT DISTINCT name FROM crew_loops").fetchall()
    for n in sorted(r["name"] for r in ran if r["name"] not in keys):
        keys[n] = local_key(person, n)
    return keys


def _wanted(keys: dict[str, str]) -> dict[str, str]:
    return {**{k.casefold(): n for n, k in keys.items()},
            **{n.casefold(): n for n in keys}}  # fmt: skip


def named_loop(line: str, wanted: dict[str, str]) -> str | None:
    """The fleet name of the loop a tick line names (`<step> <loop>`: the
    line's second word, by its crew key or fleet name), else None."""
    words = line.split()
    return wanted.get(words[1].rstrip(":,").casefold()) if len(words) > 1 else None


# end 089


def next_steps(core: Core, keys: dict[str, str]) -> dict[str, str]:
    """{fleet name: the newest tick line naming the loop}."""
    wanted = _wanted(keys)
    out: dict[str, str] = {}
    for t in ticks(core, NEXT_SCAN):
        name = named_loop(t["line"], wanted)
        if name is not None and name not in out:
            out[name] = t["line"]
        if len(out) == len(keys):
            break
    return out


def usage_pct(core: Core, alias: str | None) -> int | None:
    """The account's fullest usage window, in percent (None: not read)."""
    from switchboard.core import account_state as st

    if not alias:
        return None
    try:
        state = st.get_state(core, alias)
    except KeyError:
        return None
    pcts = [w.used_percent for w in state.usage if st.is_percent(w.used_percent)]
    return max(pcts) if pcts else None

"""088 T7: the platform repo's `crew needs`, kept as stored snapshots, and
what goes to Telegram from them.

- `crew_platform.refresh` (every `refresh_minutes`) runs `crew needs` for
  every person (the desk can show any slice) and saves the result; only the
  configured person's slice (`crew_platform.person`, the name crew.py
  spells) goes to Telegram. A failed run keeps the last good
  snapshot. A partial run (`unread` non-empty) is saved but sends nothing.
- `crew_platform.sitting` (every minute) refreshes once more when a sitting
  has passed since the last refresh it made for one.
- After a full snapshot each new T2, T1-past, T1-unreadable and alarm item
  is sent to Telegram once (key: ask id + kind), outside quiet hours; held
  items go out at the first refresh at or after 06:00 ET. At each sitting one
  summary line goes out. `crew.py` runs only here and in the rule job, never
  in a request."""

import asyncio
import logging
import os
import weakref
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.channels import crew_cards
from switchboard.core import crew_platform_store as store
from switchboard.core import (
    crew_verdicts,  # 088 T9
    sittings,
)
from switchboard.core.crew_platform import (
    CrewPlatform,
    CrewPlatformError,
    NeedItem,
    NeedsDoc,
)
from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.prwatch import notices

log = logging.getLogger(__name__)

SITTING_KV = "crew_platform.sitting_refreshed"
SUMMARY_KV = "crew_platform.summary_sitting"
CARD_KV = "crew.card."  # + core message id -> ask id (a reply answers it)
_LOCKS: "weakref.WeakKeyDictionary[Core, asyncio.Lock]" = weakref.WeakKeyDictionary()


def build_platform(config: Any) -> CrewPlatform:
    cp = config.settings.crew_platform
    repo = next(r for r in config.repos if r.alias == cp.repo)
    return CrewPlatform(cp, Path(repo.path), config.settings.db_path.parent)


async def refresh_now(
    core: Core,
    config: Any,
    platform: Any = None,
    gh_runner: Any = None,  # 088 T9
) -> None:
    """One refresh, now (the API's Refresh and the rule job call this)."""
    await refresh(core, core.clock(), config, platform, gh_runner=gh_runner)


# 088 T8
def refreshing(core: Core) -> bool:
    """True while a `crew needs` run holds the refresh lock (the desk's read)."""
    lock = _LOCKS.get(core)
    return lock is not None and lock.locked()


# end 088 T8


async def refresh(
    core: Core,
    now: datetime,
    config: Any,
    platform: Any = None,
    *,
    gh_runner: Any = None,  # 088 T9: None: the verdict access is not read
) -> None:
    cp = config.settings.crew_platform
    plat = platform or build_platform(config)
    lock = _LOCKS.setdefault(core, asyncio.Lock())
    async with lock:
        try:
            doc = await plat.needs(None)  # every slice; the desk can show any
        except CrewPlatformError as exc:
            store.save_snapshot(core, core.now(), None, exc.reason)
            return
        except Exception as exc:  # unreadable output: a failed run, kept
            log.exception("crew needs failed")
            store.save_snapshot(core, core.now(), None, str(exc)[:300])
            return
        store.save_snapshot(core, core.now(), doc, None)
    # 088 T9: the verdict classes and your gh login, for the desk's button
    if gh_runner is not None and crew_verdicts.wants_access(doc.items, cp.person or ""):
        await crew_verdicts.refresh_access(core, config, gh_runner, plat)  # 088 R2
        await crew_verdicts.refresh_prs(core, config, doc.items, gh_runner)  # 088 T10
    # end 088 T9
    if doc.unread:
        return  # partial: shown, but nothing is sent from it
    # 088 T7: new asks and the sitting summary
    base_url = config.settings.base_url
    send_new(core, doc, now, base_url, cp.person or "")
    send_summary(core, doc, now, cp.person or "", base_url)
    # end 088 T7


def _message(core: Core, text: str, event: Event) -> str:
    """Inside a transaction's worth of work: the row and its attention item."""
    channel = "telegram" if notices.bound(core) else "web"
    with core.tx():
        mid = core._record_message_tx("core_to_user", channel, text, kind="notice")
        attention_store.record_tx(core, event, message_id=mid)
    return mid


def mine(doc: NeedsDoc, person: str) -> list[NeedItem]:
    """The configured person's slice: only it goes to Telegram."""
    return [i for i in doc.items if i.person.casefold() == person.casefold()]


def send_new(
    core: Core, doc: NeedsDoc, now: datetime, base_url: str, person: str
) -> int:
    """Send every unsent eligible item; returns how many went out."""
    if sittings.quiet(now):
        return 0
    sent = 0
    for item in mine(doc, person):
        ask_id = crew_cards.ask_key(item)
        if ask_id is None or item.kind not in crew_cards.SENT_KINDS:
            continue
        if not store.mark_sent(core, ask_id, item.kind):
            continue
        text, buttons = crew_cards.card(item, base_url)
        kind = "crew.alarm" if item.kind == "alarm" else "crew.ask"
        mid = _message(
            core, text, Event(kind, f"crew:{item.kind}:{ask_id}", None, core.clock())
        )
        with core.tx():
            core.set_kv_tx(f"{CARD_KV}{mid}", ask_id)
        notices.post(core, mid, buttons)
        sent += 1
    return sent


def summary_line(doc: NeedsDoc, person: str) -> str:
    items = mine(doc, person)
    t2 = sum(1 for i in items if i.kind == "T2")
    t1 = sum(1 for i in items if i.kind.startswith("T1"))
    decided = sum(1 for i in items if i.kind == "decided")
    return f"{person}: {t2} T2 · {t1} T1 · {decided} decided · open Crew desk"


def send_summary(
    core: Core, doc: NeedsDoc, now: datetime, person: str, base_url: str
) -> bool:
    """One summary per sitting, never in quiet hours."""
    sitting = iso(sittings.last_sitting(now))
    if core.get_kv(SUMMARY_KV) == sitting or sittings.quiet(now):
        return False
    with core.tx():
        core.set_kv_tx(SUMMARY_KV, sitting)
    text = f"{summary_line(doc, person)}\n{crew_cards.desk_link(base_url)}"
    mid = _message(
        core, text, Event("core.notice", f"crew:sitting:{sitting}", None, core.clock())
    )
    notices.post(core, mid)
    return True


# 088 R3: crew's own tick, hosted (contract §3). Every `tick_minutes` while
# the host state is `running`: write crew's policy, install the `claude`
# shim (`crew_shim`), link the claude-view, and run `agent --tick --apply`
# with the shim's dir first on PATH, then the `switchboard` executable's.
# Each stdout line is a `crew.tick` event (subject `crew_host`/`tick`).
TICK_TIMEOUT_S = 900.0  # crew waits up to 60 s per launch and per login check
TICK_SUBJECT = ("crew_host", "tick")


def switchboard_executable() -> str | None:
    """The `switchboard` beside this interpreter (the venv's), else on PATH."""
    import shutil
    import sys

    beside = Path(sys.executable).parent / "switchboard"
    if beside.is_file() and os.access(beside, os.X_OK):
        return str(beside)
    found = shutil.which("switchboard")
    return os.path.abspath(found) if found else None


def loops_wanted(config: Any) -> bool:
    return any(s.count > 0 for s in config.settings.crew_platform.loops.values())


def _record(core: Core, tick: str, line: str) -> None:
    step = (line.split() or [""])[0].rstrip(":")
    core.record_event(*TICK_SUBJECT, "crew.tick", line=line, step=step, tick=tick)


async def tick(core: Core, now: datetime, config: Any, platform: Any = None) -> None:
    from switchboard import crew_loop_cli, crew_shim
    from switchboard.core import crew_host, crew_loops

    if crew_host.state(core) != "running":
        return
    cp = config.settings.crew_platform
    stamp = iso(now)
    crew_dir = config.settings.db_path.parent / "crew"
    view = crew_dir / "claude-view"
    exe = switchboard_executable()
    if exe is None:
        _record(core, stamp, "error: no `switchboard` executable found for the shim")
        return
    try:
        crew_loop_cli.write_policy(config)
        shim = crew_shim.install(
            crew_dir / "bin", exe, config.config_dir, (cp.person or "").lower(), view
        )
        crew_shim.refresh_view(view, list(crew_loops.list_rows(core, config)))
    except OSError as exc:
        _record(core, stamp, f"error: cannot prepare the tick: {exc}")
        return
    path = os.pathsep.join(
        [str(shim.parent), str(Path(exe).parent), os.environ.get("PATH", os.defpath)]
    )
    plat = platform or build_platform(config)
    try:
        _, out, _err = await plat.run(
            "agent", "--tick", "--apply",
            env={"PATH": path, "CLAUDE_CONFIG_DIR": str(view)},
            timeout=TICK_TIMEOUT_S,
        )  # fmt: skip
    except CrewPlatformError as exc:
        _record(core, stamp, f"error: {exc.reason}")
        return
    for line in out.splitlines():
        if line.strip():
            _record(core, stamp, line)


# end 088 R3


# 088 T17: the crew view's stored reads (crew's loops and fleet), every
# `refresh_minutes`, beside the asks
async def refresh_view(
    core: Core, config: Any, platform: Any = None, manager: Any = None
) -> None:
    from switchboard.core import crew_view

    plat = platform or build_platform(config)
    try:
        await crew_view.refresh(core, config, plat, manager)
    except Exception:  # never stops the refresh job
        log.exception("crew view refresh failed")


# end 088 T17


def register(
    runner: Any,
    config: Any,
    platform: Any = None,
    gh_runner: Any = None,  # 088 T9
    manager: Any = None,  # 088 T17: a loop stop wakes the orchestrator
) -> None:
    from switchboard.jobs.runner import Job

    cp = config.settings.crew_platform
    if not cp.enabled:
        return

    async def run(core: Core, now: datetime) -> None:
        await refresh(core, now, config, platform, gh_runner=gh_runner)
        await refresh_view(core, config, platform, manager)  # 088 T17

    async def sitting(core: Core, now: datetime) -> None:
        mark = iso(sittings.last_sitting(now))
        if core.get_kv(SITTING_KV) == mark:
            return
        with core.tx():
            core.set_kv_tx(SITTING_KV, mark)
        await refresh(core, now, config, platform, gh_runner=gh_runner)

    runner.register(
        Job("crew_platform.refresh", timedelta(minutes=cp.refresh_minutes), run)
    )
    runner.register(Job("crew_platform.sitting", timedelta(minutes=1), sitting))
    # 088 R3: only a host that wants loops runs crew's tick
    if loops_wanted(config):

        async def run_tick(core: Core, now: datetime) -> None:
            await tick(core, now, config, platform)

        runner.register(
            Job("crew_platform.tick", timedelta(minutes=cp.tick_minutes), run_tick)
        )
    # end 088 R3

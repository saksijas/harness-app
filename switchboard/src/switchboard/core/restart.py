"""The daemon restarting itself (full-access mode, t_89d034dd7471): the
orchestrator's `restart_daemon`, on the operator's message only.

- Idle (`Restarter.busy` is empty: no run starting or running, no start
  in flight, no Core step holding its workflow (freeze, validate, publish
  running), no host command, no account move or reopen, no orchestrator
  turn and no Core push or PR outside a step (`in_flight`)): Core writes
  `<state dir>/restart.marker` with the request id, and after
  DELAY_SECONDS (the reply reaches the chat first) asks uvicorn to exit
  (SIGTERM to itself). A run waiting on a question is not busy: M4R
  recovery resumes it after the restart.
- Busy: the request is pending (in memory and `<state dir>/restart.pending`)
  and the lifespan's watcher (`watch_forever`, every WATCH_SECONDS) carries
  it out once idle; `cancel` drops it. Just before the exit Core checks
  again: a run that started in the delay sends it back to pending.
- When `serve` returns with a restart requested, `cli serve` calls
  `exec_if_requested`: `os.execv` of the same interpreter and argv. No
  launchd is involved. On the next start `on_start` records
  `daemon.restarted` {request_id} and the lifespan says "Restarted." in chat.

fullaccess fixes: restart_daemon runs inside the orchestrator's turn, so
that turn alone never stops the daemon mid-reply: the request waits for the
turn to end (the reply sent, the operator's message marked handled), then
restarts (`status` "restarting"). A request names the operator's message;
once a restart for that message is recorded (`daemon.restarted`
{request_id, message_id}), a replay of it answers "already restarted" and
restarts nothing.

EXEC and STOP are module attributes so tests replace them: tests never
exec and never signal themselves.

060 self-restart: `request_self` is the restart the daemon asks of itself
(core/self_update.py), the operator's `switchboard restart` (a request file
the watcher takes) and POST /api/admin/restart. Running agents do not hold
it (M4R recovery re-attaches them); a run `starting`, a start in flight, a
push or publish (`in_flight`) and the rest of `busy` do, for at most
`wait_seconds`, then it restarts anyway. Its reason goes in the marker, and
the line said after the restart names it (`restarted_text`).
"""

import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import time  # 060 self-restart
from collections.abc import Iterator  # fullaccess fixes
from pathlib import Path
from typing import Any

from switchboard.config import Config
from switchboard.core.service import Core

log = logging.getLogger(__name__)

WATCH_SECONDS = 5.0
DELAY_SECONDS = 2.0
PENDING_FILE = "restart.pending"
MARKER_FILE = "restart.marker"
SUBJECT = ("daemon", "daemon")
RESTARTED = "daemon.restarted"
RESTARTING = "daemon.restarting"
RESTARTED_TEXT = "Restarted."
REQUEST_FILE = "restart.request"  # 060 self-restart: `switchboard restart`


# fullaccess fixes: Core's work outside workflow steps that a restart must
# not cut short (the orchestrator's turn; pushes and PRs: push_branch,
# a CI Allow, compose publish). In-process counts.
ORCH_TURN = "the orchestrator's turn"
_IN_FLIGHT: dict[str, int] = {}
# 077 F8: work that holds a request_self longer than its own wait (a PR
# review: `pr_review.drain_minutes`), seconds from the request
_MIN_WAIT: dict[str, float] = {}


@contextlib.contextmanager
def in_flight(what: str, *, min_wait_s: float | None = None) -> Iterator[None]:
    """`what` keeps the daemon from restarting while the block runs. With
    `min_wait_s` (077 F8), a request_self waits for it at least that long
    after the request, even past its own `wait_seconds`."""
    _IN_FLIGHT[what] = _IN_FLIGHT.get(what, 0) + 1
    if min_wait_s:
        _MIN_WAIT[what] = max(_MIN_WAIT.get(what, 0.0), min_wait_s)
    try:
        yield
    finally:
        left = _IN_FLIGHT.get(what, 1) - 1
        if left > 0:
            _IN_FLIGHT[what] = left
        else:
            _IN_FLIGHT.pop(what, None)
            _MIN_WAIT.pop(what, None)


# end fullaccess fixes


def _terminate(restarter: "Restarter") -> None:
    """Ask uvicorn to exit as Ctrl-C would (it handles SIGTERM gracefully)."""
    os.kill(os.getpid(), signal.SIGTERM)


EXEC = os.execv
STOP = _terminate


# 064 restart survives uvicorn's re-raise: uvicorn (0.29+) re-raises the
# signal it caught after a graceful shutdown, with the handler that was set
# before it started. With the default handler, our own restart's SIGTERM
# killed the process before `exec_if_requested` ran (2026-11-06: the daemon
# stopped on a self-update and never came back).
def install_sigterm(restarter: "Restarter | None") -> None:
    """Before uvicorn runs (cli serve): a SIGTERM while a restart is being
    carried out is ignored (uvicorn already shut down for it); any other
    SIGTERM exits as the default would."""
    import signal as _signal

    def handler(sig: int, frame: Any) -> None:
        if restarter is not None and restarter.requested is not None:
            return
        _signal.signal(sig, _signal.SIG_DFL)
        _signal.raise_signal(sig)

    _signal.signal(_signal.SIGTERM, handler)


# end 064


def _write(path: Path, data: dict[str, Any]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class Restarter:
    def __init__(
        self, core: Core, config: Config, manager: Any, *, hosts: Any = None
    ) -> None:
        self.core = core
        self.config = config
        self.manager = manager
        self.hosts = hosts
        self.state_dir = config.settings.db_path.parent
        self.pending: str | None = None
        self.requested: str | None = None  # being carried out
        self.message_id: str | None = None  # fullaccess fixes: who asked
        self._executed = False
        self._stopping: asyncio.Task[None] | None = None
        # 060 self-restart: a request_self's reason, running runs allowed,
        # and the monotonic time after which nothing holds it
        self.reason: str | None = None
        self.allow_running = False
        self.deadline: float | None = None
        self.asked_at: float | None = None  # 077 F8: when request_self came
        # end 060 self-restart

    @property
    def pending_path(self) -> Path:
        return self.state_dir / PENDING_FILE

    @property
    def marker_path(self) -> Path:
        return self.state_dir / MARKER_FILE

    # --- what keeps it from restarting now ------------------------------------

    def busy(self) -> list[str]:
        """What is in flight, in plain words (empty: idle). Synchronous, so
        no run can start between this answer and the caller's next step."""
        out: list[str] = []
        conn = self.core.conn
        for row in conn.execute(
            "SELECT id, status FROM runs WHERE status IN ('starting', 'running')"
            " ORDER BY created_at, id"
        ):
            out.append(f"run {row[0]} ({row[1]})")
        for row in conn.execute(
            "SELECT task_id FROM reservations WHERE released_at IS NULL"
            " AND run_id IS NULL AND holder = 'start' ORDER BY task_id"
        ):
            out.append(f"a run of task {row[0]} is starting")
        # 031 Task 14: Deliver's Core steps (freeze, validate, publish) went
        # with it, so no workflow step runs outside an agent's run
        running = getattr(self.hosts, "running", None)
        if running:
            out.append(f"host command {running}")
        for run_id in sorted(getattr(self.manager, "_moving", ()) or ()):
            out.append(f"account move of run {run_id}")
        opening = getattr(self.manager, "_opening", {}) or {}
        for run_id in sorted(r for r, n in opening.items() if n):
            out.append(f"run {run_id} reopening")
        out.extend(sorted(_IN_FLIGHT))  # fullaccess fixes
        return out

    # --- the orchestrator's calls -----------------------------------------------

    # fullaccess fixes
    def restarted_for(self, message_id: str) -> str | None:
        """The request id of a restart recorded for `message_id`, or None."""
        row = self.core.conn.execute(
            "SELECT json_extract(data_json, '$.request_id') FROM events"
            " WHERE kind = ? AND json_extract(data_json, '$.message_id') = ?"
            " ORDER BY id LIMIT 1",
            (RESTARTED, message_id),
        ).fetchone()
        return None if row is None else str(row[0] or "")

    def _files(self, request_id: str) -> dict[str, Any]:
        return {
            "request_id": request_id,
            "message_id": self.message_id,
            "reason": self.reason,  # 060 self-restart
        }

    # end fullaccess fixes

    def request(
        self,
        request_id: str,
        message_id: str | None = None,  # fullaccess fixes
    ) -> dict[str, Any]:
        """Restart now when idle, else pending until idle. fullaccess
        fixes: the asking turn alone restarts once it ends; a message whose
        restart is recorded already restarts nothing."""
        if self.requested is not None:
            return {"status": "restarting", "request_id": self.requested}
        # fullaccess fixes
        if message_id is not None and (done := self.restarted_for(message_id)):
            return {
                "status": "already restarted",
                "request_id": done,
                "note": "the daemon already restarted for this message; "
                "nothing was done",
            }
        self.message_id = message_id
        self.reason, self.allow_running, self.deadline = None, False, None  # 060
        busy = self.busy()
        if not busy:
            self.trigger(request_id)
            return {"status": "restarting", "request_id": request_id}
        if busy == [ORCH_TURN]:  # only this turn: once it ends (reply sent)
            self.pending = request_id
            _write(self.pending_path, self._files(request_id))
            return {
                "status": "restarting",
                "request_id": request_id,
                "note": "the daemon restarts as soon as this turn ends (your "
                "reply is sent first)",
            }
        # end fullaccess fixes
        self.pending = request_id
        _write(self.pending_path, self._files(request_id))  # fullaccess fixes
        return {
            "status": "pending",
            "request_id": request_id,
            "busy": [b for b in busy if b != ORCH_TURN],  # fullaccess fixes
            "note": "the daemon restarts as soon as nothing is in flight; "
            "restart_daemon with cancel=true drops it",
        }

    # 060 self-restart
    def blocking(self) -> list[str]:
        """What holds the pending restart now: `busy`, less running runs for
        a request_self, and nothing once its deadline has passed."""
        busy = self.busy()
        if self.allow_running:
            busy = [b for b in busy if not b.endswith(" (running)")]
        now = time.monotonic()
        if busy and self.deadline is not None and now >= self.deadline:
            # 077 F8: work registered with a longer minimum still holds it
            asked = self.deadline if self.asked_at is None else self.asked_at
            held = [b for b in busy if b in _MIN_WAIT and now < asked + _MIN_WAIT[b]]
            if held:
                return held
            log.warning("restarting anyway after the wait: %s", "; ".join(busy))
            return []
        return busy

    def request_self(
        self, request_id: str, reason: str, *, wait_seconds: float
    ) -> dict[str, Any]:
        """A restart the daemon or the operator asks for (not the
        orchestrator's turn): now when nothing blocks it, else once nothing
        does or `wait_seconds` have passed."""
        if self.requested is not None:
            return {"status": "restarting", "request_id": self.requested}
        self.message_id, self.reason = None, reason
        self.allow_running = True
        self.asked_at = time.monotonic()
        self.deadline = self.asked_at + wait_seconds
        blocking = self.blocking()
        if not blocking:
            self.trigger(request_id)
            return {"status": "restarting", "request_id": request_id}
        self.pending = request_id
        _write(self.pending_path, self._files(request_id))
        minutes = round(wait_seconds / 60)
        return {
            "status": "pending",
            "request_id": request_id,
            "busy": blocking,
            "note": "the daemon restarts once these clear, or in "
            f"{minutes} minutes anyway",
        }

    @property
    def request_path(self) -> Path:
        return self.state_dir / REQUEST_FILE

    def take_cli_request(self) -> bool:
        """`switchboard restart`'s request file, taken once: True when one
        was there (and is now a request_self)."""
        found = _read(self.request_path)
        with contextlib.suppress(FileNotFoundError):
            self.request_path.unlink()
        if found is None:
            return False
        request_id = str(found.get("request_id") or "cli")[:64]
        minutes = self.config.settings.self_update.max_wait_minutes
        self.request_self(request_id, "asked from the CLI", wait_seconds=minutes * 60)
        return True

    # end 060 self-restart

    def cancel(self) -> dict[str, Any]:
        if self.requested is not None:
            return {"status": "restarting", "note": "too late: it is restarting"}
        if self.pending is None:
            return {"status": "nothing pending"}
        dropped, self.pending = self.pending, None
        self.reason, self.allow_running, self.deadline = None, False, None  # 060
        with contextlib.suppress(FileNotFoundError):
            self.pending_path.unlink()
        return {"status": "cancelled", "request_id": dropped}

    # --- carrying it out ----------------------------------------------------------

    def trigger(self, request_id: str) -> None:
        """Idle now: the marker, then the exit after DELAY_SECONDS."""
        self.requested, self.pending = request_id, None
        _write(self.marker_path, self._files(request_id))  # fullaccess fixes
        with contextlib.suppress(FileNotFoundError):
            self.pending_path.unlink()
        self.core.record_event(*SUBJECT, RESTARTING, request_id=request_id)
        self._stopping = asyncio.get_running_loop().create_task(self._stop_soon())

    async def _stop_soon(self) -> None:
        await asyncio.sleep(DELAY_SECONDS)
        if busy := self.blocking():  # started in the delay: wait again (060)
            request_id, self.requested = self.requested, None
            with contextlib.suppress(FileNotFoundError):
                self.marker_path.unlink()
            if request_id is not None:
                self.pending = request_id
                _write(self.pending_path, self._files(request_id))
            log.info("restart postponed: %s", "; ".join(busy))
            return
        log.warning("restarting the daemon (request %s)", self.requested)
        STOP(self)

    async def watch_forever(self) -> None:
        """The lifespan's watcher: a pending restart goes once idle."""
        while True:
            await asyncio.sleep(WATCH_SECONDS)
            try:
                # 060 self-restart: `switchboard restart`'s request file
                if self.requested is None and self.request_path.exists():
                    self.take_cli_request()
                # end 060 self-restart
                if self.pending and self.requested is None and not self.blocking():
                    self.trigger(self.pending)
            except Exception:
                log.exception("the restart watcher failed; it tries again")

    def exec_if_requested(self) -> None:
        """After uvicorn returned (cli serve): the same serve argv again,
        once. Nothing when no restart was requested."""
        if self.requested is None or self._executed:
            return
        self._executed = True
        argv = [sys.executable, *sys.argv]
        log.warning("re-executing %s", " ".join(argv))
        EXEC(sys.executable, argv)


def on_start(core: Core, config: Config) -> str | None:
    """At daemon start: a restart this daemon asked for is recorded
    (`daemon.restarted` {request_id}) and its files go; the request id, or
    None when this start was not one."""
    state_dir = config.settings.db_path.parent
    marker = _read(state_dir / MARKER_FILE)
    pending = _read(state_dir / PENDING_FILE)
    # 060 self-restart: a CLI request left while no daemon ran is moot too
    for name in (MARKER_FILE, PENDING_FILE, REQUEST_FILE):
        with contextlib.suppress(FileNotFoundError):
            (state_dir / name).unlink()
    found = marker or pending
    if found is None:
        return None
    request_id = str(found.get("request_id") or "")[:64]
    # fullaccess fixes: the message it was for (a replay restarts nothing)
    message_id = found.get("message_id")
    message_id = str(message_id)[:64] if message_id else None
    reason = found.get("reason")  # 060 self-restart
    core.record_event(
        *SUBJECT, RESTARTED, request_id=request_id, message_id=message_id,
        reason=str(reason)[:500] if reason else None,  # 060 self-restart
    )  # fmt: skip
    # end fullaccess fixes
    return request_id


# 060 self-restart
def restarted_text(core: Core) -> str:
    """The line said after a restart: "Restarted." or "Restarted (<why>).",
    from the latest `daemon.restarted`."""
    row = core.conn.execute(
        "SELECT json_extract(data_json, '$.reason') FROM events WHERE kind = ?"
        " ORDER BY id DESC LIMIT 1",
        (RESTARTED,),
    ).fetchone()
    if row is None or not row[0]:
        return RESTARTED_TEXT
    return f"Restarted ({row[0]})."


def write_request(state_dir: Path) -> str:
    """`switchboard restart`: the request file the daemon's watcher takes
    (within WATCH_SECONDS). The state dir is the daemon user's own."""
    import secrets

    request_id = f"cli_{secrets.token_hex(6)}"
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write(state_dir / REQUEST_FILE, {"request_id": request_id})
    return request_id


# end 060 self-restart

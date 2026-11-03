"""052 Task 2: Switchboard under crew, the policy (spec 2026-11-03-052).

One CrewLink per RunManager, and only while `crew.enabled` is on
(`for_config` returns None otherwise, and every caller then does what it did
before 052). It decides; core/crew.py only runs the CLI.

- **The gate** (`check`): one `crew status` read. Stop-all, then drain, then
  the lane's WIP: claims summed over the live sessions with the same role and
  account, against the cap crew prints (crew counts WIP per session, and a
  run's fresh session holds none: spec D4). crew down is a refusal (gated
  actions fail closed).
- **Join and claim** (`join_and_claim`): a run's session, and the claim of
  its task's GitHub issue when it has one.
- **Stops** (`stopped`, `sweep`): the reason-coded `crew stop` of a run that
  ended, from its latest `run.status` event (`reason_code`). A stop that
  cannot be sent is retried by the sweep (stops fail open).
- **Controls** (`control`): drain, undrain, stop-all and lifting it; stop-all
  interrupts every running run, and the sweep does the same once when
  stop-all was turned on outside Switchboard.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from switchboard.config import Config, CrewSettings
from switchboard.core.crew import Crew, CrewRefusal, CrewUnavailable, Flag, Status
from switchboard.core.runs import RunClosed, RuntimeUnavailable
from switchboard.core.service import Core

log = logging.getLogger(__name__)

TERMINAL = ("done", "stopped", "failed")
DONE_REASONS = frozenset({"close", "step closed", "output accepted"})
ACTIONS = ("drain", "undrain", "stop_all", "stop_all_off")
FLEET = ("crew", "fleet")  # the event subject of the controls


class CrewRefused(RuntimeUnavailable):
    """A start crew's rules refuse. `hold_all`: the whole queue waits (drain,
    stop-all, crew unavailable), not only this task (a WIP cap, a claim)."""

    def __init__(self, reason: str, *, hold_all: bool = False) -> None:
        super().__init__(reason)
        self.hold_all = hold_all


class StopAllOn(RunClosed):
    """A message to a run while stop-all is on (not the operator's own)."""


class CrewControlError(Exception):
    """A control crew refused or could not run; str is the reason."""


@dataclass(frozen=True)
class Refusal:
    text: str
    hold_all: bool


def role_of(capability: str | None) -> str:
    """crew's role for a run's capability (spec D5)."""
    return "builder" if capability == "build" else "reviewer"


def reason_code(status: str, data: dict[str, Any]) -> tuple[str, str | None]:
    """crew's stop code (and a note) for a run's terminal `run.status` event:
    050's `by` and `reason`, and `error_kind` (spec table)."""
    reason = data.get("reason")
    kind = data.get("error_kind")
    by = data.get("by")
    if status == "done":
        return "done", reason
    if reason == "rotate:context":
        return "rotate:context", None
    if kind == "stalled" or reason == "stalled":
        return "stale", data.get("cause")
    if kind == "rate_limit":
        return "limit", None
    if status == "stopped" and by in ("operator", "orchestrator") and not kind:
        return "manual", reason
    if kind:
        return f"error:{kind}", reason
    if status == "stopped" and (reason is None or reason in DONE_REASONS):
        return "done", reason
    if status == "failed":
        return "error:failed", None
    return f"error:{reason}", None


def unavailable_text(exc: Exception) -> str:
    return (
        f"crew unavailable ({exc}): nothing starts while crew.enabled is on; "
        "fix crew or set crew.enabled: false"
    )


def _flag_text(name: str, f: Flag) -> str:
    why = f": {f.reason}" if f.reason else ""
    return f"{name} is on (by {f.by} at {f.at}{why})"


def _issue(ref: str | None) -> tuple[str, int] | None:
    """'owner/repo#12' -> ('owner/repo', 12)."""
    if not ref or "#" not in ref:
        return None
    repo, _, num = ref.rpartition("#")
    return (repo, int(num)) if num.isdigit() and repo else None


def for_config(core: Core, config: Config) -> CrewLink | None:
    s = config.settings.crew
    return CrewLink(core, s) if s.enabled else None


class CrewLink:
    def __init__(self, core: Core, settings: CrewSettings) -> None:
        self.core = core
        self.crew = Crew(settings)
        self.stop_all_on = False  # as of the last status read or control
        self._episode: str | None = None  # the stop-all `at` already interrupted
        self._stopping: set[str] = set()

    # --- the gate -------------------------------------------------------

    async def status(self) -> Status:
        s = await self.crew.status()
        self.stop_all_on = s.stop_all is not None
        return s

    async def check(
        self, role: str | None = None, account: str | None = None
    ) -> Refusal | None:
        try:
            s = await self.status()
        except CrewUnavailable as exc:
            return Refusal(unavailable_text(exc), True)
        if s.stop_all is not None:
            text = _flag_text("stop-all", s.stop_all)
            return Refusal(f"{text}: nothing starts until the operator lifts it", True)
        if s.drain is not None:
            return Refusal(f"{_flag_text('drain', s.drain)}: nothing new starts", True)
        if role and account:
            lane = [x for x in s.sessions if x.role == role and x.account == account]
            n = sum(x.wip for x in lane)
            if lane and n >= lane[0].cap:
                return Refusal(
                    f"WIP cap: {n} PRs waiting ({role} on {account}, cap "
                    f"{lane[0].cap}): review or restack one",
                    False,
                )
        return None

    async def refusal(
        self, role: str | None = None, account: str | None = None
    ) -> str | None:
        got = await self.check(role, account)
        return got.text if got else None

    # --- join and claim -------------------------------------------------

    async def join_and_claim(
        self,
        task: Any,
        role: str,
        account: str,
        branch: str | None,
        repo: str | None,
        *,
        gate: bool = True,
    ) -> str:
        """The gate (unless the caller just ran it), then a session for the
        run about to start, then the claim of the task's issue. CrewRefused
        with the reason otherwise."""
        if gate and (got := await self.check(role, account)) is not None:
            raise CrewRefused(got.text, hold_all=got.hold_all)
        try:
            sid = await self.crew.join(role, account, repo)
        except CrewUnavailable as exc:
            raise CrewRefused(unavailable_text(exc), hold_all=True) from None
        except CrewRefusal as exc:
            raise CrewRefused(f"crew refused the join: {exc}") from None
        issue = _issue(getattr(task, "github_issue", None))
        if issue is None:
            return sid
        try:
            await self.crew.claim(sid, issue[1], issue[0], branch)
        except (CrewRefusal, CrewUnavailable) as exc:
            await self._quiet_stop(sid, "off", "the claim was refused")
            if isinstance(exc, CrewUnavailable):
                raise CrewRefused(unavailable_text(exc), hold_all=True) from None
            raise CrewRefused(
                f"crew refused the claim of {issue[0]}#{issue[1]}: {exc}"
            ) from None
        return sid

    def record_join(self, run_id: str, session: str, role: str, account: str) -> None:
        with self.core.tx():
            self.core.conn.execute(
                "INSERT INTO crew_sessions (run_id, session_id, role, account,"
                " joined_at) VALUES (?, ?, ?, ?, ?)",
                (run_id, session, role, account, self.core.now()),
            )
            self.core._event(
                "run", run_id, "crew.joined", session=session, role=role,
                account=account,
            )  # fmt: skip

    async def abort_join(self, session: str) -> None:
        """A start that joined and then did not open a run."""
        await self._quiet_stop(session, "error:start aborted", None)

    async def _quiet_stop(self, session: str, code: str, note: str | None) -> None:
        try:
            await self.crew.stop(session, code, note)
        except (CrewRefusal, CrewUnavailable) as exc:
            log.warning("crew stop %s of %s failed: %s", code, session, exc)

    # --- stops ----------------------------------------------------------

    def row(self, run_id: str) -> Any:
        return self.core.conn.execute(
            "SELECT * FROM crew_sessions WHERE run_id = ?", (run_id,)
        ).fetchone()

    def live_rows(self) -> list[Any]:
        return list(
            self.core.conn.execute(
                "SELECT * FROM crew_sessions WHERE stopped_at IS NULL"
                " ORDER BY joined_at"
            )
        )

    def _ended(self, run_id: str) -> tuple[str, dict[str, Any]] | None:
        """The run's latest `run.status` event that ended it (done, stopped
        or failed), or None. A failed run waiting on its failure question has
        one: its failure is the stop crew hears of (spec D7)."""
        rows = self.core.conn.execute(
            "SELECT data_json FROM events WHERE subject_type = 'run' AND"
            " subject_id = ? AND kind = 'run.status' ORDER BY id DESC",
            (run_id,),
        )
        for row in rows:
            data = json.loads(row["data_json"])
            if data.get("status") in TERMINAL:
                return str(data["status"]), data
        return None

    async def stopped(self, run_id: str) -> bool:
        """Send the run's reason-coded stop if it ended and has a live
        session. True when sent now; False otherwise (nothing to send, or
        crew down: the sweep retries). Never raises."""
        try:
            return await self._stopped(run_id)
        except Exception:
            log.exception("recording the crew stop of %s failed", run_id)
            return False

    async def _stopped(self, run_id: str) -> bool:
        row = self.row(run_id)
        if row is None or row["stopped_at"] is not None or run_id in self._stopping:
            return False
        ended = self._ended(run_id)
        if ended is None:
            return False
        code, note = reason_code(*ended)
        self._stopping.add(run_id)
        try:
            try:
                await self.crew.stop(row["session_id"], code, note)
                sent = None
            except CrewRefusal as exc:  # not joined any more: nothing to retry
                sent = f"crew: {exc}"
            except CrewUnavailable as exc:
                log.warning("crew stop of %s not sent (retried): %s", run_id, exc)
                return False
            with self.core.tx():
                self.core.conn.execute(
                    "UPDATE crew_sessions SET stop_code = ?, stop_note = ?,"
                    " stopped_at = ? WHERE run_id = ?",
                    (code, sent or note, self.core.now(), run_id),
                )
                self.core._event(
                    "run", run_id, "crew.stopped", session=row["session_id"],
                    code=code, **({"refused": sent} if sent else {}),
                )  # fmt: skip
            return sent is None
        finally:
            self._stopping.discard(run_id)

    async def sweep(self, manager: Any) -> None:
        """The daemon tick: every ended run's stop not sent yet (the live
        sessions' runs, each checked by `stopped`), then a
        stop-all turned on outside Switchboard interrupts the running runs
        (once per episode)."""
        rows = self.live_rows()  # few: one per live run
        for r in rows:
            await self.stopped(r["run_id"])
        try:
            s = await self.status()
        except CrewUnavailable as exc:
            log.warning("crew status in the tick: %s", exc)
            return
        if s.stop_all is None:
            self._episode = None
        elif s.stop_all.at != self._episode:
            self._episode = s.stop_all.at
            await self.interrupt_all(manager)

    async def interrupt_all(self, manager: Any) -> list[str]:
        done = []
        for run in self.core.list_runs(statuses=("running",)):
            try:
                await manager.interrupt(run.id)
                done.append(run.id)
            except RunClosed:
                pass
            except Exception:
                log.exception("stop-all: interrupting %s failed", run.id)
        return done

    # --- controls -------------------------------------------------------

    async def control(
        self,
        action: str,
        *,
        by: str,
        via: str,
        reason: str | None = None,
        manager: Any = None,
    ) -> str:
        """Drain, undrain, stop-all, or lift it; crew's line. CrewControlError
        with the reason when crew refuses or is down."""
        if action not in ACTIONS:
            raise CrewControlError(f"unknown crew control {action!r}")
        try:
            if action == "drain":
                text = await self.crew.drain(reason or None)
            elif action == "undrain":
                text = await self.crew.undrain()
            else:
                text = await self.crew.stop_all(off=action == "stop_all_off")
        except CrewUnavailable as exc:
            raise CrewControlError(f"crew unavailable: {exc}") from None
        except CrewRefusal as exc:
            raise CrewControlError(f"crew refused: {exc}") from None
        interrupted: list[str] = []
        if action == "stop_all":
            self.stop_all_on = True
            try:
                s = await self.status()
                self._episode = s.stop_all.at if s.stop_all else None
            except CrewUnavailable:
                pass
            if manager is not None:
                interrupted = await self.interrupt_all(manager)
        elif action == "stop_all_off":
            self.stop_all_on = False
            self._episode = None
        self.core.record_event(
            *FLEET, "crew.control", action=action, by=by, via=via,
            reason=reason or None, interrupted=interrupted,
        )  # fmt: skip
        return text

    # --- reads (fail open) ----------------------------------------------

    async def view(self) -> dict[str, Any]:
        """Home's Fleet section: the flags and the captain queue."""

        def flag(f: Flag | None) -> dict[str, Any] | None:
            return None if f is None else {"by": f.by, "at": f.at, "reason": f.reason}

        try:
            s = await self.status()
        except CrewUnavailable as exc:
            return {"enabled": True, "available": False, "error": str(exc),
                    "drain": None, "stop_all": None, "captain": []}  # fmt: skip
        return {
            "enabled": True, "available": True, "error": None,
            "drain": flag(s.drain), "stop_all": flag(s.stop_all),
            "captain": [
                {"position": c.position, "number": c.number, "repo": c.repo,
                 "reason": c.reason}
                for c in s.captain
            ],
        }  # fmt: skip

    async def ready(self, task_id: str, number: int, slug: str, head: str) -> str:
        """`crew ready` for a PR Core opened, as the session of the task's
        run on `head` (else its newest one); a note, never raises."""
        row = self.core.conn.execute(
            "SELECT c.session_id FROM crew_sessions c JOIN runs r ON r.id = c.run_id"
            " JOIN tasks t ON t.id = r.task_id WHERE r.task_id = ? OR t.parent_id = ?"
            " ORDER BY (r.branch = ?) DESC, (c.stopped_at IS NULL) DESC,"
            " c.joined_at DESC LIMIT 1",
            (task_id, task_id, head),
        ).fetchone()
        if row is None:
            return "crew ready skipped: no crew session for this task"
        try:
            return await self.crew.ready(row["session_id"], number, slug)
        except CrewRefusal as exc:
            return f"crew ready refused: {exc}"
        except CrewUnavailable as exc:
            return f"crew unavailable: {exc}"

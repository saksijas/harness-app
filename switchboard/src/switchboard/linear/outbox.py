"""The Linear write-back outbox (M4L spec §6.2, §6.3, §11; plan Task 8).

It mirrors M4's publication journal (`workflow/publication.py`):

    pending ──► attempted ──► succeeded
                    ├──► uncertain   (sent, no definite answer)
                    ├──► failed      (a definite refusal, or MAX_ATTEMPTS used)
                    └──► skipped     (nothing to do: no such state, already further)

- **Derive**: `writeback.desired_ops` over recorded rows, inserted with
  `ON CONFLICT(op_key) DO NOTHING`, so an op's request is fixed by its first
  derivation and a re-derivation (a restart, a second pump) adds nothing.
- **Journal first**: `attempted` (with `attempts + 1`) is committed in its own
  transaction immediately before every mutation.
- **Reconcile before retry**: an `attempted` (a crash) or `uncertain` (a lost
  answer) op is looked up first: a comment by its deterministic id
  (`comment_exists`), an attachment by URL, a state by reading the issue.
  Found → `succeeded` with `adopted`. `LinearUncertain` always means
  reconcile next time; it never means "send again now".
- **Bounded**: backoff 1, 2, 4, 8, 16 minutes per op; after the 6th attempt
  the op is `failed` and only the operator's `retry` sends it again.
- **Errors that belong to the poller** (`LinearAuthError`,
  `LinearRateLimited`, `LinearUnavailable`) propagate out of `pump` and
  leave every op in its committed state; the poller owns backoff and pause.
- **A stopped delivery** (cancelled or manual; wave-1 security ruling 1)
  sends nothing of an earlier milestone: a pending op is `skipped` without a
  call, one that may have been sent is reconciled and then `skipped`.
- **Comment ids come from the op's request** (`writeback` chooses them);
  a lookup that says the id belongs to someone else's comment
  (`LinearRejected`, e.g. `ID_TAKEN`; wave-1 security ruling 2) fails the
  op visibly, never adopts it.
- **Never blocks M4**: nothing here touches a workflow row.
- Events (`linear.op`) carry op id, kind, milestone, state, attempts and
  flags only, never a request body or receipt text (events stream to the
  browser).

Core is the only writer and SQLite stays on the loop: every DB access is
synchronous between the awaited HTTP calls.
"""

import asyncio
import json
import logging  # M4S final fix A
from collections.abc import Callable  # M4S final fix A
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from switchboard import attention_store  # Pair Task 4
from switchboard.attention import Event  # Pair Task 4
from switchboard.config import Config
from switchboard.core.service import Core, NotFound
from switchboard.core.store import iso, new_id
from switchboard.linear import writeback
from switchboard.linear.client import (
    LinearAuthError,
    LinearClient,
    LinearRateLimited,
    LinearRejected,
    LinearUnavailable,
    LinearUncertain,
)
from switchboard.workflow import (
    exfil_scan,  # M4S final fix A
    records,
)

MAX_ATTEMPTS = 6
BACKOFF_MINUTES = (1, 2, 4, 8, 16)
PUMP_LIMIT = 20

OP_STATES = ("pending", "attempted", "uncertain", "succeeded", "failed", "skipped")
_LIVE = ("pending", "attempted", "uncertain")
BAD_REQUEST = "the recorded request is not usable"
# M4L final fixes (6): one op's own trouble, in Switchboard's words only.
TOO_LARGE = "Linear's answer was larger than Switchboard reads"
INTERNAL = "Switchboard could not send it (an internal error: {})"
STOPPED = "the delivery stopped before this was sent"
# M4S final fix A (C1): a comment or attachment whose text the scan flags is
# never sent. The op is held (`failed`, the redacted findings and the
# request's digest in its receipt) and the operator is told. The op's own
# actions are the question's: Retry sends exactly that request (Allow);
# leaving it sends nothing (Back); cancelling the delivery stops the rest
# (Cancel). A workflow question cannot carry it: the outbox never blocks the
# delivery (M4L), and the plan comment is sent while the build runs.
log = logging.getLogger(__name__)
HELD = (
    "Possible secret or data leak in this Linear {kind}: {found}; nothing was "
    "sent. Retry it to send it anyway (Allow), leave it to send nothing "
    "(Back), or cancel the delivery (Cancel)."
)
HELD_NOTICE = (
    "Possible secret or data leak in a Linear write-back for {ident} "
    "({kind}, {milestone}): {found}. Nothing was sent; the op waits on the "
    "dashboard: Retry sends it anyway, leaving it sends nothing."
)

# Spec §6.2 derivation: tasks with a Linear row whose workflow reached a
# milestone that has no op yet. A milestone whose ops were all derived is not
# a candidate any more, so this is O(open milestones), not O(history). An
# approved delivery that was stopped before any op was journaled never
# matches (Linear never heard it started; `desired_ops` says nothing).
CANDIDATES = """
SELECT li.task_id FROM linear_issues li JOIN workflows w ON w.task_id = li.task_id
WHERE li.task_id IS NOT NULL AND (
  (w.approved_plan_id IS NOT NULL AND w.status NOT IN ('cancelled', 'manual')
   AND NOT EXISTS (SELECT 1 FROM linear_ops o
     WHERE o.task_id = li.task_id AND o.milestone = 'plan_approved'))
  OR (w.status = 'delivered' AND NOT EXISTS (SELECT 1 FROM linear_ops o
     WHERE o.task_id = li.task_id AND o.milestone = 'pr_opened'))
  OR (w.status IN ('cancelled', 'manual')
      AND EXISTS (SELECT 1 FROM linear_ops o WHERE o.task_id = li.task_id
                  AND o.milestone = 'plan_approved' AND o.state = 'succeeded')
      AND NOT EXISTS (SELECT 1 FROM linear_ops o WHERE o.task_id = li.task_id
                      AND o.milestone = 'stopped')))
ORDER BY li.first_seen_at, li.issue_id
"""


class LinearConflict(Exception):
    """A Linear action not allowed in the current state (an API 409)."""


@dataclass(frozen=True)
class LinearOpRow:
    id: str
    issue_id: str
    task_id: str
    kind: str
    milestone: str
    op_key: str
    state: str
    attempts: int
    next_attempt_at: str | None
    request: dict
    receipt: dict | None
    error: str | None
    created_at: str
    updated_at: str


def _row(r: Any) -> LinearOpRow:
    return LinearOpRow(
        id=r["id"],
        issue_id=r["issue_id"],
        task_id=r["task_id"],
        kind=r["kind"],
        milestone=r["milestone"],
        op_key=r["op_key"],
        state=r["state"],
        attempts=int(r["attempts"]),
        next_attempt_at=r["next_attempt_at"],
        request=json.loads(r["request_json"]),
        receipt=None if r["receipt_json"] is None else json.loads(r["receipt_json"]),
        error=r["error"],
        created_at=r["created_at"],
        updated_at=r["updated_at"],
    )


def get_op(core: Core, op_id: str) -> LinearOpRow:
    r = core.conn.execute("SELECT * FROM linear_ops WHERE id = ?", (op_id,)).fetchone()
    if r is None:
        raise NotFound(f"no Linear op {op_id}")
    return _row(r)


def ops_for_task(core: Core, task_id: str) -> list[LinearOpRow]:
    """A task's ops in derivation order."""
    rows = core.conn.execute(
        "SELECT * FROM linear_ops WHERE task_id = ? ORDER BY rowid", (task_id,)
    )
    return [_row(r) for r in rows]


@dataclass
class _StatePrep:
    final: tuple[str, dict | None, str | None] | None = None
    state_id: str | None = None
    name: str | None = None


class _BadRequest(Exception):
    pass


class LinearOutbox:
    def __init__(
        self,
        core: Core,
        config: Config,
        *,
        notify: Callable[[str], None] | None = None,  # M4S final fix A
    ) -> None:
        self.core = core
        self.config = config
        # M4S final fix A: posts a recorded message id (M4's notify_operator)
        # when an op is held for a possible leak; None: the dashboard only.
        self.notify = notify
        # One pump at a time per outbox (the poller's lock serialises callers
        # too): a second pump must never reconcile an op the first is sending.
        self._lock = asyncio.Lock()

    # --- derivation -----------------------------------------------------------

    def derive(self) -> int:
        """Journal every op the recorded rows call for; the number inserted."""
        if not self.config.settings.linear.write_back:
            return 0
        n = 0
        # 031 Task 14: a delivery the boot retired is not written back
        from switchboard.compose.retire_deliver import is_retired

        # end 031 Task 14
        for (task_id,) in self.core.conn.execute(CANDIDATES).fetchall():
            if is_retired(self.core, task_id):  # 031 Task 14
                continue
            f = writeback.facts(self.core, self.config, task_id)
            if f is None:
                continue
            specs = writeback.desired_ops(f, self.config.settings.linear)
            with self.core.tx():
                for spec in specs:
                    n += self._insert_tx(task_id, spec)
        return n

    def _insert_tx(self, task_id: str, spec: writeback.OpSpec) -> int:
        op_id, now = new_id("lo"), self.core.now()
        cur = self.core.conn.execute(
            "INSERT INTO linear_ops (id, issue_id, task_id, kind, milestone, op_key,"
            " state, attempts, request_json, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)"
            " ON CONFLICT(op_key) DO NOTHING",
            (
                op_id,
                spec.request["issue_id"],
                task_id,
                spec.kind,
                spec.milestone,
                spec.op_key,
                json.dumps(spec.request, sort_keys=True),
                now,
                now,
            ),
        )
        if cur.rowcount != 1:
            return 0
        self.core._event(
            "linear",
            spec.request["issue_id"],
            "linear.op",
            op=op_id,
            kind=spec.kind,
            milestone=spec.milestone,
            state="pending",
            attempts=0,
        )
        return 1

    # --- the pump --------------------------------------------------------------

    async def pump(self, client: LinearClient) -> int:
        """Derive, then run every due op (at most PUMP_LIMIT); the number of
        ops that reached a final state. `LinearAuthError`,
        `LinearRateLimited` and `LinearUnavailable` propagate."""
        async with self._lock:
            if not self.config.settings.linear.write_back:
                return 0
            self.derive()
            done = 0
            for op in self._due():
                if await self._run_one(client, op):
                    done += 1
            return done

    async def _run_one(self, client: LinearClient, op: LinearOpRow) -> bool:
        """M4L final fixes (6): `_run`, with one op's own failure (an answer
        over the client's cap, an unexpected error) failing that op only,
        with a reason Switchboard wrote (never the exception's text). The
        poller's errors (auth, rate limit, outage) still propagate."""
        try:
            return await self._run(client, op)
        except (LinearAuthError, LinearRateLimited):
            raise
        except LinearUnavailable as exc:
            if not str(exc).endswith("answer was too large"):
                raise
            return self._finish(op.id, "failed", None, TOO_LARGE)
        except Exception as exc:  # the op's problem, not the poll's
            return self._finish(
                op.id, "failed", None, INTERNAL.format(type(exc).__name__)
            )

    def _stopped(self, task_id: str) -> bool:
        wf = records.workflow_for_task(self.core, task_id)
        return wf is not None and wf.status in ("cancelled", "manual")

    def _due(self) -> list[LinearOpRow]:
        rows = self.core.conn.execute(
            "SELECT * FROM linear_ops WHERE state IN ('pending', 'attempted',"
            " 'uncertain') AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
            " ORDER BY created_at, rowid LIMIT ?",
            (self.core.now(), PUMP_LIMIT),
        )
        return [_row(r) for r in rows]

    async def _run(self, client: LinearClient, op: LinearOpRow) -> bool:
        prep: _StatePrep | None = None
        # Wave-1 security ruling 1: once the delivery stopped, nothing of an
        # earlier milestone is sent any more ("building now", the move to
        # Started). A pending op was never sent: skipped without a call. An
        # op that may have been sent is still reconciled (adopted when it is
        # there), then skipped instead of sent again.
        stopped = op.milestone != "stopped" and self._stopped(op.task_id)
        if stopped and op.state == "pending":
            return self._finish(op.id, "skipped", None, STOPPED)
        try:
            if op.kind == "state":
                prep = await self._prepare_state(client, op)  # always read first
                if prep.final is not None:
                    return self._finish(op.id, *prep.final)
            elif op.state in ("attempted", "uncertain"):
                receipt = await self._reconcile(client, op)
                if receipt is not None:
                    return self._finish(
                        op.id, "succeeded", {**receipt, "adopted": True}
                    )
        except LinearRejected as exc:  # the read was refused: not an outage
            return self._finish(op.id, "failed", None, _refused(exc))
        except _BadRequest:
            return self._finish(op.id, "failed", None, BAD_REQUEST)
        # M4L final fixes (3): read again after the awaits above (the state
        # read, a reconcile): a cancel that landed meanwhile sends nothing.
        if stopped or (op.milestone != "stopped" and self._stopped(op.task_id)):
            return self._finish(op.id, "skipped", None, STOPPED)
        if op.attempts >= MAX_ATTEMPTS:
            return self._finish(
                op.id,
                "failed",
                None,
                f"gave up after {MAX_ATTEMPTS} attempts: {op.error}",
            )
        # M4S final fix A: scanned before every send, a re-send included.
        if op.kind in ("comment", "attachment") and self._leak_held(op):
            return True
        # end M4S final fix A
        if not self._attempt(op.id):  # committed before the call
            return False
        try:
            receipt = await self._dispatch(client, op, prep)
        except _BadRequest:
            return self._finish(op.id, "failed", None, BAD_REQUEST)
        except LinearUncertain as exc:
            self._later(op.id, str(exc))
            return False
        except LinearRejected as exc:
            # A refused create may be a duplicate id or URL: it is there.
            # Wave-1 security ruling 2: an id taken by someone else's comment
            # (`LinearRejected("ID_TAKEN")` from the lookup) fails visibly
            # with that code; it is never adopted.
            try:
                found = await self._reconcile(client, op)
            except LinearRejected as again:
                if again.code == "NOT_FOUND":
                    found = None
                else:
                    return self._finish(op.id, "failed", None, _refused(again))
            except _BadRequest:
                return self._finish(op.id, "failed", None, BAD_REQUEST)
            if found is not None:
                return self._finish(op.id, "succeeded", {**found, "adopted": True})
            return self._finish(op.id, "failed", None, _refused(exc))
        return self._finish(op.id, "succeeded", receipt)

    # M4S final fix A
    def _leak_held(self, op: LinearOpRow) -> bool:
        """True when the op's text has findings the operator did not allow
        for exactly this request: then it is held (never sent)."""
        scan = writeback.request_findings(op.request)
        if not scan.findings:
            return False
        digest = writeback.request_sha256(op.request)
        if (op.receipt or {}).get("exfil_allowed") == digest:
            return False
        found = exfil_scan.summary(scan)
        receipt = {
            "exfil": {
                "findings": [f.as_dict() for f in scan.findings[:20]],
                "findings_total": len(scan.findings),
                "request_sha256": digest,
            }
        }
        self._finish(op.id, "failed", receipt, HELD.format(kind=op.kind, found=found))
        self.core.record_event(
            "linear",
            op.issue_id,
            "linear.exfil_scan",
            op=op.id,
            kind=op.kind,
            milestone=op.milestone,
            findings=len(scan.findings),
            kinds=sorted({f.kind for f in scan.findings}),
        )
        if self.notify is not None:
            ident = self._identifier(op)
            text = HELD_NOTICE.format(
                ident=ident, kind=op.kind, milestone=op.milestone, found=found
            )
            with self.core.tx():
                msg = self.core._record_message_tx("core_to_user", "telegram", text)
                # Pair Task 4: a held write-back waits for the operator
                attention_store.record_tx(
                    self.core,
                    Event("gate.linear_held", f"linear_held:{op.id}", op.task_id,
                          self.core.clock()),
                    message_id=msg,
                )  # fmt: skip
                # end Pair Task 4
            try:
                self.notify(msg)
            except Exception:
                log.exception("posting the Linear hold notice %s failed", msg)
        return True

    def _identifier(self, op: LinearOpRow) -> str:
        row = self.core.conn.execute(
            "SELECT identifier FROM linear_issues WHERE issue_id = ?", (op.issue_id,)
        ).fetchone()
        return str(row["identifier"]) if row is not None else op.task_id

    # end M4S final fix A

    # --- per kind --------------------------------------------------------------

    async def _reconcile(self, client: LinearClient, op: LinearOpRow) -> dict | None:
        """The receipt of an op that is already in Linear; None when it is
        not (or for a kind with no separate reconciliation)."""
        req = op.request
        with _guard():
            if op.kind == "comment":
                cid = _req_str(req, "comment_id")
                return {"comment_id": cid} if await client.comment_exists(cid) else None
            if op.kind == "attachment":
                url = _req_str(req, "url")
                urls = await client.attachment_urls(_req_str(req, "issue_id"))
                return {"url": url} if url in urls else None
        return None

    async def _prepare_state(self, client: LinearClient, op: LinearOpRow) -> _StatePrep:
        """Read the issue's state and its team's states, then decide: skip
        (no such state, or not forward), adopt (already there) or move."""
        req = op.request
        with _guard():
            target_kind = _req_str(req, "target")
            name = _req_str(req, "state_name")
            if target_kind not in ("started", "review"):
                raise _BadRequest
            sid, stype, team_id = await client.issue_state(_req_str(req, "issue_id"))
            states = await client.team_states(team_id)
        target = next((s for s in states if s.name.casefold() == name.casefold()), None)
        if target is None:
            return _StatePrep(
                final=("skipped", None, f"no state named {name!r} in the issue's team")
            )
        if sid == target.id:
            return _StatePrep(
                final=("succeeded", {"state": target.name, "adopted": True}, None)
            )
        if not writeback.forward_target_ok(
            target_kind,  # type: ignore[arg-type]
            current_type=stype,
            current_id=sid,
            target_id=target.id,
        ):
            current = next((s.name for s in states if s.id == sid), stype)
            return _StatePrep(
                final=("skipped", None, f"the issue is already in {current}")
            )
        return _StatePrep(state_id=target.id, name=target.name)

    async def _dispatch(
        self, client: LinearClient, op: LinearOpRow, prep: _StatePrep | None
    ) -> dict:
        req = op.request
        with _guard():
            if op.kind == "comment":
                cid = await client.create_comment(
                    comment_id=_req_str(req, "comment_id"),
                    issue_id=_req_str(req, "issue_id"),
                    body=_req_str(req, "body"),
                )
                return {"comment_id": cid}
            if op.kind == "attachment":
                url = _req_str(req, "url")
                aid = await client.create_attachment(
                    issue_id=_req_str(req, "issue_id"),
                    url=url,
                    title=_req_str(req, "title"),
                    subtitle=_req_str(req, "subtitle"),
                )
                return {"attachment_id": aid, "url": url}
            if op.kind == "state" and prep is not None and prep.state_id is not None:
                st = await client.set_state(
                    issue_id=_req_str(req, "issue_id"), state_id=prep.state_id
                )
                if st.id != prep.state_id:
                    # Read again next time; never assume either way.
                    raise LinearUncertain(
                        "SbIssueUpdateState: Linear answered another state"
                    )
                return {"state": st.name, "type": st.type}
        raise _BadRequest

    # --- journal writes (compare-and-set, one transaction each) ------------------

    def _attempt(self, op_id: str) -> bool:
        with self.core.tx():
            return self._cas_tx(op_id, _LIVE, "attempted", attempt=True)

    def _later(self, op_id: str, error: str) -> None:
        """`uncertain`, due again after the op's backoff."""
        with self.core.tx():
            attempts = self._attempts(op_id)
            wait = BACKOFF_MINUTES[min(max(attempts, 1), len(BACKOFF_MINUTES)) - 1]
            at = iso(self.core.clock() + timedelta(minutes=wait))
            self._cas_tx(op_id, _LIVE, "uncertain", error=error, next_attempt_at=at)

    def _finish(
        self,
        op_id: str,
        state: str,
        receipt: dict | None = None,
        error: str | None = None,
    ) -> bool:
        with self.core.tx():
            return self._cas_tx(op_id, _LIVE, state, receipt=receipt, error=error)

    def retry(self, op_id: str, *, by: str) -> LinearOpRow:
        """The operator's retry: `failed` → `pending` with a fresh budget."""
        with self.core.tx():
            op = get_op(self.core, op_id)
            # M4S final fix A: retrying an op held for a possible leak is
            # the operator's Allow, bound to exactly the held request.
            held = (op.receipt or {}).get("exfil")
            allow: dict | None = None
            extra: dict = {"retried_by": by}
            if isinstance(held, dict) and isinstance(held.get("request_sha256"), str):
                allow = {"exfil_allowed": held["request_sha256"], "allowed_by": by}
                extra["exfil_allowed"] = True
            # end M4S final fix A
            if not self._cas_tx(
                op_id,
                ("failed",),
                "pending",
                receipt=allow,  # M4S final fix A
                reset=True,
                extra=extra,  # M4S final fix A
            ):
                raise LinearConflict(
                    f"Linear op {op_id} is {op.state}; only a failed op is retried"
                )
            # Pair Task 21: the operator answered the hold (Allow): its
            # "Waiting for you" item is over
            attention_store.close_key_tx(self.core, f"linear_held:{op_id}", "allowed")
            # end Pair Task 21
        return get_op(self.core, op_id)

    def _attempts(self, op_id: str) -> int:
        row = self.core.conn.execute(
            "SELECT attempts FROM linear_ops WHERE id = ?", (op_id,)
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def _cas_tx(
        self,
        op_id: str,
        expect: tuple[str, ...],
        to: str,
        *,
        receipt: dict | None = None,
        error: str | None = None,
        attempt: bool = False,
        next_attempt_at: str | None = None,
        reset: bool = False,
        extra: dict | None = None,
    ) -> bool:
        if to not in OP_STATES or not set(expect) <= set(OP_STATES):
            raise ValueError(f"bad Linear op transition {expect!r} -> {to!r}")
        sets, args = ["state = ?", "updated_at = ?"], [to, self.core.now()]
        if attempt:
            sets.append("attempts = attempts + 1")
        if reset:
            sets += ["attempts = 0", "next_attempt_at = NULL", "error = NULL"]
        else:
            sets.append("next_attempt_at = ?")
            args.append(next_attempt_at)
        if receipt is not None:
            sets.append("receipt_json = ?")
            args.append(json.dumps(receipt, sort_keys=True))
        if error is not None:
            sets.append("error = ?")
            args.append(error[:500])
        marks = ",".join("?" * len(expect))
        cur = self.core.conn.execute(
            f"UPDATE linear_ops SET {', '.join(sets)} WHERE id = ?"
            f" AND state IN ({marks})",
            (*args, op_id, *expect),
        )
        if cur.rowcount != 1:
            return False
        op = get_op(self.core, op_id)
        flags = {"adopted": True} if receipt and receipt.get("adopted") else {}
        self.core._event(
            "linear",
            op.issue_id,
            "linear.op",
            op=op.id,
            kind=op.kind,
            milestone=op.milestone,
            state=to,
            attempts=op.attempts,
            **flags,
            **(extra or {}),
        )
        return True


def _refused(exc: LinearRejected) -> str:
    return f"Linear refused it ({exc.code})"


def _req_str(req: dict, key: str) -> str:
    value = req.get(key)
    if not isinstance(value, str) or not value:
        raise _BadRequest
    return value


class _guard:
    """A recorded request the client refuses to send (`ValueError`: not a
    UUID, an unknown kind) is that op's problem, never the pump's."""

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind, exc, tb) -> bool:
        if kind is not None and issubclass(kind, ValueError):
            raise _BadRequest from None
        return False

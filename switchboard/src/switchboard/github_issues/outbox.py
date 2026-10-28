"""The GitHub issue outbox: one comment per milestone, exactly once (P2b Task 7).

Modelled on `linear/outbox.py` and M4's publication journal:

    pending ──► attempted ──► succeeded
                    ├──► uncertain   (sent, no definite answer; or a refusal to retry)
                    ├──► <previous state>  (a certain refusal by rate limit or auth:
                    │                       the attempt is given back, not counted)
                    ├──► failed      (gave up, a foreign marker, the issue is gone)
                    └──► skipped     (the delivery stopped before it was sent)

- **Derive**: `writeback.desired_ops` over recorded rows, inserted with
  `ON CONFLICT(op_key) DO NOTHING`; a request is fixed by its first derivation.
- **Journal first**: `attempted` (with `attempts + 1`) is committed in its own
  transaction immediately before the POST.
- **Reconcile before any retry**: an `attempted` (a crash) or `uncertain` (a
  lost answer) op first lists the issue's comments since the op was created
  (minus one minute). A comment whose LAST line is the op's marker and whose
  author is the gh login is adopted. A marker on anyone else's comment fails
  the op ("marker on a foreign comment"): exactly-once cannot be shown.
- **Rendered at send time** (ruling R2): the request holds Core's facts only;
  the default branch is read from GitHub just before the POST.
- **Bounded**: backoff 1, 2, 4, 8, 16 minutes; after the 6th attempt the op is
  `failed` and only the operator's `retry` sends it again.
- **Errors that belong to the poller** (rate limit, auth, a timeout) propagate
  out of `pump`. An op whose POST was certainly refused for rate limit or auth
  goes back to the state it had, its attempt not counted. Any other read
  trouble on an op's own target (a 404/410 is "gone", the rest counts an
  attempt and backs off) is that op's problem: the pump goes on to the next op.
- **One sender per op**: an op being run is skipped by a second outbox, and
  `attempted` is a compare-and-set on the observed state and attempts.
- **A stopped delivery** sends nothing of an earlier milestone: a pending op is
  `skipped`; one that may have been sent is reconciled, then skipped. The
  "stopped" comment is sent only when the plan comment is on GitHub.
- **Never blocks M4**: nothing here touches a workflow row.
"""

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from switchboard.config import Config
from switchboard.core.service import Core, NotFound
from switchboard.core.store import iso, new_id
from switchboard.github_issues import writeback
from switchboard.github_issues.api import IssuesApi, Uncertain
from switchboard.prwatch.gh_reads import RateLimited, ReadError
from switchboard.workflow import records

# Ops being run by some outbox in this process (a second pump skips them).
_INFLIGHT: set[str] = set()

MAX_ATTEMPTS = 6
BACKOFF_MINUTES = (1, 2, 4, 8, 16)
PUMP_LIMIT = 20
RECONCILE_LEAD = timedelta(minutes=10)  # P2b Final

OP_STATES = ("pending", "attempted", "uncertain", "succeeded", "failed", "skipped")
_LIVE = ("pending", "attempted", "uncertain")

STOPPED = "the delivery stopped before this was sent"
FOREIGN = "marker on a foreign comment"
GONE = "GitHub no longer has the issue"
REPO_GONE = "GitHub no longer has the repository"
BAD_REQUEST = "the recorded request is not usable"
INTERNAL = "Switchboard could not send it (an internal error: {})"


class GhIssueConflict(Exception):
    """An outbox action not allowed in the op's current state."""


@dataclass(frozen=True)
class _Target:
    slug: str
    number: int


def _row(r: Any) -> dict:
    return {
        "id": r["id"],
        "node_id": r["node_id"],
        "task_id": r["task_id"],
        "kind": r["kind"],
        "milestone": r["milestone"],
        "op_key": r["op_key"],
        "state": r["state"],
        "attempts": int(r["attempts"]),
        "next_attempt_at": r["next_attempt_at"],
        "request": json.loads(r["request_json"]),
        "receipt": None if r["receipt_json"] is None else json.loads(r["receipt_json"]),
        "error": r["error"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


def get_op(core: Core, op_id: str) -> dict:
    r = core.conn.execute(
        "SELECT * FROM gh_issue_ops WHERE id = ?", (op_id,)
    ).fetchone()
    if r is None:
        raise NotFound(f"no GitHub issue op {op_id}")
    return _row(r)


def ops_for_task(core: Core, task_id: str) -> list[dict]:
    """A task's ops in derivation order."""
    rows = core.conn.execute(
        "SELECT * FROM gh_issue_ops WHERE task_id = ? ORDER BY rowid", (task_id,)
    )
    return [_row(r) for r in rows]


def _utc(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


class GhIssueOutbox:
    def __init__(self, core: Core, config: Config) -> None:
        self.core = core
        self.config = config
        # One pump at a time: a second must never reconcile an op the first is
        # sending.
        self._lock = asyncio.Lock()

    @property
    def _settings(self) -> Any:
        return self.config.settings.github_issues

    # --- derivation -----------------------------------------------------------

    def derive(self) -> int:
        """Journal every op the recorded rows call for; the number inserted.
        A task whose PR comment or stop comment is journaled is finished."""
        if not self._settings.write_back:
            return 0
        n = 0
        tasks = self.core.conn.execute(
            "SELECT g.task_id, g.node_id FROM gh_issues g WHERE g.task_id IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM gh_issue_ops o WHERE o.task_id = g.task_id"
            "  AND o.milestone IN ('pr_opened', 'stopped'))"
            " ORDER BY g.first_seen_at, g.node_id"
        ).fetchall()
        # 031 Task 14: a delivery the boot retired is not written back
        from switchboard.compose.retire_deliver import is_retired

        # end 031 Task 14
        for task_id, node_id in tasks:
            if is_retired(self.core, task_id):  # 031 Task 14
                continue
            specs = writeback.desired_ops(self.core, task_id, self._settings)
            if not specs:
                continue
            with self.core.tx():
                for spec in specs:
                    n += self._insert_tx(task_id, node_id, spec)
        return n

    def _insert_tx(self, task_id: str, node_id: str, spec: writeback.OpSpec) -> int:
        op_id, now = new_id("go"), self.core.now()
        cur = self.core.conn.execute(
            "INSERT INTO gh_issue_ops (id, node_id, task_id, kind, milestone, op_key,"
            " state, attempts, request_json, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)"
            " ON CONFLICT(op_key) DO NOTHING",
            (
                op_id,
                node_id,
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
            "gh_issue",
            node_id,
            "gh_issue.op",
            op=op_id,
            kind=spec.kind,
            milestone=spec.milestone,
            state="pending",
            attempts=0,
        )
        return 1

    # --- the pump --------------------------------------------------------------

    async def pump(self, api: IssuesApi) -> int:
        """Derive, then run every due op (at most PUMP_LIMIT); the number of
        ops that reached a final state. `RateLimited`, auth, a timeout and any
        read failure that is not a 4xx on an op's own target (a 5xx, a dropped
        connection, junk, a failed `viewer_login`) propagate and leave every
        op as it was; a 4xx on an op's target is that op's problem only."""
        async with self._lock:
            if not self._settings.write_back:
                return 0
            self.derive()
            done = 0
            for op in self._due():
                if await self._run_one(api, op):
                    done += 1
            return done

    def _due(self) -> list[dict]:
        rows = self.core.conn.execute(
            "SELECT * FROM gh_issue_ops WHERE state IN ('pending', 'attempted',"
            " 'uncertain') AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
            " ORDER BY created_at, rowid LIMIT ?",
            (self.core.now(), PUMP_LIMIT),
        )
        return [_row(r) for r in rows]

    def _stopped(self, task_id: str) -> bool:
        wf = records.workflow_for_task(self.core, task_id)
        return wf is not None and wf.status in ("cancelled", "manual")

    def _target(self, node_id: str) -> _Target | None:
        r = self.core.conn.execute(
            "SELECT slug, number FROM gh_issues WHERE node_id = ?", (node_id,)
        ).fetchone()
        return None if r is None else _Target(r["slug"], int(r["number"]))

    def _plan_state(self, task_id: str) -> str | None:
        r = self.core.conn.execute(
            "SELECT state FROM gh_issue_ops WHERE task_id = ? AND milestone ="
            " 'plan_approved'",
            (task_id,),
        ).fetchone()
        return None if r is None else str(r["state"])

    async def _run_one(self, api: IssuesApi, op: dict) -> bool:
        if op["id"] in _INFLIGHT:
            return False
        _INFLIGHT.add(op["id"])
        try:
            return await self._run(api, op)
        except (RateLimited, ReadError, Uncertain):
            raise
        except Exception as exc:  # the op's problem, not the poll's
            return self._finish(
                op["id"], "failed", None, INTERNAL.format(type(exc).__name__)
            )
        finally:
            _INFLIGHT.discard(op["id"])

    def _read_trouble(self, op: dict, exc: ReadError, gone: str = GONE) -> bool:
        """A failed read on the op's own target. Only a 4xx is the op's
        problem: 404/410 ends it (`gone`), any other 4xx counts an attempt and
        backs off. Everything else (5xx, no status, exit 127, junk, timeout,
        auth) is a global condition: it leaves the pump, the op unchanged.
        Always False when it returns."""
        status = getattr(exc, "status", None)
        if exc.kind == "not_found" or status in (404, 410):
            return self._finish(op["id"], "failed", None, gone)
        if exc.kind in ("auth", "timeout") or not (
            isinstance(status, int) and 400 <= status < 500
        ):
            raise exc
        if op["attempts"] + 1 >= MAX_ATTEMPTS:
            return self._finish(
                op["id"],
                "failed",
                None,
                f"gave up after {MAX_ATTEMPTS} attempts: GitHub refused a read"
                f" ({status})",
                attempt=True,
            )
        to = "pending" if op["state"] == "pending" else "uncertain"
        self._later(op["id"], to, f"GitHub refused a read ({status})", count=True)
        return False

    async def _run(self, api: IssuesApi, op: dict) -> bool:
        stopped = op["milestone"] != "stopped" and self._stopped(op["task_id"])
        if stopped and op["state"] == "pending":
            return self._finish(op["id"], "skipped", None, STOPPED)
        target = self._target(op["node_id"])
        if target is None:
            return self._finish(op["id"], "failed", None, BAD_REQUEST)
        if op["milestone"] == "stopped":
            # GitHub is told the delivery stopped only if it was told it began.
            plan = self._plan_state(op["task_id"])
            if plan in _LIVE:
                return False  # the plan comment is still being settled
            if plan != "succeeded":
                return self._finish(op["id"], "skipped", None, STOPPED)
        if op["state"] in ("attempted", "uncertain"):
            # The gh login is not the op's target: a failure here is global.
            login = (await api.viewer_login()).casefold()
            try:
                found = await self._reconcile(api, op, target, login)
            except ReadError as exc:
                return self._read_trouble(op, exc)
            if found == "foreign":
                receipt = {"foreign_marker": True}
                return self._finish(op["id"], "failed", receipt, FOREIGN)
            if found is not None:
                return self._finish(
                    op["id"], "succeeded", {"comment_id": found, "adopted": True}
                )
        # Read again after the awaits: a cancel that landed meanwhile sends nothing.
        if stopped or (op["milestone"] != "stopped" and self._stopped(op["task_id"])):
            return self._finish(op["id"], "skipped", None, STOPPED)
        if op["attempts"] >= MAX_ATTEMPTS:
            return self._finish(
                op["id"],
                "failed",
                None,
                f"gave up after {MAX_ATTEMPTS} attempts: {op['error']}",
            )
        try:
            text = await self._render(api, op, target)
        except (KeyError, TypeError, ValueError):
            return self._finish(op["id"], "failed", None, BAD_REQUEST)
        except ReadError as exc:
            return self._read_trouble(op, exc, REPO_GONE)
        if not self._attempt(op):  # committed before the call
            return False
        try:
            posted = await api.create_comment(target.slug, target.number, text)
        except Uncertain as exc:
            self._later(op["id"], "uncertain", f"outcome unknown ({exc.args[0]})")
            return False
        except (RateLimited, ReadError) as exc:
            if isinstance(exc, RateLimited) or exc.kind == "auth":
                self._restore(op["id"], op["state"])  # not an attempt
                raise
            if exc.kind == "not_found" or getattr(exc, "status", None) == 410:
                return self._finish(op["id"], "failed", None, GONE)
            self._later(op["id"], "pending", f"GitHub refused it ({exc.kind})")
            return False
        return self._finish(op["id"], "succeeded", {"comment_id": posted.id})

    async def _render(self, api: IssuesApi, op: dict, target: _Target) -> str:
        req = op["request"]
        if not isinstance(req, dict):
            raise TypeError("request")
        default = ""
        if op["milestone"] == "pr_opened":
            default = (await api.repo_meta(target.slug)).default_branch
        return writeback.render_comment(
            op["milestone"],
            **{k: v for k, v in req.items() if k != "task_id"},
            task_id=str(req["task_id"]),
            default_branch=default,
            # P2b Final (R28): opt-in
            dashboard_url=(
                f"{self.config.settings.base_url}/app/tasks/{req['task_id']}"
                if self.config.settings.github_issues.comment_dashboard_link
                else None
            ),
            op_key=op["op_key"],
        )

    async def _reconcile(
        self, api: IssuesApi, op: dict, target: _Target, login: str
    ) -> int | str | None:
        """The id of our comment on GitHub, "foreign" when someone else's
        comment carries the marker, None when it is not there."""
        since = (_utc(op["created_at"]) - RECONCILE_LEAD).strftime("%Y-%m-%dT%H:%M:%SZ")
        allow_foreign = bool((op["receipt"] or {}).get("allow_foreign"))
        mark = writeback.marker(op["op_key"])
        foreign = False
        for c in await api.comments(target.slug, target.number, since=since):
            last = c.body.split("\n")[-1]
            if writeback.is_own_marker_line(last, op["op_key"]):
                if c.author.casefold() == login:
                    return c.id
                foreign = True
            elif mark in c.body and c.author.casefold() != login:
                foreign = True
        return "foreign" if foreign and not allow_foreign else None

    # --- the operator --------------------------------------------------------

    def retry(self, op_id: str, *, by: str) -> dict:
        """The operator's retry: `failed` → `uncertain` with a fresh budget, so
        the next pass reconciles before it sends: never sent blind."""
        with self.core.tx():
            op = get_op(self.core, op_id)
            old = op["receipt"] or {}
            receipt: dict = {"retried_by": by}
            if old.get("foreign_marker"):
                receipt["foreign_marker"] = True
            if old.get("foreign_marker") or old.get("allow_foreign"):
                receipt["allow_foreign"] = True  # the operator saw it
            # Always reconcile first: one GET finds nothing for a never-sent op.
            if not self._cas_tx(
                op_id, ("failed",), "uncertain", receipt=receipt, reset=True,
                extra={"retried_by": by},
            ):  # fmt: skip
                raise GhIssueConflict(
                    f"GitHub issue op {op_id} is {op['state']}; only a failed op"
                    " is retried"
                )
        return get_op(self.core, op_id)

    # --- journal writes (compare-and-set, one transaction each) ------------------

    def _attempt(self, op: dict) -> bool:
        """`attempted`, only if the op is still as this pump saw it (state and
        attempts): the loser of a race returns False and posts nothing."""
        with self.core.tx():
            return self._cas_tx(
                op["id"], (op["state"],), "attempted", attempt=True,
                expect_attempts=op["attempts"],
            )  # fmt: skip

    def _restore(self, op_id: str, to: str) -> None:
        """Back to the state the op had, the attempt not counted."""
        with self.core.tx():
            self.core.conn.execute(
                "UPDATE gh_issue_ops SET state = ?, updated_at = ?,"
                " attempts = MAX(attempts - 1, 0) WHERE id = ? AND state = 'attempted'",
                (to, self.core.now(), op_id),
            )

    def _later(self, op_id: str, to: str, error: str, *, count: bool = False) -> None:
        """`to` (`uncertain` or `pending`), due again after the op's backoff;
        `count` also counts an attempt (a read that failed)."""
        with self.core.tx():
            attempts = int(
                self.core.conn.execute(
                    "SELECT attempts FROM gh_issue_ops WHERE id = ?", (op_id,)
                ).fetchone()[0]
            ) + (1 if count else 0)
            wait = BACKOFF_MINUTES[min(max(attempts, 1), len(BACKOFF_MINUTES)) - 1]
            at = iso(self.core.clock() + timedelta(minutes=wait))
            self._cas_tx(
                op_id, _LIVE, to, error=error, next_attempt_at=at, attempt=count
            )

    def _finish(
        self,
        op_id: str,
        state: str,
        receipt: dict | None = None,
        error: str | None = None,
        *,
        attempt: bool = False,
    ) -> bool:
        with self.core.tx():
            return self._cas_tx(
                op_id, _LIVE, state, receipt=receipt, error=error, attempt=attempt
            )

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
        expect_attempts: int | None = None,
    ) -> bool:
        if to not in OP_STATES or not set(expect) <= set(OP_STATES):
            raise ValueError(f"bad GitHub issue op transition {expect!r} -> {to!r}")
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
        elif to == "succeeded":
            sets.append("error = NULL")  # no stale trouble on a sent comment
        marks = ",".join("?" * len(expect))
        guard = ""
        if expect_attempts is not None:
            guard = " AND attempts = ?"
        cur = self.core.conn.execute(
            f"UPDATE gh_issue_ops SET {', '.join(sets)} WHERE id = ?"
            f" AND state IN ({marks}){guard}",
            (
                *args,
                op_id,
                *expect,
                *([] if expect_attempts is None else [expect_attempts]),
            ),
        )
        if cur.rowcount != 1:
            return False
        op = get_op(self.core, op_id)
        flags = {"adopted": True} if receipt and receipt.get("adopted") else {}
        self.core._event(
            "gh_issue",
            op["node_id"],
            "gh_issue.op",
            op=op["id"],
            kind=op["kind"],
            milestone=op["milestone"],
            state=to,
            attempts=op["attempts"],
            **flags,
            **(extra or {}),
        )
        return True

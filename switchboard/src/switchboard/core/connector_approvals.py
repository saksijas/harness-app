"""Connectors Task 3: the operator's Allow/Deny of an orchestrator connector
write (plan 2026-10-20 §2.4).

The orchestrator's `can_use_tool` calls `request()` for every tool of an
allowlisted connector that `connectors.read_tools` does not call a read. It
inserts a `connector_approvals` row, posts a card (Telegram buttons
`c:<id>:allow|deny`, the dashboard's `GET /api/connector-approvals`) and waits
for the answer, at most `connectors.approval_timeout_seconds`. Only an Allow
returns True; a Deny, a timeout, a cancelled wait and any error are a no.

What is stored: the tool id, the connector, the input's sha256 and the
answer (`allowed` | `denied` | `expired`, who, through what). Never the
input: the card's summary of it is kept in memory for the pending card only
and shown through `steps.clean` (one line each, secrets redacted). Events
`connector_approval.raised|answered|expired` carry the same fields.

A wait that is cancelled (the session closed, the daemon stopping) expires
its row; a row still `pending` when the daemon starts (the process was
killed while it waited) becomes `expired` too (`expire_pending`). "Always
allow" does not exist: every write is the operator's call, every time.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from switchboard.channels.tool_text import summarize
from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id
from switchboard.steps import clean

log = logging.getLogger(__name__)

SUBJECT = "connector_approval"
RAISED = "connector_approval.raised"
ANSWERED = "connector_approval.answered"
EXPIRED = "connector_approval.expired"
STATUSES = ("pending", "allowed", "denied", "expired")
MAX_LINES = 8
SWITCHBOARD = "switchboard"  # answered_by of a timeout or a restart


class AlreadyAnswered(Exception):
    """The approval is no longer pending; the message names its status."""


@dataclass(frozen=True)
class Approval:
    id: str
    tool: str
    connector: str
    input_sha256: str
    status: str
    created_at: str
    answered_at: str | None
    answered_by: str | None
    via: str | None

    @classmethod
    def from_row(cls, row: Any) -> "Approval":
        return cls(
            id=row["id"],
            tool=row["tool"],
            connector=row["connector"],
            input_sha256=row["input_sha256"],
            status=row["status"],
            created_at=row["created_at"],
            answered_at=row["answered_at"],
            answered_by=row["answered_by"],
            via=row["via"],
        )

    def event_data(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "connector": self.connector,
            "input_sha256": self.input_sha256,
            "status": self.status,
            "via": self.via,
        }


def input_sha256(tool_input: Any) -> str:
    raw = json.dumps(tool_input, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()


def summary_lines(tool: str, tool_input: Any) -> list[str]:
    """What the card shows of the input: one cleaned line per key (secrets
    redacted), at most MAX_LINES."""
    lines = [clean(x) for x in summarize(tool, tool_input).lines]
    return [x for x in lines if x][:MAX_LINES]


Listener = Callable[[Approval, list[str]], None]


class ConnectorApprovals:
    def __init__(self, core: Core, timeout: float) -> None:
        self.core = core
        self.timeout = timeout
        # Called (never awaited, never raising into request) when a card is
        # raised: the Telegram channel posts it.
        self.on_raised: list[Listener] = []
        self._waiting: dict[str, asyncio.Future[bool]] = {}
        self._lines: dict[str, list[str]] = {}

    # --- reads ---------------------------------------------------------------

    def get(self, approval_id: str) -> Approval:
        row = self.core.conn.execute(
            "SELECT * FROM connector_approvals WHERE id = ?", (approval_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"no connector approval {approval_id}")
        return Approval.from_row(row)

    def pending(self) -> list[tuple[Approval, list[str]]]:
        """Pending approvals, oldest first, with the card's lines (empty for
        one whose wait is not in this process)."""
        rows = self.core.conn.execute(
            "SELECT * FROM connector_approvals WHERE status = 'pending'"
            " ORDER BY created_at, rowid"
        ).fetchall()
        return [
            (a, list(self._lines.get(a.id, ())))
            for a in map(Approval.from_row, rows)
        ]

    # --- writes --------------------------------------------------------------

    def _finish(self, approval_id: str, status: str, by: str, via: str) -> Approval:
        """Compare-and-set pending -> `status`, with its event; raises
        AlreadyAnswered when it was not pending."""
        with self.core.tx():
            cur = self.core.conn.execute(
                "UPDATE connector_approvals SET status = ?, answered_at = ?,"
                " answered_by = ?, via = ? WHERE id = ? AND status = 'pending'",
                (status, self.core.now(), by, via, approval_id),
            )
            row = self.core.conn.execute(
                "SELECT * FROM connector_approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                raise NotFound(f"no connector approval {approval_id}")
            got = Approval.from_row(row)
            if cur.rowcount != 1:
                raise AlreadyAnswered(
                    f"connector approval {approval_id} is {got.status}"
                )
            kind = EXPIRED if status == "expired" else ANSWERED
            self.core._event(SUBJECT, approval_id, kind, **got.event_data())
        return got

    def expire_pending(self) -> list[str]:
        """Daemon start: every pending row's wait died with the old process."""
        rows = self.core.conn.execute(
            "SELECT id FROM connector_approvals WHERE status = 'pending'"
        ).fetchall()
        out = []
        for row in rows:
            try:
                self._finish(row["id"], "expired", SWITCHBOARD, "restart")
                out.append(row["id"])
            except (AlreadyAnswered, NotFound):
                continue
        return out

    async def request(self, tool: str, tool_input: Any, connector: str) -> bool:
        """Raise a card and wait for the operator: True only on Allow."""
        approval_id = new_id("ca")
        now = self.core.now()
        digest = input_sha256(tool_input)
        with self.core.tx():
            self.core.conn.execute(
                "INSERT INTO connector_approvals (id, tool, connector, input_sha256,"
                " status, created_at) VALUES (?, ?, ?, ?, 'pending', ?)",
                (approval_id, tool, connector, digest, now),
            )
            self.core._event(
                SUBJECT, approval_id, RAISED,
                tool=tool, connector=connector, input_sha256=digest,
                status="pending", via=None,
            )  # fmt: skip
        approval = self.get(approval_id)
        lines = summary_lines(tool, tool_input)
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._waiting[approval_id] = future
        self._lines[approval_id] = lines
        for listener in self.on_raised:
            try:
                listener(approval, lines)
            except Exception:
                log.exception("could not post connector approval %s", approval_id)
        try:
            async with asyncio.timeout(self.timeout):
                return await asyncio.shield(future)
        except TimeoutError:
            try:
                self._finish(approval_id, "expired", SWITCHBOARD, "timeout")
            except (AlreadyAnswered, NotFound):
                # answered in the same instant: the answer stands
                return future.done() and not future.cancelled() and future.result()
            return False
        except asyncio.CancelledError:
            # The session or the daemon stopped waiting: no card stays open.
            # (A killed daemon leaves the row pending: expire_pending.)
            with contextlib.suppress(AlreadyAnswered, NotFound, sqlite3.Error):
                self._finish(approval_id, "expired", SWITCHBOARD, "cancelled")
            raise
        finally:
            self._waiting.pop(approval_id, None)
            self._lines.pop(approval_id, None)

    async def answer(
        self, approval_id: str, allow: bool, *, by: str, via: str
    ) -> Approval:
        """The operator's Allow or Deny. Idempotent: a second answer raises
        AlreadyAnswered and changes nothing."""
        got = self._finish(approval_id, "allowed" if allow else "denied", by, via)
        future = self._waiting.get(approval_id)
        if future is not None and not future.done():
            future.set_result(allow)
        return got

"""INFRA-599: ``hermes-orchestrator next`` -- take whatever is on offer
for one lead session in a single step.

A lead used to need several commands, plus some guessing, to act on one
offer: ``intake-fetch`` only reads assignment and instruction packets,
``packet-fetch`` only reads seat packets, a work wake has no fetch at
all, and ``intake-ack`` prints a large JSON body with no next command.
:func:`take_next` puts those owners together. It adds no reader and no
acknowledger of its own:

* **What is on offer** -- the exact lease named by ``--offer`` (the
  token the Stop hook's ``intake-poll`` printed), else this session's
  own still-unexpired lease (:meth:`LeadIntakePoll.outstanding_offer`).
  An expired lease, or none, goes through
  :meth:`LeadIntakePoll.next_offer`, the Stop hook's own offer path,
  which re-leases it through its channel and admission checks.
* **The body** -- the same rows ``intake-ack`` / ``intake-fetch`` read
  (``lead_assignments``, ``lead_terminal_wakes``, ``control_operations``
  with the ``coordinator.instruction`` result shape, ``lead_corrections``).
  A seat packet is read through :meth:`ClaudeCodeSeatAdapter.receive`,
  the ``packet-fetch`` engine.
* **The acknowledgement** -- exactly one per offer, from the owner that
  already does it. :meth:`LeadIntakePoll.acknowledge` (``intake-ack``)
  covers assignments, work, control and correction offers.
  ``ClaudeCodeSeatAdapter.receive`` covers seat packets: it settles the
  offer itself, so ``acknowledge`` is not called for them.

A composed target whose activation refuses
(``TargetActivationRefused``) unwinds inside ``acknowledge`` exactly as
it does for ``intake-ack``, so the offer stays ``offered`` under the
same token. The refusal itself names the blocker: a specific refusal
is printed verbatim, and the canonical activation's generic one carries
the first predicate ``cells._activate_issue_body`` saw fail.

A packet the dedicated channel is still delivering (``channel_in_flight``)
belongs to the channel. It is never taken here -- the fallback must not
claim what the channel owns (INFRA-291). Instead its body is shown
read-only, together with the exact channel ack.
"""

from __future__ import annotations

import json
import shlex
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from hermes_orchestrator.command_names import LEGACY_INTENT_COMMAND, render
from hermes_orchestrator.control_operations import CONTROL_READY
from hermes_orchestrator.db import Database
from hermes_orchestrator.intent_revision import (
    DECISION_RECORD_WAKE_KINDS,
    LEAD_INPUT_RECEIVED_KIND,
)
from hermes_orchestrator.issue_targeting import TargetActivationRefused
from hermes_orchestrator.lead_assignments import ASSIGNMENT_READY
from hermes_orchestrator.lead_intake import (
    CHANNEL_IN_FLIGHT_REASON,
    CORRECTION_READY,
    PACKET_READY,
    WORK_READY,
    IntakeNoOffer,
    IntakeOffer,
    IntakeRefused,
    LeadIntakePoll,
    channel_event_fallback_bound_seconds,
)

#: The one command every offer surface names (the Stop hook's block
#: reason, the lead prompt, the capability card).
NEXT_SUBCOMMAND = "next"
#: The sidecar tool that acknowledges a channel-delivered event.
CHANNEL_ACK_TOOL = "hermes_acknowledge_intake"

_KIND_LABELS = {
    ASSIGNMENT_READY: "assignment",
    WORK_READY: "work",
    CONTROL_READY: "control",
    CORRECTION_READY: "correction",
    PACKET_READY: "packet",
}


def next_command(session_id: str, offer_token: str | None = None) -> str:
    """The exact ``next`` command line for one session (and, from the
    Stop hook, its exact offer lease)."""

    if offer_token is None:
        return render(NEXT_SUBCOMMAND, "--session", session_id)
    return render(NEXT_SUBCOMMAND, "--session", session_id, "--offer", offer_token)


def offer_text(envelope: str, offer_token: str, session_id: str) -> str:
    """The Stop hook's block reason for one leased offer: the envelope,
    the offer token (the lease identity), and exactly one command, bound
    to that token."""

    return (
        f"{envelope} — Harness intake offer {offer_token}: run "
        f"`{next_command(session_id, offer_token)}` now; it reads, "
        "acknowledges and names your next step in one call."
    )


def _intent(intent: str, **fields: object) -> str:
    payload = json.dumps({"intent": intent, **fields}, separators=(",", ":"))
    return f"{LEGACY_INTENT_COMMAND} --json {shlex.quote(payload)}"


class NextRefused(Exception):
    """A typed ``next`` refusal. ``code`` is registered in
    :mod:`hermes_orchestrator.refusals`; ``clear`` is the exact command
    (or ``retry after`` text) that clears it."""

    def __init__(self, code: str, message: str, *, clear: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.clear = clear


@dataclass(frozen=True, slots=True)
class Blocker:
    """Why a composed target's activation refused, and what clears it."""

    reason: str
    detail: str
    clear: str

    def as_dict(self) -> dict[str, str]:
        return {"reason": self.reason, "detail": self.detail, "clear": self.clear}


@dataclass(frozen=True, slots=True)
class NextResult:
    """The outcome of one ``next`` call.

    ``outcome`` is one of four values:

    * ``taken`` -- the offer was read and acknowledged;
    * ``nothing`` -- nothing is on offer (or another path already
      settled or retired the offer);
    * ``waiting`` -- an offer exists but is not this path's to take
      (the channel owns it, or no channel is registered);
    * ``refused`` -- the offer was read but not acknowledged, and it
      is left pending.
    """

    outcome: str
    session: str
    next: str
    summary: str
    kind: str | None = None
    packet_id: str | None = None
    acknowledged: bool = False
    body: str | None = None
    content: Mapping[str, Any] = field(default_factory=dict)
    refused: str | None = None
    blocker: Blocker | None = None

    @property
    def exit_code(self) -> int:
        return 1 if self.outcome == "refused" else 0

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "outcome": self.outcome,
            "session": self.session,
            "kind": self.kind,
            "packet_id": self.packet_id,
            "acknowledged": self.acknowledged,
            "summary": self.summary,
            "content": dict(self.content),
            "next": self.next,
        }
        if self.body is not None:
            payload["body"] = self.body
        if self.refused is not None:
            payload["refused"] = self.refused
            payload["clear"] = (
                self.blocker.clear if self.blocker is not None else self.next
            )
        if self.blocker is not None:
            payload["blocker"] = self.blocker.as_dict()
        return payload

    def human(self) -> str:
        lines = [self.summary]
        if self.body:
            lines.append(self.body)
        if self.blocker is not None:
            lines.append(f"blocker: {self.blocker.detail}")
            lines.append(f"clear: {self.blocker.clear}")
        if self.outcome == "taken":
            lines.append("acknowledged.")
        elif self.outcome == "refused":
            lines.append("not acknowledged; the offer stays pending.")
        lines.append(f"next: {self.next}")
        return "\n".join(lines)


# -- reads ---------------------------------------------------------------


def _active_cell(database: Database, session_id: str) -> sqlite3.Row | None:
    return database.execute(
        "SELECT cell_id, project_key FROM project_cells "
        "WHERE session_id = ? AND state = 'active' "
        "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (session_id,),
    ).fetchone()


def _assignment(
    database: Database, packet_id: str, session_id: str
) -> sqlite3.Row | None:
    return database.execute(
        "SELECT a.assignment_id, a.project_key, a.issue_id, a.cell_id, "
        "a.profile_alias, a.instruction_id, a.instruction_body, "
        "a.queue_transition, a.assignment_kind, a.state, "
        "l.path AS worktree, l.branch AS branch "
        "FROM lead_assignments AS a "
        "LEFT JOIN worktree_leases AS l ON l.lease_id = a.worktree_lease_id "
        "WHERE a.assignment_id = ? AND a.session_id = ?",
        (packet_id, session_id),
    ).fetchone()


def _wake(database: Database, packet_id: str, session_id: str) -> sqlite3.Row | None:
    return database.execute(
        "SELECT issue_id, turn_key, reason, project_key, cell_id, kind "
        "FROM lead_terminal_wakes WHERE wake_id = ? AND session_id = ?",
        (packet_id, session_id),
    ).fetchone()


def _control(database: Database, packet_id: str, session_id: str) -> sqlite3.Row | None:
    return database.execute(
        "SELECT operation_id, project_key, kind, state, result_json "
        "FROM control_operations WHERE operation_id = ? AND session_id = ?",
        (packet_id, session_id),
    ).fetchone()


def _correction(database: Database, packet_id: str) -> sqlite3.Row | None:
    return database.execute(
        "SELECT correction_id, project_key, issue_id, source, state "
        "FROM lead_corrections WHERE correction_id = ?",
        (packet_id,),
    ).fetchone()


def _result(row: sqlite3.Row) -> dict[str, Any]:
    try:
        value = json.loads(str(row["result_json"] or "{}"))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


# -- rendering one offer -------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Rendered:
    kind: str
    summary: str
    next: str
    body: str | None
    content: dict[str, Any]
    issue_id: str | None = None


def _render_assignment(row: sqlite3.Row, packet_id: str) -> _Rendered:
    issue = str(row["issue_id"])
    worktree = row["worktree"]
    instruction = str(row["instruction_body"] or row["instruction_id"])
    submit = render("candidate", "submit", issue)
    where = f" in {worktree}" if worktree else ""
    return _Rendered(
        kind="assignment",
        summary=(
            f"assignment {packet_id}: {issue} ({row['queue_transition']}, "
            f"project {row['project_key']}, cell {row['cell_id']})"
        ),
        body=instruction,
        next=(
            f"begin the instruction{where} now -- launch its children there; "
            f"once the work is committed and pushed: `{submit}`"
        ),
        content={
            "assignment_id": packet_id,
            "project_key": str(row["project_key"]),
            "issue_id": issue,
            "cell_id": str(row["cell_id"]),
            "profile_alias": str(row["profile_alias"]),
            "instruction_id": str(row["instruction_id"]),
            "queue_transition": str(row["queue_transition"]),
            "assignment_kind": str(row["assignment_kind"]),
            "worktree": None if worktree is None else str(worktree),
            "branch": None if row["branch"] is None else str(row["branch"]),
        },
        issue_id=issue,
    )


def _slot_refill_packet(reason: str) -> str | None:
    marker = "launch with packet:"
    if marker not in reason:
        return None
    candidate = reason.split(marker, 1)[1].split()[0].strip(".;,")
    return candidate or None


def _render_wake(row: sqlite3.Row, packet_id: str, session_id: str) -> _Rendered:
    wake_kind = str(row["kind"])
    reason = str(row["reason"])
    content = {
        "wake_kind": wake_kind,
        "turn_key": str(row["turn_key"]),
        "reason": reason,
        "project_key": str(row["project_key"]),
        "cell_id": str(row["cell_id"]),
    }
    if wake_kind in DECISION_RECORD_WAKE_KINDS:
        # INFRA-467: a decision record carries no authority to start
        # work, so it never names its lane issue as work.
        return _Rendered(
            kind="record",
            summary=f"record {packet_id} ({wake_kind}): {reason}",
            body=None,
            next="nothing to do",
            content=content,
        )
    issue = str(row["issue_id"])
    content["issue_id"] = issue
    packet = _slot_refill_packet(reason)
    if packet is not None:
        next_step = (
            f"launch one child for packet:{packet} (name packet:{packet} in its brief)"
        )
    else:
        next_step = (
            "`"
            + render(
                "target-issue",
                issue,
                "--project",
                str(row["project_key"]),
                "--cell",
                str(row["cell_id"]),
                "--session",
                session_id,
                "--instruction",
                shlex.quote(reason),
            )
            + "`, then begin it (skip if the issue is already yours)"
        )
    return _Rendered(
        kind="work",
        summary=f"work {packet_id}: {issue} -- {reason}",
        body=None,
        next=next_step,
        content=content,
        issue_id=issue,
    )


def _render_control(row: sqlite3.Row, packet_id: str, session_id: str) -> _Rendered:
    from hermes_orchestrator.channel_hub import control_packet_summary

    kind = str(row["kind"])
    result = _result(row)
    content: dict[str, Any] = {
        "operation_kind": kind,
        "project_key": str(row["project_key"]),
    }
    body: str | None = None
    next_step = "nothing to do"
    if kind == "coordinator.instruction":
        body = str(result.get("text") or "")
        content["requester"] = result.get("requester")
        next_step = (
            "follow the instruction above as Coordinator direction inside "
            "your standing contract (it never overrides an operator security "
            "constraint)"
        )
    elif kind == LEAD_INPUT_RECEIVED_KIND:
        next_step = (
            "apply the input, then `"
            + render(
                _intent(
                    "reconcile_input",
                    operation_id=packet_id,
                    session_id=session_id,
                    disposition="<superseded|paused|cancelled|no_change|stale>",
                )
            )
            + "`"
        )
    elif (
        kind == "worktree.writer_quiesce_requested"
        and {
            "lease_id",
            "writer_generation",
        }
        <= result.keys()
    ):
        next_step = (
            "`"
            + render(
                _intent(
                    "relinquish_worktree_writer",
                    lease_id=result["lease_id"],
                    writer_generation=result["writer_generation"],
                    session_id=session_id,
                )
            )
            + "`"
        )
    else:
        selected = result.get("selected")
        entries = [
            entry
            for entry in (selected if isinstance(selected, list) else [])
            if isinstance(entry, dict)
        ]
        packets = [str(e["packet_id"]) for e in entries if e.get("packet_id")]
        issues = [
            str(e["issue_id"])
            for e in entries
            if not e.get("packet_id") and e.get("issue_id")
        ]
        hold = result.get("hold")
        if isinstance(hold, str) and hold:
            next_step = f"nothing to do: hold new children ({hold})"
        elif packets:
            next_step = "launch one child per packet: " + ", ".join(
                f"packet:{packet}" for packet in packets
            )
        elif issues:
            next_step = "; ".join(
                f"`{render('explain', 'issue', issue)}`" for issue in issues
            )
    return _Rendered(
        kind="control",
        summary=f"control {packet_id}: {control_packet_summary(kind, result)}",
        body=body,
        next=next_step,
        content=content,
    )


def _render_correction(row: sqlite3.Row | None, packet_id: str) -> _Rendered:
    issue = None if row is None else str(row["issue_id"])
    fetch = render(_intent("fetch_correction", correction_id=packet_id))
    return _Rendered(
        kind="correction",
        summary=f"correction {packet_id}" + (f" for {issue}" if issue else ""),
        body=None,
        next=(
            f"`{fetch}`, read every packet, then ack_correction with its "
            "declared_count and payload_sha256"
        ),
        content={"issue_id": issue},
        issue_id=issue,
    )


def _render(
    database: Database, kind: str, packet_id: str, session_id: str
) -> _Rendered | None:
    """The body of one offer, read from its own source ledger with the
    exact session. ``None`` when the source row is missing."""

    if kind == ASSIGNMENT_READY:
        row = _assignment(database, packet_id, session_id)
        return None if row is None else _render_assignment(row, packet_id)
    if kind == WORK_READY:
        row = _wake(database, packet_id, session_id)
        return None if row is None else _render_wake(row, packet_id, session_id)
    if kind == CONTROL_READY:
        row = _control(database, packet_id, session_id)
        return None if row is None else _render_control(row, packet_id, session_id)
    if kind == CORRECTION_READY:
        return _render_correction(_correction(database, packet_id), packet_id)
    return None


# -- activation blocker ----------------------------------------------------


def _blocker(
    database: Database,
    refused: TargetActivationRefused,
    *,
    issue_id: str | None,
    session_id: str,
    now: datetime,
    slot_limit: int,
) -> Blocker:
    """Why a composed target's activation refused, and what clears it.

    A specific ``acknowledge_target_in`` refusal (a reclaiming lease, a
    stale seat generation, a replay hold, an open account switch...) is
    reported verbatim. Only the canonical activation's generic "not
    activatable right now" refusal (:class:`cells.ActivationIneligible`)
    is mapped further, and only by the reason ``_activate_issue_body``
    itself recorded -- it re-derives nothing, so a replay (exempt from
    the system hold and graph selection) is never misreported as held.
    ``clear`` is the command that clears the blocker, else
    ``explain issue``'s own next line."""

    from hermes_orchestrator.cells import (
        EXECUTION_HELD_REASON,
        ActivationIneligible,
    )

    rerun = f"`{next_command(session_id)}`"
    explain = (
        rerun
        if issue_id is None
        else _explain_line(database, issue_id, now=now, slot_limit=slot_limit)
    )
    cause = refused.__cause__
    if not isinstance(cause, ActivationIneligible):
        return Blocker("activation_refused", str(refused), explain)
    if cause.reason.startswith(EXECUTION_HELD_REASON):
        return Blocker(
            "system_hold",
            cause.reason,
            f"operator: turn execution back on, then {rerun}",
        )
    return Blocker("activation_refused", cause.reason, explain)


def _explain_line(
    database: Database, issue_id: str, *, now: datetime, slot_limit: int
) -> str:
    from hermes_orchestrator.explain import NO_COMMAND, explain_issue

    fallback = f"`{render('explain', 'issue', issue_id)}`"
    try:
        line = explain_issue(
            database, issue_id, now=now, slot_limit=slot_limit
        ).next.line
    except Exception:
        return fallback
    if not line or line == NO_COMMAND:
        return fallback
    return line


# -- the step ------------------------------------------------------------


def take_next(
    database: Database,
    session_id: str,
    *,
    poll: LeadIntakePoll,
    now: Callable[[], datetime],
    slot_limit: Callable[[str], int],
    offer_token: str | None = None,
) -> NextResult:
    """Read and acknowledge whatever is on offer for ``session_id``.

    ``offer_token`` (the Stop hook's ``--offer``) binds the call to that
    exact lease. Raises :class:`NextRefused` before any write when the
    session is not an active lead session, or when ``offer_token`` names
    no lease this session still holds."""

    cell = _active_cell(database, session_id)
    if cell is None:
        # A non-lead seat (a reviewer seat's pane echo) has no cell and
        # no intake lease: its offer is a published seat packet
        # addressed to this exact session, which ``packet-fetch``'s own
        # engine reads and acknowledges.
        packet = database.execute(
            "SELECT packet_id FROM seat_packets "
            "WHERE session_id = ? AND state = 'published' "
            "ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (session_id,),
        ).fetchone()
        if packet is not None and offer_token is None:
            return _take_seat_packet(database, session_id, str(packet["packet_id"]))
        if (
            offer_token is None
            and database.execute(
                "SELECT 1 FROM seat_packets WHERE session_id = ? LIMIT 1",
                (session_id,),
            ).fetchone()
            is not None
        ):
            return _nothing(session_id)
        raise NextRefused(
            "next_session_unbound",
            f"session {session_id} is not the active session of any lead "
            "cell, so nothing is offered to it; nothing changed",
            clear=render(NEXT_SUBCOMMAND, "--session", "<your own session id>"),
        )
    offer = poll.outstanding_offer(session_id, offer_token=offer_token)
    if offer is None and offer_token is not None:
        raise NextRefused(
            "next_offer_mismatch",
            f"offer {offer_token} is not a lease session {session_id} still "
            "holds (already taken, re-leased or retired); nothing changed",
            clear=render(NEXT_SUBCOMMAND, "--session", session_id),
        )
    if offer is None:
        taken = poll.next_offer(session_id)
        if taken is None:
            return _nothing(session_id)
        if isinstance(taken, IntakeNoOffer):
            return _waiting(
                database, session_id, str(cell["project_key"]), taken, now=now()
            )
        offer = taken
    return _take(database, session_id, offer, poll=poll, now=now, slot_limit=slot_limit)


def _nothing(session_id: str, summary: str | None = None) -> NextResult:
    return NextResult(
        outcome="nothing",
        session=session_id,
        summary=summary or "nothing is on offer for this session",
        next="nothing to do",
    )


def _delivery_state(database: Database, offer: IntakeOffer, session_id: str) -> str:
    row = database.execute(
        "SELECT state FROM lead_intake_deliveries "
        "WHERE kind = ? AND packet_id = ? AND session_id = ?",
        (offer.kind, offer.packet_id, session_id),
    ).fetchone()
    return "" if row is None else str(row["state"])


def _take(
    database: Database,
    session_id: str,
    offer: IntakeOffer,
    *,
    poll: LeadIntakePoll,
    now: Callable[[], datetime],
    slot_limit: Callable[[str], int],
) -> NextResult:
    label = _KIND_LABELS.get(offer.kind, offer.kind)
    if offer.kind == PACKET_READY:
        return _take_seat_packet(database, session_id, offer.packet_id)
    rendered = _render(database, offer.kind, offer.packet_id, session_id)
    try:
        accepted = poll.acknowledge(
            session_id=session_id,
            packet_id=offer.packet_id,
            offer_token=offer.offer_token,
        )
    except TargetActivationRefused as refused:
        if _delivery_state(database, offer, session_id) == "superseded":
            # ``acknowledge`` retired the offer: its issue has settled.
            return _nothing(
                session_id, f"{label} {offer.packet_id}: retired ({refused})"
            )
        project = "" if rendered is None else str(rendered.content["project_key"])
        blocker = _blocker(
            database,
            refused,
            issue_id=None if rendered is None else rendered.issue_id,
            session_id=session_id,
            now=now(),
            slot_limit=slot_limit(project),
        )
        return NextResult(
            outcome="refused",
            session=session_id,
            kind=label,
            packet_id=offer.packet_id,
            summary=(
                (
                    rendered.summary
                    if rendered is not None
                    else f"{label} {offer.packet_id}"
                )
                + " -- target activation refused"
            ),
            body=None,
            content={} if rendered is None else rendered.content,
            next=blocker.clear,
            refused="offer_activation_refused",
            blocker=blocker,
        )
    except IntakeRefused as refused:
        if _delivery_state(database, offer, session_id) == "superseded":
            return _nothing(
                session_id, f"{label} {offer.packet_id}: retired ({refused})"
            )
        return NextResult(
            outcome="refused",
            session=session_id,
            kind=label,
            packet_id=offer.packet_id,
            summary=f"{label} {offer.packet_id}: {refused}",
            next=(
                "retry after the operator supersedes the held assignment; "
                f"then `{next_command(session_id)}`"
            ),
            refused="offer_held",
        )
    if not accepted:
        # Another path (a channel ack, an ``intake-ack``, a re-lease)
        # settled or took the offer first: nothing was acknowledged
        # twice, and there is nothing for this call to do.
        state = _delivery_state(database, offer, session_id)
        if state == "offered":
            return NextResult(
                outcome="nothing",
                session=session_id,
                kind=label,
                packet_id=offer.packet_id,
                summary=f"{label} {offer.packet_id}: re-leased by another poll",
                next=f"`{next_command(session_id)}`",
            )
        return _nothing(
            session_id,
            f"{label} {offer.packet_id}: "
            + ("retired" if state == "superseded" else "already acknowledged"),
        )
    if rendered is None:
        return NextResult(
            outcome="taken",
            session=session_id,
            kind=label,
            packet_id=offer.packet_id,
            acknowledged=True,
            summary=f"{label} {offer.packet_id}: acknowledged (no source row)",
            next="nothing to do",
        )
    return NextResult(
        outcome="taken",
        session=session_id,
        kind=rendered.kind,
        packet_id=offer.packet_id,
        acknowledged=True,
        summary=rendered.summary,
        body=rendered.body,
        content=rendered.content,
        next=rendered.next,
    )


def _take_seat_packet(
    database: Database, session_id: str, packet_id: str
) -> NextResult:
    """A seat packet is read AND acknowledged by the ``packet-fetch``
    engine itself -- ``receive`` settles its offer and channel event --
    so no second acknowledgement is recorded here."""

    from hermes_orchestrator.claude_seat_adapter import (
        ClaudeCodeSeatAdapter,
        SeatAdapterRefused,
    )
    from hermes_orchestrator.events import EventStore

    try:
        receipt = ClaudeCodeSeatAdapter(database, EventStore(database)).receive(
            session_id, packet_id
        )
    except SeatAdapterRefused as error:
        return NextResult(
            outcome="refused",
            session=session_id,
            kind="packet",
            packet_id=packet_id,
            summary=f"packet {packet_id}: packet-fetch refused: {error.reason}",
            next=render("explain", "stuck"),
            refused=str(error.reason),
        )
    return NextResult(
        outcome="taken",
        session=session_id,
        kind="packet",
        packet_id=packet_id,
        acknowledged=True,
        summary=f"packet {packet_id}: received",
        body=receipt.body,
        content={
            "input_digest": receipt.admission.input_digest,
            "receipt_id": receipt.admission.receipt_id,
        },
        next="act on the packet above",
    )


def _waiting(
    database: Database,
    session_id: str,
    project_key: str,
    no_offer: IntakeNoOffer,
    *,
    now: datetime,
) -> NextResult:
    if no_offer.reason != CHANNEL_IN_FLIGHT_REASON:
        from hermes_orchestrator.channel_restore import restore_channel_command

        recover = " ".join(restore_channel_command(project_key, session_id))
        return NextResult(
            outcome="waiting",
            session=session_id,
            summary=(
                f"{no_offer.pending_count} packet(s) pending, held back: "
                f"{no_offer.reason} (close reason {no_offer.close_reason})"
            ),
            next=f"`{recover}`, then `{next_command(session_id)}`",
            content={"reason": no_offer.reason, "pending": no_offer.pending_count},
        )
    # Only an event the channel still owns: the SAME staleness bound
    # ``LeadIntakePoll._channel_event_in_flight`` applies.
    fresh_after = now - timedelta(seconds=channel_event_fallback_bound_seconds())
    event = next(
        (
            row
            for row in database.execute(
                "SELECT event_id, kind, packet_id, published_at "
                "FROM channel_events "
                "WHERE session_id = ? AND state = 'published' "
                "AND published_at IS NOT NULL "
                "ORDER BY published_at ASC, rowid ASC",
                (session_id,),
            ).fetchall()
            if _parsed(row["published_at"]) is not None
            and _parsed(row["published_at"]) > fresh_after
        ),
        None,
    )
    if event is None:  # settled between the poll and this read
        return _nothing(session_id)
    kind = str(event["kind"])
    packet_id = str(event["packet_id"])
    if kind == PACKET_READY:
        # ``receive`` is the channel's own acknowledger for a seat packet.
        return _take_seat_packet(database, session_id, packet_id)
    rendered = _render(database, kind, packet_id, session_id)
    ack = json.dumps(
        {"packet_id": packet_id, "event_id": str(event["event_id"])},
        separators=(",", ":"),
    )
    label = _KIND_LABELS.get(kind, kind)
    after = "" if rendered is None else f"; after that: {rendered.next}"
    return NextResult(
        outcome="waiting",
        session=session_id,
        kind=label if rendered is None else rendered.kind,
        packet_id=packet_id,
        summary=(
            (rendered.summary if rendered is not None else f"{label} {packet_id}")
            + " -- delivered over the channel, which owns its acknowledgement"
        ),
        body=None if rendered is None else rendered.body,
        content={} if rendered is None else rendered.content,
        next=f"call the channel tool {CHANNEL_ACK_TOOL} {ack}{after}",
    )


def _parsed(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None

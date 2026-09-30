"""INFRA-297: durably hold, then correct, one stale assignment packet.

``issue_targeting.compose_issue_target`` is the ordinary target
operation: it returns an EXISTING published packet idempotently and
can never change its immutable instruction body. When a published
packet's instruction text is later found to be wrong (a policy that
has since been corrected, an operator relay error), the ordinary
route cannot fix it -- and the packet must not be replayed or
acknowledged with stale instructions in the meantime.

This module is the first-class remedy for exactly that: a durable
replay hold (:class:`AssignmentReplayHolds`) that keeps the channel
hub and intake from ever surfacing the stale packet again, and a
single atomic transition (:func:`supersede_with_corrected_
instruction`) that supersedes the held packet and publishes a fresh
epoch with the corrected instruction -- preserving every other
identity field (project, issue, cell, session, profile, role
package, seat generation, and work claim) exactly as they were.

INFRA-327 (Sol correction 07bc9554 C04): the successor's
``instruction_provenance`` is never derived from the corrected text's
shape -- a human-authored correction is recorded only when it is
authorized by one of two trusted origin boundaries, and only when
that origin's own authenticated content matches the exact corrected
text being published:

* an approved ``operator_decisions`` row (the one authenticated-human
  decision record this codebase durably holds) naming the packet's
  exact project, cell, and issue, raised for the packet's own
  session (owner scope -- a decision raised for another session never
  transfers; a rotated seat must re-raise the decision under its own
  session id), whose approved ``answer`` or ``choice`` equals the
  corrected instruction text, or whose ``receipt_sha256`` equals the
  corrected instruction's own SHA-256. Naming the right project and
  cell is never enough by itself: an approval of an unrelated choice
  (e.g. "Use Python for this issue") never authorizes arbitrary
  replacement text just because it was raised in the same place --
  the approved DECISION TEXT itself is the authenticated human
  instruction.
* a ``lead_prompt.submitted`` event -- the native runtime's own
  ``UserPromptSubmit`` boundary (``native_intent.py``) -- read from
  the packet's own session's pane, whose recorded ``prompt_sha256``
  equals the corrected instruction's own SHA-256. The NATIVE PROMPT
  DIGEST itself is the authenticated human instruction.

Sol correction 86cf9b6c (packet C04) closes the residual gap: content
BINDING, not just identity membership, is what earns ``human``. A
CLI-typed correction naming neither an ``operator_decision_id`` nor a
``native_input_event_id`` carries no authenticated origin and is
published ``unknown``. Naming both at once is refused outright (an
ambiguous origin authenticates nothing). Either origin may authorize
at most one supersede: an ``operator_decision_id`` or
``native_input_event_id`` that has already authorized a prior
``assignment.superseded_with_correction`` is refused, not reused.
Any failure of these predicates -- missing row, wrong status, wrong
project/cell/issue/session, mismatched content, or reuse -- refuses
the whole supersede with ``PROVENANCE_UNVERIFIED`` and zero writes,
rather than ever guessing ``human`` from the operator's replacement
text.

Sol correction 393f72d5 closes two further gaps found in the native
correction path:

* C04 (freshness, packet 2): naming a real, matching, unconsumed
  origin was never enough on its own -- that origin also has to be
  the NEWEST human input, or an operator correction raised before a
  later human instruction was already applied could replay and
  silently reinstate itself as the controlling epoch. A given
  ``native_input_event_id`` must be the newest ``lead_prompt.
  submitted`` event for the packet's own session (any later one
  refuses ``PROVENANCE_STALE``); a given ``operator_decision_id``
  must have been applied at or after the packet's own ``created_at``
  (an approval that predates the very epoch it claims to correct
  refuses ``PROVENANCE_STALE`` too). Both checks run inside the same
  transaction as the successor publication, before any write.
* C05-B (packet 3): the advertised correction path requires a
  ``published`` packet, but a normal RUNNING assignment is already
  ``acknowledged`` -- so an in-flight directive could never be
  corrected through this route at all. An ``acknowledged`` packet may
  now also be superseded, but ONLY when an authenticated origin
  (``operator_decision_id`` or ``native_input_event_id``) is given;
  naming neither refuses ``NOT_PUBLISHED`` exactly as before ("a
  running directive is never replaced by an unauthenticated
  correction"). There is no replay hold to require or release for an
  acknowledged packet -- the hold checks and hold-release step are
  skipped entirely -- but every other predicate (identity re-proof,
  freshness, content binding, single use) runs unchanged, and the CAS
  itself runs through :meth:`LeadAssignments.supersede_acknowledged_in`
  rather than :meth:`~LeadAssignments.supersede_published_in`. Nothing
  in ``lead_children``, ``work_claims``, or ``worktree_leases`` is
  touched by this transition -- the in-flight and completed effect
  identities a running assignment has already accrued survive the
  correction untouched.

INFRA-348 adds a THIRD, mutually exclusive origin -- ``graph_binding_
revision`` -- for a delegated coordinator refreshing the brief of an
already-authorized, already-ACTIVE (acknowledged) assignment through
this same composition, never a new authentication framework: the
issue's own ``work_node_bindings`` row (``execution_node ==
"issue:<issue_id>"``, project-scoped) must exist and its ``revision``
must equal the given value, read on THIS transaction -- a mismatch
refuses ``SCOPE_STALE``, a missing binding refuses ``SCOPE_UNBOUND``.
Resolution goes through :func:`~hermes_orchestrator.graph_lifecycle.
current_issue_binding_in`, the SAME scope authority
``graph_lifecycle.observe_binding`` applies elsewhere: more than one
candidate binding row refuses ``SCOPE_AMBIGUOUS`` (never lets
``fetchone`` pick an arbitrary authority) and an unparsable binding
refuses ``SCOPE_MALFORMED``. Even a revision match is not itself
authority -- the binding's own stored ``scope_hash`` must still equal
:func:`~hermes_orchestrator.graph_lifecycle.scope_hash` of the bound
work node's CURRENT fields (deliverable, claims, authorized, optional,
owner_role, linked issue); any drift there -- the node changed
underneath the still-current revision -- refuses ``SCOPE_STALE`` too,
before the assignment CAS and with zero writes. That durable renewed
binding (``work-graph bind`` at an expected
revision, INFRA-336's supported coordinator operation) is itself the
authorizing act. The successor is published with
``instruction_provenance = "coordinator"`` -- text authored by the
delegated coordinator, bound to the graph binding revision and to the
brief's own SHA-256, and never conflated with ``"human"``. Freshness
reuses :func:`~hermes_orchestrator.intent_revision.newer_human_origins`
unchanged through :func:`_require_controlling_origin`: any authenticated
HUMAN origin (native prompt or approved decision) newer than the graph
binding's own ``updated_at`` refuses ``PROVENANCE_STALE`` -- a later
human directive is never overwritten by an older coordinator brief.
Idempotency: replaying the EXACT revision and brief against the
ORIGINAL assignment id returns the same successor through the step-1
check below with zero writes; replaying against the CURRENT packet
when it is ITSELF a coordinator successor published at the same
revision with the same brief also returns it unchanged with zero
writes, while the same revision with a DIFFERENT brief refuses
``SCOPE_STALE`` (a successor is immutable -- a new brief needs a new
revision). Sol correction 3bf22222 (packet 1): the step-1 check is
bound to the establishing event's own ``graph_binding_revision`` and
``brief_sha256`` for a coordinator-origin call (one itself naming
``graph_binding_revision``) -- naming the ORIGINAL assignment with a
STALE revision or a DIFFERENT brief refuses ``SCOPE_STALE`` with zero
writes even though the caller names the original assignment id;
non-coordinator (human-origin or origin-less) replay is unchanged. A
successful ``SupersedeOutcome`` -- from either idempotent path -- always
carries the DURABLE establishing ``graph_binding_revision`` and
``brief_sha256`` (``None`` when the establishing origin was not
``coordinator``), never the request's own (possibly stale or
unverified) values. A durable system hold or project pause refuses
``SYSTEM_HELD`` / ``PROJECT_PAUSED`` with zero writes, for every origin
alike. This module never touches cmux -- it accepts no cmux
collaborator and never reads or clears a pane.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.graph_lifecycle import current_issue_binding_in
from hermes_orchestrator.intent_revision import (
    HumanOrigin,
    directive_origin,
    newer_human_origins,
)
from hermes_orchestrator.lead_assignments import LeadAssignment, LeadAssignments
from hermes_orchestrator.system_winddown import execution_allowed, system_hold
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    canonical_writer_role,
)

#: The ``project_cells.state`` values every other durable predicate in
#: this codebase treats as "the cell is live" (``cells.py``,
#: ``work_context.py``, ``queue.py``, and friends all repeat this
#: exact set) -- never a second, looser definition here.
_LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")


class SupersedeRefused(Exception):
    """A hold or supersede attempt failed a durable predicate.

    Raised before any durable write in the refusing call; the caller's
    transaction rolls back with zero effect.
    """

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class HoldRecord:
    """One durable ``assignment_replay_holds`` row."""

    assignment_id: str
    project_key: str
    issue_id: str
    session_id: str
    reason: str
    held_at: str
    released_at: str | None
    release_reason: str | None
    successor_assignment_id: str | None

    @property
    def released(self) -> bool:
        return self.released_at is not None


@dataclass(frozen=True, slots=True)
class SupersedeOutcome:
    """The result of one :func:`supersede_with_corrected_instruction` call."""

    kind: str  # "superseded" | "already_superseded"
    prior_assignment_id: str
    successor_assignment_id: str | None
    # INFRA-348 (Sol correction 3bf22222 packet 1): the DURABLE
    # establishing event's own graph_binding_revision and brief_sha256
    # -- present only when the successor (fresh or replayed) was
    # established with ``instruction_provenance == "coordinator"``, and
    # always read from the durable event/successor, never echoed from
    # unverified caller-supplied replay arguments. ``None`` for every
    # other origin.
    graph_binding_revision: int | None = None
    brief_sha256: str | None = None


def _hold_record(row: sqlite3.Row) -> HoldRecord:
    return HoldRecord(
        assignment_id=str(row["assignment_id"]),
        project_key=str(row["project_key"]),
        issue_id=str(row["issue_id"]),
        session_id=str(row["session_id"]),
        reason=str(row["reason"]),
        held_at=str(row["held_at"]),
        released_at=(None if row["released_at"] is None else str(row["released_at"])),
        release_reason=(
            None if row["release_reason"] is None else str(row["release_reason"])
        ),
        successor_assignment_id=(
            None
            if row["successor_assignment_id"] is None
            else str(row["successor_assignment_id"])
        ),
    )


class AssignmentReplayHolds:
    """Durable replay holds on exact published assignment packets."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._now = now or (lambda: datetime.now(UTC))

    def hold(self, *, assignment_id: str, session_id: str, reason: str) -> HoldRecord:
        """Place a durable replay hold on one published packet.

        Idempotent: an existing unreleased hold on this exact packet
        is returned unchanged, with zero additional writes. A
        previously released hold refuses ``ALREADY_RELEASED`` -- a
        hold is never re-armed once its supersede transition has run.
        Every refusal is a :class:`SupersedeRefused` with zero writes.
        """

        with self._database.transaction() as connection:
            packet = connection.execute(
                "SELECT project_key, issue_id, session_id, state "
                "FROM lead_assignments WHERE assignment_id = ?",
                (assignment_id,),
            ).fetchone()
            if packet is None:
                raise SupersedeRefused(
                    "NOT_PUBLISHED", f"no assignment {assignment_id!r}"
                )
            existing = connection.execute(
                "SELECT * FROM assignment_replay_holds WHERE assignment_id = ?",
                (assignment_id,),
            ).fetchone()
            if existing is not None:
                if existing["released_at"] is not None:
                    raise SupersedeRefused(
                        "ALREADY_RELEASED",
                        f"hold on {assignment_id!r} was already released",
                    )
                return _hold_record(existing)
            if str(packet["state"]) != "published":
                raise SupersedeRefused(
                    "NOT_PUBLISHED",
                    f"assignment {assignment_id!r} is {packet['state']!r}, "
                    "not published",
                )
            if str(packet["session_id"]) != session_id:
                raise SupersedeRefused(
                    "SESSION_MISMATCH",
                    f"assignment {assignment_id!r} is bound to "
                    f"{packet['session_id']!r}, not {session_id!r}",
                )
            stamp = self._now().isoformat()
            connection.execute(
                "INSERT INTO assignment_replay_holds("
                "assignment_id, project_key, issue_id, session_id, reason, "
                "held_at, released_at, release_reason, "
                "successor_assignment_id) "
                "VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL)",
                (
                    assignment_id,
                    str(packet["project_key"]),
                    str(packet["issue_id"]),
                    session_id,
                    reason,
                    stamp,
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="assignment.replay_held",
                    aggregate_type="lead_assignment",
                    aggregate_id=assignment_id,
                    payload={
                        "issue_id": str(packet["issue_id"]),
                        "session_id": session_id,
                        "reason": reason,
                    },
                ),
            )
            row = connection.execute(
                "SELECT * FROM assignment_replay_holds WHERE assignment_id = ?",
                (assignment_id,),
            ).fetchone()
            return _hold_record(row)

    def get(self, assignment_id: str) -> HoldRecord:
        row = self._database.execute(
            "SELECT * FROM assignment_replay_holds WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
        if row is None:
            raise KeyError(assignment_id)
        return _hold_record(row)


def _require_controlling_origin(
    connection: sqlite3.Connection,
    *,
    proposed: HumanOrigin,
    packet_id: str,
    project_key: str,
    cell_id: str,
    session_id: str,
) -> None:
    """Sol correction dac20966: the proposed origin must be the CONTROLLING
    human revision for the seat on the one shared axis -- newer than (or
    the very origin of) the directive the packet was established from,
    and not older than any other authenticated human origin the seat has
    received, whether a native prompt or an approved decision. Comparing
    each stream only against itself let an old native prompt overwrite a
    directive a later approved decision had established; this closes it,
    in the successor's own transaction, with zero writes on refusal."""

    established = directive_origin(connection, packet_id)
    if (
        established is not None
        and established.identity != proposed.identity
        and proposed.key() < established.key()
    ):
        raise SupersedeRefused(
            "PROVENANCE_STALE",
            f"{proposed.kind} origin {proposed.identity!r} ({proposed.at}) is "
            f"older than the {established.kind} origin "
            f"{established.identity!r} ({established.at}) that established "
            "the current directive -- an older instruction never replaces a "
            "newer human directive",
        )
    newer = newer_human_origins(
        connection,
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        than=proposed,
    )
    if newer:
        latest = newer[-1]
        raise SupersedeRefused(
            "PROVENANCE_STALE",
            f"{proposed.kind} origin {proposed.identity!r} ({proposed.at}) is "
            f"not the latest human origin for this seat -- {latest.kind} "
            f"{latest.identity!r} ({latest.at}) is newer",
        )


def _identity_drift(field: str, detail: str) -> SupersedeRefused:
    return SupersedeRefused(f"IDENTITY_DRIFT:{field}", detail)


def supersede_with_corrected_instruction(
    database: Database,
    *,
    events: EventStore,
    assignments: LeadAssignments,
    assignment_id: str,
    session_id: str,
    instruction: str,
    reason: str,
    now: Callable[[], datetime] | None = None,
    operator_decision_id: str | None = None,
    native_input_event_id: str | None = None,
    graph_binding_revision: int | None = None,
) -> SupersedeOutcome:
    """Atomically supersede one held OR running packet with a corrected epoch.

    Exactly one ``BEGIN IMMEDIATE`` transaction:

    1. An already-completed prior supersede of this exact
       ``assignment_id`` is detected FIRST -- a repeat call, even
       naming a different instruction, is a no-op: the successor is
       immutable. Detection is durable and deterministic for both the
       ``published`` (hold-based) and ``acknowledged`` (hold-less)
       paths alike: it reads the most recent
       ``assignment.superseded_with_correction`` event journaled
       against this ``assignment_id`` -- there is no replay hold row
       for the acknowledged path, so the hold table is never
       consulted for this check. If none names a
       ``successor_assignment_id``, this step does nothing. If one
       does: for a call that itself names a ``graph_binding_revision``
       (a coordinator-origin call), the ESTABLISHING event's own
       ``origin_kind``, ``graph_binding_revision``, and
       ``brief_sha256`` must equal ``"coordinator"``, the requested
       revision, and ``sha256(instruction.encode()).hexdigest()``
       respectively -- naming the ORIGINAL assignment with a stale
       revision or a different brief refuses ``SCOPE_STALE`` with zero
       writes even though the caller names the original assignment;
       an exact match returns ``already_superseded`` with zero writes.
       A call naming no ``graph_binding_revision`` (human-origin or
       origin-less replay) is UNCHANGED: it returns
       ``already_superseded`` with zero writes unconditionally. Either
       way, the returned :class:`SupersedeOutcome` carries the
       DURABLE establishing ``graph_binding_revision`` and
       ``brief_sha256`` (``None`` unless that establishing origin was
       itself ``"coordinator"``) -- never values taken from this
       call's own arguments.
    2. The exact packet is re-read and must be ``published`` or
       ``acknowledged`` and bound to ``session_id``
       (``NOT_PUBLISHED`` / ``SESSION_MISMATCH``). Any other state
       refuses ``NOT_PUBLISHED``.
    3. Branch on the packet's state:

       * ``published``: an unreleased hold must already exist for it
         (``NOT_HELD`` -- the operator holds first; this transition
         never holds for itself), and the hold itself must name the
         exact same project/issue/session as the packet
         (``IDENTITY_DRIFT:hold``) -- it is the durable proof this
         transition is authorized against, so it is re-proven just
         like every other identity below.
       * ``acknowledged`` (INFRA-327, Sol correction 393f72d5 C05-B;
         extended by INFRA-348): allowed ONLY when an authenticated
         origin is given (``operator_decision_id``,
         ``native_input_event_id``, or ``graph_binding_revision``);
         naming none of the three refuses ``NOT_PUBLISHED`` -- "a
         running directive is never replaced by an unauthenticated
         correction". There is no hold to require or release: the
         ``NOT_HELD`` check, the ``IDENTITY_DRIFT:hold`` check, and
         the hold-release step are all skipped for this path.
    4. Every identity the packet carries is re-proven live on THIS
       connection, using the authoritative relationships, not a copy
       cached anywhere else: the cell (live state, exact session,
       project, and profile), its exactly-one active worker binding
       (exact session, profile, and generation), the seat's package
       snapshot at that exact generation (a current-era packet always
       carries a ``package_hash`` -- ``NULL`` refuses), the active
       development work claim naming the same cell, project, and issue
       (``NULL`` ``work_claim_id`` refuses), and the un-reclaimed,
       uncleaned, Fable-written worktree lease naming the same project
       and issue (``NULL`` ``worktree_lease_id`` refuses). Any mismatch
       is ``IDENTITY_DRIFT:<field>``. This re-proof runs unchanged for
       both the ``published`` and ``acknowledged`` paths. INFRA-348:
       immediately after, a durable system hold or project pause
       refuses ``SYSTEM_HELD`` / ``PROJECT_PAUSED`` with zero writes --
       the same ``execution_allowed`` / ``project_pauses`` predicate
       the targeting path reads, for every origin alike.
    5. ``instruction_provenance`` (INFRA-327, Sol correction C04,
       tightened by Sol correction 86cf9b6c packet C04; extended by
       INFRA-348) is derived from a trusted origin boundary, never
       from the instruction's text shape -- and project/cell/issue
       membership alone never authorizes arbitrary replacement text.
       At most one of ``operator_decision_id``,
       ``native_input_event_id``, and ``graph_binding_revision`` may
       be given; more than one together refuses
       ``PROVENANCE_UNVERIFIED`` (an ambiguous origin authenticates
       nothing). None given carries no authenticated origin and is
       published ``unknown`` -- refused outright for an
       ``acknowledged`` packet at step 3 above.

       A given ``operator_decision_id`` is read from
       ``operator_decisions`` on THIS connection and must be
       ``status = 'approved'``, name this exact packet's
       ``project_key``, ``cell_id``, and ``issue_id``, and be raised
       for this packet's own ``session_id`` (owner scope -- a
       decision raised for another session never transfers; a
       rotated seat must re-raise the decision under its own session
       id). CONTENT BINDING then requires ``instruction.strip()`` to
       equal the decision's ``answer.strip()`` or ``choice.strip()``,
       or the decision's ``receipt_sha256`` to equal
       ``sha256(instruction.encode()).hexdigest()`` -- the approved
       DECISION TEXT itself is the authenticated human instruction, so
       a generic or unrelated approved decision never authorizes
       unrelated text. FRESHNESS (INFRA-327, Sol correction 393f72d5
       C04, packet 2) then requires the decision's ``applied_at`` to
       be non-NULL and not older than this packet's own ``created_at``
       -- an approval applied before the current epoch existed never
       corrects it, and refuses ``PROVENANCE_STALE``. The decision
       must also not already have authorized a prior supersede (the
       events journal is checked for an
       ``assignment.superseded_with_correction`` payload naming this
       exact ``operator_decision_id`` -- each approved decision
       authorizes at most one supersede).

       A given ``native_input_event_id`` is read from ``events`` on
       THIS connection and must be an ``event_type =
       'lead_prompt.submitted'`` row whose ``aggregate_id`` equals
       this packet's own ``session_id`` (the seat's own pane) and
       whose payload ``prompt_sha256`` equals
       ``sha256(instruction.encode()).hexdigest()`` -- the NATIVE
       PROMPT DIGEST itself is the authenticated human instruction.
       FRESHNESS (Sol correction 393f72d5 C04, packet 2) then requires
       this event to be the NEWEST ``lead_prompt.submitted`` event for
       this exact session -- any such event with a higher ``sequence``
       means a newer human instruction has since arrived, and refuses
       ``PROVENANCE_STALE`` (an older input must never replace a
       successor already established from newer input). It must
       likewise not already have authorized a prior supersede.

       A given ``graph_binding_revision`` (INFRA-348, tightened by Sol
       correction e9e57fda packet 1) is the delegated coordinator's own
       authorizing act, resolved through
       :func:`~hermes_orchestrator.graph_lifecycle.current_issue_binding_in`
       -- never a bare ``fetchone`` on execution_node and revision
       alone: the issue's ``work_node_bindings`` row (``execution_node
       == "issue:<issue_id>"``, joined project-scoped through
       ``work_nodes``) must exist -- ``SCOPE_UNBOUND`` when it does
       not, ``SCOPE_AMBIGUOUS`` when more than one candidate row
       matches, ``SCOPE_MALFORMED`` when its ``completion_json`` will
       not parse -- and its ``revision`` must equal the given value on
       THIS connection -- ``SCOPE_STALE`` on a mismatch. Even a
       matching revision is not itself authority: the binding's own
       stored ``scope_hash`` must still equal the bound work node's
       CURRENT ``scope_hash`` (deliverable, claims, authorized,
       optional, owner_role, linked issue) -- a node whose deliverable,
       claims, authorization, owner, or linked issue drifted after this
       revision was minted refuses ``SCOPE_STALE`` too, the exact same
       "scope changed; explicit binding renewal required" authority
       ``graph_lifecycle.observe_binding`` enforces elsewhere. Every one
       of these refusals is BEFORE the assignment CAS, with zero
       writes. FRESHNESS reuses
       :func:`_require_controlling_origin` unchanged, with the binding's
       own ``updated_at`` as the proposed origin's timestamp: any
       authenticated HUMAN origin (native prompt or approved decision)
       newer than the renewed binding refuses ``PROVENANCE_STALE`` -- a
       later human directive is never overwritten by an older
       coordinator brief. IDEMPOTENCY: when the packet being
       superseded is ITSELF a ``"coordinator"``-provenance successor
       established at this exact revision with this exact brief
       (``sha256(instruction.encode()).hexdigest()``), the call returns
       it unchanged with zero writes; the same revision naming a
       DIFFERENT brief refuses ``SCOPE_STALE`` ("renew the graph
       binding revision before publishing a different brief" -- a
       successor is immutable). Only a matching, fresh binding gets
       the establishing event with ``origin_kind == "coordinator"``.
       That event -- never the ``instruction_provenance`` column, which
       is a recorded label a targeting caller may also pass (INFRA-399)
       -- is the verified coordinator origin: a row that reads
       ``coordinator`` with no such event is treated exactly like
       ``unknown`` here.

       Any missing row, wrong status, identity mismatch, content
       mismatch, or reuse raises :class:`SupersedeRefused`
       ``PROVENANCE_UNVERIFIED``; a stale (non-newest) origin raises
       ``PROVENANCE_STALE`` -- either way, zero writes, BEFORE the
       CAS-supersede below. Only a matching, fresh, unconsumed origin
       earns ``human``.
    6. The old packet is CAS-superseded -- through
       :meth:`LeadAssignments.supersede_published_in` for a
       ``published`` packet, or
       :meth:`~LeadAssignments.supersede_acknowledged_in` for an
       ``acknowledged`` one (``CAS_DRIFT`` if the CAS does not affect
       exactly one row).
    7. A fresh epoch is published, copying every identity field and
       substituting the corrected ``instruction`` as both
       ``instruction_id`` and ``instruction_body``, carrying the
       provenance derived in step 5. Nothing in ``lead_children``,
       ``work_claims``, or ``worktree_leases`` is written by this
       step or any other -- the in-flight and completed effect
       identities a running (``acknowledged``) assignment has already
       accrued are read-only inputs here, never touched.
    8. For a ``published`` predecessor, its replay hold is marked
       released, naming the successor; for an ``acknowledged``
       predecessor there is no hold to release. Either way,
       ``assignment.superseded_with_correction`` is journaled against
       the OLD assignment id -- naming ``operator_decision_id`` when
       one authorized the correction, and carrying
       ``predecessor_state`` (``"published"`` or ``"acknowledged"``).
       INFRA-348: when ``graph_binding_revision`` authorized the
       correction, the same event also carries
       ``origin_kind: "coordinator"``, the exact
       ``graph_binding_revision``, and ``brief_sha256`` -- otherwise
       all three are ``None``.

    ``assignments.notify_committed`` is fanned out after commit so the
    fresh packet replays through the ordinary channel-hub route.
    """

    clock = now or (lambda: datetime.now(UTC))
    successor: LeadAssignment | None = None
    instruction_sha256 = hashlib.sha256(instruction.encode("utf-8")).hexdigest()
    with database.transaction() as connection:
        # Step 1: already-completed prior supersede, detected the same
        # durable, deterministic way for both the published (hold-based)
        # and acknowledged (hold-less) paths -- the most recent
        # ``assignment.superseded_with_correction`` event journaled
        # against this exact assignment_id, if it names a successor.
        correction_row = connection.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'assignment.superseded_with_correction' "
            "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
            (assignment_id,),
        ).fetchone()
        if correction_row is not None:
            correction_payload = json.loads(str(correction_row["payload_json"]))
            prior_successor_id = correction_payload.get("successor_assignment_id")
            if prior_successor_id is not None:
                established_origin_kind = correction_payload.get("origin_kind")
                established_revision = correction_payload.get(
                    "graph_binding_revision"
                )
                established_sha = correction_payload.get("brief_sha256")
                # INFRA-348 (Sol correction 3bf22222 packet 1): a
                # coordinator-origin call (this call itself names a
                # ``graph_binding_revision``) must be bound to the
                # ESTABLISHING event's own exact revision and brief
                # digest before this early replay check trusts it as
                # identical -- naming the ORIGINAL assignment is never
                # by itself enough. A stale revision or a different
                # brief fails closed, with zero writes, even though the
                # caller names the original assignment. Human-origin
                # (or origin-less) replay is UNCHANGED: it is not
                # subject to this tightened check at all.
                if graph_binding_revision is not None and (
                    established_origin_kind != "coordinator"
                    or established_revision != graph_binding_revision
                    or established_sha != instruction_sha256
                ):
                    raise SupersedeRefused(
                        "SCOPE_STALE",
                        f"assignment {assignment_id!r} was already "
                        "superseded by a coordinator brief established at "
                        f"revision {established_revision!r} with digest "
                        f"{established_sha!r}; the requested revision "
                        f"{graph_binding_revision!r} with digest "
                        f"{instruction_sha256!r} does not match -- renew "
                        "the graph binding revision before publishing a "
                        "different brief",
                    )
                # A success receipt always reports the DURABLE
                # establishing origin's own revision/digest -- never the
                # (possibly absent or mismatched-but-tolerated) request
                # values -- and only when that origin was itself
                # ``coordinator``.
                return SupersedeOutcome(
                    kind="already_superseded",
                    prior_assignment_id=assignment_id,
                    successor_assignment_id=str(prior_successor_id),
                    graph_binding_revision=(
                        established_revision
                        if established_origin_kind == "coordinator"
                        else None
                    ),
                    brief_sha256=(
                        established_sha
                        if established_origin_kind == "coordinator"
                        else None
                    ),
                )

        packet = connection.execute(
            "SELECT * FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
        if packet is None:
            raise SupersedeRefused("NOT_PUBLISHED", f"no assignment {assignment_id!r}")
        predecessor_state = str(packet["state"])
        if predecessor_state not in ("published", "acknowledged"):
            raise SupersedeRefused(
                "NOT_PUBLISHED",
                f"assignment {assignment_id!r} is {predecessor_state!r}, "
                "not published",
            )
        if str(packet["session_id"]) != session_id:
            raise SupersedeRefused(
                "SESSION_MISMATCH",
                f"assignment {assignment_id!r} is bound to "
                f"{packet['session_id']!r}, not {session_id!r}",
            )

        is_acknowledged = predecessor_state == "acknowledged"
        hold_row = None
        if is_acknowledged:
            # INFRA-327 (Sol correction 393f72d5 C05-B): a running
            # (already-acknowledged) assignment has no replay hold to
            # require or release -- it is correctable only when an
            # authenticated origin is given; an unauthenticated
            # correction is refused exactly as for a published packet
            # with no hold at all.
            if (
                operator_decision_id is None
                and native_input_event_id is None
                and graph_binding_revision is None
            ):
                raise SupersedeRefused(
                    "NOT_PUBLISHED",
                    f"assignment {assignment_id!r} is acknowledged; a "
                    "running directive is never replaced by an "
                    "unauthenticated correction",
                )
        else:
            hold_row = connection.execute(
                "SELECT * FROM assignment_replay_holds WHERE assignment_id = ?",
                (assignment_id,),
            ).fetchone()
            if hold_row is None or hold_row["released_at"] is not None:
                raise SupersedeRefused(
                    "NOT_HELD",
                    f"assignment {assignment_id!r} has no unreleased "
                    "replay hold; hold it before superseding",
                )
            if (
                str(hold_row["project_key"]) != str(packet["project_key"])
                or str(hold_row["issue_id"]) != str(packet["issue_id"])
                or str(hold_row["session_id"]) != str(packet["session_id"])
            ):
                hold_identity = (
                    hold_row["project_key"],
                    hold_row["issue_id"],
                    hold_row["session_id"],
                )
                packet_identity = (
                    packet["project_key"],
                    packet["issue_id"],
                    packet["session_id"],
                )
                raise _identity_drift(
                    "hold",
                    f"replay hold on {assignment_id!r} names "
                    f"{hold_identity!r}, not the packet's own "
                    f"{packet_identity!r}",
                )

        cell_id = str(packet["cell_id"])
        issue_id = str(packet["issue_id"])
        project_key = str(packet["project_key"])
        profile_alias = str(packet["profile_alias"])
        queue_transition = str(packet["queue_transition"])
        assignment_kind = str(packet["assignment_kind"])
        package_hash = packet["package_hash"]
        seat_generation = packet["seat_generation"]
        work_claim_id = packet["work_claim_id"]
        worktree_lease_id = packet["worktree_lease_id"]

        cell = connection.execute(
            "SELECT session_id, state, project_key, profile_alias "
            "FROM project_cells WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()
        if (
            cell is None
            or str(cell["state"]) not in _LIVE_CELL_STATES
            or cell["session_id"] is None
            or str(cell["session_id"]) != session_id
            or str(cell["project_key"]) != project_key
            or cell["profile_alias"] is None
            or str(cell["profile_alias"]) != profile_alias
        ):
            raise _identity_drift(
                "cell",
                f"cell {cell_id!r} is not live and bound to project "
                f"{project_key!r}, session {session_id!r}, and profile "
                f"{profile_alias!r}",
            )

        if seat_generation is None:
            raise _identity_drift(
                "worker_binding",
                f"assignment {assignment_id!r} carries no seat_generation to re-prove",
            )
        binding = connection.execute(
            "SELECT session_id, profile_alias, generation FROM worker_bindings "
            "WHERE cell_id = ? AND state = 'active'",
            (cell_id,),
        ).fetchone()
        if (
            binding is None
            or str(binding["session_id"]) != session_id
            or str(binding["profile_alias"]) != profile_alias
            or int(binding["generation"]) != int(seat_generation)
        ):
            raise _identity_drift(
                "worker_binding",
                f"cell {cell_id!r} has no active binding for "
                f"{session_id!r}/{profile_alias!r} at generation "
                f"{seat_generation!r}",
            )

        if package_hash is None:
            raise _identity_drift(
                "package",
                f"assignment {assignment_id!r} carries no package_hash to re-prove",
            )
        snapshot = connection.execute(
            "SELECT content_hash FROM seat_package_bindings "
            "WHERE seat_id = ? AND generation = ?",
            (cell_id, seat_generation),
        ).fetchone()
        if snapshot is None or str(snapshot["content_hash"]) != str(package_hash):
            raise _identity_drift(
                "package",
                f"cell {cell_id!r} generation {seat_generation!r} is not "
                f"bound to package {package_hash!r}",
            )

        if work_claim_id is None:
            raise _identity_drift(
                "work_claim",
                f"assignment {assignment_id!r} carries no work_claim_id to re-prove",
            )
        claim = connection.execute(
            "SELECT cell_id, project_key, issue_id, role, state "
            "FROM work_claims WHERE claim_id = ?",
            (work_claim_id,),
        ).fetchone()
        if (
            claim is None
            or str(claim["state"]) != "active"
            or str(claim["cell_id"]) != cell_id
            or str(claim["project_key"]) != project_key
            or str(claim["issue_id"]) != issue_id
            or str(claim["role"]) != "development"
        ):
            raise _identity_drift(
                "work_claim",
                f"work claim {work_claim_id!r} is not an active development "
                f"claim on cell {cell_id!r} for {project_key!r}/{issue_id!r}",
            )

        if worktree_lease_id is None:
            raise _identity_drift(
                "worktree_lease",
                f"assignment {assignment_id!r} carries no worktree_lease_id "
                "to re-prove",
            )
        lease = connection.execute(
            "SELECT project_key, issue_id, state, writer_role, cleanup_owner "
            "FROM worktree_leases WHERE lease_id = ?",
            (worktree_lease_id,),
        ).fetchone()
        if (
            lease is None
            or str(lease["state"]) == "reclaimed"
            or str(lease["project_key"]) != project_key
            or str(lease["issue_id"]) != issue_id
            or canonical_writer_role(lease["writer_role"]) != BUILDER_WRITER
            or lease["cleanup_owner"] is not None
        ):
            raise _identity_drift(
                "worktree_lease",
                f"worktree lease {worktree_lease_id!r} is reclaimed, "
                "cleanup-claimed, not written by 'fable', or does not name "
                f"{project_key!r}/{issue_id!r}",
            )

        # INFRA-348: the same durable system-hold / project-pause
        # predicate the targeting path reads (``execution_allowed`` /
        # ``project_pauses``), for every origin alike -- zero writes on
        # refusal, before any origin is even inspected.
        if not execution_allowed(connection):
            raise SupersedeRefused(
                "SYSTEM_HELD",
                system_hold(connection) or "system execution is held",
            )
        pause_row = connection.execute(
            "SELECT reason FROM project_pauses WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        if pause_row is not None:
            raise SupersedeRefused(
                "PROJECT_PAUSED",
                f"project {project_key!r} is paused: {pause_row['reason']}",
            )

        given_origins = [
            name
            for name, value in (
                ("operator_decision_id", operator_decision_id),
                ("native_input_event_id", native_input_event_id),
                ("graph_binding_revision", graph_binding_revision),
            )
            if value is not None
        ]
        if len(given_origins) > 1:
            # An ambiguous origin authenticates nothing.
            raise SupersedeRefused(
                "PROVENANCE_UNVERIFIED",
                "at most one of operator_decision_id, "
                "native_input_event_id, and graph_binding_revision may "
                f"authorize a correction; {given_origins} were given",
            )

        if not given_origins:
            # No authenticated origin: a CLI-typed correction is never
            # published as human-authored, regardless of its text.
            provenance = "unknown"
        elif operator_decision_id is not None:
            decision_row = connection.execute(
                "SELECT status, project_key, cell_id, issue_id, session_id, "
                "answer, choice, receipt_sha256, applied_at "
                "FROM operator_decisions WHERE decision_id = ?",
                (operator_decision_id,),
            ).fetchone()
            if (
                decision_row is None
                or str(decision_row["status"]) != "approved"
                or str(decision_row["project_key"]) != project_key
                or str(decision_row["cell_id"]) != cell_id
                or str(decision_row["issue_id"]) != issue_id
            ):
                raise SupersedeRefused(
                    "PROVENANCE_UNVERIFIED",
                    f"operator decision {operator_decision_id!r} is not an "
                    "approved decision naming project "
                    f"{project_key!r}, cell {cell_id!r}, issue {issue_id!r}",
                )
            if str(decision_row["session_id"]) != session_id:
                # Owner scope: a decision raised for another session
                # never transfers -- a rotated seat must re-raise the
                # decision under its own session id.
                raise SupersedeRefused(
                    "PROVENANCE_UNVERIFIED",
                    f"operator decision {operator_decision_id!r} was "
                    f"raised for session {decision_row['session_id']!r}, "
                    f"not this packet's session {session_id!r}",
                )
            instruction_stripped = instruction.strip()
            decision_answer = decision_row["answer"]
            decision_choice = decision_row["choice"]
            decision_receipt = decision_row["receipt_sha256"]
            content_bound = (
                (
                    decision_answer is not None
                    and instruction_stripped == str(decision_answer).strip()
                )
                or (
                    decision_choice is not None
                    and instruction_stripped == str(decision_choice).strip()
                )
                or (
                    decision_receipt is not None
                    and str(decision_receipt) == instruction_sha256
                )
            )
            if not content_bound:
                # Naming the right project/cell/issue is never enough:
                # an approval of an unrelated choice never authorizes
                # arbitrary replacement text.
                raise SupersedeRefused(
                    "PROVENANCE_UNVERIFIED",
                    f"operator decision {operator_decision_id!r} does not "
                    "authorize this exact instruction text -- its "
                    "approved answer/choice/receipt does not match",
                )
            # Freshness (INFRA-327, Sol correction 393f72d5 C04, packet
            # 2): an approval applied before the packet's own epoch
            # began never corrects it -- only an approval at or after
            # the packet's created_at is a real correction of THIS
            # epoch.
            decision_applied_at = decision_row["applied_at"]
            if decision_applied_at is None or (
                str(decision_applied_at) < str(packet["created_at"])
            ):
                raise SupersedeRefused(
                    "PROVENANCE_STALE",
                    f"operator decision {operator_decision_id!r} was "
                    f"applied at {decision_applied_at!r}, before this "
                    f"packet's own epoch began at "
                    f"{packet['created_at']!r} -- an approval older "
                    "than the current epoch never corrects it",
                )
            _require_controlling_origin(
                connection,
                proposed=HumanOrigin(
                    "decision", str(operator_decision_id), str(decision_applied_at)
                ),
                packet_id=assignment_id,
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
            )
            already_used = connection.execute(
                "SELECT 1 FROM events "
                "WHERE event_type = 'assignment.superseded_with_correction' "
                "AND json_extract(payload_json, '$.operator_decision_id') "
                "= ? LIMIT 1",
                (operator_decision_id,),
            ).fetchone()
            if already_used is not None:
                raise SupersedeRefused(
                    "PROVENANCE_UNVERIFIED",
                    f"operator decision {operator_decision_id!r} already "
                    "authorized a supersede and cannot authorize another",
                )
            provenance = "human"
        elif native_input_event_id is not None:
            native_row = connection.execute(
                "SELECT sequence, occurred_at, payload_json FROM events "
                "WHERE event_id = ? AND event_type = 'lead_prompt.submitted' "
                "AND aggregate_id = ?",
                (native_input_event_id, session_id),
            ).fetchone()
            if native_row is None:
                raise SupersedeRefused(
                    "PROVENANCE_UNVERIFIED",
                    f"native input event {native_input_event_id!r} is not "
                    f"a submitted prompt in session {session_id!r}",
                )
            native_payload = json.loads(str(native_row["payload_json"]))
            if str(native_payload.get("prompt_sha256")) != instruction_sha256:
                raise SupersedeRefused(
                    "PROVENANCE_UNVERIFIED",
                    f"native input event {native_input_event_id!r} does "
                    "not authorize this exact instruction text",
                )
            # Freshness (INFRA-327, Sol correction 393f72d5 C04, packet
            # 2): the referenced prompt must be the NEWEST human input
            # for this session -- an older input must never replace a
            # successor already established from a newer one.
            newer_prompt = connection.execute(
                "SELECT 1 FROM events "
                "WHERE event_type = 'lead_prompt.submitted' "
                "AND aggregate_id = ? AND sequence > ? LIMIT 1",
                (session_id, int(native_row["sequence"])),
            ).fetchone()
            if newer_prompt is not None:
                raise SupersedeRefused(
                    "PROVENANCE_STALE",
                    f"native input event {native_input_event_id!r} is "
                    f"not the newest human input for session "
                    f"{session_id!r} -- a newer prompt has since been "
                    "submitted",
                )
            _require_controlling_origin(
                connection,
                proposed=HumanOrigin(
                    "native",
                    str(native_input_event_id),
                    str(native_row["occurred_at"]),
                    int(native_row["sequence"]),
                ),
                packet_id=assignment_id,
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
            )
            already_used = connection.execute(
                "SELECT 1 FROM events "
                "WHERE event_type = 'assignment.superseded_with_correction' "
                "AND json_extract(payload_json, '$.native_input_event_id') "
                "= ? LIMIT 1",
                (native_input_event_id,),
            ).fetchone()
            if already_used is not None:
                raise SupersedeRefused(
                    "PROVENANCE_UNVERIFIED",
                    f"native input event {native_input_event_id!r} already "
                    "authorized a supersede and cannot authorize another",
                )
            provenance = "human"
        else:
            assert graph_binding_revision is not None
            # INFRA-348 (Sol correction e9e57fda packet 1): the issue's
            # own graph binding, renewed by the delegated coordinator to
            # this exact revision, is the authorizing act -- but a
            # matching revision integer alone is never enough. Resolve
            # the EXACT current binding through the graph's own scope
            # authority (``graph_lifecycle.current_issue_binding_in``,
            # the same scope-drift check ``observe_binding`` applies)
            # and refuse closed, with zero writes, before ever reaching
            # the CAS below.
            try:
                authority = current_issue_binding_in(
                    connection, project_key=project_key, issue_id=issue_id
                )
            except ValueError as exc:
                detail = str(exc)
                if "ambiguous" in detail:
                    raise SupersedeRefused("SCOPE_AMBIGUOUS", detail) from exc
                if "malformed" in detail:
                    raise SupersedeRefused("SCOPE_MALFORMED", detail) from exc
                raise SupersedeRefused(
                    "SCOPE_UNBOUND",
                    f"issue {issue_id!r} in project {project_key!r} has no "
                    "graph binding -- renew the graph binding before "
                    "publishing a coordinator brief",
                ) from exc
            if authority.revision != graph_binding_revision:
                raise SupersedeRefused(
                    "SCOPE_STALE",
                    f"issue {issue_id!r}'s graph binding is at revision "
                    f"{authority.revision}, not {graph_binding_revision!r} "
                    "-- renew the graph binding to the expected revision "
                    "before superseding",
                )
            if not authority.scope_valid:
                # The bound work node's own deliverable, claims,
                # authorized/optional flags, owner_role, or linked issue
                # has drifted since this revision was minted -- the
                # SAME "scope changed; explicit binding renewal
                # required" authority ``observe_binding`` enforces
                # elsewhere. A matching revision integer never
                # authorizes coordinator provenance over drifted scope.
                raise SupersedeRefused(
                    "SCOPE_STALE",
                    f"issue {issue_id!r}'s graph binding at revision "
                    f"{graph_binding_revision!r} has drifted from the "
                    "bound work node's current scope -- renew the "
                    "binding before publishing a coordinator brief",
                )
            # FRESHNESS: reuses ``_require_controlling_origin`` (and, in
            # turn, ``newer_human_origins``) UNCHANGED -- the graph
            # binding's own ``updated_at`` stands in for the moment
            # this origin became authoritative, so a later human
            # directive (native prompt or approved decision) for this
            # seat is never overwritten by an older coordinator brief.
            _require_controlling_origin(
                connection,
                proposed=HumanOrigin(
                    "coordinator",
                    f"graph_binding:{issue_id}@{graph_binding_revision}",
                    authority.updated_at,
                ),
                packet_id=assignment_id,
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
            )
            # IDEMPOTENCY: the packet being superseded may already BE a
            # coordinator successor published at this exact revision --
            # the identical replay a repeated refresh call names. The
            # establishing event is the same one ``directive_origin``
            # looks up (the newest ``assignment.superseded_with_
            # correction`` naming THIS assignment_id as its successor),
            # read here for its raw payload since ``directive_origin``
            # only ever resolves ``native``/``decision`` origins.
            if str(packet["instruction_provenance"] or "") == "coordinator":
                establishing_row = connection.execute(
                    "SELECT payload_json FROM events "
                    "WHERE event_type = "
                    "'assignment.superseded_with_correction' "
                    "AND json_extract(payload_json, "
                    "'$.successor_assignment_id') = ? "
                    "ORDER BY sequence DESC LIMIT 1",
                    (assignment_id,),
                ).fetchone()
                if establishing_row is not None:
                    establishing_payload = json.loads(
                        str(establishing_row["payload_json"])
                    )
                    if (
                        establishing_payload.get("origin_kind") == "coordinator"
                        and establishing_payload.get("graph_binding_revision")
                        == graph_binding_revision
                    ):
                        if (
                            establishing_payload.get("brief_sha256")
                            == instruction_sha256
                        ):
                            return SupersedeOutcome(
                                kind="already_superseded",
                                prior_assignment_id=assignment_id,
                                successor_assignment_id=assignment_id,
                                graph_binding_revision=establishing_payload.get(
                                    "graph_binding_revision"
                                ),
                                brief_sha256=establishing_payload.get(
                                    "brief_sha256"
                                ),
                            )
                        raise SupersedeRefused(
                            "SCOPE_STALE",
                            "renew the graph binding revision before "
                            "publishing a different brief -- a successor "
                            "is immutable",
                        )
            provenance = "coordinator"

        if is_acknowledged:
            cas_ok = assignments.supersede_acknowledged_in(
                connection, assignment_id, session_id=session_id, reason=reason
            )
        else:
            cas_ok = assignments.supersede_published_in(
                connection, assignment_id, session_id=session_id, reason=reason
            )
        if not cas_ok:
            raise SupersedeRefused(
                "CAS_DRIFT",
                f"assignment {assignment_id!r} changed underfoot "
                "before it could be superseded",
            )

        successor = assignments.publish_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
            instruction_id=instruction,
            queue_transition=queue_transition,
            package_hash=(None if package_hash is None else str(package_hash)),
            assignment_kind=assignment_kind,
            instruction_body=instruction,
            worktree_lease_id=(
                None if worktree_lease_id is None else str(worktree_lease_id)
            ),
            seat_generation=int(seat_generation),
            work_claim_id=(None if work_claim_id is None else str(work_claim_id)),
            # INFRA-327 (Sol correction C04): "human" is earned only by
            # an approved, identity-matching operator_decisions row --
            # never derived from the corrected text itself.
            instruction_provenance=provenance,
        )
        if successor is None:
            raise SupersedeRefused(
                "CAS_DRIFT",
                f"publishing the corrected epoch for {assignment_id!r} "
                "found no room -- a concurrent publish won the race",
            )

        stamp = clock().isoformat()
        if not is_acknowledged:
            # An acknowledged predecessor has no replay hold to
            # release -- there is none to mark.
            connection.execute(
                "UPDATE assignment_replay_holds SET released_at = ?, "
                "release_reason = ?, successor_assignment_id = ? "
                "WHERE assignment_id = ?",
                (stamp, reason, successor.assignment_id, assignment_id),
            )
        events.append(
            connection,
            EventInput(
                event_type="assignment.superseded_with_correction",
                aggregate_type="lead_assignment",
                aggregate_id=assignment_id,
                payload={
                    "successor_assignment_id": successor.assignment_id,
                    "issue_id": issue_id,
                    "session_id": session_id,
                    "reason": reason,
                    "operator_decision_id": operator_decision_id,
                    "native_input_event_id": native_input_event_id,
                    "instruction_sha256": instruction_sha256,
                    "predecessor_state": predecessor_state,
                    # INFRA-348: the coordinator origin's own durable
                    # proof -- ``None`` for every other origin.
                    "origin_kind": (
                        "coordinator" if graph_binding_revision is not None else None
                    ),
                    "graph_binding_revision": graph_binding_revision,
                    "brief_sha256": (
                        instruction_sha256
                        if graph_binding_revision is not None
                        else None
                    ),
                },
            ),
        )

    notify = getattr(assignments, "notify_committed", None)
    if callable(notify) and successor is not None:
        notify(successor)

    assert successor is not None  # for type-checkers; always set on success
    return SupersedeOutcome(
        kind="superseded",
        prior_assignment_id=assignment_id,
        successor_assignment_id=successor.assignment_id,
        graph_binding_revision=(
            graph_binding_revision if provenance == "coordinator" else None
        ),
        brief_sha256=(
            instruction_sha256 if provenance == "coordinator" else None
        ),
    )

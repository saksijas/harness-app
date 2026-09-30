"""Append-only domain event storage."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from hermes_orchestrator.db import Database

logger = logging.getLogger(__name__)

# Sentinel ``repaired_at`` for a ``work_graph_repair`` row created by
# ``EventStore.append`` itself (the first domain event ever committed).
# It is far enough in the past that the next call to
# ``graph_lifecycle.tick`` always treats a full repair sweep as due,
# matching a genuinely fresh row's "never repaired" semantics.
_REPAIR_EPOCH = "1970-01-01T00:00:00+00:00"

#: INFRA-350 correction 56b3ed15, DESIGN B: the remote projection's
#: cursor protocol lifetime -- a SIGNED cursor (``remote/views.py``
#: token field ``x``) is never honored past ``issued_at +
#: CURSOR_LIFETIME_SECONDS``, verified before any row check. This is
#: the ONE shared constant both the token issuer (``remote/views.py``,
#: computing ``x``) and the pruned-row proof retirer
#: (``channel_retention.py``'s ``ChannelRetention.sweep``, retiring a
#: ``journal_prune_proofs`` row once ``pruned_at +
#: CURSOR_LIFETIME_SECONDS < now``) agree on: NO protocol-valid
#: (unexpired, correctly signed) cursor can ever reference a proof
#: retired under this same rule, because its own signature would
#: already have expired first. Defined here (core, imported by both,
#: neither of which may import the other) -- 7 days, matching the
#: existing operator cadence this protocol is meant to outlive
#: comfortably; documented in the API surface
#: (``remote/api.py``/OpenAPI) that actually issues cursors.
CURSOR_LIFETIME_SECONDS = 7 * 24 * 60 * 60

#: INFRA-520 (INFRA-400 slice 6): the ``sol_task``/``sol_task_reconcile``
#: durable identifiers -- event types, aggregate types, and the
#: ``ExternalClose.kind`` a project decommission mints for a Sol/
#: reviewer task retirement (docs/infra-400-diagnosis.md section 1.6) --
#: gain role-named ``reviewer_task*`` spellings.
#:
#: Same shape as :mod:`hermes_orchestrator.project_team_names`'s
#: ``MINTED_BOUND_STATES``/``canonical_team_state``/``minted_team_state``
#: and :mod:`hermes_orchestrator.manifests`'s ``MINTED_WAKE_STATUSES``/
#: ``canonical_wake_status``/``minted_wake_status``:
#:
#: * The CANONICAL (role-named) constants below never change. Every
#:   reader compares through :func:`canonical_reviewer_task_event` /
#:   :func:`canonical_reviewer_task_aggregate` /
#:   :func:`canonical_reviewer_task_external_close_kind` -- never a raw
#:   literal -- so a row of EITHER spelling is recognized identically in
#:   both rollout states.
#: * ``REVIEWER_TASK_*_ALIASES`` maps the OLD (model-named) literal every
#:   pre-INFRA-520 row carries to its canonical spelling: a FIXED pair
#:   per identifier, forever (rows are never rewritten).
#: * ``MINTED_REVIEWER_TASK_*`` maps canonical -> the spelling a FRESH
#:   row is written with, through :func:`minted_reviewer_task_event` /
#:   :func:`minted_reviewer_task_aggregate` /
#:   :func:`minted_reviewer_task_external_close_kind`. Every writer calls
#:   one of these, never a raw literal. State A (INFRA-520, merged as
#:   ``31a2b326``) shipped these tables minting the legacy spelling
#:   while every reader learned to accept both. State B (INFRA-527,
#:   these tables as shipped now) flips ONLY these three tables' values
#:   to the canonical spelling -- the whole flip is those three table
#:   edits. No column carrying these values has a CHECK constraint, so
#:   there is no migration; rolling B back to A is a pure code revert
#:   of the three tables (``tests/test_infra520_sol_task_event_types.py``
#:   proves state-A readers accept what state B writes, and vice versa).
#:   Rollback floor: once a role-named row exists, only A (``31a2b326``)
#:   or later may read this state; nothing enforces that floor (the
#:   migrations match), so an operator must not fall back further.
#:
#: Defined here (core, imported by ``sol_task_reconcile.py``,
#: ``project_decommission.py`` and ``task_evidence.py``, none of which
#: may import each other -- see ``CURSOR_LIFETIME_SECONDS`` above for the
#: same constraint).

# -- canonical (role-named) spellings, never change ---------------------

REVIEWER_TASK_RECONCILE_COMPLETED_EVENT = "reviewer_task_reconcile.completed"
REVIEWER_TASK_RECONCILE_REFUSED_EVENT = "reviewer_task_reconcile.refused"
REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT = "reviewer_task_reconcile.retry_pending"
REVIEWER_TASK_RETIRED_EVENT = "reviewer_task.retired"
REVIEWER_TASK_RETIREMENT_INTENDED_EVENT = "reviewer_task.retirement_intended"
REVIEWER_TASK_RETIRE_REFUSED_EVENT = "reviewer_task.retire_refused"

REVIEWER_TASK_RECONCILE_AGGREGATE = "reviewer_task_reconcile"
REVIEWER_TASK_AGGREGATE = "reviewer_task"
REVIEWER_TASK_RETIREMENT_AGGREGATE = "reviewer_task_retirement"

#: A sibling identifier to the event/aggregate types above -- not an
#: ``events`` table column, but the same kind of durable, role-named
#: rename (see ``project_decommission.ExternalClose.kind``).
REVIEWER_TASK_EXTERNAL_CLOSE_KIND = "reviewer_task"

# -- legacy (pre-INFRA-520) spellings, fixed forever ---------------------

SOL_TASK_RECONCILE_COMPLETED_EVENT = "sol_task_reconcile.completed"
SOL_TASK_RECONCILE_REFUSED_EVENT = "sol_task_reconcile.refused"
SOL_TASK_RECONCILE_RETRY_PENDING_EVENT = "sol_task_reconcile.retry_pending"
SOL_TASK_RETIRED_EVENT = "sol_task.retired"
SOL_TASK_RETIREMENT_INTENDED_EVENT = "sol_task.retirement_intended"
SOL_TASK_RETIRE_REFUSED_EVENT = "sol_task.retire_refused"

SOL_TASK_RECONCILE_AGGREGATE = "sol_task_reconcile"
SOL_TASK_AGGREGATE = "sol_task"
SOL_TASK_RETIREMENT_AGGREGATE = "sol_task_retirement"

SOL_TASK_EXTERNAL_CLOSE_KIND = "sol_task"

#: old spelling -> canonical role-named spelling. FIXED, never changes:
#: a pre-INFRA-520 row carrying one of these keys is permanent history.
REVIEWER_TASK_EVENT_ALIASES: Mapping[str, str] = {
    SOL_TASK_RECONCILE_COMPLETED_EVENT: REVIEWER_TASK_RECONCILE_COMPLETED_EVENT,
    SOL_TASK_RECONCILE_REFUSED_EVENT: REVIEWER_TASK_RECONCILE_REFUSED_EVENT,
    SOL_TASK_RECONCILE_RETRY_PENDING_EVENT: REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT,
    SOL_TASK_RETIRED_EVENT: REVIEWER_TASK_RETIRED_EVENT,
    SOL_TASK_RETIREMENT_INTENDED_EVENT: REVIEWER_TASK_RETIREMENT_INTENDED_EVENT,
    SOL_TASK_RETIRE_REFUSED_EVENT: REVIEWER_TASK_RETIRE_REFUSED_EVENT,
}
REVIEWER_TASK_AGGREGATE_ALIASES: Mapping[str, str] = {
    SOL_TASK_RECONCILE_AGGREGATE: REVIEWER_TASK_RECONCILE_AGGREGATE,
    SOL_TASK_AGGREGATE: REVIEWER_TASK_AGGREGATE,
    SOL_TASK_RETIREMENT_AGGREGATE: REVIEWER_TASK_RETIREMENT_AGGREGATE,
}
REVIEWER_TASK_EXTERNAL_CLOSE_KIND_ALIASES: Mapping[str, str] = {
    SOL_TASK_EXTERNAL_CLOSE_KIND: REVIEWER_TASK_EXTERNAL_CLOSE_KIND,
}

_REVIEWER_TASK_EVENT_CANONICAL: Mapping[str, str] = {
    **REVIEWER_TASK_EVENT_ALIASES,
    **{new: new for new in REVIEWER_TASK_EVENT_ALIASES.values()},
}
_REVIEWER_TASK_AGGREGATE_CANONICAL: Mapping[str, str] = {
    **REVIEWER_TASK_AGGREGATE_ALIASES,
    **{new: new for new in REVIEWER_TASK_AGGREGATE_ALIASES.values()},
}
_REVIEWER_TASK_EXTERNAL_CLOSE_KIND_CANONICAL: Mapping[str, str] = {
    **REVIEWER_TASK_EXTERNAL_CLOSE_KIND_ALIASES,
    **{new: new for new in REVIEWER_TASK_EXTERNAL_CLOSE_KIND_ALIASES.values()},
}

#: The spelling a FRESH row of each canonical type is minted with. State
#: B (INFRA-527, as shipped): the canonical role-named spelling. State A
#: (INFRA-520) minted the legacy spelling; reverting to it is a revert of
#: these values only -- the one table edit that is the flip.
MINTED_REVIEWER_TASK_EVENTS: Mapping[str, str] = {
    REVIEWER_TASK_RECONCILE_COMPLETED_EVENT: REVIEWER_TASK_RECONCILE_COMPLETED_EVENT,
    REVIEWER_TASK_RECONCILE_REFUSED_EVENT: REVIEWER_TASK_RECONCILE_REFUSED_EVENT,
    REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT: (
        REVIEWER_TASK_RECONCILE_RETRY_PENDING_EVENT
    ),
    REVIEWER_TASK_RETIRED_EVENT: REVIEWER_TASK_RETIRED_EVENT,
    REVIEWER_TASK_RETIREMENT_INTENDED_EVENT: REVIEWER_TASK_RETIREMENT_INTENDED_EVENT,
    REVIEWER_TASK_RETIRE_REFUSED_EVENT: REVIEWER_TASK_RETIRE_REFUSED_EVENT,
}
MINTED_REVIEWER_TASK_AGGREGATES: Mapping[str, str] = {
    REVIEWER_TASK_RECONCILE_AGGREGATE: REVIEWER_TASK_RECONCILE_AGGREGATE,
    REVIEWER_TASK_AGGREGATE: REVIEWER_TASK_AGGREGATE,
    REVIEWER_TASK_RETIREMENT_AGGREGATE: REVIEWER_TASK_RETIREMENT_AGGREGATE,
}
MINTED_REVIEWER_TASK_EXTERNAL_CLOSE_KINDS: Mapping[str, str] = {
    REVIEWER_TASK_EXTERNAL_CLOSE_KIND: REVIEWER_TASK_EXTERNAL_CLOSE_KIND,
}


def canonical_reviewer_task_event(event_type: str) -> str:
    """The canonical (role-named) spelling of a ``sol_task``/
    ``sol_task_reconcile`` event type, whichever of the two spellings
    ``event_type`` carries. Every other value passes through unchanged,
    so a reader can call this on any event's ``event_type`` before
    comparing or filtering."""

    return _REVIEWER_TASK_EVENT_CANONICAL.get(event_type, event_type)


def canonical_reviewer_task_aggregate(aggregate_type: str) -> str:
    """Same as :func:`canonical_reviewer_task_event`, for
    ``aggregate_type``. Used by :func:`minted_reviewer_task_aggregate`."""

    return _REVIEWER_TASK_AGGREGATE_CANONICAL.get(aggregate_type, aggregate_type)


def canonical_reviewer_task_external_close_kind(kind: str) -> str:
    """Same as :func:`canonical_reviewer_task_event`, for a
    ``project_decommission.ExternalClose.kind``."""

    return _REVIEWER_TASK_EXTERNAL_CLOSE_KIND_CANONICAL.get(kind, kind)


def is_reviewer_task_external_close_kind(kind: str) -> bool:
    """``True`` for either spelling of the Sol/reviewer task
    ``ExternalClose.kind``."""

    return (
        canonical_reviewer_task_external_close_kind(kind)
        == REVIEWER_TASK_EXTERNAL_CLOSE_KIND
    )


def minted_reviewer_task_event(event_type: str) -> str:
    """The spelling a FRESH event of ``event_type`` (either spelling) is
    written with. Every writer of a ``sol_task``/``sol_task_reconcile``
    event calls this instead of a raw literal."""

    return MINTED_REVIEWER_TASK_EVENTS[canonical_reviewer_task_event(event_type)]


def minted_reviewer_task_aggregate(aggregate_type: str) -> str:
    """Same as :func:`minted_reviewer_task_event`, for
    ``aggregate_type``."""

    return MINTED_REVIEWER_TASK_AGGREGATES[
        canonical_reviewer_task_aggregate(aggregate_type)
    ]


def minted_reviewer_task_external_close_kind() -> str:
    """The spelling a FRESH ``ExternalClose`` for a Sol/reviewer task
    retirement is minted with. The only writer,
    ``project_decommission.py``, calls this instead of a raw literal."""

    return MINTED_REVIEWER_TASK_EXTERNAL_CLOSE_KINDS[REVIEWER_TASK_EXTERNAL_CLOSE_KIND]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _uuid7() -> str:
    """Create a sortable UUID with RFC 9562 version and variant bits."""

    timestamp_ms = time.time_ns() // 1_000_000
    value = (timestamp_ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76
    value |= secrets.randbits(12) << 64
    value |= 0b10 << 62
    value |= secrets.randbits(62)
    return str(uuid.UUID(int=value))


@dataclass(frozen=True, slots=True)
class EventInput:
    """The caller-supplied fields for one event."""

    event_type: str
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, Any]
    correlation_id: str | None = None
    actor: str = "orchestrator"
    event_id: str = field(default_factory=_uuid7)
    occurred_at: str = field(default_factory=_now_iso)


@dataclass(frozen=True, slots=True)
class EventRecord:
    """A stored event with its monotonic database sequence."""

    sequence: int
    event_id: str
    occurred_at: str
    event_type: str
    aggregate_type: str
    aggregate_id: str
    correlation_id: str | None
    actor: str
    payload: dict[str, Any]


def record_from_row(row: sqlite3.Row | Mapping[str, object]) -> EventRecord:
    """The one ``events`` row -> :class:`EventRecord` mapper (INFRA-376
    slice A). Replaces the three byte-alike inline mappers this
    duplicated: :meth:`EventStore.list_after`,
    ``account_switch._switch_events_on``, and
    ``response_watchdog._row_to_event``. ``row`` is whatever the
    ``SELECT`` named below returned -- a ``sqlite3.Row`` (the normal
    case, ``Database``/``sqlite3.Connection`` both use
    ``row_factory = sqlite3.Row``) or any ``Mapping`` with the same
    keys, so a test fixture can build one without a live connection.

    Expects the columns ``sequence, event_id, occurred_at, event_type,
    aggregate_type, aggregate_id, correlation_id, actor, payload_json``
    -- the same projection every per-aggregate/``list_after`` reader in
    this module selects."""

    return EventRecord(
        sequence=int(row["sequence"]),
        event_id=str(row["event_id"]),
        occurred_at=str(row["occurred_at"]),
        event_type=str(row["event_type"]),
        aggregate_type=str(row["aggregate_type"]),
        aggregate_id=str(row["aggregate_id"]),
        correlation_id=row["correlation_id"],
        actor=str(row["actor"]),
        payload=json.loads(row["payload_json"]),
    )


# --- Provenance actor canonicalization (INFRA-400 slice 7) ------------
#
# ``events.actor`` names who did something: ~2,106 ``codex_merger``,
# ~1,850 ``codex_queue``, ~50 ``claude`` and ~11 legacy ``sol`` rows in
# the live journal name a model or a tool rather than a role (see
# ``docs/infra-400-diagnosis.md`` section 1.7). No reader compares an
# event's actor against one of these specific values today -- every
# writer mints through ``minted_actor()`` below rather than a raw
# literal, and the two readers that filter ``actor`` at all
# (``baseline_scorecard._OPERATOR_ACTORS``,
# ``task_evidence.OPERATOR_ACTORS``) test membership in the unrelated
# operator/operator-breakglass set, which neither spelling touches.
#
# This table is the legacy-to-role reader mapping for each old spelling,
# matching the shape ``manifests.LEGACY_WAKE_STATUSES`` /
# ``canonical_wake_status`` established for slice 2: it exists so a
# reader that ever DOES need to compare or display a provenance actor
# has one place that treats both spellings as the same identity.
# ``sol`` predates the ``codex_merger`` actor and named the same
# merger/reviewer role, so it maps the same way.
LEGACY_ACTOR_NAMES: Mapping[str, str] = {
    "codex_merger": "reviewer",
    "sol": "reviewer",
    "codex_queue": "review_queue",
    "claude": "builder",
}


def canonical_actor(actor: str) -> str:
    """The role name an ``events.actor`` value denotes, accepting
    either the old model/tool-named spelling or the new role name
    (INFRA-521). Any other actor -- ``operator``, ``harness``,
    ``orchestrator``, an already-canonical role name, a free-form
    subsystem tag such as ``candidate_withdrawal`` -- is returned
    unchanged. Existing events are never rewritten; this only affects
    how a reader interprets the stored string."""

    return LEGACY_ACTOR_NAMES.get(actor, actor)


#: The spelling this runtime writes into a NEW event, per role --
#: matching ``manifests.MINTED_WAKE_STATUSES``'s shape and rollout
#: contract exactly.
#:
#: Rollout state B (INFRA-528, this table): the role-named spelling.
#: State A (INFRA-521, merged as ``1b15caa4``) made every reader accept
#: both spellings while still minting the legacy model/tool-named one.
#: Rollback floor: once this table has written a role-named row, only A
#: (``1b15caa4``) or later may read this state; nothing enforces that
#: floor (its migrations match), so an operator must not fall back to an
#: older checkout. Rolling B back to A is safe: A's readers
#: (``canonical_actor``, via ``LEGACY_ACTOR_NAMES``) already recognize
#: rows minted under either spelling, and B changes only this table.
MINTED_ACTORS: Mapping[str, str] = {
    "reviewer": "reviewer",
    "review_queue": "review_queue",
    "builder": "builder",
}


def minted_actor(role: str) -> str:
    """The spelling a fresh event naming ``role`` is written with."""

    return MINTED_ACTORS[role]


# --- Canonical event digest -------------------------------------------
#
# INFRA-350 correction 26da4f3 (reviewed against a further correction on
# the same issue): this lived exclusively in ``remote/views.py`` (the
# remote projection's cursor re-proof) until ``EventStore.append`` also
# needed to compute the EXACT SAME digest, for the SAME row, to advance
# the instance witness sidecar below -- and ``events.py`` (this module,
# core, already imported everywhere) cannot import the ``remote``
# package without an import cycle. Moved here instead: ``remote/views.py``
# imports ``EVENTS_COLUMNS``/``canonical_event_digest`` FROM this module
# now, rather than defining its own copy -- one canonical definition,
# never a second, possibly-drifting one in either direction.

#: Every column of ``events`` (migrations/0001_initial.sql; never
#: ALTERed since), in the exact order :func:`canonical_event_digest`
#: reads them -- a test in ``tests/remote/test_views.py`` asserts this
#: against ``PRAGMA table_info('events')`` so a future column addition
#: can never silently fall out of the proof.
EVENTS_COLUMNS = (
    "sequence",
    "event_id",
    "occurred_at",
    "event_type",
    "aggregate_type",
    "aggregate_id",
    "correlation_id",
    "actor",
    "payload_json",
)
EVENTS_DIGEST_COLUMNS = ", ".join(EVENTS_COLUMNS)


def canonical_event_digest(row: sqlite3.Row | Mapping[str, object]) -> str:
    """SHA-256 hex digest (always exactly 64 hex characters, regardless
    of how long any field is) over EVERY durable column of one
    ``events`` row (:data:`EVENTS_COLUMNS`), encoded as canonical JSON
    -- sorted keys, ``ensure_ascii=True``, no whitespace, ``None``
    encoded as an explicit JSON ``null`` -- rather than a separator-
    joined string: JSON's own string escaping makes this INJECTIVE (no
    content in one field can shift a boundary into a neighbor). Accepts
    any mapping-like row (a ``sqlite3.Row`` from a durable query, or a
    plain ``dict`` built from an :class:`EventInput`/:class:`EventRecord`
    already in hand -- :meth:`EventStore.append` uses the latter, to
    avoid a redundant re-``SELECT`` of the row it just wrote)."""

    material = json.dumps(
        {column: row[column] for column in EVENTS_COLUMNS},
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _committed_digest_at_sequence(
    connection: sqlite3.Connection, sequence: int
) -> str:
    """:func:`canonical_event_digest` of the ``events`` row at
    ``sequence``, as visible on ``connection`` RIGHT NOW -- ``""`` when
    ``sequence <= 0`` or the row is absent. Used only by
    :meth:`EventStore._advance_witness`, mid-transaction, to check
    whether an OTHER pending entry (never the row THIS call is itself
    still in the middle of inserting) is already committed-visible on
    this SAME connection -- which, mid-transaction, includes everything
    durably committed before this transaction began, by this
    connection or any other, but never another connection's OWN
    concurrently uncommitted write (ordinary SQL isolation)."""

    if sequence <= 0:
        return ""
    row = connection.execute(
        f"SELECT {EVENTS_DIGEST_COLUMNS} FROM events WHERE sequence = ?",
        (sequence,),
    ).fetchone()
    if row is None:
        return ""
    return canonical_event_digest(row)


# --- Instance witness sidecar -------------------------------------------
#
# INFRA-350 correction 26da4f3 (DESIGN 1, extended): the remote
# projection's per-instance cursor proof (``remote/views.py``'s
# ``_resolve_incarnation``) keeps a sidecar JSON file next to the
# database file itself, remembering the newest ``events`` row it has
# observed. That alone left one gap: a same-inode overwrite or a
# rename-based restore is only caught once SOMETHING has read (polled)
# the row that later gets overwritten -- if nothing ever polls between
# a legitimate write and an overwrite, there is no witnessed fact to
# contradict it. Closing this from the WRITER side: :meth:`EventStore.append`
# itself advances the SAME sidecar, synchronously, right after its own
# INSERT, on the SAME connection/transaction -- so the mere act of
# durably writing an event is what the projection later has to answer
# to, with no separate read ever required.
#
# These helpers are defined HERE (not in ``remote/views.py``) for the
# same reason :func:`canonical_event_digest` is: ``EventStore.append``
# needs them and this core module cannot import ``remote/views.py``.
# ``remote/views.py`` imports them from here instead of defining its
# own copies.

#: Sidecar suffix for the per-path instance witness file -- never
#: inside the database itself (a witness stored in the database would
#: be copied verbatim by the exact byte-copy it exists to detect).
WITNESS_SUFFIX = ".projection-witness.json"

_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def witness_database_file(connection: sqlite3.Connection | Database) -> str:
    """The canonical, ``realpath``-resolved location of the file THIS
    connection's ``PRAGMA database_list`` reports as its own ``main``
    database -- never re-derived only from a path re-stat'd fresh at
    read time. Accepts either a raw ``sqlite3.Connection`` (the write
    path, inside an active transaction) or a :class:`Database` wrapper
    (the read path) -- both expose the same ``execute(sql, params)``
    call shape, so no special-casing is needed."""

    rows = connection.execute("PRAGMA database_list").fetchall()
    for row in rows:
        if str(row["name"]) == "main":
            return os.path.realpath(str(row["file"]))
    if rows:  # pragma: no cover - defensive, no normal connection lacks 'main'
        return os.path.realpath(str(rows[0]["file"]))
    raise RuntimeError(  # pragma: no cover - defensive
        "PRAGMA database_list returned no rows"
    )


def witness_path(database_file: str) -> str:
    return database_file + WITNESS_SUFFIX


#: Lock file guarding every read-modify-write of the witness sidecar
#: (correction 56b3ed15, DESIGN A): a SEPARATE file, never the sidecar
#: itself (``flock`` needs a stable file descriptor to hold the lock
#: on; the sidecar is replaced wholesale, by a NEW inode, on every
#: write via :func:`write_witness_atomic`'s temp-file-plus-``os.replace``
#: -- flocking it directly would lock the OLD inode, not the one a
#: concurrent locker just replaced it with).
_WITNESS_LOCK_SUFFIX = ".lock"


def witness_lock_path(witness_file_path: str) -> str:
    return witness_file_path + _WITNESS_LOCK_SUFFIX


@contextmanager
def witness_lock(witness_file_path: str) -> Iterator[None]:
    """Hold an exclusive ``fcntl.flock`` across one witness read-modify-
    write cycle (correction 56b3ed15, DESIGN A): BOTH the writer
    (:meth:`EventStore.append`, publishing ``pending``) and the reader
    (``remote/views.py``'s ``_resolve_incarnation``, promoting
    ``pending`` to ``head``) take this SAME lock, around their ENTIRE
    read-decide-write cycle -- never just the final write -- so a
    reader that has read the map but not yet written back can never
    clobber a writer's concurrently published entry, and two
    publishers/promoters can never race each other's read-modify-write.
    ``flock`` is per-OPEN-FILE-DESCRIPTION advisory locking: it blocks
    (rather than erroring) a concurrent locker on the SAME lock file
    until released, which is exactly the "safe publication" property
    required -- a lost update is structurally impossible once every
    mutator serializes through this one lock."""

    lock_path = witness_lock_path(witness_file_path)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _valid_sequence_digest_pair(sequence: object, digest: object) -> bool:
    return (
        isinstance(sequence, int)
        and not isinstance(sequence, bool)
        and sequence >= 0
        and isinstance(digest, str)
        and (digest == "" if sequence == 0 else bool(_HEX64_RE.fullmatch(digest)))
    )


def _valid_pending_map(pending: object) -> bool:
    if not isinstance(pending, dict):
        return False
    for key, digest in pending.items():
        if not isinstance(key, str) or not key.isdigit():
            return False
        if not isinstance(digest, str) or not _HEX64_RE.fullmatch(digest):
            return False
    return True


def read_witness(path: str) -> dict[str, object] | None:
    """The witness file's parsed content, or ``None`` for ANYTHING that
    is not a well-shaped witness -- absent, unreadable, malformed JSON,
    or missing/wrongly-typed fields -- so the caller treats it
    identically to "no witness file" (mint fresh) rather than trusting
    a partially-readable or corrupted one. MUST be called while holding
    :func:`witness_lock` for any read that will be followed by a write
    back (a bare, unlocked read is fine for a read-only caller that
    never writes, but every mutator in this codebase re-reads under the
    lock it already holds, never trusting a read taken before it).

    ``head_sequence``/``head_digest`` is the last position PROVEN
    backed by a committed row (or a prune proof) -- the only one
    continuity is ever checked against. ``pending`` (correction
    56b3ed15, DESIGN A -- a MAP, never a single slot) holds EVERY
    sequence :meth:`EventStore.append` has WRITTEN that is not yet
    known to be committed-and-confirmed, keyed by ``str(sequence)``
    (JSON object keys are always strings) to its own digest -- a
    reused sequence (after a rollback) overwrites only ITS OWN entry,
    never any other in-flight one. A reader promotes an entry to
    ``head`` only after independently confirming, on its OWN committed
    read, that the row at that sequence truly exists with EXACTLY the
    recorded digest; until then (or if it never resolves, e.g. a
    rollback) it stays in the map, inert."""

    try:
        with open(path, encoding="utf-8") as handle:
            raw = handle.read()
    except OSError:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    journal_id = parsed.get("journal_id")
    incarnation = parsed.get("incarnation")
    head_sequence = parsed.get("head_sequence")
    head_digest = parsed.get("head_digest")
    pending = parsed.get("pending", {})
    if (
        not isinstance(journal_id, str)
        or not _HEX32_RE.fullmatch(journal_id)
        or not isinstance(incarnation, str)
        or not _HEX32_RE.fullmatch(incarnation)
        or not _valid_sequence_digest_pair(head_sequence, head_digest)
        or not _valid_pending_map(pending)
    ):
        return None
    return {
        "journal_id": journal_id,
        "incarnation": incarnation,
        "head_sequence": head_sequence,
        "head_digest": head_digest,
        "pending": dict(pending),
    }


def write_witness_atomic(path: str, witness: dict[str, object]) -> None:
    """Write ``witness`` to ``path`` durably and atomically: a temp
    file in the SAME directory (so the final ``os.replace`` is an
    atomic rename on every POSIX filesystem, never a cross-device copy)
    followed by ``os.replace`` -- a reader never observes a partially-
    written witness, only the prior complete one or the new complete
    one. Raises ``OSError`` on failure; callers on the WRITE (append)
    path catch this deliberately (the journal itself is the source of
    truth, never the witness), callers on the READ path let it
    propagate (a request that cannot even record what it just proved
    should not silently pretend to have succeeded). MUST be called
    while still holding the :func:`witness_lock` this write's own
    read-modify-write cycle acquired -- releasing the lock before
    writing would reopen the exact lost-update window locking exists
    to close."""

    raw = json.dumps(witness, sort_keys=True, separators=(",", ":"))
    tmp_path = f"{path}.tmp-{uuid.uuid4().hex}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(raw)
        os.replace(tmp_path, path)
    except OSError:
        with suppress(OSError):
            os.unlink(tmp_path)
        raise


class AggregateRevisionConflict(RuntimeError):
    """A journal-is-the-aggregate compare-and-set
    (:meth:`EventStore.require_revision`) found the aggregate's revision
    had moved underneath the caller: a competing transaction committed
    between the caller's read and its ``BEGIN IMMEDIATE``. Zero writes
    happened on this connection -- the caller's transaction is still
    open when this raises and the caller (or its ``with
    database.transaction()`` block) rolls it back.

    ``current`` is the fresh read this conflict was detected from
    (:meth:`EventStore.for_aggregate`, taken on the caller's own
    transaction), so a caller that only needs "is it terminal now" or
    "what is the current phase" never re-reads. Callers map this to
    their own typed outcome -- ``account_switch``'s
    ``_cas_switch_revision`` raises ``AccountSwitchRefused("stale_phase"
    )`` unless ``current`` is terminal (then ``_SwitchSettled``); the
    watchdog returns ``None`` and re-reads next tick."""

    def __init__(
        self,
        *,
        aggregate_type: str,
        aggregate_id: str,
        expected: int,
        current: list[EventRecord],
    ) -> None:
        super().__init__(
            f"{aggregate_type} {aggregate_id} moved from revision "
            f"{expected} to {EventStore.revision(current)}"
        )
        self.aggregate_type = aggregate_type
        self.aggregate_id = aggregate_id
        self.expected = expected
        self.current = current


class EventStore:
    """Append and read events without owning transaction boundaries."""

    def __init__(self, database: Database) -> None:
        self._database = database

    def append(
        self,
        connection: sqlite3.Connection,
        event: EventInput,
    ) -> EventRecord:
        """Append an event through the caller's active transaction."""

        payload_json = json.dumps(
            event.payload,
            sort_keys=True,
            separators=(",", ":"),
        )
        cursor = connection.execute(
            "INSERT INTO events("
            "event_id, occurred_at, event_type, aggregate_type, aggregate_id, "
            "correlation_id, actor, payload_json"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event.event_id,
                event.occurred_at,
                event.event_type,
                event.aggregate_type,
                event.aggregate_id,
                event.correlation_id,
                event.actor,
                payload_json,
            ),
        )
        sequence = int(cursor.lastrowid)
        # Constant-cost repair marking (INFRA-336 finding 3): every
        # committed event advances a single durable watermark row with
        # exactly one O(1) upsert -- never a per-binding fan-out, so this
        # transaction's cost does not grow with the number of bound
        # nodes. ``graph_lifecycle.tick`` is the only place that walks
        # ``work_node_bindings``, and it does so in bounded batches.
        #
        # The watermark advances on every event, including this store's
        # own ``work_graph.reconciled`` repair events -- excluding them
        # would just hide a real event from the ledger it repairs. The
        # guard against a self-sustaining loop lives in
        # ``graph_lifecycle.reconcile_in``, which only appends a new
        # event when a binding has genuine, still-unresolved drift, not
        # on every check.
        #
        # The sqlite_master guard lets early migration fixtures (schema
        # versions before 0103) append events before this table exists.
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='work_graph_repair'"
        ).fetchone():
            connection.execute(
                "INSERT INTO work_graph_repair(singleton, event_watermark, "
                "repaired_at) VALUES (1, ?, ?) ON CONFLICT(singleton) DO "
                "UPDATE SET event_watermark=MAX(event_watermark, "
                "excluded.event_watermark)",
                (sequence, _REPAIR_EPOCH),
            )
        payload = json.loads(payload_json)
        self._advance_witness(
            connection,
            sequence=sequence,
            event_id=event.event_id,
            occurred_at=event.occurred_at,
            event_type=event.event_type,
            aggregate_type=event.aggregate_type,
            aggregate_id=event.aggregate_id,
            correlation_id=event.correlation_id,
            actor=event.actor,
            payload_json=payload_json,
        )
        return EventRecord(
            sequence=sequence,
            event_id=event.event_id,
            occurred_at=event.occurred_at,
            event_type=event.event_type,
            aggregate_type=event.aggregate_type,
            aggregate_id=event.aggregate_id,
            correlation_id=event.correlation_id,
            actor=event.actor,
            payload=payload,
        )

    def _advance_witness(
        self,
        connection: sqlite3.Connection,
        *,
        sequence: int,
        event_id: str,
        occurred_at: str,
        event_type: str,
        aggregate_type: str,
        aggregate_id: str,
        correlation_id: str | None,
        actor: str,
        payload_json: str,
    ) -> None:
        """Advance this connection's own instance-witness sidecar
        (:data:`WITNESS_SUFFIX`) to remember THIS row it just wrote,
        synchronously, on the SAME connection/transaction as the
        ``INSERT`` above (INFRA-350 correction 26da4f3, closing the gap
        where the witness could only contradict what a SEPARATE
        projection read had happened to observe -- the Merger's exact
        repro has no such read between the write and a same-inode
        overwrite).

        Correction f73d2036 DESIGN 2: this writes ONLY ``pending``,
        NEVER ``head`` itself -- at this point in ``append``, the
        caller's own transaction has NOT committed yet (and may still
        roll back), so this row is not yet a fact any reader may treat
        as durable. ``head``/``incarnation`` are left EXACTLY as this
        connection last found them (a fresh mint, with ``head`` at
        genesis, only when the witness is absent, corrupt, or names a
        DIFFERENT journal). Only a READER's independent, committed
        re-check (``remote/views.py``'s ``_resolve_incarnation``) ever
        confirms a pending entry is truly durable with the EXACT
        recorded digest before promoting it.

        Correction 56b3ed15 DESIGN A (reviewing DESIGN 2's own single
        ``pending`` SLOT, found lossy): a single slot means a rolled-
        back append UNCONDITIONALLY overwrites whatever was there --
        including an EARLIER append's entry that already committed but
        that no reader had promoted yet, permanently losing that
        committed fact. ``pending`` is now a MAP, keyed by
        ``str(sequence)``: this write only ever replaces ITS OWN
        sequence's entry, never any other's. Under the SAME
        :func:`witness_lock` this acquires for its own publication,
        this method ALSO promotes any OTHER pending entry
        (``sequence != `` the one just inserted, since that one is
        provably still uncommitted from this very call) that is
        COMMITTED-VISIBLE on this connection with the IDENTICAL digest
        -- so the map stays bounded to genuinely in-flight transactions
        even when no reader ever polls, and a longer-lived process
        cannot accumulate an unbounded backlog of already-committed-
        but-never-promoted entries.

        LOST-UPDATE SAFETY: every mutator of this sidecar -- this
        method AND ``_resolve_incarnation`` -- holds the SAME exclusive
        ``fcntl.flock`` (:func:`witness_lock`) across its ENTIRE read-
        decide-write cycle, re-reading the CURRENT on-disk state under
        the lock rather than trusting anything read before acquiring
        it. A reader that has read pending entry N but not yet
        published its promotion can never clobber a writer's
        concurrently published entry N+1 (or vice versa): the second
        locker always sees the first's completed write before making
        its own decision.

        A ROLLED-BACK transaction (this ``INSERT`` undone) leaves ITS
        OWN ``pending`` entry pointing at a row that will never exist
        -- harmless: no reader can ever confirm it (case (a), absent),
        so it is simply left inert, and a later, genuinely-committed
        append reusing the SAME sequence overwrites ONLY that one
        entry with a fresh, real digest. Every OTHER entry in the map
        -- including one for an earlier, already-committed row no
        reader had promoted yet -- is UNTOUCHED by this whole episode.
        ``head``/``incarnation`` are likewise UNTOUCHED -- exactly
        "rollback leaves witness/incarnation unchanged", now true even
        when other in-flight or committed-unpromoted entries exist
        alongside the one that rolled back.

        A witness WRITE failure (a full disk, an unwritable directory)
        is caught here and logged, NEVER raised: it must never fail the
        ``append`` itself. The durable ``events`` row (already
        committed within this same transaction once the caller's own
        transaction commits) is ALWAYS the source of truth; the witness
        is only ever a best-effort accelerant that fails closed when it
        lags or lies.
        """

        try:
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='journal_identity'"
            ).fetchone() is None:
                return  # Early migration fixture; no journal identity yet.
            journal_row = connection.execute(
                "SELECT journal_id FROM journal_identity LIMIT 1"
            ).fetchone()
            if journal_row is None:
                return
            journal_id = str(journal_row["journal_id"])

            digest = canonical_event_digest(
                {
                    "sequence": sequence,
                    "event_id": event_id,
                    "occurred_at": occurred_at,
                    "event_type": event_type,
                    "aggregate_type": aggregate_type,
                    "aggregate_id": aggregate_id,
                    "correlation_id": correlation_id,
                    "actor": actor,
                    "payload_json": payload_json,
                }
            )

            path = witness_path(witness_database_file(connection))
            with witness_lock(path):
                existing = read_witness(path)
                if existing is not None and existing["journal_id"] == journal_id:
                    incarnation = str(existing["incarnation"])
                    head_sequence = int(existing["head_sequence"])  # type: ignore[arg-type]
                    head_digest = str(existing["head_digest"])
                    pending = dict(existing["pending"])  # type: ignore[arg-type]
                else:
                    incarnation = uuid.uuid4().hex
                    head_sequence = 0
                    head_digest = ""
                    pending = {}

                # Publish THIS row's own entry -- replaces only this
                # exact sequence's slot, never any other.
                pending[str(sequence)] = digest

                # Promote any OTHER pending entry this connection can
                # ALREADY see committed, with the identical digest --
                # bounds the map even without a reader ever polling.
                for other_key in list(pending.keys()):
                    other_sequence = int(other_key)
                    if other_sequence == sequence:
                        continue  # our own row, still uncommitted here
                    other_digest = pending[other_key]
                    current = _committed_digest_at_sequence(
                        connection, other_sequence
                    )
                    if current == other_digest:
                        if other_sequence > head_sequence:
                            head_sequence = other_sequence
                            head_digest = other_digest
                        del pending[other_key]
                    elif current == "" and other_sequence < head_sequence:
                        # Absent AND already superseded by a later,
                        # confirmed head -- stale, drop it. (Absent but
                        # NOT yet superseded is left alone: still
                        # genuinely in flight, or awaiting a reader.)
                        del pending[other_key]
                    # else: present with a DIFFERENT digest -- a
                    # contradiction. Left as-is deliberately: rotating
                    # the incarnation is exclusively a READER decision
                    # (``_resolve_incarnation``), never made from the
                    # write path.

                write_witness_atomic(
                    path,
                    {
                        "journal_id": journal_id,
                        "incarnation": incarnation,
                        "head_sequence": head_sequence,
                        "head_digest": head_digest,
                        "pending": pending,
                    },
                )
        except OSError:
            logger.warning(
                "failed to advance the projection instance witness for "
                "event %s at sequence %s; the durable event itself was "
                "still committed normally",
                event_id,
                sequence,
                exc_info=True,
            )

    def list_after(self, sequence: int) -> list[EventRecord]:
        """Return events in durable sequence order."""

        rows = self._database.execute(
            "SELECT sequence, event_id, occurred_at, event_type, aggregate_type, "
            "aggregate_id, correlation_id, actor, payload_json "
            "FROM events WHERE sequence > ? ORDER BY sequence",
            (sequence,),
        ).fetchall()
        return [record_from_row(row) for row in rows]

    @staticmethod
    def for_aggregate(
        executor: Database | sqlite3.Connection,
        aggregate_type: str,
        aggregate_id: str,
    ) -> list[EventRecord]:
        """Every journaled event of one aggregate, sequence-ordered --
        the per-aggregate journal read shared by every "journal-is-the-
        aggregate" compare-and-set (INFRA-376 slice A; see
        :meth:`require_revision`). ``executor`` is read on directly, so
        passing the caller's own open ``sqlite3.Connection`` inside a
        ``with database.transaction()`` block sees that transaction's
        own writes; passing a :class:`Database` reads outside any
        explicit transaction, same as :meth:`list_after`."""

        rows = executor.execute(
            "SELECT sequence, event_id, occurred_at, event_type, "
            "aggregate_type, aggregate_id, correlation_id, actor, "
            "payload_json FROM events "
            "WHERE aggregate_type = ? AND aggregate_id = ? "
            "ORDER BY sequence",
            (aggregate_type, aggregate_id),
        ).fetchall()
        return [record_from_row(row) for row in rows]

    @staticmethod
    def revision(events: Sequence[EventRecord]) -> int:
        """An aggregate's revision: the ``events.sequence`` of its
        newest journaled event, or ``0`` for an aggregate with no
        events yet. What every journal-is-the-aggregate compare-and-set
        checks -- equivalent, for an append-only aggregate no other
        writer ever prunes, to the sequence-based revision named in
        the review contract (docs/review-contract.md section 1)."""

        return events[-1].sequence if events else 0

    @staticmethod
    def require_revision(
        connection: sqlite3.Connection,
        aggregate_type: str,
        aggregate_id: str,
        expected: int,
    ) -> list[EventRecord]:
        """The transactional revision compare-and-set (INFRA-376 slice
        A): re-read the aggregate on the caller's OWN open connection
        -- this must be called inside a ``with database.transaction()``
        block, after ``BEGIN IMMEDIATE`` has taken the write lock, so
        the read below sees every write any earlier-committing
        transaction made -- and require its revision to still equal
        ``expected`` (the revision the caller derived its decision
        from, normally :meth:`revision` applied to an earlier,
        untransacted read).

        Equal -> returns the (identical) current events; the caller
        proceeds to write in this same transaction. Unequal -> raises
        :class:`AggregateRevisionConflict` with the fresh read attached
        as ``current`` and writes nothing on this connection -- the
        caller's transaction rolls back (or the caller catches this and
        maps it to a typed refusal/settlement before any write, as
        ``account_switch._cas_switch_revision`` does)."""

        current = EventStore.for_aggregate(connection, aggregate_type, aggregate_id)
        if EventStore.revision(current) == expected:
            return current
        raise AggregateRevisionConflict(
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            expected=expected,
            current=current,
        )

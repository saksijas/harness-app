"""SQLite lifecycle, migrations, and explicit transactions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: How long a connection waits for a competing writer (INFRA-407). The
#: daemon and several CLI processes write one ``state.db``; every write
#: transaction is short, so a contended ``BEGIN IMMEDIATE`` should wait
#: its turn, not fail with ``database is locked``. One value serves the
#: daemon and the CLI: a wait lasts only as long as the other writer's
#: transaction, so the bound is reached only when a writer is stuck.
DEFAULT_BUSY_TIMEOUT_MS = 30_000
BUSY_TIMEOUT_ENV = "HARNESS_DB_BUSY_TIMEOUT_MS"
MAX_BUSY_TIMEOUT_MS = 600_000
#: Claude Code kills a hook that outruns its registered budget (10 s for
#: subagent-gate, 15 s for first-turn-gate) and treats the kill as a
#: NON-blocking error, so a gate that waited the full default behind a
#: stuck writer would fail OPEN. Hook gates therefore wait less than
#: their budget and still refuse closed on ``database is locked``.
HOOK_GATE_BUSY_TIMEOUT_MS = 5_000


def resolve_busy_timeout_ms() -> int:
    """The busy timeout every :meth:`Database.open` connection gets:
    ``HARNESS_DB_BUSY_TIMEOUT_MS`` when it is a non-negative integer,
    otherwise the 30-second default."""

    raw = os.environ.get(BUSY_TIMEOUT_ENV, "").strip()
    if raw.isascii() and raw.isdigit():
        # Bounded: sqlite stores busy_timeout as a C int, so an absurd
        # value would silently read back as 0 (no waiting at all).
        return min(int(raw), MAX_BUSY_TIMEOUT_MS)
    return DEFAULT_BUSY_TIMEOUT_MS


class MigrationIncompatible(RuntimeError):
    """A database holds an existing definition that the accepted lineage
    cannot reconcile; nothing was changed (INFRA-320)."""


class MigrationBlocked(RuntimeError):
    """A migration found data it cannot deterministically resolve on its
    own; nothing was changed (INFRA-349, Sol correction 518079a3 packet
    3). Distinct from :class:`MigrationIncompatible` (an existing
    DEFINITION accepted lineage cannot reconcile): this is genuinely
    ambiguous DATA -- the migration has an actionable, resolvable path
    for the ordinary case and only raises this for the case it refuses
    to guess at."""


class MigrationLineageAmbiguous(MigrationBlocked):
    """The durable schema does not unambiguously identify which historical
    meaning a recorded migration version carries, so neither the current
    migration nor a compatibility repair may run; nothing was changed
    (INFRA-364, Sol correction 624cc649 packet 1). ``reason`` is the
    stable typed reason string every refusal of this class carries."""

    reason = "migration_lineage_ambiguous"


class MigrationLockTimeout(MigrationBlocked):
    """A competing connection still held the write lock when the runner's
    own ``busy_timeout`` elapsed on ``BEGIN IMMEDIATE`` for a migration or
    the version-116 custody-lineage recovery step; nothing was changed --
    the failed ``BEGIN IMMEDIATE`` never opened a transaction, so there is
    nothing to roll back (INFRA-364). Distinct from every other
    :class:`MigrationBlocked` case: this is not ambiguous data or an
    incompatible definition, only a competing opener that has not
    released the lock yet, so the caller may retry. ``reason`` is the
    stable typed reason string; ``version`` is the migration version the
    runner was attempting to take the lock for."""

    reason = "migration_lock_timeout"

    def __init__(self, version: int) -> None:
        self.version = version
        super().__init__(
            f"migration_lock_timeout: timed out waiting for the write "
            f"lock to apply migration {version}"
        )


class MigrationSelfRolledBack(MigrationBlocked):
    """A migration script issued its own bare ``ROLLBACK`` (translated by
    :func:`_within_runner_transaction` to unwind exactly the script's own
    savepoint, never the runner's outer transaction); nothing from the
    script is durable, so it must not be recorded as applied -- the
    runner refuses before its own ``COMMIT`` or any later statement in the
    script runs, and the whole outer transaction (including any
    compatibility step already applied for this version) rolls back with
    it (INFRA-364). ``reason`` is the stable typed reason string;
    ``version`` is the migration version whose script rolled itself
    back."""

    reason = "migration_self_rolled_back"

    def __init__(self, version: int) -> None:
        self.version = version
        super().__init__(
            f"migration_self_rolled_back: migration {version}'s script "
            "issued its own ROLLBACK; refusing to record it as applied"
        )


#: The accepted migration directory. A module global (not an inline
#: ``Path(__file__)``) so a test can point the runner at a copy of the
#: lineage plus a probe migration without touching the shipped files.
_MIGRATIONS_DIR = Path(__file__).with_name("migrations")

_SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_LEDGER_INSERT = re.compile(r"^\s*INSERT\s+INTO\s+schema_migrations\b", re.I)


def _strip_sql_comments(text: str) -> str:
    return _SQL_COMMENT.sub(" ", text)


def _migration_statements(script: str) -> list[str]:
    """Split a migration script into its individual statements, comments
    attached to the statement they precede. Boundaries are decided by
    :func:`sqlite3.complete_statement` (SQLite's own tokenizer: a ``;``
    inside a comment, a string literal, or a trigger body never ends a
    statement), so the split is exactly the one ``executescript`` would
    make -- it is only made explicit so the runner can execute the
    statements INSIDE its own transaction (see
    :meth:`Database._apply_migrations`)."""

    statements: list[str] = []
    buffer: list[str] = []
    for char in script:
        buffer.append(char)
        if char == ";" and sqlite3.complete_statement("".join(buffer)):
            statements.append("".join(buffer))
            buffer = []
    statements.append("".join(buffer))
    return [
        statement
        for statement in statements
        if _strip_sql_comments(statement).strip()
    ]


def _statement_head(statement: str) -> str:
    """The first keyword of a statement, comments stripped, upper-cased."""

    tokens = _strip_sql_comments(statement).replace(";", " ").split()
    return tokens[0].upper() if tokens else ""


def _is_bare_rollback(statement: str) -> bool:
    tokens = _strip_sql_comments(statement).replace(";", " ").upper().split()
    return tokens in (["ROLLBACK"], ["ROLLBACK", "TRANSACTION"])


#: The runner's own nested savepoint name, reused everywhere
#: :func:`_within_runner_transaction` translates a script's transaction
#: wrapper -- reliably known here since the runner names it, never derived
#: from the script.
_MIGRATION_SAVEPOINT = "migration_script"

#: SQLite error names for a ``BEGIN IMMEDIATE`` that failed only because a
#: competing connection still held the write lock when ``busy_timeout``
#: elapsed -- never a schema or syntax defect, so this is the exhaustive
#: set the runner treats as retryable (INFRA-364).
_LOCK_WAIT_ERROR_NAMES = frozenset({"SQLITE_BUSY", "SQLITE_LOCKED"})


def _within_runner_transaction(statement: str) -> tuple[str, ...]:
    """Translate a script's own transaction wrappers into the runner's
    nested savepoint: the runner already holds ``BEGIN IMMEDIATE`` (so the
    script cannot start a second transaction), and the runner's own
    ``COMMIT`` is what makes the script durable.

    A bare ``ROLLBACK`` (or ``ROLLBACK TRANSACTION``) is the same hazard
    in reverse: taken literally it would roll back the RUNNER's whole
    outer transaction -- the ``BEGIN IMMEDIATE``, any compatibility step,
    and every statement already applied earlier in this same script --
    not just the script's own work. It is translated to rolling back to,
    then releasing, this same named savepoint, which undoes exactly the
    script's own effects since its ``BEGIN`` while leaving the runner's
    outer transaction open and intact, so translation always returns one
    or more statements (never a bare passthrough for this head). A script
    that rolls itself back this way has produced no durable effect, so
    :meth:`Database._apply_migrations` must not let it be recorded as
    applied: it detects this translated case and raises
    :class:`MigrationSelfRolledBack` typed, before running its own
    ``COMMIT`` or any statement that follows the ``ROLLBACK`` in the
    script.

    Every other statement passes through unchanged."""

    head = _statement_head(statement)
    if head == "BEGIN":
        return (f"SAVEPOINT {_MIGRATION_SAVEPOINT}",)
    if head in {"COMMIT", "END"}:
        return (f"RELEASE {_MIGRATION_SAVEPOINT}",)
    if _is_bare_rollback(statement):
        return (
            f"ROLLBACK TO SAVEPOINT {_MIGRATION_SAVEPOINT}",
            f"RELEASE {_MIGRATION_SAVEPOINT}",
        )
    return (statement,)


def is_lock_wait_timeout(error: sqlite3.OperationalError) -> bool:
    """True only for the busy-timeout-exceeded variants of a failed
    ``BEGIN IMMEDIATE`` (SQLite error codes ``SQLITE_BUSY``/
    ``SQLITE_LOCKED``), matched by SQLite's own error code -- Python 3.11+
    sets ``sqlite_errorname`` on every :class:`sqlite3.OperationalError`.
    Falls back to matching the message only if that attribute is absent,
    so an unrelated ``OperationalError`` (a real schema or syntax defect)
    is never misclassified as retryable."""

    error_name = getattr(error, "sqlite_errorname", None)
    if error_name is not None:
        return error_name in _LOCK_WAIT_ERROR_NAMES
    message = str(error)
    return "database is locked" in message or "database table is locked" in message


def _begin_immediate_or_refuse(connection: sqlite3.Connection, version: int) -> None:
    """Take the runner's write lock for migration ``version`` (or 116's
    custody-lineage recovery step), translating a busy_timeout exceeded
    against a competing opener into the typed, retryable
    :class:`MigrationLockTimeout` -- zero writes, since the failed
    ``BEGIN IMMEDIATE`` never opened a transaction. Any other
    ``OperationalError`` (a real schema or syntax defect) re-raises
    unchanged."""

    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as error:
        if is_lock_wait_timeout(error):
            raise MigrationLockTimeout(version) from error
        raise


def _recorded_versions(connection: sqlite3.Connection) -> set[int]:
    """The exact set of versions in ``schema_migrations`` as of this read
    on this connection (empty before migration 0001 creates the table)."""

    exists = connection.execute(
        "SELECT count(*) FROM sqlite_master "
        "WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()[0]
    if not exists:
        return set()
    return {
        int(row[0])
        for row in connection.execute("SELECT version FROM schema_migrations")
    }


@contextmanager
def _savepoint(connection: sqlite3.Connection, name: str) -> Iterator[None]:
    """A compatibility step's own atomic boundary, nested inside the
    runner's transaction (a ``SAVEPOINT`` outside any transaction starts
    one, so a step also stays atomic when driven standalone)."""

    connection.execute(f"SAVEPOINT {name}")
    try:
        yield
    except BaseException:
        connection.execute(f"ROLLBACK TO {name}")
        connection.execute(f"RELEASE {name}")
        raise
    else:
        connection.execute(f"RELEASE {name}")


#: INFRA-320 schema-95 carry: the three nullable TEXT columns an emergency
#: runtime's own migration 84 added to ``handoff_execution_permits`` in
#: production. Accepted lineage never carried an 0084, so a supported
#: predecessor may sit at accepted 93 or 94 either WITH these columns (the
#: emergency 84 applied earlier, ledger row 84 preserved) or WITHOUT them.
_HANDOFF_PERMIT_CARRIED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("adapter_name", "TEXT"),
    ("enforcement_ready_at", "TEXT"),
    ("first_action_class", "TEXT"),
)


def _carry_handoff_permit_columns(connection: sqlite3.Connection) -> None:
    """Version-95 compatibility step: converge ``handoff_execution_permits``
    on the live schema-95 shape without duplicating or rewriting anything.

    Every existing column is validated FIRST -- an already-present column
    must be the same nullable, default-less ``TEXT`` definition production
    holds, else :class:`MigrationIncompatible` is raised before any write --
    and only then are the missing ones added, all inside one immediate
    transaction so a failure leaves the table, its data, and the ledger
    exactly as found. Replaying on a database that already carries the
    columns is a no-op. Ledger rows (including an emergency row 84) are
    never touched.
    """

    definitions = {
        str(row[1]): row
        for row in connection.execute(
            "PRAGMA table_info('handoff_execution_permits')"
        ).fetchall()
    }
    if not definitions:
        raise MigrationIncompatible(
            "handoff_execution_permits is missing; accepted lineage through "
            "schema 93 must be applied before the schema-95 carry"
        )
    missing: list[tuple[str, str]] = []
    for name, declared_type in _HANDOFF_PERMIT_CARRIED_COLUMNS:
        row = definitions.get(name)
        if row is None:
            missing.append((name, declared_type))
            continue
        existing_type = str(row[2] or "").strip().upper()
        not_null = int(row[3] or 0)
        default = row[4]
        primary = int(row[5] or 0)
        if (
            existing_type != declared_type
            or not_null != 0
            or default is not None
            or primary != 0
        ):
            raise MigrationIncompatible(
                f"handoff_execution_permits.{name} already exists as "
                f"{existing_type or 'untyped'!s}"
                f"{' NOT NULL' if not_null else ''}"
                f"{' DEFAULT ' + str(default) if default is not None else ''}"
                f"{' PRIMARY KEY' if primary else ''}; the schema-95 carry "
                f"requires a nullable, default-less {declared_type} column "
                "and refuses to alter an incompatible definition"
            )
    if not missing:
        return
    with _savepoint(connection, "carry_handoff_permit_columns"):
        for name, declared_type in missing:
            connection.execute(
                f"ALTER TABLE handoff_execution_permits ADD COLUMN {name} "
                f"{declared_type}"
            )


def _refuse_cross_project_packet_dependency_edges(
    connection: sqlite3.Connection,
) -> None:
    """Version-108 compatibility step (Sol correction 3039b114, INFRA-280
    packet 3 rework): runs BEFORE ``0108_packet_dependency_edges.sql``'s
    own backfill.

    Packet dependency edges use the SAME ``kind='prerequisite'`` meaning
    ``WorkGraphStore.upsert_edge_in`` already writes by default for
    every other prerequisite edge -- there is only ever one durable
    prerequisite meaning, so no kind translation or normalization is
    ever needed here. The one remaining hazard is that ``work_edges``
    is globally keyed by ``(from_node, to_node)`` alone: a pre-108
    database can already hold a row for the EXACT
    ``packet:<dependency> -> packet:<dependent>`` endpoint pair that
    0108's backfill is about to derive from ``depends_on_json``. When
    that pre-existing row belongs to the SAME project the packet
    dependency already names, 0108's own ``INSERT OR IGNORE`` correctly
    leaves it untouched -- one canonical row, already the meaning every
    reader expects. When it belongs to a DIFFERENT project, it is a
    genuine ownership conflict: silently leaving it (0108's own
    ``INSERT OR IGNORE`` is a no-op for an existing key) would hide the
    packet dependency from every packet reader forever, since nothing
    else would ever attempt to write that same key again. Every such
    conflict is collected and, if any exist,
    :class:`MigrationIncompatible` is raised BEFORE any row is written
    -- the whole 108 upgrade (this step and 0108's own script) never
    starts, leaving the database exactly as found (still at its
    pre-108 version). This step itself makes zero writes.
    """

    candidate_pairs = connection.execute(
        "SELECT DISTINCT "
        "'packet:' || dependency.value AS from_node, "
        "'packet:' || subagent_packets.packet_id AS to_node, "
        "subagent_packets.project_key AS owner_project_key "
        "FROM subagent_packets, "
        "json_each(subagent_packets.depends_on_json) AS dependency "
        "WHERE json_valid(subagent_packets.depends_on_json) "
        "AND dependency.value IS NOT NULL AND dependency.value != ''"
    ).fetchall()
    if not candidate_pairs:
        return

    conflicts: list[str] = []
    for row in candidate_pairs:
        from_node = str(row["from_node"])
        to_node = str(row["to_node"])
        owner_project_key = str(row["owner_project_key"])
        existing = connection.execute(
            "SELECT project_key FROM work_edges "
            "WHERE from_node = ? AND to_node = ?",
            (from_node, to_node),
        ).fetchone()
        if existing is None:
            continue
        existing_project_key = str(existing["project_key"])
        if existing_project_key != owner_project_key:
            conflicts.append(
                f"{from_node!r} -> {to_node!r} is owned by project "
                f"{existing_project_key!r} but the packet dependency "
                f"backfill requires project {owner_project_key!r}"
            )

    if conflicts:
        raise MigrationIncompatible(
            "migration 0108: refusing to backfill packet dependency "
            "edge(s) owned by another project -- would silently hide "
            "the dependency: " + "; ".join(conflicts)
        )


def _quarantine_duplicate_parent_facts(connection: sqlite3.Connection) -> None:
    """Version-109 compatibility step (Sol correction 518079a3, INFRA-349
    packet 3; extended by Sol correction 819f87ec, packet 1, Important):
    runs BEFORE ``0109_work_edge_kind_identity.sql``'s own table rebuild
    installs ``work_edges_single_parent_idx`` -- the partial UNIQUE
    index enforcing at most one ``kind='parent'`` row per ``from_node``.

    A pre-109 database's ``work_edges`` table was keyed by
    ``(from_node, to_node)`` alone, and the old supported
    ``WorkGraphStore.upsert_edge_in`` checked/upserted each endpoint
    pair independently -- so it can legally already hold more than one
    ``kind='parent'`` row for the SAME ``from_node`` (each naming a
    different ``to_node``), a shape the new index can no longer accept.
    Letting ``CREATE UNIQUE INDEX`` fail with a raw
    ``sqlite3.IntegrityError`` gives a resolvable duplicate zero chance
    to be resolved and a genuine ambiguity zero explanation, so this
    step validates EVERY ``from_node`` that carries a ``kind='parent'``
    row -- a lone (singleton) row exactly as much as a duplicate group
    -- against the packet's own durable identity first, deterministically:

    * the child must be a packet (``packet:<packet_id>``) -- anything
      else is not a shape this step knows how to resolve;
    * that packet's row must exist in ``subagent_packets``;
    * exactly one of the ``from_node``'s ``kind='parent'`` rows must
      point to ``issue:<that row's issue_id>`` -- the packet's OWN
      declared parent issue is the one canonical fact; for a singleton
      ``from_node`` this means its ONE row must already be that exact
      pair, not merely "the only candidate" -- every other row (if
      any) is a discarded duplicate;
    * that ONE canonical-looking row's own ``project_key`` must equal
      ``subagent_packets.project_key`` for this packet (Sol correction
      69e54e2a, packet 2, Important) -- issue:/packet: node ids are
      shared grammar across projects, so a foreign project could
      already durably hold a row that merely LOOKS canonical (right
      ``to_node``, wrong owner); matching the issue id alone is not
      proof of ownership. This applies identically whether the
      ``from_node`` has one row or several -- a schema-108 database
      holding exactly ONE ``kind='parent'`` row for a packet, owned by
      the wrong project, is just as much a silent ownership defect as a
      duplicate group would be, and migration 0109's own rebuild never
      re-derives ownership -- it would simply carry that foreign row
      forward as the packet's sole durable parent (Sol correction
      819f87ec, packet 1, Important).

    Every ``from_node`` is validated in ONE pass before any row is
    touched: if any fails any of the conditions above,
    :class:`MigrationBlocked` is raised -- naming the offending
    ``from_node`` and every one of its ``to_node`` rows -- and NOTHING
    is written, singleton or duplicate alike: there is no deterministic
    repair for a singleton mismatch (unlike a duplicate group, a lone
    row gives this step no second, same-``from_node`` candidate to
    prefer instead -- discarding the only row would silently delete the
    packet's sole parent fact, and keeping it would silently keep the
    wrong owner; owner drift is not decidable from the row alone, so
    this step never guesses and always fails closed). The whole 109
    upgrade (this step and 0109's own script) never starts, leaving the
    database exactly as found, still at its pre-109 version -- byte for
    byte, singleton rows included -- so ``Database.open`` fails with
    this actionable domain error rather than a raw
    ``sqlite3.IntegrityError`` surfacing from deep inside the rebuild
    (duplicate groups) or a silently-carried-forward foreign owner
    (singletons).

    Only once every ``from_node`` resolves cleanly are the non-canonical
    rows of any DUPLICATE group deleted and an ``events`` row
    (``work_graph.parent_fact_quarantined``, naming
    ``from_node``/``to_node``/``project_key``) recorded for each one, in
    the SAME connection/transaction as the deletes -- the ``events``
    table exists from migration 0001, well before 109 -- so the
    discarded fact is never silently lost, only ever explicitly
    quarantined. A validly-owned singleton has nothing to discard: it is
    the canonical row already, so no delete and no quarantine event are
    recorded for it. A database with no duplicate ``kind='parent'``
    group and no singleton mismatch at all (the overwhelming majority,
    and every freshly bootstrapped one) takes zero action.
    """

    groups = connection.execute(
        "SELECT from_node FROM work_edges WHERE kind = 'parent' GROUP BY from_node"
    ).fetchall()
    if not groups:
        return

    resolutions: list[tuple[str, str, list[sqlite3.Row]]] = []
    for group in groups:
        from_node = str(group["from_node"])
        rows = connection.execute(
            "SELECT to_node, project_key, created_at FROM work_edges "
            "WHERE from_node = ? AND kind = 'parent'",
            (from_node,),
        ).fetchall()
        described_rows = ", ".join(str(row["to_node"]) for row in rows)
        singleton = len(rows) == 1
        if not from_node.startswith("packet:"):
            raise MigrationBlocked(
                f"migration 0109: {from_node!r} carries {len(rows)} "
                f"kind='parent' rows ({described_rows}) but is not a "
                "packet node -- no rule resolves a canonical parent for "
                "a non-packet child; refusing before the rebuild"
            )
        packet_id = from_node[len("packet:") :]
        packet_row = connection.execute(
            "SELECT issue_id, project_key FROM subagent_packets "
            "WHERE packet_id = ?",
            (packet_id,),
        ).fetchone()
        if packet_row is None:
            raise MigrationBlocked(
                f"migration 0109: {from_node!r} carries {len(rows)} "
                f"kind='parent' rows ({described_rows}) but no "
                f"subagent_packets row {packet_id!r} exists to resolve "
                "the canonical parent; refusing before the rebuild"
            )
        canonical_to_node = f"issue:{packet_row['issue_id']}"
        owner_project_key = str(packet_row["project_key"])
        matches = [row for row in rows if str(row["to_node"]) == canonical_to_node]
        if not matches:
            raise MigrationBlocked(
                f"migration 0109: {from_node!r} carries {len(rows)} "
                f"kind='parent' rows ({described_rows}) and none of them "
                f"is its packet's declared parent {canonical_to_node!r} "
                "-- refusing to guess a canonical parent before the "
                "rebuild"
            )
        if len(matches) > 1:
            raise MigrationBlocked(
                f"migration 0109: {from_node!r} carries {len(rows)} "
                f"kind='parent' rows ({described_rows}) and its packet's "
                f"declared parent {canonical_to_node!r} is not uniquely "
                "among them -- refusing to guess a canonical parent "
                "before the rebuild"
            )
        # Sol correction 69e54e2a (packet 2, Important): the packet's
        # own declared issue_id uniquely picking out a row above only
        # proves that row names the RIGHT issue -- it never compared
        # that row's ``project_key`` to the packet's own
        # ``subagent_packets.project_key``. issue:/packet: node ids are
        # shared grammar across projects, so a foreign project could
        # already durably hold the canonical-looking
        # ``packet:<id> -> issue:<issue_id>`` row while this packet
        # belongs to a different project entirely -- retaining that
        # row as canonical would upgrade successfully while silently
        # keeping a foreign-owned parent fact forever. Fail closed,
        # before any mutation, when the owners disagree.
        canonical_match = matches[0]
        canonical_project_key = str(canonical_match["project_key"])
        if canonical_project_key != owner_project_key:
            raise MigrationBlocked(
                f"migration 0109: {from_node!r}'s canonical parent "
                f"{canonical_to_node!r} is owned by project "
                f"{canonical_project_key!r} but packet {packet_id!r} "
                f"belongs to project {owner_project_key!r} -- refusing "
                "to retain a foreign-owned canonical row before the "
                "rebuild"
            )
        if singleton:
            # The lone row IS the canonical, correctly-owned fact --
            # nothing to discard and nothing to quarantine.
            continue
        discarded = [row for row in rows if str(row["to_node"]) != canonical_to_node]
        resolutions.append((from_node, canonical_to_node, discarded))

    if not resolutions:
        return

    with _savepoint(connection, "quarantine_duplicate_parent_facts"):
        for from_node, _canonical_to_node, discarded in resolutions:
            for row in discarded:
                to_node = str(row["to_node"])
                project_key = str(row["project_key"])
                connection.execute(
                    "DELETE FROM work_edges WHERE from_node = ? AND "
                    "to_node = ? AND kind = 'parent'",
                    (from_node, to_node),
                )
                connection.execute(
                    "INSERT INTO events(event_id, occurred_at, event_type, "
                    "aggregate_type, aggregate_id, correlation_id, actor, "
                    "payload_json) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
                    (
                        uuid.uuid4().hex,
                        datetime.now(UTC).isoformat(),
                        "work_graph.parent_fact_quarantined",
                        "work_edge",
                        f"{from_node}->{to_node}",
                        "migration:0109",
                        json.dumps(
                            {
                                "from_node": from_node,
                                "to_node": to_node,
                                "project_key": project_key,
                            },
                            sort_keys=True,
                        ),
                    ),
                )


# --- INFRA-364 (Sol correction 624cc649): custody lineage and 0116 identity --

#: The two objects accepted migration 0115 (``0115_journal_identity.sql``)
#: installs, and the three objects 0116 (``0116_ci_repair_custody.sql``)
#: installs. INFRA-364 commit 5640397 historically shipped 0116's exact
#: custody DDL under the version number 115, so a database that applied it
#: records 115 while holding the CUSTODY objects and none of the journal
#: ones -- the version number alone no longer identifies what 115 means.
_MIGRATION_0115_JOURNAL = "0115_journal_identity.sql"
_MIGRATION_0116_CUSTODY = "0116_ci_repair_custody.sql"
_JOURNAL_IDENTITY_OBJECTS: tuple[str, ...] = (
    "journal_identity",
    "journal_prune_proofs",
)
_CI_REPAIR_CUSTODY_OBJECTS: tuple[str, ...] = (
    "ci_repair_custody",
    "ci_repair_custody_live_idx",
    "ci_repair_custody_pr_idx",
)
#: Pinned durable-identity fingerprints (:func:`_shape_fingerprint` over
#: :func:`_object_shape` of each object above, built from the migration
#: file in a scratch in-memory database). They bind the shipped migration
#: files to the exact schema this module classifies against: an edit to
#: either file, or a drifted normalization, fails closed here rather than
#: silently reclassifying a lineage. ``tests/test_db.py`` pins the same
#: values independently of both files.
_JOURNAL_IDENTITY_SHAPE_SHA256 = (
    "ea730f540ae5932155627ef6201c900859efc8c6aa918e05f248605183627966"
)
_CI_REPAIR_CUSTODY_SHAPE_SHA256 = (
    "76790d7792f37bf9b30f62ddea9b701c34fddafbb0f130c6d41b6ee161626198"
)
_JOURNAL_RECONCILED_EVENT = "schema.journal_identity_reconciled"


def _normalize_sql(sql: str) -> str:
    """Deterministic form of a ``sqlite_master.sql`` text: comments removed,
    whitespace collapsed, no space around ``(``, ``)`` and ``,``, and
    everything OUTSIDE single-quoted string literals lower-cased (SQLite
    keywords and identifiers are case-insensitive; literals such as the
    CHECK constraints' state names are not). SQLite itself already drops
    ``IF NOT EXISTS`` from the stored text."""

    parts = _strip_sql_comments(sql).split("'")
    for index in range(0, len(parts), 2):
        piece = " ".join(parts[index].split()).lower()
        parts[index] = re.sub(r"\s*([(),])\s*", r"\1", piece)
    return "'".join(parts).strip()


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _object_shape(connection: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    """The durable identity of one schema object, or ``None`` when absent.

    A table: every ``PRAGMA table_info`` column (name, declared type,
    NOT NULL, default expression, primary-key position) plus its
    normalized ``sqlite_master`` DDL (which is what carries the CHECK
    constraints). An index: the table it is defined ON (ownership),
    ``PRAGMA index_list`` uniqueness and partial flags, every ``PRAGMA
    index_xinfo`` column (name, direction, collation, key/auxiliary), plus
    the normalized DDL (which is what carries the partial predicate).
    """

    row = connection.execute(
        "SELECT type, tbl_name, sql FROM sqlite_master WHERE name = ?", (name,)
    ).fetchone()
    if row is None:
        return None
    kind, table, sql = str(row[0]), str(row[1]), row[2]
    shape: dict[str, Any] = {"type": kind, "sql": _normalize_sql(str(sql or ""))}
    if kind == "table":
        shape["columns"] = [
            [
                str(column[1]).lower(),
                str(column[2] or "").upper(),
                int(column[3] or 0),
                None if column[4] is None else " ".join(str(column[4]).split()),
                int(column[5] or 0),
            ]
            for column in connection.execute(
                f"PRAGMA table_info({_quote_identifier(name)})"
            )
        ]
    elif kind == "index":
        listing = {
            str(entry[1]): entry
            for entry in connection.execute(
                f"PRAGMA index_list({_quote_identifier(table)})"
            )
        }
        entry = listing.get(name)
        shape["table"] = table.lower()
        shape["unique"] = None if entry is None else int(entry[2])
        shape["partial"] = None if entry is None else int(entry[4])
        shape["columns"] = [
            [
                None if column[2] is None else str(column[2]).lower(),
                int(column[3]),
                str(column[4]).lower(),
                int(column[5]),
            ]
            for column in connection.execute(
                f"PRAGMA index_xinfo({_quote_identifier(name)})"
            )
        ]
    return shape


def _shape_fingerprint(shapes: dict[str, dict[str, Any] | None]) -> str:
    return hashlib.sha256(
        json.dumps(shapes, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _expected_shapes(
    migration_name: str, objects: tuple[str, ...], pinned_fingerprint: str
) -> dict[str, dict[str, Any] | None]:
    """The shapes ``migration_name`` installs, taken from a scratch
    in-memory database it is applied to, and proven against the pinned
    fingerprint before anything is classified against them."""

    script = (_MIGRATIONS_DIR / migration_name).read_text(encoding="utf-8")
    scratch = sqlite3.connect(":memory:")
    try:
        scratch.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, "
            "applied_at TEXT NOT NULL)"
        )
        scratch.executescript(script)
        shapes = {name: _object_shape(scratch, name) for name in objects}
    finally:
        scratch.close()
    actual = _shape_fingerprint(shapes)
    if actual != pinned_fingerprint:
        raise MigrationIncompatible(
            f"{migration_name} installs schema fingerprint {actual}, not the "
            f"pinned {pinned_fingerprint}; the shipped migration file or the "
            "identity normalization changed, refusing to classify any "
            "database against it"
        )
    return shapes


def _shape_mismatch(
    name: str, expected: dict[str, Any], actual: dict[str, Any]
) -> str | None:
    """Why an existing object is NOT equivalent to the expected one, or
    ``None`` when it is (every structural aspect, then the normalized DDL
    that carries CHECK constraints and partial predicates)."""

    if actual["type"] != expected["type"]:
        return f"{name} exists as a {actual['type']}, expected a {expected['type']}"
    if expected["type"] == "table" and actual["columns"] != expected["columns"]:
        return (
            f"{name} columns (name, type, not null, default, pk) are "
            f"{actual['columns']!r}, expected {expected['columns']!r}"
        )
    if expected["type"] == "index":
        if actual["table"] != expected["table"]:
            return (
                f"{name} is owned by table {actual['table']!r}, expected "
                f"{expected['table']!r}"
            )
        if actual["unique"] != expected["unique"]:
            return (
                f"{name} uniqueness is {actual['unique']!r}, expected "
                f"{expected['unique']!r}"
            )
        if actual["columns"] != expected["columns"]:
            return (
                f"{name} indexed columns are {actual['columns']!r}, expected "
                f"{expected['columns']!r}"
            )
        if actual["partial"] != expected["partial"]:
            return (
                f"{name} partial flag is {actual['partial']!r}, expected "
                f"{expected['partial']!r}"
            )
    if actual["sql"] != expected["sql"]:
        return (
            f"{name} definition {actual['sql']!r} differs from the expected "
            f"{expected['sql']!r} (CHECK constraints or partial predicate)"
        )
    return None


def _install_journal_identity(
    connection: sqlite3.Connection,
    *,
    actor: str,
    custody_fingerprint: str,
) -> None:
    """Install accepted 0115's journal objects on a database whose ledger
    already records 115 with the historical custody meaning, and journal
    the repair. Runs inside the caller's transaction; never touches the
    ledger (the row is not edited, the repair is recorded as an
    ``events`` row instead)."""

    expected = _expected_shapes(
        _MIGRATION_0115_JOURNAL,
        _JOURNAL_IDENTITY_OBJECTS,
        _JOURNAL_IDENTITY_SHAPE_SHA256,
    )
    script = (_MIGRATIONS_DIR / _MIGRATION_0115_JOURNAL).read_text(encoding="utf-8")
    for statement in _migration_statements(script):
        head = _statement_head(statement)
        if head in {"BEGIN", "COMMIT", "END"}:
            continue
        if _LEDGER_INSERT.match(_strip_sql_comments(statement)):
            continue  # version 115 is already recorded; never duplicated.
        connection.execute(statement)
    for name in _JOURNAL_IDENTITY_OBJECTS:
        installed = _object_shape(connection, name)
        expected_shape = expected[name]
        assert expected_shape is not None
        mismatch = (
            f"{name} is absent after install"
            if installed is None
            else _shape_mismatch(name, expected_shape, installed)
        )
        if mismatch is not None:
            raise MigrationIncompatible(
                f"migration 0116 lineage repair: {mismatch}; refusing to "
                "certify an incomplete journal identity"
            )
    identity_rows = int(
        connection.execute("SELECT count(*) FROM journal_identity").fetchone()[0]
    )
    if identity_rows != 1:
        raise MigrationIncompatible(
            f"migration 0116 lineage repair: journal_identity holds "
            f"{identity_rows} rows after install, expected exactly one"
        )
    connection.execute(
        "INSERT INTO events(event_id, occurred_at, event_type, aggregate_type, "
        "aggregate_id, correlation_id, actor, payload_json) "
        "VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
        (
            uuid.uuid4().hex,
            datetime.now(UTC).isoformat(),
            _JOURNAL_RECONCILED_EVENT,
            "schema_migrations",
            "115",
            actor,
            json.dumps(
                {
                    "recorded_version": 115,
                    "historical_migration": "0115_ci_repair_custody.sql",
                    "installed": list(_JOURNAL_IDENTITY_OBJECTS),
                    "installed_from": _MIGRATION_0115_JOURNAL,
                    "journal_fingerprint": _JOURNAL_IDENTITY_SHAPE_SHA256,
                    "custody_fingerprint": custody_fingerprint,
                },
                sort_keys=True,
            ),
        ),
    )


def _custody_shapes_at_recorded_max(
    recorded: set[int],
) -> dict[str, dict[str, Any] | None]:
    """The custody objects' expected shape as of the HIGHEST version the
    ledger records (INFRA-364, downstream-integration correction): a
    legitimately shipped migration after 116 may evolve
    ``ci_repair_custody`` (INFRA-375's 0117 ``ALTER TABLE ... ADD COLUMN
    escalated_wake_merge_sha``), and the recorded-116 boundary must prove
    the live objects against what the ledger's own highest recorded
    version actually installs, not against 0116 forever.

    When nothing beyond 116 is recorded, this is exactly
    :func:`_expected_shapes` for 0116 alone -- the independent pin
    (``_CI_REPAIR_CUSTODY_SHAPE_SHA256``) still guards that call, and this
    is the ONLY case for the pending-116 compatibility step (which never
    reaches here) and the exact-116 replay. Otherwise, that same 0116
    result is the scratch database's starting point, and every shipped
    migration after 116 that the ledger records, in version order up to
    and including the maximum, is applied to it in turn (the same file
    content and split ``Database._apply_migrations`` itself would run) --
    so the shapes reflect exactly what the accepted lineage installs at
    that version, never a guess. A recorded version whose migration file
    is absent from ``_MIGRATIONS_DIR`` cannot be reconstructed at all:
    that raises the typed, zero-write :class:`MigrationLineageAmbiguous`
    before any comparison is attempted -- the boundary never silently
    accepts a schema it cannot independently prove."""

    expected = _expected_shapes(
        _MIGRATION_0116_CUSTODY,
        _CI_REPAIR_CUSTODY_OBJECTS,
        _CI_REPAIR_CUSTODY_SHAPE_SHA256,
    )
    max_recorded = max(recorded)
    if max_recorded <= 116:
        return expected

    later_versions = sorted(
        version for version in recorded if 116 < version <= max_recorded
    )
    scratch = sqlite3.connect(":memory:")
    try:
        scratch.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, "
            "applied_at TEXT NOT NULL)"
        )
        scratch.executescript(
            (_MIGRATIONS_DIR / _MIGRATION_0116_CUSTODY).read_text(encoding="utf-8")
        )
        for version in later_versions:
            matches = sorted(_MIGRATIONS_DIR.glob(f"{version:04d}_*.sql"))
            if not matches:
                raise MigrationLineageAmbiguous(
                    "migration 0116 recorded-116 boundary "
                    f"({MigrationLineageAmbiguous.reason}): the ledger "
                    f"records version {version} but its migration file is "
                    "absent from the migrations directory, so the custody "
                    "shape at the ledger's highest recorded version "
                    f"({max_recorded}) cannot be independently reconstructed; "
                    "refusing before any comparison"
                )
            script = matches[0].read_text(encoding="utf-8")
            # INFRA-375 (0118): a migration after 116 need not touch
            # ``ci_repair_custody`` at all -- 0118 ALTERs
            # ``wake_deliveries``/``reviews`` for the durable custody-
            # attempt binding instead, though its own explanatory
            # comments name ``ci_repair_custody`` freely, so the check is
            # against the COMMENT-STRIPPED script, never the raw text.
            # Replaying an unrelated script against this custody-only
            # scratch schema would fail on a table this scratch database
            # was never given, for no reconstruction benefit: skipping it
            # changes nothing about what IS reconstructed here, since the
            # returned shapes only ever cover
            # ``_CI_REPAIR_CUSTODY_OBJECTS``.
            if "ci_repair_custody" not in _strip_sql_comments(script):
                continue
            scratch.executescript(script)
        return {
            name: _object_shape(scratch, name) for name in _CI_REPAIR_CUSTODY_OBJECTS
        }
    finally:
        scratch.close()


def _reconcile_custody_lineage(
    connection: sqlite3.Connection,
    *,
    actor: str,
    require_complete: bool = False,
    expected_custody_shapes: dict[str, dict[str, Any] | None] | None = None,
) -> bool:
    """Classify a database's version-115 meaning by DURABLE SCHEMA IDENTITY
    and converge it on the complete accepted schema, or refuse.

    Entry point: :meth:`Database.open` -- as the version-116
    compatibility step (before ``0116_ci_repair_custody.sql`` runs) and
    as :meth:`Database._recover_custody_lineage_recorded_as_116` (whenever
    116 is already recorded, exact or defective). The pending-116 caller
    and the journal-absent repair inside the recorded-116 caller both
    call it inside the runner's ``BEGIN IMMEDIATE`` transaction, after the
    ledger has been re-read under that lock; the recorded-116 caller's
    journal-complete branch calls it with no transaction at all, since
    that branch only ever reads.

    Identity checks. Every present custody object (``ci_repair_custody``
    and its two indexes) is compared to the expected shape
    (:func:`_object_shape` against ``expected_custody_shapes`` when the
    caller supplies one, else :func:`_expected_shapes` for 0116 alone,
    itself proven against ``_CI_REPAIR_CUSTODY_SHAPE_SHA256``): columns,
    types, nullability, defaults, primary key, CHECK constraints, index
    ownership, uniqueness, indexed columns and partial predicate. The
    recorded-116 boundary (``require_complete=True``) passes
    :func:`_custody_shapes_at_recorded_max` so a later shipped migration
    that legitimately evolves custody is proven correctly instead of
    forever against 0116; every other caller leaves it unset, which is
    the 0116-only pinned shape. Then:

    * journal objects all present -- accepted lineage (0115 = journal).
      Any custody object present must be an exact equivalent
      (Sol packet 2): an equivalent converges with no write beyond the
      ledger (0116's ``IF NOT EXISTS`` no-ops); an incompatible
      same-named object raises :class:`MigrationIncompatible`. When
      ``require_complete`` is set (the recorded-116 boundary, correction
      f3e78db2), completeness itself is part of identity here: any of
      the three custody objects still absent also raises
      :class:`MigrationIncompatible`, before any write, because no
      migration follows this boundary to create it. ``require_complete``
      is never set for the pending-116 compatibility step, where the
      custody objects are legitimately absent until 0116's own script
      creates them right after this call returns.
    * journal objects all absent, version 115 recorded, all three
      custody objects present and equivalent -- the historical lineage
      (commit 5640397's ``0115_ci_repair_custody.sql``). The journal
      objects are installed from accepted 0115 (ledger row untouched)
      and the repair is journaled as one ``events`` row
      (``schema.journal_identity_reconciled``).
    * anything else (a journal object or custody object partially
      present, a custody mismatch without the journal, no recorded 115)
      cannot be classified: :class:`MigrationLineageAmbiguous`.

    State change: only the historical case writes (journal tables, the
    minted identity row, one events row), all in the caller's
    transaction. Replay: a repaired database is the accepted lineage on
    its next open (first bullet) and writes nothing. Crash: nothing is
    durable until the caller commits. Refusal: raised before any write,
    so the caller's rollback leaves the database byte-identical.
    Returns whether the journal objects were installed.
    """

    recorded = _recorded_versions(connection)
    expected = (
        expected_custody_shapes
        if expected_custody_shapes is not None
        else _expected_shapes(
            _MIGRATION_0116_CUSTODY,
            _CI_REPAIR_CUSTODY_OBJECTS,
            _CI_REPAIR_CUSTODY_SHAPE_SHA256,
        )
    )
    custody_present: list[str] = []
    mismatches: list[str] = []
    for name in _CI_REPAIR_CUSTODY_OBJECTS:
        actual = _object_shape(connection, name)
        if actual is None:
            continue
        custody_present.append(name)
        expected_shape = expected[name]
        assert expected_shape is not None
        mismatch = _shape_mismatch(name, expected_shape, actual)
        if mismatch is not None:
            mismatches.append(mismatch)
    journal_present = [
        name
        for name in _JOURNAL_IDENTITY_OBJECTS
        if _object_shape(connection, name) is not None
    ]

    if len(journal_present) == len(_JOURNAL_IDENTITY_OBJECTS):
        if mismatches:
            raise MigrationIncompatible(
                "migration 0116: an existing same-named object is not "
                "equivalent to the accepted ci_repair_custody schema and is "
                "never silently accepted by IF NOT EXISTS: "
                + "; ".join(mismatches)
            )
        if require_complete:
            missing = [
                name
                for name in _CI_REPAIR_CUSTODY_OBJECTS
                if name not in custody_present
            ]
            if missing:
                raise MigrationIncompatible(
                    "migration 0116: the ledger already records 116 but "
                    "required custody object(s) are missing and no "
                    "migration follows this boundary to create them: "
                    + ", ".join(missing)
                )
        return False

    if (
        not journal_present
        and 115 in recorded
        and len(custody_present) == len(_CI_REPAIR_CUSTODY_OBJECTS)
        and not mismatches
    ):
        _install_journal_identity(
            connection,
            actor=actor,
            custody_fingerprint=_CI_REPAIR_CUSTODY_SHAPE_SHA256,
        )
        return True

    raise MigrationLineageAmbiguous(
        f"migration 0116 ({MigrationLineageAmbiguous.reason}): recorded "
        f"version 115 {'present' if 115 in recorded else 'absent'}, journal "
        f"objects present {journal_present!r} of {list(_JOURNAL_IDENTITY_OBJECTS)!r}, "
        f"custody objects present {custody_present!r} of "
        f"{list(_CI_REPAIR_CUSTODY_OBJECTS)!r}"
        + ("; custody mismatches: " + "; ".join(mismatches) if mismatches else "")
        + " -- the schema identifies neither the accepted journal lineage nor "
        "the historical custody lineage; refusing before any schema or "
        "version change"
    )


def _reconcile_custody_lineage_before_0116(connection: sqlite3.Connection) -> None:
    """Version-116 compatibility step: see :func:`_reconcile_custody_lineage`."""

    _reconcile_custody_lineage(connection, actor="migration:0116")


#: Migration 0120's own file name, always the exact reviewed
#: pre-correction shape (SHA 53573118): the correction restored 0120 to
#: that byte-for-byte text rather than rewriting it in place, so this
#: name identifies one fixed shape forever, the way ``_MIGRATION_0116_
#: CUSTODY`` identifies 0116's.
_MIGRATION_0120_PULL_REQUESTS = "0120_candidate_pull_requests.sql"
_CANDIDATE_PULL_REQUESTS_OBJECTS: tuple[str, ...] = (
    "candidate_pull_requests",
    "candidate_pull_requests_project_state_idx",
)
#: Pinned durable-identity fingerprint (:func:`_shape_fingerprint` over
#: :func:`_object_shape` of each object above, built from 0120's own
#: file in a scratch in-memory database) for the EXACT reviewed
#: pre-correction shape -- four-column ``UNIQUE(project_key, repository,
#: head_ref, head_sha)``, no custody columns. Binds the version-121
#: compatibility step to the one shape it is proven to rebuild safely;
#: an edit to 0120's file, or a drifted normalization, fails closed here
#: rather than silently reclassifying a database.
#: ``tests/test_db.py`` pins the same value independently of this file.
_CANDIDATE_PULL_REQUESTS_LEGACY_SHAPE_SHA256 = (
    "a50a9a806280121b7fe6646ce2a756b3ca5a54fb6b6ed6e64674c21c5ae98ac0"
)


def _attached_schema_objects(
    connection: sqlite3.Connection, table: str
) -> frozenset[str]:
    """The complete, EXACT set of schema objects SQLite attaches to
    ``table`` -- the table's own row, every index defined on it, and
    every trigger defined on it -- each named ``"{type}:{name}"``.
    SQLite's implicit ``sqlite_autoindex_%`` objects (one per ``UNIQUE``
    or ``PRIMARY KEY`` constraint, unnamed by the schema author and
    recreated identically by any equivalent ``CREATE TABLE``) are
    excluded; they carry no independent identity to drift.

    Views are deliberately out of scope: nothing elsewhere in this
    module treats a view as an object attached to a table's rebuild, and
    ``sqlite_master.tbl_name`` for a view is the view's own name, not a
    table it reads -- inventorying views here would require a second,
    unrelated heuristic (scanning view SQL text for the table name) this
    correction does not introduce.
    """

    return frozenset(
        f"{row[0]}:{row[1]}"
        for row in connection.execute(
            "SELECT type, name FROM sqlite_master WHERE tbl_name = ? "
            "AND name NOT LIKE 'sqlite_autoindex_%'",
            (table,),
        )
    )


def _reconcile_candidate_pull_requests_before_0121(
    connection: sqlite3.Connection,
) -> None:
    """Version-121 compatibility step (INFRA-381 correction af0d84c0
    packet 1, hardened by correction af9d1ca3): proves
    ``candidate_pull_requests`` (and its one index) is EXACTLY the
    reviewed pre-correction schema-120 shape, AND that no other object is
    attached to that table, before 0121's own script rebuilds it, or
    refuses closed.

    af9d1ca3's genuine gap: the original packet-1 check only read the two
    NAMED objects it already expected (the table and its lookup index).
    A reviewed schema-120 database carrying an additional, unexpected
    index or trigger attached to ``candidate_pull_requests`` -- never
    named, so never inspected -- passed this step unnoticed, and 0121's
    own ``DROP TABLE`` then silently deleted that object on the way to a
    successful schema-121 startup. :func:`_attached_schema_objects` closes
    that gap by inventorying the COMPLETE attached-object set (every
    index and trigger whose ``tbl_name`` is this table, minus SQLite's
    own implicit autoindexes) and refusing on anything beyond the two
    objects the accepted shape is proven to install, before either the
    per-object shape comparison below or 0121's rebuild ever runs.

    Genuine gap this closes: 0120 originally declared the corrected
    custody columns and the five-column ``UNIQUE`` key inside its own
    ``CREATE TABLE IF NOT EXISTS`` -- a database that already recorded
    120 with the ORIGINAL reviewed four-column shape (SHA 53573118)
    silently kept that old shape forever, since ``IF NOT EXISTS`` never
    reopens an existing table. This correction restores 0120 to that
    exact reviewed text (byte-for-byte) and adds this step plus 0121's
    own script as the one forward path onto the corrected shape, so
    every database -- one that already recorded 120 under the old text,
    and one applying 120 for the first time under the restored text --
    converges through the identical reviewed shape before this step ever
    runs, and this step's job is only ever proving that ONE shape.

    Identity, not guesswork: :func:`_object_shape` reads the LIVE table
    and index, :func:`_expected_shapes` reads what 0120's own shipped
    file installs (itself proven against
    ``_CANDIDATE_PULL_REQUESTS_LEGACY_SHAPE_SHA256`` first), and
    :func:`_shape_mismatch` compares them column-for-column, constraint-
    for-constraint. An exact match (the overwhelming majority -- every
    database that reached 120 through the accepted migration path, past
    or future) makes zero writes and returns, leaving 0121's own script
    to perform the rebuild. Any deviation -- a column added, dropped,
    retyped, or renamed; a different ``CHECK``, ``UNIQUE``, or index
    definition; the table or index missing entirely; a partially applied
    121 that already carries some but not all custody columns without
    ever recording 121 -- is impossible to interpret as either the
    reviewed shape or the corrected one, so it raises
    :class:`MigrationIncompatible` naming exactly what differs, before
    any write and before 0121's script runs at all. The whole 121
    upgrade never starts; the database, including 0120's own table, is
    left exactly as found.

    This step never inspects individual rows: the four-to-five-column
    ``UNIQUE`` widening 0121's script performs cannot itself reject any
    row that satisfied the narrower four-column key (a wider key is
    strictly more permissive), so once the TABLE SHAPE is proven exactly
    the reviewed one, the rebuild's own ``INSERT ... SELECT`` is
    guaranteed to copy every row without a collision or a missing
    source column.

    Before any of that per-object comparison runs, :func:`
    _attached_schema_objects` proves the COMPLETE attached-object
    inventory matches exactly -- not merely that the two named objects
    this step already knows about happen to look right. An unexpected
    index or trigger attached to ``candidate_pull_requests`` (never named
    by 0120, so invisible to a check that only reads named objects) is
    exactly what 0121's ``DROP TABLE candidate_pull_requests`` would
    otherwise delete unnoticed on the way to a successful-looking schema-
    121 startup; this step refuses before that ``DROP`` -- before any
    write at all -- naming every unexpected object by type and name.
    """

    expected = _expected_shapes(
        _MIGRATION_0120_PULL_REQUESTS,
        _CANDIDATE_PULL_REQUESTS_OBJECTS,
        _CANDIDATE_PULL_REQUESTS_LEGACY_SHAPE_SHA256,
    )
    expected_attached = frozenset(
        f"{shape['type']}:{name}"
        for name, shape in expected.items()
        if shape is not None
    )
    actual_attached = _attached_schema_objects(connection, "candidate_pull_requests")
    unexpected_attached = sorted(actual_attached - expected_attached)
    if unexpected_attached:
        raise MigrationIncompatible(
            "migration 0121: candidate_pull_requests carries unexpected "
            "attached schema object(s) beyond the accepted reviewed "
            "pre-correction schema-120 shape (SHA 53573118) and cannot be "
            "safely rebuilt -- refusing before any write: "
            + "; ".join(
                f"{kind} {name}"
                for kind, name in (entry.split(":", 1) for entry in unexpected_attached)
            )
        )
    mismatches: list[str] = []
    for name in _CANDIDATE_PULL_REQUESTS_OBJECTS:
        actual = _object_shape(connection, name)
        expected_shape = expected[name]
        assert expected_shape is not None
        if actual is None:
            mismatches.append(f"{name} is missing")
            continue
        mismatch = _shape_mismatch(name, expected_shape, actual)
        if mismatch is not None:
            mismatches.append(mismatch)
    if mismatches:
        raise MigrationIncompatible(
            "migration 0121: candidate_pull_requests does not match the "
            "accepted reviewed pre-correction schema-120 shape (SHA "
            "53573118) and cannot be safely rebuilt onto the corrected "
            "custody schema -- refusing before any write: "
            + "; ".join(mismatches)
        )


#: Migration 0122 introduces ``github_merge_effect_inclusions`` (and its
#: ``effect_id`` index) as a brand-new object, using the same ``IF NOT
#: EXISTS``/``CREATE INDEX IF NOT EXISTS`` idiom as 0116 and 0120: two
#: ``Database.open`` callers racing this migration both re-run the whole
#: script and the loser's DDL is a no-op, so only its own ledger insert
#: collides. But ``IF NOT EXISTS`` never reopens or repairs an object that
#: already exists under that name -- if either object was already present
#: before 0122 ever runs (a prior interrupted attempt, a hand-created
#: partial table, or a same-named index left over from something else),
#: it is certified as schema 122 verbatim, correct or not.
_MIGRATION_0122_MERGE_EFFECT_INCLUSIONS = "0122_merge_effect_inclusions.sql"
_MERGE_EFFECT_INCLUSIONS_OBJECTS: tuple[str, ...] = (
    "github_merge_effect_inclusions",
    "github_merge_effect_inclusions_effect_idx",
)
#: Pinned durable-identity fingerprint (:func:`_shape_fingerprint` over
#: :func:`_object_shape` of each object above, built from 0122's own file
#: in a scratch in-memory database) for the EXACT accepted shape --
#: ``included_effect_id TEXT NOT NULL PRIMARY KEY`` and every other
#: column/index definition the shipped file installs. Binds the
#: version-122 compatibility step to the one shape it is proven to
#: certify; an edit to 0122's file, or a drifted normalization, fails
#: closed here rather than silently reclassifying a database.
#: ``tests/test_db.py`` pins the same value independently of this file.
_MERGE_EFFECT_INCLUSIONS_SHAPE_SHA256 = (
    "b33f3f1c262c64d6318e995a8b40cd062ef3931d7aef7183c2e1f87d3f0b7283"
)


def _reconcile_merge_effect_inclusions_before_0122(
    connection: sqlite3.Connection,
) -> None:
    """Version-122 compatibility step (INFRA-387 correction f880c28f,
    packet 1), modeled on :func:`_reconcile_candidate_pull_requests_
    before_0121`: proves that whatever ``github_merge_effect_inclusions``
    (and its ``effect_id`` index) already exists, if anything does, is
    EXACTLY the accepted shape 0122's own file installs -- including
    every object 0122 does not itself name -- before 0122's ``CREATE
    TABLE IF NOT EXISTS``/``CREATE INDEX IF NOT EXISTS`` ever runs, or
    refuses closed.

    Unlike 0121 (a rebuild of a table 0120 is GUARANTEED to have already
    created), 0122 introduces a genuinely NEW object: on the overwhelming
    majority of databases neither the table nor the index exists yet,
    and that is not a problem to refuse -- it is exactly the state 0122's
    own script is written to handle, so this step makes zero writes and
    returns, leaving the script to create the accepted shape from
    nothing. Only when SOMETHING already occupies either name does this
    step have anything to prove.

    :func:`_attached_schema_objects` first inventories the COMPLETE set
    of objects SQLite attaches to a table named
    ``github_merge_effect_inclusions`` (every index and trigger whose
    ``tbl_name`` is that table, minus SQLite's own implicit
    autoindexes). Anything beyond the one index 0122 itself installs is
    refused before any further comparison -- an extra index or trigger
    left over from a prior attempt is exactly what a naive check that
    only reads the two named objects would miss.

    :func:`_object_shape` then reads each of the two NAMED objects
    directly from ``sqlite_master`` by name (not by owning table), which
    also catches a same-named index attached to some OTHER table
    entirely -- ``CREATE INDEX IF NOT EXISTS`` is a global no-op against
    any existing object of that name, wherever it lives, so a stray
    ``github_merge_effect_inclusions_effect_idx`` elsewhere would
    silently leave the new table without its intended index. Comparing
    against :func:`_expected_shapes` (0122's own file, proven against
    the pinned fingerprint first) via :func:`_shape_mismatch` catches
    every other partial or wrong shape: a table missing columns (the
    live PR2 diagnosis: only ``included_effect_id``/``effect_id``), a
    retyped or renamed column, a missing ``NOT NULL``, or a wrong index
    definition.

    When NEITHER object exists at all, this step makes zero writes and
    returns -- the ordinary, overwhelmingly common case. When ANY object
    exists, EVERY named object must match exactly, or this raises
    :class:`MigrationIncompatible` naming exactly what differs, before
    any write and before 0122's script runs at all; the database,
    including any partial ``github_merge_effect_inclusions`` found, is
    left exactly as found.
    """

    expected = _expected_shapes(
        _MIGRATION_0122_MERGE_EFFECT_INCLUSIONS,
        _MERGE_EFFECT_INCLUSIONS_OBJECTS,
        _MERGE_EFFECT_INCLUSIONS_SHAPE_SHA256,
    )
    expected_attached = frozenset(
        f"{shape['type']}:{name}"
        for name, shape in expected.items()
        if shape is not None
    )
    actual_attached = _attached_schema_objects(
        connection, "github_merge_effect_inclusions"
    )
    unexpected_attached = sorted(actual_attached - expected_attached)
    if unexpected_attached:
        raise MigrationIncompatible(
            "migration 0122: github_merge_effect_inclusions carries "
            "unexpected attached schema object(s) beyond the accepted "
            "shape and cannot be safely certified -- refusing before any "
            "write: "
            + "; ".join(
                f"{kind} {name}"
                for kind, name in (entry.split(":", 1) for entry in unexpected_attached)
            )
        )
    actual_shapes = {
        name: _object_shape(connection, name)
        for name in _MERGE_EFFECT_INCLUSIONS_OBJECTS
    }
    if all(shape is None for shape in actual_shapes.values()):
        return  # Nothing pre-exists; 0122's own script creates it fresh.
    mismatches: list[str] = []
    for name in _MERGE_EFFECT_INCLUSIONS_OBJECTS:
        actual = actual_shapes[name]
        expected_shape = expected[name]
        assert expected_shape is not None
        if actual is None:
            mismatches.append(f"{name} is missing")
            continue
        mismatch = _shape_mismatch(name, expected_shape, actual)
        if mismatch is not None:
            mismatches.append(mismatch)
    if mismatches:
        raise MigrationIncompatible(
            "migration 0122: github_merge_effect_inclusions does not "
            "match the accepted shape and cannot be safely certified -- "
            "refusing before any write: " + "; ".join(mismatches)
        )


#: Code-owned compatibility steps keyed by the migration version they precede.
_COMPATIBILITY_STEPS: dict[int, Callable[[sqlite3.Connection], None]] = {
    95: _carry_handoff_permit_columns,
    108: _refuse_cross_project_packet_dependency_edges,
    109: _quarantine_duplicate_parent_facts,
    116: _reconcile_custody_lineage_before_0116,
    121: _reconcile_candidate_pull_requests_before_0121,
    122: _reconcile_merge_effect_inclusions_before_0122,
}


class LiveDatabaseRefused(RuntimeError):
    """A live database may only be opened by its active runtime.

    INFRA-544: ``code`` names which guard refused, so the CLI boundary
    can print the registered clearing path (``refusals.REFUSALS``).
    """

    def __init__(self, message: str, *, code: str = "live_schema_differs") -> None:
        super().__init__(message)
        self.code = code


def shipped_migration_versions(migrations_dir: Path) -> set[int]:
    """The migration versions in ``migrations_dir``; empty when it is absent."""

    if not migrations_dir.is_dir():
        return set()
    return {
        int(p.name.split("_", 1)[0])
        for p in migrations_dir.glob("[0-9][0-9][0-9][0-9]_*.sql")
    }


def _live_database_mode(path: Path, *, migrate_live: bool) -> bool:
    """Check deployed identity before SQLite opens or creates any files.

    The canonical state path is protected even if ACTIVE is missing. A
    deployment at another path is recognized by its runtime registry.
    Explicit activation is the only caller allowed to advance live schema.
    """
    active = path.parent / "runtimes" / "ACTIVE"
    canonical = (Path.home() / ".local/share/hermes-orchestrator/state.db").resolve()
    live = path == canonical or (path.name == "state.db" and active.parent.exists())
    if not live or migrate_live:
        return live
    try:
        runtime = Path(active.read_text().strip()).resolve(strict=True)
    except (OSError, ValueError) as error:
        raise LiveDatabaseRefused(
            "Live runtime identity unavailable; use runtime-activate",
            code="live_runtime_identity_unavailable",
        ) from error
    if not Path(__file__).resolve().is_relative_to(runtime):
        raise LiveDatabaseRefused(
            "Candidate code cannot open deployed state; use the installed "
            f"hermes-orchestrator CLI ({stable_launcher_for(path.parent)}), "
            "or a disposable database for tests",
            code="candidate_code_live_state",
        )
    return True


class Database:
    """A single SQLite connection configured for durable local state."""

    def __init__(self, path: Path, connection: sqlite3.Connection) -> None:
        self.path = path
        self._connection = connection

    @classmethod
    def open(
        cls,
        path: Path,
        *,
        busy_timeout_ms: int | None = None,
        migrate_live: bool = False,
    ) -> Database:
        """Open state; deployed databases migrate only during explicit activation.

        ``busy_timeout_ms`` is how long this connection WAITS for a
        competing writer before ``database is locked`` is raised. Left
        as ``None`` -- every production caller, the daemon and the CLI
        alike -- it is :func:`resolve_busy_timeout_ms` (30 seconds unless
        ``HARNESS_DB_BUSY_TIMEOUT_MS`` says otherwise). Passing a value is
        for tests that need a short, deterministic wait.

        Refusal behaviour: a migration or the version-116 custody-lineage
        recovery step may refuse before writing anything.
        :class:`MigrationLockTimeout` (``reason ==
        "migration_lock_timeout"``) is raised when a competing connection
        still holds the write lock past ``busy_timeout_ms`` on the
        runner's ``BEGIN IMMEDIATE`` -- retryable, zero writes, since no
        transaction was opened for that version. Earlier pending versions
        may already have committed; replay resumes from that durable prefix.
        :class:`MigrationLineageAmbiguous` and
        :class:`MigrationIncompatible` are raised for the unrelated data-
        and definition-identity refusals documented on those classes.
        :class:`LiveDatabaseRefused` (INFRA-536) for a live schema that
        differs from this runtime's shipped migrations refuses at once and
        names the retry path; waiting for an in-flight activation is the
        CLI entrypoint's job (``cli._reexec_before_activation_window``).
        """

        resolved = path.expanduser().resolve(strict=False)
        live = _live_database_mode(resolved, migrate_live=migrate_live)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        # The single connection is owned by the thread that opened it.
        # SQLite's same-thread guard stays on: every durable effect, including
        # remedy handlers, runs on the event-loop thread.
        if busy_timeout_ms is None:
            busy_timeout_ms = resolve_busy_timeout_ms()
        # ``timeout`` installs the busy handler before the first statement,
        # so the journal-mode switch below waits for a writer as well.
        connection = sqlite3.connect(
            resolved, isolation_level=None, timeout=busy_timeout_ms / 1000
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        connection.execute("PRAGMA synchronous = NORMAL")
        database = cls(resolved, connection)
        try:
            if live and not migrate_live:
                shipped = shipped_migration_versions(_MIGRATIONS_DIR)
                applied = database._applied_versions()
                missing_shipped = not shipped.issubset(applied)
                ahead = max(applied, default=0) > max(shipped)
                if ahead and not missing_shipped:
                    raise LiveDatabaseRefused(
                        "Live schema is ahead of this runtime; a runtime "
                        "activation may still be in progress: retry the "
                        "same command in a few seconds (no operator action "
                        "is needed while it is). If it persists, an "
                        "explicit runtime-activate is required: "
                        "hermes-orchestrator runtime-activate --apply",
                        code="live_schema_ahead",
                    )
                if missing_shipped or ahead:
                    raise LiveDatabaseRefused(
                        "Live schema differs from the active runtime; if a "
                        "runtime activation is in progress, retry the "
                        "command in a few seconds (no operator action is "
                        "needed while it is), otherwise an explicit "
                        "runtime-activate is required: hermes-orchestrator "
                        "runtime-activate --apply",
                        code="live_schema_differs",
                    )
            else:
                # INFRA-482: a code copy older than the database refuses
                # first, naming the ACTIVE launcher. The live non-migrating
                # branch above owns its own "database ahead" handling
                # (INFRA-536); this check does not run on that path.
                _refuse_stale_runtime(connection, resolved)
                database._apply_migrations()
        except BaseException:
            connection.close()
            raise
        return database

    def _applied_versions(self) -> set[int]:
        """Return the exact set of migration versions already recorded in
        ``schema_migrations``, read as of this call.

        Extracted (INFRA-359 correction 9ed4d43f, section 9.1) so a test
        can synchronize two concurrent ``Database.open`` calls at this
        exact point: both must observe the same "nothing beyond N
        applied" snapshot before either takes a migration script's own
        write boundary, which is what makes the loser's uniqueness
        failure in :meth:`_apply_migrations` reachable on demand instead
        of only under real scheduling luck.
        """

        return _recorded_versions(self._connection)

    def _recover_custody_lineage_recorded_as_116(self, applied: set[int]) -> None:
        """Forward validation/recovery for a database whose ledger already
        records version 116 (INFRA-364, Sol correction 624cc649 packets 1
        and 2, packet 2's recorded-116 remainder from correction
        f3e78db2).

        Entry point: :meth:`Database.open`, via :meth:`_apply_migrations`,
        before the migration loop (the loop finds nothing to run on such
        a database, since both 115 and 116 are recorded). Every database
        whose ledger records 116 is classified here, whether the journal
        objects are complete or not -- journal completeness suppresses
        the REPAIR write, but never suppresses proving custody identity:

        * Journal objects all present (the accepted lineage, certified
          116 the ordinary way). :func:`_reconcile_custody_lineage` is
          called directly, with no transaction: its journal-complete
          branch only ever reads, comparing every present custody object
          against the expected shape at the ledger's OWN HIGHEST RECORDED
          VERSION (:func:`_custody_shapes_at_recorded_max`, downstream-
          integration correction) -- 0116's pinned independent
          fingerprint alone when nothing later is recorded, or that shape
          further evolved by every shipped migration after 116 the
          ledger records, applied in order to a scratch database, when it
          is (:func:`_object_shape` / :func:`_shape_mismatch`); this is
          the same identity check the version-116 compatibility step
          applies before 0116 runs (one code path for both boundaries),
          with ``require_complete=True``: at this boundary completeness
          is itself part of identity, since no migration follows 116 to
          create an absent custody object (Sol correction f3e78db2). An
          exact, complete match at that version returns with zero
          writes; a same-named custody table or index that drifted from
          the version it should match -- for example recreated outside
          the runner with the wrong column set, or missing a column a
          later shipped migration legitimately added -- or any of the
          three custody objects missing outright, raises
          :class:`MigrationIncompatible` before any write is attempted,
          and never takes the write lock, so it never contends with a
          concurrent migration's ``BEGIN IMMEDIATE``. A later version the
          ledger records whose migration file is absent from the
          migrations directory cannot be reconstructed at all and raises
          the typed :class:`MigrationLineageAmbiguous` instead, also
          before any write.
        * At least one accepted-0115 journal object is absent -- the
          shape the former runner left behind when it took a recorded 115
          to mean the journal migration, ran 0116 as an ``IF NOT EXISTS``
          no-op, and certified 116 with the journal tables missing (Sol
          packet 1). ``BEGIN IMMEDIATE`` is taken, the ledger and journal
          presence are re-read (a competing opener may have repaired
          first, in which case this rolls back and returns), then
          :func:`_reconcile_custody_lineage` classifies the schema by its
          durable identity and either installs the journal objects plus
          one ``events`` row (all committed together) or refuses.

        Replay: the next open finds the journal complete, takes the
        read-only branch above, and writes nothing -- one durable result,
        no duplicate DDL effect and no repeated repair. Refusal: an
        unclassifiable schema raises :class:`MigrationLineageAmbiguous`,
        and an incompatible custody object raises
        :class:`MigrationIncompatible`, both before any write; the
        recorded 115/116 rows are never edited either way. A competing
        opener still holding the write lock past ``busy_timeout`` on the
        ``BEGIN IMMEDIATE`` below (the journal-absent repair only) raises
        the typed, retryable :class:`MigrationLockTimeout` instead
        (INFRA-364) -- also zero writes, since no transaction was opened.
        """

        if not {115, 116} <= applied:
            return
        if all(
            _object_shape(self._connection, name) is not None
            for name in _JOURNAL_IDENTITY_OBJECTS
        ):
            # Journal complete: only ever a read. Reusing
            # _reconcile_custody_lineage here, rather than duplicating its
            # mismatch check, is what makes this one code path with the
            # version-116 compatibility step below -- it raises
            # MigrationIncompatible on a drifted custody object and
            # otherwise returns (False) without writing, so no lock is
            # needed and a concurrent migration's own BEGIN IMMEDIATE is
            # never contended for a validation that changes nothing.
            # The expected shape is computed at the LEDGER'S OWN highest
            # recorded version (downstream-integration correction), not
            # frozen at 0116: a later shipped migration may legitimately
            # evolve custody (INFRA-375's 0117 ADD COLUMN), and a database
            # that already took it must not be refused for having done so.
            _reconcile_custody_lineage(
                self._connection,
                actor="migration:0116-recovery",
                require_complete=True,
                expected_custody_shapes=_custody_shapes_at_recorded_max(applied),
            )
            return
        _begin_immediate_or_refuse(self._connection, 116)
        try:
            recorded = _recorded_versions(self._connection)
            journal_complete = all(
                _object_shape(self._connection, name) is not None
                for name in _JOURNAL_IDENTITY_OBJECTS
            )
            if not {115, 116} <= recorded or journal_complete:
                self._connection.execute("ROLLBACK")
                return
            _reconcile_custody_lineage(
                self._connection, actor="migration:0116-recovery"
            )
            self._connection.execute("COMMIT")
        except BaseException:
            if self._connection.in_transaction:
                self._connection.execute("ROLLBACK")
            raise

    def _apply_migrations(self) -> None:
        """Apply every unapplied migration, in file order.

        Entry point: :meth:`Database.open`, for every database the
        application ever touches. Per unapplied version the runner takes
        ``BEGIN IMMEDIATE`` ITSELF, re-reads ``schema_migrations`` under
        that write lock, and only when the version is still absent runs
        the version's compatibility step (if any) and the script's
        statements inside that same transaction (the script's own
        ``BEGIN``/``COMMIT`` become a nested savepoint, see
        :func:`_within_runner_transaction`), then commits. A competing
        ``Database.open`` that committed the version first is therefore
        seen at the re-read, and the loser never re-executes an
        already-applied script -- which is what a bare ``ALTER TABLE ...
        ADD COLUMN`` migration needs, since its re-execution fails with
        ``duplicate column name`` long before the ledger insert would
        collide. The snapshot in :meth:`_applied_versions` is kept as the
        test synchronization point.

        INFRA-359 correction 9ed4d43f (P1, the Merger's packet against
        94df376) is retained as defense in depth: on an
        ``sqlite3.IntegrityError`` whose message names
        ``schema_migrations.version`` -- the loser's own ledger insert
        colliding with a winner's -- the connection rolls back and
        re-reads ``schema_migrations`` for THAT EXACT version. Nothing is
        inferred from the shape of the error alone: finding the row is
        independent, durable proof that a competing committer wrote this
        exact version, and only then is it treated as applied. When the
        row is absent, or the error is anything else, the original
        exception re-raises unchanged after the same rollback.

        INFRA-364 (Sol correction 624cc649, correction f3e78db2): before
        the loop, :meth:`_recover_custody_lineage_recorded_as_116`
        independently proves custody identity for a database that
        already certified 116, whether the journal objects (and thus
        custody) are exactly the accepted schema or a defective 116
        needs repair; inside the loop,
        version 116's compatibility step
        (:func:`_reconcile_custody_lineage_before_0116`) classifies what a
        recorded 115 means by durable schema identity, installs the
        journal objects on the historical custody lineage, validates every
        pre-existing custody object 0116's ``IF NOT EXISTS`` would
        otherwise silently accept, and refuses the unclassifiable -- all
        atomically with 0116's own ledger insert.

        INFRA-364 (typed lock wait): each ``BEGIN IMMEDIATE`` above goes
        through :func:`_begin_immediate_or_refuse`, which raises the
        typed, retryable :class:`MigrationLockTimeout` instead of letting
        a raw ``sqlite3.OperationalError`` propagate when a competing
        opener still holds the write lock past ``busy_timeout`` -- zero
        writes for the blocked version, since no transaction was opened for
        it; earlier pending versions may already have committed. See
        :meth:`Database.open`.

        INFRA-364 (self-rollback refusal): a script statement translated
        from a bare ``ROLLBACK`` (see :func:`_within_runner_transaction`)
        undoes only that script's own savepoint; the runner then raises
        :class:`MigrationSelfRolledBack` before its own ``COMMIT`` or any
        later script statement runs, so the outer ``except`` below rolls
        back the whole attempt -- a script that rolls itself back is
        never recorded as applied.
        """

        applied = self._applied_versions()
        self._recover_custody_lineage_recorded_as_116(applied)
        migration_paths = sorted(_MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql"))
        for migration_path in migration_paths:
            version = int(migration_path.name.split("_", maxsplit=1)[0])
            # INFRA-349: apply every migration file whose version is not yet
            # recorded, in file order -- never only ``version > max``. Two
            # candidates developed in parallel each add a migration off the
            # same main; the one merging second carries a LOWER number than
            # a version a database may already have taken, and must still
            # apply rather than be skipped forever.
            if version in applied:
                continue
            # INFRA-320 (Sol 30cf7b7d): a version may carry a code-owned
            # compatibility step that reconciles what a supported
            # historical predecessor already holds BEFORE the version's
            # SQL runs. It is idempotent and fails closed, so an
            # interrupted or replayed upgrade converges on one shape.
            step = _COMPATIBILITY_STEPS.get(version)
            try:
                _begin_immediate_or_refuse(self._connection, version)
                if version in _recorded_versions(self._connection):
                    # A competing Database.open committed this EXACT
                    # version between our snapshot and our write lock:
                    # proven by the row, under the lock. Never re-run.
                    self._connection.execute("ROLLBACK")
                    applied.add(version)
                    continue
                if step is not None:
                    step(self._connection)
                for statement in _migration_statements(
                    migration_path.read_text(encoding="utf-8")
                ):
                    for translated in _within_runner_transaction(statement):
                        self._connection.execute(translated)
                    if _is_bare_rollback(statement):
                        # The script rolled back its own savepoint (see
                        # _within_runner_transaction): its effects are
                        # already undone, so it must not be recorded as
                        # applied. Refuse before running any later
                        # statement in the script or the runner's own
                        # COMMIT; the outer except below rolls back the
                        # whole outer transaction, including any
                        # compatibility step already applied.
                        raise MigrationSelfRolledBack(version)
                self._connection.execute("COMMIT")
            except sqlite3.IntegrityError as error:
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
                if "schema_migrations.version" not in str(error):
                    raise
                competing_commit = self.scalar(
                    "SELECT 1 FROM schema_migrations WHERE version = ?",
                    (version,),
                )
                if not competing_commit:
                    raise
                # Defense in depth: a competing commit proven by the row
                # it left behind, not assumed from the error shape.
            except BaseException:
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
                raise
            applied.add(version)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run writes atomically using an immediate transaction."""

        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield self._connection
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        else:
            self._connection.execute("COMMIT")

    @contextmanager
    def read_snapshot(self) -> Iterator[Database]:
        """Pin ONE committed read snapshot for a read-only aggregation.

        INFRA-284 (Sol correction cfa06077, packet 2): a read model that
        advertises one shared revision must derive every one of its
        constituent reads from the SAME committed cut. ``Database.open``
        uses ``isolation_level=None`` and :meth:`execute` reads in
        autocommit, so without this boundary a concurrent commit can land
        between any two of a multi-read aggregation's statements --
        returning, for example, an advanced cursor beside stale body
        state, which a caller that persists the cursor then skips
        forever.

        This is a DEFERRED ``BEGIN`` followed by one cheap ``SELECT``:
        the ``BEGIN`` alone starts no transaction in SQLite, so the first
        read is what actually acquires the WAL read mark that the rest of
        the block then sees. It is deliberately NOT
        :meth:`transaction`'s ``BEGIN IMMEDIATE`` -- no writer lock is
        taken and concurrent writers are never blocked. The block always
        ends in ``ROLLBACK``: nothing inside it may write, and a
        ``SAVEPOINT``-based reader (``scheduler.graph_snapshot``)
        composes inside it unchanged.

        Nesting is refused: an already-open transaction is some other
        owner's boundary, and silently joining it would make this
        context manager's own ``ROLLBACK`` discard that owner's work.
        """

        if self._connection.in_transaction:
            raise RuntimeError(
                "read_snapshot cannot nest inside an open transaction; "
                "the enclosing transaction already defines the snapshot"
            )
        self._connection.execute("BEGIN")
        try:
            # DEFERRED BEGIN acquires nothing on its own -- this read is
            # what pins the WAL snapshot every later statement shares.
            self._connection.execute(
                "SELECT coalesce(max(version), 0) FROM schema_migrations"
            ).fetchone()
            yield self
        finally:
            self._connection.execute("ROLLBACK")

    def schema_version(self) -> int:
        """Return the highest applied migration version."""

        value = self.scalar("SELECT coalesce(max(version), 0) FROM schema_migrations")
        return int(value)

    def scalar(self, sql: str, parameters: tuple[Any, ...] = ()) -> object:
        """Return the first column of the first result row."""

        row = self._connection.execute(sql, parameters).fetchone()
        if row is None:
            return None
        return row[0]

    def execute(
        self,
        sql: str,
        parameters: tuple[Any, ...] = (),
    ) -> sqlite3.Cursor:
        """Execute a read statement outside an explicit write transaction."""

        return self._connection.execute(sql, parameters)

    def close(self) -> None:
        """Close the underlying SQLite connection."""

        self._connection.close()


def bundled_migration_max() -> int:
    """The highest migration version this code's own bundle ships (INFRA-482)."""

    return max(shipped_migration_versions(_MIGRATIONS_DIR), default=0)


def stable_launcher_for(state_dir: Path) -> Path:
    """The deployed launcher that execs the ACTIVE runtime for ``state_dir``.

    It is the rendered bootstrap (``deploy/launchd.render_bootstrap``)
    installed at ``<state-dir>/bin``; the file name is spelled once, in
    :func:`hermes_orchestrator.hook_install.stable_launcher_path`.
    """

    from hermes_orchestrator.hook_install import stable_launcher_path

    return stable_launcher_path(state_dir)


class StaleRuntimeRefused(LiveDatabaseRefused):
    """INFRA-482: this code is older than the state database it was aimed at.

    A copy of the orchestrator whose bundled migrations stop below the
    database's recorded ``max(schema_migrations)`` cannot know the
    schema it would read or write, and used to fail later with a
    plausible, unrelated SQLite error. It refuses up front instead,
    before any statement touches the database, naming the launcher
    that runs the ACTIVE runtime when that launcher is actually
    installed; otherwise it advises a checkout new enough to open this
    database, since naming a launcher file that does not exist would
    just trade one wrong path for another.
    """

    reason = "stale_runtime_copy"

    def __init__(
        self,
        *,
        bundled_max: int,
        database_max: int,
        database: Path,
        launcher: Path | None,
    ) -> None:
        self.bundled_max = bundled_max
        self.database_max = database_max
        self.launcher = launcher
        if launcher is not None:
            advice = (
                f"run the ACTIVE runtime through {launcher} instead "
                f"(`{launcher} env` shows what is live)."
            )
        else:
            advice = (
                "no installed launcher was found; use a checkout that "
                f"ships migration {database_max} or later."
            )
        super().__init__(
            f"stale_runtime_copy: this hermes-orchestrator ({Path(__file__).parent}) "
            f"bundles migrations up to {bundled_max}, but {database} is at "
            f"schema {database_max}. It is a stale copy; {advice}",
            code="stale_runtime_copy",
        )


def _refuse_stale_runtime(connection: sqlite3.Connection, path: Path) -> None:
    """Refuse when ``path``'s recorded schema is ahead of this code's bundle.

    Reads the ledger only; writes nothing. A database that has not yet
    created ``schema_migrations`` counts as schema 0. The launcher is
    named only when it is actually installed (``is_file()``); a state
    dir with no deployed launcher gets version-N advice instead.
    """

    database_max = max(_recorded_versions(connection), default=0)
    bundled_max = bundled_migration_max()
    if database_max > bundled_max:
        launcher = stable_launcher_for(path.parent)
        raise StaleRuntimeRefused(
            bundled_max=bundled_max,
            database_max=database_max,
            database=path,
            launcher=launcher if launcher.is_file() else None,
        )


def read_schema_version(path: Path) -> int | None:
    """``max(schema_migrations)`` of ``path`` read-only, or ``None`` if absent.

    Opens ``mode=ro``: never creates, migrates or locks the database,
    and does not go through the live-identity guard, so a stale copy
    can still report what it is looking at.
    """

    if not path.exists():
        return None
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        versions = _recorded_versions(connection)
    finally:
        connection.close()
    return max(versions, default=0)


def _migrate_main(argv: list[str] | None = None) -> int:
    """``python -m hermes_orchestrator.db migrate <path>`` (INFRA-605).

    The rehearsal manifest's migrate phase and append-only tail run this
    on a disposable COPY of state. It opens ``migrate_live=True`` so a
    copy that happens to look deployed still migrates, which is exactly
    why it refuses the live state database itself: the live schema
    advances only through explicit runtime activation.
    """

    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="python -m hermes_orchestrator.db")
    verbs = parser.add_subparsers(dest="verb", required=True)
    migrate = verbs.add_parser(
        "migrate", help="apply pending migrations to a non-live database copy"
    )
    migrate.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    resolved = args.path.expanduser().resolve(strict=False)
    if _live_database_mode(resolved, migrate_live=True):
        print(
            f"refusing to migrate the live state database: {resolved}",
            file=sys.stderr,
        )
        return 2
    if not resolved.is_file():
        print(f"no database copy at {resolved}", file=sys.stderr)
        return 2
    database = Database.open(resolved, migrate_live=True)
    try:
        print(f"schema_version={database.schema_version()}")
    finally:
        database.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(_migrate_main())

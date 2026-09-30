BEGIN IMMEDIATE;

-- INFRA-280 (first bounded vertical consolidation): packet
-- prerequisites move from ``subagent_packets.depends_on_json`` -- a
-- private, per-row JSON list only the packet ledger itself ever read
-- -- onto the shared ``work_edges`` representation
-- (``0070_project_work_graph.sql``) already used for issue and
-- roadmap prerequisites. A packet dependency is recorded as one
-- ``work_edges`` row with the SAME ``kind = 'prerequisite'`` every
-- other prerequisite edge already uses -- there is only one durable
-- prerequisite meaning, never a packet-specific one --,
-- ``from_node = 'packet:<dependency packet id>'``,
-- ``to_node = 'packet:<packet id>'`` -- the exact node-id vocabulary
-- ``project_work_graph.packet_node_id`` already produces, so
-- ``build_graph`` needs no packet-specific edge derivation any more:
-- every prerequisite, issue/roadmap and packet alike, now comes from
-- one table, one query, one derivation rule.
--
-- Backfill (resumable): every existing packet's ``depends_on_json``
-- entries become ``work_edges`` rows here, in the SAME transaction as
-- every other write in this migration, so a crash before ``COMMIT``
-- leaves nothing durable to resume from and a re-run starts clean. The
-- ``INSERT OR IGNORE`` against ``work_edges``'s own
-- ``(from_node, to_node)`` primary key additionally makes the
-- statement itself idempotent even if a row it would produce already
-- exists (e.g. a prior application of this exact migration, or a
-- database that reached 108 once already and is being replayed) --
-- re-running this migration, or resuming a process that re-derives
-- the same backfill after an interruption, converges on the identical
-- edge set with zero duplicates and zero errors. ``json_each`` walks
-- each row's ``depends_on_json`` array directly; a packet with no
-- dependencies (``'[]'``) contributes no rows.
--
-- Sol correction 3039b114 (INFRA-280 packet 3 rework): the ``INSERT OR
-- IGNORE`` below writes ``kind='prerequisite'`` -- the SAME default
-- ``WorkGraphStore.upsert_edge_in`` already uses for every other
-- prerequisite edge -- so it needs no Python-side kind normalization
-- to be correct. ``work_edges`` is globally keyed by
-- ``(from_node, to_node)`` alone, so a pre-108 database can already
-- hold a row for the exact same ``packet:<dependency> ->
-- packet:<dependent>`` pair, written earlier by
-- ``WorkGraphStore.upsert_edge_in`` under that same default (back when
-- packet readiness still came entirely from ``depends_on_json``); left
-- as found, this ``INSERT OR IGNORE`` is correctly a no-op for it --
-- one canonical row, already the one meaning every reader (
-- ``build_graph``, ``SubagentPackets.reserve``/``_dependencies_of``,
-- ``work_context._packet_dependency_ids``) agrees on. The one
-- remaining hazard is a pre-existing row for that exact pair owned by
-- a DIFFERENT project: a Python-side compatibility step,
-- ``db._refuse_cross_project_packet_dependency_edges`` (run by
-- ``Database._apply_migrations`` immediately BEFORE this script, via
-- ``_COMPATIBILITY_STEPS[108]``), raises ``MigrationIncompatible`` --
-- refusing the WHOLE 108 upgrade before any row is written -- rather
-- than silently hiding that dependency behind another project's edge.
-- See ``docs/infra-280-dependency-edges.md`` §7 for the full account
-- and ``tests/test_db.py``'s packet-3 tests for the proof.
INSERT OR IGNORE INTO work_edges (from_node, to_node, project_key, kind, created_at)
SELECT
    'packet:' || dependency.value,
    'packet:' || subagent_packets.packet_id,
    subagent_packets.project_key,
    'prerequisite',
    subagent_packets.created_at
FROM subagent_packets, json_each(subagent_packets.depends_on_json) AS dependency
WHERE json_valid(subagent_packets.depends_on_json)
  AND dependency.value IS NOT NULL
  AND dependency.value != '';

-- Writer removal: as of this migration, ``SubagentPackets.create``
-- (``subagent_packets.py``) stops writing real dependency data into
-- ``depends_on_json`` for any NEW packet -- it always stores ``'[]'``
-- there and writes the SAME ``work_edges`` row shape backfilled above,
-- in the same transaction as the packet insert, instead. Every reader
-- (``SubagentPackets.reserve``/``released_planned``/``released_dependents``,
-- ``project_work_graph.build_graph``, ``work_context._released_packets``)
-- now reads ``work_edges`` exclusively and never consults
-- ``depends_on_json`` for a packet's live prerequisites.
--
-- Remaining compatibility obligation: this migration does NOT drop the
-- ``depends_on_json`` column. It stays, NOT NULL, purely for
-- historical readability -- a pre-108 packet's ORIGINAL declared
-- dependency list is legible straight off its row without joining
-- ``work_edges`` (whose ``created_at`` here is only inherited from the
-- packet row, not independently evidenced). Dropping the column
-- (SQLite requires a table rebuild for that) is left to a later
-- cleanup vertical, once nothing depends on the historical column
-- being byte-identical to what a pre-108 writer produced.
INSERT INTO schema_migrations(version, applied_at)
VALUES (108, CURRENT_TIMESTAMP);

COMMIT;

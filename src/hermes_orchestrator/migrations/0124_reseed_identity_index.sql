BEGIN IMMEDIATE;
-- INFRA-371 correction 34c0d70b (Sol packet 6, important): an INDEXED
-- durable authority for ``identity_reseeded`` event deduplication.
--
-- ``graph_lifecycle._append_identity_reseeded`` (the live write
-- boundaries ``WorktreeLeases.register_in``/``SubagentPackets.create``,
-- ``dedupe_by_identity=True``) used to decide "is this identity already
-- journaled?" with ``SELECT 1 FROM events WHERE event_type IN (...) AND
-- json_extract(payload_json, '$.worktree_identity') = ?`` -- the
-- ``events`` table has only its aggregate index, so EXPLAIN QUERY PLAN
-- reported ``SCAN events``, and the query ran INSIDE the packet/lease
-- writer's own ``BEGIN IMMEDIATE``: 10/1,000/5,000 unrelated events cost
-- 5,074/9,034/25,034 SQLite VM steps under the sole writer lock, growing
-- without bound with global event history.
--
-- ``worktree_identity_reseeds`` is the dedicated reconciliation
-- projection both reseed event types (``worktree.identity_reseeded``,
-- ``subagent_packet.identity_reseeded``) share: exactly one row per
-- reseeded ``wt:phys:`` identity (its PRIMARY KEY -- SQLite's automatic
-- unique index is the lookup), naming the ONE durable event that
-- journaled it. Every writer records it with ``INSERT OR IGNORE`` in the
-- SAME transaction as the row and the event, so uniqueness/replay
-- authority commits or rolls back together with them; a live boundary's
-- dedupe is that INSERT's rowcount (0 = already journaled), a PK seek
-- whose cost is independent of how many events exist. No JSON scan, no
-- application-side cache: a retry through a genuine process restart
-- consults the identical durable row.
CREATE TABLE worktree_identity_reseeds (
    worktree_identity TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    aggregate_type TEXT NOT NULL,
    aggregate_id TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
-- One-time backfill from every reseed event already journaled (the
-- earliest per identity, in sequence order), so history that predates
-- this projection deduplicates exactly as the old cross-type event scan
-- did. This is the LAST full scan of ``events`` for this purpose, run
-- once here inside the migration's own transaction -- never again under
-- a writer's lock.
INSERT OR IGNORE INTO worktree_identity_reseeds(
    worktree_identity, event_id, aggregate_type, aggregate_id, recorded_at
)
SELECT json_extract(payload_json, '$.worktree_identity'), event_id,
       aggregate_type, aggregate_id, occurred_at
FROM events
WHERE event_type IN ('worktree.identity_reseeded',
                     'subagent_packet.identity_reseeded')
  AND json_extract(payload_json, '$.worktree_identity') IS NOT NULL
ORDER BY sequence;
INSERT INTO schema_migrations(version, applied_at)
VALUES (124, CURRENT_TIMESTAMP);
COMMIT;

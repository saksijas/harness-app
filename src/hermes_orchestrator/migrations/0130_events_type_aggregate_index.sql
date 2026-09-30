BEGIN IMMEDIATE;
-- INFRA-429: index ``events`` by (event_type, aggregate_id, sequence) so
-- the daemon maintenance tick stops full-scanning the table.
--
-- ``events`` shipped with exactly one index, ``events_aggregate_idx``
-- ON events(aggregate_type, aggregate_id, sequence) (0001_initial).
-- Every per-tick idempotence probe that asks "has THIS event_type
-- already been journaled for THIS aggregate_id?" -- without naming an
-- ``aggregate_type`` -- therefore had no usable index and planned as
-- ``SCAN events``: post_merge's successor/advance/applier probes,
-- merger_turns' held/blocked probes, channel_hub's fallback renewal
-- count, credential_renewal's ownership and trigger-settlement reads,
-- administrative_wake_delivery's catch-up read. On the live database
-- that is 101,216 rows scanned per probe, several probes per tick,
-- growing without bound with global event history.
--
-- The LIVE database already carries this index under this EXACT name,
-- hand-created as a repair while this migration did not exist:
--
--   CREATE INDEX events_type_aggregate_idx
--       ON events(event_type, aggregate_id, sequence)
--
-- The column list and order below are IDENTICAL to that live
-- definition, and the statement is ``CREATE INDEX IF NOT EXISTS``, so
-- applying 0130 to the live database ADOPTS the existing index (a
-- no-op) instead of colliding with its name, and creates it on every
-- fresh database. ``sequence`` is the third column because every one of
-- those probes either orders by it, takes MAX/LIMIT 1 over it, or
-- compares it -- with it in the index the probe is a covering SEARCH.
--
-- Rollback: this migration adds an index and nothing else. An older
-- runtime generation reading a database that has it simply ignores an
-- index it does not know about (SQLite resolves indexes by the query
-- planner, never by name from application code), so rolling the runtime
-- back needs no schema change; the index can also be dropped by hand
-- with ``DROP INDEX IF EXISTS events_type_aggregate_idx`` with no
-- effect on correctness, only on plan shape.
CREATE INDEX IF NOT EXISTS events_type_aggregate_idx
    ON events(event_type, aggregate_id, sequence);

INSERT INTO schema_migrations(version, applied_at) VALUES (130, CURRENT_TIMESTAMP);
COMMIT;

BEGIN IMMEDIATE;

-- INFRA-302: the host-wide subscription-rotation FIFO, one row per cell,
-- ordered by insertion; only the head row rotates. ``handoff_id`` names
-- the handoff the item is driven for (NULL until the worker binds it), so
-- release is keyed on (cell_id, handoff_id); ``waiting_since`` paces the
-- daemon's retry of a head with no free subscription.
CREATE TABLE rotation_queue (
    position INTEGER PRIMARY KEY AUTOINCREMENT,
    cell_id TEXT NOT NULL UNIQUE,
    handoff_id TEXT,
    waiting_since TEXT
);
INSERT INTO schema_migrations(version, applied_at)
VALUES (89, CURRENT_TIMESTAMP);
COMMIT;

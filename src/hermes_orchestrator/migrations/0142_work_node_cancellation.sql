BEGIN IMMEDIATE;

-- INFRA-609: why a cancelled roadmap node was cancelled, when, and what
-- replaced it -- on the node's own row, beside ``state`` and
-- ``parked_reason``, so the console's Cancelled section and the
-- cancelled-prerequisite repair read one durable record instead of
-- guessing from free text.
--
-- Numbered 0142, not 0141: origin/main's max is 0140 and 0141 is
-- claimed by an in-flight branch. The runner applies every unrecorded
-- version in file order, so the gap is harmless.
--
-- ``cancel_reason``
--   ``obsolete`` (the work is no longer needed), ``duplicate`` (another
--   item carries it) or ``superseded`` (a ruling replaced it). NULL on a
--   row cancelled before this column existed; readers then infer the
--   reason from ``parked_reason``.
-- ``replaced_by``
--   The node id that carries this work now (``roadmap:``/``issue:``/
--   ``packet:``). A dependant's prerequisite link moves onto it.
-- ``cancelled_at``
--   When the node entered ``cancelled``. NULL on a legacy row; readers
--   fall back to ``updated_at``.
--
-- All three are cleared by every writer that moves the node out of
-- ``cancelled`` (``set_node_state_in``, ``upsert_node_in`` and
-- ``graph_lifecycle.CLEAR_CANCELLATION_SQL``'s users).
ALTER TABLE work_nodes ADD COLUMN cancel_reason TEXT CHECK (
    cancel_reason IS NULL
    OR cancel_reason IN ('obsolete', 'duplicate', 'superseded')
);
ALTER TABLE work_nodes ADD COLUMN replaced_by TEXT;
ALTER TABLE work_nodes ADD COLUMN cancelled_at TEXT;

INSERT INTO schema_migrations(version, applied_at)
VALUES (142, CURRENT_TIMESTAMP);

COMMIT;

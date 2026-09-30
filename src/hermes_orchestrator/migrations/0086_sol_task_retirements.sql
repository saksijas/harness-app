BEGIN IMMEDIATE;

-- INFRA-303 (operator correction "duplicate role replacement"): append-only
-- audit trail for ``sol_task_reconcile.RetireDuplicateSolTask`` -- the one
-- supported owner-scoped retirement of an unreferenced duplicate Sol task
-- created by failed or bootstrap startup recovery. One row per successful
-- retirement, never updated or deleted:
--
--   * ``thread_id``/``task_name`` name the archived duplicate task.
--   * ``reason`` is the fixed machine reason this retirement proceeded
--     under (e.g. "bootstrap_duplicate_unreferenced").
--   * ``current_thread_id``/``current_generation`` record the live
--     reviewer-channel identity this retirement was performed relative
--     to, if one exists for the project at retirement time.
--   * ``references_json`` is the full ``codex_merger.ThreadReferences``
--     snapshot proving zero live/historical bindings named the retired
--     thread at retirement time -- the evidence a refusal would have
--     been raised on instead, had any binding been non-zero.
--   * ``archived_at`` is when the one supported provider effect
--     (``thread/archive``) was issued.
--   * ``recorded_at`` is when this audit row itself was durably written,
--     in the same transaction as the ``sol_task.retired`` event.
--
-- A thread already found archived with no references is idempotently
-- reported ``already_retired`` with zero writes -- this table gains no
-- row and no event is journaled for that replay.
CREATE TABLE sol_task_retirements (
    retirement_id TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    task_name TEXT,
    reason TEXT NOT NULL,
    current_thread_id TEXT,
    current_generation INTEGER,
    references_json TEXT NOT NULL,
    archived_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

INSERT INTO schema_migrations(version, applied_at)
VALUES (86, CURRENT_TIMESTAMP);

COMMIT;

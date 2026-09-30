BEGIN IMMEDIATE;

-- INFRA-303 Sol correction 13d6e8dd (C03): a durable, replayable
-- distinction between a channel merely PROVEN readable/identity-verified
-- (``ready``) and one whose configuration -- canonical naming, Pinned
-- placement, and goal set -- has actually completed. Before this
-- correction, ``configure_adopted_thread`` published ``ready`` BEFORE
-- running naming/pinning/goal, so a crash or a single transient RPC
-- failure between the CAS and those steps left a channel that reads as
-- fully configured (``ready``) but is not: a caller resuming from
-- ``sol_task_reconcile``'s "already ready => configured" shortcut would
-- skip the remaining idempotent effects entirely.
--
-- ``configured_at`` is stamped, in the SAME transaction that publishes
-- ``ready``, only AFTER naming/pinning/goal (and, for a freshly created
-- thread, package binding) have all already succeeded -- both by
-- ``CodexMerger._finish_configuration`` (created and startup-adopted
-- threads) and by the reordered ``CodexMerger.configure_adopted_thread``
-- (replacement-adopted threads). A ``ready`` row with a NULL
-- ``configured_at`` is therefore proof that configuration did not
-- finish; ``SolTaskReconcile._drive``'s shortcut now requires it to be
-- set at the exact recorded target before treating the operation as
-- ``configured``, re-running ``configure_adopted_thread`` (safe: every
-- effect it performs is idempotent) otherwise.
ALTER TABLE reviewer_channels ADD COLUMN configured_at TEXT;

-- INFRA-303 Sol correction 13d6e8dd (C04): a recorded retirement INTENT
-- whose target became the project's current task through a competing
-- claim (or the target of an open reconciliation) is never archived and
-- never reads as an accomplished retirement. It closes as 'superseded'
-- -- distinct from 'finalized', which means the task WAS archived -- so
-- the audit table never claims an archive that did not happen, and a
-- superseded row neither reserves the thread nor excludes it from
-- discovery. Rebuilt because SQLite cannot widen a CHECK in place.
CREATE TABLE sol_task_retirements_new (
    retirement_id TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    task_name TEXT,
    reason TEXT NOT NULL,
    current_thread_id TEXT,
    current_generation INTEGER,
    references_json TEXT NOT NULL,
    archived_at TEXT,
    recorded_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'finalized'
        CHECK (state IN ('intended', 'archived', 'finalized', 'superseded')),
    intended_at TEXT
);

INSERT INTO sol_task_retirements_new(
    retirement_id, project_key, thread_id, task_name, reason,
    current_thread_id, current_generation, references_json,
    archived_at, recorded_at, state, intended_at
)
SELECT
    retirement_id, project_key, thread_id, task_name, reason,
    current_thread_id, current_generation, references_json,
    archived_at, recorded_at, state, intended_at
FROM sol_task_retirements;

DROP TABLE sol_task_retirements;
ALTER TABLE sol_task_retirements_new RENAME TO sol_task_retirements;

CREATE UNIQUE INDEX sol_task_retirements_open_thread
    ON sol_task_retirements(project_key, thread_id)
    WHERE state NOT IN ('finalized', 'superseded');

INSERT INTO schema_migrations(version, applied_at)
VALUES (88, CURRENT_TIMESTAMP);

COMMIT;

BEGIN IMMEDIATE;

-- INFRA-303 Sol correction 32d4c11f: durable operation-target/phase
-- tracking for SolTaskReconcile, and a retirement-intent state machine
-- for RetireDuplicateSolTask -- both crash-replay AND race-safe.
--
-- sol_task_reconciliations: one row per reconcile attempt for a
-- project, binding the EXACT chosen target thread/generation BEFORE
-- any provider effect (``begin_replacement``) and advancing ``phase``
-- after each durable boundary:
--
--   claimed        -- target chosen and durably bound; nothing else yet.
--   replaced       -- ``complete_replacement`` committed the channel at
--                     ``target_thread_id``.
--   configured     -- ``configure_adopted_thread`` finished.
--   team_rebound   -- ``ProjectTeamService.replace_sol`` committed.
--   completed      -- retirement of the former current thread attempted
--                     (retired, already_retired, or left readable) and
--                     reported; a terminal state.
--   refused        -- the attempt never reached ``claimed`` (a
--                     precondition failed); also terminal.
--
-- A crash between any two of these never re-discovers or re-picks a
-- target: :meth:`SolTaskReconcile.run` resumes an unfinished row (phase
-- NOT IN ('completed','refused')) from its recorded phase toward its
-- recorded target. The partial unique index enforces at most ONE
-- unfinished row per project at a time -- also the mutation fence
-- :class:`RetireDuplicateSolTask` reads before ever touching a
-- ``sol_task_retirements`` row: a live unfinished reconciliation for the
-- project (other than the one driving the retirement itself) refuses a
-- concurrent retirement with ``reconcile_in_progress``.
CREATE TABLE sol_task_reconciliations (
    operation_id TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    current_thread_id TEXT NOT NULL,
    current_generation INTEGER NOT NULL,
    target_thread_id TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN (
        'claimed', 'replaced', 'configured', 'team_rebound',
        'completed', 'refused'
    )),
    reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE UNIQUE INDEX sol_task_reconciliations_open_project
    ON sol_task_reconciliations(project_key)
    WHERE phase NOT IN ('completed', 'refused');

-- sol_task_retirements gains a durable retirement-INTENT state machine:
--
--   intended   -- recorded, under the SAME mutation-fence transaction as
--                 the freshly re-proven task_is_current/task_bound_to_team/
--                 task_referenced checks, BEFORE the one external effect
--                 (``thread/archive``) is ever dispatched.
--   archived   -- the external archive is known to have succeeded (either
--                 just now, or discovered already true on replay); not
--                 yet finalized.
--   finalized  -- the audit row and its ``sol_task.retired`` event are
--                 both durably complete -- the terminal, steady state
--                 every pre-INFRA-303-correction row is backfilled to.
--
-- A crash after the external archive succeeds but before the audit
-- transaction commits replays as an ``intended``/``archived`` row --
-- never a second ``thread/archive`` call, never a second event: replay
-- re-proves the external state (never blindly re-archives an
-- ``intended`` row) and finalizes exactly once. A thread found archived
-- with NO row at all (this project/thread pair never appeared here) is
-- a pre-existing external archive, reported ``already_retired`` with
-- zero writes.
-- ``archived_at`` must become nullable (an 'intended' row is inserted
-- BEFORE the archive happens, so it has none yet) -- SQLite's ALTER
-- TABLE cannot relax a NOT NULL constraint in place, so the table is
-- rebuilt: every existing row is 'finalized' (already fully complete
-- under the pre-correction contract) with its ``archived_at`` preserved
-- exactly and ``intended_at`` left NULL (no intent phase ever existed
-- for it).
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
        CHECK (state IN ('intended', 'archived', 'finalized')),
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
    archived_at, recorded_at, 'finalized', NULL
FROM sol_task_retirements;

DROP TABLE sol_task_retirements;
ALTER TABLE sol_task_retirements_new RENAME TO sol_task_retirements;

CREATE UNIQUE INDEX sol_task_retirements_open_thread
    ON sol_task_retirements(project_key, thread_id)
    WHERE state != 'finalized';

INSERT INTO schema_migrations(version, applied_at)
VALUES (87, CURRENT_TIMESTAMP);

COMMIT;

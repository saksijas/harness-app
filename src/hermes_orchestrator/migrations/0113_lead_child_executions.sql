BEGIN IMMEDIATE;
-- INFRA-359: one ``lead_children`` row per EXECUTION of a reusable
-- native child, not one row per child id.
--
-- Before this migration the table was keyed on (session_id, child_id)
-- and ``LeadChildTracker.child_started`` inserted with INSERT OR
-- IGNORE, so a child that Claude Code resumed for new work (same
-- ``agent_id``, a new SubagentStart) after its first completion kept
-- its single ``completed`` row: the resumed execution did source work
-- while the ledger reported nothing running, and its later SubagentStop
-- was a compare-and-swap miss. Live evidence (PR2, 2026-09-16): child
-- a4dd43d35a8c89f97 had ONE completed row and FOUR distinct evidenced
-- invocation ids.
--
-- Each row is now one execution: ``execution`` is the per-child
-- sequence (1 for the first start, 2 for the first resume, ...), and
-- ``tool_use_id`` is the ONE invocation that execution is bound to --
-- the launching Agent ``tool_result``'s ``tool_use_id`` or the one a
-- ``<task-notification>`` names (the live SubagentStop payload carries
-- only ``agent_id``) -- NULL until evidenced. A late stop
-- for an earlier invocation can therefore never settle a newer
-- execution, and prior completions are never erased by a resume.
--
-- Existing rows become execution 1 of their child. ``tool_use_id`` is
-- backfilled only where the evidence ledger (``lead_child_invocations``)
-- names exactly ONE invocation for that child; a child with several
-- evidenced invocations and one row is exactly the stale-history case
-- this issue exists for, and its missing executions are NOT invented
-- here -- history stays as observed, and the row stays unbound.
CREATE TABLE lead_children_executions (
    session_id TEXT NOT NULL,
    child_id TEXT NOT NULL,
    execution INTEGER NOT NULL DEFAULT 1 CHECK (execution >= 1),
    state TEXT NOT NULL CHECK (state IN ('started', 'completed')),
    started_at TEXT NOT NULL,
    completed_at TEXT,
    tool_use_id TEXT,
    -- 0 when the execution was closed because the runtime RESTARTED the
    -- child (a SubagentStart arrived while this execution was still
    -- open, which only happens after the child stopped) and its own
    -- SubagentStop has not been observed yet; that late stop, when it
    -- arrives, is absorbed by this row instead of settling a newer one.
    stop_observed INTEGER NOT NULL DEFAULT 1 CHECK (stop_observed IN (0, 1)),
    PRIMARY KEY (session_id, child_id, execution)
);
-- The backfill binds a legacy row to an invocation ONLY when the
-- evidence ledger names exactly one invocation for that child AND no
-- other child in the same session names that same invocation -- the
-- shared-invocation shape migration 0097 documents as real ambiguity.
-- Anything else stays NULL, so the partial unique index below can never
-- refuse the migration on legacy data.
CREATE TEMP TABLE sole_invocations AS
SELECT session_id, child_id, MIN(tool_use_id) AS tool_use_id
FROM lead_child_invocations
GROUP BY session_id, child_id
HAVING COUNT(DISTINCT tool_use_id) = 1;
DELETE FROM sole_invocations
WHERE EXISTS (
    SELECT 1 FROM lead_child_invocations j
    WHERE j.session_id = sole_invocations.session_id
      AND j.tool_use_id = sole_invocations.tool_use_id
      AND j.child_id <> sole_invocations.child_id
);
INSERT INTO lead_children_executions(
    session_id, child_id, execution, state, started_at, completed_at,
    tool_use_id, stop_observed
)
SELECT
    lc.session_id,
    lc.child_id,
    1,
    lc.state,
    lc.started_at,
    lc.completed_at,
    (
        SELECT s.tool_use_id FROM sole_invocations s
        WHERE s.session_id = lc.session_id AND s.child_id = lc.child_id
    ),
    1
FROM lead_children lc;
DROP TABLE sole_invocations;
DROP TABLE lead_children;
ALTER TABLE lead_children_executions RENAME TO lead_children;
-- The live set every capacity, continuation and shutdown read scans.
CREATE INDEX lead_children_live
    ON lead_children(session_id, state);
-- One invocation binds at most one execution within a session: the
-- structural guarantee that a duplicate or delayed SubagentStop naming
-- an already-settled invocation can never be re-applied to a newer row.
CREATE UNIQUE INDEX lead_children_invocation
    ON lead_children(session_id, tool_use_id)
    WHERE tool_use_id IS NOT NULL;
INSERT INTO schema_migrations(version, applied_at)
VALUES (113, CURRENT_TIMESTAMP);
COMMIT;

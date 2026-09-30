BEGIN IMMEDIATE;
-- INFRA-359 correction 138928fb (P1): migration history is immutable, so
-- 0113 is restored byte-for-byte to the content the Merger already
-- reviewed at aaa5f9f (state IN ('started', 'completed'), no
-- ``lead_children_reserved`` index). Any installed database that
-- already applied that reviewed 0113 -- the live Hermes database
-- among them -- keeps the OLD CHECK constraint and has no reserved
-- index; ``Database.open`` never re-runs a version already present in
-- ``schema_migrations``, so the resume-reservation state this issue
-- needs can only arrive as a new, forward migration. This one rebuilds
-- ``lead_children`` with the ``reserved`` state and the reservation
-- index, safe both for a database shaped by the former 0113 and for a
-- fresh install that runs 0113 then 0114 back to back; it copies every
-- column and every row unchanged and is idempotent under replay.
CREATE TABLE lead_children_reserved_executions (
    session_id TEXT NOT NULL,
    child_id TEXT NOT NULL,
    execution INTEGER NOT NULL DEFAULT 1 CHECK (execution >= 1),
    -- ``reserved`` is a RESUME launch reservation: the PreToolUse
    -- SendMessage gate writes it, bound to the SendMessage tool-use id,
    -- before the runtime restarts the child; the following SubagentStart
    -- for that child moves it to ``started``. It counts as a worker from
    -- the moment it is written, exactly like a reserved packet.
    state TEXT NOT NULL CHECK (state IN ('reserved', 'started', 'completed')),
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
INSERT INTO lead_children_reserved_executions(
    session_id, child_id, execution, state, started_at, completed_at,
    tool_use_id, stop_observed
)
SELECT
    session_id, child_id, execution, state, started_at, completed_at,
    tool_use_id, stop_observed
FROM lead_children;
DROP TABLE lead_children;
ALTER TABLE lead_children_reserved_executions RENAME TO lead_children;
-- The live set every capacity, continuation and shutdown read scans.
CREATE INDEX lead_children_live
    ON lead_children(session_id, state);
-- One invocation binds at most one execution within a session: the
-- structural guarantee that a duplicate or delayed SubagentStop naming
-- an already-settled invocation can never be re-applied to a newer row.
CREATE UNIQUE INDEX lead_children_invocation
    ON lead_children(session_id, tool_use_id)
    WHERE tool_use_id IS NOT NULL;
-- At most one resume reservation per child at a time, so the resume
-- gate's replay is a structural no-op and a SubagentStart can consume
-- exactly one reservation.
CREATE UNIQUE INDEX lead_children_reserved
    ON lead_children(session_id, child_id)
    WHERE state = 'reserved';
INSERT INTO schema_migrations(version, applied_at)
VALUES (114, CURRENT_TIMESTAMP);
COMMIT;

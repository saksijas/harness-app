BEGIN IMMEDIATE;
-- INFRA-331: one durable receipt per project-duo decommission. The row
-- is written in the SAME transaction that retires the project team and
-- fences every owned identity, so an idempotent retry finds it and
-- returns the identical terminal result without re-proving or
-- re-writing anything. external_json carries the replayable receipts
-- for the surfaces/tasks closed only AFTER that commit (cmux
-- workspaces, the Sol task, channel launch files); state moves
-- committed -> closed once every external close is confirmed, or
-- partial while any remains pending/uncertain (project-decommission
-- recover replays them).
CREATE TABLE project_decommissions (
    decommission_id TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    generation INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('committed', 'partial', 'closed')),
    evidence_json TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    external_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (project_key, generation)
);
INSERT INTO schema_migrations(version, applied_at)
VALUES (105, CURRENT_TIMESTAMP);
COMMIT;

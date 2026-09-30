BEGIN IMMEDIATE;

-- INFRA-234: the remote console's "pause"/"resume" intents already
-- reach HermesCommandService (hermes_tools.PauseCommand /
-- ResumeCommand) but resolve to no handler, so the operator's pause
-- request is silently unexecutable. A project pause is a durable,
-- single-live-row fact: a row exists in this table iff the project is
-- currently paused, so PRIMARY KEY(project_key) both enforces "at most
-- one live pause per project" and makes "is this project paused" a
-- plain row-existence check. Resuming deletes the row rather than
-- flipping a flag, so there is never a stale paused-but-inactive row
-- to reconcile.
CREATE TABLE project_pauses (
    project_key TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    actor TEXT NOT NULL,
    paused_at TEXT NOT NULL
);

INSERT INTO schema_migrations(version, applied_at)
VALUES (64, CURRENT_TIMESTAMP);

COMMIT;

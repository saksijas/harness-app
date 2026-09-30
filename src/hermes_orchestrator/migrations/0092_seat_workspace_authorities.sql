BEGIN IMMEDIATE;
-- INFRA-319: immutable launch/workspace authority belongs to the stable
-- managed Seat, never to mutable issue-worktree writer custody.  There is
-- deliberately no historical INSERT/backfill here: an already-running Seat
-- is admitted only through the guarded owner-scoped reconciliation path.
CREATE TABLE seat_workspace_authorities (
    authority_id TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    cell_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    profile_alias TEXT NOT NULL,
    binding_id TEXT NOT NULL,
    surface_generation INTEGER NOT NULL,
    worker_generation INTEGER NOT NULL,
    package_hash TEXT NOT NULL,
    workspace_uuid TEXT NOT NULL,
    surface_uuid TEXT NOT NULL,
    anchor_id TEXT NOT NULL,
    executable_path TEXT NOT NULL,
    launch_id TEXT NOT NULL,
    seat_pid INTEGER NOT NULL,
    process_create_time REAL NOT NULL,
    observed_cwd TEXT NOT NULL,
    canonical_cwd TEXT NOT NULL,
    reconciled_at TEXT NOT NULL,
    UNIQUE(cell_id, session_id, binding_id, seat_pid, process_create_time),
    FOREIGN KEY (launch_id) REFERENCES managed_launches(launch_id)
);
CREATE INDEX seat_workspace_authorities_by_seat
    ON seat_workspace_authorities(cell_id, session_id, binding_id);
INSERT INTO schema_migrations(version, applied_at)
VALUES (92, CURRENT_TIMESTAMP);
COMMIT;

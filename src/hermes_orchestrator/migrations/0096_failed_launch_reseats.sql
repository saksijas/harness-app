-- INFRA-302 (reopened, operator correction 2026-09-13T18:41Z): a
-- FAILED-LAUNCH RESEAT is the owner-scoped recovery for a current cell
-- whose first assignment was never acknowledged and which holds no child,
-- packet, Candidate, or Review work, seated on a profile that is durably
-- Fable-capped. It is deliberately NOT a handoff: the handoff/permit
-- machinery protects transferred implementation custody, and this seat
-- never had any. This row is the durable authority the transition runs
-- under -- staged replacement seat recognition, the atomic ownership
-- transfer, the assignment successor, and the post-confirmation
-- retirement all key on it -- so every phase is replayable from the row
-- alone and no synthetic handoff, permit, or raw custody edit is needed.
BEGIN IMMEDIATE;

CREATE TABLE failed_launch_reseats (
    reseat_id TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    cell_id TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    lane_role TEXT NOT NULL DEFAULT 'development',
    incumbent_session_id TEXT NOT NULL,
    incumbent_profile_alias TEXT NOT NULL,
    incumbent_generation INTEGER NOT NULL,
    replacement_session_id TEXT NOT NULL,
    replacement_profile_alias TEXT NOT NULL,
    -- The never-acknowledged first assignment this reseat supersedes and
    -- the successor it publishes for the replacement (set at transfer).
    assignment_id TEXT NOT NULL,
    successor_assignment_id TEXT,
    work_claim_id TEXT,
    worktree_lease_id TEXT,
    package_hash TEXT,
    -- Evidence the reseat was authorized on: the incumbent profile's
    -- durable cap horizon and the replacement's fresh provider-confirmed
    -- availability observation.
    capped_until TEXT,
    replacement_observation_id INTEGER,
    staged_binding_id TEXT,
    state TEXT NOT NULL CHECK (
        state IN ('staged', 'transferred', 'completed', 'abandoned')
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    transferred_at TEXT,
    completed_at TEXT,
    abandon_reason TEXT
);

-- One live reseat per cell, and one live reseat per replacement profile:
-- two cells can never stage against the same subscription.
CREATE UNIQUE INDEX failed_launch_reseats_live_cell
    ON failed_launch_reseats(cell_id)
    WHERE state IN ('staged', 'transferred');
CREATE UNIQUE INDEX failed_launch_reseats_live_replacement
    ON failed_launch_reseats(replacement_profile_alias)
    WHERE state IN ('staged', 'transferred');

INSERT INTO schema_migrations(version, applied_at)
VALUES (96, CURRENT_TIMESTAMP);
COMMIT;

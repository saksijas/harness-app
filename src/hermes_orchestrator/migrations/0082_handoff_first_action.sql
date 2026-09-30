BEGIN IMMEDIATE;
-- INFRA-184 (reopened 2026-09-09): a replacement lead's first turn must
-- plan and BEGIN executing, not merely acknowledge and restate. The
-- rotation now records, in the same acknowledgement transition as the
-- restated next action, both what the replacement SAID it started
-- (first_action_started, its structured self-report) and the bounded
-- provenance of the executable action the rotation itself OBSERVED on the
-- replacement's stream (first_action_observed: tool-use id, tool, and a
-- bounded input summary). An acknowledge-only reply, or a self-report
-- with no observed action, is never durably counted as success, and a
-- recovered rotation can see what its replacement already began without
-- re-running it. NULL means the row predates this migration (or is not
-- yet acknowledged). Additive only: two nullable columns on handoffs.
ALTER TABLE handoffs ADD COLUMN first_action_started TEXT;
ALTER TABLE handoffs ADD COLUMN first_action_observed TEXT;

-- The replacement's first turn now begins execution BEFORE the transfer
-- that makes it the durable foreground owner, so that turn runs under a
-- narrow durable provisional execution authority instead of prompt
-- wording. One row per issued permit, bound to the handoff, the incumbent
-- and replacement identities, the cell's active worker binding generation,
-- the bound package, and the exact worktree lease/branch/head. At most one
-- permit is active per cell. active -> consumed happens in the same
-- transaction as the cell transfer; active -> revoked on a cap, launch
-- failure, acknowledge-only turn, or unbacked self-report; an expired
-- permit is simply never live. See hermes_orchestrator.handoff_permits.
CREATE TABLE handoff_execution_permits (
    permit_id TEXT PRIMARY KEY,
    handoff_id TEXT NOT NULL,
    cell_id TEXT NOT NULL,
    project_key TEXT NOT NULL,
    incumbent_session_id TEXT NOT NULL,
    replacement_session_id TEXT NOT NULL,
    replacement_profile_alias TEXT NOT NULL,
    binding_id TEXT,
    binding_generation INTEGER,
    package_hash TEXT,
    work_claim_id TEXT,
    assignment_id TEXT,
    worktree_lease_id TEXT,
    lease_issue_id TEXT,
    worktree_path TEXT,
    branch TEXT,
    head_sha TEXT,
    state TEXT NOT NULL CHECK (
        state IN ('active', 'consumed', 'revoked')
    ),
    issued_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    revoked_at TEXT,
    revoke_reason TEXT,
    -- The first authorized action the PreToolUse gate admitted under this
    -- permit (tool class and a sanitized reference: a lease-relative path,
    -- packet:<id>, or a transition name). Once recorded, the bound HEAD is
    -- allowed to advance (the replacement's own checkpoints); until then
    -- every gate re-proves the pre-action HEAD.
    first_action_at TEXT,
    first_action_tool TEXT,
    first_action_ref TEXT
);
CREATE UNIQUE INDEX handoff_execution_permits_active
    ON handoff_execution_permits(cell_id)
    WHERE state = 'active';
CREATE INDEX handoff_execution_permits_replacement
    ON handoff_execution_permits(replacement_session_id, state);
INSERT INTO schema_migrations(version, applied_at)
VALUES (82, CURRENT_TIMESTAMP);
COMMIT;

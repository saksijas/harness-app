BEGIN IMMEDIATE;

-- INFRA-297: post-reboot recovery. Three append-only/audited tables.

-- (A) One audit row per successful post-reboot channel re-association:
-- the closed pre-reboot registration it superseded, the recorded host
-- boot time that proved the reboot boundary, the CURRENTLY live seat and
-- sidecar pids re-proven through the active cmux binding and managed
-- launch evidence, and the reconnect grant it minted. Never updated.
CREATE TABLE channel_reboot_reassociations (
    reassociation_id TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    cell_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    profile_alias TEXT NOT NULL,
    -- Two DISTINCT generation domains, both preserved: the cmux surface
    -- binding's generation (the launch/surface epoch, e.g. 12) and the
    -- active worker binding's generation (the seat/package epoch, e.g. 4)
    -- at which the non-null package hash was proven.
    surface_generation INTEGER NOT NULL,
    binding_generation INTEGER NOT NULL,
    package_hash TEXT NOT NULL,
    prior_registration_id TEXT NOT NULL,
    prior_closed_at TEXT NOT NULL,
    boot_time TEXT NOT NULL,
    seat_pid INTEGER NOT NULL,
    seat_evidence TEXT NOT NULL,
    -- NULL when no role-owning sidecar was live at re-association time:
    -- the grant is minted peer-pending and the next authenticated
    -- direct-child sidecar of the proven seat binds it at consumption.
    sidecar_pid INTEGER,
    sidecar_evidence TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

-- (B) One audit row per accepted manifest device re-attestation of an
-- already-pending wake: only wake_deliveries.manifest_device changes
-- (prior -> new), every other identity field is recorded as re-proven
-- equal, together with the boot time that proved the reboot boundary.
-- Never updated.
CREATE TABLE wake_reattestations (
    reattestation_id TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    event_id TEXT NOT NULL,
    candidate_sha TEXT NOT NULL,
    manifest_path TEXT NOT NULL,
    manifest_digest TEXT NOT NULL,
    prior_device INTEGER NOT NULL,
    new_device INTEGER NOT NULL,
    manifest_inode INTEGER NOT NULL,
    manifest_size INTEGER NOT NULL,
    manifest_mtime_ns INTEGER NOT NULL,
    manifest_mode INTEGER NOT NULL,
    manifest_captured_at TEXT NOT NULL,
    boot_time TEXT NOT NULL,
    thread_id TEXT,
    generation INTEGER,
    reason TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

-- (C) A durable replay hold on one exact published assignment packet
-- whose immutable instruction body is known-stale: while held (and not
-- released), the channel hub never replays it and intake never fetches
-- or acknowledges it. Released only by the first-class supersede
-- transition that atomically retires the packet and publishes a fresh
-- epoch with the corrected instruction (assignment_supersede.py).
CREATE TABLE assignment_replay_holds (
    assignment_id TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    held_at TEXT NOT NULL,
    released_at TEXT,
    release_reason TEXT,
    successor_assignment_id TEXT
);

-- (A2) The complete authority a post-reboot grant proves is frozen on
-- the grant itself: the exact cmux workspace/surface the active lead
-- binding names, and the cmux surface generation distinct from the
-- worker/package generation already in binding_generation. Consumption
-- re-proves all of them (Sol correction 2c21da25 packet 2).
ALTER TABLE channel_reconnect_grants ADD COLUMN workspace_uuid TEXT;
ALTER TABLE channel_reconnect_grants ADD COLUMN surface_uuid TEXT;
ALTER TABLE channel_reconnect_grants ADD COLUMN surface_generation INTEGER;

INSERT INTO schema_migrations(version, applied_at)
VALUES (83, CURRENT_TIMESTAMP);

COMMIT;

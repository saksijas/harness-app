BEGIN IMMEDIATE;

-- INFRA-303 (Gap 1): generalize the INFRA-297 post-reboot re-association
-- audit table to also cover the DEAD-SEAT boundary -- a managed Builder
-- seat that was RELAUNCHED after a host reboot (so no reboot boundary
-- applies to ITS OWN newest registration: that registration's
-- ``connected_at`` is already post-boot), whose newest registration is
-- now durably ``closed`` and whose recorded ``seat_pid`` is dead, while a
-- live exact-session seat process nonetheless exists right now.
-- ``ChannelReconnect._recover_live_seat`` (formerly
-- ``_recover_after_reboot``) proves this boundary identically to a
-- reboot boundary, re-deriving seat/sidecar identity entirely fresh from
-- the active cmux lead binding and the newest ``managed_launches`` row at
-- that binding's own generation -- it never trusts the closed
-- registration's own recorded pids. ``boot_time`` is therefore no longer
-- always known (a dead-seat row has none), and each row now records
-- which boundary kind actually applied and, for a dead-seat row, the
-- stale/dead pid the closed registration recorded.
--
-- Rebuilt (rather than merely ALTERed) because SQLite cannot relax an
-- existing ``NOT NULL`` column in place: ``boot_time`` moves from
-- ``NOT NULL`` to nullable, and two columns are added --
-- ``boundary_kind`` (``'reboot'`` or ``'dead_seat'``, defaulting to
-- ``'reboot'`` so every pre-existing row is correctly classified without
-- a backfill) and ``stale_seat_pid`` (``NULL`` for a reboot row; the
-- dead pid the closed registration recorded for a dead-seat row).
-- Every other column, and every row, is preserved exactly.

CREATE TABLE channel_reboot_reassociations_new (
    reassociation_id TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    cell_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    profile_alias TEXT NOT NULL,
    surface_generation INTEGER NOT NULL,
    binding_generation INTEGER NOT NULL,
    package_hash TEXT NOT NULL,
    prior_registration_id TEXT NOT NULL,
    prior_closed_at TEXT NOT NULL,
    -- NULL for a 'dead_seat' row: that boundary proves no host reboot,
    -- only that the closed registration's own recorded seat pid is dead.
    boot_time TEXT,
    seat_pid INTEGER NOT NULL,
    seat_evidence TEXT NOT NULL,
    sidecar_pid INTEGER,
    sidecar_evidence TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    -- INFRA-303: which boundary this row proves.
    boundary_kind TEXT NOT NULL DEFAULT 'reboot'
        CHECK (boundary_kind IN ('reboot', 'dead_seat')),
    -- INFRA-303: the closed registration's own recorded seat pid, proven
    -- dead, that the dead-seat boundary superseded -- NULL for 'reboot'.
    stale_seat_pid INTEGER
);

INSERT INTO channel_reboot_reassociations_new(
    reassociation_id, project_key, cell_id, session_id, profile_alias,
    surface_generation, binding_generation, package_hash,
    prior_registration_id, prior_closed_at, boot_time, seat_pid,
    seat_evidence, sidecar_pid, sidecar_evidence, grant_id, recorded_at,
    boundary_kind, stale_seat_pid
)
SELECT
    reassociation_id, project_key, cell_id, session_id, profile_alias,
    surface_generation, binding_generation, package_hash,
    prior_registration_id, prior_closed_at, boot_time, seat_pid,
    seat_evidence, sidecar_pid, sidecar_evidence, grant_id, recorded_at,
    'reboot', NULL
FROM channel_reboot_reassociations;

DROP TABLE channel_reboot_reassociations;

ALTER TABLE channel_reboot_reassociations_new
    RENAME TO channel_reboot_reassociations;

INSERT INTO schema_migrations(version, applied_at)
VALUES (85, CURRENT_TIMESTAMP);

COMMIT;

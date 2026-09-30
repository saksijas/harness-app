BEGIN IMMEDIATE;
-- INFRA-396 (managed review lane): a project's Reviewer becomes a
-- managed seat in its own ``review`` lane, so the lane dimension
-- migrations 0055 and 0056 installed must admit that value. Both wrote
-- the same closed two-value grammar -- ``CHECK (lane_role IN
-- ('development', 'harness'))`` -- on ``profile_leases``,
-- ``cmux_surface_bindings`` and ``cmux_activation_intents``, so a
-- ``review`` profile lease, lead binding or write-ahead activation
-- intent cannot be written at all today.
--
-- The CHECK is DROPPED rather than widened. ``lane_role`` is a durable
-- dimension whose values are minted by code (``cells.DEVELOPMENT_LANE``,
-- ``cells.HARNESS_LANE``, ``review_seat_lane.REVIEW_LANE``), and every
-- reader already keys on an exact lane value rather than enumerating
-- them; migration 0096 (``failed_launch_reseats.lane_role``) already
-- carries the column with NO CHECK at all, so the schema is not even
-- self-consistent about enumerating them. Dropping the constraint
-- removes a fail-closed state whose only clearing command is another
-- migration, and means the next lane needs no migration at all
-- (operator rule: prefer deleting a check to adding one).
--
-- ``NOT NULL DEFAULT 'development'``, the column order, every other
-- CHECK, and every index are preserved verbatim; SQLite cannot drop a
-- CHECK in place, so each table is rebuilt by the same
-- create/INSERT-SELECT/DROP/RENAME pattern migration 0088 established.
-- ``project_cells.lane_role`` (0054) is deliberately NOT touched: the
-- managed reviewer seat gets no ``project_cells`` row (see
-- ``reviewer_seats``' module docstring), so nothing ever writes a
-- ``review`` cell.

CREATE TABLE profile_leases_new (
    profile_alias TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    state TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    cooldown_until TEXT,
    lane_role TEXT NOT NULL DEFAULT 'development'
);

INSERT INTO profile_leases_new(
    profile_alias, project_key, state, acquired_at, cooldown_until, lane_role
)
SELECT
    profile_alias, project_key, state, acquired_at, cooldown_until, lane_role
FROM profile_leases;

DROP TABLE profile_leases;
ALTER TABLE profile_leases_new RENAME TO profile_leases;

CREATE UNIQUE INDEX one_profile_lease_per_project_lane
    ON profile_leases(project_key, lane_role);

CREATE TABLE cmux_surface_bindings_new (
    binding_id TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('orchestrator', 'lead')),
    project_key TEXT,
    cell_id TEXT,
    session_id TEXT,
    profile_alias TEXT,
    workspace_uuid TEXT NOT NULL,
    surface_uuid TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    state TEXT NOT NULL CHECK (
        state IN ('active', 'stale', 'closed', 'lost', 'residual')
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    lane_role TEXT NOT NULL DEFAULT 'development',
    CHECK (
        role != 'lead'
        OR (
            project_key IS NOT NULL
            AND cell_id IS NOT NULL
            AND session_id IS NOT NULL
            AND profile_alias IS NOT NULL
        )
    )
);

INSERT INTO cmux_surface_bindings_new(
    binding_id, role, project_key, cell_id, session_id, profile_alias,
    workspace_uuid, surface_uuid, generation, state, created_at,
    updated_at, lane_role
)
SELECT
    binding_id, role, project_key, cell_id, session_id, profile_alias,
    workspace_uuid, surface_uuid, generation, state, created_at,
    updated_at, lane_role
FROM cmux_surface_bindings;

DROP TABLE cmux_surface_bindings;
ALTER TABLE cmux_surface_bindings_new RENAME TO cmux_surface_bindings;

CREATE UNIQUE INDEX cmux_bindings_single_active_lead
    ON cmux_surface_bindings(cell_id, lane_role)
    WHERE role = 'lead' AND state = 'active';

CREATE INDEX cmux_bindings_project_lane_idx
    ON cmux_surface_bindings(project_key, lane_role)
    WHERE role = 'lead';

CREATE UNIQUE INDEX cmux_bindings_single_active_orchestrator
    ON cmux_surface_bindings(role)
    WHERE role = 'orchestrator' AND state = 'active';

CREATE INDEX cmux_bindings_state_idx
    ON cmux_surface_bindings(state, role);

CREATE TABLE cmux_activation_intents_new (
    intent_id TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    cell_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    profile_alias TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('pending', 'bound', 'aborted', 'reclaimed')
    ),
    binding_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    lane_role TEXT NOT NULL DEFAULT 'development',
    CHECK (state != 'bound' OR binding_id IS NOT NULL)
);

INSERT INTO cmux_activation_intents_new(
    intent_id, project_key, cell_id, session_id, profile_alias, state,
    binding_id, created_at, updated_at, lane_role
)
SELECT
    intent_id, project_key, cell_id, session_id, profile_alias, state,
    binding_id, created_at, updated_at, lane_role
FROM cmux_activation_intents;

DROP TABLE cmux_activation_intents;
ALTER TABLE cmux_activation_intents_new RENAME TO cmux_activation_intents;

CREATE INDEX cmux_intents_state_idx
    ON cmux_activation_intents(state, cell_id);

INSERT INTO schema_migrations(version, applied_at)
VALUES (129, CURRENT_TIMESTAMP);
COMMIT;

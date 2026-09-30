BEGIN IMMEDIATE;

-- INFRA-605 slice A: the ledger of resumable verification pipelines
-- ("rehearsals"). A rehearsal manifest (config/rehearsals/<project>.yaml)
-- lists ordered phases; each phase has a cumulative content key. A
-- milestone is a saved state after one phase, identified by that phase's
-- key plus the append-only prefix it was built with (``applied_json``:
-- set name -> [[entry name, entry sha256], ...], the ordered migrations
-- already applied). The milestone store backend (a Postgres template
-- database, a SQLite file, ...) is the truth; these rows mirror it for
-- planning, status and retention. ``tools rehearse plan`` only reads
-- them.
CREATE TABLE rehearsal_runs (
    run_id TEXT PRIMARY KEY,
    manifest_name TEXT NOT NULL,
    manifest_digest TEXT NOT NULL,
    project_key TEXT,
    issue_id TEXT,
    checkout TEXT NOT NULL,
    head_sha TEXT,
    mode TEXT NOT NULL CHECK (mode IN ('lane', 'refresh')),
    state TEXT NOT NULL
        CHECK (state IN ('running', 'succeeded', 'failed', 'abandoned')),
    -- NULL resumed_from_milestone_id: the run started from the base.
    resumed_from_milestone_id TEXT,
    resumed_from_phase_index INTEGER
        CHECK (resumed_from_phase_index IS NULL OR resumed_from_phase_index >= 0),
    verdict TEXT,
    wall_seconds REAL CHECK (wall_seconds IS NULL OR wall_seconds >= 0),
    estimated_full_seconds REAL
        CHECK (estimated_full_seconds IS NULL OR estimated_full_seconds >= 0),
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX rehearsal_runs_manifest_state
    ON rehearsal_runs(manifest_name, state);

CREATE TABLE rehearsal_milestones (
    milestone_id TEXT PRIMARY KEY,
    manifest_name TEXT NOT NULL,
    -- 'green' is the manifest's known-good full-pipeline state.
    kind TEXT NOT NULL CHECK (kind IN ('milestone', 'green')),
    phase_index INTEGER NOT NULL CHECK (phase_index >= 0),
    phase_name TEXT NOT NULL,
    chain_key TEXT NOT NULL CHECK (length(chain_key) = 64),
    applied_json TEXT NOT NULL DEFAULT '{}',
    -- sha256 of the canonical applied_json: with chain_key, the identity.
    applied_digest TEXT NOT NULL CHECK (length(applied_digest) = 64),
    base_digest TEXT NOT NULL,
    head_sha TEXT,
    run_id TEXT REFERENCES rehearsal_runs(run_id),
    backend_ref TEXT NOT NULL,
    size_bytes INTEGER CHECK (size_bytes IS NULL OR size_bytes >= 0),
    state TEXT NOT NULL CHECK (state IN ('tmp', 'ready', 'stale', 'gone')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- One live milestone per (manifest, kind, key, applied prefix).
CREATE UNIQUE INDEX rehearsal_milestones_identity
    ON rehearsal_milestones(manifest_name, kind, chain_key, applied_digest)
    WHERE state IN ('tmp', 'ready');

-- At most one ready green per manifest.
CREATE UNIQUE INDEX rehearsal_milestones_one_green
    ON rehearsal_milestones(manifest_name)
    WHERE kind = 'green' AND state = 'ready';

CREATE INDEX rehearsal_milestones_manifest_state
    ON rehearsal_milestones(manifest_name, state, phase_index);

INSERT INTO schema_migrations(version, applied_at)
VALUES (143, CURRENT_TIMESTAMP);

COMMIT;

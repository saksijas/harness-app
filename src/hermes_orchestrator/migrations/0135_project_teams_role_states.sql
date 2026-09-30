BEGIN IMMEDIATE;

-- INFRA-526 (INFRA-400 slice 5, state B, B1): widen ``project_teams``'s
-- ``state`` CHECK so a role-named half-bound state (``builder_bound`` /
-- ``reviewer_bound``) can be written, alongside the legacy
-- ``fable_bound`` / ``sol_bound`` spellings migration 0058 admitted.
-- INFRA-519 (state A, this table's naming layer,
-- ``project_team_names.py``) already made every reader accept both
-- spellings through ``canonical_team_state`` / ``LIVE_TEAM_STATES`` --
-- this migration only lets the CHECK accept a role-named INSERT/UPDATE,
-- which it refused before (proved by
-- ``test_project_team_names.py::test_the_live_check_admits_only_the_minted_spelling``
-- on state A). ``project_team_names.MINTED_BOUND_STATES`` flips to mint
-- the role name in the same candidate, once this is live: SQLite cannot
-- ``ALTER`` a CHECK in place, so this is the standard rebuild
-- (migration 0109's create/INSERT-SELECT/DROP/RENAME pattern): every
-- column, default, the ``one_live_team_per_project`` partial unique
-- index and every row are preserved verbatim, only the CHECK admits two
-- more values. Rollback is a FORWARD REVERT, not an inverse migration:
-- once this migration applies, the live schema is 135, and a state-A
-- binary (migrations max 134) is refused outright by the schema gate
-- (``activation.py``'s ``checkout_migration_max`` != live schema check,
-- ``reconcile.py``'s ``schema_version_mismatch`` finding) -- it can
-- never run against this database. The supported rollback keeps this
-- migration live and reverts only ``project_team_names.MINTED_BOUND_STATES``
-- to its state-A (legacy-spelling) mapping: the resulting binary is at
-- migration max 135, writes ``fable_bound``/``sol_bound`` again, and
-- every reader still accepts both spellings because the CHECK here
-- stays widened and no reader changed.

CREATE TABLE project_teams_0135 (
    project_key TEXT NOT NULL,
    generation INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN (
            'reserved',
            'fable_bound',
            'sol_bound',
            'builder_bound',
            'reviewer_bound',
            'ready',
            'uncertain',
            'superseded',
            'retired'
        )
    ),
    repo_path TEXT NOT NULL,
    integration_branch TEXT NOT NULL,
    fable_cell_id TEXT,
    fable_session_id TEXT,
    fable_profile_alias TEXT,
    fable_generation INTEGER NOT NULL DEFAULT 0,
    sol_thread_id TEXT,
    sol_generation INTEGER,
    sol_model TEXT,
    sol_provider TEXT,
    reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retired_at TEXT,
    PRIMARY KEY (project_key, generation)
);

INSERT INTO project_teams_0135(
    project_key, generation, state, repo_path, integration_branch,
    fable_cell_id, fable_session_id, fable_profile_alias, fable_generation,
    sol_thread_id, sol_generation, sol_model, sol_provider, reason,
    created_at, updated_at, retired_at
)
SELECT
    project_key, generation, state, repo_path, integration_branch,
    fable_cell_id, fable_session_id, fable_profile_alias, fable_generation,
    sol_thread_id, sol_generation, sol_model, sol_provider, reason,
    created_at, updated_at, retired_at
FROM project_teams;

DROP INDEX IF EXISTS one_live_team_per_project;
DROP TABLE project_teams;
ALTER TABLE project_teams_0135 RENAME TO project_teams;

CREATE UNIQUE INDEX one_live_team_per_project
    ON project_teams(project_key)
    WHERE state NOT IN ('superseded', 'retired');

INSERT INTO schema_migrations(version, applied_at)
VALUES (135, CURRENT_TIMESTAMP);

COMMIT;

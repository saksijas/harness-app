BEGIN IMMEDIATE;

-- INFRA-353: the dashboard's project registry and its operation journal.
--
-- ``project_registrations`` is the durable fact that an operator added
-- (``source = 'dashboard'``) or connected (``source = 'config'``, the
-- key is already declared in projects.yaml) a project from the console,
-- with the repository, integration branch and optional Linear project /
-- development profile it was registered with. Archiving never deletes
-- the row: ``state`` moves to 'archived' and back to 'active' on
-- restore, and ``revision`` is the compare-and-set identity every
-- archive/restore is bound to.
CREATE TABLE project_registrations (
    project_key TEXT PRIMARY KEY,
    source TEXT NOT NULL CHECK (source IN ('dashboard', 'config')),
    repo_path TEXT NOT NULL,
    integration_branch TEXT NOT NULL,
    linear_project TEXT,
    profile_alias TEXT,
    state TEXT NOT NULL CHECK (state IN ('active', 'archived')),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    registered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT
);

-- One row per browser-requested project operation, keyed by the
-- idempotency key the form was rendered with, so a replayed or reloaded
-- request finds its original operation instead of creating a second.
-- ``state``: 'accepted' (request committed, effect not yet observed --
-- only an external effect such as worker startup rests here),
-- 'observed' (the effect is durable), 'failed' (the effect ran and
-- reported failure). ``request_digest`` binds the key to the exact
-- request it was first used with.
CREATE TABLE project_operations (
    operation_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (
        kind IN (
            'register', 'start_workers', 'pause', 'resume', 'archive',
            'restore'
        )
    ),
    project_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('accepted', 'observed', 'failed')),
    result_json TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    -- The pid of the start-lane child currently driving an 'accepted'
    -- worker start; a re-drive is refused while it is alive.
    driver_pid INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX project_operations_by_project
    ON project_operations(project_key, created_at);

INSERT INTO schema_migrations(version, applied_at)
VALUES (132, CURRENT_TIMESTAMP);

COMMIT;

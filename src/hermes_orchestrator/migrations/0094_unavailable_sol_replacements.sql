BEGIN IMMEDIATE;

-- Schema-compatibility carry (INFRA-320 activation gate, operator note
-- 2026-09-13T21:10Z): the live managed database already applied a schema-94
-- migration creating this table (2026-09-13 05:15). Accepted lineage stopped
-- at 0093, so the ordinary activation boundary refused every accepted
-- artifact against the schema-95 database. This file carries the exact
-- object shape the live database holds so accepted lineage reads 93 -> 94
-- -> 95 and fresh databases match production. No accepted runtime code
-- reads or writes this table: its behavior belongs to INFRA-321, whose
-- implementation is neither carried nor accepted here.
CREATE TABLE unavailable_sol_replacements (
    attempt_id TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    event_id TEXT NOT NULL,
    candidate_sha TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    lease_id TEXT NOT NULL,
    old_thread_id TEXT NOT NULL,
    old_generation INTEGER NOT NULL,
    old_team_generation INTEGER NOT NULL,
    model TEXT NOT NULL,
    provider TEXT NOT NULL,
    package_hash TEXT NOT NULL,
    new_thread_id TEXT,
    phase TEXT NOT NULL CHECK (phase IN ('reserved', 'created', 'transferred', 'completed')),
    superseded_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_key, event_id)
);
CREATE UNIQUE INDEX unavailable_sol_replacements_open_project
    ON unavailable_sol_replacements(project_key)
    WHERE phase != 'completed';

INSERT INTO schema_migrations(version, applied_at)
VALUES (94, CURRENT_TIMESTAMP);
COMMIT;

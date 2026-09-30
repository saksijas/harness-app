BEGIN IMMEDIATE;

-- Schema-compatibility carry (INFRA-320 activation gate, operator note
-- 2026-09-13T21:10Z): the live managed database already applied a schema-95
-- migration creating these tables (2026-09-13 13:22). This file carries the
-- exact object shapes the live database holds so accepted lineage reads
-- 93 -> 94 -> 95 and fresh databases match production. No accepted runtime
-- code reads or writes these tables or the added permit columns: that
-- behavior belongs to the INFRA-302 rotation follow-up, whose implementation
-- is neither carried nor accepted here.
CREATE TABLE managed_writer_operations (
    operation_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    cell_id TEXT NOT NULL,
    binding_id TEXT NOT NULL,
    binding_generation INTEGER NOT NULL,
    owner_pid INTEGER NOT NULL,
    owner_create_time REAL NOT NULL,
    permit_id TEXT,
    tool_use_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('active', 'completed', 'failed', 'reclaimed')
    ),
    opened_at TEXT NOT NULL,
    completed_at TEXT,
    terminal_reason TEXT,
    UNIQUE(session_id, tool_use_id)
);
CREATE INDEX managed_writer_operations_active_session
    ON managed_writer_operations(session_id, state);

CREATE TABLE managed_writer_freezes (
    freeze_id TEXT PRIMARY KEY,
    permit_id TEXT NOT NULL UNIQUE,
    handoff_id TEXT NOT NULL,
    rotation_attempt TEXT NOT NULL,
    cell_id TEXT NOT NULL,
    project_key TEXT NOT NULL,
    incumbent_session_id TEXT NOT NULL,
    binding_id TEXT,
    binding_generation INTEGER,
    work_claim_id TEXT,
    assignment_id TEXT,
    worktree_lease_id TEXT,
    writer_generation INTEGER,
    state TEXT NOT NULL CHECK (state IN ('frozen', 'transferred', 'released')),
    branch TEXT,
    head_sha TEXT,
    origin_head TEXT,
    frozen_at TEXT NOT NULL,
    settled_at TEXT,
    settle_reason TEXT
);
CREATE UNIQUE INDEX managed_writer_freezes_live_cell
    ON managed_writer_freezes(cell_id) WHERE state = 'frozen';

-- The live schema-95 database also carries three nullable TEXT columns on
-- handoff_execution_permits (adapter_name, enforcement_ready_at,
-- first_action_class) that reached production through an emergency runtime's
-- own migration numbered 0084 (accepted lineage carries no 0084 at all;
-- production's ledger row 84 is that emergency file). A supported
-- predecessor may therefore already hold them at accepted 93 or 94. They are
-- NOT altered here: the code-owned compatibility step for version 95
-- (``db._carry_handoff_permit_columns``, run immediately before this file)
-- validates any existing definition, adds only the missing columns, refuses
-- an incompatible shape before any write, and is a no-op on replay -- so
-- emergency predecessors, fresh accepted lineage, and the current schema-95
-- database all converge on one shape without duplicate columns or ledger
-- manipulation (Sol correction 30cf7b7d).

INSERT INTO schema_migrations(version, applied_at)
VALUES (95, CURRENT_TIMESTAMP);
COMMIT;

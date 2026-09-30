BEGIN IMMEDIATE;

-- INFRA-253 (project work graph): a durable graph of work per project
-- covering the approved remaining roadmap, not only admitted issues.
-- Issue and packet nodes are derived live from ``admitted_issues`` and
-- ``subagent_packets`` (which already carry ``depends_on_json`` as
-- prerequisite edges) -- this migration adds nothing for those. What
-- is missing today is durable storage for work that is not yet an
-- issue or a packet (roadmap nodes) and for prerequisite edges between
-- any two node identities, issue and packet ones included, since
-- issue-level prerequisites do not exist anywhere else in the schema.
--
-- ``work_nodes`` holds ONLY roadmap nodes (``kind`` is pinned to the
-- single value 'roadmap' by the CHECK below) -- issue and packet nodes
-- are always derived live from their own tables and are never stored
-- here, so there is exactly one durable representation of each kind of
-- work and it can never drift from the row it was derived from.
-- ``claims_json`` is the file paths / worktree / resource names the
-- node would hold if dispatched, used to detect conflicts with other
-- running work the same way packet ``allowed_files`` already does.
--
-- ``work_edges`` records a directed prerequisite: ``from_node`` is the
-- prerequisite, ``to_node`` is the node that depends on it. Either side
-- may name any node id grammar (``issue:``, ``packet:``, or
-- ``roadmap:``) since a roadmap item may gate an issue or vice versa;
-- the graph builder resolves both sides against whatever nodes it
-- derives plus what is stored here, and an edge naming a node that
-- turns out not to exist is an unresolved prerequisite, not an error.
CREATE TABLE work_nodes (
    node_id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    project_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind = 'roadmap'),
    issue_id TEXT,
    title TEXT NOT NULL,
    deliverable TEXT,
    authorized INTEGER NOT NULL DEFAULT 1 CHECK (authorized IN (0, 1)),
    optional INTEGER NOT NULL DEFAULT 0 CHECK (optional IN (0, 1)),
    state TEXT NOT NULL CHECK (
        state IN ('planned', 'running', 'blocked', 'done', 'cancelled')
    ),
    owner_role TEXT,
    claims_json TEXT NOT NULL DEFAULT '[]',
    parked_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX work_nodes_project_idx ON work_nodes(project_key);

CREATE TABLE work_edges (
    from_node TEXT NOT NULL,
    to_node TEXT NOT NULL,
    project_key TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'prerequisite',
    created_at TEXT NOT NULL,
    PRIMARY KEY (from_node, to_node)
);

CREATE INDEX work_edges_project_idx ON work_edges(project_key);

INSERT INTO schema_migrations(version, applied_at)
VALUES (70, CURRENT_TIMESTAMP);

COMMIT;

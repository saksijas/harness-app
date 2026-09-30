BEGIN IMMEDIATE;
CREATE TABLE work_node_bindings (
    node_id TEXT PRIMARY KEY REFERENCES work_nodes(node_id),
    execution_node TEXT NOT NULL,
    completion_json TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK(revision > 0),
    updated_at TEXT NOT NULL,
    scope_hash TEXT NOT NULL
);
CREATE TABLE work_graph_dirty (
    node_id TEXT PRIMARY KEY REFERENCES work_node_bindings(node_id),
    causation_sequence INTEGER NOT NULL,
    queued_at TEXT NOT NULL
);
CREATE TABLE work_graph_repair (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    repaired_at TEXT NOT NULL
);
INSERT INTO schema_migrations(version, applied_at) VALUES (103, CURRENT_TIMESTAMP);
COMMIT;

BEGIN IMMEDIATE;

-- INFRA-349 (Sol correction 518079a3, packet 2, Important): the vertical
-- says parentage is a separate fact from prerequisites, but
-- ``work_edges`` (migration ``0070_project_work_graph.sql``) has always
-- been keyed by ``(from_node, to_node)`` alone -- ``kind`` was only a
-- payload column. That let ``WorkGraphStore.upsert_edge_in``'s
-- ``ON CONFLICT(from_node, to_node)`` silently overwrite a durable
-- ``kind='parent'`` row with a ``kind='prerequisite'`` one (or vice
-- versa) for the IDENTICAL endpoint pair, and let both parent
-- backfills' ``INSERT OR IGNORE`` treat an existing prerequisite row
-- as "already handled", permanently suppressing the parent fact for
-- that exact pair. This migration moves the identity itself so the two
-- kinds can never collide:
--
--   PRIMARY KEY (from_node, to_node, kind)
--
-- A 'parent' row and a 'prerequisite' row for the same
-- ``packet:<id> -> issue:<id>`` pair are now two independent keys --
-- each can be inserted, replayed (``INSERT OR IGNORE``), or upserted
-- (``ON CONFLICT(from_node, to_node, kind)``) without touching the
-- other. Every pre-109 row already satisfies this wider key trivially
-- (the old key was strictly narrower, so no pre-existing pair can
-- collide under the new one) -- the rebuild below is a straight copy,
-- zero rows dropped or merged.
--
-- SQLite cannot ``ALTER TABLE ... ADD CONSTRAINT`` or change a
-- ``PRIMARY KEY`` in place, so this is the standard rebuild: create the
-- new shape, copy every row and every other column verbatim, drop the
-- old table, rename the new one into its place. ``project_key``,
-- ``created_at``, and the ``work_edges_project_idx`` index are
-- preserved unchanged; nothing else about the table's meaning moves.
--
-- Second invariant (the acceptance criterion's "every packet has
-- exactly one graph-visible parent"): a partial UNIQUE index enforces
-- at most one ``kind='parent'`` edge per ``from_node`` GOING FORWARD.
-- It cannot retroactively fix historical data that already violates
-- this (a database that reached this shape before this index existed
-- could already hold more than one 'parent' row for the same
-- ``from_node``) -- ``project_work_graph.build_graph`` handles that
-- case at read time by failing closed (parked reason "multiple parent
-- facts", ``parent_node_id=None``) rather than picking one
-- unordered-last-row-wins, per the required correction. New writes
-- that would create a second parent fact for the same child are
-- refused outright by this index.
--
-- ``WorkGraphStore.upsert_edge_in``'s existing cross-project ownership
-- refusal (Sol correction 93638ab7, INFRA-265) is a Python-side check
-- against ANY existing row for an endpoint pair regardless of kind --
-- it is unaffected by this identity move and needs no migration
-- change; see that method's own docstring.

CREATE TABLE work_edges_0109 (
    from_node TEXT NOT NULL,
    to_node TEXT NOT NULL,
    project_key TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'prerequisite',
    created_at TEXT NOT NULL,
    PRIMARY KEY (from_node, to_node, kind)
);

INSERT INTO work_edges_0109 (from_node, to_node, project_key, kind, created_at)
SELECT from_node, to_node, project_key, kind, created_at FROM work_edges;

DROP INDEX IF EXISTS work_edges_project_idx;
DROP TABLE work_edges;
ALTER TABLE work_edges_0109 RENAME TO work_edges;

CREATE INDEX work_edges_project_idx ON work_edges(project_key);

-- At most one graph-visible parent per child node, enforced durably
-- from this point forward.
CREATE UNIQUE INDEX work_edges_single_parent_idx
    ON work_edges(from_node)
    WHERE kind = 'parent';

INSERT INTO schema_migrations(version, applied_at)
VALUES (109, CURRENT_TIMESTAMP);

COMMIT;

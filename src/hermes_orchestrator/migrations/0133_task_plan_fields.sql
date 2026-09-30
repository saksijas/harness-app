BEGIN IMMEDIATE;
-- INFRA-352: planning fields and an optimistic-concurrency revision on the
-- one existing task record a browser edit may change (``work_nodes``, the
-- INFRA-349 roadmap task; issue and packet nodes stay derived live from
-- their own tables and are never edited through here).
--
-- ``plan_revision``
--   The compare-and-set token every planning write must present
--   (``expected_revision``) and bumps by exactly one: title, scope
--   (``deliverable``), acceptance, planning priority, milestone, parent,
--   prerequisite and Linear-link edits. Progress-state writes
--   (``set_state``, completion, claim relocation) never bump it, so a
--   scheduler transition cannot turn an operator's in-flight draft into a
--   conflict. Named ``plan_revision``, not ``revision``, because
--   ``graph_lifecycle`` selects ``n.*`` beside ``work_node_bindings.revision``
--   and a second ``revision`` column would shadow the binding's.
-- ``acceptance``
--   Free-text acceptance criteria. Part of the binding ``scope_hash`` only
--   when set, so every existing binding keeps its current hash.
-- ``plan_priority``
--   The planning rank a human gives a task (lower is more urgent, the
--   ``admitted_issues.priority`` convention). Display/planning only: it is
--   not the dispatch rank, which stays ``admitted_issues.priority``.
-- ``milestone``
--   The planning milestone name the task belongs to (Project -> Milestone
--   -> Task). A label, not a second task record.
ALTER TABLE work_nodes ADD COLUMN plan_revision INTEGER NOT NULL DEFAULT 1
    CHECK (plan_revision > 0);
ALTER TABLE work_nodes ADD COLUMN acceptance TEXT;
ALTER TABLE work_nodes ADD COLUMN plan_priority INTEGER;
ALTER TABLE work_nodes ADD COLUMN milestone TEXT;

INSERT INTO schema_migrations(version, applied_at)
VALUES (133, CURRENT_TIMESTAMP);

COMMIT;

BEGIN IMMEDIATE;
-- INFRA-381 correction af0d84c0, packet 1: forward migration onto the
-- corrected publication schema packets 3 (custody binding) and 5
-- (base_ref identity) already assumed was live.
--
-- Genuine gap this closes (lead diagnosis): 0120 originally declared the
-- custody columns and the widened five-column ``UNIQUE`` key inside its
-- own ``CREATE TABLE IF NOT EXISTS`` -- a database that had already
-- recorded schema 120 under the ORIGINAL reviewed four-column shape
-- (SHA 53573118) never saw that edit: ``IF NOT EXISTS`` skips a table
-- that already exists. Reopening that exact old shape left
-- ``custody_kind`` and the other custody columns absent (``no such
-- column: custody_kind`` on every ``PullPublicationJournal`` read that
-- names them) and kept the narrower four-column key, which let a
-- same-head/different-base resubmission collide with the wrong row and
-- read back as an anonymous, never-progressing 'pending' candidate.
-- This correction restores 0120 to the exact reviewed text (byte-for-
-- byte) and adds this migration as the one forward path onto the
-- corrected shape, so both a historical database (already at 120 under
-- the old text) and a brand-new one (now applying the restored 0120 for
-- the first time) converge through the SAME reviewed shape and then
-- take this SAME upgrade -- there is no longer a second way to reach
-- the corrected columns.
--
-- Fail-closed: version 121's compatibility step
-- (``db.py`` ``_reconcile_candidate_pull_requests_before_0121``) runs
-- BEFORE this script, inside the SAME ``BEGIN IMMEDIATE`` transaction,
-- and proves the live ``candidate_pull_requests`` table and its one
-- index are byte-identical (every column's name/type/nullability/
-- default/primary-key position, the CHECK constraint, the UNIQUE key)
-- to what accepted 0120 installs. Any deviation -- a hand-altered
-- table, a partially-applied prior attempt at this same upgrade, a
-- table or index outright missing -- raises the typed, zero-write
-- :class:`hermes_orchestrator.db.MigrationIncompatible` there with a
-- stable diagnostic naming exactly what differs, before this script's
-- first statement ever runs; ``Database._apply_migrations`` then rolls
-- back the whole attempt (this step made no writes to roll back) and
-- never records 121. Only once that step returns having proven the
-- exact reviewed shape does this script run at all -- so the rebuild
-- below can never encounter a missing source column, and the widened
-- five-column ``UNIQUE (project_key, repository, head_ref, head_sha,
-- base_ref)`` cannot reject any pre-existing row: a strictly WIDER key
-- (adding ``base_ref``, already ``NOT NULL`` on every 0120 row) is only
-- ever MORE permissive than the four-column key every existing row
-- already satisfied, so no legitimate row from the proven shape can
-- collide under it.
--
-- SQLite cannot ``ALTER TABLE ... ADD CONSTRAINT`` or widen a ``UNIQUE``
-- key in place, so this is the standard rebuild (the same shape 0109's
-- ``work_edges_0109`` rename used to move ``work_edges``'s own identity):
-- create the corrected shape under a versioned scratch name, copy every
-- existing row verbatim -- every new custody column defaults to NULL,
-- exactly the "no binding" value ``PullPublicationJournal`` itself
-- writes for a row that has never stacked behind a custody target --
-- drop the old table, rename the new one into its place, and recreate
-- 0120's own index. ``publication_id``, every existing column's value,
-- and every row's identity are preserved exactly; nothing is dropped,
-- merged, or reordered.
CREATE TABLE candidate_pull_requests_0121 (
    publication_id TEXT NOT NULL,
    project_key TEXT NOT NULL,
    repository TEXT NOT NULL,
    head_ref TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    base_ref TEXT NOT NULL,
    first_event_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN (
            'pending', 'attempted', 'published',
            'awaiting_integration_binding', 'refused'
        )
    ),
    pr_number INTEGER,
    reason TEXT,
    -- INFRA-381 P3 correction, carried forward by this migration: the
    -- exact live custody binding this row stacked behind when
    -- ``record_awaiting_integration_binding`` wrote it. NULL for every
    -- pre-121 row -- none of them was ever bound to a custody target,
    -- since the columns did not exist for ``github.py`` to write.
    custody_kind TEXT,
    custody_table TEXT,
    custody_pr_number INTEGER,
    custody_designation_revision INTEGER,
    custody_tracked_head TEXT,
    custody_repository TEXT,
    custody_branch TEXT,
    custody_id TEXT,
    claim_token TEXT,
    claim_expires_at TEXT,
    request_json TEXT NOT NULL,
    response_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (publication_id),
    -- INFRA-381 P5 correction: ``base_ref`` joins the unique key -- the
    -- same exact head proposed at two different bases is two distinct,
    -- unambiguous candidates, never one anonymous row that can only ever
    -- report the FIRST base's own outcome.
    UNIQUE (project_key, repository, head_ref, head_sha, base_ref)
);

INSERT INTO candidate_pull_requests_0121 (
    publication_id, project_key, repository, head_ref, head_sha, base_ref,
    first_event_id, state, pr_number, reason, custody_kind, custody_table,
    custody_pr_number, custody_designation_revision, custody_tracked_head,
    custody_repository, custody_branch, custody_id, claim_token,
    claim_expires_at, request_json, response_json, created_at, updated_at
)
SELECT
    publication_id, project_key, repository, head_ref, head_sha, base_ref,
    first_event_id, state, pr_number, reason, NULL, NULL, NULL, NULL, NULL,
    NULL, NULL, NULL, claim_token, claim_expires_at, request_json,
    response_json, created_at, updated_at
FROM candidate_pull_requests;

DROP INDEX IF EXISTS candidate_pull_requests_project_state_idx;
DROP TABLE candidate_pull_requests;
ALTER TABLE candidate_pull_requests_0121 RENAME TO candidate_pull_requests;

-- Every reader that resolves "is there a live or resolved publication
-- for this project" (a delivery re-tick deciding whether to re-attempt,
-- a reporting query) filters on this prefix.
CREATE INDEX IF NOT EXISTS candidate_pull_requests_project_state_idx
    ON candidate_pull_requests(project_key, state);

INSERT INTO schema_migrations(version, applied_at) VALUES (121, CURRENT_TIMESTAMP);
COMMIT;

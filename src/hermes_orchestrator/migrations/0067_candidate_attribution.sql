BEGIN IMMEDIATE;

-- INFRA-215 (role-packages plan Task 2, narrowed to candidate
-- attribution). Design doc: docs/superpowers/specs/
-- 2026-09-06-role-runtime-experimentation-design.md, sections
-- "Experiment model" and "Freshness and authority". A later outcome
-- comparison needs to group merged/reviewed candidates by what
-- produced them -- the software revision, the experiment/variant, the
-- policy that was live, and (when role packages are wired for that
-- run) the exact implementer/merger package snapshot -- without
-- recomputing any of it from scattered logs.
--
-- Identity: the natural key of "the candidate that was reviewed" is
-- (candidate_sha, project_key, issue_id), NOT `reviews.review_id`.
-- `reviews.review_id` is derived from (project_key, event_id) (see
-- migration 0008), so a resubmission/reconciliation of the exact same
-- candidate SHA for the same issue can legitimately produce a
-- different review_id over time; attribution is about the candidate
-- itself, so it is keyed on the same (project_key, issue_id,
-- reviewed_sha) triple `reviews` rows are already looked up by
-- elsewhere in this codebase, just with reviewed_sha renamed to
-- candidate_sha here to name what it is in this table's context. No
-- separate review_id column is carried: this triple already resolves
-- back to the exact `reviews` row via
-- `SELECT review_id FROM reviews WHERE project_key = ? AND issue_id = ?
-- AND reviewed_sha = ?` when one is needed.
--
-- Every non-identity column is nullable: a candidate recorded with no
-- experiment context still gets a row carrying just the candidate SHA
-- and (when known) the software revision -- the two facts the design
-- doc leans on most -- and a legacy `reviews` row recorded before this
-- table existed simply has no attribution row at all. History is
-- never invented for it.
CREATE TABLE candidate_attributions (
    candidate_sha TEXT NOT NULL,
    project_key TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    software_revision TEXT,
    policy_hash TEXT,
    experiment_id TEXT,
    variant_id TEXT,
    implementer_package_hash TEXT REFERENCES role_package_snapshots(content_hash),
    merger_package_hash TEXT REFERENCES role_package_snapshots(content_hash),
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (candidate_sha, project_key, issue_id)
);

CREATE INDEX candidate_attributions_project_idx
    ON candidate_attributions(project_key, recorded_at);

INSERT INTO schema_migrations(version, applied_at)
VALUES (67, CURRENT_TIMESTAMP);

COMMIT;

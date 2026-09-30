BEGIN IMMEDIATE;
-- INFRA-445 slice A: the REVIEWER-OWNED integration branch's durable
-- authority, and the member state its clearing command (slice D's
-- ``aggregate-pr exclude``) needs.
--
-- Diagnosis section 5 / 8.2: merge authority for an aggregate pull
-- request is today an ``approved`` review whose ``reviewed_sha`` is the
-- pull request's head AND whose ``branch`` equals the pull request's
-- head branch (``merge.AggregatePrCoordinator._founding_authority_
-- refusal`` clause (e)). A member's ``reviews.branch`` is its OWN
-- branch, so no member can ever be promoted, and an
-- ``integration/<project>-<designation_revision>`` branch is nobody's
-- candidate branch -- ``founding_review_id`` is unfillable for it, for
-- ever. A designation whose authority is the MEMBER LEDGER rather than
-- a founding review therefore needs to say so durably, before any of
-- the commands that read it exist.
--
-- ``authority_kind``
--   'founder'     -- every row that exists today, and every row a plain
--                    ``aggregate-pr designate`` writes tomorrow: the
--                    founding review authorizes the combined head.
--                    ``NOT NULL DEFAULT 'founder'`` means the existing
--                    ``pr2-reboot``/3605 row, and every code path that
--                    reads it, behave byte-identically.
--   'integration' -- the Reviewer OWNS the head branch; there is no
--                    founding review and ``founding_review_id`` stays
--                    NULL for ever (``reviews.record_verdict_in``'s
--                    atomic fill is narrowed to 'founder' in the same
--                    slice).
--
-- ``integration_seed_sha`` is the ONE empty commit ``aggregate-pr open``
-- pushed onto the owned branch, so the branch's origin is durable and a
-- later rebuild (slice D's exclude) knows exactly what to rebuild from.
-- NULL for every 'founder' row.
ALTER TABLE aggregate_pull_requests
    ADD COLUMN authority_kind TEXT NOT NULL DEFAULT 'founder'
    CHECK (authority_kind IN ('founder', 'integration'));

ALTER TABLE aggregate_pull_requests ADD COLUMN integration_seed_sha TEXT;

-- ``aggregate_stack_members.state`` gains 'excluded': the terminal a
-- member reaches when the Reviewer drops it from the combined head and
-- returns it to its Builder as an ordinary correction (diagnosis
-- section 9.1 item 7 -- slice D's ``aggregate-pr exclude``). SQLite
-- cannot widen a CHECK in place, so the table is rebuilt by the same
-- create/INSERT-SELECT/DROP/RENAME pattern migration 0088 established
-- and 0129 last used. Column order, types, NOT NULLs, the composite
-- PRIMARY KEY and both indexes are preserved verbatim.
--
-- The rebuild also DROPS ``needs_renewed_review``. INFRA-445 slice D
-- (``docs/infra-445-candidate-notes.md``) already deleted its last
-- reader -- the ``StackMember`` field, the row mapper, the INSERT
-- column list and the ``aggregate-pr stack`` JSON echo -- and
-- deliberately left the physical column for THIS rebuild rather than
-- spending a migration of its own on it. It was never anything but the
-- literal 0: ``_record_member_in`` re-proves a renewed review through
-- ``_bound_member_review`` BEFORE the member row is inserted, so no
-- state exists in which "needs a renewed review" could truthfully be 1.
-- ``git grep needs_renewed_review -- src`` is empty of reads as of this
-- migration.
CREATE TABLE aggregate_stack_members_new (
    project_key TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    candidate_sha TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    review_id TEXT NOT NULL,
    stacked_head_sha TEXT NOT NULL,
    position INTEGER NOT NULL,
    incorporation_kind TEXT NOT NULL CHECK (
        incorporation_kind IN ('ancestor', 'rewritten')
    ),
    state TEXT NOT NULL CHECK (
        state IN ('stacked', 'superseded', 'integrated', 'excluded')
    ),
    superseded_by_candidate_sha TEXT,
    stacked_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_key, pr_number, candidate_sha)
);

INSERT INTO aggregate_stack_members_new(
    project_key, pr_number, candidate_sha, issue_id, review_id,
    stacked_head_sha, position, incorporation_kind, state,
    superseded_by_candidate_sha, stacked_at, updated_at
)
SELECT
    project_key, pr_number, candidate_sha, issue_id, review_id,
    stacked_head_sha, position, incorporation_kind, state,
    superseded_by_candidate_sha, stacked_at, updated_at
FROM aggregate_stack_members;

DROP TABLE aggregate_stack_members;
ALTER TABLE aggregate_stack_members_new RENAME TO aggregate_stack_members;

CREATE INDEX aggregate_stack_members_pr_idx
    ON aggregate_stack_members(project_key, pr_number, position);

CREATE INDEX aggregate_stack_members_review_idx
    ON aggregate_stack_members(review_id);

INSERT INTO schema_migrations(version, applied_at)
VALUES (131, CURRENT_TIMESTAMP);
COMMIT;

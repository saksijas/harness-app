BEGIN IMMEDIATE;
-- INFRA-288 packet 1: aggregate PR identity + stack membership for the
-- operator-chosen "one open integration PR with Merger-owned stacking"
-- admission path.
--
-- ``aggregate_pull_requests`` durably records, per project, the single
-- open pull request the Merger is stacking reviewed candidates onto.
-- ``head_sha``/``revision`` are the compare-and-swap anchors: every
-- mutating operation (``aggregate-pr stack``) is required to pass the
-- current ``revision`` so concurrent updates cannot interleave, and a
-- stale-head CI/merge result can never authorize a stale combined head.
CREATE TABLE aggregate_pull_requests (
    project_key TEXT PRIMARY KEY,
    repository TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    branch TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    -- Sol correction 23a25779 packet 2: the DESIGNATION revision, distinct
    -- from the head-publication ``revision`` above. It advances only when
    -- the designation itself changes -- a release, or a re-designation
    -- onto a different pull request -- never when a member is stacked.
    -- A candidate's admission binding (``reviews.aggregate_revision``) is
    -- taken from THIS counter, so two candidates admitted under the same
    -- designation can both stack, while a candidate admitted under a
    -- designation that has since been released or replaced can never
    -- bind to the replacement.
    designation_revision INTEGER NOT NULL DEFAULT 1,
    designated_at TEXT NOT NULL,
    designated_by TEXT NOT NULL,
    -- Sol correction b0507ba1 packet 1: the durable FOUNDING LIFECYCLE.
    -- 'accepting'  -- designated; members may be admitted, reviewed and
    --                 stacked, and the FOUNDING review's own approval is
    --                 recorded normally but is FENCED from merge
    --                 settlement (``reviews.AGGREGATE_ACCEPTING``).
    -- 'finalizing' -- ``aggregate-pr finalize`` compared-and-set the
    --                 authorized combined head into ``finalized_head_sha``
    --                 after proving no nonterminal bound obligation is
    --                 outstanding. This is the ONLY state in which
    --                 ``_drive_merge`` may merge the founding review.
    -- 'settling'   -- the founding merge landed; members are integrating.
    -- 'closed'     -- every member is terminal.
    state TEXT NOT NULL CHECK (
        state IN ('accepting', 'finalizing', 'settling', 'closed')
    ),
    updated_at TEXT NOT NULL,
    -- Sol correction 23a25779 packet 1: the ONE review that owns this
    -- pull request's own branch and head -- the founding candidate.
    -- Bound at ``designate`` from the open review whose own pr_number is
    -- this pull request and whose ``stack_state`` IS NULL. Only a merge
    -- driven by THIS review id may substitute the tracked combined head
    -- for its own reviewed sha; every other review keeps exact own-head
    -- binding, so a stack member can never authorize the aggregate merge.
    founding_review_id TEXT,
    -- Sol correction b0507ba1 packet 1: the founding CANDIDATE SHA.
    -- ``designate`` may now run as soon as the founding candidate's pull
    -- request exists and its wake is admitted -- before any review row
    -- has been recorded for it -- because the corrected protocol
    -- (designate -> members submit-review -> prepare/push/stack ->
    -- finalize -> founder merge) requires the designation to exist
    -- BEFORE the founding approval, not after it. When no review row
    -- exists yet the pull request's live head is bound here, and
    -- ``ReviewService.record_verdict_in`` fills ``founding_review_id``
    -- ATOMICALLY, in the same transaction that inserts that candidate's
    -- review row. Exactly one of the two is ever the founding identity.
    founding_candidate_sha TEXT,
    -- Sol correction b0507ba1 packet 1: the combined head
    -- ``aggregate-pr finalize`` authorized. ``_drive_merge`` merges the
    -- founding review only while ``state = 'finalizing'`` AND the live
    -- pull-request head, this column, and the tracked ``head_sha`` are
    -- all the same commit; any difference is stale/head drift and
    -- merges nothing.
    finalized_head_sha TEXT,
    -- Sol correction 23a25779 packet 3: the durable publication intent.
    -- ``aggregate-pr prepare`` CAS's revision + prior head and records
    -- 'pending' BEFORE the Merger's external ``git push`` of the
    -- combined head; ``aggregate-pr stack`` consumes it after probing
    -- the live remote head; ``aggregate-pr reconcile`` resolves every
    -- crash window between the two from live remote + local state.
    intent_state TEXT NOT NULL DEFAULT 'none' CHECK (
        intent_state IN ('none', 'pending', 'pushed')
    ),
    intent_prior_head_sha TEXT,
    intent_head_sha TEXT,
    intent_candidate_sha TEXT,
    intent_review_id TEXT,
    intent_renewed_review_id TEXT,
    intent_created_at TEXT,
    -- Sol correction 23a25779 packet 4: the founding merge's exact
    -- landing proof. ``landed_combined_head_sha`` is the combined head
    -- that was proven to have landed as ``landed_merge_sha`` (ancestor
    -- for a merge/rebase, byte-identical tree for a squash). Members are
    -- proven against the COMBINED HEAD, never against the squash commit.
    landed_merge_sha TEXT,
    landed_combined_head_sha TEXT,
    landed_relation TEXT
);

-- ``aggregate_stack_members`` is the per-candidate membership ledger: one
-- row per (project, aggregate PR, candidate) binding the reviewed
-- candidate's own provenance (issue/review) to the exact combined head it
-- was proven contained in. ``incorporation_kind`` distinguishes a plain
-- ancestor incorporation from a conflict-resolved rewrite, and
-- ``needs_renewed_review`` flags the latter for the existing
-- corrections-required rework path rather than inventing a new review
-- state. ``position`` orders the stack for reporting.
CREATE TABLE aggregate_stack_members (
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
    needs_renewed_review INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL CHECK (state IN ('stacked', 'superseded', 'integrated')),
    -- Sol correction 23a25779 packet 3: the renewed review's candidate
    -- that superseded this member, written exactly once in the same
    -- transaction that stacks the renewal.
    superseded_by_candidate_sha TEXT,
    stacked_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_key, pr_number, candidate_sha)
);

CREATE INDEX aggregate_stack_members_pr_idx
    ON aggregate_stack_members(project_key, pr_number, position);

CREATE INDEX aggregate_stack_members_review_idx
    ON aggregate_stack_members(review_id);

-- The typed intake outcome (INFRA-288 design item 2) recorded on the
-- review row itself: NULL for an ordinary (non-stacked) review,
-- 'pending' the moment a fresh review is recorded for a candidate
-- admitted as a stack member, 'stacked' once the Merger has recorded it
-- onto the combined head, and 'integrated' once the aggregate PR merges
-- and this member's own completion gate is proven.
ALTER TABLE reviews ADD COLUMN stack_state TEXT;
ALTER TABLE reviews ADD COLUMN aggregate_pr_number INTEGER;
-- Sol correction 23a25779 packet 2: the aggregate DESIGNATION revision
-- this candidate was admitted under. ``AggregatePrCoordinator.prepare``
-- and ``stack`` compare-and-set on it, so a designation that was
-- released or re-designated between admission and incorporation
-- invalidates the binding instead of silently re-binding the candidate
-- to whichever aggregate row happens to be open.
ALTER TABLE reviews ADD COLUMN aggregate_revision INTEGER;

-- Sol correction b0507ba1 packet 2: the admission binding is persisted on
-- the ADMITTED WAKE identity itself, in the SAME transaction as
-- ``CodexMerger.admit_wake``'s compare-and-swap. Before this correction
-- the binding lived only in memory on ``AdmittedCandidate`` until the
-- review row was inserted, so a crash between wake admission and review
-- insertion left ``_settle_wake`` free to re-prove the candidate into
-- whichever designation happened to be open at resume time -- silently
-- rebinding it across a release or a re-designation.
--
-- ``_settle_wake`` and ``record_verdict`` now consume ONLY these three
-- columns. An absent binding for a branch-mismatched candidate refuses
-- (zero writes) instead of re-proving, and a binding that does not match
-- the CURRENT designation refuses rather than rebinding.
ALTER TABLE wake_deliveries ADD COLUMN stack_aggregate_pr_number INTEGER;
ALTER TABLE wake_deliveries ADD COLUMN stack_aggregate_revision INTEGER;
ALTER TABLE wake_deliveries ADD COLUMN stack_aggregate_head_sha TEXT;

INSERT INTO schema_migrations(version, applied_at) VALUES (110, CURRENT_TIMESTAMP);
COMMIT;

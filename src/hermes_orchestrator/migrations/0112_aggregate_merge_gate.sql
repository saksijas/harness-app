BEGIN IMMEDIATE;
-- INFRA-361 (Sol correction 0d222b2c packet 1): the durable exact-head
-- PRE-merge gate for the FOUNDING aggregate merge.
--
-- Before this migration the founding aggregate merge was authorized
-- optimistically: ``ReviewService._drive_merge`` called
-- ``IntegrationMerge.merge_approved`` and only afterwards recorded the
-- merge as an UNRESOLVED CI item, so a combined head whose exact-head CI
-- (or preview/deployment) obligation was pending, failing or entirely
-- absent still crossed the GitHub merge boundary, promoted its members
-- and closed the aggregate on nothing stronger than
-- ``combined_tree_equivalent`` -- which proves IDENTITY, never CI.
--
-- These two tables are the durable authority that replaces it.

-- ``aggregate_merge_evidence`` is the observation ledger: one row per
-- (project, aggregate pull request, obligation, EXACT head, designation
-- revision). The head and the designation revision are part of the KEY,
-- never mutable columns, so evidence gathered for one combined head or
-- under one designation can never be read as evidence for another --
-- the 'wrong head' and 'stale revision' refusals are structural rather
-- than a comparison someone can forget.
--
-- ``evidence_revision`` is the compare-and-set anchor: it advances only
-- when the observed (state, detail) actually changes, and the merge
-- intent below binds the exact revision it was proven against, so a
-- competing worker that records a CI flip between the gate observation
-- and the GitHub call makes the intent's consume CAS lose cleanly
-- instead of the merge proceeding on check-then-act.
CREATE TABLE aggregate_merge_evidence (
    project_key TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    obligation TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    designation_revision INTEGER NOT NULL,
    repository TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('success', 'failure', 'pending')),
    detail TEXT NOT NULL DEFAULT '',
    evidence_revision INTEGER NOT NULL DEFAULT 1,
    observed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_key, pr_number, obligation, head_sha, designation_revision)
);

-- ``aggregate_merge_intents`` is the durable merge INTENT: the one row
-- that says "this exact combined head, under this exact designation
-- revision, with this exact candidate set and this exact successful
-- evidence, is authorized to cross the GitHub merge boundary".
--
-- ``intent_id`` is a DIGEST of that whole binding, so a replay of the
-- identical authorization reuses the identical row (no duplicate merge)
-- while any change at all -- a stacked member, a republished head, a
-- re-designation, a re-observed CI result -- produces a different id
-- that the in-flight intent can never be mistaken for.
--
-- Lifecycle: 'observed' (bound, nothing external attempted yet) ->
-- 'merging' (consumed by the compare-and-set immediately before the
-- GitHub call) -> 'landed' (the receipt, bound to the merge sha).
-- 'superseded' is written when a newer proven binding replaces a live
-- intent that never crossed the boundary.
CREATE TABLE aggregate_merge_intents (
    project_key TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    intent_id TEXT NOT NULL,
    repository TEXT NOT NULL,
    founding_review_id TEXT,
    founding_candidate_sha TEXT,
    combined_head_sha TEXT NOT NULL,
    designation_revision INTEGER NOT NULL,
    aggregate_revision INTEGER NOT NULL,
    candidate_digest TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    binding_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('observed', 'merging', 'landed', 'superseded')
    ),
    merge_sha TEXT,
    receipt_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_key, pr_number, intent_id)
);

-- At most ONE live intent per aggregate pull request: a second
-- authorization can only exist after the first is superseded or landed.
CREATE UNIQUE INDEX aggregate_merge_intents_live_idx
    ON aggregate_merge_intents(project_key, pr_number)
    WHERE state IN ('observed', 'merging');

CREATE INDEX aggregate_merge_intents_merge_idx
    ON aggregate_merge_intents(project_key, merge_sha);

INSERT INTO schema_migrations(version, applied_at) VALUES (112, CURRENT_TIMESTAMP);
COMMIT;

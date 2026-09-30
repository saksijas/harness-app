BEGIN IMMEDIATE;
-- INFRA-387: durable association of an APPROVED, INCLUDED review with the
-- ALREADY COMPLETED merge effect another review owns.
--
-- The live PR2 shape: candidate c9ba (1ALL-3003) was independently
-- approved and is an ancestor of the reviewed head e6 (1ALL-2987); PR
-- 3651 squash-merged e6 as 2702, and the founder's effect
-- ``merge:review:...2987...`` owns the canonical merge candidate
-- (``github_merge_candidate_owner``: repository, pr_number, head_sha).
-- ``merge-reconcile`` for 3003 with the explicit identity chain proves
-- the landing, but every per-review effect lookup (``merge:<review_id>``)
-- then finds nothing, and ``MergeEffectJournal.record_external`` refuses
-- to insert a SECOND effect for the same candidate -- correctly, because
-- a second ``github_merge_effects`` row would be a duplicate mutation
-- receipt for one real merge.
--
-- This table is the narrowest durable link: ONE row per included review,
-- naming the founder's ``effect_id`` (never a second effect row, never
-- an update to the founder's row), together with the full identity the
-- inclusion was proven against -- the submitted (included) sha, the
-- effect's exact head/branch/base/method, the actual merge sha, and the
-- proven relation. Every read that resolves "the merge effect for review
-- X" (``MergeEffectJournal.resolve``) consults ``github_merge_effects``
-- first and this table second, so replay, recovery and effect-state
-- reads all converge on the founder's effect without a process-local
-- adapter. ``FOREIGN KEY`` keeps a link from ever outliving its effect.
--
-- ``IF NOT EXISTS`` for the same reason 0116 uses it: two ``Database.open``
-- callers racing this migration both re-run the whole script, and the
-- loser must fail on the ledger insert, not on the DDL.
CREATE TABLE IF NOT EXISTS github_merge_effect_inclusions (
    -- The included review's OWN per-review lookup key
    -- (``merge:<review_id>``), exactly what every existing reader asks
    -- the journal for. Explicit NOT NULL: SQLite does not imply it from
    -- a non-INTEGER PRIMARY KEY, and a NULL here could never be resolved
    -- by the equality lookup every reader/writer uses.
    included_effect_id TEXT NOT NULL PRIMARY KEY,
    review_id TEXT NOT NULL UNIQUE,
    -- The founder's owning effect; ownership stays with it.
    effect_id TEXT NOT NULL
        REFERENCES github_merge_effects(effect_id),
    founder_review_id TEXT NOT NULL,
    project_key TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    repository TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    -- The included review's immutable reviewed candidate.
    submitted_sha TEXT NOT NULL,
    -- The effect request's exact binding, copied at proof time so a
    -- later reader can re-prove the link against the founder row
    -- without re-deriving it.
    effect_head_sha TEXT NOT NULL,
    head_ref TEXT NOT NULL,
    base_ref TEXT NOT NULL,
    merge_method TEXT NOT NULL,
    merge_sha TEXT NOT NULL,
    -- How ``submitted_sha`` was proven contained in ``effect_head_sha``:
    -- only ``ancestor`` (git is_ancestor) is accepted today.
    relation TEXT NOT NULL CHECK (relation IN ('ancestor')),
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS github_merge_effect_inclusions_effect_idx
    ON github_merge_effect_inclusions(effect_id);

INSERT INTO schema_migrations(version, applied_at) VALUES (122, CURRENT_TIMESTAMP);
COMMIT;

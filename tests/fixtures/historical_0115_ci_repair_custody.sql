BEGIN IMMEDIATE;
-- INFRA-364: durable, Merger-owned custody binding ONE open corrective
-- pull request to ONE exact UNRESOLVED CI lineage terminal of a
-- ``settling`` aggregate pull request.
--
-- ``designate``/``release`` (0110) keep refusing exactly as before --
-- this table is deliberately NOT a second ``aggregate_pull_requests``
-- row, is never read by ``AggregatePrCoordinator``, and does not
-- authorize a founding merge or member release on its own. It exists
-- because the settling aggregate's lineage (``ci_window.
-- resolve_lineage``) can follow a ``successful_successor`` binding to a
-- terminal that is still ``unresolved`` -- a real CI failure the CI
-- adapter has not yet classified -- and the existing ``ci-repair-merged``
-- operation only proves an ALREADY-``failed`` row. The corrective PR
-- that will fix it is opened separately and independently reviewed
-- candidates stack onto it; this row is the durable identity that
-- binding is proven against, from the first admitted candidate through
-- the corrective merge.
--
-- Columns deliberately mirror ``aggregate_pull_requests`` (0110)
-- field-for-field wherever the two rows share a concept --
-- publication (``head_sha``/``revision``), founding
-- (``founding_review_id``/``founding_candidate_sha``), intent
-- (``intent_*``) and landing (``landed_*``) -- so a later slice can wire
-- the existing prepare/push/stack/finalize/merge primitives to operate
-- on THIS table as a custody target instead of reinventing them.
--
-- Identity is ``(project_key, pr_number, custody_id)`` -- ``custody_id``
-- (lower hex of 16 random bytes, minted by the service on every fresh
-- ``begin``) is what makes each BINDING ATTEMPT unique, so a consumed or
-- abandoned row is never deleted, overwritten, or moved to a separate
-- history table: it simply falls outside the partial unique index below
-- and stays as durable history, and ``begin`` may mint a FRESH row for
-- the same ``(project_key, pr_number)`` once the prior one has gone
-- terminal -- the legitimate abandon-then-rebind (or consume-then-
-- rebind, for a different pull request while the prior custody stays
-- consumed) recovery path. At most ONE LIVE
-- (``accepting``/``finalizing``) row may exist per project at a time;
-- a second ``begin`` for a different pull request, or a different head
-- or lineage terminal, while a live row still exists, refuses with
-- ``custody_conflict`` rather than silently displacing it. Every reader
-- that resolves "the custody for (project, pr_number)" -- ``record``,
-- ``consume_landed_in``, ``abandon`` -- selects the LIVE row
-- (``state IN ('accepting', 'finalizing')``) explicitly; ``history``
-- alone returns every row, terminal included, for reporting only.
-- ``IF NOT EXISTS``/``IF NOT EXISTS`` (table and index below): two
-- ``Database.open`` callers racing this exact migration both see 115 as
-- unapplied (``_apply_migrations`` snapshots ``schema_migrations`` before
-- either takes its write boundary -- db.py ~444-500); SQLite serializes
-- their two ``BEGIN IMMEDIATE`` scripts, so the loser re-runs this WHOLE
-- script after the winner already committed it. A plain ``CREATE TABLE``
-- would fail the loser with ``OperationalError: table ... already
-- exists`` -- not the ``sqlite3.IntegrityError`` on
-- ``schema_migrations.version`` the convergence handler recognizes -- and
-- that error would propagate unhandled. ``IF NOT EXISTS`` makes the
-- loser's re-run of the DDL a no-op, so its own final
-- ``INSERT INTO schema_migrations`` is what fails, with exactly the
-- error the handler already converges on. The same tolerance migration
-- 0009 uses for exactly this reason.
CREATE TABLE IF NOT EXISTS ci_repair_custody (
    project_key TEXT NOT NULL,
    -- One binding ATTEMPT's own identity -- lower hex of 16 random
    -- bytes, minted by ``CiRepairCustody.begin`` exactly once per fresh
    -- row. Never reused: it is what lets a terminal (consumed/
    -- abandoned) row for a pull request coexist, as durable history,
    -- with a later fresh row ``begin`` mints for the SAME
    -- ``(project_key, pr_number)``.
    custody_id TEXT NOT NULL,
    -- The project's repository and the corrective pull request's own
    -- identity, exactly as ``aggregate_pull_requests`` tracks its own.
    repository TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    branch TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    -- The tracked, AUTHORIZED head -- the compare-and-set anchor every
    -- mutating operation on this custody must pass, exactly as
    -- ``aggregate_pull_requests.head_sha`` anchors the aggregate.
    head_sha TEXT NOT NULL,
    -- The head-publication revision (mirrors ``aggregate_pull_requests.
    -- revision``): advances only when a later slice's prepare/stack
    -- primitives publish a new combined head onto this custody.
    revision INTEGER NOT NULL DEFAULT 1,
    -- The custody row's OWN lifecycle revision: advances on every state
    -- transition below (``consume_landed_in``, ``abandon``), so a stale
    -- caller can never CAS a row that has already moved on.
    custody_revision INTEGER NOT NULL DEFAULT 1,
    -- The settling aggregate this custody repairs, and the EXACT
    -- designation revision it was bound under -- a release or
    -- re-designation of the aggregate since ``begin`` invalidates any
    -- later mutation that still names the old revision, mirroring
    -- ``reviews.aggregate_revision``'s binding to
    -- ``aggregate_pull_requests.designation_revision``.
    aggregate_pr_number INTEGER NOT NULL,
    aggregate_designation_revision INTEGER NOT NULL,
    -- The aggregate's own landed founding merge sha (``
    -- aggregate_pull_requests.landed_merge_sha`` at bind time) and the
    -- exact ``ci_merge_ledger`` terminal, still ``unresolved``, that
    -- ``ci_window.resolve_lineage(project, origin_merge_sha)`` reached
    -- when this custody was bound. Both are part of the durable identity
    -- ``begin`` re-proves on every call -- never re-derived from
    -- whichever lineage happens to resolve now.
    origin_merge_sha TEXT NOT NULL,
    unresolved_merge_sha TEXT NOT NULL,
    -- The full lineage chain (origin first, terminal last) ``begin``
    -- observed, as a JSON array of merge shas -- an audit trail only;
    -- no reader re-derives identity from it.
    lineage_chain_json TEXT NOT NULL,
    -- 'accepting'  -- bound; independently reviewed candidates may be
    --                 admitted and stacked onto the corrective PR (a
    --                 later slice wires the admission path).
    -- 'finalizing' -- a later slice's ``finalize`` compared-and-set an
    --                 authorized combined head; reserved here so the
    --                 mirrored primitives have a state to land in.
    -- 'consumed'   -- the corrective merge landed and
    --                 ``consume_landed_in`` bound it; a sibling slice's
    --                 CI-repair operation then CASes the unresolved
    --                 ledger row to corrected under a
    --                 ``reviewer_ci_repair`` binding in the SAME
    --                 transaction.
    -- 'abandoned'  -- an operator-authorized withdrawal
    --                 (``CiRepairCustody.abandon``); never used while any
    --                 member is stacked or a publication intent is live.
    state TEXT NOT NULL CHECK (
        state IN ('accepting', 'finalizing', 'consumed', 'abandoned')
    ),
    -- Mirrors ``aggregate_pull_requests.founding_review_id`` /
    -- ``founding_candidate_sha``: the ONE review that owns the
    -- corrective PR's own branch and head. ``begin`` seeds
    -- ``founding_candidate_sha`` from the live head (no review row need
    -- exist yet, exactly as ``designate`` does for the aggregate);
    -- ``founding_review_id`` is left for the later admission wiring to
    -- fill.
    founding_review_id TEXT,
    founding_candidate_sha TEXT,
    -- Mirrors ``aggregate_pull_requests.finalized_head_sha``.
    finalized_head_sha TEXT,
    -- The live MERGER IDENTITY (``reviewer_channels.thread_id``/
    -- ``.generation``, 0003/0009) this custody was bound under --
    -- resolved and pinned the same way ``reviews._stale_settlement_
    -- reason`` pins a settlement (``state = 'ready'``). ``begin`` proves
    -- this identity from durable state before every write, including a
    -- replay, so a Merger rotation (a new ready generation) invalidates
    -- any further mutation that still names the old one; a live custody
    -- bound under a different generation or review id is a conflict,
    -- never silently rebound.
    merger_thread_id TEXT NOT NULL,
    merger_generation INTEGER NOT NULL,
    -- Mirrors ``aggregate_pull_requests.intent_*``: the durable
    -- publication intent a later slice's prepare/stack pair CASes
    -- around the Merger's external push. ``abandon`` refuses while this
    -- is not 'none' -- an in-flight publication is never abandoned out
    -- from under.
    intent_state TEXT NOT NULL DEFAULT 'none' CHECK (
        intent_state IN ('none', 'pending', 'pushed')
    ),
    intent_prior_head_sha TEXT,
    intent_head_sha TEXT,
    intent_candidate_sha TEXT,
    intent_review_id TEXT,
    intent_renewed_review_id TEXT,
    intent_created_at TEXT,
    -- Mirrors ``aggregate_pull_requests.landed_*``: the corrective
    -- founding merge's own exact landing proof, once a later slice's
    -- merge primitive lands it.
    landed_merge_sha TEXT,
    landed_combined_head_sha TEXT,
    landed_relation TEXT,
    -- The corrective merge sha ``consume_landed_in`` bound this custody
    -- to -- the exact fact ``ci-repair-merged`` feeds into
    -- ``CiWindow.bind_reviewer_repair_in`` for the ORIGINAL unresolved
    -- terminal, in the same transaction.
    consumed_corrective_merge_sha TEXT,
    bound_at TEXT NOT NULL,
    bound_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_key, pr_number, custody_id)
);

-- At most one LIVE custody row per project; a consumed or abandoned row
-- (terminal) is retained as history and never counts against this.
CREATE UNIQUE INDEX IF NOT EXISTS ci_repair_custody_live_idx
    ON ci_repair_custody(project_key)
    WHERE state IN ('accepting', 'finalizing');

-- Every read that resolves "the custody for (project, pr_number)" --
-- live-row lookups AND the full ``history`` listing -- filters on this
-- prefix; a project can now carry more than one row per pull request
-- (its binding history), so the primary key's own ordering is no longer
-- a sufficient index for that filter alone.
CREATE INDEX IF NOT EXISTS ci_repair_custody_pr_idx
    ON ci_repair_custody(project_key, pr_number);

INSERT INTO schema_migrations(version, applied_at) VALUES (115, CURRENT_TIMESTAMP);
COMMIT;

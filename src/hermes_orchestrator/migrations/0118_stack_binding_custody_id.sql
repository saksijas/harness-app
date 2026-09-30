BEGIN IMMEDIATE;
-- INFRA-375 Sol correction 558fe7f6 packet 1 (closing the gap slice B's
-- own report to Hermes named): slice B (``merge.binding_for_target``,
-- ``merge.consume_admitted_binding``) made the IN-MEMORY
-- ``StackAdmissionBinding`` carry a repair-custody attempt's own
-- ``ci_repair_custody.custody_id``, and made ``consume_admitted_binding``
-- refuse ``STACK_BINDING_CUSTODY_REPLACED`` when a binding's
-- ``custody_id`` no longer names the LIVE custody row -- because
-- ``ci_repair_custody.custody_revision`` (0116) resets to 1 on every
-- fresh ``CiRepairCustody.begin``, so abandoning custody A and beginning
-- a fresh custody B for the identical (project_key, pr_number) mints a
-- new ``custody_id`` but restarts the revision counter a binding admitted
-- under A's revision 1 would otherwise still numerically match.
--
-- That correction was never durable: ``wake_deliveries`` (0110) carries
-- only ``stack_aggregate_pr_number``/``stack_aggregate_revision``/
-- ``stack_aggregate_head_sha``, and ``reviews`` (0110) carries only
-- ``aggregate_pr_number``/``aggregate_revision`` -- neither table has
-- anywhere to persist ``custody_id``, so ``CodexMerger.admit_wake``
-- could not write it and ``CodexMerger.admitted_stack_binding``/
-- ``ReviewService.record_verdict_in`` could not read it back. Every
-- consumer downstream of admission (settlement, preparation, stacking,
-- replay) therefore reconstructed a ``custody_id``-less binding and the
-- new refusal branch could never fire in production.
--
-- These two nullable columns close that gap:
--   * ``wake_deliveries.stack_aggregate_custody_id`` -- the admission
--     binding's own custody attempt id, written by ``admit_wake`` in the
--     SAME compare-and-swap that admits the wake, and read back verbatim
--     by ``admitted_stack_binding``. NULL for an ordinary (non-stack)
--     wake, for an aggregate-designation stack binding (an aggregate
--     designation is never abandoned-and-rebegun under the same
--     revision, so it carries no ``custody_id`` at all --
--     ``merge.binding_for_target``), and for a repair-custody wake
--     admitted before this migration shipped.
--   * ``reviews.custody_id`` -- the identical fact, persisted onto the
--     review row itself in the SAME transaction as
--     ``ReviewService.record_verdict_in``'s insert, so every later
--     consumer that rebuilds or compares a stack-member binding from the
--     review row (``merge.AggregatePrCoordinator._bound_member_review``,
--     ``._superseded_original``, and everything they feed --
--     ``prepare``/``_prepare_repair``, ``stack``/``_stack_repair``,
--     ``reconcile``/``_reconcile_repair``) can compare it against the
--     LIVE ``ci_repair_custody`` row in the same transaction as its own
--     write, and refuse the same typed
--     ``merge.STACK_BINDING_CUSTODY_REPLACED`` when the attempt was
--     replaced.
--
-- A pre-118 row keeps NULL in both columns forever (this migration never
-- backfills from ``ci_repair_custody`` history, which cannot be
-- reconstructed exactly): every reader treats NULL exactly as
-- ``consume_admitted_binding`` already did before this migration --
-- ordinary revision-only comparison, never a fabricated refusal.
ALTER TABLE wake_deliveries ADD COLUMN stack_aggregate_custody_id TEXT;
ALTER TABLE reviews ADD COLUMN custody_id TEXT;

INSERT INTO schema_migrations(version, applied_at) VALUES (118, CURRENT_TIMESTAMP);
COMMIT;

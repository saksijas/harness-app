BEGIN IMMEDIATE;
-- INFRA-375: ``ci_repair_custody`` (0116) bound only an UNRESOLVED CI
-- lineage terminal. ``CiRepairCustody.begin`` now also accepts a
-- terminal that settled FAILED, but only when the failure's own
-- ``ci_repair_wakes`` row has been ESCALATED (automatic repair delivery
-- already gave up, and the founding review was already returned to the
-- Fable lead) -- a merely-failed, never-escalated lineage still refuses
-- with ``CODE_LINEAGE_FAILED_USE_CI_REPAIR`` exactly as before.
--
-- ``escalated_wake_merge_sha`` records which shape a custody row is:
-- NULL for the ordinary unresolved-origin custody, and the escalated
-- wake's own merge sha (always equal to ``unresolved_merge_sha`` when
-- set -- the wake is keyed by the same ``(project_key, merge_sha)``
-- identity) when this row was bound against a failed-plus-escalated
-- origin. ``MergeFlow.record_ci_repair_merged``'s custody landing reads
-- this column, from the custody row alone, to know whether the landing
-- also owes the escalated wake's CAS to 'repaired' and the founding
-- review's guarded restoration from 'qa_rejected' back to 'merged'
-- (``ReviewService.restore_escalated_ci_repair_founder_in``).
ALTER TABLE ci_repair_custody ADD COLUMN escalated_wake_merge_sha TEXT;

INSERT INTO schema_migrations(version, applied_at) VALUES (117, CURRENT_TIMESTAMP);
COMMIT;

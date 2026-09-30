BEGIN IMMEDIATE;
-- INFRA-327: carry the CURRENT user intent through automatic goal
-- continuation, compaction, and restart.
--
-- lead_assignments.instruction_provenance: who authored the packet's
-- instruction body -- 'human' (an operator's own target-issue text or
-- a corrected instruction from assignment-supersede) or 'generated'
-- (the deterministic automatic_dispatch_instruction body the idle
-- dispatcher / daemon compose). NULL is what every pre-existing row
-- reads: unknown, classified on read by intent_revision.classify_
-- instruction_provenance, never rewritten.
ALTER TABLE lead_assignments ADD COLUMN instruction_provenance TEXT;
-- lead_terminal_wakes.intent_revision / lead_continuations.intent_
-- revision: the intent revision an AUTOMATIC continuation was stamped
-- with when it was committed. A continuation whose stamp no longer
-- equals the current revision at admission is superseded instead of
-- delivered (intent_revision.admit_continuation). NULL (every
-- pre-existing row) means unstamped and is delivered as before.
ALTER TABLE lead_terminal_wakes ADD COLUMN intent_revision TEXT;
ALTER TABLE lead_continuations ADD COLUMN intent_revision TEXT;
INSERT INTO schema_migrations(version, applied_at)
VALUES (98, CURRENT_TIMESTAMP);
COMMIT;

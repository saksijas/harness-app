BEGIN IMMEDIATE;
-- INFRA-252: the live gap observed at runtime generation 225 -- Hermes
-- publishes a lead assignment with only an opaque ``instruction_id``
-- while the human-readable operator text is journaled ONLY in the
-- ``issue_targeting.instruction`` event's ``operator_instruction``
-- payload. A truncated display of the assignment (work-context, the
-- intake-ack payload) could then never recover the operator's actual
-- words without an operator relay. This durably records that same
-- text on the immutable assignment row at publication time, so every
-- reader of ``lead_assignments`` can see it directly. Every
-- pre-existing row -- published before this column existed -- reads
-- back ``NULL``; there is no text to backfill for historical packets.
ALTER TABLE lead_assignments ADD COLUMN instruction_body TEXT;
INSERT INTO schema_migrations(version, applied_at)
VALUES (74, CURRENT_TIMESTAMP);
COMMIT;

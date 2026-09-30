BEGIN IMMEDIATE;
-- INFRA-270: harness-lane role packages must be refused a product-
-- implementation follow-up they were never authorized for. This
-- durably records which assignment kind each ``lead_assignments`` row
-- was published under so a later reader (``target_harness_followup``,
-- and any operator inspecting the packet) can see what kind of work
-- it actually is. Every pre-existing row -- published before this
-- distinction existed, all of them ordinary development or harness
-- follow-up work -- reads back as ``product_implementation``, the
-- default this column takes for a value never written.
ALTER TABLE lead_assignments ADD COLUMN assignment_kind TEXT NOT NULL
    DEFAULT 'product_implementation';
INSERT INTO schema_migrations(version, applied_at)
VALUES (73, CURRENT_TIMESTAMP);
COMMIT;

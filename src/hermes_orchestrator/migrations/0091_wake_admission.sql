BEGIN IMMEDIATE;

-- INFRA-301: provider-task input admission proof for candidate wakes.
-- ``wake_deliveries`` (migration 0004) has always trusted the delivery
-- adapter's transport-acceptance signal (the desktop owner-start RPC
-- returning success) as proof that a candidate's rendered input reached
-- the preserved Sol Reviewer task. It never has -- transport acceptance
-- only proves the request was queued, not that its input was admitted
-- into the exact durable thread/turn the candidate is bound to. These
-- columns add the durable layer the delivery adapter is wired to;
-- they change no existing transition on their own.
--
-- Dispatch receipt (mirrors ``ci_repair_wakes``' dispatch_key/
-- dispatch_thread_id/dispatch_generation/dispatch_attempted_at,
-- migration 0081): written under the live delivery claim BEFORE the
-- external invoke, naming the stable idempotency key rendered into
-- the envelope, the exact thread/generation dispatched to, the input
-- digest the key was computed against, and when the invoke was
-- attempted. A deliverer that crashes after a successful invoke
-- leaves this receipt behind so the next claimant reconciles the
-- exact downstream task for the key instead of invoking again.
ALTER TABLE wake_deliveries ADD COLUMN dispatch_key TEXT;
ALTER TABLE wake_deliveries ADD COLUMN dispatch_thread_id TEXT;
ALTER TABLE wake_deliveries ADD COLUMN dispatch_generation INTEGER;
ALTER TABLE wake_deliveries ADD COLUMN dispatched_at TEXT;
ALTER TABLE wake_deliveries ADD COLUMN input_digest TEXT;

-- Admission proof: durable evidence that the dispatched input actually
-- landed in the preserved Reviewer task (a turn item observed inside
-- the exact dispatched thread/generation, or a delivery-queue receipt
-- naming the exact accepted item) -- never merely that the transport
-- call returned success. Persisted atomically with the existing
-- claimed -> delivered transition in
-- ``CodexMerger.record_wake_delivery_success``.
ALTER TABLE wake_deliveries ADD COLUMN admission_kind TEXT;
ALTER TABLE wake_deliveries ADD COLUMN admission_proof_json TEXT;
ALTER TABLE wake_deliveries ADD COLUMN admitted_at TEXT;

INSERT INTO schema_migrations(version, applied_at)
VALUES (91, CURRENT_TIMESTAMP);

COMMIT;

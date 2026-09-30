BEGIN IMMEDIATE;

-- INFRA-249 Part A (deliverable A3): a durable CI-repair wake to Sol for
-- one merged candidate whose post-merge CI failed. One row per
-- (project, merge_sha): registration is idempotent (INSERT OR IGNORE on
-- the primary key), and the row moves pending -> delivered -> repaired,
-- pending/delivered -> escalated, delivered -> pending again when its
-- recorded (thread_id, generation) binding is retired underneath it
-- (the outstanding repair context transfers to the current live
-- reviewer binding), or pending/delivered -> retired once its failure
-- stops being actionable (resolved, corrected by a successful
-- successor, or reviewer-repaired) -- a retired wake never dispatches
-- again. Each transition is a compare-and-swap guarded by state.
-- packet_json carries the durable
-- ``hermes_orchestrator.verdicts.CorrectionPacket`` naming the concrete
-- CI failure, using the same (de)serialization shape
-- ``lead_outbox.packet_to_dict``/``packet_from_dict`` already define for
-- a stored packet.
CREATE TABLE ci_repair_wakes (
    project_key TEXT NOT NULL,
    merge_sha TEXT NOT NULL,
    repository TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    candidate_branch TEXT NOT NULL,
    candidate_sha TEXT NOT NULL,
    packet_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('pending', 'delivered', 'repaired', 'escalated', 'retired')
    ),
    thread_id TEXT,
    generation INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    corrective_merge_sha TEXT,
    -- Exclusive delivery claim (operator review): exactly one deliverer
    -- may cross the reviewer-thread boundary for a pending wake; the
    -- claim is a token with a bounded expiry, requeued durably once it
    -- lapses so a crashed deliverer never wedges the wake and its
    -- abandoned token can never complete afterwards.
    claim_token TEXT,
    claim_expires_at TEXT,
    -- Dispatch receipt (operator review, exactly-once external dispatch):
    -- written under the live claim BEFORE the external invoke, naming the
    -- stable idempotency key rendered into the envelope and the exact
    -- thread/generation dispatched to. A deliverer that crashes after a
    -- successful invoke leaves this receipt behind; the next claimant
    -- reconciles the exact downstream thread for the key and completes
    -- without invoking again.
    dispatch_key TEXT,
    dispatch_thread_id TEXT,
    dispatch_generation INTEGER,
    dispatch_attempted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_key, merge_sha)
);

INSERT INTO schema_migrations(version, applied_at)
VALUES (81, CURRENT_TIMESTAMP);

COMMIT;

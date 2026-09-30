BEGIN IMMEDIATE;
-- INFRA-294: composing assignment publication with the issue's
-- worktree lease in ONE transaction means the packet must be able to
-- name the exact lease it was composed with -- the exact
-- ``worktree_leases.lease_id`` bound in that same transaction. NULL
-- for every pre-existing packet means unknown, never "no lease";
-- historical rows are never backfilled.
ALTER TABLE lead_assignments ADD COLUMN worktree_lease_id TEXT;
-- seat_generation: the exact ``worker_bindings.generation`` the seat
-- held when this packet was composed (reviewer correction 5f7de24f,
-- packet 2). A later generation may reuse the same session id and the
-- same package hash, so the ACK re-proves this immutable number
-- against the cell's ACTIVE binding; NULL on pre-existing rows means
-- unknown and is never acknowledged as a development target.
ALTER TABLE lead_assignments ADD COLUMN seat_generation INTEGER;
-- work_claim_id: the exact ``work_claims.claim_id`` this packet was
-- composed with in the same transaction (reviewer correction 5f7de24f,
-- packet 3). An unchanged retry and the strict ACK require THAT claim
-- to still be active -- a closed claim replaced by another with the
-- same (issue, cell, role) tuple is a reassignment, never the same
-- target. NULL on pre-existing rows means unknown.
ALTER TABLE lead_assignments ADD COLUMN work_claim_id TEXT;
INSERT INTO schema_migrations(version, applied_at)
VALUES (80, CURRENT_TIMESTAMP);
COMMIT;

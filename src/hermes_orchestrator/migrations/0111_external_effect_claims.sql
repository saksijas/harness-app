BEGIN IMMEDIATE;

-- INFRA-349 (Sol correction a08be9ae, packet 2): a durable EXECUTION
-- CLAIM on the Linear projection journal.
--
-- ``external_effects`` already guarantees that one effect id is
-- journaled once (its primary key). It did NOT guarantee that one
-- WORKER executes it: the fresh approval path
-- (``ReviewService._project_approved_review``) and the recovery sweep
-- (``ReviewService.reconcile_returned_projections``) could both read the
-- same ``pending`` row, both read Linear, and both cross the mutation
-- boundary; and two effects for the SAME issue (an older
-- ``linear:<issue>:review:<review>`` move to Review and a newer
-- ``after-merge`` / ``merge-settled-done`` move to QA or Done) could
-- interleave so that the older one wrote last.
--
-- The claim is recorded on the effect row itself -- no new table, no
-- second registry -- because the effect row IS the durable unit of
-- external work:
--
--   * ``claim_owner``      -- the worker identity currently executing
--                             this effect, NULL when unclaimed;
--   * ``claim_expires_at`` -- the ISO-8601 UTC instant the claim lapses,
--                             so an interrupted worker never leaves a
--                             permanent claim and the same recovery
--                             operation re-claims and converges.
--
-- Exclusivity is enforced per ISSUE, not merely per row: acquiring a
-- claim requires that no OTHER live Linear projection claim exists for
-- the same ``target`` (the issue id every Linear projection row carries).
-- That is the serialization authority packet 2 requires -- one eligible
-- writer per issue crosses the network at a time -- and it is taken and
-- released in its own short transaction, never held across the call.
ALTER TABLE external_effects ADD COLUMN claim_owner TEXT;
ALTER TABLE external_effects ADD COLUMN claim_expires_at TEXT;

-- The exclusivity probe reads (adapter, operation, target) and the
-- expiry; the sweep reads (adapter, operation, state).
CREATE INDEX external_effects_claim_idx
    ON external_effects(adapter, operation, target, claim_expires_at);

INSERT INTO schema_migrations(version, applied_at) VALUES (111, CURRENT_TIMESTAMP);

COMMIT;

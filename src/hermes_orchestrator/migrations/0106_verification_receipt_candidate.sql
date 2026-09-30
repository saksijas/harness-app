BEGIN IMMEDIATE;
-- Follows 0105 (INFRA-331, project decommissions), landed on main while
-- this branch's own lineage was still at 0104.
-- INFRA-339 packet 3 (Sol correction 03f54358): a receipt's tree_hash
-- alone (``HEAD^{tree}``) never distinguishes the candidate commit it was
-- produced under -- two different candidate SHAs can share one identical
-- tree, and a direct reproduction proved that an empty commit on top of
-- an already-verified candidate reused that candidate's receipt
-- (same_tree=True, same_receipt=True) even though it is a DIFFERENT
-- candidate identity. ``candidate_sha`` is ``git rev-parse HEAD``,
-- measured by THIS runner itself (never caller-asserted) in
-- ``Verifier._context`` alongside the existing tree/dirty/dependency/
-- runner facts, and is now part of the receipt's own content-addressed
-- binding document and signature: two receipts recorded at the same tree
-- but different candidate commits are two distinct rows, never one
-- collapsing to the same receipt_id. ``DEFAULT ''`` only satisfies
-- SQLite's NOT NULL requirement on the ALTER itself; every row the
-- runner writes from here on always supplies a real 40-hex sha, exactly
-- as ``tree_hash`` does.
ALTER TABLE verification_receipts ADD COLUMN candidate_sha TEXT NOT NULL DEFAULT '';
-- The exact-candidate lookup ``graph_lifecycle.observe_binding``'s
-- ``verification_receipt`` policy now performs (gate_id AND candidate_sha
-- among the rest of the attested tuple) walks this shape directly, rather
-- than only the coarser gate_id/tree_hash pair the existing index covers.
CREATE INDEX verification_receipts_gate_candidate
    ON verification_receipts(gate_id, candidate_sha);
INSERT INTO schema_migrations(version, applied_at) VALUES (106, CURRENT_TIMESTAMP);
COMMIT;

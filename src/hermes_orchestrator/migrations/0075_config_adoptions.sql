BEGIN IMMEDIATE;
-- INFRA-276: adopting live configuration onto an activated runtime is a
-- journaled, reversible protocol, mirroring 0044's activation_applies.
-- The row records intent (source/target roots, the exact adopted
-- paths, and every hash involved) before any file is touched, each
-- boundary crossed (validated, applied, restarted) as it happens, and
-- the outcome: 'verified' only after the freshly restarted supervised
-- process's OWN durable read-back proves it actually loaded the
-- adopted files (and that every other file under the target's
-- config/ survived byte-for-byte); 'rolled_back' only after the prior
-- bytes were restored, the process restarted again, and that read-back
-- proved the restored state; anything the protocol cannot prove is
-- 'ambiguous' and fails closed. 'refused' records a refusal caught
-- before any mutation -- the target files are untouched.
--
-- Sol correction 9c58ced3 (packet 1): 'applied' is now journaled BEFORE
-- the per-file replacement loop runs (not after it completes), so a
-- hard kill mid-loop leaves the row 'applied' rather than silently
-- stranded at 'validated' -- the recovery boundary in config_adoption.py
-- (ConfigAdopter.recover()) relies on this to know a row in 'applied'
-- or 'restarted' state may have partially mutated the target and must
-- be settled from its backup, while 'intended'/'validated' rows are
-- provably pre-mutation.
CREATE TABLE config_adoptions (
    adoption_id TEXT PRIMARY KEY,
    source_sha TEXT NOT NULL,
    generation INTEGER NOT NULL,
    source_root TEXT NOT NULL,
    target_root TEXT NOT NULL,
    paths_json TEXT NOT NULL,
    before_hashes_json TEXT NOT NULL,
    after_hashes_json TEXT NOT NULL,
    preserved_hashes_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN (
            'intended', 'validated', 'applied', 'restarted', 'verified',
            'rolled_back', 'ambiguous', 'refused'
        )
    ),
    reason TEXT,
    read_back_json TEXT,
    -- Sol correction 9c58ced3 (packet 1): the SHA-256 of every backed-up
    -- file, hashed immediately after the backup is written and required
    -- to equal before_hashes_json before any replacement runs -- durable
    -- proof the backup (and therefore any later restore from it) carries
    -- the exact prior bytes, not merely a claim that it does.
    backup_hashes_json TEXT,
    -- Sol correction 9c58ced3 (packet 1): "<pid>@<host>" of the process
    -- that held the config_adoption_claims row for this adoption at the
    -- time it was journaled 'intended' -- durable evidence of who was
    -- the single writer, independent of the claim row's own lifecycle.
    claim_owner TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- Sol correction 9c58ced3 (packet 1): a durable single-writer claim per
-- target_root, CAS-acquired inside the SAME BEGIN IMMEDIATE transaction
-- that checks it, held through every journal transition of the
-- adoption that owns it (refreshed at each nonterminal transition,
-- released at the terminal one), and recoverable from a dead or
-- expired owner without ever losing mutual exclusion on the target: at
-- most one live, unreleased, unexpired row may exist per target_root
-- (target_root is the primary key), so a second concurrent adoption
-- against the same target always refuses until this row says
-- otherwise.
--
-- Sol correction e8ea916c (packet 1): the durable unit of ownership is
-- the EXECUTION (one ConfigAdopter instance's run), not the adoption
-- ID -- a recovery pass working the same adoption_id as a still-live
-- writer is a DIFFERENT execution and must refuse exactly like any
-- other contender. execution_id is a fresh uuid per ConfigAdopter
-- instance (ConfigAdopter.execution_id); a live, unreleased, unexpired
-- row belonging to a DIFFERENT execution_id always refuses, regardless
-- of whether adoption_id happens to match. owner_pid/owner_host are
-- kept for the dead-owner-on-this-host recovery check.
CREATE TABLE config_adoption_claims (
    target_root TEXT PRIMARY KEY,
    adoption_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    owner_pid INTEGER NOT NULL,
    owner_host TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    released_at TEXT
);
INSERT INTO schema_migrations(version, applied_at)
VALUES (75, CURRENT_TIMESTAMP);
COMMIT;

BEGIN IMMEDIATE;
-- INFRA-350 correction 73280303 (Root directive, superseding this
-- correction's own interim content-fingerprint attempt): a durable,
-- in-schema per-journal identity for the remote projection's cursor
-- tokens (remote/views.py). Content alone -- a row's own fields, or
-- even a fingerprint over the first event plus the applied migration
-- set -- cannot distinguish a byte-identical clone (a plain file copy
-- or a literal hard link) from the original, since both copy that
-- content verbatim by construction. OS file identity (device/inode)
-- fails the opposite case: an in-place restore of a DIFFERENT lineage
-- over the SAME path preserves the inode while replacing every row.
--
-- One random UUID, minted ONCE here by the migration itself -- never
-- by application code, which only ever READS it (remote/views.py's
-- `_journal_identity`, a plain SELECT, never an INSERT) -- gives every
-- cursor token a durable identity that a content-preserving clone
-- necessarily copies (it is an ordinary row) and a different-lineage
-- restore necessarily does not (unless that restore specifically
-- preserves it, which is then indistinguishable from a genuine clone
-- by design, not a gap in this migration).
--
-- `CREATE TABLE IF NOT EXISTS` / `INSERT OR IGNORE` (not a bare
-- `CREATE TABLE` / `INSERT`): two `Database.open` calls racing this
-- exact version (see `test_concurrent_opens_converge_on_one_migration_
-- 0114_commit` in tests/test_db.py for the established pattern this
-- mirrors) must converge on the SAME single row -- the table create is
-- idempotent under replay and the loser of the insert race silently
-- keeps the winner's row rather than raising a UNIQUE PRIMARY KEY
-- violation.
--
-- Correction 77c17d9c (reviewing 73280303's own use of this table)
-- found `journal_id` alone insufficient: a byte-copy or hard-linked
-- clone of this database inherits this row (and its `journal_id`)
-- verbatim, so it alone cannot distinguish "the original file" from
-- "a faithful clone of it". Corrections 77c17d9c, f7c7820d, and
-- 26da4f3 each refined the per-INSTANCE half of this proof
-- (`remote/views.py`'s realpath-only, then realpath+stat, then --
-- correction 26da4f3, current -- a content-based instance WITNESS
-- sidecar file) without ever needing a schema change here for that
-- half: an instance/incarnation fact is deliberately NOT stored in
-- this table, or in this database at all (a witness stored INSIDE the
-- database would be copied verbatim by the exact byte-copy it exists
-- to detect); see `remote/views.py`'s `_resolve_incarnation` for the
-- current design and why.
--
-- Correction 56b3ed15 (reviewing f73d2036's own `journal_prune_set`,
-- DESIGN 3): a cursor's OWN opaque token is unsigned base64(JSON) --
-- after a legitimate prune drops the row, ANY caller can substitute an
-- arbitrary anchor/head digest into an otherwise-valid-looking token
-- and it is accepted, since membership alone (no digest check at all)
-- was the entire proof. This migration adds `signing_key`: a second
-- random secret, minted ONCE, here, alongside `journal_id` -- never by
-- application code, which only ever READS it to verify (never mint or
-- rotate) a cursor's HMAC-SHA256 signature (token field `g`,
-- `remote/views.py`'s `_verify_cursor_signature`) covering EVERY other
-- field, including the anchor/head digests -- so ANY alteration, not
-- only a missing prune proof, is refused. `journal_prune_set`
-- (correction f73d2036 DESIGN 3, unbounded chain-digest audit trail
-- nobody ever read, and membership-only proof with no exact-digest
-- binding) is REPLACED here, in place, by `journal_prune_proofs`
-- (correction 26da4f3's own original shape, reinstated): one small,
-- PRIMARY-KEY-indexed row per pruned event, holding the EXACT digest a
-- token's signed anchor/head must match -- `remote/views.py`'s
-- `_prune_receipted` requires an EXACT `(journal_id, sequence,
-- digest)` row, never mere range membership. Bounded growth this time
-- comes from the SIGNED token's own explicit lifetime, not from age-
-- deleting proofs a still-valid cursor might still need: token field
-- `x` (expiry = issuance + the documented `CURSOR_LIFETIME_SECONDS`
-- protocol constant, `hermes_orchestrator.events`) is verified BEFORE
-- any row check, so a proof this old is retired by
-- `channel_retention.py`'s `ChannelRetention.sweep` -- in the SAME
-- transaction as new pruning -- only once `pruned_at +
-- CURSOR_LIFETIME_SECONDS < now`: no PROTOCOL-VALID (unexpired,
-- correctly signed) cursor can EVER reference a retired proof, because
-- its own signature would already have expired first. Storage is
-- therefore bounded by (prune rate) x (the lifetime window), not by
-- history's total size.
CREATE TABLE IF NOT EXISTS journal_identity (
    journal_id TEXT NOT NULL PRIMARY KEY,
    signing_key TEXT NOT NULL,
    created_at TEXT NOT NULL
);
INSERT OR IGNORE INTO journal_identity(journal_id, signing_key, created_at)
VALUES (lower(hex(randomblob(16))), lower(hex(randomblob(32))), CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS journal_prune_proofs (
    journal_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    digest TEXT NOT NULL,
    pruned_at TEXT NOT NULL,
    PRIMARY KEY (journal_id, sequence)
);
INSERT INTO schema_migrations(version, applied_at)
VALUES (115, CURRENT_TIMESTAMP);
COMMIT;

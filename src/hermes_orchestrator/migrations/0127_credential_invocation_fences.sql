BEGIN IMMEDIATE;
-- Sol correction c7fe139d packet 1 (2 Critical, on top of 47d580d).
-- Renumbered to 0127 at integration: INFRA-385's own worktree
-- relocation claim and INFRA-386's own cleanup request, each developed
-- independently on their own branch, already claim 0125 and 0126; the
-- runner tolerates the resulting gap (it applies every migration file
-- whose version is not yet recorded, never only ``version > max``).
--
-- A DURABLE INVOCATION FENCE covering every bound identity fact a native
-- credential-renewal invocation was validated against -- grant version,
-- account fingerprint, alias-binding sequence and source config-directory
-- fingerprint -- enforced by the operation that STARTS the native effect,
-- not merely read by it.
--
-- ``hermes_orchestrator.credential_renewal.CredentialRenewal.
-- _fence_invocation`` inserts exactly one ACTIVE row here in the SAME
-- ``BEGIN IMMEDIATE`` that journals ``credential_renewal.trigger_started``
-- (never a separate transaction: the fence and the durable invocation
-- start commit or roll back together). ``CredentialRenewal.
-- _settle_trigger_intent`` marks it ``released`` in the SAME transaction
-- that journals ``trigger_landed``/``trigger_abandoned`` for that intent
-- -- the only place a `trigger_started` is ever settled, so it is the
-- only place a fence is ever released by the owner itself. A fence a
-- crashed owner never released is never mistaken for one still
-- protecting a live invocation: ``expires_at`` is copied from the SAME
-- ``invocation_window_ends_at`` the intent journals, so it lapses exactly
-- when the invocation's own durable window does, and every reader
-- compares ``expires_at > now`` -- an expired row never blocks (that is
-- the intentional backstop: a live invocation's own window has ended by
-- then too).
--
-- Every OTHER Hermes-side writer that can durably reassign the alias a
-- ``(kind, alias)`` pair or a configuration directory names --
-- ``account_switch._journal_alias_binding`` (THE one ``account_alias.
-- bound`` writer: bind, ``verify_alias`` and the manual-login-supersede
-- path all funnel through it) and ``account_switch.AccountSwitch.
-- _assert_writable_seat_store`` (THE one predicate every credential-store
-- WRITE -- adoption, mirror refresh, and a rollback restore -- passes
-- immediately before its mutating call) -- checks, on ITS OWN connection,
-- inside ITS OWN write transaction, immediately before its own write,
-- that no ACTIVE unexpired row here covers the alias or the
-- configuration directory it is about to touch, and refuses the typed
-- zero-write ``renewal_in_progress`` when one does. Because that check
-- and that write share one SQLite connection under one ``BEGIN
-- IMMEDIATE``, and this table's writer (the invocation fence) commits
-- under the SAME serialization, a reassignment can never land between a
-- reader's check and its write: SQLite's own single-writer lock is what
-- makes the fence atomic, not application-level timing.
--
-- Closed gap (an independent reviewer's deferred finding on this same
-- correction): ``_assert_writable_seat_store``'s two ``preserve`` call
-- sites -- the rule-1 backup of a seat's own current credential and the
-- rule-3 backup of the profile-mirrored source's, both in
-- ``AccountSwitch._preserve_seat_credential`` -- used to run the fence
-- check above in a SEPARATE, short transaction that COMMITTED before
-- ``preserve`` ran on a separate, un-transacted call: the check and the
-- vault write it guards did not share one ``BEGIN IMMEDIATE``, so a
-- renewal's own fence insertion could still land in that gap. Both call
-- sites now hold the SAME transaction open across ``preserve`` itself
-- (bounded by the switch's own budget, exactly like every other
-- mutating store call; the production credential store's ``preserve``
-- never re-enters this connection) -- check, then ``preserve``, then
-- commit -- so every writer this table protects against, without
-- exception, now gets the SAME atomic section this paragraph describes.
--
-- The partial UNIQUE index is keyed on ``(alias_kind, alias)`` rather
-- than ``alias`` alone: this codebase already learned (Sol correction
-- 71a462c7 packet 4, INFRA-349's edge-identity defect) that the same
-- alias TEXT can name different accounts in the ``seat``/``canonical``
-- families, so kind is never dropped from an identity key here either --
-- two grants named ``prod``, one per kind, may each hold one active fence
-- at once without colliding on the other's row.
CREATE TABLE credential_invocation_fences (
    fence_id TEXT PRIMARY KEY,
    aggregate_id TEXT NOT NULL,
    intent_event_id TEXT NOT NULL,
    alias_kind TEXT NOT NULL,
    alias TEXT NOT NULL,
    source_config_dir_fingerprint TEXT NOT NULL,
    binding_sequence INTEGER,
    expected_grant_version TEXT,
    expected_account_fingerprint TEXT,
    claim_token TEXT NOT NULL,
    started_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'active'
);

CREATE UNIQUE INDEX credential_invocation_fences_active_alias
    ON credential_invocation_fences(alias_kind, alias)
    WHERE state = 'active';

-- A reader's OTHER match key (a config directory that is not named by
-- this exact alias -- a legacy seat row, or a rollback that restores a
-- different alias's directory) is looked up by fingerprint; this index
-- keeps that lookup a seek, not a scan, exactly like every other
-- identity lookup this correction's writers already perform inside
-- their own write lock.
CREATE INDEX credential_invocation_fences_active_config_dir
    ON credential_invocation_fences(source_config_dir_fingerprint)
    WHERE state = 'active';

INSERT INTO schema_migrations(version, applied_at)
VALUES (127, CURRENT_TIMESTAMP);
COMMIT;

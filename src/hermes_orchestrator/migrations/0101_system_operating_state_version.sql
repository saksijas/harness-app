BEGIN IMMEDIATE;
-- INFRA-330 correction (Sol packet 3): a durable version fence on the
-- single ``system_operating_state`` row so ``force_stop`` can prove, at
-- every destructive effect and at its final receipt commit, that it is
-- still acting under the authority it claimed -- a newer explicit
-- resume (or any other intent-changing write) bumps this column, and a
-- stale force-stop operation's compare-and-set on its last-seen version
-- then fails instead of silently overwriting newer state.
ALTER TABLE system_operating_state ADD COLUMN version INTEGER NOT NULL DEFAULT 0;
INSERT INTO schema_migrations(version, applied_at)
VALUES (101, CURRENT_TIMESTAMP);
COMMIT;

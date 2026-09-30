BEGIN IMMEDIATE;
-- tests/fixtures probe migration (never shipped): a bare
-- ``ALTER TABLE ... ADD COLUMN`` with no idempotency guard, the shape
-- INFRA-375's 0117 takes. Re-executing it on a database that already
-- applied it fails with ``duplicate column name`` BEFORE the ledger
-- insert can collide, so the runner must never re-execute an
-- already-applied migration for a losing concurrent opener.
ALTER TABLE ci_repair_custody ADD COLUMN probe_escalated_origin TEXT;
INSERT INTO schema_migrations(version, applied_at) VALUES (117, CURRENT_TIMESTAMP);
COMMIT;

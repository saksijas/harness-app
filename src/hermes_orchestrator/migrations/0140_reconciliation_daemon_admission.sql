BEGIN IMMEDIATE;

-- INFRA-595 correction 158a6e2d packet 1: the running daemon decides
-- admission once, in memory, when its supervisor reconciles at startup
-- (``Supervisor._ensure_reconciled`` -> ``OrchestratorService.start``).
-- A CLI ``reconcile`` writes its own ``reconciliation_runs`` row without
-- touching the daemon, so "the newest row" is not the daemon's decision.
-- These two columns record, on the daemon's OWN run row (by run_id), the
-- admission result the daemon actually took and why it is closed. Every
-- row a non-daemon pass writes keeps NULL, so readers select the newest
-- row with ``daemon_admission_open IS NOT NULL``. Additive only: every
-- existing row reads NULL for both.
ALTER TABLE reconciliation_runs ADD COLUMN daemon_admission_open INTEGER
    CHECK (daemon_admission_open IS NULL OR daemon_admission_open IN (0, 1));
ALTER TABLE reconciliation_runs ADD COLUMN daemon_admission_reason TEXT;

INSERT INTO schema_migrations(version, applied_at)
VALUES (140, CURRENT_TIMESTAMP);

COMMIT;

BEGIN IMMEDIATE;

-- INFRA-253: the refill target ("capacity available -> useful dispatch
-- within two minutes, at least 90% of the time") has never had a
-- durable measurement behind it. ``dispatch_windows`` is that
-- measurement: one row per interval between capacity becoming
-- available for a cell and that capacity being put to useful dispatch
-- (or the interval never closing at all, which is itself evidence).
--
-- ``window_id`` is caller-supplied (see ``dispatch_metrics.py``) so
-- the ledger never depends on database-assigned identity for a value
-- callers must be able to reference before the insert.
--
-- ``opened_at``/``opened_by`` record WHEN capacity became available
-- and WHY (a short closed vocabulary: e.g. "child.completed",
-- "packet.accepted", "merge.activated", "work_ready",
-- "review.returned") -- never a free-text narrative. ``opened_ref`` is
-- an optional pointer (packet id, issue id, or similar) to the event
-- that opened the window.
--
-- ``closed_at``/``closed_by``/``closed_ref`` record the matching
-- useful-dispatch event (e.g. "packet.reserved", "issue.activated")
-- and ``latency_seconds`` is the measured gap -- computed once, at
-- close, and never recomputed or backfilled afterward.
--
-- ``nudges``/``conflicts``/``rework`` are running counters incremented
-- while the window is open: a human nudge, a detected conflict, and a
-- rework cycle are each evidence AGAINST a clean automatic refill,
-- even when the window still closes inside the target latency.
--
-- ``software_revision``/``package_hash``/``cohort``/``runtime`` are
-- attribution columns filled in at close time from whatever the
-- closing caller can name; every one of them stays nullable -- an
-- unresolved attribution is recorded as unknown, never fabricated.
--
-- At most one OPEN window (``closed_at IS NULL``) may exist per
-- ``cell_id`` at a time: a cell either has capacity available or it
-- does not, so a second concurrent "capacity available" event for the
-- same cell is a duplicate signal, not a second window (see
-- ``DispatchMetrics.open_window``'s idempotency).
CREATE TABLE dispatch_windows (
    window_id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    project_key TEXT NOT NULL,
    cell_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    opened_by TEXT NOT NULL,
    opened_ref TEXT,
    closed_at TEXT,
    closed_by TEXT,
    closed_ref TEXT,
    latency_seconds REAL,
    nudges INTEGER NOT NULL DEFAULT 0,
    conflicts INTEGER NOT NULL DEFAULT 0,
    rework INTEGER NOT NULL DEFAULT 0,
    software_revision TEXT,
    package_hash TEXT,
    cohort TEXT,
    runtime TEXT
);

CREATE UNIQUE INDEX dispatch_windows_one_open_per_cell_idx
    ON dispatch_windows(cell_id)
    WHERE closed_at IS NULL;

CREATE INDEX dispatch_windows_project_opened_idx
    ON dispatch_windows(project_key, opened_at);

INSERT INTO schema_migrations(version, applied_at)
VALUES (69, CURRENT_TIMESTAMP);

COMMIT;

BEGIN IMMEDIATE;
-- INFRA-330: the ONE durable record of whether managed execution is
-- deliberately on or off. A single row (state_id = 1); no row means
-- "on". The intent is persisted BEFORE admissions stop, so every
-- automatic start/restart path -- scheduler, dispatch, idle dispatch,
-- work-ready wakes, continuation admission, reseat/restart/rotation,
-- channel restore, hook relaunch, dead-lead respawn, and the daemon's
-- own startup -- reads it and refuses to execute while it is off, and
-- launchd's KeepAlive / a runtime activation kickstart can only ever
-- bring back an inspection-only daemon, never running work.
--
-- phase: 'on' (normal), 'winding_down' (intent off; active work is
-- reaching bounded safe checkpoints), 'off' (safely off: nothing
-- managed is executing and nothing can automatically restart),
-- 'blocked' (intent off, but remaining work or an unconfirmed stop
-- prevents an honest "safely off"), 'resuming' (intent on; actual
-- processes and in-flight external effects are being reconciled before
-- admission reopens). A timeout or a missing receipt is never 'off'.
CREATE TABLE system_operating_state (
    state_id INTEGER PRIMARY KEY CHECK (state_id = 1),
    intent TEXT NOT NULL CHECK (intent IN ('on', 'off')),
    phase TEXT NOT NULL CHECK (
        phase IN ('on', 'winding_down', 'off', 'blocked', 'resuming')
    ),
    force INTEGER NOT NULL DEFAULT 0,
    requested_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    remaining_json TEXT NOT NULL,
    receipt_json TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    settled_at TEXT
);
INSERT INTO schema_migrations(version, applied_at)
VALUES (100, CURRENT_TIMESTAMP);
COMMIT;

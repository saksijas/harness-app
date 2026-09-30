BEGIN IMMEDIATE;
-- INFRA-261 (Sol correction 520a8ff2, packet 1): a narrow per-session
-- restart claim closes the window between ``restart-stalled-lead``'s
-- child-first read and its destructive respawn. A single uncoordinated
-- read of ``lead_children`` could pass while a managed child started
-- concurrently (SubagentStart -> ``LeadChildTracker.child_started``)
-- commits before the respawn -- the lead would then be terminated
-- while its child is active. ``lead_restart_claims`` gives both sides
-- one shared, atomically-checked row per session: the restart side
-- inserts a 'held' row in the SAME transaction as its no-active-
-- children proof, and ``child_started`` refuses to admit a new child
-- row while that claim is held. ``session_id`` is the primary key --
-- exactly one claim (the most recent) is ever kept per session, so a
-- later restart attempt reuses (overwrites) the same row rather than
-- accumulating history; the durable history of attempts already lives
-- in the ``lead_restart.claim_acquired``/``lead_restart.claim_released``
-- events. ``outcome`` is only ever set on release, one of
-- ``refused:<reason>``, ``failed``, ``verified``, or ``unverified``.
--
-- INFRA-261 (Sol correction b0e470e9, packet 1, amended before this
-- migration was ever applied to any live database -- the live schema
-- was still 70 when this correction landed): a fixed TTL bore no
-- relationship to whether the claim's owner was actually still alive
-- and running -- a genuinely live, still-running restart older than
-- the bound would have its claim silently stolen out from under it.
-- The claim is now a renewable owner lease: ``expires_at`` is the
-- authoritative liveness bound both readers (``child_started`` and
-- ``acquire_restart_claim``) check (a ``held`` row is only LIVE while
-- ``expires_at > now``); ``renewed_at`` is the last time the owning
-- process proved itself alive (``LeadChildTracker
-- .renew_restart_claim``); ``owner_pid`` is the OS pid of the process
-- that currently holds the claim, carried only for operator diagnosis
-- (recorded in the ``lead_restart.claim_recovered`` event payload when
-- a dead owner's claim is recovered) and never itself used to decide
-- liveness -- a pid can be reused by an unrelated process, so only the
-- lease's own expiry is trusted for that.
CREATE TABLE lead_restart_claims (
    session_id TEXT PRIMARY KEY,
    cell_id TEXT NOT NULL,
    claim_token TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('held', 'released')),
    acquired_at TEXT NOT NULL,
    released_at TEXT,
    outcome TEXT,
    expires_at TEXT NOT NULL,
    renewed_at TEXT,
    owner_pid INTEGER
);
INSERT INTO schema_migrations(version, applied_at)
VALUES (71, CURRENT_TIMESTAMP);
COMMIT;

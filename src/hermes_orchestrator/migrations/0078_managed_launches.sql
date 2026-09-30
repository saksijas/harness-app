BEGIN IMMEDIATE;
-- INFRA-291 (reviewer correction, packet 4): "an already-running Seat
-- is not adoption evidence." Before this table, hook adoption
-- (hook_adoption.observe_hook_adoption) inferred a live Seat's launch
-- moment from channel_registrations.registered_at -- but INFRA-278
-- lets a Seat's sidecar RECONNECT to a restarted hub without the
-- underlying claude process ever restarting, so a reconnect alone
-- minted a fresh registered_at for a process that never re-read
-- settings.json at all: an unchanged binding launched before a
-- settings rewrite, reconnected afterward, read back HOOKS_ADOPTED.
--
-- managed_launches is the durable, causal alternative: one row per
-- actual managed launch ATTEMPT (an ordinary ``_activate_lead_seat``
-- launch, or a later causally-verified respawn -- ``restart-stalled-
-- lead`` or the new ``adopt-hooks`` transition), recording exactly
-- what that attempt launched with -- never what a later reconnect
-- merely observed:
--
--   * cell_id / session_id / generation -- the exact seat binding
--     identity this launch belongs to. ``generation`` does NOT change
--     across a restart-stalled-lead respawn (it resumes the SAME
--     binding through the surface's own stored resume command), so
--     more than one row can share a generation -- the newest one for
--     a given (cell_id, session_id, generation) is the current launch
--     record.
--   * seat_pid -- the causally VERIFIED pid of the live claude root
--     this exact launch attempt produced, when known. NULL for an
--     ordinary ``_activate_lead_seat`` launch (cmux creates the
--     workspace asynchronously; no pid is available synchronously at
--     that call), populated by ``restart-stalled-lead``/``adopt-hooks``
--     from their own already-causally-verified post-respawn pid
--     (``RestartReport.verified_seat_pid``). ``hook_adoption.py``
--     never trusts this column alone either way: it cross-checks
--     against channel_registrations' own recorded seat_pid history for
--     this exact generation (see its module docstring) -- a NULL here
--     falls back to the EARLIEST channel_registrations row's seat_pid
--     for this generation, which is exactly the pid a plain, ordinary,
--     never-restarted launch's own first-ever registration recorded.
--   * settings_sha256 -- the SHA-256 of the managed profile's
--     settings.json bytes AT THE MOMENT this exact launch attempt
--     read/wrote it -- compared, at adoption-check time, against the
--     CURRENT settings.json's own hash. A settings rewrite after this
--     launch (the reviewer's exact reproduction) always changes this
--     comparison, regardless of how many times the channel reconnects
--     afterward.
--   * hooks_disabled_env / cmux_hook_bin_env -- the exact
--     CMUX_CLAUDE_HOOKS_DISABLED / CMUX_CLAUDE_HOOK_CMUX_BIN values
--     this launch's environment carried (``cmux_surfaces
--     ._managed_launch_env``). ``cmux_hook_bin_env`` is legitimately
--     NULL -- the bundled cmux binary was not resolvable, so every
--     installed hook's own ``PATH`` fallback (packet 5) resolves it
--     instead -- but ``hooks_disabled_env`` must always read exactly
--     "1" for a managed launch; anything else means this was not
--     actually a managed launch's own environment.
--   * launched_at -- when this launch attempt was recorded, ISO-8601.
CREATE TABLE managed_launches (
    launch_id TEXT PRIMARY KEY,
    cell_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    seat_pid INTEGER,
    -- Nullable: honestly ``NULL`` when the profile's settings.json did
    -- not exist (or was unreadable) at the moment this launch attempt
    -- read it -- never coerced to a placeholder that could spuriously
    -- equal a later real hash.
    settings_sha256 TEXT,
    hooks_disabled_env TEXT,
    cmux_hook_bin_env TEXT,
    launched_at TEXT NOT NULL
);
CREATE INDEX managed_launches_by_seat
    ON managed_launches(cell_id, session_id, generation, launched_at);
INSERT INTO schema_migrations(version, applied_at)
VALUES (78, CURRENT_TIMESTAMP);
COMMIT;

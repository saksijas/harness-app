BEGIN IMMEDIATE;
-- INFRA-319 (Sol correction b9f4bda7, packet C09): "initial workspace
-- reconciliation must positively prove the managed launch's exact
-- workspace and process incarnation."
--
-- Before these columns a ``managed_launches`` row proved only WHAT was
-- launched (its command, its env, and -- when a respawn causally
-- verified one -- its pid), never WHERE. So the guarded historical
-- reconciliation in ``seat_workspaces.reconcile_existing_seat_workspace``
-- had nothing durable to compare a live process's working directory
-- against: it took the cwd it was currently OBSERVING on the candidate
-- it was being asked to authorize and froze that as the seat's
-- immutable workspace authority. An isolated probe with valid managed
-- bindings, no process lease, and the exact session argv therefore
-- promoted ``/tmp/foreign-unmanaged-workspace`` to authority. A bare
-- numeric pid is the same class of non-evidence: a recycled pid is a
-- different process incarnation entirely.
--
--   * launch_cwd -- the EXACT working directory this launch attempt
--     handed the surface (``cmux_surfaces._activate_lead_seat``'s own
--     ``cwd``), recorded as given. Reconciliation canonicalizes it at
--     comparison time, so a symlinked launch location that is later
--     retargeted stops matching instead of silently following the
--     link to somewhere the launch never ran.
--   * launch_pid / launch_create_time -- the process incarnation this
--     launch CAUSALLY established, when it established one: the pid
--     together with its OS creation timestamp, which is what makes the
--     pair an identity rather than a reusable integer. Both stay NULL
--     for an ordinary asynchronous ``_activate_lead_seat`` launch (no
--     live pid exists synchronously there); a reconciliation then has
--     only the launch-owned cwd to prove provenance with, and refuses
--     outright if that is absent too.
--
-- Nullable and never backfilled: a launch recorded before this
-- migration honestly proves no workspace at all, and the historical
-- reconciliation fails closed on it rather than inventing one.
ALTER TABLE managed_launches ADD COLUMN launch_cwd TEXT;
ALTER TABLE managed_launches ADD COLUMN launch_pid INTEGER;
ALTER TABLE managed_launches ADD COLUMN launch_create_time REAL;
INSERT INTO schema_migrations(version, applied_at)
VALUES (93, CURRENT_TIMESTAMP);
COMMIT;

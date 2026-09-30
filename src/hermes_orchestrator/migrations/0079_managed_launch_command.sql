BEGIN IMMEDIATE;
-- INFRA-291 (reviewer correction 5c86b7d6, packet 3): "the respawn
-- must actually carry the managed environment; launch-time evidence
-- bound to the process." Before this column, a launch record's
-- hooks_disabled_env/cmux_hook_bin_env could be recorded correctly
-- while the actual command handed to the surface never carried them
-- at all -- reproduced live: restart-stalled-lead built
-- ``_managed_launch_env`` only inside its POST-respawn recorder and
-- recorded it without ever applying it to the respawned command, so
-- ``hooks_disabled_env='1'`` was durably recorded for a launch whose
-- real, causally-verified process was still running the OLD plain
-- ``claude --resume <session>`` command with no managed environment
-- at all.
--
-- command is the EXACT command text this launch attempt actually sent
-- to the surface (``cmux.CmuxControlPort.create_workspace``'s
-- ``command``, or ``respawn_surface``'s own argument for a respawn) --
-- captured from the SAME pre-respawn evidence snapshot that produced
-- settings_sha256/hooks_disabled_env/cmux_hook_bin_env, never
-- regenerated afterward. hook_adoption.observe_hook_adoption cross-
-- checks the recorded env values are actually SUBSTRINGS of this exact
-- command text -- never trusting the separate env columns alone --
-- so a launch whose recorded env and actual sent command have drifted
-- apart (exactly the reviewer's reproduction) can never read back
-- adopted.
ALTER TABLE managed_launches ADD COLUMN command TEXT;
INSERT INTO schema_migrations(version, applied_at)
VALUES (79, CURRENT_TIMESTAMP);
COMMIT;

# INFRA-488 candidate notes: already fixed by INFRA-475

## Finding

INFRA-488 reports the 2026-09-22 incident where `restore-channel` refused
`incumbent_location_unproven` for the PR2 seat (pid 96685, cwd
`/Users/josystem/Work/jo-loans-pr2-reboot`, the project's own main
checkout) while `channel-reconnect`, run immediately after on the same
project and session, granted and recorded the same pid with
`seat_pid_evidence: "process_scan:--resume <session> cwd=..."`.

That is the **same incident** INFRA-475 ("restore-channel: one command,
no un-clearable proofs", merged 4af8d974, #419) was built to fix.
`docs/infra-475-candidate-notes.md`'s "Deleted and merged" section lists,
among the deleted refusals: "the four `incumbent_*` location, executable,
and create-time proofs". Its "Tests" section names as a new
production-shaped case: "closed registration with a live seat on the same
boot and a changed sidecar (the 09-22 incident)". Its own commit message
says the redesign "find[s] the seat by session in cmux's process
accounting (the binding follows a re-minted surface)... the incumbent
location/executable... checks... are deleted."

## Verified against the current tree

`src/hermes_orchestrator/channel_restore.py` (the module `restore-channel`
and `rehome-lead` both call, via `cli.py::_restore_channel`) has **zero**
references to `durable_lead_cwds`, `process_leases`, or
`workspace_authorities` (`grep -n "process_leases\|durable_lead_cwds\|
workspace_authorit" src/hermes_orchestrator/channel_restore.py` returns
nothing). The incumbent proof is now:

1. `RestoreChannel._live_root` -- `default_root_probe` ->
   `process_identity.live_claude_root`, which proves the incumbent purely
   by `names_seat_session(argv, session_id)`: an argv-boundary match on
   `--resume <session>` (or `--session-id <session>`), **never a cwd
   check**. This is exactly the "session's own process, wherever it runs"
   evidence `channel-reconnect` uses for its primary match.
2. `RestoreChannel._live_surface` -- finds the cmux surface owning that
   pid through cmux's own process-tree accounting (`workspace_processes`),
   also independent of cwd. INFRA-475 security critique B1 added
   `seat_nested` / `surface_held` refusals here, neither of which is a
   location check.

So a seat whose cwd is the project's main checkout restores exactly like
one whose cwd is an issue worktree -- the "durable lead location" list
that caused `incumbent_location_unproven` is gone from this path. There
is no second, weaker list-based check left for `restore-channel` to fall
back on.

Note (recorded in `docs/infra-475-candidate-notes.md`, "Decisions for the
operator" #3, and confirmed unchanged here): `channel-reconnect`
(`ChannelReconnect._recover_live_seat` /
`ChannelReconnect._scanned_seat_matches` in `channel_reconnect.py`) and
`recover-channel` (`channel_recovery.py`, `RecoverManagedChannel`) still
consult `durable_lead_cwds` / `active_seat_workspace_authorities` and
still carry a location predicate -- they are simply more lenient in
practice because a single reconcilable candidate gets its workspace
authority dynamically reconciled to wherever it actually runs
(`reconcile_existing_seat_workspace`). That is out of INFRA-488's stated
scope, which is specifically `restore-channel`'s refusal; INFRA-475's own
notes already recommend a follow-up to retire `recover-channel` in favor
of `restore-channel`.

## Fix shape requested vs. found

The task asked to make `restore-channel` reuse the same incumbent-proof
function `channel-reconnect` uses, deleting the second list-based check.
INFRA-475 already did the equivalent (and arguably stronger) thing: it
deleted `restore-channel`'s list-based check outright and replaced it with
a session-id process scan (the same primitive `channel-reconnect`'s own
scan is built on, `process_identity.names_seat_session` /
`scan_claude_roots` / `live_claude_root`) plus cmux surface-tree ownership,
rather than literally importing `channel-reconnect`'s method. No
`durable_lead_cwds`-based check remains in `restore-channel` to unify.

## Action taken

No production code change. Added one regression test,
`test_incumbent_running_from_the_project_root_restores` in
`tests/test_channel_restore.py`, that reproduces the issue's exact
scenario through the real `restore-channel` entry point (the `Fixture`
wraps the production `RestoreChannel` class with the same collaborators
`cli.py::_restore_channel` wires, and a fake process scan -- the
established pattern this file already uses for every other
`restore-channel` behavior, including the pre-existing
`seat-cwd-outside-lead-locations` case in
`test_states_the_old_proofs_refused_now_restore`):

- the incumbent's live process has cwd `fx.shape.cwd` -- the project's
  own main checkout, e.g. `/Users/josystem/Work/jo-loans-pr2-harness` for
  the PR2 shape -- and argv `claude --resume <session> --permission-mode
  x` (`fx.seat_argv()`), matching the incident's `claude --resume
  7bb63f58-... --permission-mode bypassPermissions`;
- the only durable-lead-location evidence left in the db
  (`fx.replace_process_lease_with_fable_worktree`) names a *different*
  issue's worktree, never the project root, reproducing the incident's
  "not one of this cell/session's durable lead locations [...19
  worktrees...]" detail;
- the run is asserted to restore in one command
  (`_assert_one_command_restored`): one respawn, an active registration
  equal to the verified one, zero `channel_restore.refused` /
  `lead_restart.refused` events.

The `fx` fixture is parametrized over both live shapes (`AGENT`, `PR2`),
so the new test runs for both.

## Tests

`uv run pytest tests/test_channel_restore.py -q` -- 169 passed (167
pre-existing + 2 new instances of the added test, one per shape), 4
warnings (pre-existing tmp-dir cleanup noise on macOS, unrelated to this
change).

`uv run ruff check tests/test_channel_restore.py` -- all checks passed.

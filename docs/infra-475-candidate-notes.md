# INFRA-475 candidate notes: restore-channel is one command

The check-by-check evidence is in `docs/infra-475-diagnosis.md`.

## What the one command does now

`hermes-orchestrator restore-channel --project P --session S` (and
`rehome-lead`, which shares the path):

1. Looks up the active lead binding for the project and session.
   - If there is none, the refusal names `restore-channel` for the project's
     active session, or `rotate-lead --cell C`.
   - If the channel registration is already active, it reports
     `already_active` and exits 0. The goal state is not a refusal.
2. **Finds the seat by session.** It resolves the live `claude` root for `S`,
   then finds the cmux surface whose process tree contains that pid. It searches
   cmux's own process accounting, starting at the bound workspace and then every
   live workspace. A workspace cmux no longer has is skipped. When cmux has
   re-minted the UUIDs, the binding follows the live surface through the new
   `CmuxSurfaceBindings.follow_live_surface`, journaled as
   `cmux_binding.surface_followed`. The generation and session do not change.
   Two checks keep this from ever reaching another seat (security critique
   B1):
   - a root with a `claude` ancestor that is not the same session's own shim
     is a child or tool call, never a seat, and refuses `seat_nested`;
   - `follow_live_surface` refuses a surface another active binding holds
     (the Coordinator, another lead, a Builder seat) as `CmuxSurfaceHeld`,
     which restore reports as `surface_held`.
3. **Composes the command from durable state.** It takes the session's newest
   `managed_launches` command, preferring the active generation, and then:
   - resolves its `claude` (bare, absolute, or through the route wrapper);
   - normalizes the channel entry to `server:harness-control` (INFRA-394);
   - rewrites `--mcp-config` to the canonical path.

   The state dir and profile of a route-wrapper launch must still match; a
   different profile would mean a different account (INFRA-406). Nothing cmux
   stores for the surface is read.
4. **Relaunches under the existing restart claim** (`RestartStalledLead`):
   - It keeps the atomic no-active-children claim. The new
     `require_stalled=None` mode means the stall detector is not consulted.
   - It re-checks that the binding has not moved.
   - It re-captures the cell's trust anchor when the current one does not
     describe exactly this launch. The capture is for the active runtime's
     entry and this argv, with the code-owned `APPROVED_PROMPT_PATTERN`, and is
     journaled as `channel_restore.anchor_recaptured`. It re-captures only a
     sidecar that lies under the checkout root of the DB's active
     `runtime_activations` row; anything else refuses `runtime_entry_unusable`
     naming `runtime-activate`. The old anchor is retired and the new one
     captured in one transaction.
   - It regenerates the config and proves it field by field.
   - It proves the INFRA-394 pair: the config's sole server key must be the name
     the command loads.
   - It respawns in the live surface.
5. **Verifies.** Verification is unchanged:
   - a new registration whose `seat_pid` is the relaunched root;
   - the code-owned dialog gate confirms for the relaunched process, and
     readiness is now "a new root for the session that cmux attributes to the
     relaunched surface";
   - `sidecar_unique` holds.

Every refusal carries `clear`. It is shown in the human output as
`Clear with: …` and in `--json` as `clear`, and it is journaled as
`channel_restore.refused`. Pre-claim refusals were never journaled before, which
is why the operator's refusals 1-4 could not be counted.

## Deleted and merged

- **Deleted:** `no_reboot_boundary` and the replacement-ordering proof;
  `no_prior_registration`; `prior_registration_open`;
  `cell_authority_mismatch`; `no_trust_anchor`; `anchor_*`; the four
  `incumbent_*` location, executable, and create-time proofs; workspace-authority
  reconcile and succession; `sidecar_present`; `package_authority_missing`;
  `executable_mismatch` against the anchor; `trust_confirm_unavailable`; the
  pre-claim and in-claim `cmux top --workspace <stored uuid>` reads; the full
  plan re-measure under the claim; and `seat_is_stalled` for restore.
- **Dead code removed:** `seat_workspaces.succeed_seat_workspace_authority`
  and `lead_rehome.former_assignment_workspace`, which had no other callers.
- **Mislabel fixed:** a refusal from the composer is now raised under its own
  reason, instead of `lead_restart`'s "cmux has no stored resume command".

## Kept

- The children claim and restart lease.
- `system_held`.
- `managed_env_unavailable`.
- Config regeneration and `config_matches`.
- The INFRA-394 config/command pair (its test is green).
- `sidecar_unique`.
- The hub's sidecar registration checks: capability, and direct-parent seat
  ownership (the parent's session and its argv against the anchor template).
  These are untouched; the INFRA-430 hub tests are green. The hub does not
  check the sidecar's content: nothing hashes the entry at registration.

## The ticket's premise

Refusals 1-5 are real, and all of them are gone. The comment's sixth,
`resume_command_missing` "cmux has no stored resume command", was **not**
about cmux. `restore-channel` never read cmux's resume binding. The live journal
shows `channel_restore.anchor_rebind_refused` one millisecond earlier: the new
runtime's sidecar content differed from the anchored one. That was the anchor
carry-forward refusing, reported through `lead_restart`'s fixed wording. The
redesign therefore did not need to stop depending on a cmux-stored command,
because it never did. The comment's requirement still holds by construction.

## Decisions for the operator

1. **The anchor is advisory.** Running `restore-channel` re-captures the anchor
   for the active runtime's own sidecar and this launch argv, with the approved
   prompt pattern. The dialog is then auto-confirmed. This is the ticket's
   stated intent. The trade: a sidecar `dist` changed on disk under the active
   runtime path would be trusted on the next restore rather than refused.
   Accepted by the operator after the security critique. The runtime tree is
   **not** immutable: it is ordinary user-owned files (directories 0755,
   files 0644), as is `runtimes/ACTIVE`. The anchor was never a boundary
   against that writer, because the same uid can rewrite the runtime's Python,
   which performs the anchor check itself. What the anchor gave was drift
   detection. The cheap part is kept: the sidecar must lie inside the DB's
   active runtime generation. Follow-up issue to file: "detect accidental
   sidecar drift by activation-time hashes" (record the built sidecar's
   digests at activation and compare them before a re-capture; possibly make
   the artifact read-only). It touches activation, so it is out of this
   change.
2. **`seat_not_alive` and `seat_outside_cmux` still refuse.** The ticket's one
   precondition is a live session, and relaunching a dead session with no known
   surface is a seating decision (`rotate-lead`), not a channel restore. A
   session running outside every cmux surface needs that process quit first,
   which makes two commands. The clear names the pid with its start time,
   cwd, and command line up to the session id (never the prompt), and says to
   check them with `ps -o lstart=,command= -p <pid>` before `kill`, so an
   operator cannot kill a reused pid or their own hand launch by mistake. Recommendation: keep; the case needs a hand launch
   outside cmux to reach.
3. **`recover-channel` and `channel-reconnect` still carry the deleted
   predicates.** Examples: the location proof (2 refusals on 09-22) and
   `restored_seat_boundary` in `seat_workspaces.reconcile_existing_seat_workspace`.
   These are out of this ticket's boundary. Recommendation: file a follow-up to
   retire `recover-channel` in favour of `restore-channel`, since one command now
   covers its incident shape.

## Tests

- `tests/test_channel_restore.py`: 37 test functions. The fake cmux port now
  models workspaces, surfaces, and pids, and fails `top` for an unknown
  workspace as the CLI does. New production-shaped cases:
  - closed registration with a live seat on the same boot and a changed
    sidecar (the 09-22 incident);
  - cmux-re-minted UUIDs found by session;
  - hand `--resume` without `--mcp-config` and with an anchor that has no
    prompt;
  - eight states the old proofs refused, which now restore in one run;
  - an already-active channel is a no-op;
  - `children_active` lists the children and names `child-stop`;
  - every remaining refusal names its clearing command;
  - a binding drift under the claim.

  Each success asserts one respawn, an active registration equal to the
  verified one, and zero refusal events.
  - after the security critique: the critique's B1 probe exactly (nested
    resume in the Coordinator's surface), a hand resume in a Builder seat's
    surface, a nested resume in an unbound pane, a same-session shim that
    still restores, a sidecar outside the active generation (and no active
    generation), a failed re-capture that keeps the old anchor, and a
    malformed `providers.yaml`.
- `tests/test_lead_rehome.py` was rewritten for the new contract.
- After the critique fold (on origin/main merged): channel_restore,
  channel_trust, channel_hub, lead_restart, lead_rehome, cmux_surfaces and
  process_identity 901 passed; `test_cli.py` 777 passed and the same 2 known
  failures.
- All green: channel_restore, channel_trust, channel_hub, lead_restart,
  hook_relaunch, channel_recovery, lead_rehome, cmux_surfaces, builder_seats,
  lane_intent, lead_children, channel_reconnect, and seat_capacity (1582
  passed). In `test_cli.py`, 777 passed and 2 failed; both are known
  pre-existing failures on origin/main
  (`test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`,
  `test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`).

## Security critique (174d8cde) disposition

| Finding | Disposition | Where |
| --- | --- | --- |
| B1: restore can respawn another seat's surface (nested `claude -p --resume` in the Coordinator's surface) | Fixed with both narrow checks: `seat_nested` (root under a foreign `claude`, `process_identity.enclosing_claude`) and `surface_held` (`follow_live_surface` raises `CmuxSurfaceHeld` for a surface another active binding holds). Each clear names the process and `rotate-lead`. Regression tests reproduce the probe exactly and fail without each check; every incident-shape success test is unchanged and green. | `channel_restore._live_surface`, `cmux_surfaces.follow_live_surface` |
| B1 related decision: a top-level hand `--resume` in an unbound pane is followed | Accepted as intended by the ticket, now that a held surface refuses. | - |
| D1: the anchor is advisory | Accepted. The "immutable per activation" claim is corrected above. Added: re-capture only a sidecar under the DB's active generation, otherwise `runtime_entry_unusable` naming `runtime-activate`. Activation-time hashes and read-only files: INFRA-496 (`activation.seal_sidecar`; restore refuses `sidecar_drifted` naming `runtime-activate`; unsealed pre-INFRA-496 generations keep the path-only check). | `channel_restore._outside_active_runtime` |
| I1: `seat-cwd-outside-lead-locations` success case | Kept; B1's negative tests sit beside it. | tests |
| M1: retire then capture were two transactions | Fixed: `ChannelTrustAnchors.capture(replacing=...)` does both in one transaction; a failed capture keeps the old anchor. | `channel_trust.capture` |
| Minor: malformed `providers.yaml` crashed | Fixed: `yaml.YAMLError` is the named `executable_missing` refusal, clear "fix config/providers.yaml". | `channel_restore._route_executable` |
| M2: `seat_outside_cmux` clear said `kill <pid>` | Fixed: the clear names pid, start time, cwd, and command line (no prompt), and says to check them with `ps` before `kill`. | `channel_restore._process_label` |
| M3: route wrapper cwd no longer compared with the recorded `launch_cwd` | Recorded only. The cwd comes from the same row; it is still required to exist. | - |
| M4: notes overstated the hub's "entry" check | Corrected in "Kept": the hub checks capability and direct-parent seat ownership, not sidecar content. | this file |
| Journaling, INFRA-394 pair, deletions | Confirmed clean by the critique; no change. | - |

## Correction c230cc9a

Merged `origin/main` (no rebase); the reviewed head 63e78032 stays an
ancestor.

- **Packet 3 (merge).** `tests/test_channel_restore.py` conflicted with
  INFRA-436 (#404). `test_the_context_ceiling_tracks_the_policy_across_a_restore`
  is ported onto the new fixture and passes through the new restore path:
  the production `managed_launch_evidence` builder re-derives the current
  `policy.lead_context_ceiling_tokens` for the relaunch, and policy 0 clears
  a ceiling the stored command carried. `cli.py` wires the policy ceiling
  into `restore-channel` and `rehome-lead` (both merged from main).
- **Packet 1 (re-prove the seat under the claim).** The packet is right:
  the seat was proved once, before the claim. Now, for restore and rehome
  alike, `RestartStalledLead` is given:
  - `expected_incumbent`: its own last pre-respawn root probe must be exactly
    the planned pid; an unprovable (gone or ambiguous) or different root
    refuses the new `lead_restart` reason `seat_moved`, instead of recording
    `incumbent_unprovable` and respawning;
  - `respawn_prepare`: a fresh `workspace_processes(plan.workspace_uuid)` read
    under the claim. If it fails, the refusal is `cmux_unavailable`;
  - `before_respawn` (`_final_seat_check`, which replaces
    `_rehome_final_check`): binding drift (plus rehome custody), then
    `root_probe(session)` must return one root whose pid is
    `plan.incumbent_pid` and which the planned surface owns
    (`surface_owns_process`). Otherwise the refusal is `seat_moved`.

  Every such refusal clears with the rerun of the same command (never a
  kill or a rotation). The claim is released by `RestartStalledLead`'s
  `finally`. Tests: pane quit and replaced by the operator's claude, seat
  re-resumed in pane Q, root attributed to Q, root gone, root ambiguous,
  cmux unreadable under the claim. Each asserts zero respawns, one released
  claim, no `lead_restart.respawned`, one journaled refusal. All 12 cases
  (x2 shapes) respawned ("DID NOT RAISE") at 63e78032.
- **Packet 2 (cmux unavailable, clears).**
  - `_live_surface` still skips a workspace cmux does not know. When
    `live_workspace_uuids()` fails, or no workspace read succeeds, it refuses
    `cmux_unavailable`, clear "rerun `restore-channel …` once
    `cmux list-workspaces` answers". `seat_outside_cmux` is reserved for a
    cmux that answered and has no surface owning the pid.
  - `no_active_lead` at the CLI (project has no active lead, session never
    bound) now clears with `start-lane --project P --issue <issue>` and is
    journaled as `channel_restore.refused` (aggregate `project`).
  - `executable_missing` names the fix: the managed PATH for a bare
    `claude`; the `managed_launches` row's path (or `rotate-lead`) for an
    absolute one; `claude_executable` in the route's exact
    `config/providers.yaml` for a route wrapper.
  - `resume_command_invalid` names the session's `managed_launches` row
    and `rotate-lead --cell C`.
  All new tests fail at 63e78032 (`seat_outside_cmux` returned; bare-rerun
  clears; CLI clear `None`).
- Printed commands: `_CLI` and `restore_channel_command` now come from
  `command_names` (`CLI_LAUNCHER` / `argv`); the CLI `no_active_lead` clears
  use `command_names.render` / `argv`.
- `origin/main` moved during the correction and INFRA-465 (#413) landed
  `process_identity.guarded_kill`; `origin/main` was merged again (clean)
  and `_kill_after_check` now uses `guarded_kill` whenever the start time is
  readable (the command shown still stops at the session selector, so no
  prompt is printed); the old wording remains only for an unreadable start
  time.
- Kept intact: `seat_nested`, `surface_held`, the anchor under the active
  runtime's `checkout_root`, the single-transaction anchor capture, and the
  INFRA-394 config-key == loaded-name check.

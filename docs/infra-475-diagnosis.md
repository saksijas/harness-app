# INFRA-475 diagnosis: every check `restore-channel` runs before it acts

Base: `origin/main` af33c7f1. Evidence comes from a read-only `.backup` of the
live `state.db`, taken 2026-09-22.

## The premise, checked

The ticket is right that the proofs are stacked too deep. **One stated premise
is wrong.** The comment's "sixth refusal", `resume_command_missing`
("cmux has no stored resume command for this surface"), was not about cmux.
`restore-channel` never reads cmux's resume binding: `RestoreChannel` wires
`resume_reader=lambda _ref: self._regenerate_and_compose()`
(channel_restore.py:654). The machinery then reports every `None` from that
composer with `lead_restart`'s fixed cmux wording (lead_restart.py:1073-1079).
The live journal shows what actually happened:

```
2026-09-22T15:04:25.717 channel_restore.anchor_rebind_refused  "the content re-measured at the new
    entry path does not match the retiring anchor '29573686…'; this is a new trust decision,
    not a rotation carry-forward"   (session af455996…)
2026-09-22T15:04:25.718 lead_restart.refused  resume_command_missing  "cmux has no stored resume
    command for this surface"
```

So the sixth refusal was the trust-anchor carry-forward. The new runtime's
sidecar `dist` differed byte for byte from the anchored one, which is expected
after any runtime activation that changes the sidecar. That refusal was then
reported under a misleading label.

Pre-claim refusals (`RestoreChannelRefused` from `_measure`) are **never
journaled**. They are only printed. So the database cannot count the operator's
refusals 1-4, and their only evidence is the ticket body. Refusals the
restart machinery raises after its claim are journaled as
`lead_restart.refused`.

Journaled refusal counts (all time):

| event / reason | count | notes |
|---|---|---|
| `lead_restart.refused` `resume_command_missing` | 4 | 1 is restore-channel's mislabeled anchor refusal (09-22 15:04). The other 3 (09-14) cannot be attributed between restore-channel and restart-stalled-lead. |
| `lead_restart.refused` `children_active` | 2 | 09-22 15:01, both seats, 4 and 17 children. A real refusal. |
| `lead_restart.refused` `system_held` | 1 | 09-14 23:06, during the operator's shutdown test. A real refusal. |
| `lead_restart.refused` `no_active_lead` / `not_stalled` | 1 / 1 | restart-stalled-lead |
| `channel_restore.anchor_rebind_refused` | 1 | 09-22 15:04, see above |
| `channel.recovery_refused` `seat_not_alive` "ran outside the durable lead locations" | 2 | 09-22 22:24-22:25, both seats. This is the same location predicate restore's `incumbent_location_unproven` applies. |
| `channel.reconnect_refused` | 1 | 09-22 14:57: `channel-reconnect`, the command `sidecar_present` sends the operator to, refused as well |
| `channel_trust.refused` `anchor_present` / `canonical_path` / `prompt_evidence_pending` | 68 / 29 / 1 | dialog gate: anchors missing or pointing at an old runtime |

Current live shape (both Builders, now on replacement sessions): 2/2 active
lead bindings have a `managed_launches` command at their active generation, and
2/2 have exactly one active anchor with the approved prompt pattern.

## Check table

"Evidence" is the journaled count, or "ticket" when only the operator's report
records it. File:line references are at af33c7f1.

| # | Check (refusal code) | file:line | What it prevents | Seen? | Made redundant by | Class |
|---|---|---|---|---|---|---|
| 1 | cmux / lead-children / control-ops / profiles.yaml / `node` missing | cli.py:7869-7937 | Running without the collaborators a relaunch needs | 0 | nothing | **KEEP**. These are install faults, not seat state. Each message names the missing file or binary. |
| 2 | `no_active_lead` (binding by project+session) | cli.py:7898; channel_restore.py:1705; lead_restart.py:946 | Relaunching a session that no longer occupies a lead surface | 1 (restart-stalled) | the same check exists three times | **MERGE** into one lookup. The refusal names the project's active lead session, so the clearing command is `restore-channel` with that session. |
| 3 | `cell_authority_mismatch` | channel_restore.py:1031-1051, 1713 | A cell whose session moved (rotation) being relaunched on its old session | 0 | #2: the active binding names the session | **MERGE** into #2. The active binding is the single identity read, and the cell row is no longer re-read. |
| 4 | `trust_confirm_unavailable` | channel_restore.py:1927 | A constructor with no dialog gate | 0 (the CLI always composes one) | unreachable from the CLI | **DELETE**. A missing confirmer only skips the watch. |
| 5 | `workspace_processes(binding.workspace_uuid)` before measuring | channel_restore.py:1934-1939 | Nothing: this is evidence gathering | ticket #1 | n/a | **DELETE**. After a cmux restore the stored UUID no longer exists, `cmux top --workspace` fails, and the CmuxError escapes with no refusal code at all. Replaced by resolving the surface by session. |
| 6 | `channel_active` | channel_restore.py:1722 | Killing a working channel | 0 | n/a | **KEEP the condition, not the refusal**. The desired end state already holds, so it now returns success (`already_active`, exit 0). |
| 7 | `no_prior_registration` | channel_restore.py:1298 | Nothing: a seat that never registered needs the same relaunch | 0 | n/a | **DELETE** |
| 8 | `prior_registration_open` (row not durably closed) | channel_restore.py:1304 | Relaunching over an orphaned `active` row | 0 | #6 via `channel_registration_status`, which is the hub's own authoritative reader (orphaned rows read as not active) | **MERGE** into #6 |
| 9 | `no_reboot_boundary` + `restored_seat_boundary` ordering | channel_restore.py:1315-1357; seat_workspaces.py:420ff | Using the relaunch where `channel-reconnect` would do | ticket #2, #3 | nothing needed: the relaunch is safe whatever caused the drop (children claim plus in-place respawn) | **DELETE** (ticket) |
| 10 | `no_trust_anchor` | channel_restore.py:1016-1029 (also 1438) | Auto-confirming the dev-channel dialog for an untrusted program | 0 (pre-claim, unjournaled) | anchor re-capture (below) | **DELETE** as a refusal |
| 11 | `anchor_identity_mismatch` (incl. `prompt_pattern IS NULL`) | channel_restore.py:1235-1246 | Same as #10 | ticket #4 | re-capture | **DELETE** as a refusal |
| 12 | `anchor_content_mismatch`, `anchor_template_mismatch` | channel_restore.py:1247-1286 | Same as #10 | 0 pre-claim; the same fact refused under the claim on 09-22 (#24) | re-capture | **DELETE** as refusals |
| 13 | process table unreadable, reported as `incumbent_unprovable` | channel_restore.py:1733-1740 | Relaunching blind | 0 | n/a | **MERGE** into "session alive" (#14) |
| 14 | `incumbent_unprovable` (no root) / `incumbent_ambiguous` (two roots) | channel_restore.py:1082-1109 | Relaunching a session that is not running / picking one of two copies of the session | recover-channel's twin: `seat_not_alive` ×14 | n/a | **KEEP** "session alive and unique" (the ticket's one precondition). Ambiguous now names the pids to stop. Not alive names `rotate-lead`. |
| 15 | `incumbent_executable_mismatch` | channel_restore.py:1112-1116 | Nothing reachable: the relaunch runs the executable resolved from the launch command, never the incumbent's | 0 | #21 | **DELETE** |
| 16 | `incumbent_location_unproven` (+ `reconcile_existing_seat_workspace`, `former_assignment_workspace`) | channel_restore.py:1117-1205 | Relaunching a process found somewhere unexpected | recover-channel's identical predicate: 2 on 09-22 | the relaunch uses the durable launch cwd, so the incumbent's cwd decides nothing about what gets launched | **DELETE** |
| 17 | incumbent `create_time` unobservable | channel_restore.py:1206-1211 | Only fed seat-workspace-authority succession | 0 | #16 deleted | **DELETE** |
| 18 | `sidecar_present` ("use channel-reconnect") | channel_restore.py:1760-1773 | A second restart when the sidecar might reconnect by itself | 0 | the relaunch replaces seat and sidecar together; `channel-reconnect` itself refused on 09-22 | **DELETE** |
| 19 | `package_authority_missing` | channel_restore.py:1359-1386 | Only fed the frozen-identity and workspace-authority proofs; nothing launched depends on it | 0 | n/a | **DELETE**. The worker generation is still reported, best effort. |
| 20 | `no_managed_launch_command` | channel_restore.py:1388-1402 | Launching without the harness's own durable argv (the comment: never depend on cmux's stored resume) | 0; 2/2 active leads have one | n/a | **KEEP**. Relaxed from "at the active surface generation" to "the session's newest". Clearing command: `rotate-lead --cell C`. |
| 21 | `executable_mismatch` (resolved `claude` must equal the anchor's) | channel_restore.py:1799-1820, 1467-1472 | Launching a different claude than the one the operator trusted | 0 | anchor re-capture records what is launched | **DELETE** the equality; **KEEP** "resolves to an executable file" (nothing can launch otherwise) |
| 22 | `managed_launch_command_invalid`: malformed command; config path is not the canonical one; route wrapper state-dir / profile / cwd | channel_restore.py:1403-1418, 1421-1456 | Launching a different harness (state dir), a different account (profile, INFRA-406), or into a missing dir | 0 | the config path is rewritten, not refused (it is the harness's own path) | **KEEP** state-dir, profile, grammar, and cwd-exists. **MERGE** the config-path check into the INFRA-394 pair proof (#27) by rewriting `--mcp-config` to the canonical path, as the channel entry is already rewritten. |
| 23 | Rehome root unproven | channel_restore.py:1853-1866 | rehome-lead only: moving the seat to an unproven root | 0 | n/a | **KEEP** (rehome-lead's purpose). Clearing: `restore-channel` restores in place. |
| 24 | `_drift_under_claim` full re-measure; anchor carry-forward refused -> `resume_command_missing` | channel_restore.py:1537-1584, 1654-1678 | Plan/claim drift; carrying trust onto new content | **1 live (09-22 15:04)**, mislabeled | anchor re-capture; a binding-identity re-read covers real drift | **DELETE** the carry-forward refusal. **MERGE** the re-measure into a small re-read: binding id, session, generation, and surface unchanged; channel still not active. |
| 25 | `_prove_anchor` again under the claim | channel_restore.py:1585-1597 | = #11/#12 | 0 | re-capture | **DELETE** |
| 26 | Regenerate config + `config_matches` | channel_restore.py:1600-1629 | Respawning onto a config that is not this seat's identity | 0 | n/a | **KEEP** (INFRA-394) |
| 27 | Config key vs `server:<name>` the command loads | channel_restore.py:1640-1650 | A seat relaunched with no control channel (691 seats) | 0 (fixed before it fired) | n/a | **KEEP** (INFRA-394). Absorbs #22's config-path check. |
| 28 | `children_active` / `restart_in_progress` | lead_restart.py:965-982 | Replacing a session under its live children; two concurrent relaunches | 2 / 0 | n/a | **KEEP** (ticket). `children_active` now lists the children and names `child-stop --session S --child C`. `restart_in_progress` clears itself at lease expiry (60 s); the refusal says so. |
| 29 | `seat_is_stalled` (`require_stalled=False` inverts the stall detector) | lead_restart.py:1017-1046 | adopt-hooks being used on a stalled seat | 0 for restore | n/a for restore: a channel-less seat often looks stalled, and the refusal sends the operator to a second command | **DELETE** for restore-channel (the stall detector is not consulted). adopt-hooks is unchanged. |
| 30 | `resume_prepare` = `cmux top --workspace <stored uuid>` -> `resume_command_unreadable` | lead_restart.py:1048-1063 via channel_restore.py:655 | nothing: an attribution read | ticket #1 | session-resolved surface | **DELETE** for restore-channel |
| 31 | `resume_command_missing` / `resume_command_invalid` on the composed command | lead_restart.py:1064-1088 | Sending an unvalidated command | 4 missing (1 mislabeled) | #22 | **MERGE**. The composer now raises its own named refusal instead of returning `None`. |
| 32 | `claim_lost` | lead_restart.py:1059, 1121, 1219, 1228 | Respawning without exclusivity | 0 | n/a | **KEEP**. Clearing: rerun. |
| 33 | `managed_env_unavailable` | lead_restart.py:1167-1194 | Respawning without the managed hooks-disabled env | 0 | n/a | **KEEP**. Names the config to fix. |
| 34 | `system_held` | lead_restart.py:1244 | Launching while the system is wound down | 1 | n/a | **KEEP**. Clearing: `system-resume --reason R`. |
| 35 | Respawn targets `binding.ref` (stored UUIDs) | lead_restart.py:1252 | n/a | ticket #1 | n/a | **Defect**. The binding is re-pointed at the live surface, found by session, before the respawn. |
| 36 | Dialog-gate readiness `_seat_process_ready` (= #14-17 plus workspace succession) and `_frozen_identity_drift` (= #3, #11-12, #19) | channel_restore.py:679-804 | Pressing Enter for a process the respawn did not produce | 0 refusals (outcome `identity_drift`) | #14 and the binding re-read | **MERGE**. Readiness is now: one live root for the session, not the incumbent, owned by the target surface. The guard is: binding and anchor unchanged. |
| 37 | `sidecar_unique` after verification (exit 4) | channel_restore.py:1974-1989 | Declaring success with a stray or foreign sidecar | 0 | n/a | **KEEP** |
| 38 | Hub registration: capability, `seat_process_proof` (direct parent + anchor template), entry | channel_hub.py:443-512, 3012-3069 | A wrong-session sidecar registering | n/a | n/a | **KEEP**, unchanged (the boundary; out of scope). The re-captured anchor's template is the exact argv the relaunch sends, so the relaunched seat's own sidecar proves. |

## Refusals that leave an operator with no single command (step 2)

Each of these is a defect under this ticket:

- `no_reboot_boundary` (#9)
- `no_prior_registration` and `prior_registration_open` (#7, #8)
- `cell_authority_mismatch` (#3)
- `incumbent_executable_mismatch`, `incumbent_location_unproven`, and `incumbent_unprovable` on a missing create time (#15-17)
- `no_trust_anchor` and `anchor_{identity,content,template}_mismatch` (#10-12, #25)
- `package_authority_missing` (#19)
- `executable_mismatch` (#21)
- the route-wrapper `managed_launch_command_invalid` against the anchor (#22)
- `trust_confirm_unavailable` (#4)
- The unhandled CmuxError from `cmux top --workspace <stale uuid>`, which has no code at all (#5), and `resume_command_unreadable` from the same read (#30)
- `resume_command_missing` masking an anchor carry-forward refusal (#24, #31)
- `sidecar_present` and `seat_is_stalled`: each names a *second* command (`channel-reconnect`, `restart-stalled-lead`), and on 09-22 `channel-reconnect` refused as well (#18, #29)

## What remains, and the one command that clears each

| Refusal | Clearing command |
|---|---|
| `no_active_lead` | `restore-channel --project P --session <the active session printed>` |
| `seat_ambiguous` | `kill <pid>` for the extra copies named, then rerun |
| `seat_not_alive` (no live claude process resumes the session) | `rotate-lead --cell C` |
| `seat_outside_cmux` (the session's process is in no cmux surface) | `kill <pid>`, then `rotate-lead --cell C` |
| `no_managed_launch_command`, `managed_launch_command_invalid` | `rotate-lead --cell C` (the seat was never launched by the harness in a relaunchable shape) |
| `executable_missing` | fix `config/providers.yaml` `claude_executable` or install `claude`, then rerun |
| `children_active` | `child-stop --session S --child C` for each listed child (or wait for them), then rerun |
| `restart_in_progress` / `claim_lost` | rerun after the named expiry (at most 60 s) |
| `managed_env_unavailable` | fix the named `config/cmux.yaml` cli path or profile binding, then rerun |
| `system_held` | `system-resume --reason R`, then rerun |
| config regeneration / INFRA-394 pair failure | rerun after `runtime-activate` (the active runtime's sidecar entry is what is generated) |

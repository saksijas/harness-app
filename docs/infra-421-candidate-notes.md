# INFRA-421 candidate notes — lost lead binding self-heal + pane-independent Coordinator instructions

Status: DIAGNOSIS committed first; the build sections are filled in as they land.
File:line references are against main `b65c5b0e`.

## 1. Incident timeline (read-only evidence, live state, 2026-09-21 UTC)

Cell `fcf9f909-…` (project `agent-orchestration`, role `lead`, lane `development`, profile `max-a`,
session `dd1dd2b4-…`). Source: `cmux_surface_bindings`, `events` (`aggregate_type='cmux_binding'`),
`channel_registrations`, `control_operations`, `lead_intake_deliveries` — typed columns only.

| time | evidence |
| --- | --- |
| 09-17 21:35 | gen 2 `bound` (takeover), workspace `1427425A`, surface `8DE1478A`; sidecar registered at generation 2 |
| 02:15:33 | `daemon.started` (runtime activation `58ece7c8`); hub closes the gen-2 registration `hub_lost` |
| 02:16:00 | startup reconcile: `cmux_binding.replaced` gen 2 -> `stale`, reason `surface_missing`; gen 3 `bound` in a NEW workspace `168A4ECA` (a second `claude --resume` of the same session) |
| 02:16:02 | `channel_trust.refused`, `first_failure=canonical_path` (anchor `3d21a145` names an older runtime checkout) |
| 02:16:18 | gen 3 -> `lost`, reason `channel_trust_unconfirmed`; the new workspace is closed; `channel.blocked` receipt published |
| 02:54:13 | gen 4 `bound` (operator re-seat; workspace `952D1C88`); registration at generation 4 03:53–03:59 (`disconnected`) |
| 04:42:09 | `daemon.started` again (activation `954a1d49`) |
| 04:42:23 | reconcile: gen 4 -> `stale` (`surface_missing`), gen 5 `bound` in new workspace `531A7CFF` |
| 04:42:25 | `channel.rebind_refused` (anchor has no bound `prompt_pattern`), `channel_trust.refused` `canonical_path` |
| 04:42:37 | gen 5 -> `lost` (`channel_trust_unconfirmed`), workspace closed |
| 04:42 – 18:11 | **13 h 29 m with no active lead binding.** The session's hooks keep firing the whole time (`lead_child.stop_ignored` for `dd1dd2b4`, `lead_input.received` x85) — the process was alive. Zero `lead_intake.*` events. `control_operations` left `published` and never offered: `children.refill` x69, `children.completed` x10, `review.settled` x6, `merge.activated` x5, `lead_input.received` x10. One `channel.reconnect_refused` (18:08, `IDENTITY_DRIFT`: "no active lead cmux surface binding … names session") |
| 18:11:19 | `rehome-lead` -> gen 6 `bound`, NEW session `69fde359` (relaunch) |

So the alternation is not a flapping detector. Each `stale`/`lost` PAIR is one startup reconcile pass:
the predecessor goes `stale` (`replace`), the successor it launched goes `lost` 15–19 s later when
channel trust cannot be confirmed.

## 2. Diagnosis

### (a) What marks a lead binding `stale` / `lost`

* Transition table: `cmux_surfaces.py:119-125` (`stale` only from `active`; `lost` from `active`/`residual`;
  **nothing leads out of `lost`**, and `active` is only reachable from `residual`).
* `CmuxSurfaceReconciler.reconcile` (`cmux_surfaces.py:2202`) runs at daemon start. For each active
  binding it asks `port.surface_alive(binding.ref)` — the EXACT workspace+surface UUID pair
  (`:2234`). Missing -> `_reconcile_lead` (`:2350`), which builds the channel launch config
  (`ChannelLauncher.generate`, `channel_hub.py:847` — this REWRITES the session's channel config at the
  successor generation and re-issues its capability file), calls `_activate_lead_seat` with
  `replacing=…, replace_reason="surface_missing"` (`:2469`; predecessor -> `stale`, successor `active` in a
  new workspace running `claude --resume <same session>`), then requires a confirmed channel-trust
  verdict (`:2509-2518`). Unconfirmed -> the new workspace is closed and the successor is `mark_lost`
  `channel_trust_unconfirmed` (`:2556-2563`) with one `channel.blocked` receipt (`:2570`).
* The reconciler never asks whether the session is ALREADY alive before relaunching it. Its only
  liveness-aware step, `_restore_relaunched_trusted_leads` (`:2301`), handles a different shape: same
  SURFACE uuid under a re-minted WORKSPACE uuid, and only with a fully proven trust anchor
  (`restorable_relaunched_leads`, `:1414`, requires `prompt_pattern IS NOT NULL` and
  `a.surface_uuid = b.surface_uuid`). In the incident the anchor was unproven and the surface uuid was
  gone, so it matched nothing.
* `CmuxDeadLeadSweep` (`:3274`) is not involved: it only condemns an ACTIVE binding whose surface and
  process are both gone.
* `lost -> active` without a relaunch today: **none.** `restore_lead` (`:1642`) refuses anything but
  `stale`/`active` and refuses surface drift; `rebind_surface` (`:775`) refuses a non-active binding and a
  workspace change; `rehome-lead` / `rotate-lead` / `restore-channel` all relaunch.

### (b) Existing non-destructive adoption proof

`builder_seats.PriorBuilderSeats.discover` (`builder_seats.py:251`) is the existing, proven "find the
live pane that holds this lead's session" read (INFRA-303): a live workspace titled exactly
`"<project> lead"`, resolving to exactly ONE surface, whose cmux-stored resume command names the
session (`session_id_from_resume_command`, `:75`), with exactly one live `claude` process root for that
session (`process_identity.scan_claude_roots`) and the identity the surviving sidecar's own channel
config carries (`read_managed_channel_identity`, `:163`). Outcomes are a closed set
(`live`/`absent`/`ambiguous`/`unknown`). It is pure read. `cells._adopt_prior_seat` (`cells.py:4422`) uses it
only after a DATABASE reset (no cell exists); nothing uses it for a cell that still exists with a
lost binding. `CmuxSurfaceBindings.bind_lead` (`cmux_surfaces.py:653`) mints the next generation for a
cell with no active lead. Those two together are the whole rebind; no new heuristic is needed.

Searched and rejected: `restore_lead` (surface must be unchanged), `rebind_surface` (active + same
workspace only), `channel_restore`/`restore-channel` (respawns), `seat_workspaces` (respawn-based),
`orchestrator_workspace.correlate_surface`/`PsProcessLineage` (Coordinator pane role proof by title +
lineage; usable but `PriorBuilderSeats` is already the lead-shaped instance of the same idea),
INFRA-395 `adopt-binding` (not on main; Coordinator workspace only).

Limit, stated plainly: I could not run cmux, so "after an app restart the pane keeps its title and
stored resume command under new UUIDs" is taken from the incident report, not re-measured. If cmux
does not preserve either, discovery answers `absent` and the cell gets the decision instead of a
rebind — the fallback is the honest path, never a guess.

The rebind restores the ADDRESS (pane) only. The channel registration follows through existing
paths: the sidecar re-registers by itself when its launch generation matches, otherwise
`recover-channel` (`channel_recovery.py`) — which today refuses `no_active_lead` for exactly this cell
— becomes runnable again. Trust-anchor repair (`canonical_path`) is a separate, already-known blocker.

### (c) Delivery paths that drop while the binding is lost

* Pane announce `LeadIntakeTransport.deliver` (`lead_intake.py:215`): `IntakeRefused("no active seat
  binding exists for this cell")`; the router swallows it per tick. Same in `ManualIntakeSignal.send`
  (`:1522`).
* Channel push: the hub refuses the sidecar's registration — `_validate_identity`
  (`channel_hub.py:2732`) "no active or staged seat binding for this session", journaled as
  `channel.reconnect_refused` `IDENTITY_DRIFT`.
* **Stop-hook offer (pull): ALSO dead.** `LeadIntakePoll._acquire` (`lead_intake.py:1126-1131`, INFRA-278)
  refuses every claim while the (cell, session) has no ACTIVE `channel_registrations` row, and that
  row cannot exist without an active binding. The hook prints `no_offer=channel_not_registered` on
  stderr only. This is why 100 actionable packets sat `published` for 13 hours although the lead
  reached a Stop boundary hundreds of times.
* Visible today: only the raw binding row and the one `channel.blocked` receipt (itself undeliverable).
  `status`, `roles status`, `wake-deliver-administrative --list-pending` say nothing about it.

### (d) Inbox

Durable + acknowledged + session-addressed already exists: a `control_operations` row is offered at the
Stop boundary (`next_offer`, `lead_intake.py:623`), fetched with `intake-fetch`, acked with
`intake-ack --offer` / `hermes_acknowledge_intake`. There is NO command by which a Coordinator can
enqueue free text for a lead: `CONTROL_KINDS` (`control_operations.py:30`) has no instruction kind and
the CLI has no publisher (searched `add_parser` for instruct/control/notify/message; `hermes-command`
intents). INFRA-395 (`origin/prep/infra-395-coordinator`) adds the reverse direction only
(`pending_instructions`/`fetch_instruction`/`instruction_disposition` for the Coordinator's own inbox).
`RequesterRef` (INFRA-410) IS on main, at `hermes_tools.py:64` — a bounded printable token type for the MCP boundary, not a packet field (an earlier round's claim that it was absent was wrong). `lead-instruct` records its own fixed `{"role": "coordinator", "via": "lead-instruct"}` in the packet result instead, because a local CLI verb has no caller identity to bind (§9 M2).

## 3. Contract (what was built)

Four commits of source, one of tests, one safety correction. No new table and
no new migration: every row this feature writes is a `cmux_surface_bindings`
generation, an `operator_decisions` request, or a `control_operations` packet
that already existed.

### (a) `lead_binding_heal.lost_lead_bindings(database)` — one pure read

Every live cell (`project_cells.state = 'active'` with a `session_id`) that has NO
`active` and NO `residual` `role='lead'` binding — **whatever state and whatever
session its newest binding names**. The newest binding itself is read through
`role_reconcile.lead_surface_binding` (`role_reconcile.py:268-293`), the rule
main's own drift chain already used, so the heal and the drift report cannot
disagree. Both the maintenance tick and `status` render this one read, so what
an agent sees is exactly what the daemon acts on. The `residual` exclusion
matters: a rotation's staged replacement seat is a residual binding, so a cell a
rotation is already replacing is never a heal candidate. The `LostLeadBinding`'s
`session_id`/`profile_alias` come from the CELL, never from the dead binding, so
a rebind targets the seat that is actually running.

**Corrected in a3492c1f (packet 2).** The first version of this read required
the newest binding to be `lost`/`stale` AND to name the cell's own session, and
that rule could not see the live incident this issue was prioritised for: cell
`fcf9f909` is `active` on session `dd1dd2b4` while its newest lead binding,
generation 6, is `closed` naming session `69fde359` (gone) over older
`lost`/`stale` generations naming `dd1dd2b4`. On the live rows the old read
returns 0 rows and the new one returns exactly that cell. It was also a SECOND
detector disagreeing with main's: `role_reconcile` reported the same cell
`surface_stale` all along.

### (b) `LeadBindingHeal.tick()` — one bounded attempt per cell per tick

Wired into the daemon maintenance pass in `cli._run_daemon`, AFTER
`CmuxDeadLeadSweep` (a dead lead is retired, never rebound) and under
`suppress(Exception)` like every other cmux step. For each lost binding:

1. `PriorBuilderSeats.discover(project_key)` (INFRA-303, pure read) →
   layer 1: exactly ONE discovered pane naming this session, `outcome == "live"`
   (exactly one live `claude` root — `ambiguous`/`absent`/`unknown` all refuse),
   and `cell_id`/`profile_alias` read from the SURVIVING SIDECAR's own managed
   channel config equal to the lost binding's. Raises → `waiting`.
2. Layer 2 (INFRA-319): `CmuxControlPort.workspace_processes` for that pane's
   workspace → `process_identity.surface_owned_pids` for that exact surface →
   `surface_owns_process` for the single live root. Unreadable → `waiting`
   (and the one decision is NOT spent); answered and not owned → the decision.
3. No pane names the session, but cmux's listing is INCONCLUSIVE (an empty
   tree, a tree missing a workspace this harness still binds, or a lead
   workspace whose surfaces are not enumerable yet) → `waiting`. A restarting
   cmux answers the listing with what it has restored so far, so only a
   COMPLETE listing can prove an absence (§9 M1).
4. Both layers pass → `CmuxSurfaceBindings.bind_lead` mints generation N+1
   `active` at that pane, carrying the lost binding's `lane_role`, and
   `record_classic` follows when the predecessor was a classic seat. One
   `cmux_binding.bound` event. No relaunch, no typing, no close, no respawn.
5. Anything else → ONE non-gating `lead_binding_lost` decision (§3c).

### (c) The one decision

Category `lead_binding_lost`, added to
`operator_decisions.NON_GATING_DECISION_CATEGORIES`, so the single predicate
every work gate shares (`GATING_PENDING_DECISION_SQL`) ignores it: the lead is
still running, and the question "relaunch it?" must never hold that lead's own
work. `request_key = "lead_binding_lost:<binding_id>"` makes it exactly one,
ever, per lost binding. That bound is on how often the QUESTION is asked,
never on healing: every tick keeps re-proving the pane, so a binding that
becomes provable later still rebinds itself. Correction a3492c1f (packet 3c):
the heal now WITHDRAWS its own question the moment it rebinds
(`LeadBindingHeal._withdraw`, `lead_binding_heal.py:408-430`, through
`OperatorDecisions.withdraw_request`, `operator_decisions.py:542-579` — exact
request key, `pending` only, non-gating categories only, recorded `rejected`
with actor `harness`), so a pending question always means the lead has NOT
healed yet; the facts still tell the operator to check `status` first. It
names `hermes-orchestrator rehome-lead --project <key> --session
<id>` and states its cost in the option's tradeoffs: it RELAUNCHES the session
and ends its in-process sub-agents.

### (d) `status` names it

`status --json` carries `lead_bindings_lost`: binding id, cell, session,
generation, state, `since`, `age_seconds`, the delivery effect, what the
self-heal will try, `clearing_command` and `clearing_command_warning`. The
human line is a `LEAD BINDING LOST: …` banner with the age and the command.

### (e) `lead-instruct` — the durable, pane-independent instruction

`hermes-orchestrator lead-instruct --project <key> [--lane development|harness]
[--text <instruction>] [--list-pending] [--json]`.

Resolves the project's live lead cell, then records ONE
`control_operations` packet of the new kind `coordinator.instruction`
addressed to that cell's current session. `result` carries `text`,
`text_sha256` and `requester`.

**What is and is not authenticated (§9 M2).** Nothing on this path
authenticates a caller: any process that can run the CLI can run this verb.
So the packet records no caller claim at all — `requester` is
`{"role": "coordinator", "via": "lead-instruct"}`, the fixed role the verb
exists for, exactly the fixed-actor default other CLI-originated commands
record. That is provenance ("this arrived through `lead-instruct`"), not
identity. Its authenticated sibling `operator.instruction` is different in
kind: its provenance is the Photon transport and the `photon_message_id` it
carries, and its fetch is authorized against the resolved consumer session.
The lead prompt therefore treats an instruction exactly like a Coordinator
pane message — work direction inside its standing contract, never authority to
override an operator security constraint, change credentials or accounts,
merge, or skip review; anything of that kind is refused, acknowledged and
reported. The text itself is bounded (8000 characters, refused whole rather
than truncated) and stored verbatim otherwise.

`dedup_key = "coordinator.instruction:<cell>:<sha256>"`, so a retried enqueue
of the same text is the same packet, never a second one — keyed on the CELL,
like the addressing itself. Pure state: no cmux, no pane, no channel.
`--list-pending` (no `--text` needed) shows what the lead has not yet
acknowledged.

**A pending instruction follows its seat (§9 M3).** The packet is addressed to
the lead SEAT, not to whichever session occupies it. A rotation — including
the `rehome-lead` this very feature's runbook names — replaces the cell's
session in place, so `ControlOperations.readdress_to_session(cell_id,
session_id)` moves every still-`published` pane-independent packet onto the
cell's current session; `LeadIntakePoll.next_offer` and `lead-instruct` both
call it. The replacement session is offered the instruction and
`--list-pending` shows it; acknowledgement stays exactly once, because it is
still ONE row and `acknowledge` still requires the exact session it now names.

`control_operations.PANE_INDEPENDENT_CONTROL_KINDS` is the one-kind frozenset
that lets `LeadIntakePoll._acquire` offer such a packet at the Stop boundary
although the session has no active `channel_registrations` row (the INFRA-278
precondition every OTHER packet keeps unchanged). The offer is PULLED by the
lead's own Stop hook, so it needs no pane and no channel — which is exactly
why it still arrives when the surface binding is lost.

`intake-fetch` renders it with the same identity rule as an assignment, and
that now includes the assignment's CHANNEL branch (correction a3492c1f packet 1,
critical): a `channel_events` row for `(HERMES_CONTROL_READY, packet, session)`
in `cli._CHANNEL_DELIVERED_STATES` makes the instruction readable with no offer
row and no `--offer` token, which is the only shape a healthy registered
channel ever produces. Both fetches now call one shared
`cli._channel_delivered_event` (`cli.py:14709-14734`). Otherwise: while
`offered`, the exact offer token is required; once `delivered`, the same session
may replay the body; a packet that is neither `published` nor `acknowledged`,
and any other session, fail closed and nothing changes. The instruction text never enters the journal (`result.text` is kept
out like every other `text`), and `intake-ack --offer` acknowledges it.

## 4. Safety review of the heal

The question the heal must answer before it writes anything is "does THIS pane
run THIS lead's session?". It answers it with two existing proofs and refuses
on anything less.

| threat | why it cannot happen |
| --- | --- |
| another project's lead pane | discovery enumerates only workspaces titled exactly `"<project> lead"` for the lost binding's OWN project, and then requires `seat.session_id == lost.session_id` — a different project's lead is a different session |
| a Reviewer seat, a Merger pane, a console | never carries the `"<project> lead"` title, and its resume command names a different session |
| the operator's own `claude --resume <same session>` | `scan_claude_roots` is argv-boundary matching over the whole process table with lineage collapsing: two UNRELATED live roots is `outcome="ambiguous"`, `live=False` → refused, decision raised. It is never resolved by preferring one |
| a session id that merely appears in some argv | only the token IMMEDIATELY after `--resume`/`--session-id`, and only when UUID-shaped, counts (`session_id_from_resume_command`); a nested/quoted echo never counts |
| a differently-profiled or differently-celled seat | `cell_id`/`profile_alias` come from the SURVIVING process's own `channels/<session>.mcp.json`, which `ChannelLauncher.generate` is the only writer of; unreadable or mismatched → refused, never minted |
| a split lead workspace | a workspace that does not resolve to exactly one surface is reported `outcome="ambiguous"` and never reaches the resume read |
| **a stale pane that kept the title and resume metadata while the session runs elsewhere** | the second layer, added by this issue: cmux's own per-surface process accounting must attribute the single live root to THAT surface (`surface_owned_pids` + `surface_owns_process`, INFRA-319). Layer 1 alone is a host-wide argv match and would have bound deliveries to a pane that runs nothing |
| two panes | `len(naming) == 1` is required before any bind; two → the decision |

**It never acts on the pane.** The only port calls anywhere on this path are
`workspace_titles`, `workspace_surface_uuids` and `workspace_processes` — three
pure reads. Nothing is typed, focused, closed, respawned or relaunched, and no
account is switched. The heal's test double raises on every other port method,
so a future edit that reaches for one fails loudly.

**It is bounded.** One attempt per cell per maintenance tick; at most one
`bind_lead` per cell; one decision per binding, ever (`request_key`), after
which the heal stops trying. A tick that proves nothing writes nothing — the
"no rebind" tests compare the whole durable write shape before and after.

**It cannot race a rotation into two active bindings.** A staged replacement is
a `residual` binding for the same cell, so `lost_lead_bindings` excludes that
cell before the heal ever looks. If the rotation stages AND promotes between
that read and the write, `bind_lead`'s own `active_lead` check refuses with
`CmuxBindingConflict`, and underneath it the unique partial index
`cmux_bindings_single_active_lead ON cmux_surface_bindings(cell_id, lane_role)
WHERE role = 'lead' AND state = 'active'` (migration `0129`) makes two active
lead bindings for one cell impossible at the storage layer. On that refusal the
heal re-reads `active_lead`: a live winner means the cell is healthy again, so
it WAITS rather than spending its one decision on a race the rotation won.

**It never gives up.** The one decision bounds how often the question is
ASKED, not healing: every tick re-proves the pane, including after the
decision was raised or answered, so a pane that becomes provable later rebinds
itself with no command at all. An INCONCLUSIVE cmux answer — a read that
raises, an empty tree, a tree missing a workspace this harness still binds, a
lead workspace whose surfaces are not enumerable yet — is a wait that consumes
no attempt, because a restarting cmux ANSWERS the listing with what it has
restored so far and an absence read from a partial listing proves nothing.
Cost of never giving up: while a binding stays lost the tick pays three cmux
reads and one process-table scan every 30 s. That is deliberate — see §9
MINOR 3.

## 5. Failure states and their clearing commands

| state | what you see | clearing command |
| --- | --- | --- |
| binding `lost`/`stale`, pane provable | nothing: the next maintenance tick rebinds it at generation N+1 | none needed |
| binding `lost`/`stale`, pane not provable | `status` → `lead_bindings_lost[…]` with `age_seconds`; one pending `lead_binding_lost` decision | `hermes-orchestrator rehome-lead --project <key> --session <id>` — **RELAUNCHES the session and ends its in-process sub-agents**; send a `lead-instruct` first telling the lead to finish or checkpoint its children |
| cmux or the process table unreadable, or the pane that names this session answering `outcome="unknown"` (e.g. `process_scan_failed`) | `status` still lists the binding; NO decision appears | none: the heal waits and re-proves every tick. Fix cmux |
| cmux restarting, answering a window tree with no lead pane in it | `status` lists the binding and ONE `lead_binding_lost` decision appears | none: an answer with no pane is a real absence and worth asking about once, and the heal withdraws that question itself as soon as the pane comes back (§10 packet 3) |
| decision raised or already answered, binding still lost | `status` lists the binding, no new decision | none needed if the pane comes back — the heal keeps re-proving it and rebinds by itself. Otherwise `rehome-lead` (the answer's own action), or leave the lead running unbound — it still receives `coordinator.instruction` packets |
| a `lead_binding_lost` decision the heal has already overtaken | nothing to do: the heal withdraws it itself on the rebind (`rejected`, actor `harness`, the answer naming the new binding). A decision left `pending` means the lead has NOT rebound |
| `lead-instruct` → `{"error": "no_live_lead"}` | the project has no active cell for that lane | start/assign the lead; its assignment is where its first instructions belong |
| `lead-instruct` → `already_queued` | the same text is already pending for that seat | `lead-instruct --project <key> --list-pending`; change the text or wait for the ack |
| `lead-instruct` → `text_too_long` | the text is over 8000 characters | shorten it; point at a file or an issue for the detail. Nothing was recorded |
| the lead never acks an instruction | `lead-instruct --project <key> --list-pending` keeps listing it | it is durable and stays pending; check that the lead reaches a Stop boundary. A session replacement does NOT strand it — it is re-addressed to the seat's new session and listed there (§9 M3) |

## 6. Runbook

1. **Deliveries to a lead went quiet.** Run `status --json` and read
   `lead_bindings_lost`. An entry with a growing `age_seconds` is the whole
   diagnosis: that lead receives no pane and no channel delivery.
2. **Tell the lead what to do, now, without touching its pane.**
   `hermes-orchestrator lead-instruct --project <key> --text '<instruction>'`.
   It is offered at the lead's next Stop boundary even with no channel and no
   binding, and the lead must acknowledge it. Confirm with `lead-instruct
   --project <key> --list-pending --json`. If you then re-home the lead, the
   instruction follows the seat onto the replacement session — it is not
   stranded, and `--list-pending` keeps showing it until the ack.
3. **Wait one maintenance tick.** If the lead's pane is still alive and
   provable, the binding returns as generation N+1 `active` by itself and
   `lead_bindings_lost` empties. Nothing was relaunched.
4. **If a `lead_binding_lost` decision appears instead**, its `facts` say why
   the pane could not be proven (no pane names the session / several do / the
   live process is not in the pane's own tree / cmux attributes nothing to it).
   Decide: approve `rehome-lead` (deliveries return; the lead's in-process
   sub-agents die), or reject and leave the lead running unbound (its children
   finish; instruct it with `lead-instruct` until you re-home it).
5. **Never** type into the pane, and never relaunch the session to deliver an
   instruction.

## 7. Deliberately NOT built

* **No automatic relaunch, ever.** `rehome-lead` is only ever *named* in a
  decision. A relaunch kills the lead's in-process sub-agents, so it stays an
  operator's choice.
* **No pane typing** as part of the heal — no adoption probe, no keystroke, no
  `deliver_intake_envelope`. The rebind is a database generation and nothing
  else.
* **No new table, no new migration, no new state machine.** The heal reuses
  `cmux_surface_bindings`' existing `bind_lead` transition,
  `operator_decisions`' existing request/answer lifecycle, and
  `control_operations`' existing offer/ack lifecycle.
* **No new liveness heuristic.** Both proof layers are existing, already-tested
  code (INFRA-303 discovery, INFRA-319 surface ownership). Nothing here matches
  on a title alone, on a PID guess or on screen content.
* **No `lost -> active` transition** was added to `cmux_surfaces`. The lost row
  stays lost as the incident's durable record; the heal mints the NEXT
  generation beside it.
* **No channel repair.** The rebind restores the ADDRESS. The sidecar
  re-registers by itself when its launch generation matches; otherwise
  `recover-channel` — which refuses `no_active_lead` for exactly this cell
  today — becomes runnable again. Trust-anchor repair (`canonical_path`) is a
  separate, already-known blocker and is NOT touched here.
* **No fix for the stale sidecar identity.** See §8.
* **No gating.** The decision holds no dispatch, no targeting, no candidate
  submit, and no ranking (proven through INFRA-402's own seams).

## 8. Interactions with neighbouring work

* **INFRA-395** (`origin/prep/infra-395-coordinator`, Coordinator as a managed
  seat) builds the OPPOSITE direction's inbox: `hermes-command
  pending_instructions` / `fetch_instruction` / `instruction_disposition`, for
  instructions TO the Coordinator. INFRA-421 builds instructions FROM the
  Coordinator TO a lead. They share no table and no command name, and
  `lead-instruct` works whether the Coordinator is managed or not. 395's
  `orchestrator-workspace adopt-binding` is the Coordinator-workspace analogue
  of this heal; when 395 lands, the two are the same idea applied to the two
  role families, and the lead side should keep its automatic tick while the
  Coordinator side stays an explicit command (its workspace is the operator's).
* **INFRA-419** (seat packet dispatch must wake the Reviewer) touches the same
  three delivery layers (channel push, Stop-hook offer, wake route) for the
  REVIEWER seat and the `seat_packets` table. It does not read or write
  `PANE_INDEPENDENT_CONTROL_KINDS` or lead bindings; the two can land in either
  order. If 419's wake route later wants a pane-independent offer of its own,
  that frozenset is the seam to extend, one kind at a time.
* **INFRA-426** (`roles status` review-lane seat view, INFRA-393 slice B) is the
  review-lane version of §3d. When it lands, its lead-lane counterpart should
  render `lost_lead_bindings()` rather than a second query, so `status` and
  `roles status` can never disagree about which bindings are lost.
* **INFRA-430** ("a lead's sidecar keeps running with a stale identity, which
  the hub refuses") and **INFRA-429** (its daemon side) are the Coordinator's
  separately filed defects for the OTHER half of the incident: after the
  binding returns, the surviving sidecar may still carry the generation and
  channel config it was launched with, and `ChannelHub._validate_identity`
  refuses its re-registration. **THIS ISSUE DOES NOT FIX THAT.** INFRA-421
  restores the pane binding (the address) and makes instructions independent of
  it; the sidecar's stale identity, its re-registration and the daemon side of
  that refusal are 429/430's. The two compose: with 421 the lead is addressable
  and instructable while 429/430 are still open, which is exactly the state the
  13-hour outage lacked.

## 9. Corrections after the independent critique (`e18037ff`)

Critique: `artifacts/agent-orchestration/infra421-critique-e18037ff.md` (verdict
FIX BEFORE REVIEW). Every finding below was re-verified here before it was fixed.

| finding | change | test |
| --- | --- | --- |
| **BLOCKER** — `test_maintenance_and_actionable_kinds_partition_the_vocabulary` failed: `coordinator.instruction` was unclassified. Verified by running it (`Extra items in the right set: 'coordinator.instruction'`). The kind lands in `LEAD_ACTIONABLE_CONTROL_KINDS` automatically (it is derived), and the test pins the literal set so every new kind is classified deliberately | classified beside its `operator.instruction` sibling, in the same class and for the same reason: it carries work direction the lead must read and acknowledge itself, never settle silently (`tests/test_control_operations.py:408-412`) | `tests/test_control_operations.py::test_maintenance_and_actionable_kinds_partition_the_vocabulary` (seen red, now green) |
| **M1** (its part (a) is SUPERSEDED by §10 packet 3: the completeness guard described here was an unbounded wait and is deleted) — one transient cmux answer burned the single heal attempt, permanently. Re-verified by reading `PriorBuilderSeats.discover` (`builder_seats.py:251-315`): an empty or partial `workspace_titles` answer is indistinguishable from "no pane", and a restarting cmux ANSWERS rather than raising. The old `_decided` early return (`lead_binding_heal.py:202` on `e18037ff`) then made the give-up permanent | (a) an inconclusive listing is a WAIT that consumes no attempt: `LeadBindingHeal._listing_incomplete` (`lead_binding_heal.py:334-380`) — a lead workspace that has not restored its surfaces, an empty tree, or a tree missing a workspace this harness still binds. Only a COMPLETE listing proves an absence. (b) the permanent give-up is DELETED: the `_decided` check moves into `_raise` (`lead_binding_heal.py:393-399`), so the bound limits journal noise and every tick keeps re-proving the pane. A binding that becomes provable later heals with no command. (c) the decision's facts name that check, so a question the heal has overtaken is rejected rather than relaunching a healthy lead | `test_a_restarting_cmux_waits_and_spends_no_attempt`, `test_a_pane_provable_later_heals_although_the_decision_was_raised` (both seen red against the unfixed module) |
| **M2** — `--requester-role` was self-asserted free text and the lead prompt said to obey it. Re-verified: the flag was `required=True` and unvalidated, recorded verbatim into `result["requester"]`; the authenticated sibling `operator.instruction` carries NO role field at all — its provenance is the Photon transport and `photon_message_id` (`remote/orchestrator_instructions.py:426-460`), which cannot be reused by a local CLI verb with no caller identity | the flag and `--requester-session` are deleted (`cli.py:1991`); the verb records the fixed role it is for, `{"role": "coordinator", "via": "lead-instruct"}` (`cli.py:14806-14815`). Both prompts reworded: `prompts/claude-lead.md:170-185` (work direction inside the standing contract, never authority to override a security constraint, change credentials or accounts, switch seats, merge, or skip review — refuse, acknowledge, report) and `prompts/hermes-orchestrator.md:32-42`. §3(e) states truthfully what is and is not authenticated | `test_an_instruction_carries_no_self_asserted_requester` (a self-asserted role is refused; seen recording `role: operator` at exit 0 before the fix) |
| **M3** — the runbook's own `lead-instruct` → `rehome-lead` sequence stranded the instruction on the OLD session, invisible to `--list-pending`. Re-verified: `rehome-lead` runs on the same `cell_id` and a rotation replaces `project_cells.session_id` in place (`cells.py:3930-3940`), while nothing re-addressed `control_operations` | `ControlOperations.readdress_to_session` (`control_operations.py:475-535`) moves still-`published` pane-independent packets onto the cell's current session, journalled as `control_operation.readdressed`; called from `LeadIntakePoll.next_offer` (`lead_intake.py:656-663`) and `lead-instruct` (`cli.py:14733-14742`). Dedup key is cell-scoped. Acknowledgement stays exactly once | `test_a_pending_instruction_follows_its_seat_across_a_replacement` (seen red: `--list-pending` showed `[]` after the replacement) |
| **MINOR 1** — `--text` was required even for `--list-pending` | `--text` defaults to `None`; missing text without `--list-pending` refuses `empty_text` naming the rule (`cli.py:1990`, `14765-14776`) | covered by the two tests above (`--list-pending` with no `--text`; `empty_text`) |
| **MINOR 2** — the instruction text was unbounded | bounded at 8000 characters and refused WHOLE (`text_too_long`), never truncated — half an instruction is worse than none. `sanitize_text` was rejected for this field: it collapses newlines and redacts, and an instruction is prose a lead reads (`cli.py:14697-14701`, `14778-14797`) | `test_an_instruction_carries_no_self_asserted_requester` |
| **MINOR 3** — the `waiting` outcomes repeat the full discovery every tick with no backoff | **not fixed, deliberately.** M1 makes this larger (a lost binding is now re-proven for ever instead of stopping at the decision), so it was measured rather than assumed: per lost binding per 30 s tick it costs `workspace_titles`, one `workspace_surface_uuids` per lead-titled workspace, a resume read, `workspace_processes` and one process-table scan. A lost binding is rare (one cell at a time) and the tick already does far more. The alternative — the `_GRAPH_BLOCKED_RECHECK_INTERVAL` guard `merger_turns` uses — would delay by up to a minute exactly the heal this issue exists to make fast, and a "stop retrying" throttle is the permanent give-up M1 just deleted. Revisit only with a measurement showing the tick is actually slowed | — |

## 10. Corrections after review (`a3492c1f`)

Reviewer report on `df2d0e89`: `.../pre/INFRA-421-delta/REPORT.md`, probes
`probe1.py` and `test_probe_n1.py` (also `test_probe_f5.py`). Every packet was
reproduced here before it was fixed, and packets 2 and 3 correct work an
earlier round of this same issue directed, so they are taken on their own
evidence. Branch merged `origin/main` first (`fe2153a2`); one commit per packet.

| packet | change (file:line) | test (seen failing first) | probe before → after |
| --- | --- | --- | --- |
| **P1 (CRITICAL)** — on the HEALTHY path a coordinator instruction could not be read until it was acknowledged: with a registered channel the hub pushes the packet as a `channel_events` row carrying no text and writes NO `lead_intake_deliveries` row, so `_fetch_coordinator_instruction`'s offer/delivered/acknowledged test refused every fetch | one shared channel-delivered predicate, `cli._channel_delivered_event` (`cli.py:14709-14734`), called by BOTH the assignment fetch (`cli.py:14827-14845`, which no longer inlines its own copy) and the instruction fetch's new channel branch (`cli.py:14918-14927` and `14946-14956`): same kind/packet/session identity, same `_CHANNEL_DELIVERED_STATES`, no `--offer` token; a `pending` (never actually sent) event, a non-`published`/`acknowledged` packet and any other session all still fail closed. Lead prompt corrected (`prompts/claude-lead.md:174-179`): no `--offer` on a channel notice, `--offer` only for an unacked Stop-boundary offer | `tests/test_lead_intake.py:4769` `test_a_channel_delivered_instruction_is_readable_before_any_ack` — first run: `intake-fetch refused …: this instruction has not been offered yet` (exit 1) | `probe1.py` P2 before: `intake-fetch: exit 1 \| … this instruction has not been offered yet`; after: `intake-fetch: exit 0`. `intake-poll` still answers `no_offer=channel_in_flight pending=1` while the channel owns the packet — correct now that the channel notice IS readable; the fallback offer still escalates after `CHANNEL_EVENT_FALLBACK_SECONDS` |
| **P2** — the heal's detector could not see the live incident, and it was a second detector disagreeing with main's. `lost_lead_bindings` required the newest lead binding to be `lost`/`stale` AND to name the cell's own session, so the live shape (cell `fcf9f909` `active` on `dd1dd2b4`; bindings gen 6 `closed` naming `69fde359`, then 5 `lost`, 4 `stale`, 3 `lost` naming `dd1dd2b4`) was invisible: no listing, no rebind, no decision, `status` silent | the rule main already had is stated once as `role_reconcile.lead_surface_binding` (`role_reconcile.py:268-293`, the active lead surface else the newest of ANY state) and `_walk_lane` (`role_reconcile.py:357-381`) now reads it too; `lost_lead_bindings` (`lead_binding_heal.py:162-228`) became "an active lead cell with no `active` and no `residual` lead binding", taking the session and profile from the CELL so a rebind targets the seat that is running | `tests/test_lead_binding_heal.py:939` `test_the_live_shape_a_newest_closed_binding_of_a_dead_session_heals` — first run: `ImportError: cannot import name 'lead_surface_binding'`, and on the live shape the old read returned `()` | live rows (read-only, `sqlite3 -readonly`, on a `.backup` copy): old SQL → **0 rows**; `lost_lead_bindings` → **1 row**: `cell=fcf9f909-b508-4203-93a6-270280e02b6c project=agent-orchestration session=dd1dd2b4-… gen=6 state=closed binding=e3fb8004c9094f1fb25e7c434be675b3 since=2026-09-21T19:08:18Z` |
| **P3** — the previous round's transient-failure fix added an UNBOUNDED wait live state triggers today: `_listing_incomplete` waited whenever ANY active/residual binding in ANY project named a workspace cmux does not list, and the live host has exactly one such row (`pr2` lead, `residual`, generation 5, workspace `EA0EB6CB-F9A7-42B9-9470-7D06482600F3`, 2026-09-18), so three ticks answered "cmux has not restored 1 workspace(s) this harness still binds" with zero decisions. Residues: a transient `process_scan_failed` still spent the one decision on tick 1, and a `pending` decision survived a successful rebind | **Reviewer's first option taken.** `_listing_incomplete` is DELETED; what remains is the original one-line rule — a failed READ is a wait (cmux unreachable, the process table unreadable, or the pane that names this session answering `outcome="unknown"`: `lead_binding_heal.py:329-341`), while an answer that disproves the pane asks its one question. Nothing cross-project, and no durable row elsewhere can hold this cell's heal. Waiting was the wrong tool anyway: `LeadBindingHeal._withdraw` (`lead_binding_heal.py:408-430`) withdraws the question on a rebind through `OperatorDecisions.withdraw_request` (`operator_decisions.py:542-579`) — exact request key, `pending` only, `NON_GATING_DECISION_CATEGORIES` only, `rejected` with actor `harness`, the reason as the answer | `tests/test_lead_binding_heal.py:982` `test_an_unrelated_residual_binding_never_blocks_this_cell` (first run: `['waiting'] != ['decision_raised']`), `:1032` `test_a_transient_process_scan_failure_waits_and_never_asks` (first run: `'decision_raised' == 'waiting'`), `:1088` `test_a_rebind_withdraws_the_question_it_already_asked` (first run: `'pending' == 'rejected'`). `test_a_restarting_cmux_waits_and_spends_no_attempt` asserted the deleted guard; it is now `test_a_restarting_cmux_asks_once_and_the_rebind_withdraws_it` (`:338`) | `test_probe_n1.py` before: ticks 1-3 `('waiting', 'cmux has not restored 1 workspace(s) this harness still binds')`, `decisions: 0`; after: tick 1 `('decision_raised', 'no live lead pane names this session')`, ticks 2-3 `decision_pending`, `decisions: 1`. `test_probe_f5.py` before: the decision was raised on tick 1; after: tick 1 `('waiting', "the pane's liveness is unreadable (process_scan_failed)")`, tick 2 `rebound`, `decisions after heal: []` |

### What earlier rounds claimed that these fixes falsify

* §3(a) described a detector keyed on the newest binding being `lost`/`stale`
  and naming the cell's own session. That detector **never saw the live
  incident** — it returned nothing for cell `fcf9f909` — and it disagreed with
  `role_reconcile`, which reported that cell stale throughout. §3(a) now
  describes the one shared rule.
* §9 M1(a) claimed an inconclusive listing is a wait that "consumes no
  attempt", via a cross-project workspace completeness test. That wait was
  unbounded and, on live rows, filed no decision at all. It is deleted; a
  transient failure is still never grounds for the decision, but now because
  only a FAILED READ waits and because a rebind withdraws the question.
* §3(c) and §5 said a heal that overtakes its own question leaves a human to
  reject it. The harness closes it itself now.
* §2(d)'s claim that `RequesterRef` is not on main was wrong (`hermes_tools.py:64`).

### Not done

* `intake-poll` still reports `no_offer=channel_in_flight` with `pending=1`
  while the channel owns an instruction. That is the INFRA-278 precondition
  working as designed and the fetch is now the readable path, so it is left
  alone rather than widened here.
* Unifying `lost_lead_bindings` with the whole `role_reconcile` chain walk
  (`_walk_lane` also requires an active `worker_bindings` row) is still
  INFRA-426; the shared piece is the surface rule, which is where the two
  disagreed.

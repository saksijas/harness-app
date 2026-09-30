# INFRA-430 — a lead's hermes-control sidecar must refuse to run with an identity that is not its own session's

Status: candidate notes (diagnosis first, then what was built). All file:line
references are against main `39904b53`.

## 1. Incident timeline (read-only evidence, 2026-09-16 .. 2026-09-21, project agent-orchestration)

Times UTC. Sources: `state.db` typed columns (`cmux_surface_bindings`,
`channel_registrations`, `managed_launches`, `control_operations`), file names and
non-secret `HERMES_CONTROL_*` fields under `channels/`, `ps` argv.

| when | fact |
| --- | --- |
| 09-16 18:25 | session `961daddf` is the lead of cell `f99b5162` at surface generation **242** (`cmux_surface_bindings` 8de78dea). Generations 243/244/245 follow within 90 minutes; 245 closes 20:42. |
| 09-16 ~18:25-18:48 | somebody (not Harness: nothing in `src/` writes an `mcpServers` map into `.claude.json`) registered a **project-scoped `hermes-control` MCP server in the profile's own Claude config**: `~/.claude-max-a/.claude.json` -> `projects["/Users/josystem/hermes-orchestrator"].mcpServers["hermes-control"]`, with a frozen copy of that moment's identity: `HERMES_CONTROL_CELL=f99b5162…`, `HERMES_CONTROL_SESSION=961daddf…`, `HERMES_CONTROL_GENERATION=242`, capability file `channels/961daddf….capability`, entry `runtimes/167f22ea…/dist/src/main.js`, node from an fnm multishell path. (Harness's own file for that session, `channels/961daddf….mcp.json`, says generation 245 and `/opt/homebrew/bin/node` — so the frozen copy was taken by hand while generation 242 was live, most likely as a "get the channel back" workaround.) |
| 09-16 19:10:44 | the hub refuses that identity for the first time and records the ONE receipt it will ever record: `control_operations` `channel.blocked`, **session_id 961daddf**, cell f99b5162, `{"refusal": "no active or staged seat binding for this session"}`, state `published` to this day. |
| 09-17 21:26 | rotation seats session `dd1dd2b4` on cell `fcf9f909` (surface generation 2). Harness launches it with `--mcp-config channels/dd1dd2b4….mcp.json`; the `--mcp-config` server wins over the same-named project-scoped one, so the channel works (registrations with seat pid 34003 through 09-21 02:15). The stale entry is latent. |
| 09-21 02:13:51 | host/cmux restart. **cmux's own surface restore** relaunches the pane with `claude --resume dd1dd2b4… --permission-mode bypassPermissions` (pid 1143, launched from `cmux-surface-resume/claude-….zsh`) — no `--mcp-config`, no Harness env. Claude Code therefore loads the only `hermes-control` it can find: the stale project-scoped entry. Its sidecar (pid 1380, child of 1143) is `runtimes/167f22ea…/main.js` presenting **cell f99b5162 / session 961daddf / generation 242**. |
| 09-21 02:15:33 | last good registration closes (`hub_lost`). From here every registration attempt from pid 1380 (every 60 s, parked cadence) is refused `no active or staged seat binding for this session` and **de-duplicated against the 09-16 receipt** — nothing is written. |
| 09-21 02:16 / 02:54 / 04:42 | restart recovery re-binds surface generations 3, 4, 5 and rewrites `channels/dd1dd2b4….mcp.json` each time (mtime 04:42 = generation 5, correct cell and session) — but the running claude process never reads that file, because it was not launched with `--mcp-config`. Channel trust sees a sidecar whose entry is not the canonical runtime (`first_failure: canonical_path`), records `channel.blocked` "CHANNEL TRUST UNCONFIRMED" for dd1dd2b4 and marks bindings 3 and 5 `lost`. (Generation 4 registered for five minutes from another claude process, seat pid 8348, then disconnected.) |
| 09-21 18:11 | a rotation stages replacement session `69fde359` (generation 6) because the seat looks dead; it closes 19:08. The real lead (pid 1143) is alive the whole time, with no channel. |

## 2. Diagnosis

### (a) How a lead's sidecar gets its identity

* The ONLY writer is `ChannelLauncher.generate` (`channel_hub.py:845-889`): it issues the
  capability (`ChannelCapabilities.issue`) and writes mode-0600
  `channels/<canonical session>.mcp.json` (`managed_channel_config_path`,
  `channel_hub.py:777-785`) whose `mcpServers.hermes-control.env` carries
  `HERMES_CONTROL_{SOCKET,PROJECT,CELL,SESSION,PROFILE,GENERATION,CAPABILITY_FILE}`.
* Callers: restart/reconcile of a lead (`cmux_surfaces.py:2393`, `_reconcile_lead`),
  first launch / rotation / respawn (`cmux_surfaces.py:5184`, `_launch`), and
  `restore-channel` (`channel_restore.py:1539`, `_regenerate_and_compose`). `adopt-hooks`
  and `rehome-lead` go through the same restart machinery. Each one then composes the
  launch with `classic_channel_command` (`cmux_surfaces.py:386-426`):
  `claude --resume <session> … --mcp-config <that path> --dangerously-load-development-channels server:hermes-control`.
* The sidecar (`channels/hermes-control/src/main.ts:117-171`) reads the env **once, at
  process start**; only the capability file is re-read per registration attempt
  (`main.ts:147-153`). Generation, cell and session are fixed for the life of the
  process. Claude Code never respawns a stdio MCP server mid-session (`main.ts:21-28`).
* The sidecar never checks that the session it was configured for is the session of the
  claude process hosting it. The hub does (`seat_process_proof`, `channel_hub.py:437-497`,
  via `process_identity.names_seat_session`, `process_identity.py:83-107`) — but only
  AFTER the binding lookup, so a wholly foreign identity is refused earlier with a
  reason that says nothing about the real seat.

### (b) How the stale identity happened — which path it was

None of the candidate Harness paths. The config file keyed by the session is CORRECT
(`channels/dd1dd2b4….mcp.json`: cell fcf9f909, session dd1dd2b4, generation 5). Resume
does not change the session id here, `classic_resume_command` is recomposed from
durable state on every launch, and the running sidecar did not "keep old values in
memory" — it was never given the right ones. What happened is two independent facts
meeting:

1. **A static copy of a per-session identity lives in the profile's `.claude.json`**
   (project-scoped `mcpServers["hermes-control"]`, frozen at cell f99b5162 / session
   961daddf / generation 242). The hermes-control identity is per session and per
   generation by construction; a static entry is therefore ALWAYS somebody else's
   identity for every session but one. Harness never writes it
   (`grep mcpServers src/` -> only the launcher's per-session file and readers), and
   never removes it: `ProfileBootstrap.ensure` (`profiles.py:1699-1745`) manages four
   keys of that same file and ignores `mcpServers`.
2. **cmux restores panes itself after a restart with a plain `claude --resume <session>`**
   (no `--mcp-config`) — the shape already recorded on 2026-09-09 in
   `channel_restore.py:1-16`. Without `--mcp-config` the project-scoped entry is the only
   `hermes-control` Claude Code sees, so the restored lead hosts a sidecar that speaks
   for a seat retired five days earlier.

With only fact 2 the seat has NO sidecar and `restore-channel` is the documented
recovery. Fact 1 turns "no sidecar" into "a sidecar that lies", which also defeats
restart recovery's trust confirmation (`canonical_path`: the live sidecar's entry is
the old runtime) and leaves the binding `lost`.

### (c) What the hub does with the mismatched identity today

* Refusal site: `_refuse_registration` (`channel_hub.py:2689-2766`). The presented
  (cell f99b5162, session 961daddf) has no active/staged lead seat ->
  `"no active or staged seat binding for this session"` (`:2733-2735`). The sibling
  reasons `"identity mismatch with the active binding"` (`:2736-2741`) and
  `"stale binding generation"` (`:2743-2762`) are the same family.
* Journaled: nothing in `events`. One `control_operations` row via
  `_record_channel_blocked` (`channel_hub.py:2818-2877`), **addressed to the PRESENTED
  session** (`session_id = 961daddf`, dedup key `channel.blocked:961daddf…`).
* The silencing: `_record_channel_blocked` `:2838-2860` returns early when the newest
  `channel.blocked` row for that session has the same refusal and no registration has
  happened since — regardless of that row's state. `ControlOperations.record_in`
  (`control_operations.py:291-345`) already keeps exactly one LIVE row per dedup key and
  republishes after an acknowledgement; the hub's extra check removes the republish.
  Live: one receipt on 09-16T19:10:44, then five days of refusals with no trace.
* The sidecar side: the reason is not in `TERMINAL_REFUSALS`
  (`hub-client.ts:74-80`), so it retries forever and logs to a stderr nobody reads.
* Surfaces: `status` (`cli.py:22836-22896`) shows no control operations at all. The
  dashboard's `ControlAttentionProvider.latest` (`dashboard_sources.py:1877-1905`) only
  shows a `channel.blocked` whose `session_id` is a live cell's exact session — 961daddf
  is nobody's session, so it is filtered out. `roles status`,
  `wake-deliver-administrative --list-pending`, `work-context` and orientation read by
  the lead's OWN session id (dd1dd2b4); the receipt is filed under 961daddf. The lead
  itself cannot be told through the channel, because the channel is what is broken.
  Confirmed: nothing anywhere says "this seat's sidecar identifies as someone else".

### (d) What repairs it without a relaunch

Nothing can. The identity is process env read once (`main.ts:117-124`); Claude Code only
hosts a stdio MCP server from its own launch configuration and never respawns it
(`main.ts:21-28`, `channel_restore.py:13-16`); there is no hub-side handshake that could
re-issue an identity to a connected peer, and building one would mean the hub handing a
seat identity to a process that just presented someone else's — the wrong direction.
`channel-reconnect` only excuses a stale GENERATION for an exact (cell, session) and does
not apply to a foreign session. The supported repair is the existing in-place relaunch of
the SAME session in the SAME surface: **`restore-channel --project <key> --session
<session>`** (children are never replaced: it refuses `children_active`). It requires the
lead's cmux surface binding to be `active`: `restore-channel` and `rehome-lead` share
`_restore_channel` (`cli.py:6446`), whose first lookup selects the `active` lead binding
for that project+session and otherwise exits `no_active_lead`, and
`RestoreChannel._measure` (`channel_restore.py:1621`) and `RestartStalledLead`
(`lead_restart.py:938`) re-gate on `bindings.active_lead(cell_id)`. `lost` is a terminal
binding state (`cmux_surfaces.py:120-125`: only `residual` may become `active`), so while
the binding is `lost` NO channel repair runs -- re-establishing the binding is INFRA-421's
scope (§6), not this candidate's. No new relaunch path is built here.

## 3. Contract (what this candidate builds)

1. **Sidecar refuses a foreign identity at start** (`channels/hermes-control/src/main.ts`,
   `src/seat-identity.ts`). Before anything else it reads its direct parent's command
   line — the same evidence and the same rule as the hub's
   `process_identity.names_seat_session`: a `claude` executable plus
   `--resume`/`--session-id <uuid>`. When the parent provably names a DIFFERENT session
   than `HERMES_CONTROL_SESSION`, it exits 1 with one stderr line naming both identities
   and the clearing commands, and never connects. When the parent names the same
   session, or names none / cannot be read (wrappers, tests, unsupported platform),
   behaviour is byte-identical to today — an unprovable identity never starves a genuine
   lead (same stance as `seat_process_proof`'s `None`).
2. **Root cause**: `ProfileBootstrap.ensure` (`profiles.py:1919-1981`) **reports** —
   and never touches — every `mcpServers["hermes-control"]` entry **that pins a session
   identity**, top level and per project, in the profile's `.claude.json`. It runs on
   every profile probe, so a frozen entry is named within seconds of appearing; removing
   it is a hand step.

   **Harness never rewrites a live profile config (lead decision, 2026-09-22).** The
   earlier candidate removed the entry (after copying it aside verbatim, §10). The
   review held that rewriting an operator-owned `.claude.json` needs an explicit
   operator yes — INFRA-430's out-of-scope list names "rewriting the MCP config
   generator", and operator decision `555a22e3` never came. NOT rewriting needs no yes,
   so detection is unchanged and nothing follows it but the report: no removal, no
   backup copy, not one byte of the file written on account of the entry. See §12.

   **Scoped to identity-carrying entries (Coordinator decision, 2026-09-21).** Verbatim:
   *"Scope 430's removal to identity-carrying entries so an identity-free entry can
   survive bootstrap. The two lanes must not fight, and this is the narrower, more
   accurate rule anyway: what makes a static MCP entry dangerous is that it pins a
   session identity, not that it is named `hermes-control`. Say so in 430's notes so the
   reason survives."*

   So the reason, recorded: **what makes a static entry dangerous is the pinned
   identity, not the name.** A frozen entry hands one seat's
   cell/session/generation to every session a plain `claude --resume` starts in that
   project, which is how a retired seat's sidecar came back to life on 09-21. An entry
   named `hermes-control` that carries **no** session identity speaks for no seat: it
   cannot impersonate anybody, so removing it would be a name-based rule doing damage
   outside its own justification — and it would put this lane in a fight with the lane
   that legitimately writes such an entry.

   **Identity, read from the code that writes it.** `ChannelLauncher.generate`
   (`channel_hub.py:848-891`) writes `<state>/channels/<session>.mcp.json` as
   `{"mcpServers": {"hermes-control": {"type": "stdio", "command": <node>, "args":
   [<sidecar entry>], "env": {HERMES_CONTROL_SOCKET, _PROJECT, _CELL, _SESSION,
   _PROFILE, _GENERATION, _CAPABILITY_FILE}}}}`. The identity the sidecar speaks with is
   `HERMES_CONTROL_SESSION` (the others are context), so that is the marker:
   `_pins_a_session` returns true when the entry's `env` holds that key, or when any
   `args` string contains it (a hand-written `env VAR=… node …` form). `profiles.py`:
   `_SESSION_IDENTITY_ENV` (`:1680`), `_pins_a_session` (`:1701`),
   `_has_pinned_channel_server` (`:1725`), `_pinned_channel_holders` (`:1750`). The
   warning says `LEFT the session-pinning mcpServers['hermes-control'] entry in <holder>
   of <path> in place; remove it by hand or through a later audited command …` and names
   only the profile alias, the key, the holder and the hand step — never a value it
   carried.
3. **The hub's refusal is addressed to the seat that can act on it** (`channel_hub.py`).
   On ANY recorded refusal the hub reads the refused peer's direct parent with the
   lineage reader the seat proof already uses (`_hosting_lead_seat`; new
   `process_identity.seat_session_named`). When that parent is a claude process naming a
   DIFFERENT session that Harness has bound as a lead (any binding state -- the live one
   was `lost`) and that session has NO active `channel_registrations` row of its own, the
   EXISTING `channel.blocked` receipt is filed **under the REAL seat** (its project, cell
   and session) instead of under the dead session the peer presented, carrying
   `presented_session`/`presented_cell_id` alongside the refusal. Nothing else is added:
   no new structure, no new dedup namespace, no new `status` key. What silenced this
   incident was the ADDRESS -- a receipt under a session nobody reads -- and the address
   is the whole fix. The receipt reaches a live lead the same way every other control
   operation does (the intake offer at its Stop boundary, `lead_intake`), and the
   dashboard's existing attention query (`dashboard_sources.py:1877-1905`) keys on the
   live cell's exact session, which is now the one on the row.

   The receipt's text names `restore-channel --project <key> --session <session>` ONLY
   when the host's newest lead binding is `active` -- that is exactly the precondition
   `_restore_channel` checks. When it is not, the receipt says so plainly instead of
   naming a command that would exit `no_active_lead` (§2d).

   The hub's same-incident early return is kept, and now compares the whole receipt
   payload rather than the refusal string alone, so an identity mismatch and an ordinary
   refusal carrying the same reason are never collapsed into one row. When the host
   cannot be proven (no claude parent, the hosting claude is not a Harness lead, or it
   already has its own registration) the receipt is addressed exactly as before.

4. **Clearing command**: `hermes-orchestrator restore-channel --project <key> --session
   <session>` (both flags are `required=True`; relaunches the same session in place with
   its own config; refuses while children are active — wait for them or use
   `lead-instruct` once INFRA-421 lands). It needs the lead binding to be `active`; a
   `lost` binding has to be re-established first (INFRA-421), and until then `status` and
   the receipt say that rather than naming a command that refuses. A relaunch is
   unavoidable (2d); no automatic relaunch is added.

## 4. Failure states and how to clear them

| state | what you see | clear it |
| --- | --- | --- |
| sidecar started under a claude process that names another session | sidecar exits 1: `hermes-control: refusing to run: configured for session A (cell C, generation G) but hosted by claude session B; …`; Claude Code shows the server failed; hub sees no registration | remove the session-pinning entry BY HAND — Harness reports it (one warning per holder on every profile probe, and `hermes-orchestrator account-switch audit-stores`, field `pinned_channel_entry`) and never rewrites a live profile config: `CLAUDE_CONFIG_DIR=<profile dir> claude mcp remove hermes-control`, run for the top-level `mcpServers` map as well as for every project entry that holds one, so `-s local` alone is not enough. An entry carrying no `HERMES_CONTROL_SESSION` is not reported, so if that is what you have, the sidecar it starts is not a stale identity. Until the entry is gone the profile is reported `bootstrap_incomplete` and is not a rotation destination. Then `hermes-orchestrator restore-channel --project <key> --session <session>` while the lead binding is `active` |
| an OLD sidecar build (no self-check) presents a foreign identity | one live `channel.blocked` receipt under the REAL seat (intake offer at its Stop boundary, dashboard attention "channel blocked"), naming both identities | same as above; the receipt is superseded by the real session's next registration |
| the lead's surface binding is not `active` | the same receipt, saying the binding is `lost`/`closed`, that `restore-channel`/`rehome-lead`/`adopt-hooks` all refuse `no_active_lead` and that `start-lane` reports `already_running` without rebinding — i.e. that **no supported command rebinds this lead** | INFRA-421 (§6) re-binds a live pane in the maintenance tick, or raises its one operator decision; until it merges the only durable way out is a lead rotation (`hermes-orchestrator rotate-lead --cell <cell>` — it seats a DIFFERENT session and needs a submitted handoff first) or an operator hand-repair; then the row above applies |
| stale generation for the right session | unchanged: `channel.blocked` under that session | unchanged: `channel-reconnect` / `restore-channel` |

## 5. Deliberately NOT built

* No hub-side identity re-issue handshake and no sidecar hot-reload (2d).
* No automatic relaunch (kills the lead's in-process children).
* No `--strict-mcp-config` in the launch command: the trust anchors match the launch
  argv token for token (`channel_trust._argv_matches_template`), so changing the command
  would invalidate every captured anchor; and it would not cover the cmux-native restore,
  which does not use Harness's command at all.
* No new table, event type, decision category or CLI command. Searched for an existing
  pattern first: `operator_decisions` non-gating categories (INFRA-402,
  `operator_decisions.py:65-75`) need an issue, options and a recommendation — a
  decision, not a finding; `control_operations` `channel.blocked` is already THE pattern
  for channel refusals, already on the dashboard, already superseded by a registration,
  and its recorder already has "one live row, republish after ack" semantics.
* cmux's own restore command is not ours to change.

## 6. Interactions

* **INFRA-421** (not merged; `origin/feature/infra-421` adds `lead_binding_heal.py`,
  `lost_lead_bindings()` in `status`, `lead-instruct`): complementary, and it owns the
  half this candidate deliberately does not build. 421 heals the `lost` BINDING of a live
  lead (`bind_lead` mints the next generation at a twice-proven pane) or raises one
  non-gating decision; only then can `restore-channel` run at all. This candidate touches
  no binding state and adds no `status` key, so there is no conflict in intent and no
  merge conflict in `cli.py` beyond 421's own edits. After 421 rebinds, this receipt is
  what explains why the channel still does not register. `lead-instruct`'s durable inbox
  is the way to talk to a channel-less lead until `restore-channel` can run.
  Note for 421's own review: its `LostLeadBinding.clearing_command` names
  `rehome-lead --project … --session …`, which exits `no_active_lead` on a `lost`
  binding for the reasons in §2d — its self-heal is the real repair, not that command.
* **INFRA-429** (migration 0130, an index on `events(event_type, aggregate_id,
  sequence)`): no interaction — this candidate adds NO migration, table, column or
  event type, so there is no migration number to collide with.
* **INFRA-419** (not merged; `origin/feature/infra-419` adds `seat_packet_wakes.py` and
  touches `cli.py`/`runtime.py`/`administrative_wake_delivery.py`): different `cli.py`
  regions from the `status` block edited here. Its pane-signal wake path is what still
  reaches a lead whose channel is gone; this finding is the explanation such a wake
  should lead the lead to. Nothing here changes wake delivery.
* Rotation: a seat with this finding is ALIVE. A rotation that stages a replacement
  because "the seat looks dead" (09-21 18:11) should read `status` first; teaching
  rotation to consult the finding is NOT built here.

## 7. Runbook — "a lead has no channel"

1. Look at the newest live `channel.blocked` control operation for the lead's session
   (the lead sees it as an intake offer at its Stop boundary; the dashboard shows it as
   "channel blocked"). A `presented_session` on the receipt means the lead's claude
   process hosts a sidecar carrying ANOTHER seat's identity.
2. Confirm at the process table: `ps -axo pid,ppid,command | grep hermes-control` — a
   lead launched by cmux's own restore has no `--mcp-config` in its argv.
3. If the receipt says the lead's surface binding is not `active`, that has to be
   repaired first (INFRA-421); `restore-channel`, `rehome-lead` and `adopt-hooks` all
   exit `no_active_lead` until it is. **Do not reach for `start-lane`**: the receipt's
   own precondition is that the seat's `claude` process is alive, so
   `managed_claude_worker_alive` is true, `start-lane` takes its `already_running`
   branch, writes no binding and exits 0 — a repaired-looking no-op. Until INFRA-421
   merges the only durable way out is a lead rotation (`hermes-orchestrator rotate-lead
   --cell <cell>`, which seats a DIFFERENT session on a different profile and first
   requires a submitted handoff from this lead) or an operator hand-repair.
4. Otherwise wait for the lead's children to finish (or tell it to stop them), then run
   `hermes-orchestrator restore-channel --project <key> --session <session>` — both flags
   are required. Never type corrections into the pane as a substitute for the channel;
   never relaunch by hand.
5. If the receipt returns after the relaunch, a static `hermes-control` entry is still in
   the profile's `.claude.json`. Harness reports it (any profile probe logs one warning
   per holder; `hermes-orchestrator account-switch audit-stores` lists it per
   store as `pinned_channel_entry`) but never removes it — delete it by hand with
   `CLAUDE_CONFIG_DIR=<profile dir> claude mcp remove hermes-control` (top level AND
   every project entry), then repeat 4.

## 8. What changed (file:line on this branch)

* `channels/hermes-control/src/seat-identity.ts` (new) — `hostSessionFromCommand`,
  `readParentCommand` (`/bin/ps -ww -o command= -p <ppid>`), `foreignHostSession`.
* `channels/hermes-control/src/main.ts:120-137` — the refusal, before the capability is
  read or the socket opened. `PROTOCOL.md` — new subsection.
* `channels/hermes-control/test/seat-identity.test.ts` (new), `test/harness.ts`
  (`fakeClaudeHost`: a shell script literally named `claude` started with
  `--resume <session>` that runs the real `dist/src/main.js` as its direct child).
* `src/hermes_orchestrator/profiles.py` — root cause: `pinned_channel_entry_finding`
  (`:1775`, the one shared read-only diagnostic) and `_pinned_channel_finding` (`:1818`),
  reported from `ProfileBootstrap.ensure` (`:1956-1981`) as one warning plus one stderr
  line per holder (alias + key + holder + the hand step, never a value) and as
  `ensure -> False`, i.e. `bootstrap_incomplete`. Nothing writes the file on account of
  the entry.
* `src/hermes_orchestrator/account_switch.py:8103,8142,8207,8221` — `audit_stores`
  reports the same finding per store (`pinned_channel_entry`), zero writes; it is the
  existing listing that already reads these config directories.
* `src/hermes_orchestrator/process_identity.py` — `seat_session_named`, with the same
  uuid shape check and lowercasing its TypeScript twin enforces.
* `src/hermes_orchestrator/channel_hub.py` — `_hosting_lead_seat` (lineage + binding
  state + "host is not already registered") and the re-addressed
  `_record_channel_blocked`. No new module-level reader, dedup namespace or `status` key.
* `src/hermes_orchestrator/cli.py` — unchanged by this candidate (the INFRA-430 `status`
  block was removed).
* Tests: `tests/test_profiles.py::test_bootstrap_reports_a_static_hermes_control_entry_and_never_touches_it`,
  `tests/test_channel_hub.py::TestInfra430ForeignSidecarIdentityIsADurableVisibleFinding`
  (5), `tests/test_process_identity.py::test_seat_session_named_…`. Each was run and seen
  FAILING before its change (sidecar: ran and registered; bootstrap: entry kept, no log;
  hub: receipt under the dead session / a `restore-channel` command named on a `lost`
  binding / a registered host reported channel-less; identity: `--resume latest` named
  "latest").

## 9. Remaining / for the live seat

* The live `.claude.json` entry was NOT touched by this work (no writes outside the
  worktree), and nothing this candidate ships will ever touch it. Once this lands, the
  daemon's next profile probe of `max-a` REPORTS it (one warning per holder) and reports
  `max-a` `bootstrap_incomplete`, so `max-a` stops being a rotation destination until
  somebody removes the entry by hand: `CLAUDE_CONFIG_DIR=~/.claude-max-a claude mcp
  remove hermes-control`, for the top-level map and for
  `projects["/Users/josystem/hermes-orchestrator"]`. Until it is gone a cmux-native
  restore of any max-a session in that project reproduces the incident (with the new
  sidecar build it would exit with the one-line message instead).
* The live lead (pid 1143) cannot be repaired by any command today: its newest lead
  binding is `lost`, and `restore-channel`/`rehome-lead` both exit `no_active_lead` on a
  `lost` binding (§2d). It needs INFRA-421's re-bind first, and then
  `hermes-orchestrator restore-channel --project agent-orchestration --session
  dd1dd2b4-…` once its children are done: the running sidecar is the OLD build from
  runtime `167f22ea` and the claude process was started without `--mcp-config`; nothing
  can give it a channel in place.
* The TypeScript suite is not part of the Python gate. It was run by hand when the
  candidate was written; the TS edit in this correction round (the stderr wording in
  `main.ts`) was NOT re-run — no `npm install`/`npm test` was performed.
* Pre-existing, recorded not fixed: `ProfileBootstrap.ensure` read-modify-`os.replace`s
  the whole `.claude.json` when one of its FOUR managed onboarding keys
  (`hasCompletedOnboarding`, `theme`, `bypassPermissionsModeAccepted`, the repo trust
  entry) is absent, so a Claude Code write landing between the read and the replace is
  lost, and a symlinked file becomes a regular one. That writer is INFRA-413's, unchanged
  here and untouched by this ticket; INFRA-430 no longer adds any case in which it fires
  (§12), so this candidate does not widen the race. An `st_mtime_ns` re-check before
  `os.replace` is still the follow-up.
* Not covered: a foreign sidecar hosted by a claude session that is NOT a Harness lead
  (e.g. an operator's own session in the same project) — old builds keep the old
  receipt under the presented session; new builds exit at start.

## 10. Correction round — retroactive-first-run audit (2026-09-21)

> **SUPERSEDED by §12 (2026-09-22), kept as the record.** Everything below is about
> making a DESTRUCTIVE removal recoverable. There is no removal any more: the
> copy-aside machinery described here (`_copy_pinned_entries_aside`,
> `PINNED_CHANNEL_BACKUP_PREFIX`, `PINNED_CHANNEL_BACKUP_TEMP_PREFIX`,
> `_drop_pinned_channel_server`) is **deleted**, and its three tests with it. The
> audit's BLOCKER is answered by the stronger property: nothing is destroyed, so
> nothing needs recovering, and no `.claude.json.hermes-control-removed-*` file is
> ever written. What survives from this round is the detection scoping
> (`_pins_a_session`), the stderr announcement and the "never a value the entry
> carried" rule.

Audit: `artifacts/agent-orchestration/retroactive-first-run-audit.md`, which classed this
lane **RETROACTIVE-DESTRUCTIVE (BLOCKER)**. Verified, and the finding is right: `ensure`
runs from `ClaudeProfileProbe.check` (`profiles.py:2046`) for every registered profile at
`runtime.py:1624-1631`, i.e. on every `open_runtime`, so the write lands within seconds of
adoption; the selected entry is operator-authored; and before this round `_write_atomic`
left no backup, no `events` row and no `operator_decisions` row, while the warning
deliberately omitted the values — so the removed entry was **unrecoverable**. Removing it
is still the right end state (it is the root cause of the incident in §1); doing it
unrecoverably was not.

### finding → change → test

| finding | change (file:line) | test |
| --- | --- | --- |
| the removed entry left no recoverable copy | `profiles.py:1951-2018` `ProfileBootstrap._copy_pinned_entries_aside` — writes `<config_dir>/.claude.json.hermes-control-removed-<iso8601>` (`PINNED_CHANNEL_BACKUP_PREFIX`, `:1681`) at mode 0600, called from `ensure` at `:1874` BEFORE anything is dropped | `tests/test_profiles.py::test_bootstrap_copies_a_pinned_entry_aside_before_removing_it` |
| the copy must be atomic and must never clobber an earlier one | same helper: temp file in the same directory (`PINNED_CHANNEL_BACKUP_TEMP_PREFIX`, `:1682`) + `os.link` (`:2007`), which **refuses** with `FileExistsError` rather than replacing; the stamp carries microseconds (`:1974`) so two removals in the same second get distinct paths; directory fsync (`:2012-2016`) | `…::test_bootstrap_never_clobbers_an_earlier_pinned_entry_backup` (two removals, two copies, both session ids present) |
| the warning did not name where the copy went | `profiles.py:1908-1937` — both warning forms (root and per project) end with "the entry was copied verbatim to `<path>`" | asserted in the first test (`all(str(backup) in message …)`) |
| nothing announced the write outside the daemon log | `profiles.py:1734-1745` `_announce_pinned_channel_removal` + `:1899-1907` — one stderr line per holder, printed after the copy exists and before the destructive `_write_atomic` | first test, via `capsys` (one line per holder, each naming the copy) |
| a failed copy must not become an unrecoverable delete | `profiles.py:1875-1898` — on `OSError` the entry is **left exactly as found**, one warning names the failure and the by-hand `claude mcp remove hermes-control`, a stderr line says the same, and `ensure` returns `False` (`:1947`) so the profile is reported not bootstrapped and the next probe retries | `…::test_bootstrap_leaves_the_pinned_entry_when_the_copy_cannot_be_written` (ENOSPC injected at the backup `mkstemp` only: entry kept, other managed keys still land, `ensure` is `False`) |
| the Coordinator's identity-free narrowing must survive | unchanged (`_pins_a_session`, `:1685`) | the three pre-existing narrowing tests, still green |
| siblings must be untouched | unchanged (`_drop_pinned_channel_server`, `:1721`) | `…::test_bootstrap_removes_a_static_hermes_control_server_entry`, `…_removes_only_the_identity_carrying_entry_of_the_two` |

Each of the three new tests was seen FAILING first (`3 failed, 92 deselected`): no copy
existed, the warnings named no path, no stderr line, and a copy failure still deleted the
entry and returned `True`.

### secrets

The copy holds **only the removed entries** plus the alias, the config path, the stamp and
the reason — never the surrounding `.claude.json`, so no `oauthAccount` or other credential
field is duplicated (asserted). Its PATH is logged and printed; its CONTENTS never are. The
entry's own values (socket, cell, session, generation, paths) are not secrets, but they are
not logged either — they only ever land in the 0600 file.

### correction to the audit's wording

The audit says selection is "by PRESENCE OF A KEY only" / "purely by key presence". That
was true of the first candidate, and is **stale** as of `752590c7`: the Coordinator's
narrowing (`_pins_a_session`, `profiles.py:1685-1707`) requires the entry to carry
`HERMES_CONTROL_SESSION` in `env` or in `args`, so an entry merely NAMED `hermes-control`
is left alone. Accurate wording: *selection is by key presence AND a session-identity
marker in the entry*. The BLOCKER itself stands on the rest of the audit's reasoning,
which the narrowing does not touch: the marker is carried by the very pre-existing
hand-written entries the pass acts on, so it is a narrowing of scope, not a watermark —
there is still no age bound, no "written after adoption" marker, no listing and no
confirmation. Hence the fix above is recoverability, not a hold.

### still not done

* No `events` row and no `operator_decisions` row (audit option 3, the "hold"). Deliberate
  and unchanged from §5: the pinned entry actively breaks the channel while a hold waits,
  and the copy already makes the action reversible. If the operator wants the hold, the
  copy is the thing that makes granting it safe to defer.
* Cleaning up old copies is not automated: they are 0600 files in the profile config dir
  named `.claude.json.hermes-control-removed-*`, and an operator or agent deletes them by
  hand. They are a handful of bytes each and only appear when an entry is actually removed.
* The pre-existing read-modify-`os.replace` race on the whole `.claude.json` (§9) is still
  not fixed; the copy does not change it either way.

## 11. Correction ec769a6c

Two Important packets from the Reviewer's pre-review of `980776fa`. Both were
reproduced before the fix and are covered by tests in the real test files; the
Reviewer's probe files were used only to reproduce and were never committed.

### packet 1 — a recurring refusal keeps being surfaced (acceptance 3)

**What was wrong.** `_record_channel_blocked` kept a second de-duplication of
its own: it read the NEWEST `channel.blocked` row for the session and returned
when the payload matched and no registration had happened since — *whatever
that row's state was*. `channel.blocked` is lead-actionable, so `lead_intake`
acknowledges it on its first Stop-boundary delivery: the receipt was shown once
and every later refusal of the same, still-ongoing mismatch was dropped. The
earlier candidate changed the receipt's address, not this.

**What changed.** The early return is **deleted outright** (`channel_hub.py`
`_record_channel_blocked`), together with the two queries that fed it (the
newest-row `SELECT` and the `MAX(connected_at)` registration lookup).
`ControlOperations.record_in`'s own rule — one LIVE (`published`) row per dedup
key, here `channel.blocked:<session>` — is the only de-duplication left, and it
is sufficient:

* refusal storm while the lead has not read the receipt → **one** row (nothing
  new is written, and no `control_operation.published` event either, because
  `record_in` returns before the INSERT);
* lead acknowledges, mismatch recurs → **one** fresh live receipt, and again one
  however many times the sidecar retries.

Deleting was chosen over narrowing the early return to `state = 'published'`
(the Reviewer's smallest correction) because the narrowed check would then be a
second guard for a case `record_in` already refuses — the contract's "prefer the
correction that deletes a check". The evidence that no duplicate live row
appears without it is in the tests below: with the block gone, five further
refusals after an acknowledgement leave exactly two rows total
(`acknowledged`, `published`), never six.

**Accepted operator decision (one receipt per acknowledgement while an incident
stays open).** After each acknowledgement the next refusal republishes, so an
unrepaired incident costs durable rows for as long as it lasts. The cost is
bounded by the **acknowledgement count, not the retry count** — measured on this
tree by the critique: 8 socket refusals before any ack → `total_rows 1 live 1`
and one `control_operation.published` event; ack + 7 more refusals →
`total_rows 2 live 1`, two events. There is no wake amplification either: a
blocked channel cannot be woken, so delivery is the pull-based intake offer at a
Stop boundary. This is the acceptance criterion ("de-duplication no longer
silences an ongoing mismatch"), it is an inherent trade rather than a bug, and
it is **recorded here as accepted** (critique F5, recommended accept) rather
than carried as an open caveat.

One pre-existing test asserted the old behaviour in so many words
(`TestControlOperationEvents::test_a_refused_registration_records_one_blocked_receipt`:
*"Confirmation does not make the same unresolved incident newly actionable"*).
It is the assertion acceptance 3 overturns, and it is rewritten, not deleted: it
still proves the unread-retry-storm case is one row, and now proves the
post-ack recurrence republishes exactly one.

### packet 2 — visible on `roles status`, and a receipt that names a command

**(a) `roles status`.** `role_reconcile` never read control operations, so a
lead that is running and cannot be reached at all read as an ordinary
`stale`/`adopted` row. Added, as a pure read (`role_reconcile.py:665`
`_blocked_channels`, `:713` `_with_blocked_channel`, called once per
reconciliation at `:802`): every **published** `channel.blocked` row, keyed by
the session it is addressed to, appends one clause to that role's reason —

```
surface binding generation 6 is closed; control channel BLOCKED (live
channel.blocked receipt for session <sid>: <refusal>; its sidecar presents
session <presented>)
```

`hermes-orchestrator roles status` prints `role.reason` verbatim and `--json`
carries it, so no `cli.py` change was needed. The key is the exact session:
the hub re-addresses the receipt to the hosting lead's binding session, and
`_walk_lane` takes its session from that same seat's ACTIVE worker binding, so
the live shape (active cell, active worker binding, newest lead surface binding
`closed` naming another session) matches. Acknowledged receipts are deliberately
not reported — they are history, and packet 1 means a fresh one is published the
moment the refusal recurs.

**Stale receipts are not reported either** (critique F3). `published` is not the
same thing as current: a `channel.blocked` row is cleared only by the SAME
session registering again or by a lead acknowledgement, so a receipt for a
session its cell has since rotated away from stays `published` forever — on live
that was 3 of 4 rows, one of them six days old — and `_walk_lane`'s
`binding_stale` branch reports exactly such a retired session in the window
between a worker retirement and the next active binding. `_blocked_channels`
therefore reuses, verbatim, the staleness clause of the one existing analogue
that projects a control operation into a status view
(`dashboard_sources.ControlAttentionProvider.latest`): the receipt counts only
while its own session still holds a live `project_cells` row, or while its
project has no live cell at all. Same active-state vocabulary
(`starting`/`active`/`handoff_required`/`paused`), restated in the module rather
than imported, as everywhere else in this codebase. The same edit scopes the
scan to `project_keys` (critique F6), so a reconciliation with no assignments
reads no `control_operations` row.

**(b) A receipt that names a repair that exists — and no command that does
not.** For a host binding that is not `active` the receipt used to end "no
channel repair can run until it is bound again" — a fail-closed report with no
command. The first correction round answered that by naming `start-lane`; the
critique of `3bc84a5b` proved that command is a no-op for exactly this shape
(F1, below), so the receipt now states the truth instead:

```
… Then this seat's lead surface binding is lost, so restore-channel,
rehome-lead and adopt-hooks all refuse no_active_lead and start-lane reports
already_running without rebinding: there is NO supported command that rebinds a
lead whose newest surface binding is not active. Binding repair is INFRA-421's;
until it merges this needs a lead rotation (`hermes-orchestrator rotate-lead
--cell <cell>`, which seats a DIFFERENT session and requires a submitted
handoff) or an operator hand-repair.
```

That keeps the operator rule honest — a fail-closed state names either a
clearing command **or** the issue that owns one, plus the one thing that does
move the state today — without naming a command that silently changes nothing.
`rotate-lead` is the only command that binds a new lead surface on this cell
(`cli.py` parser: `--cell` is its only required flag) and it deliberately
tolerates a lost classic seat, which is how the live incident was in fact
cleared; it is named as a rotation, not as a repair, because it seats a
different session. `_managed_relaunch` (the command builder, including its
`--harness-run <this harness run's identity>` placeholder for the harness lane
— a receipt is read by an agent, not filled in by one) is **deleted**.

**Binding repair is out of scope for INFRA-430, plainly:** this candidate never
rebinds anything and must not be read as the fix for the live agent-orchestration
Builder seat (cell `fcf9f909`, newest lead binding generation 6 `closed` naming
`69fde359`, live seat session `dd1dd2b4`). It makes that seat's refusal visible
— under the real seat, on `roles status`, and repeating after each
acknowledgement — and says exactly what can and cannot be run about it.
Actually rebinding is INFRA-421's or an operator's.

**(c) `seat_session_named` no longer duplicates `names_seat_session`.** Both now
call one private recognizer, `process_identity._selected_sessions` (the
executable check, the argv-boundary selector-flag scan); they differ only in
what they ask of the selected tokens (exact-string membership vs. "the first one
shaped like a session uuid, lowercased"). `names_seat_session`'s behaviour is
unchanged token for token, and a new test asserts the two agree on every argv
shape the recognizer decides.

The TypeScript twin (`channels/hermes-control/src/seat-identity.ts`
`hostSessionFromCommand`) **stays a twin**: the sidecar is the MCP server Claude
Code spawns and must refuse a mismatched identity at startup, before any Python
is reachable, so it cannot import the predicate. A comment now names
`process_identity._selected_sessions` as the source of truth, says why the twin
must stay, and names the paired proofs (`seat-identity.test.ts`,
`tests/test_process_identity.py`). Only that comment changed; the sidecar was
recompiled and its focused test re-run (3/3).

### the `.claude.json` rewrite — settled in §12, not by this round

This subsection used to carry the facts for a pending operator decision
(`555a22e3`) about rewriting a live profile config. The decision was taken the
other way on 2026-09-22 — Harness does not rewrite it at all — so it no longer
blocks anything. See §12; the disposition table below is unchanged.

### critique of the correction (`3bc84a5b`) — disposition of F1–F7

`artifacts/agent-orchestration/infra430-critique-corr-ec769a6c-3bc84a5b.md`.
All applied in this tree; the one thing that round deferred — the pending
`.claude.json` operator decision — is settled in §12 (by removing the rewrite,
not by granting it).

| id | severity | disposition |
| --- | --- | --- |
| **F1** | Blocker | **Fixed.** The receipt no longer names `start-lane`. The critique's code trace is conclusive: the receipt is written only when `_hosting_lead_seat` has proved a live `claude` process hosts the refused sidecar, and `_start_lane` measures that same process (`cli.py:7791` `managed_claude_worker_alive`), so it always takes the `already_running` branch (`cli.py:7865-7906`), writes no binding and exits **0**. Naming a no-op is worse than naming none. The receipt now says which commands refuse, that `start-lane` reports `already_running` without rebinding, that no supported command rebinds such a lead, that binding repair is INFRA-421's, and that the way out today is a rotation or a hand-repair. |
| **F2** | Major | **Fixed.** The test no longer pins the wording. It extracts every backticked command span from `receipt.reason` and asserts none of them is a command that refuses `no_active_lead` (`restore-channel`, `rehome-lead`, `adopt-hooks`), none is the no-op (`start-lane`), the only recommended command is the rotation, and the reason names INFRA-421. A wording test is what let F1 through the first correction round. |
| **F3** | Major | **Fixed.** `_blocked_channels` reuses `ControlAttentionProvider.latest`'s staleness clause verbatim (see packet 2(a)), with three new tests. |
| **F4** | Minor | **Fixed by deletion.** `_managed_relaunch` is gone, placeholder and all; `_hosting_lead_seat` no longer selects `lane_role`, which only that builder used. |
| **F5** | Note | **Accepted as an operator decision** and recorded as such in packet 1 above, with the measured bound (one row per acknowledgement, not per retry: 8 refusals → 1 row; ack + 7 → 2 rows). |
| **F6** | Note | **Fixed** in the same query as F3: the scan is scoped to `project_keys` and returns early when there are none. |
| **F7** | Note | **Verified good, no action.** Deleting the same-incident early return (rather than narrowing it to `published`) is the contract-preferred direction; the critique re-proved on this tree that `record_in`'s one-live-row rule plus the partial unique index `control_operations_live` make the deleted check a third layer, and that the rule is keyed on the exact addressed session and kind. |

`.claude.json` was untouched by that round as well — confirmed by the critique
(`git diff --stat` over `profiles.py`, `runtime.py`, `cli.py`,
`tests/test_profiles.py` → empty). §12 then changed `profiles.py` and
`tests/test_profiles.py` deliberately, to delete the rewrite.

### review contract (`docs/review-contract.md` §1–2)

**Operation A — `ChannelHub._record_channel_blocked`.**

* *Entry point*: the hub's own registration path — a sidecar connects over the
  unix socket and is refused (`_refuse_registration` / `_seat_process_conflict`
  callers). Every test below drives a real `Sidecar.connect` + `register`
  against a running hub, never the method directly.
* *Rows and events*: at most one INSERT into `control_operations`
  (`kind='channel.blocked'`, dedup key `channel.blocked:<session>`) plus the
  `control_operation.published` event, both inside `ControlOperations.record`'s
  single transaction. No `channel_registrations` row, no binding write, ever.
* *Identity*: the dedup key is the exact addressed session — after INFRA-430 the
  HOSTING lead's binding session when the host is proven (direct parent argv
  only), otherwise the presented session. The receipt carries identities and a
  command; never a capability (asserted).
* *Replay*: an unchanged refusal repeated while the receipt is live writes
  nothing (one-live-row rule); after an acknowledgement the next refusal
  publishes exactly one fresh row. A successful registration by the real session
  supersedes the live receipt.
* *Refusal*: this method IS the refusal path; its whole body is wrapped so a
  control-store failure degrades to the old address / to silence rather than
  failing the refusal reply.
* *Applicable cases*: normal success (receipt under the real seat naming a
  repair), duplicate/replay (storm → one row; ack → recurrence republishes one),
  stale input (host binding not `active` → no command that would refuse is
  named), follow-on lifecycle (registration supersedes the receipt).
  *Skipped*: competing mutation — two hub writers cannot exist (one hub owns the
  socket), and the one-live-row check and the INSERT share one transaction, which
  is the existing `record_in` guarantee proven by its own tests; interrupted
  external action — there is no external effect, only the row.

**Operation B — the roles-status projection (`reconcile_roles`).**

* *Entry point*: `hermes-orchestrator roles status` (`cli._roles_status`), which
  calls `reconcile_roles` and prints `role.reason` / `--json`.
* *Rows*: **none.** Pure read (`SELECT` on `control_operations` only), which is
  the module's standing contract.
* *Identity*: the exact `session_id` the receipt is addressed to; a receipt for
  another session never touches a role (tested).
* *Replay/recovery*: idempotent by construction — two runs on the same snapshot
  give the same view.
* *Refusal*: none; a malformed `result_json` degrades to the clause without a
  refusal string rather than raising.
* *Applicable cases*: normal success, duplicate/replay (deterministic re-read),
  stale input (an acknowledged receipt is not reported; a recurrence is).
  *Skipped*: competing mutation, interrupted external action, follow-on
  lifecycle — a read-only projection has no write to race, no external effect
  and no lifecycle of its own.

### tests

| Claim | Test |
| --- | --- |
| ack → refuse again republishes exactly one live receipt; storm before the ack is one | `tests/test_channel_hub.py::TestInfra430ForeignSidecarIdentityIsADurableVisibleFinding::test_a_recurring_refusal_resurfaces_after_the_lead_acknowledges` |
| the general refusal path: one row unread, two rows total after ack + 3 retries | `tests/test_channel_hub.py::TestControlOperationEvents::test_a_refused_registration_records_one_blocked_receipt` (rewritten) |
| a non-`active` host binding names **no** command that refuses and **no** command that is a no-op — asserted as the property over every backticked span, not as a wording match — and points at INFRA-421 plus the rotation | `tests/test_channel_hub.py::…::test_a_lost_binding_is_named_instead_of_a_command_that_refuses` (retargeted) |
| a receipt for a session its cell rotated away from is NOT reported, in the very window that reaches it (`binding_stale` → the retired session) | `tests/test_role_reconcile.py::test_a_receipt_for_a_session_the_cell_rotated_away_from_is_not_reported` |
| a receipt for the cell's CURRENT session is still reported | `tests/test_role_reconcile.py::test_a_receipt_for_the_cells_current_session_is_still_reported` |
| the scan is scoped to the reconciled projects | `tests/test_role_reconcile.py::test_blocked_receipts_are_read_only_for_the_reconciled_projects` |
| a live receipt shows in the `roles status` reason for the live shape | `tests/test_role_reconcile.py::test_a_live_blocked_channel_receipt_shows_in_the_roles_status_reason` |
| an `adopted` role can still be channel-less | `tests/test_role_reconcile.py::test_a_blocked_receipt_surfaces_even_when_the_identity_matches` |
| acknowledged is not reported; a recurrence is | `tests/test_role_reconcile.py::test_an_acknowledged_receipt_is_not_reported_and_a_recurrence_is` |
| a receipt for another session never touches this role | `tests/test_role_reconcile.py::test_a_receipt_for_another_session_never_touches_this_role` |
| the two seat recognizers are one rule | `tests/test_process_identity.py::test_both_seat_recognizers_are_the_same_rule` |

Commands (one foreground process at a time, worktree
`/Users/josystem/hermes-orchestrator-issue-INFRA-430`, after
`git merge origin/main`):

```
PYTHONPATH=src …/.venv/bin/python -m pytest tests/test_channel_hub.py \
    tests/test_role_reconcile.py tests/test_process_identity.py \
    tests/test_profiles.py -q -p no:cacheprovider --no-header   # 332 passed
PYTHONPATH=src …/.venv/bin/python -m pytest tests/test_lead_intake.py -q …   #  96 passed
PYTHONPATH=src …/.venv/bin/python -m pytest tests/test_cli.py -k roles -q …  #   5 passed
PYTHONPATH=src …/.venv/bin/python -m pytest tests/test_dashboard_sources.py -q …
    # 73 passed, 1 pre-existing failure unrelated to this work
    # (test_work_graph_fact_edges_mark_prerequisite_release fails identically at 3bc84a5b)
ruff check <the changed python files>                                         # All checks passed
cd channels/hermes-control && npm ci --offline && npx tsc \
    && node --test dist/test/seat-identity.test.js                            #   3 pass
```

## 12. Report-only: Harness never rewrites a live profile `.claude.json` (2026-09-22)

**Decision (lead).** The daemon must not rewrite any live profile `.claude.json`.
The Reviewer required an explicit operator yes for the rewrite — INFRA-430's ticket
scope names "rewriting the MCP config generator" as OUT of scope, and operator
decision `555a22e3` never arrived. *Not* rewriting needs no yes, so the candidate
takes the side that needs no permission: detect exactly as before, report through
surfaces that already existed, and leave the file alone.

**`555a22e3` is therefore no longer blocking this candidate.** It was a decision
about whether Harness may rewrite an operator-owned config; the candidate no longer
asks. If an operator later wants Harness to do the removal, that is a new,
narrower ask: an **audited command** (explicit invocation, an `events` row, the
verbatim copy §10 designed) under a later ticket — not a silent write on every
profile probe.

### what the code does now

* **Detection — unchanged.** `_pins_a_session` (`profiles.py:1701`),
  `_has_pinned_channel_server` (`:1725`), `_pinned_channel_holders` (`:1750`): an
  `mcpServers["hermes-control"]` entry carrying `HERMES_CONTROL_SESSION` in `env`
  or in `args`, at the top level and in every `projects[<path>]` entry. An entry of
  that name carrying no identity is still ignored entirely (Coordinator decision,
  2026-09-21).
* **One shared diagnostic.** `pinned_channel_entry_finding(config_dir)`
  (`profiles.py:1775`) reads `<config_dir>/.claude.json` and returns the
  `finding`/`detail`/`clears_with` dict — the same shape as
  `stored_login_config_finding` — or `None` when the file is absent, unreadable,
  unparseable or carries no such entry. It never raises and never writes.
* **Reported, not removed.** `ProfileBootstrap.ensure` (`:1956-1981`) logs one
  warning per holder and prints one stderr line per holder, then returns `False`.
  `_copy_pinned_entries_aside`, `_drop_pinned_channel_server`,
  `PINNED_CHANNEL_BACKUP_PREFIX` and `PINNED_CHANNEL_BACKUP_TEMP_PREFIX` are
  **deleted**: nothing removes the entry, so nothing needs a backup.
* **The log line** (one per holder, alias + key + holder + path + the hand step,
  never a value the entry carried):

  ```
  profile max-a: LEFT the session-pinning mcpServers['hermes-control'] entry in
  project /Users/josystem/hermes-orchestrator of <config dir>/.claude.json in
  place; remove it by hand or through a later audited command (remove the entry by
  hand -- `CLAUDE_CONFIG_DIR=<profile config dir> claude mcp remove hermes-control`,
  run for the top-level mcpServers map as well as for every project entry that
  holds one, so `-s local` alone is not enough -- or wait for the audited removal
  command a later ticket owns). Harness never rewrites a live profile config, so
  this profile stays bootstrap_incomplete -- and out of rotation -- until the entry
  is gone.
  ```

* **Ineligibility — and this is a CHANGE.** `ensure -> False` is what
  `ClaudeProfileProbe.check` turns into `reason = "bootstrap_incomplete"`, i.e. the
  profile is not a rotation destination. The removing candidate produced that
  outcome only when the *backup copy failed*; a successful removal left the profile
  **eligible**. With no removal, a profile carrying another seat's frozen identity
  stays **INELIGIBLE** for as long as the entry is there. That is deliberate: such a
  profile would hand a retired seat's identity to every session started in it, which
  is the incident in §1. The cost is equally plain — a hand-added entry parks that
  profile until a human removes it, and the warning repeats on every probe (nothing
  was cleared, so nothing is silenced).
* **Existing surface, not a new command.** `audit_stores`
  (`account_switch.py:8103,8142`) reports the same finding per store as
  `pinned_channel_entry`, beside the `config_finding` it already printed:
  `hermes-orchestrator account-switch audit-stores --kind seat`. Zero
  writes, as that command already promised.
* **The `channel.blocked` receipt** (`channel_hub.py:2955-2965`) no longer says
  "Harness removes that entry on the next profile probe" — that would name a repair
  that does not run, the same defect F1 found in `start-lane`. It now reads:

  > A static hermes-control MCP entry in the Claude profile config supplies it
  > instead of the session's own --mcp-config. Harness REPORTS that entry — on the
  > next profile probe, and per store on `hermes-orchestrator account-switch
  > audit-stores` — and leaves it exactly as found: no live profile config is ever
  > rewritten. Removing it is therefore a HAND step: `CLAUDE_CONFIG_DIR=<profile
  > config dir> claude mcp remove hermes-control`, run for the top-level mcpServers
  > map as well as for every project entry that holds one. Then <the binding-state
  > clause, unchanged>.

  `tests/test_channel_hub.py::…::test_a_lost_binding_is_named_instead_of_a_command_that_refuses`
  now classifies every backticked span by ROLE (the rotation, the zero-write
  listing, the by-hand removal) and requires each span to be claimed by exactly
  one — so the F2 property survives the new sentence, and the receipt is proved not
  to promise a removal Harness does not do.

### what is NOT changed

`ProfileBootstrap`'s own pre-existing job — the four managed onboarding keys
(`hasCompletedOnboarding`, `theme`, `bypassPermissionsModeAccepted`, the repo trust
entry, INFRA-413/Sol a06cbce0) — still writes `.claude.json` when one of them is
absent. That write predates INFRA-430, is outside this ticket, and is the only
reason `ensure` ever touches the file; INFRA-430 now adds no case at all in which
it fires. The decision above is about this candidate's rewrite, which is gone.

### tests

| property | test |
| --- | --- |
| file bytes unchanged, nothing written beside it, one warning + one stderr line per holder, still reported on the next probe | `tests/test_profiles.py::test_bootstrap_reports_a_static_hermes_control_entry_and_never_touches_it` |
| an identity-free entry is not reported and stays eligible | `…::test_bootstrap_leaves_an_identity_free_hermes_control_entry_alone` |
| only the identity-carrying holder of two is reported; both entries survive | `…::test_bootstrap_reports_only_the_identity_carrying_entry_of_the_two` |
| identity carried in `args` is reported and left | `…::test_bootstrap_reports_an_entry_that_pins_the_session_through_args` |
| no `.claude.json.hermes-control-*` file is ever created; the four managed keys still land beside a reported entry | `…::test_bootstrap_writes_no_copy_aside_and_still_lands_the_managed_keys` |
| the profile is `bootstrap_incomplete` / ineligible, file untouched | `…::test_the_probe_reports_a_profile_with_a_pinned_entry_bootstrap_incomplete` |
| the shared diagnostic reads only, reports holders, never a session value | `…::test_pinned_channel_entry_finding_reads_and_reports_only` |
| `audit-stores` reports the finding per store with zero writes | `tests/test_account_switch.py::test_audit_stores_reports_a_pinned_channel_entry_without_touching_it` |

The three backup tests (`…copies_a_pinned_entry_aside…`,
`…never_clobbers_an_earlier_pinned_entry_backup`,
`…leaves_the_pinned_entry_when_the_copy_cannot_be_written`) are **deleted** with the
machinery they proved.

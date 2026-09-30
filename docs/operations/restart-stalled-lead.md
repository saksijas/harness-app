# Restarting a genuinely stalled classic lead: `restart-stalled-lead`

INFRA-261 (operator-corrected contract; this supersedes an earlier, rejected
packet that proposed an atomic seat-swap protocol, a capability framework,
and policy ceremony -- none of that is here). One supported operation,
`restart-stalled-lead <cell>`, restarts a classic lead that is *already
proven stalled* through its own already-stored exact-session resume
command. It never bare-respawns and it never reconstructs a resume command.

## Root invariant

**A bare respawn is forbidden.** `cmux.CmuxControlPort.respawn_surface` is
the only respawn this operation ever calls, and it is always called with an
explicit, validated command read back from cmux's own stored resume
metadata for that surface. There is no code path in this operation that
starts a surface with no command, and no code path that builds one from
scratch.

## No-reconstruction rule

The **only** source of the restart command is the surface's already-stored
resume metadata, read with:

```
cmux surface resume get --json --workspace <workspace-uuid> --surface <surface-uuid>
```

No resume-command builder (`hermes_orchestrator.cmux_surfaces`'s
reconstruction helper, or any other) is ever called from
`hermes_orchestrator.lead_restart`. A test in `tests/test_lead_restart.py`
asserts the module's own source never references that helper by name or the
literal bare-respawn subcommand string -- a resume command that is missing,
unreadable, or invalid refuses **before** anything is terminated, rather
than falling back to a reconstructed guess.

## The ordered steps

`RestartStalledLead.run(cell_id, wait_seconds=60)` runs these in order. The
first one that fails journals exactly one `lead_restart.refused` event and
raises `RestartRefused(reason, detail)` -- the cmux port is never called on
a refusal. A refusal before step 2 acquires its claim (`no_active_lead`,
`children_active`, `restart_in_progress`) journals only that one event; a
refusal after the claim is acquired (`not_stalled`, any `resume_command_*`,
`claim_lost`) also brackets it with the claim's own
`lead_restart.claim_acquired` and `lead_restart.claim_released` events (see
"The per-session restart claim" below).

1. **Resolve the exact lead.** `bindings.active_lead(cell_id)` must return
   an active lead binding with a `session_id`. Refuses `no_active_lead`
   otherwise.
2. **Child-first, atomically claimed.** `LeadChildTracker
   .acquire_restart_claim(session_id, cell_id=cell_id, lease_seconds=...)`
   proves no managed child is active AND claims the one per-session restart
   slot, as a renewable owner lease, in ONE database transaction. Refuses
   `children_active` (naming the still-active child ids) when a child is
   active -- a lead with a managed child still running is never torn down
   out from under it. Refuses `restart_in_progress` when another restart
   attempt already holds a still-LIVE claim for this exact session --
   before any I/O. A claim lost later in the attempt (see "Claim lease and
   renewal" below) refuses `claim_lost` when the loss is discovered before
   the respawn is issued. See "The per-session restart claim" below for why
   acquisition must be atomic.
3. **Prove the stall.** The existing corroborated stall detector
   (`stalls.StallDetector.evaluate`) must return a diagnosis, built from
   evidence assembled by the injected `evidence_source`. Refuses
   `not_stalled` when the detector finds nothing corroborated -- elapsed
   time alone is never enough. The production evidence source uses:
   - `process_alive`: whether `process_identity.live_claude_root` finds a
     live `claude` root for the session (genuine ambiguity -- two unrelated
     live roots -- is treated as "alive", the same convention every other
     caller of that function uses).
   - `output_activity`: whether `channel_registrations`/`channel_events`
     show any activity for the session inside the detector's inactivity
     window.
   - `resource_activity`: hardcoded `True` -- no cheap resource signal is
     wired for this operation. Because `StallDetector.evaluate` only
     accepts inactivity as corroborated when the process is dead **or**
     neither output nor resource activity is present, this hardcoding
     means a *live* process can only ever be diagnosed genuinely stalled
     here via `process_alive=False`. That is a deliberate conservative
     bias: this operation restarts corpses, not merely quiet leads.
4. **Read and validate the stored resume command.** `resume_reader(ref)`
   (production: `build_cli_resume_reader`, a thin wrapper over `cmux
   surface resume get --json`) must return a command that:
   - is one bounded printable line (the same `_RESPAWN_COMMAND` bound
     `cmux.CmuxControlPort.respawn_surface` itself enforces, imported --
     never reimplemented -- from `hermes_orchestrator.cmux`);
   - starts with the literal token `claude`;
   - contains the exact token pair `--resume <this binding's session_id>`.

   A reader that raises refuses `resume_command_unreadable` (a CLI error, a
   timeout, or unparsable JSON). A reader that returns `None` or an empty
   string refuses `resume_command_missing`. A command that fails validation
   (wrong shape, wrong executable, a different or missing `--resume`
   session) refuses `resume_command_invalid`.
5. **Respawn and verify.** Before `respawn_surface` is even awaited, the
   operation snapshots, for this binding's exact `(cell_id, session_id,
   generation)`: every `registration_id` already present (in any state),
   and every non-null `peer_pid` already present (the INCUMBENT sidecar
   processes). Immediately before the respawn, the operation takes one
   last explicit renewal of its own claim -- see "Claim lease and renewal"
   below -- refusing `claim_lost` rather than issuing a respawn it may no
   longer hold exclusive rights to. `port.respawn_surface(ref,
   stored_command)` is then called exactly once. Only after that await
   returns is `respawned_at` stamped (diagnostic only -- see below) and
   `lead_restart.respawned` journaled (cell, session, generation, and the
   SHA-256 of the exact command -- never the command text itself). The
   operation then waits, sleeping 1.0s at a time up to `wait_seconds`, for
   reconnection proof.

## The per-session restart claim

INFRA-261 packet 1 (Reviewer corrections 520a8ff2 and b0e470e9): a single
uncoordinated read of the child ledger, taken well before the destructive
respawn, left a window where a managed child could start -- and durably
commit -- between that read and the respawn. `lead_restart_claims`
(migration `0071_lead_restart_claims.sql`, one row per `session_id`)
closes that window: `LeadChildTracker.acquire_restart_claim` proves no
child is active and inserts a `held` claim row for the session in ONE
transaction, so a concurrent `LeadChildTracker.child_started` for the same
session either lands first (the claim's own active-children read then
sees it and refuses `children_active`) or lands second (it sees the
`held` claim and refuses the child start instead, appending a
`lead_child.start_refused` event, payload `session_id`, `child_id`,
`reason: "restart_claim_held"`, `claim_token`) -- exactly one side ever
wins. A second concurrent restart attempt for the same session refuses
`restart_in_progress` against the same still-LIVE `held` row, before any
I/O.

The claim is released -- `state='released'`, `released_at` stamped, and an
`outcome` recorded -- on **every** exit path after it is acquired: a later
refusal (`outcome="refused:<reason>"`), an exception raised anywhere up to
and including `respawn_surface` (`outcome="failed"`), or the normal
completion (`outcome="verified"` or `outcome="unverified"`). Both the
acquire and the release are journaled by `RestartStalledLead` itself as
`lead_restart.claim_acquired` / `lead_restart.claim_released` (payload
includes `claim_token`, and `claim_released` additionally carries
`outcome`).

### Claim lease and renewal

The claim is a **renewable owner lease**, not a fixed-duration hold. Each
row carries `expires_at` (the lease bound), `renewed_at` (the last time the
owner proved itself alive), and `owner_pid` (the OS pid of the holding
process, carried for operator diagnosis only -- never itself consulted to
decide liveness, since a pid can be reused by an unrelated process). A
`held` row counts as LIVE, for both `child_started` and
`acquire_restart_claim`, only while `expires_at > now`.

`RestartStalledLead` acquires the claim with `lease_seconds` (constructor
kwarg, default 60.0 seconds) and, once acquired, starts a background
heartbeat task that calls `LeadChildTracker.renew_restart_claim` every
`renewal_interval_seconds` (constructor kwarg, default 15.0 seconds, and
enforced to be strictly less than `lease_seconds`) for as long as the
attempt holds the claim -- across evidence collection, the resume read,
the respawn itself, and the entire reconnect wait. The heartbeat is
cancelled in a `finally` block **before** the claim is released. Each
successful renewal journals one `lead_restart.claim_renewed` event
(payload: `cell_id`, `session_id`, `claim_token`); one such renewal is
also taken explicitly, synchronously, immediately before the respawn call
itself (see step 5 above), so a claim already lost is caught
deterministically at that checkpoint rather than only when the background
heartbeat happens to have run.

**Dead-owner recovery.** A `held` row whose `expires_at` has already
passed (its owner crashed, was hard-killed, or otherwise stopped
renewing) is never merely "expired and gone" -- the next
`acquire_restart_claim` for that session RECOVERS it: the row is
overwritten exactly like a fresh acquisition, and exactly one
`lead_restart.claim_recovered` event is appended (payload: `session_id`,
`stale_claim_token`, `stale_owner_pid`, `stale_expires_at`,
`new_claim_token`) so the takeover is durably visible to an operator. No
raw state edit is ever needed to unwedge an abandoned claim.

**Claim loss.** `renew_restart_claim` returns `False` (CAS miss) when the
claim was recovered by a competing acquisition, released by another
tracker, already **expired**, or never existed under that token. If the
loss is discovered **before** the respawn is issued, the operation refuses
`claim_lost` before calling `respawn_surface` -- nothing is terminated. If
the loss is discovered only **after** the respawn already happened, it can
no longer be refused (the surface was already terminated and relaunched);
the attempt is instead journaled as unverified, with `claim_lost: true`
added to the `lead_restart.unverified` payload, regardless of what the
reconnect-proof poll otherwise found.

**An expired claim is irretrievable to its former owner.** `renew_restart_claim`
is a compare-and-swap on `(session_id, claim_token, state='held')` that
also requires its own `expires_at` be **strictly in the future** at the
moment of renewal. Without that requirement, a paused owner (a hard
scheduling stall, a suspended process) that resumes after its own lease has
already lapsed could call this method -- its own heartbeat, or the
explicit pre-respawn safety renewal -- and silently revive a token whose
window has already closed, even while `child_started` has (correctly)
already admitted a new managed child into that same window. Once
`expires_at` has passed, the claim is gone for its holder: the **only**
way to recover the slot is a fresh `acquire_restart_claim`, because only
acquisition atomically re-proves no child is active before issuing a new
token -- a renewal never re-proves anything, expired or not, and so must
never be allowed to bring a lapsed one back.

## Reconnect proof must CAUSALLY correlate to this restart's own respawn

INFRA-261 packet 2 (Reviewer correction b0e470e9, superseded in its exact
mechanism by correction 96edd345 below): filtering only by `session_id`,
`state = 'active'`, `cell_id`/`generation`, and a `registration_id` absent
from the pre-respawn snapshot is still not enough to prove CAUSATION -- a
legitimate replacement that registers WHILE the respawn command is still
in flight would be reported unverified if verification also required
`connected_at` at or after the moment the respawn command *returns* (a
purely timestamp-based watermark cannot tell a legitimate in-flight
registration apart from a delayed INCUMBENT reconnecting on its own, since
both are merely "new rows that appeared around the right time"). There is
therefore no timestamp requirement in the verification predicate at all;
`respawned_at` is stamped after `respawn_surface` returns purely as
**diagnostic** evidence.

**Correction 96edd345: positive launch correlation, not novelty against
history.** The first cut of packet 2 correlated on a registration's
`peer_pid` being absent from a pre-respawn snapshot of INCUMBENT peer
pids. That broke immediately after a fresh schema-70-to-72 upgrade:
migration `0072_channel_registration_peer_pid.sql` leaves `peer_pid` (and
the new `seat_pid`, below) `NULL` on every pre-existing row, so the
pre-respawn incumbent-pid snapshot is trivially empty right after upgrade
-- a delayed INCUMBENT reconnecting with its own unchanged pid, now
recorded for the first time, is then "absent from history" and falsely
verified. Verification no longer compares against history at all. Instead
it positively correlates the registering sidecar's own recorded identity
against the live `claude` root **this operation itself observes**, both
immediately before and immediately after the respawn:

- migration `0072` also adds `channel_registrations.seat_pid`: the pid of
  the registering sidecar's DIRECT PARENT -- the role-owning `claude`
  process `channel_hub.seat_process_proof` already reasons about -- derived
  at registration time by an injectable `parent_pid` collaborator
  (default: `psutil.Process(peer_pid).ppid()`, `NULL` on any failure) and
  recorded alongside `peer_pid` by `ChannelHub._record_registration`;
- immediately **before** `respawn_surface` is awaited, the operation
  captures `incumbent_root = root_probe(session_id)` and its pid
  (`incumbent_pid`) -- the live root as it stood just before the
  destructive respawn;
- on **every** poll iteration after the respawn, the operation probes
  again for `replacement_root` and its pid (`replacement_pid`). A missing
  root, or a genuinely ambiguous one (the `root_probe` contract's `True`
  sentinel), carries no pid to correlate against and skips that iteration
  entirely -- as does a `replacement_pid` that merely equals
  `incumbent_pid` (the "replacement" is still the same old process).

A `channel_registrations` row counts as reconnection proof only when
**all** of these hold, for the CURRENT poll's `replacement_pid`:

- `state = 'active'`;
- `cell_id` equals the restarted binding's own `cell_id`;
- `session_id` equals the restarted binding's own `session_id`;
- `generation` equals the restarted binding's own `generation`;
- its `registration_id` is **not** in the pre-respawn snapshot (taken
  before `respawn_surface` was even awaited);
- its `peer_pid` is **not NULL** -- a row the hub could not attribute to a
  process at all never verifies (fail closed), regardless of anything
  else about it;
- its `seat_pid` is **not NULL** -- exactly the same fail-closed rule,
  for the sidecar's recorded parent;
- `replacement_root` is a real, positively-identified candidate with a
  `pid` (not `None`, not the ambiguity sentinel);
- its `seat_pid` **equals** `replacement_root.pid` -- the row's recorded
  launcher IS the live root this operation is looking at right now;
- `replacement_root.pid` **differs** from `incumbent_pid`, when
  `incumbent_pid` is known -- the live root actually changed.

NULL-filled historical rows from any earlier schema no longer matter at
all: proof is a live, positive correlation to the post-respawn root this
operation observes with its own eyes, not a comparison against whatever
identity a row happened to carry before.

Finding a match journals `lead_restart.verified` (payload adds
`verified_at`, the matching `registration_id`, its `peer_pid` and
`seat_pid`, the correlated `replacement_pid`, and the pre-respawn
`incumbent_pid`) and the report carries `verified=True` plus
`verified_registration_id`, `verified_peer_pid`, and `verified_seat_pid`.
A legitimate replacement that registers while the respawn command is
still in flight verifies exactly as readily as one that registers after
the command returns -- there is no ordering requirement between the two.

A live `claude` process naming the session
(`process_identity.live_claude_root`) is the very signal verification now
correlates against, in the `process_seen` field diagnostically (a final,
separate probe taken once the wait ends) -- genuine ambiguity between two
unrelated live roots is never treated as a match either way. A process
that is alive but never re-registers on the dedicated channel (a hung
startup, a wrong channel target, ...) times out unverified exactly like a
process that never started at all. On timeout the operation journals
`lead_restart.unverified`, including `process_seen` and
`uncorrelated_registrations` (a diagnostic count of otherwise-new active
registrations for this exact incarnation -- since the poll loop found no
positive match, every one of them failed to correlate, whether from a
NULL peer_pid, a NULL seat_pid, an ambiguous or missing post-respawn root,
or a seat_pid that only ever matched the incumbent's own root) as
diagnostics, and returns `verified=False` -- no further port call and no
teardown happens on a timeout; the surface is left exactly as respawned
for an operator to inspect.

## Hook-adoption read-back (INFRA-291, slice D; reviewer correction packet 4)

Reconnection proof (above) only proves the SAME process came back; it
proves nothing about which `settings.json` hooks that process is
actually running, since Claude Code reads `settings.json` once, at
launch. When the operation is constructed with a `hook_adoption_probe`
(production: `production_hook_adoption_probe`, wrapping
`hook_adoption.observe_hook_adoption`), a **verified** reconnection
additionally reads back a CAUSAL proof tied to the actual launched
process incarnation -- never an inference from when the channel last
(re)connected. A hub reconnect (INFRA-278) never restarts the
underlying process, so `channel_registrations.registered_at` alone
cannot tell "the same old process reconnected" apart from "a genuinely
new process came up" -- an unchanged binding launched before a settings
rewrite that merely reconnects afterward must never read as adopted.
`hook_adoption.py`'s full reason vocabulary (`HOOKS_ADOPTED`,
`SETTINGS_INVALID`, `NO_LIVE_SEAT`, `CHANNEL_NOT_REGISTERED`,
`LAUNCH_NOT_RECORDED`, `MANAGED_ENV_MISSING`, `SEAT_PREDATES_SETTINGS`,
`SEAT_PROCESS_CHANGED`) is keyed off the durable `managed_launches` log
(migration `0078_managed_launches.sql`) instead: the settings.json
content hash and managed env flags recorded at the ACTUAL launch (or a
later causally-verified respawn), compared against the settings file's
CURRENT hash and the live registration's own pid history. `verified`
itself is untouched either way -- it is a different, orthogonal fact.
When the read-back reports `adopted=False`, the attempt is journaled
under the distinct `lead_restart.verified_hooks_not_adopted` event
instead of `lead_restart.verified`, and the `RestartReport` carries
`hooks_adopted=False` plus `hook_adoption_reason`/
`hook_adoption_diagnostics` -- a typed, non-destructive outcome. There
is never a second, automatic respawn to try to fix it. With no probe
configured (the default, and every pre-slice-D construction site),
`hooks_adopted` stays `None`: no claim is made either way, and nothing
about the pre-slice-D `verified`/`unverified` behavior changes.

A verified respawn also records its own `managed_launches` row (via the
`managed_launch_recorder` constructor argument, production:
`production_managed_launch_recorder`) with the causally-observed
`verified_seat_pid`, BEFORE the hook-adoption read-back runs -- so the
read-back always has real causal evidence for THIS exact respawn.

### `adopt-hooks`: the transition for a HEALTHY, not-yet-adopted Seat

`restart-stalled-lead`'s own corroborated-stall guard refuses
(`not_stalled`) a Seat that is not actually malfunctioning -- but a
healthy Seat can still be running pre-merge hooks. `adopt-hooks
--project <key> --session <id>` (module `hook_relaunch.py`) is the
supported transition for exactly that case: it reuses
`RestartStalledLead`'s entire child/lease/resume/respawn/verification
machinery, configured with `require_stalled=False` (the stall check is
INVERTED -- it refuses `seat_is_stalled` for a Seat the detector DOES
corroborate stalled; that one must go through `restart-stalled-lead`
instead), and adds two preconditions checked before anything else is
touched: `already_adopted` (nothing to do) and `settings_invalid` (run
`hooks-install` first -- a relaunch cannot repair a structurally broken
settings file). `lane_intent.py`'s `recover-existing` resolution names
`adopt-hooks` as the next command for a `healthy_active` lane that is
not adopted (for any reason other than `SETTINGS_INVALID`, which names
`hooks-install` instead), and `restart-stalled-lead` only ever for a
genuinely stalled one.

### Managed launch environment and launch-time evidence (reviewer correction packet 3)

A managed seat's stored resume command carries a narrow, allowlisted environment
prefix, `env CMUX_CLAUDE_HOOKS_DISABLED=1 CMUX_CLAUDE_HOOK_CMUX_BIN=<absolute cmux path>`,
in front of the ordinary `claude --resume <session> ...` command. Only those two
variables, with exactly those value shapes and in that order, are accepted by the
resume grammar; anything else is refused as before. A restart or `adopt-hooks`
relaunch sends the prefixed command, upgrading an old plain stored command by
prepending a fresh prefix built from the configured cmux CLI; when no safe absolute
cmux path can be resolved the restart refuses with `managed_env_unavailable` rather
than sending a plain command and claiming adoption.

Adoption evidence is bound to the launch, never synthesized afterwards: before the
respawn the settings file bytes are hashed once and the exact command text is
frozen; that same evidence, with the causally verified pid, is what the recorder
stores after verification. A settings rewrite between the respawn and the read-back
therefore leaves the recorded hash different from the current file and the seat is
reported not adopted (`SEAT_PREDATES_SETTINGS`); a recorded row whose command text
does not literally contain the managed flags reports `MANAGED_ENV_NOT_APPLIED`.

## Journaled events

Every attempt journals into the durable `events` table
(`aggregate_type='project_cell'`, `aggregate_id=<cell_id>`) some subset of:

| Event type | When |
|---|---|
| `lead_restart.refused` | The first failed precondition. Payload: `reason`, `detail`, `session_id` (may be `null` for `no_active_lead`). |
| `lead_restart.claim_acquired` | Immediately after the per-session restart claim is acquired (step 2 passes). Payload: `cell_id`, `session_id`, `claim_token`. |
| `lead_restart.claim_renewed` | Each time the claim's lease is successfully renewed (the background heartbeat, or the explicit pre-respawn safety renewal). Payload: `cell_id`, `session_id`, `claim_token`. |
| `lead_restart.respawned` | Immediately after `respawn_surface` succeeds (step 5). Payload: `cell_id`, `session_id`, `generation`, `command_sha256`. |
| `lead_restart.verified` | The reconnect proof was observed within the wait, and either no `hook_adoption_probe` was configured or the read-back reported `adopted=True`. Payload adds `verified_at`, `registration_id`, `peer_pid`, `seat_pid`, `replacement_pid`, and `incumbent_pid`. |
| `lead_restart.verified_hooks_not_adopted` | Reconnection verified, but the configured `hook_adoption_probe`'s read-back reported `adopted=False` -- see "Hook-adoption read-back" above. Payload adds `verified_at`, `registration_id`, `peer_pid`, `seat_pid`, `hook_adoption_reason`, and `hook_adoption_diagnostics`. |
| `lead_restart.unverified` | The wait elapsed with no reconnect proof (or the claim was lost after the respawn already happened). Payload adds `process_seen` and, when the reason is a normal timeout, `uncorrelated_registrations`; when it is a lost claim, `claim_lost: true` instead. |
| `lead_restart.claim_released` | Immediately before `run()` returns or raises, once the claim was acquired. Payload: `cell_id`, `session_id`, `claim_token`, `outcome`. |

`lead_children` also journals `lead_restart.claim_recovered`
(`aggregate_type='lead_restart_claim'`, `aggregate_id=session_id`) whenever
`acquire_restart_claim` recovers a dead owner's abandoned lease. Payload:
`session_id`, `stale_claim_token`, `stale_owner_pid`, `stale_expires_at`,
`new_claim_token`.

A refusal before the claim is acquired (`no_active_lead`, `children_active`,
`restart_in_progress`) journals only `lead_restart.refused`. Every other
run journals `claim_acquired`, zero or more `claim_renewed`, then either
`refused` (which may be `claim_lost`) or (`respawned` followed by
`verified`/`unverified`), then `claim_released` -- the claim's own bracket
around whatever the attempt did.

`lead_children` also journals `lead_child.start_refused`
(`aggregate_type='lead_child'`) whenever a managed child's start is refused
because this session's restart claim is held; see "The per-session restart
claim" above.

## CLI usage

```
hermes-orchestrator restart-stalled-lead <cell> [--wait-seconds N] [--json]
```

Exit codes:

| Code | Meaning |
|---|---|
| `0` | Respawned and verified. |
| `2` | Refused before terminating anything (`{"error": "<reason>", "detail": "..."}` in `--json`). |
| `3` | Respawned but not verified within `--wait-seconds` (default 60). |

`--json` prints the full `RestartReport` on `0` and `3` (`cell_id`,
`session_id`, `generation`, `diagnosis_reason`, `command_sha256`,
`respawned_at`, `verified`, `verified_at`, `process_seen`,
`verified_registration_id`, `verified_peer_pid`, `verified_seat_pid`,
`hooks_adopted`, `hook_adoption_reason`, `hook_adoption_diagnostics`), and
`{"error": "<reason>", "detail": "..."}` on `2`.

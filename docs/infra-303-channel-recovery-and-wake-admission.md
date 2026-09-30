# INFRA-303: one-call managed channel recovery and provider-task admission proof

## Incident

The 2026-09-09 15:15:29 CDT host reboot exposed two fail-closed hook-up
recovery gaps in both managed projects (`agent-orchestration` and `pr2`).

Gap 1: a managed Builder seat can survive or be relaunched into Claude CLI's
exact-session development-channel trust dialog while its durable
`channel_registrations` row stays closed. Live on 2026-09-10 (runtime
generation 250 / schema 83): `lane-intent --intent recover-existing` selected
`channel-reconnect` for the agent-orchestration Builder, and that one supported
invocation refused `SEAT_NOT_ALIVE` because registration `0cca3965…` (closed,
`disconnected`) still named seat pid 63622, which was no longer live, while a
live managed worker for the exact session existed. Recovery stopped between
process/seat availability and authenticated intake: `channel-reconnect` alone
cannot pass the dialog, `channel-trust-confirm` alone leaves the stale
registration unrecovered, and `restore-channel` respawns a seat that is
already live.

Gap 2: a successful Reviewer owner-start (`thread-follower-start-turn`) or
provider `start_turn` return proves transport acceptance only, never that the
exact wake input reached the preserved Reviewer task; `wake_deliveries` was
committed `delivered` on that signal alone, with no dispatch receipt to
reconcile after a crash.

## One-call channel recovery (`recover-channel`)

`recover-channel --project P --session S [--wait-seconds N] [--json]` composes
three existing, independently sufficient recovery steps into ONE call over ONE
elapsed deadline. Exit codes: 0 (already registered or recovered), 2 (refused
precondition), 3 (unverified: grant minted but no registration witnessed within
wait window; retryable). Each step is idempotent and crash-replay safe.

Ordered preconditions (the first failure refuses before any effect):

1. The project's live DEVELOPMENT cell (lane_role = 'development') must own
   exactly this session.
2. Exactly one active lead cmux binding names this cell.
3. The newest channel registration for (cell, session) is read: if active,
   recovery already worked (return 0); if neither active nor durably closed,
   refuse.
4. The cell's active trust anchor binds this exact session, profile, workspace,
   surface, and proven prompt.
5. Exactly one active worker binding with non-null package at its generation.
6. A configured, code-owned trust gate (`ChannelTrustConfirmer`).
7. The CURRENTLY live seat (fresh process scan): exactly one process naming
   this session as a token, matching the anchor's executable and a durable lead
   cwd, readable lineage. A dead pid from the prior registration is not used
   (`seat_not_alive` / `seat_ambiguous`). The frozen authority -- project,
   cell, session, profile, binding id, surface and worker generations, package
   hash, anchor, seat pid, and work fingerprint -- binds all subsequent steps.

The call proceeds as follows:

1. **Grant** (via `ChannelReconnect.recover`): mints one TTL-bounded reconnect
   grant for the sidecar's ordinary authenticated registration. Reuses an
   idempotent prior grant if one exists. Never fatal for a never-registered
   seat; fatal (`grant_refused`) for one with a durably closed prior
   registration.
2. **Trust and registration (same deadline)**: the same `ChannelTrustConfirmer`
   watches the exact bound surface for the dialog; if it appears, proves the
   anchor and live prompt, auto-confirms with exactly one Enter. Concurrently
   polls the registration reader until (cell, session) is active. A registration
   ends the watch (`registered`, return 0). Refused verdict refuses
   `trust_refused`. Dialog absent: keep waiting. Deadline passes: return 3
   (`unverified`, retryable).
3. **Verify**: re-read frozen identity for any drift; compare registration seat
   pid against the proven pid.

What it never does: respawn or signal the seat process, type anything but the
gate's one claimed Enter, edit `channel_registrations` or
`channel_trust_anchors`, read caller-supplied trust text, or carry the anchor
forward onto another seat or runtime entry (`allow_rebind=False`). A
`trust_refused` whose first failure is `canonical_path` therefore means the
active anchor pins a different sidecar entry than the active runtime resolves;
that is `restore-channel`'s regenerate-and-rebind shape, not this call's.

Exit code 2 reasons: no_live_cell, session_mismatch, no_active_lead,
seat_ambiguous, prior_registration_open, no_trust_anchor, anchor_identity_mismatch,
package_authority_missing, trust_confirm_unavailable, seat_not_alive,
seat_owned_elsewhere, identity_drift, grant_refused, trust_refused.

## Dead-seat reconnect boundary

INFRA-303 Gap 1 addendum to `ChannelReconnect.recover`: a
managed seat can relaunch after host reboot (its newest registration's
`connected_at` is post-boot, no reboot boundary applies), yet later have
hermes-control lose the channel again (`close_reason='disconnected'`), leaving
that registration durably closed with its recorded `seat_pid` now dead while a
live exact-session seat nonetheless exists. `_dead_seat_boundary` detects
this shape when the newest registration row is closed and its own recorded
`seat_pid` is exactly the one just found dead (never a `managed_launches`
fallback pid). When it applies,
`_recover_live_seat` -- the same boundary-parameterized method the reboot
path uses (a frozen `_RecoveryBoundary` naming the kind) -- re-derives seat and
sidecar identity entirely fresh from active `cmux_surface_bindings` and
`managed_launches` rows, requiring launches strictly AFTER the closed
registration's own `connected_at`. Success writes one `channel_reboot_reassociations`
audit row (now carrying `boundary_kind='dead_seat'`, `boot_time` NULL,
`stale_seat_pid` set to the dead pid) and one `channel.dead_seat_reassociated`
event. A registration with NULL seat pid, no registration row, or
non-``closed`` state is unaffected; the pre-existing `SEAT_NOT_ALIVE` refusal
runs unchanged. Migration `0085_dead_seat_reassociation.sql` rebuilds the audit table with
`boot_time` nullable and the two new columns, preserving existing rows.

## Provider-task admission proof (Gap 2)

The general admission-proof implementation -- a dispatch receipt before any
external call, a bounded post-request proof that the exact wake input landed
in the preserved Reviewer task, stale-versus-active turn discrimination, and
receipt-bound retry reconciliation -- is owned by INFRA-301 (operator
correction on 2026-09-10 21:31 UTC: "do not duplicate INFRA-301's general
admission-proof implementation; consume that accepted capability when
available"). This issue consumes it once accepted; the two-project live
acceptance below proves exact Reviewer admission through it. An earlier
draft of that layer from this workstream is preserved unmerged on
`infra-303-gap2-admission-proof` for INFRA-301's reference only.

## Topology preservation and duplicate retirement (operator correction, 2026-09-10 21:31 UTC)

At 20:01-20:05 UTC the state database was clean-reset and startup recovery
ran with no durable rows: `CodexMerger.ensure_thread` took its
`channel is None` branch and minted fresh `Merger: <project>` Codex threads,
and `cells._dispatch_locked` found no active cell and minted fresh Builder
cells and cmux workspaces -- while the previously visible, still readable
`Reviewer: <project>` threads and `<project> lead` Builder surfaces remained.
Reviewer and Merger are ONE Sol role; the canonical visible name is
`Reviewer: <project>` (`codex_merger.canonical_sol_task_name`), applied by
renaming in place (`thread/name/set`), never by creating a second task.

**Sol task adoption at startup** (`codex_merger.py`): with no
`reviewer_channels` row, `ensure_thread` first discovers existing threads
whose name denotes this project under either prefix (`thread/list`, both the
live and the archived sweeps, paginated and bounded), proves each readable
(`thread/read`, unarchiving an archived-only candidate exactly as
`_load_persisted_thread` does), and adopts exactly one -- preferring the
`Reviewer:`-named prior -- through `adopt_existing_task` (row reserved with the
existing thread id, `replacement_reason = 'adopted_existing_task'`, the same
package binding, goal, canonical name, pinned section, and contract delivery a
created thread gets; event `reviewer_channel.adopted`). Two irreducible
candidates fail closed (`MergerThreadUncertain`); zero create as before.

**`sol-task-reconcile --project P`** (`sol_task_reconcile.py`): for a project
whose `ready` channel is a bootstrap duplicate, adopts the readable authoritative
prior through the supported replacement machinery (`begin_replacement` with
reason `adopt_prior_sol_task`, `complete_replacement` -- generation + 1,
`prior_thread_id` = the duplicate -- then the adopted thread is configured at
the new generation and `project_teams.replace_sol` rebinds the team with the
Fable member untouched), then retires the now-unreferenced duplicate. A current
thread that owns historical Candidate/Review state (`ThreadReferences`: wakes,
CI-repair wakes, provenance, verdicts, settlements, reattestations, reviews) is
already authoritative and nothing is retired; ambiguity refuses with zero
effects; a crashed run resumes from the `replacing` row.

**`sol-task-retire --project P --thread T`**: the owner-scoped retirement of ONE
unreferenced duplicate: refuses `task_is_current`, `task_bound_to_team`,
`task_not_sol_role`, `task_unreadable`, and `task_referenced` before any effect;
the one provider effect is `thread/archive`, recorded in the append-only
`sol_task_retirements` audit table (migration 0086) with one `sol_task.retired`
event; idempotent on replay.

**Builder seat adoption** (`builder_seats.py`, `cells.py`, `cmux.py`): the cmux
port now enumerates workspace titles and pane surfaces. `PriorBuilderSeats
.discover` finds a project's visible `<project> lead` workspaces, reads each
stored resume command (`cmux surface resume get`) for its session id, and proves
liveness through the live `claude` root scan. `ProjectCellService` (wired in the
daemon runtime and the start-lane/rotate-lead composition) adopts exactly one
live prior seat -- the new cell is bound to that session and an active lead
surface binding names the existing workspace, so the seater reuses it -- refuses
to create anything while several are live (`prior_seat_ambiguous`), and creates
fresh only when none exists.

**`builder-seats --project P`** lists the visible seats with liveness, whether
each is the current cell's session, and every durable reference
(`builder_references`: cells, worker and surface bindings, claims, leases,
assignments, packets, process leases, registrations, teams, permits).
**`builder-seat-retire --project P --workspace W --session S`** retires ONE
unreferenced duplicate: proves the workspace is this project's lead, that its
resume command names the given session, that the session is not the current
lead and holds no reference, then closes exactly that workspace with one
`builder_seat.retired` event; refusals before any effect; idempotent on replay.

## Live acceptance blocker: provisional candidate authority (22:01 UTC)

The active runtime (`fix/start-lane-dead-worker-recovery` at 27f1534, not on
main) wraps every Fable -> Sol candidate lease transfer in
`ProvisionalCandidateLeaseTransfer` whenever `CLAUDE_CODE_SESSION_ID` is set,
so an ordinary current Builder owner was refused for lacking a handoff permit.
The fix (branch `infra-303-provisional-permit-fix`, ef42e7a, built directly on
27f1534) resolves the session through `resolve_live_permit` first: a session no
permit row ever named, or whose consumed permit made it the cell's current
owner, takes the normal transfer with every existing gate intact; a live,
fully re-proven permit bound to the exact lease is consumed as before; revoked,
expired, stale-consumed, foreign-lease, ambiguous, and no-longer-proving permits
keep refusing before any effect. No permit is created or backfilled, no
identity is unset, and no lease is transferred by hand.

## Sol correction 32d4c11f (2026-09-11): what changed

- **Recovery success is proven, not observed.** `recover-channel` reports
  `registered` only when the final active registration for the exact (cell,
  session) names the frozen seat pid and the frozen identity (binding, cell
  authority, worker generation, package, anchor, claims/leases/assignments)
  has not drifted; otherwise the report is `unverified` with an explicit
  `unverified_reason` (`registration_seat_mismatch`, `identity_drift:<detail>`,
  `registration_closed`) and the CLI exits 3. A live reconnect grant is reused
  only after its whole authority (seat pid, anchor, profile, worker and
  surface generations, package, workspace, surface, expiry) matches the
  frozen identity; a consumed grant counts only through the authoritative
  registration for the exact seat.
- **Builder adoption preserves the surviving process's real identity.**
  Discovery reads `HERMES_CONTROL_CELL` / `HERMES_CONTROL_PROFILE` from the
  session's managed channel config and reports an explicit `outcome`
  (`live`, `absent`, `ambiguous`, `unknown`). Adoption recreates the ORIGINAL
  cell id and reserves that exact profile (refusing unproven identity or a
  profile leased elsewhere), runs only in classic-seat mode (a live seat in
  nonclassic mode blocks fresh creation and never starts a second process),
  and activates no assignment until the exact (cell, session) channel
  registration is active (`adopted_awaiting_channel`). Any `ambiguous` or
  `unknown` discovery blocks creation.
- **Builder retirement protects every durable owner of the workspace.**
  `builder_references` counts non-terminal surface bindings (active,
  residual, stale) on the workspace for ANY session; retirement refuses
  `workspace_owned` and, when the workspace does not have exactly one lead
  surface, `surface_ambiguous` before any resume read or close.
- **Sol task commands own their effects.** `sol-task-reconcile` /
  `sol-task-retire` start and authenticate the bounded App Server without
  `ensure_thread`, fail closed (`transport_unavailable`) before any
  transition when startup or authentication fails, and refuse a retirement
  with no reviewer channel (`channel_missing`) before any transport.

- **Sol reconciliation is a durable operation.** `sol_task_reconciliations`
  (migration 0087) binds one open operation per project to its current and
  target thread with a phase (`claimed`, `replaced`, `configured`,
  `team_rebound`, `completed`, `refused`); the target is claimed before
  `begin_replacement`, every durable boundary advances the phase, and a rerun
  resumes from the recorded phase toward the recorded target, never
  re-discovering. A completed adoption is recognized as authoritative,
  explicitly retired identities are excluded from discovery (startup and
  reconcile), and current-task authority is assessed across every generation.
- **Retirement records intent before the external effect.**
  `sol_task_retirements` carries a state (`intended`, `archived`,
  `finalized`); retirement refuses while a reconciliation is open, re-validates
  current identity, team binding, and complete references (every retained wake
  and CI-repair row in any state) inside the transaction that records the
  intent, then archives and finalizes to exactly one receipt and event; a
  replay after the archive finalizes without a second effect, and a
  pre-existing external archive with no record is `already_retired`.
- **Adopted Sol identity is proven.** Adoption reads the persisted thread's own
  model and provider (`thread/read`), configures an unavailable identity
  through `thread/resume` and re-reads, refuses a mismatch, and stamps
  `model_verified_at` only after real proof; a read failure on a listed
  candidate fails closed (`MergerThreadUncertain`) instead of creating a
  duplicate.

## Sol correction 0bbc3600 (2026-09-11): what changed

- `recover-channel`'s final proof uses the hub-incarnation-aware registration
  predicate, so a registration orphaned by a newer hub incarnation is
  `unverified` (`registration_orphaned`); a live grant is reused only when its
  bound or peer-pending sidecar still satisfies the consumption rules.
- A Sol replacement is installed non-ready and becomes ready only through the
  real identity proof; a crashed startup adoption resumes through that proof;
  a mismatch or read failure leaves the channel uncertain, never ready and
  unverified. A replaced reconcile operation whose channel went uncertain is
  re-proven toward its recorded target and otherwise left retryable.
- Retirement intent and reconciliation claims exclude each other atomically in
  both orderings; only the owning operation may retire its former duplicate.
- Builder adoption restores the surviving channel's capability from its
  on-disk token and records the classic-seat and managed-launch evidence the
  hub requires, and an adoption awaiting registration is durably resumable:
  a later dispatch or daemon recovery re-reads the registration and activates
  the same cell exactly once, never starting another process.

## Sol correction 13d6e8dd (2026-09-11): what changed

- `recover-channel`'s final proof is one immediate transaction: the
  hub-incarnation-aware registration status, the exact registration row it
  names, the seat pid, and the frozen authority are read from a single
  snapshot, so a registration swapped between reads never yields a mixed
  success.
- Builder adoption binds the surviving seat at its PROVEN generation (read
  from the managed channel config's `HERMES_CONTROL_GENERATION`): the surface
  binding, the worker binding, and the seat package binding are created at
  that exact generation through supported transitions before the channel
  config is validated and the capability restored; an unprovable generation
  refuses with zero creation.
- Sol configuration completion is durable: naming, pinned placement, package
  binding, and goal set complete before the single `ready` commit, which also
  stamps `reviewer_channels.configured_at` (migration 0088); a ready row
  without it re-runs the idempotent effects on replay instead of being treated
  as configured.
- Startup adoption applies the retirement-intent and open-operation exclusion
  inside its reservation transaction and again before publishing; a recorded
  retirement intent whose target became current through a competing claim is
  never archived and closes as `superseded`, distinct from `finalized`.

## Regression coverage

- `tests/test_channel_recovery.py`: the full `recover-channel` call over the
  real `ChannelReconnect` and the real `ChannelTrustConfirmer` on a fake
  surface with the production dialog text, in both project shapes: dialog
  confirmed once and registered, a seat already past the dialog, unverified
  timeout and idempotent retry, already-registered rerun with zero writes,
  a refused gate, every refusal before any effect, identity drift under the
  watch, and crash replay reusing the live grant.
- `tests/test_channel_reconnect.py` `TestDeadSeatBoundary`: the dead-seat
  boundary grants a peer-pending or eagerly bound grant in both project
  shapes, writes the `boundary_kind='dead_seat'` audit row and the
  `channel.dead_seat_reassociated` event, refuses with zero writes when no
  seat, two seats, a stale pid reuse, or a foreign cwd is found, reuses a
  live grant, and consumes the grant like a reboot grant.
- `tests/test_lane_intent.py`: `recover-existing` names `recover-channel`
  for a closed or never-registered channel.
- `tests/test_codex_merger.py`: startup adoption of a readable prior Sol task
  in both project shapes, `Reviewer:` preference, irreducible ambiguity,
  archived-only recovery, `thread_references` across every binding table.
- `tests/test_sol_task_reconcile.py`: reconcile adopts the prior and retires
  the duplicate with generations preserved, already-authoritative and
  ambiguous shapes, crash replay, and every retirement refusal.
- `tests/test_builder_seats.py`, `tests/test_cells.py`, `tests/test_cmux.py`:
  prior-seat discovery, adoption at dispatch, ambiguity, unreferenced
  retirement and its refusals, workspace title and surface enumeration.
- `tests/test_handoff_permits.py` (on `infra-303-provisional-permit-fix`):
  ordinary owner with a session environment, valid replacement, and every
  invalid or stale provisional shape.

## Live acceptance

Runs only after merge and activation. One `recover-channel` call per managed
project Builder session followed by active exact-session registration and
semantic fetch/ACK of an ordinary managed event. Bounded ordinary Candidate
delivery in both projects through preserved Reviewer identity with exact
durable admission proof (turn item or queue receipt) and no duplicate task/
review identity. No verdict fabricated.

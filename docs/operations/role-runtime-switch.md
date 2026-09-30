# Role runtime switch: Claude <-> Codex, Opus <-> Fable

INFRA-579: an operator no longer flips a Merger or Builder's runtime by
hand. Edit the desired topology, opt the project in, and the daemon
converges the live seat to it, one step per tick, in either direction --
Claude to Codex or Codex to Claude for the Merger (`merger` lane), Opus
to Fable or Fable to Opus for the Builder (`implementer` lane). This
replaces the old one-way, hand-run Codex-to-Claude flip procedure; the
reconciler is symmetric and drives both directions through the same
mechanism.

For everything specific to running the Reviewer role on a Claude seat
once it lands there -- the hand-run flip procedure this reconciler grew
out of, the managed review lane, and the Ponytail review gate -- see
`docs/operations/reviewer-seat.md`.

## 1. Edit the topology

The desired role/runtime assignment lives in `config/roles.yaml`
(version 2). See `docs/operations/roles-topology.md` for the full file
shape (templates, assignments, required vs. optional). Change the
`runtime` (and, for the Builder, the model tier) a template resolves to,
then fail-closed validate the edited file before it is loaded:
`hermes-orchestrator roles validate --file config/roles.yaml`.

A bad file never takes the daemon down; it is refused here first.

## 2. Opt the project in

Reconciliation is off by default and opt-in **per project**. List the
project's key under `policy.role_drift_reconcile` in `config/policies.yaml`
(or `policies.local.yaml`):

```yaml
policy:
  role_drift_reconcile: [demo]
```

A project left off this list gets no reconcile episode and no launch --
the daemon only releases a merger switch fence an earlier episode left
behind (`replacing, merger_switch:*`), so a dropped project's old seat
keeps serving.

## 3. Let the daemon reconcile

Restart the daemon (`hermes-orchestrator daemon`) so it loads the edited
topology and policy. A topology edit also changes the seat-driven merger
split the daemon composed at boot, so the daemon's own split watch
detects this and asks for its restart rather than rewiring itself live --
restarting after a topology edit is expected, not a workaround.

Once running, the daemon drives every opted-in lane's drift, one step
per tick, through the same owners an operator used to invoke by hand:
`drain -> start -> move -> retire -> adopt`. The Merger hop runs over
`ReviewSeatRecovery.switch_in` (onto Claude) or the Codex switch (onto
Codex, through the App Server); the Builder hop runs over the existing
`request-rotation` + `rotate-lead` handoff. No manual per-hop command is
needed for either direction; the reconciler retries a blocked drain on
its own on the next tick.

## 4. Watch it

`hermes-orchestrator roles status --project <key> --json` reports each
lane's desired-versus-observed status: `adopted` with
`identity matches` once the live seat's runtime/model matches the
topology; otherwise the drift and which step the in-flight episode is
on. Omit `--project` to see every project.

## 5. Clearing a stuck switch

Two failure modes need an operator, not another tick:

**Merger (Claude <-> Codex): an unresolved thread/start record.** A
switch onto Codex records the App Server task it created; if that
record is left unresolved (`switch_thread_uncertain`), clear it once you
have confirmed which side is true:
`hermes-orchestrator roles switch-clear --project <key> --thread <task-id>`
asserts the named Codex task is really gone (archived or deleted) and
resolves exactly the record naming it; refused (`switch_start_has_task`)
if a record still names a task, or (`switch_record_not_found`) if none
does.

`hermes-orchestrator roles switch-clear --project <key> --release-fence`
instead releases the switch's channel fence (`replacing,
merger_switch:*`) so the old seat serves again, touching no thread/start
record -- a later tick re-fences if the topology still calls for the
switch. Nothing held exits 0 with `released: null`.

**Builder (Opus <-> Fable): an open rotation attempt that will not
finish.** Abandon it for good -- retires the never-registered
replacement seat, journals `lead_rotation.abandoned`, and returns the
cell to its incumbent:
`hermes-orchestrator rotate-lead --cell <cell> --abandon`.

Pass `--handoff <id>` to abandon only while that handoff is still the
cell's current rotation attempt; a stale one refuses `no_open_attempt`.

## The Orchestrator role is not reconciled

The reconciler above drives only the `merger` and `implementer` lanes.
The Orchestrator (Coordinator) role has no runtime-switch daemon path at
all today, and stays on its own manual lifecycle:

* A `kind: orchestrator` template on `runtime: claude-code` must declare
  an exact `profile` alias (`CLAUDE_CONFIG_DIR` has no other source for
  this role); `roles validate` refuses an omitted one. Letting this
  profile participate in dynamic leasing under a `lane_role:
  'orchestrator'` row instead of this static pin is a still-open
  follow-up.
* An assignment's `managed: false` takes the workspace out of the
  daemon's ownership: the daemon creates, adopts and respawns nothing
  for that role, and `roles status` reports the slot `unmanaged`. The
  CLI's own `orchestrator-workspace` actions (`ensure`/`smoke`/
  `adopt-binding`) refuse `orchestrator_unmanaged` the same way.
* While the role is still managed, `orchestrator-workspace adopt-binding`
  is the supported, explicit way to make a changed
  runtime/model/provider/prompt/`profile`/`unattended` in
  `config/roles.yaml` take effect on an existing binding. It is
  OPERATOR-run, from a shell OUTSIDE the Coordinator's own pane, with
  the daemon stopped; run from inside the pane it manages, it refuses
  `orchestrator_pane_marked` with nothing written. The pane's own job on
  drift is to report it and raise an operator decision, never to run
  this command or stop the daemon itself.

## Proof

`tests/test_role_drift_reconcile.py`:

- `test_merger_flips_claude_to_codex_to_claude_to_codex_with_no_hand_steps`
  -- through the daemon's own entry point, a Merger lane flips Claude to
  Codex to Claude to Codex with no hand-run step in between, each hop
  ending `adopted` / `identity matches` in `roles status --json`.
- `test_implementer_flips_opus_to_fable_through_the_rotation_handoff`
  -- the same, for a Builder lane, through the real `request-rotation` +
  `rotate-lead` handoff.

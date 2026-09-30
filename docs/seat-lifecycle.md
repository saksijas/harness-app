# Seat lifecycle

INFRA-548. A "seat" is one launched terminal worker (Builder, Reviewer/
Merger, Coordinator, ...) bound to a role, a package snapshot and a
credential store. This is a factual walk of launch → channel → account/
switching → compaction → meter exhaustion, taken from the modules cited;
see `docs/reference/state.md` / `docs/reference/events.md` for the full
generated table/event inventory.

## Launch

A seat is launched from a bound role-package snapshot, never from
whatever the role config happens to say at the moment: `role_packages.py`
gives an immutable, content-addressed snapshot (table
`role_package_snapshots`, bound per seat generation in
`seat_package_bindings`, both created by `0066_role_packages.sql`);
`seat_packages.py` binds one at seat provisioning/rotation; `
launch_packages.py` turns the bound `instructions`/`binding.model` into
the exact command-line inputs a launch grammar accepts (a durable file
path plus a validated model string) -- the one place a bound generation
reaches the provider boundary.

`seat_store.py` seeds a seat-private credential store immediately before
every launch: an account's STORED login (its Keychain item plus
`.claude.json`) lives in the account's own directory and is written only
by a deliberate native login there; a running seat never launches from
that directory. It launches from a SEAT-PRIVATE directory,
`<seat_root>/<slot alias>` (`profiles.SeatStoreLayout`), whose Keychain
item is a different item by construction (Claude Code names the item
after the launch directory). The stored login is read, never written, by
the seed step.

`cmux.py` owns the `cmux` CLI for launch, workspace and surface
operations, through its typed `CmuxControlPort` (the `cmux hooks` hook
relay in `cli.py` is the one other caller). `cmux_surfaces.py` owns the
durable cmux-side tables:
`cmux_activation_intents`, `cmux_classic_seats`, `cmux_surface_bindings`
(creating migrations `0129_review_lane_role.sql` and
`0028_classic_seats_and_lead_intake.sql`), and `project_cells`
(`0001_initial.sql`) is the durable current-worker record the daemon's
dead-lead and capacity sweeps read every tick (`docs/architecture.md`,
daemon-tick steps 3-9).

Review-lane checklist attribution rides along at package composition,
not launch: `seat_packages.py` embeds a `Project review checklist:
<path>` pointer (`CHECKLIST_POINTER_MARKER`, `seat_packages.py:237`) into
the `implementer`/`merger` role instructions (`CHECKLIST_POINTER_ROLES`,
`seat_packages.py:233`) when the project has one under
`config/review-checklists/` (`CHECKLIST_ROOT`, `seat_packages.py:227`) --
the checklist file itself stays live, editable data; only the pointer is
embedded.

## Channel

Once launched, a seat's `harness-control` MCP sidecar connects to the
Hermes-side Unix-domain socket server (`channel_hub.py`) -- the control
channel's one canonical presented name (`channel_names.py`, INFRA-394).
Delivery is persist-before-publish with compare-and-set transitions: an
event row exists durably before any byte reaches the socket, is unique
per (kind, packet, session), replays on every reconnect until
acknowledged, and acknowledges at most once. The daemon's own
maintenance tick both drives fresh delivery (`channel_hub.
publish_pending()`) and repairs anything that publish/nudge missed
(`fallback_stalled_channel_events()`, INFRA-238 Part 2) -- see
`docs/architecture.md` daemon-tick step 17. `channel_reconnect.py` and
`channel_restore.py` handle a channel whose socket-level session needs
to be rebuilt (a seat relaunch, a dropped connection) without losing
durable delivery state.

## Account and switching

`account_switch.py` (INFRA-370) switches a Builder seat's Claude account
in place while a running session continues uninterrupted: an unchanged
running `claude` process re-reads its profile's stored OAuth credentials
after its cache TTL (~35s observed) and continues the SAME session on
whichever account the store now names. The only lever is replacing what
the ONE Keychain item that process's `CLAUDE_CONFIG_DIR` resolves to
contains -- there is no supported "switch this running process to
another account" command. The switch is journaled durably through
`account_switch.begun` → `account_switch.destination_verified` →
`account_switch.bound`/`store_adopted` → `account_switch.completed` (or
`.rolled_back`/`.abandoned`); `docs/reference/events.md` lists the full
`account_switch.*` family.

Refusals (`refusals.py`) mid-switch:
- `rollback_pending` -- "a journaled account-switch rollback has no
  verified receipt yet; resume (or abandon) reconciles it first". Clears
  with `account-switch resume --switch-id {switch_id}`.
- `rollback_restore_failed` -- "the account-switch credential restore
  raised or did not read back; the intent stays durable and resume
  retries it". Same clear.
- `superseded_by_hand_back` -- "the seat was handed back to its own
  account after this switch wrote its mirror; nothing can be continued
  or rolled back". Clears with `account-switch abandon --switch-id
  {switch_id} --by <name> --reason <why>`.
- `switch_in_progress` / `account_switch_in_progress` -- a second switch
  attempt while one is already underway for the same seat/account.
- `adoption_uncertain` -- the destination account's verification could
  not be proven; see `account_switch.adoption_uncertain`.
  Clears with `account-switch resume --switch-id {switch_id}` (for
  `adoption_uncertain`, after one more successful seat turn; or
  `account-switch abandon`).

## Compaction

`context.py` (INFRA-169) tracks context pressure per worker session as
durable evidence in `context_evidence` and intervals in
`active_intervals` (both `0015_context_pressure.sql`), aggregating the
context percentage when
available, compaction itself, a rapid context refill right after a
compaction, explicit context errors, and behavioural warnings into one
sticky decision:

`healthy` → `prepare` (request a handoff draft, keep working) →
`rotation_pending` (assign no new subwork, wait for a safe boundary) →
`rotate_now` (invoke the acknowledged handoff flow).

A behavioural warning alone can never force rotation; a context error
bypasses the safe-boundary wait after an emergency checkpoint.
`docs/reference/events.md` lists `context.*` (generic state moves),
`context.measurement_uncertain` and `context.reset`. `rotation_queue`
(creating migration `0089_rotation_queue.sql`, written by `cells.py` and
`lead_rotation.py`) is the durable queue a `rotate_now` decision feeds;
the daemon's `lead_rotation_recovery()` step (daemon-tick step 2) finishes
a rotation whose incumbent process already exited, since closing its
cmux workspace also terminates any `submit-handoff` still running there.

## Meter exhaustion

Two distinct exhaustion families are ingested from a live seat's own
terminal tail, never from caller-supplied text (`cells.py`, INFRA-180,
`_record_monthly_spend_cap` at `cells.py:6970`):

- **Session/Fable limit** -- a weekly-budget exhaustion. The sanitized
  Claude stream exposes no reset horizon, so the conservative fallback is
  one full weekly cycle (`_FABLE_CAP_FALLBACK`, `cells.py:308`) -- the
  documented worst case -- never the flat hour a session limit keeps.
- **Monthly-spend cap** -- a hard, account-level exhaustion
  (`_MONTHLY_SPEND_CAP_DETAIL`, `cells.py:319`). The provider quotes no
  horizon that actually clears it (a same-message "session limit resets"
  clock is a DIFFERENT, unrelated family and must never be conflated with
  it), so the observation is recorded with no reset horizon at all and
  clears only through a newer authoritative provider observation --
  operator/account action is required.

`profile_capacity_observations` (creating migration
`0050_profile_capacity.sql`, written by `account_switch.py`, `cells.py`
and `cli.py`) is the durable record both families write to. The daemon's
`cmux_seat_capacity_sweep.tick()` (daemon-tick step 6) reads every LIVE
classic seat's own terminal tail each tick and ingests a generic
Fable/monthly-spend outcome through this identity-checked, idempotent
transition, so an exhausted seat rotates through the supported lifecycle
(typically an `account-switch` or a rotation) instead of sitting
exhausted with no durable evidence; `capacity_reconciler()` (step 7)
converges the same outcome from durable rows alone if a crash interrupted
ingestion after the terminal screen that produced it is gone.

## What this document does not cover

The per-role package/checklist composition rules in full: see
`seat_packages.py`. The cmux CLI's own argv grammar: see `cmux.py`'s
module docstring. Full state-machine detail for any one family above:
read the cited module: durable events and tables are the ground truth,
not this prose.

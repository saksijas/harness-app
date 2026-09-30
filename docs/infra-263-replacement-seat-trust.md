# INFRA-263 (reopened): the replacement seat's PID and trust after rotation

## The live regression (2026-09-09, PR2 generation 3)

A managed `rotate-lead` seated the replacement, but its managed launch
record carried `seat_pid = NULL` (cmux creates the workspace
asynchronously, so the ordinary launch boundary has no pid). The
supported `channel-reconnect` therefore refused `SEAT_NOT_ALIVE` for a
live seat with a healthy worker binding. The replacement also stopped on
the development-channel trust dialog: the retiring anchor's trusted
launch template was the pre-INFRA-291 wrapper-launched shape, carrying
the cmux wrapper's injected `--settings <hooks json>` pair, while the
managed launch (INFRA-291, `CMUX_CLAUDE_HOOKS_DISABLED=1`) legitimately
lacks it. The retiring anchor's runtime prompt path had also been pruned
with its superseded runtime. Both differences refused the automatic
rebind even though the measured channel artifact was byte-identical, so
the operator had to capture the prompt and press Enter.

## The change

- **Causal PID association.** After the replacement is seated and before
  the registration and trust waits, `LeadRotation` polls
  `process_identity.live_claude_root` for the single live `claude` root
  naming the replacement session and binds its pid to the newest managed
  launch record for that exact cell, session, and generation
  (`managed_launches.associate_seat_pid`, journaled as
  `managed_launch.seat_pid_associated`, never overwriting a different
  pid). No single root within the bounded window reports
  `phase="seat_pid"` as a pending rotation with the seat intact; a rerun
  resumes it. `channel-reconnect` falls back to that recorded pid when
  no registration ever existed, still proving it live.
- **Unchanged trust without a keypress.** The trust rebind recognizes one
  bounded launch-shape substitution: the retired cmux-wrapper
  `--settings` pair, and only when the seat's own managed launch record
  proves `CMUX_CLAUDE_HOOKS_DISABLED=1`. The wrapper document is
  recognized structurally (only `preferredNotifChannel` and `hooks`,
  every hook a `command` running the cmux binary's own `hooks`
  subcommand); anything else under `--settings` is drift and refuses.
  On that match the successor anchor persists the replacement's managed
  argv as the trusted template once (`template_migrated`), so later
  rotations and the hub's ownership proof compare against the managed
  baseline. The predecessor's runtime prompt path no longer has to exist
  on disk; the live path must.
  INFRA-579 S4 adds a second named migration, `binary_path_canonicalized`
  (also `template_migrated`, and journaled as `launch_template_match` on
  both `channel_trust_anchor.rebound` and `.adopted`): argv[0] alone may
  differ between the bare `claude` and a normalized absolute
  `.../claude`, and only when both resolve, over the code-owned managed
  search path, to the same real file. It carries the same managed-launch
  proof, is honored only by the rebind and adopt carry-forwards (never by
  the gate, restore, or seat-workspace checks). The stored template keeps
  the live argv's own spelling, so the strict gate that runs right after
  compares equal; readers that pick or normalize the binary spelling
  (restore's anchored-spelling choice) compare spellings through the
  shared managed-executable resolver
  (`process_identity.claude_tokens_same_executable`), never `realpath` of
  a bare name.
- **Exact active-seat proof (reviewer correction 60fa01a0).** The
  association is evidence only for the seat that is *still* the active
  lead. `associate_seat_pid` takes the exact cmux binding id the rotation
  was handed and, inside its own transaction, writes only while that row
  is `role = 'lead'`, `state = 'active'` for the same cell, session, and
  generation; the rotation re-proves the same identity from durable state
  before every probe (an observation is never carried across an awaited
  sleep), and `_journal_completed` re-proves it inside the completion
  transaction. A binding closed, replaced, or re-roled during the bounded
  waits acquires no pid evidence and no `lead_rotation.completed`; the
  rotation stays pending at `phase="seat_pid"` and recoverable, and a
  later rotation handed the real active binding completes once.
- **Fail-closed drift and rollback unchanged.** Content-digest drift,
  arbitrary argv drift, an unproven managed launch, or a refused rebind
  keep the existing visible confirmation path with the predecessor anchor
  still active; the rebind stays a single atomic transaction.

## Regressions

Wrapper-settings recognition and its refusals, matcher outcomes with and
without the managed-launch proof, pruned template runtime path, template
migration and gate/hub proof against the migrated anchor, drift refusal,
adopt with the flag, seat-pid association (success, pending, ambiguous,
unwired), reconnect fallback, and the confirmer's end-to-end rotation
without a receipt versus the preserved manual path.

# Recovering surviving seats after a reboot

The September 14 reboot preserved the Builder surface UUIDs but changed their
cmux workspace UUIDs. Harness resumed its durable ON state and delivered the
pending INFRA-331 review. The Builder could not receive the returned corrections.

## Causes and changes

- Startup tested the obsolete workspace/surface pair before searching for the
  surviving surface. It attempted a replacement even though the original agent
  was alive. Startup now attempts the existing trusted-seat restoration first,
  including active bindings. It retains the session, surface, and generation,
  requires one matching live workspace, and uses the existing transactional
  trust rebind rather than manufacturing a new launch.
- Workspace authority followed runtime trust rebinds only when the workspace UUID
  stayed identical. It now follows a recorded rebind of the same surface and
  verifies that the effective anchor names the current binding's workspace.
  Historical authority rows remain immutable.
- A later restart receipt omitted launch process and cwd fields. Once an earlier
  process has established workspace authority, a proven surface-owned successor
  can inherit that evidence after the predecessor is confirmed absent. Cwd,
  executable, package, cell, session, binding and generation checks still apply.
- Lane status selected the greatest generation, even when it was a failed
  replacement above a restored active binding. It now selects the active binding
  first, falling back to the latest generation when none is active.

## Separate executable change

The live Builder also resumed with Claude 2.1.271 while its prior process authority
named 2.1.270. This change deliberately does not treat a different executable as
the same process authority. A durable handoff and supported lead rotation preserve
INFRA-331 and its pending correction packets. An unrecognized development-channel
trust prompt requires operator confirmation; this patch does not bypass it.

## Verification

The regression tests cover restoration before replacement, retaining session and
generation, an incomplete launch receipt after a recorded workspace rebind, and
active-binding status precedence. Negative cases retain refusal for a live prior
process, foreign cwd, and missing trust-rebind evidence. Full live completion must
also prove the replacement channel registered and the pending corrections were
acknowledged; passing unit tests alone does not establish this.

## Manual confirmation during staged rotation

A further live check exposed a circular wait: rotation retains the incumbent
binding until replacement trust is recorded, but manual-confirmation capture
rejected that incumbent binding. Capture now ignores only this cell's incumbent
binding when the exact replacement has an acknowledged handoff and an unexpired
active permit naming both sessions. A registered incumbent, another cell's
binding, a revoked permit, or a mismatched incumbent still refuses. These checks
run again inside the capture transaction. Trust capture never promotes the
replacement binding or transfers work ownership; rotation still owns those steps.

## Incumbent exits during handoff

Dead-worker cleanup preserves an acknowledged handoff with an active permit,
including an expired permit that needs explicit recovery. This protection starts
before the replacement surface is inserted, closing the launch-window race.
The check runs in the retirement transaction, before closing bindings or releasing
leases. Incumbent process exit does not imply that its pending work is abandoned.

For cells already retired by older runtimes, `rotate-lead` can restore only the
recorded dead-worker retirement from `handoff_required`. It requires a still-active
permit, unchanged owner/worker/package/assignment/worktree lease, a replacement that is absent, residual, or terminal with a supported cleanup
receipt, and no conflicting lane, profile, or replacement occupancy. System OFF still refuses. Proof failure rolls back the state
restoration. The normal rotation then owns transfer and correction delivery.

Historical retirement also closed the incumbent binding and removed its profile
lease. Recovery restores that exact binding named by the retirement event (only
if still closed at the retirement timestamp, with no active lead) and its profile
reservation in the same proof transaction. This restores the normal transfer's
incumbent precondition; the staged replacement remains residual until the normal
seat swap commits. The regression now models all historical cleanup writes and
runs the real seat-swap boundary after recovery.

An expired but still-active permit may support prerequisite restoration only.
Recovery does not renew or consume it. Normal `prepare_takeover`, under the
exclusive rotation claim, re-proves custody and renews before staging or action;
revoked permits and changed custody still refuse recovery.

Residual cleanup uses a separate retention proof for an acknowledged pending
replacement. Permit expiry removes execution authority, but no longer makes that
workspace cleanup residue. Historical prerequisite recovery accepts an absent
replacement (acknowledged before launch), a matching residual, or the newest
matching terminal binding with a supported residual cleanup/loss receipt. It
never reopens a terminal replacement. Normal rotation must renew, restage and
prove trust and registration before transfer; prerequisite recovery neither
requires nor fabricates those later proofs. Arbitrary terminal transitions and
conflicting active/residual replacements refuse.

## Restaging an existing provider session

A replacement that ran before its workspace was swept already has a Claude
session. Before a staged launch, the seater checks for a unique nonempty
transcript under the exact profile and prior managed launch evidence joined to
the same cell/session/generation/profile terminal binding. That combination
selects `--resume` while preserving the frozen package and channel configuration.
No transcript keeps the fresh `--session-id` launch. Ambiguous transcripts or
history without matching managed ownership refuse before workspace creation.

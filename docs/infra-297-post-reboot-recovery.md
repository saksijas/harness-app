# INFRA-297: post-reboot channel re-association and immutable wake re-attestation

> **Superseded in part by INFRA-411 (2026-09-21).** Manifest identity is the
> manifest's **content digest alone**. No stat field -- `st_dev`, inode, size,
> `mtime_ns` or mode -- is compared as authority anywhere: not by
> `read_manifest_snapshot`, not by `register_wake`, not by the delivery,
> settlement or stall compare-and-sets. So a reboot, a remount, a state
> directory **restore** or a **relocation** needs no re-attestation and clears
> nothing: the wake simply proceeds. The `wake_deliveries.manifest_*` columns
> are still written (`NOT NULL`, useful diagnostics); nothing compares them.
>
> The `wake-reattest` command, `wake_reattestation.py` and its test suite
> were therefore **deleted** (INFRA-411 post-merge cleanup): no repair is
> needed, because the manifest's content digest is its identity. The
> `wake_reattestations` table is kept for the audit rows already written.
> Every mention of `wake-reattest` below is history. If you arrived here from
> a post-reboot symptom, the device is not your cause; read the refusal you
> actually got.

## Incident

After a proven host reboot, both managed Builder seats relaunched with their
existing durable sessions, exact cmux surfaces, profiles, role packages, and
adopted generations, but their Hermes-control intake channels did not
recover. `intake-poll` reported `channel_not_registered` or `hub_lost`, and
`channel-reconnect` refused `SEAT_NOT_ALIVE` because it preferred the dead
pre-reboot process identity recorded on the closed registration. Separately,
the pending OLD-3151 wake kept its event, candidate, digest, payload, inode,
size, mtime, and mode across the reboot while only the manifest's `st_dev`
changed, which `register_wake` treated as a permanent `event_conflict`.

## Post-reboot channel re-association (`channel_reconnect.py`)

`channel-reconnect --project P --session S` now carries a first-class reboot
path. When the newest registration for the exact (cell, session) is closed
and the recorded host boot time (`host_boot.read_host_boot_time`) is strictly
after that registration's `connected_at` (the closure itself may be recorded
later by the restarted hub, so `closed_at` after the boot is the normal
shape; live: boot 20:15:29, `hub_lost` closure 20:19:14), the closed row's
`seat_pid` and
`peer_pid` are pre-reboot evidence and are never used, even when a live
process happens to reuse one of those pids. The currently running seat is
re-proven through the active lead `cmux_surface_bindings` row for this
session and, first, the newest `managed_launches` seat pid at that binding
generation when it is post-boot and alive. In the live 2026-09-09 shape
that row is pre-boot (pid 63054, or none) and the only post-boot launch sits
at a lost generation with no pid, so the fallback is a fresh process scan:
the one live process whose argv is a `claude` launch naming exactly this
session as the token after `--resume` or `--session-id` and matching the
anchor's trusted launch template token for token, with a readable lineage.
Zero candidates refuse `SEAT_NOT_ALIVE`, two or more `SEAT_AMBIGUOUS`, and a
lost binding's launch row is never read. The evidence is recorded as
`process_scan:--resume <session>` in the audit row and grant proof.

The resumed seats currently have no hermes-control sidecar child (their
children are unrelated helpers) and the global gateway sidecar is never a
candidate because it is not a direct child of the seat. Exactly one valid
direct-child sidecar carrying the anchor's canonical entry path is bound
eagerly; two refuse `SIDECAR_AMBIGUOUS`; none leaves the grant peer-pending
(`sidecar_identity = 'pending'`). A peer-pending grant is consumed only by
an authenticated peer whose direct parent is the proven seat and whose
lineage matches the canonical anchor and session argv; a sibling under
another seat, a helper child, or the global sidecar never consumes it, and
an unconsumed grant expires as before. The seat is proven by its exact
session token, its exact `claude` executable, and its exact durable lead
cwd (the session's recorded `claude_lead` process lease cwd or the cell's
live fable worktree), never by the historical full launch template, which
the live resumed seats do not carry; a peer-pending grant is likewise
consumed by proving the peer carries the anchor's canonical entry, its
direct parent is the frozen seat pid naming the exact session, and that
seat still runs in the durable cwd. The cmux surface generation and the
worker-binding generation are different domains (live: 12 versus 4 for
agent-orchestration), so the package hash is proven at the one active
worker binding's generation for the exact cell, session, and profile, must
be non-null, and both generations are frozen into the grant and audit row.
The trust anchor and profile are frozen as before, and any identity drift
refuses with zero writes. Success writes the grant, one
`channel_reboot_reassociations` audit row, and one
`channel.reboot_reassociated` event in one transaction; the next role-owned
hook sidecar's registration then consumes the grant through the ordinary
authenticated route with no manual trust or keypress, and pending packets
replay through `publish_pending`. Without a reboot boundary the pre-existing
behavior is unchanged.

## Audited manifest device re-attestation (deleted)

INFRA-297 shipped `wake-reattest`, an audited rebind of
`wake_deliveries.manifest_device` for a pending wake after a reboot.
INFRA-411 made manifest identity digest-only, which left the command
nothing to repair, and it was deleted. Its `wake_reattestations` audit
rows and `wake.device_reattested` events remain as history.

## Pending-event replay safety (`assignment_supersede.py`)

A published assignment whose immutable instruction is known to be stale
(the INFRA-296 packet carrying the superseded universal 2 GiB Node ceiling)
is placed under a durable replay hold (`assignment-hold`). While held, the
channel hub never replays it and intake never fetches or acknowledges it.
The first-class `assignment-supersede` transition atomically re-proves the
packet's cell, binding generation, package, claim, and lease, supersedes
only that packet by compare-and-set, publishes a fresh epoch carrying the
corrected instruction with every other identity preserved, and releases the
hold naming the successor. Repeats are idempotent.

## Live acceptance

Live proofs run only after the reviewed source is merged and activated:
both project Builder channels reconnect under their preserved identities,
the OLD-3151 `dc92ca7` manifest is re-attested and its existing wake reaches
the PR2 Reviewer without rerunning Node, TypeScript, Next, or Vitest suites,
and INFRA-296 is superseded with the corrected instruction before it is
replayed. PR2 source and worktrees are not touched and no verdict is
fabricated.

## Live-shape proof (2026-09-09, state copy only)

An independent run of `channel-reconnect` with this code against a SQLite
backup of the live state (`/tmp/infra297-live-proof-yi0knp0m/state.db`;
the production database was untouched) granted both real seats through the
reboot path. Durable rows recorded there:

| Project | Session | Seat pid | Surface gen | Worker gen | Package | Sidecar | Seat evidence |
|---|---|---|---|---|---|---|---|
| agent-orchestration | 9eec08d5 | 1001 | 12 | 4 | non-null | pending | `process_scan:--resume 9eec08d5-… cwd=/Users/josystem/hermes-orchestrator-live` |
| pr2 | ed6b5862 | 1000 | 3 | 3 | non-null | pending | `process_scan:--resume ed6b5862-… cwd=/Users/josystem/Work/jo-loans-pr2-harness` |

Grants `7b1e8894…` (agent-orchestration) and `f59cd962…` (pr2) were minted
peer-pending with the recorded host boot time `2026-09-09T20:15:29+00:00`
as the reboot boundary, and one `channel_reboot_reassociations` audit row
was written per seat.

On the same state copy, `wake-reattest --no-retry` accepted the real
pending OLD-3151 wake `fable_ready-old-3151-dc92ca7c00b7-20260909T193634`:
digest, inode 317871307, size 2084, mtime, and mode 0444 were preserved,
only `manifest_device` moved from 16777234 to 16777231, audit row
`4c7d192c-3497-4ca6-8048-54a3ddfe27f8` recorded reviewer thread
`01a0685b…` generation 1 and the same boot time, and the wake stayed
`pending`. Production still carries device 16777234 and no delivery was
attempted. Consumption by each seat's next role-owned hook sidecar, the
production re-attestation with its single retry, and the INFRA-296
supersede are the live acceptance steps that follow activation.

## Rework (corrections 2c21da25 and c3fda0b5)

### The missing-sidecar case: `restore-channel` (`channel_restore.py`)

Live root cause (2026-09-09): after the reboot, cmux restored both
Builder surfaces with its own `agent-hook` resume binding (`cd -- <cwd>
... /bin/sh -c '"$(... CMUX_CLAUDE_WRAPPER_SHIM ...)" --resume <session>
--permission-mode bypassPermissions'`, no `--mcp-config`); the managed
relaunch at generation 13/4 that carried the channel was lost on
`channel_trust_unconfirmed` and left the canonical config files stale
(agent: config generation 13 against active surface 12 and worker 4;
PR2: config 4 against surface 3 and worker 3); and the anchors pin the
immutable entries of previous runtimes (d640..., f562...) while
`runtimes/ACTIVE` is 15b4df.... Claude Code hosts an MCP sidecar only
from its own launch configuration, so no process started later can
deliver a notification into such a seat, and the brief forbids
terminal/UI injection as a recovery route.

The one supported recovery is a relaunch of the SAME session in the
SAME surface with a canonical channel-bearing command composed by
Harness from durable state, so Claude Code hosts the sidecar itself
and the ordinary registration, notification, semantic fetch, and exact
ACK path applies. `restore-channel` is a thin composition over
`RestartStalledLead(require_stalled=False)` (the adopt-hooks shape):
the atomic no-active-children proof and renewable restart claim,
command validation, in-place `respawn_surface` at the same cell/
session/project/profile/binding generation/surface, managed-launch
record, and causal reconnect verification are reused verbatim;
children are never replaced; assignments, claims, leases, and child
records are not written. The seat's cmux resume text is never read.

Preconditions, all before any claim: an active lead binding; no active
registration; a prior registration that is durably closed (non-active
state, non-null `closed_at`, a hub close reason) with the host boot
time strictly after its `connected_at` (an orphaned still-active row is
refused even when a liveness classifier calls it non-live); exactly
one active trust anchor; no live process carrying the anchored or the
active entry under this session's seat; an active worker binding with
a package bound at ITS generation (the worker/package domain, proven
separately from the surface domain -- live 12-vs-4 preserved); and a
durable `managed_launches` command for the ACTIVE surface generation
that loads exactly the canonical config path plus the hermes-control
development channel (a `/tmp` path or the cmux agent-hook payload
refuses with zero respawn).

Under the exclusive restart claim (`RestartStalledLead` calls the
transition's command reader only after the claim): if the anchor pins
a previous runtime's entry it is carried forward with the existing
`ChannelTrustAnchors.rebind` content-equality check (same session/
workspace/surface/profile, the code-owned managed launch argv against
the trusted template, byte-identical entry, dist tree and manifest at
the ACTIVE entry); any drift refuses with zero mutation and the
predecessor stays (a crash after a successful rebind retries as the
idempotent already-rebound path). Then `ChannelLauncher.generate`
regenerates the canonical config and capability for the exact current
surface generation, project/cell/session/profile and the rebound
anchor's entry; the written file is re-read and re-proved field by
field; and the durable managed-launch command is respawned. Any
failure returns no command, so the restart machinery refuses with
nothing terminated and journals it (`channel_restore.*` events). After
a verified respawn the report records whether exactly one direct child
of the verified seat carries the entry and is the verifying
registration's peer.

### Frozen and revalidated authority (packet 2)

The reboot grant freezes `workspace_uuid`/`surface_uuid`/
`surface_generation` plus `binding_id` and `project_key`. The complete
authority (live cell owner/project/profile, the one active lead binding
with the exact id/session/workspace/surface/generation, the one active
worker binding, the package at the worker generation, the active
anchor) is re-validated on the insert connection; any drift refuses
`IDENTITY_DRIFT` with zero writes. Consumption re-proves the cell owner
and the frozen surface identity and applies the same post-reboot
predicate to prebound and pending sidecars alike: in a fresh scan
exactly one canonical sidecar in the seat's subtree, and it is the
direct-child peer.

### Holds, supersede, re-attestation, exact-event retry (packets 3-6)

* Hold enforcement: `_replay` and `_send_event` share the hold guard
  and the replay receipt counts only events actually sent; the common
  channel ACK transaction refuses `assignment_held` for composed and
  plain assignments before any write; the typed fallback excludes held
  assignment events at selection and re-proves the hold under its
  claim transaction before any signal; offers, fetch, and ack refuse
  held packets.
* Supersede re-proves the full identity (cell project/profile, worker
  profile/generation, package, claim project/issue/role, lease
  project/writer/cleanup, the hold row itself).
* Exact-event retry: `MergerTurnService.redeliver_pending_wake_event`
  is gated by `CodexMerger.releasable_exact_candidate` (this event only,
  reviewer free) so the targeted wake B is delivered while an older
  pending wake A for the same issue has zero owner/delivery effects.

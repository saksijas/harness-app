# INFRA-294: the composed target transition

## The defect

`target-issue`'s development lane used to publish an assignment packet
and materialize the issue's worktree lease as two separate operations.
During INFRA-278 targeting, a Builder ACKed a package-bearing
assignment before its lease existed, found no lease, and idled;
recovery needed a fresh epoch after a separate reconcile created the
lease. INFRA-239 reproduced the other half: epochs published with
`package_hash = NULL` that the seat could not act on. Both trace to one
root cause -- non-atomic ordering across claim, package, lease,
publication, and delivery.

## The composed transition

`issue_targeting.compose_issue_target` is now the **one supported
target operation** for the development lane, and every production
path runs it: the explicit `target-issue` CLI and the Stop-hook idle
dispatcher (`_dispatch_idle_lead`, the automatic path `queue-add`
reaches). The legacy `target_issue` (a lease-less, package-less
publication) is retired. In a single `BEGIN IMMEDIATE` commit it
re-proves every development-lane eligibility predicate (plus the
idle path's resource-freshness guard, on the same connection), resolves the seat's immutable role-package hash through
`worker_bindings` joined to `seat_package_bindings` (refusing closed on
no package, or a binding naming a different session), materializes or
validates the issue's dedicated worktree lease, opens the development
work claim, and publishes the assignment bound to that exact
`lease_id`.

Guarantees:

- **One commit for claim + lease + package assignment** -- the
  assignment is never durable without its lease.
- **Idempotent retry** -- the same (issue, cell, session) whose live
  assignment carries the seat's currently bound package AND names
  exactly the live lease's id returns the existing target with zero
  writes (`idempotent: true`). A `NULL` lease id is unknown, never a
  match.
- **Stale-epoch supersession never backfills** -- a live published
  assignment that cannot be acted on (package-less, foreign package,
  no lease id, a different lease) is superseded by CAS; its own
  provenance columns are never rewritten.
- **Only attachable leases** -- a lease in `reclaiming` (reserved for
  removal) or `reclaimed` is never composed on and never ACKed; only
  `active`/`checkpointed` are.
- **The exact-session ACK performs the transition** -- publication is
  not the transition. The sidecar channel ACK (`ChannelHub`) and the
  Stop-hook fallback ACK (`intake-ack`) run the lease-guarded canonical
  activation *inside the receipt transaction*
  (`acknowledge_target_in`): the packet is consumed, the issue moves to
  `in_development`, and the pending `In Development` effect is
  journaled in one commit; the Linear projection runs after it. A
  refused activation (unattachable lease, a queued issue on a packet
  with a `NULL` lease id, eligibility changed) rolls the whole receipt
  back -- the channel event, wake, and fallback delivery stay
  deliverable and the reply is `ack_refused`. `target-issue-ack` is the
  same protocol in its own transaction: a retry for a packet no ACK
  consumed, a no-op for one that was.
- **Daemon dispatch obeys the same contract** -- the daemon's classic
  dispatch (`ProjectCellService._activate_issue`) prepares the checkout,
  then registers the lease *inside* the activation transaction and
  refuses with zero writes unless the exact attachable lease and the
  seat's exact package are present. An existing packet is retained only
  when it is the complete composed target (exact package, exact lease,
  non-blank body, `target_contract.composed_packet_complete`); an
  incomplete legacy epoch is superseded, its row untouched, and a
  complete one published, including on resume. A valid acknowledged
  replay stays a no-op.
- **The ACK re-proves the composed identity** -- inside the receipt
  transaction the packet's package must equal the package bound to the
  cell's live worker generation for this exact session, the packet's
  immutable `seat_generation` must equal that live generation (a later
  generation may reuse the same session id and package hash), the
  packet must name its exact lease (replay included), the issue must
  still be admitted (or in development for a replay), and exactly one
  live lease must exist for the issue, be the packet's lease, and be
  attachable. A stale composed packet -- package removed or changed,
  binding retired or rotated, issue moved on, lease reclaiming or
  ambiguous -- is refused with the receipt rolled back. Composed
  packets are recognized from durable provenance (they name a lease and
  a package), never from the issue's current state.
- **Retry replays the original claim** -- an unchanged retry returns the
  exact claim the packet was composed with, only while it is still
  active, the lifecycle pair holds exactly (published with an admitted
  issue, or acknowledged with an issue in development), and the live
  cell, current session, and active profile lease are re-proven; a
  completed, closed, reassigned, or moved-on target is refused with
  zero writes, never re-claimed.
- **Existing leases are validated like prepared ones** -- repository,
  dedicated path, branch, forbidden checkouts, and a readable registered
  checkout on that branch are all re-proven; more than one live lease
  for the issue refuses; the lease identity is re-proven under the
  composing transaction.
- **Replay is derived, not remembered** -- the channel hub selects
  every `published` assignment with no acked/superseded
  `channel_events` row, so a crash between commit and delivery replays
  exactly once, never twice.

## CLI usage

```
hermes-orchestrator target-issue <ISSUE> \
  --project <P> --cell <C> --session <S> \
  --instruction "<text>" [--branch <BRANCH>] [--json]
```

`--branch` overrides the derived lane branch (`feature/<issue-id>`) for
an issue already on a differently named branch -- the same override
`bind_missing_issue_lanes` accepts. `--lane harness` is unchanged,
still routing to `target_harness_followup`. JSON output is the
assignment's own fields plus `lease_id`, `worktree_path`, `branch`,
`claim_id`, `package_hash`, `idempotent`, and
`superseded_assignment_id`.

## Migration 0080

`ALTER TABLE lead_assignments ADD COLUMN worktree_lease_id TEXT`,
`ADD COLUMN seat_generation INTEGER`, and `ADD COLUMN work_claim_id
TEXT` -- how a composed assignment names its exact lease, the seat
generation it was composed against, and the exact development claim it
was composed with. Claim, lease, package, and generation are one
contract: an unchanged retry and the strict ACK require all four to
still hold. `NULL` on every pre-existing row means unknown, never "no
lease", "any generation", or "any claim"; historical rows are never
backfilled.

# Administrative wake delivery (INFRA-401)

Canonical terms: "Merger" and `merger` below are the current-code names for
the canonical Reviewer Role; a "wake" is one registered candidate awaiting
review (`wake_deliveries`). Every CLI command, table name and event type
keeps its current name verbatim.

`wake-deliver-administrative` is the one supported, audited way to make a
registered candidate wake reviewable when the ordinary Reviewer delivery
cannot reach its seat. It replaces the hand edit of `state.db` that repaired
five wakes on 2026-09-20, and the hand edit of `reviewer_channels` back to
`ready` that preceded every one of those deliveries. The provider-neutral seat
port of INFRA-393 is on main; this command is the administrative fallback for
both routes (a Codex channel and a seat channel).

It has four forms:

| Form | Writes | Needs |
| --- | --- | --- |
| delivery (default) | one wake `-> delivered`; restores an `uncertain` channel in the same transaction | `--project --event --candidate --reason` |
| `--restore-channel-only` | `uncertain -> ready` for the same thread and generation, nothing else | `--project --reason` |
| `--requeue-stalled` | one wake `stalled -> pending`, so the daemon selects and publishes it again | `--project --event --candidate --reason` |
| `--list-pending` | nothing (a read) | `--project` |

## When to use it

Use it when all of these hold:

- A candidate wake is registered and sits `pending`, `claimed` or `stalled`.
- The ordinary delivery cannot succeed. The known case: Codex has no usage,
  the App Server refuses every turn start, and the wake's journal fills with
  `wake_admission.retry_pending` (`admission_uncertain`,
  `admission_unproven`, `admission_pending`, an owner refusal), the daemon
  records `merger.admission_catchup` with `delivered: false`, or the wake
  stalled (`merger.turn_stalled`, `merger.turn_start_failed`).
- A Reviewer that does not need Codex is ready to review it: an interim
  Claude Reviewer session that settles the verdict with
  `submit-review --thread --generation` against the project's current
  `reviewer_channels` binding. Verdict submission and `merge-settle` never
  needed Codex.

Do not use it to jump the queue, to retry a healthy delivery, or to move a
wake that is already delivered, admitted or settled. The command refuses all
of those.

## The command

```sh
hermes-orchestrator wake-deliver-administrative \
  --project <project-key> \
  --event <exact wake event id> \
  --candidate <full 40-character candidate sha> \
  --reason "<why the ordinary delivery cannot be used>" \
  [--operator <who is delivering>] [--json]
```

Read the identity from the durable row, never from memory. No SQL is needed:

```sh
hermes-orchestrator wake-deliver-administrative --project <project-key> \
  --list-pending [--json]
```

It prints the reviewer channel's state and, oldest first, every `pending`,
`claimed` or `stalled` wake: event id, issue, candidate sha, state, attempts,
age, the publication-journal state and pull request number for this exact head,
the id of a NEWER wake for the same issue, the sha the issue's live lease says
was submitted, a `stale` verdict with its reasons, and the supported command that
clears a stale wake:

| `stale_reasons` | Meaning | Clearing |
| --- | --- | --- |
| `newer_wake_for_issue` | A later wake is registered for the same issue. | Superseded by descendant submission (INFRA-389): the next daemon tick or `submit-review` retires the older wake when the newer sha descends from it. If it does not descend, deliver the older wake with this command and settle it `corrections_required`. |
| `lease_submitted_sha_differs` | The issue's live lease names another submitted sha: the Builder moved on. | `candidate-withdraw`, but ONLY when that command would really take the wake -- `state = 'pending'`, `attempts = 0`, and no `thread_id`, `generation` or `claim_token` (its own CAS, `candidate_withdrawal.py`). A `claimed` wake holds a live claim token and a `stalled` one keeps its thread and generation, so neither is offered it: `candidate submit` the current head from the lane instead; the descendant supersedes this wake. |
| `publication_refused` | The publication journal durably refused this head. | `candidate submit` a descendant candidate. |
| `publication_pending` | This exact head has no published pull request yet, so a delivery would refuse `PUBLICATION_PENDING`. | Same as that refusal, and it depends on the wake's state: `pending`/`claimed` clear by themselves; `stalled` needs `--requeue-stalled` (below). |

A stale wake no longer harms anything while it waits (see "Why the channel
went `uncertain`"): it is only retried at the catch-up interval.

To clear an `uncertain` reviewer channel when no wake needs delivering:

```sh
hermes-orchestrator wake-deliver-administrative --project <project-key> \
  --restore-channel-only --reason "<why the owner cannot prove it>" [--json]
```

`ready` is a no-op (`kind: already_ready`, nothing written); `uncertain`
becomes `ready` for the SAME thread and generation and
`reviewer_channel.administratively_restored` is journaled; any other state is
the `CHANNEL_NOT_READY` wait below. This form never rebinds a channel, writes
no receipt file and needs no live Codex owner.

To return a `stalled` wake to the queue so the daemon can publish and deliver
it again:

```sh
hermes-orchestrator wake-deliver-administrative --project <project-key> \
  --event <exact wake event id> --candidate <full candidate sha> \
  --requeue-stalled --reason "<why>" [--operator <who>] [--json]
```

One `BEGIN IMMEDIATE` transaction: the exact `stalled` row is compared-and-set
to `pending` with its claim cleared -- the same shape
`MergerTurnService._requeue_stalled_wake` uses -- and
`wake_admission.administratively_requeued` is journaled. A row that is already
`pending` is the idempotent no-op (`kind: already_pending`, nothing written);
any other state refuses `NOT_STALLED:<state>` with zero writes. It writes no
receipt file, delivers nothing, binds nothing, and needs no Codex, App Server
or desktop owner -- which is why it works when the operator `retry` intent
(`MergerTurnService.retry_stalled_wake`) does not: that one refuses `blocked:
<missing owner adapter>` before its own CAS when no owner endpoint answers,
and otherwise hands the requeued wake straight back to the delivery that
cannot start a turn.

The command is purely local. It opens no App Server, no GitHub client and no
Keychain item, and it never sends anything to a Reviewer. The Reviewer reads
the delivered wake itself (`MergerTurnService.outstanding_wake`, the same
read `submit-review` uses).

## What it writes

One `BEGIN IMMEDIATE` transaction:

- `wake_deliveries`: the exact `(project_key, event_id, candidate_sha)` row
  moves from `pending`, `claimed` or `stalled` to `delivered`, bound to the current
  channel's `thread_id` and `generation` (for a seat-routed project: the
  reviewer cell and the channel generation, exactly as for a Codex channel). The delivery claim
  (`claim_token`, `claim_expires_at`) and the dispatch receipt
  (`dispatch_key`, `dispatch_thread_id`, `dispatch_generation`,
  `dispatched_at`, `input_digest`) are cleared. `attempts` is unchanged.
  `admission_kind`, `admission_proof_json` and `admitted_at` stay `NULL`: no
  Codex turn proof is ever fabricated, which matches the five hand repairs.
- Lapsed claims of other wakes in the project are invalidated first
  (returned to `pending`, token voided), the rule every releaser follows.
- `seat_packets` / `channel_events` (seat-routed projects): when the cleared
  dispatch receipt names a seat packet that is still `published`, the packet
  and its open `HARNESS_PACKET_READY` signal move to `superseded` in the same
  transaction, so the seat can never fetch a packet for a row that no longer
  carries its receipt. A packet the seat already fetched (`received`) is
  terminal and left alone.
- `reviewer_channels`, when the channel is `uncertain`: it is restored to
  `ready` for the same `thread_id` and `generation` first, and one
  `reviewer_channel.administratively_restored` event (aggregate
  `reviewer_channel:<thread>`) records the prior state, the operator, the OS
  user, the reason and the delivered event id. The operator's explicit
  `--reason` on this audited command is the authority: `uncertain` only says
  that an earlier probe of the Reviewer's owner was inconclusive, and its one
  ordinary recovery (`merger-channel-reconcile`) needs that same owner alive.
  The daemon re-proves the owner at its next session open and flips the row
  again only if the evidence CONTRADICTS the binding. A refusal after this
  step rolls the restore back with everything else.
- `reviewer_channels`: `last_delivered_event_id` and
  `last_delivered_candidate_sha` are stamped, and `heartbeat_enabled` is
  recomputed, exactly as the ordinary success does.
- `events`: one `wake_admission.administrative_delivered` event on the
  wake's own aggregate (`wake:<project>:<event>`), actor
  `administrative_wake_delivery`. Its payload names the operator, the
  operator's reason, the prior state, the attempt count, whether a claim was
  held and when it expired, the cleared dispatch key, the merger runtime, the
  precondition that authorized the delivery, the channel's prior state
  (`channel_prior_state`), the journaled failure it relied on, the OS user that ran the command (`os_user`, recorded beside the
  free-text `--operator`) and the candidate's publication state and pull
  request number at delivery time (`publication_state`,
  `publication_pr_number`).

After the commit it writes a receipt file:
`<state_dir>/receipts/administrative-wake-delivery/<delivery_id>.json`.
No earlier administrative command wrote a receipt file, so this directory is
the convention. The receipt is derived only from the committed journal event.
It is written `0600` in a `0700` directory by write-then-rename with the file
and the directory fsynced.

Because the claim is cleared inside the same transaction, a daemon deliverer
that was still holding the old claim loses its own compare-and-set
(`state = 'claimed' AND claim_token = ?`) when it later reports success,
failure, a dispatch or a receipt clear. It writes nothing to the wake row (the
real adapter still journals its own `wake_admission.retry_pending`, and a lost
success records the channel's delivery-failure heartbeat, both harmless). If the daemon's
success commits first instead, the command refuses `ALREADY_DELIVERED`.
Exactly one of the two delivers the wake.

## Replay and recovery

Running the identical command again for a wake this command delivered is a
no-op. It returns the recorded result with `kind: already_delivered`, writes
no row and no event, and rewrites the receipt file if it is missing. That is
the recovery for a crash between the commit and the receipt. When the receipt
cannot be written (directory not writable, disk full) the command does not
fail with a traceback: it exits 3 and says that the delivery IS committed, the
receipt was NOT written and that rerunning the identical command rewrites it
(`--json`: `committed: true`, `receipt_written: false`, `receipt_error`,
`recovery`). Exit 1 is always a refusal with nothing written. A replay is
recognized from the journal event: the newest administrative event must name
the same candidate and the row's own thread and generation, and the row must
still carry no dispatch receipt and no admission proof. The replay also
reports `binding_current`: `false` means the recorded thread and generation
are no longer the project's ready reviewer channel (see the channel
replacement note below).

There is no administrative undo. A delivered wake leaves `delivered` only
through a submitted verdict, a channel replacement (which reopens it for the
new binding) or the existing delivered-wake recoveries, and
`wake-legacy-requeue` needs a live Reviewer RPC to prove absence, which a
dead Codex cannot give. Check the event id and sha before running the
command.

## What it refuses, and what clears each refusal

Every refusal exits 1 with a typed `refused` code and writes nothing (the
transaction, including the requeue of other wakes' lapsed claims, rolls back).
This command exists to clear stuck wakes, so it must not dead-end itself:
every code below has a supported clearing command, a bounded wait, or is a
state that needs no clearing. None needs a live Codex or a hand edit.

| Code | Meaning | What clears it |
| --- | --- | --- |
| `UNKNOWN_PROJECT` | The project is not configured. | Pass the configured project key (`config/projects.yaml`). |
| `REASON_REQUIRED` | The reason or operator is blank. | Pass a non-blank `--reason` (and `--operator`). |
| `REASON_INVALID` | The reason is longer than 500 characters, the operator longer than 100, or either contains control characters. | Pass one line of plain text. |
| `CANDIDATE_NOT_FULL_SHA` | The candidate is not a full lowercase commit sha. | Read `candidate_sha` from the row (query above). |
| `WAKE_NOT_FOUND` | No such event is registered for this project, including an event that belongs to another project. | Read `event_id` from the row. |
| `CANDIDATE_MISMATCH` | The wake is registered for a different candidate sha. | Read `candidate_sha` from the row. |
| `ALREADY_DELIVERED` | The wake is `delivered` by the ordinary path or by a different delivery. | Nothing to clear: the wake is reviewable. Settle it with `submit-review`. |
| `NOT_STALLED:<state>` | `--requeue-stalled` on a wake that is not `stalled`. `pending` is never refused: it is the idempotent no-op. | `claimed`: its claim lapses back to `pending` by itself. `delivered`/`admitted`: settle it with `submit-review`. Anything else is already settled; `--list-pending` shows which. |
| `NOT_DELIVERABLE:<state>` | The wake is in a state other than `pending`, `claimed` or `stalled`. | `admitted`: reviewable, settle it with `submit-review`. `completed`, `deferred`, `rejected`: settled, nothing to do. `review_held`: `review-resume` returns it to its original state. `publication_refused`: see `PUBLICATION_REFUSED`. |
| `ARGUMENTS_MISSING` (exit 2) | The form lacks a flag it needs (`--reason`; `--event`/`--candidate` for a delivery). | Pass it. |
| `PUBLICATION_PENDING` | The candidate has no published pull request to review against or to merge, so an `approved` verdict would have nothing to settle. Either the publication-journal row for this exact head is `pending`/`attempted` (it is queued for its pull-request slot, INFRA-404) or there is no row for it at all (it was never published). | Depends on the wake's state, and the refusal detail says which. `pending`/`claimed`: a WAIT with nothing to run -- the next delivery tick claims the row and publishes the candidate (publication reads GitHub, never Codex), and a live claim lapses back to `pending` by itself; rerun then. `stalled`: NOT a wait -- both selectors (`next_releasable_candidate`, `releasable_exact_candidate`) take `pending` rows only, so the daemon never sees it. Run `--requeue-stalled` (above) and rerun after the next tick. |
| `PUBLICATION_REFUSED` | The publication journal (`candidate_pull_requests`) durably refused this candidate's pull request, even if the wake row is still `pending`. | The Builder submits a descendant candidate (INFRA-389); `outstanding_wake` retires the refused wake once the descendant is registered. |
| `MANIFEST_INVALID` | The manifest file itself cannot be read strictly: missing, a symlink, writable, outside the state root, or not valid JSON. | Restore the file (the receipt and the journal name its path), or submit a descendant candidate. |
| `MANIFEST_MISMATCH` | The manifest's CONTENT no longer matches the registered wake: its sha256 digest, or the event id / candidate sha it names. The check is content-only (INFRA-411) -- the recorded `manifest_device`/`inode`/`size`/`mtime_ns`/`mode` columns are advisory and are NOT compared, so a reboot or a restore that renumbers them never refuses an unchanged manifest. | Nothing re-attests changed content: the wake is bound to bytes that no longer exist. `candidate submit` a descendant candidate (INFRA-389). |
| `CHANNEL_NOT_READY` | A WAIT. The reviewer channel is `replacing`/`configuring` (a replacement is in flight, so there is no binding a verdict could name) or does not exist. `uncertain` is NOT refused: it is restored. | `reviewer-seat rotate` finishes a seat replacement (`reviewer-seat bind` creates a seat channel); `sol-task-reconcile` finishes a Codex one. Rerun then. |
| `REVIEWER_HELD` | Another wake is `delivered`, `admitted`, under a live claim, or (seat-routed) `pending` with its seat packet out; the detail names it. One candidate is reviewed at a time. | Settle the named wake with `submit-review` (a seat-dispatched one: deliver THAT wake with this command first, or let the seat fetch it); a live daemon claim lapses by itself (bounded lease), then rerun. |
| `NO_RECORDED_FAILURE` | The merger runtime is `codex` and no delivery failure is journaled for this exact event. The ordinary delivery owns the wake. | Let the daemon attempt it (or the operator `retry` intent); a failed attempt journals `wake_admission.retry_pending`, which authorizes the rerun. |
| `SYSTEM_HELD` | The durable system hold is on. | `system-resume`. |
| `PROJECT_PAUSED` | The project is paused. | The operator `resume` intent. |
| `PROJECT_DECOMMISSIONED` | The project's team is retired. | Nothing to clear: a retired project reviews nothing. |
| `GRAPH_BLOCKED` | The work graph refuses this review; the detail carries the parked reason. | `work-graph inspect` names the blocking node; `work-graph set-state` or `work-graph reconcile` clears it. |
| `PREDECESSOR_AMBIGUOUS` | The project's next pending wake in release order (named in the detail) is latched `admission_identity_ambiguous`: it may hold a live Reviewer input. Only wakes behind it are fenced, never the head itself. | Run this command on the named predecessor first. That clears its retained input receipt and keeps the queue in order; settle it, then deliver this one. |
| `RECOVERY_CLAIM_LIVE` | A channel recovery is in flight for this exact reviewer binding and may replace it. | Wait: the claim resolves with the recovery attempt or lapses after 120 seconds. Rerun. |
| `CAS_DRIFT` | The row or the channel changed between the proof and the write. | Rerun. |

Exit 3 is not a refusal: the delivery is committed and only the receipt file
is missing (see "Replay and recovery").

## After the delivery

The Reviewer settles the wake through the ordinary path:

- `submit-review` with `corrections_required` delivers the correction,
  completes the wake and frees the Reviewer. The next `pending` wake becomes
  releasable. If Codex is still dead, deliver that one the same way.
- `submit-review` with `approved` enters the ordinary guarded merge path. The
  merge needs the candidate's pull request to exist, and it does: this command
  never publishes, so it refuses to deliver until the publication journal says
  the pull request is there (`PUBLICATION_PENDING`, below). The delivery event
  records which one: `publication_state` with `publication_pr_number` -- the
  candidate's own number when it is `published`, the aggregate's when it is
  `awaiting_integration_binding`.

The daemon does not fight the row. Startup recovery, admission catch-up and
`release_next_candidate` select `pending` rows ONLY (`next_releasable_
candidate`, `releasable_exact_candidate`); the retry commands act on `stalled`
rows only; and a `delivered` row holds the Reviewer, so the wake is not
re-dispatched or requeued. That same `pending`-only selection is why a
`stalled` wake whose head is unpublished needs `--requeue-stalled` before the
daemon can publish it.

Two things to know:

- An ordinarily delivered wake is marked `stalled` when a turn in the bound
  Codex thread ends without a submitted verdict. An administratively
  delivered wake is not: it has no Codex turn of its own, so
  `MergerTurnService.handle_turn` leaves it `delivered`
  (`awaiting_submission`) whatever ends on that thread: the daemon's own
  failing attempt, an input retained in the Codex queue that starts once
  usage returns, or a turn someone runs by hand. The check is the same
  predicate the replay uses (`administratively_delivered`).
- A `stalled` wake is itself deliverable by this command. The journaled
  stall (`merger.turn_stalled` or `merger.turn_start_failed`) is the
  recorded failure that authorizes it. If its head has no published pull
  request the delivery refuses `PUBLICATION_PENDING`, and for a `stalled`
  wake that is a dead end until `--requeue-stalled` returns it to
  `pending`: the daemon selects `pending` rows only, so nothing else ever
  publishes it.
- If the channel is replaced (new thread or generation) before the verdict is
  submitted, the next registration of the wake reopens it to `pending` for
  the new binding, exactly as it does for any delivered wake. Deliver it
  again against the new binding.

## Why the channel went `uncertain`, and what changed

Live evidence (agent-orchestration, 2026-09-20, read-only from the journal):
150 `merger.admission_catchup` records with `delivered: false`
(`publication_pending:open_pull_request_occupied`, then `admission_uncertain`
and `admission_pending`), followed by `merger.channel_recovery_attempted`
with reason `no_owner`. The Codex desktop owner was not running. Every
maintenance tick with a pending wake opens a Reviewer session, and the session
open proves a `ready` channel through the owner
(`CodexMerger.ensure_thread_owner_aware`). That proof treated MISSING evidence
(no identity probe, the probe raised, no owner resolved) like CONTRADICTING
evidence and moved the row to `uncertain`. The one recovery of `uncertain`
needs the same absent owner (`no_owner`), so the row stayed broken: every
`candidate submit` reported `channel_unavailable` and this command refused,
until someone hand-edited the row. One stale wake was enough to re-break it
every tick.

The fix deletes that flip instead of adding a guard. The proof starts no turn
and sends nothing, so there is no ambiguous remote effect for `uncertain` to
protect; it still fails closed (raises), and the delivery that follows needs
the same owner and records its own typed failure on the wake, which is what
authorizes an administrative delivery. Contradicting evidence (an owner that
reports another thread, model or provider) still moves the row to
`uncertain`. A back-off bound on wake attempts was the alternative; it would
have added state and still let the first attempts break the channel.

## Relation to INFRA-404

INFRA-404 makes "submitted, queued behind the open pull request, no
publication row yet" a common, healthy state for a fresh candidate rather
than a sign that something failed. So this command checks, before it
delivers, that the candidate HAS the pull request a verdict would settle:

- The row it reads is the publication journal's exact identity --
  `(project_key, repository, head_ref, head_sha, base_ref)`, its own unique
  key (INFRA-381 P5). The repository and base ref are the project's
  configured `github_repo` and `integration_branch`, the same pair the
  publisher was handed; the head ref is the wake's own immutable manifest
  branch. A publication for a SUPERSEDED candidate on the same branch is a
  different row and never counts for this wake.
- `published` (its own `pr_number`) and `awaiting_integration_binding` (a
  stack member of the live aggregate, whose number is the aggregate's
  `custody_pr_number`) are the two states that name a pull request. Both
  deliver.
- Everything else refuses `PUBLICATION_PENDING`, INCLUDING a head with no
  publication row at all. For a `pending` or `claimed` wake that is a wait
  with nothing to run: the daemon claims the row on its next delivery tick
  and the preflight publisher creates or adopts the pull request (GitHub
  only -- publication never needs Codex). For a `stalled` wake it is not a
  wait at all, because the daemon never selects such a row: run
  `--requeue-stalled` first. There is no exception for "no publisher
  configured": production always composes one (`build_merge_flow`), and both
  merger stacks require it.
- `refused` stays the separate `PUBLICATION_REFUSED` refusal, cleared by a
  descendant submission (INFRA-389).

## Relation to INFRA-393

INFRA-393 is on main: the role runtime is a topology setting, a `claude-code`
Reviewer is a seat (`reviewer-seat register|bind|rotate`), its channel row
carries the reviewer cell as `thread_id`, and the ordinary delivery reaches it
through a seat packet. This command works on both routes:

- The precondition `merger_runtime_not_codex` authorizes a delivery on a
  seat-routed project without a journaled failure; a Codex project still needs
  the journaled failure.
- The command decides "is the reviewer free for this wake" in ONE function,
  `claim_fence_in`, which consults the per-row hold (`_reviewer_is_held`) and
  INFRA-393's pending-row hold (`_seat_dispatch_holder`: a wake whose seat
  packet is published or received). It never delivers wake B while
  seat-dispatched wake A holds the seat; delivering A itself is allowed and
  supersedes A's unfetched packet in the same transaction.
- It never rebinds a channel. A seat replacement is `reviewer-seat rotate`.

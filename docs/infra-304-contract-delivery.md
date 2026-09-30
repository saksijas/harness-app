# How the review contract reaches a worker (INFRA-304)

`docs/review-contract.md` is the canonical, human-readable contract. A
worker never has to be able to read it: the operative half travels inside
the role package it is already launched or resumed with.

## The packaged asset

`prompts/review-contract.md` carries the condensed operative content —
sections 1 (per-operation fields), 2 (applicable cases, as a list rather
than a table) and 5 (what the Merger does with it). It is an ordinary
durable prompt asset, so it resolves exactly the way `claude-lead.md` and
`codex-merger.md` already do, through `runtime.resolve_prompt_file`: the
activated `runtimes/ACTIVE` artifact first, the stable checkout only
before any activation. `tests/test_review_contract.py` asserts the asset
and the docs sections stay in sync, so the two can never drift.

## Where it is embedded

`SeatPackageBinder._resolve_snapshot` (`src/hermes_orchestrator/
seat_packages.py`) appends the asset to the resolved `instructions` of
both contract-bearing roles (`REVIEW_CONTRACT_ROLES`: `implementer` and
`merger`) before the snapshot is hashed. Embedding at package resolution
time — not at any launch site — is what makes one change cover every
consumer:

- **Implementer.** The resolved snapshot's instructions are rendered by
  `launch_packages.render_instructions_document` into the immutable
  `instructions.md` that a classic seat's `--append-system-prompt-file`
  reads (`cmux_surfaces`, `cells`, and the one-shot rotation path in
  `cli._open_rotation_collaborators`). Nothing in those launch paths
  changed; which snapshot they resolve is covered by "What
  rematerialization resolves" below.
- **Merger.** `CodexMerger._resolve_bound_contract` renders the same
  bound instructions into the contract turn, so the reviewer's contract
  message carries it too.

The composition is deterministic and idempotent: a role outside the two,
instruction text that already carries the contract heading, or an
unresolvable asset all leave the instructions byte-identical, so a
deployment that never shipped the asset resolves exactly the packages it
resolved before.

## Adopting the new package

Package snapshots are immutable per seat generation, so an existing seat
never silently changes behavior. Adoption happens at a bounded
transition, and only at one:

- **Implementer seats** adopt at the `subagent-gate` PreToolUse boundary
  their own next managed child brief is dispatched through (see "The
  Implementer's safe continuation" below), and at their next ordinary
  replacement or resume, when a NEW generation is bound.
- **The Merger channel** adopts at its next REAL candidate intake.
  `MERGER_CONTRACT_VERSION` moved `fif-1` → `fif-2`, which is the only
  signal that a channel owes an adoption. `ContractAwareDelivery` (the
  one seam both a fresh admission and a queued release already pass
  through) prefixes that intake with the contract. An idle thread is
  never woken for it, and a busy worker is never restarted for it.

Neither one restarts a busy worker, increments a generation, or rewrites
an immutable binding. `SeatPackageBinder.adoption_state` reports the
difference from fields that already exist — what `preview_snapshot`
resolves now (desired), what the generation is OPERATING under
(delivered), and the `seat_package_bindings` row it was launched with
(`launch_content_hash`) — and writes nothing.

### The continuation lineage: what "adopted" means durably

An adoption is not an event payload. It is a durable package selection,
made through the existing binder and store, and it must survive a
restart, a resume, a post-compaction re-render, and a fresh process that
shares nothing with the old one but the database.

A seat generation's own `seat_package_bindings` row is the immutable
record of what it was LAUNCHED with, and rewriting it is exactly the
bounded-transition violation `RolePackageConflict` exists to refuse. An
adoption therefore APPENDS, in that generation's own **continuation
lineage** (`role_packages.continuation_seat_id`,
`RolePackageStore.adopt_continuation_in`): lineage generations 1, 2,
3 ... are the successive packages this running generation has adopted,
newest last, with the launch binding intact underneath.

`RolePackageStore.operative()` is what a contract/instruction rendering
path resolves: the newest lineage binding, else the launch binding, else
`None` for a genuinely unbound seat. Attribution reads — `bound()`,
`history()`, `package_binding.bound_package_in`, every provider-session
receipt — deliberately keep naming the LAUNCH package, which stays the
truthful answer to "what was this generation started with".

The lineage id is derived (`<seat_id>@<generation>#continuation`) rather
than simply `(seat_id, generation + 1)`, and that is load-bearing rather
than cosmetic. A merger thread id changes on every replacement, so
`generation + 1` would be free there — but an implementer seat keeps ONE
`cell_id` across rotations and its `worker_bindings.generation` simply
increments (`work_claims.WorkerBindings._bind_next_generation`). A
successor row written at `generation + 1` would therefore be picked up by
the next REAL worker generation: either silently attributing a package it
was never launched with, or — once live configuration moved on again —
raising `RolePackageConflict` from inside the rotation/transfer
transaction that calls `bind_seat`. One derived namespace keeps both
roles safe and both halves of the record separately readable.

Adoption is idempotent in both directions: re-adopting the package that
is already operative — whether that is the lineage head or the untouched
launch binding — appends nothing and returns the existing binding, so a
replayed continuation writes no second row.

### The Implementer's safe continuation

The classic Implementer is an interactive Claude Code seat in an operator
pane. Nothing in Harness re-materializes a running lead's
`--append-system-prompt-file` document mid-process, and the child brief
itself is prompt text the lead writes — `packet_admission` never reads,
stores, or logs it. So the guarantee the contract needs is the one the
design permits: **the resolved package instructions at the next
continuation**, reached before the next applicable child brief.

`cli.subagent_gate` is that continuation. It is the PreToolUse Agent hook
every managed launch registers (`hook_install`), it runs in the lead's own
hook process at the instant the lead dispatches a managed child brief, and
it is the ONE boundary such a brief passes through. Once a marked launch
has cleared the freeze check, the gate calls
`SeatPackageBinder.adopt_session_at_continuation`, which resolves the
caller's live seat through the durable `project_cells` / `worker_bindings`
join every lead hook uses and appends the adoption for that exact
`(cell_id, generation)`. It runs BEFORE the admission decision, so the
package is adopted whichever way the brief is ruled on, and the lead's
next brief is composed from the adopted package's instructions.

What this does not do: nothing is restarted, nothing is woken, no
generation is incremented, no worker binding is rebound, and the seat's
active work is untouched. An unmarked Agent launch never reaches it, so
the "an ordinary unmarked launch never even touches the state database"
property is unchanged.

Precisely: a lead that never dispatches another managed child brief and
never rotates adopts at its next ordinary replacement/resume, when a new
generation is bound — the same bounded transition as before. The gate
only guarantees the adoption can never be LATER than the next applicable
child brief.

The adoption and its journal entry (`seat_package.continuation_adopted`,
carrying the launch, desired and now-operative package hashes) commit in
one transaction, and the entry is written only when the operative package
actually changed, so a replayed continuation journals nothing.

### The boundary delivers or refuses

Adoption alone is not delivery. The lead composes the Agent `tool_input`
BEFORE the PreToolUse hook runs, so appending a package to the database
at that instant cannot change the brief the child receives; a gate that
then returned an empty success response would dispatch an uncontracted
brief while the ledger reported the new package delivered. That was the
defect Sol correction `10ef7694` named, and the boundary answers it with
one rule: **for a marked brief the ledger has admitted, the gate either
delivers the contract into the brief or refuses the brief. It never lets
an uncontracted one through.**

`cli._BriefContractPreparation` (the contract half of `subagent_gate`)
runs INSIDE the packet reservation itself — see "Delivered inside the
reservation transaction" below. A brief the ledger refuses is never
dispatched, so transforming it and journaling that transform as a
delivery would record something no child ever received; and a delivery
that fails must not leave a reserved packet behind for a child that never
launched. The continuation adoption still runs before the decision, so
the package is adopted whichever way the brief is ruled on. Then, in
order:

1. **Already contracted → admitted unchanged.**
   `seat_packages.brief_carries_review_contract` is the predicate: the
   packaged heading (`REVIEW_CONTRACT_MARKER`) *and* every required field
   label (`REVIEW_CONTRACT_BRIEF_LABELS` — entry point, state change and
   side effects, identity and revision checks, retry and recovery,
   refusal behavior, and the only-applicable-cases rule). Matching is
   whitespace-normalized on both sides, because the packaged asset
   hard-wraps its own prose and a lead that re-wraps the section it was
   handed has still delivered the contract. Such a brief is dispatched
   byte for byte as submitted: no transform, no second append, no
   journal entry.
2. **Uncontracted, and the input can be rewritten → TRANSFORMED.** The
   hook emits a Claude Code PreToolUse response —
   `hookSpecificOutput: {hookEventName, updatedInput}` — whose `updatedInput.prompt`
   is the submitted prompt plus the contract's brief section. Everything
   else in the submitted input (description, model, effort) is carried
   through unchanged. The section comes from
   `SeatPackageBinder.deliver_brief_contract`, which reads it out of the
   seat's own now-operative snapshot (`RolePackageStore.operative` →
   `brief_contract_section`) — never from `prompts/` on whatever checkout
   the hook process happens to sit in.
3. **Uncontracted and the input cannot be rewritten → REFUSED.** The gate
   exits 2 with a typed reason naming the missing section and the
   packaged contract, which Claude Code returns to the lead. The original
   is refused; only a corrected retry — the same brief carrying the
   section — is admitted. The same typed refusal covers a delivery that
   FAILS: an adoption or resolution error is never swallowed into an
   allow for an uncontracted brief.

### Delivered inside the reservation transaction

Sol correction `6fd70b63` named the ordering defect in the first version
of this boundary: the gate committed the ledger admission first and only
then attempted the delivery, so a transform that failed returned exit 2
over an already-committed reservation. `SubagentPackets.reserve`'s CAS is
one-way (`planned` → `reserved`, binding the tool_use_id), so the packet
kept the failed invocation's identity, its file/worktree claims and one
of its cell's child slots for a child that never launched — and the
refusal's own "only a corrected retry is admitted" instruction was false,
because the retry then found the packet no longer dispatch eligible.

There is no new mechanism for this. `reserve` already runs a caller
callable, `after(connection)`, inside the one `BEGIN IMMEDIATE` it holds,
and already documents that an exception from it propagates out
uncommitted with the whole reservation (INFRA-338 packet 3). So
`PacketAdmission.admit` takes an optional `prepare_brief(connection) ->
BriefContractDelivery | None` and composes it into that same `after`,
immediately after the dispatch-window close. On that one connection, in
this order:

1. the `planned` → `reserved` CAS, the tool_use_id binding, the measured
   reserved blobs and the `subagent_packet.reserved` event;
2. the cell's dispatch-window close;
3. the contract preparation — the already-contracted check, the
   continuation adoption, the resolved section, the computed transformed
   prompt, and the `seat_package.brief_contract_delivered` journal entry.

All of it commits together, or none of it does. A delivery failure — an
unresolvable package, an unreadable database, or the "uncontracted brief
with no structured-response sink" refusal, which lives in the same
callable precisely so that it too rolls back — raises, and `reserve`
rolls back every one of those writes. The gate then exits 2 with the
typed reason naming the missing section and the packet, over a packet
that is still `planned`, bound to no tool_use_id, holding no claim and no
child slot, with its dispatch window still open. The corrected retry is a
NEW tool_use_id against that same packet, and it reserves exactly once.
That is what makes the refusal's instruction executable in production
rather than only under a stub admission.

The one thing that does NOT happen inside the transaction is the emit.
The transformed prompt is computed and journaled there, and written to
the hook's stdout only after the commit, so Claude Code is never told to
run a brief whose packet is not durably reserved. An emit that then fails
is refused (exit 2) rather than allowed to dispatch the untransformed
input; that leaves an ordinary reserved packet with no child, which the
ledger's existing settlement/rejection paths already cover.

Because the delivery runs on the reservation's own connection, the gate
opens ONE database for the whole hook invocation and shares it between
the admission and the binder — a second connection could neither see that
transaction's uncommitted writes nor roll back with it. It is still
opened lazily, so an ordinary unmarked Agent launch never touches the
state database at all.

The same correction closes the way the defect hid: the gate refuses an
admitted brief whose contract hook never ran, so an admission
collaborator that ignores `prepare_brief` can no longer let an
uncontracted brief through. The tests for this path drive the real
`PacketAdmission` against a real planned packet; the always-allow stub
they replace is what made a stranded reservation invisible.

The boundary stays inert exactly where it has nothing truthful to say: an
unmarked launch, a session bound to no live development seat (an unbound
session, a retired generation, a harness-lane cell), and a seat whose
operative package carries no contract at all — a role outside
`REVIEW_CONTRACT_ROLES`, or a deployment that never shipped the asset.
Those are admitted exactly as they were before this boundary existed.

The transformed response carries only `updatedInput`: the gate rewrites
the brief but never settles the Agent permission decision, so the
operator's permission mode still governs whether the contracted launch
proceeds.

### What rematerialization resolves

`LaunchPackageMaterializer.for_seat` is the ordinary same-generation
materialization consumer: every restart recovery
(`CmuxSurfaceReconciler`), every resume, and the one-shot rotation path
in `cli` reach a running seat's instructions through it. It resolves
`RolePackageStore.operative` — the newest package this generation has
ADOPTED at a supported safe continuation, else its untouched launch
binding. Resolving `bound` here instead was the second half of Sol
correction `10ef7694`: an adoption was recorded as delivered while every
later rematerialization reverted the seat to the pre-adoption package.

Nothing about the launch record changes. The generation's own
`seat_package_bindings` row, its cell, its session, its generation and
its active worker binding are untouched, and every ATTRIBUTION read still
names the LAUNCH package: `RolePackageStore.bound`, `history`,
`package_binding.bound_package_in`, `CodexMerger._resolve_bound_contract`
(identity and goal), and every provider-session receipt. A generation
that has adopted nothing resolves byte for byte what it resolved before.

Launch IDENTITY also stays the launch binding's. An adopted package whose
role, runtime adapter or model differs from the one the generation was
launched under is refused with `continuation_identity_drift` rather than
silently relaunching a running worker as a different identity. A
continuation adoption only ever re-resolves the same configured role
binding, so this cannot arise from an adoption alone — it is the guard
that keeps it that way.

### The delivered body is the new one

`CodexMerger._contract_delivery_for` is the single place a contract body
is rendered, shared by the launch-time delivery, the real-intake
adoption, and the two receipt re-render paths
(`pending_wake_admission`, `completed_turn_stall`) that must reproduce a
dispatched message byte for byte. It picks the body from one durable
fact:

- channel already at `MERGER_CONTRACT_VERSION` → its own OPERATIVE
  package's body (unchanged INFRA-215 behavior: a bound seat is never
  affected by editing `prompts/` or config). For a channel that adopted
  at a real intake, that operative package IS the snapshot the adoption
  bound, so a restart, a resume and both receipt re-renders reproduce
  exactly the body that was delivered and recorded, byte for byte;
- channel not yet at it → the newly resolved desired package body from
  `SeatPackageBinder.preview_snapshot`, because replaying a frozen
  pre-contract package would adopt nothing at all.

Identity and goal deliberately keep reading the generation's own LAUNCH
binding (`_resolve_bound_contract`): those describe the worker that is
actually running, and an adoption must never restate a busy channel's
proven model or force it into replacement.

### What is recorded, and when

`record_contract_delivered` stamps `reviewer_channels.contract_version`
only after the delivery is confirmed, under the same compare-and-swap on
the exact `(thread_id, generation)` as every other per-generation
delivery fact. In that same transaction it persists the delivered
snapshot write-once and journals `merger.contract_adopted` with the
desired contract version, the delivered contract version, the delivered
package hash, the seat's own still-bound package hash and the hash the
channel is now OPERATING under — the durable desired-versus-delivered
record. The journal entry is deduplicated per `(project, thread,
generation, version)`.

The same transaction is also where the delivered snapshot becomes
operative: it is appended to the channel generation's continuation
lineage (`RolePackageStore.adopt_continuation_in`), so a stamp the
compare-and-swap refused writes neither the journal entry nor the
binding, and a confirmed one can never leave a receipt claiming a package
that was never made operative.

Replay is a plain pass-through: once `contract_version` matches, the next
intake is delivered as exactly the caller's own event, with one call to
the wrapped adapter, no prefix, no second nudge and no package
transition. An interrupted delivery records nothing, so the adoption
simply happens at the following real intake.

## What this deliberately is not

No policy registry, no standing reviewer, no idle wake, no forced
restart of a busy worker, and no rewrite of an immutable binding:
package history stays append-only and every transition is one a seat was
already going to make.

It is also not a new schema: the continuation lineage lives in the
existing `role_package_snapshots`/`seat_package_bindings` tables, under a
derived seat id, so there is no migration and no new column.

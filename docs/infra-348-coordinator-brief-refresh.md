# INFRA-348: refresh an ACTIVE Builder's brief from its delegated coordinator through the existing channel

`hermes-orchestrator assignment-supersede --graph-binding-revision` is
the supported way for a delegated coordinator to replace the brief of
an already-authorized, already-ACTIVE (acknowledged) Builder
assignment, through the ordinary channel, without touching a user's
unsent terminal draft and without relabeling coordinator text as
direct human input.

## The problem

`target-issue` returns an acknowledged packet idempotently — it can
never change a live packet's instruction body. `assignment-supersede`
already corrects a stale instruction, but only with a matching DIRECT
HUMAN origin: an approved `operator_decisions` row, or the native
`UserPromptSubmit` boundary (`--operator-decision` /
`--native-input`). A delegated coordinator overseeing the Builder is
neither of those — it is not the user typing into the pane, and it
holds no operator-decision record. Before this change there was no way
for a coordinator to hand an ACTIVE Builder a corrected brief without
either forging a human origin (never acceptable) or requeuing already
in-flight work (which would also drop the claim, the lease, and the
in-flight children this issue's assignment has already accrued).

## The rule

`supersede_with_corrected_instruction`
(`src/hermes_orchestrator/assignment_supersede.py`) gains a THIRD,
mutually exclusive origin: `graph_binding_revision: int`, together
with `instruction` read from the coordinator's brief text. The
issue's own `work_node_bindings` row (`execution_node ==
"issue:<issue_id>"`, resolved project-scoped through `work_nodes`)
must exist and its `revision` must equal the given value, read on the
SAME transaction as the supersede itself.

**Sol correction e9e57fda, packet 1: a matching revision integer is
never enough by itself.** The original shape here read `b.revision`
straight off any row whose `execution_node`/project matched and
trusted that integer alone — it never looked at the bound work node's
own `scope_hash`, so a node's deliverable, claims, authorization,
owner, or linked issue could drift *after* the revision was minted and
the same revision would go on authorizing arbitrary coordinator-brief
replacement text forever. The binding is now resolved through
`graph_lifecycle.current_issue_binding_in(connection, project_key=,
issue_id=)` — a small public wrapper around the SAME scope authority
`graph_lifecycle.observe_binding` already enforces elsewhere (stored
`scope_hash` vs. `scope_hash()` of the work node's CURRENT fields:
`project_key`, `issue_id`, `deliverable`, `authorized`, `optional`,
`owner_role`, `claims_json`). Every one of the following fails closed,
with zero writes, before the assignment CAS:

- no binding names this exact execution node/project → `SCOPE_UNBOUND`
- more than one candidate binding row (a malformed or duplicated
  project/execution binding) → `SCOPE_AMBIGUOUS` — never lets
  `fetchone` silently pick an arbitrary authority
- the binding's own `completion_json` fails
  `graph_lifecycle.validate_completion_policy_in` → `SCOPE_MALFORMED`
  (Sol correction 3bf22222, packet 2 — see below; not merely unparsable
  JSON, but also a parseable object that violates `bind_node_in`'s own
  completion-policy invariant)
- the resolved binding's `revision` does not equal the given value →
  `SCOPE_STALE`
- the resolved binding's stored `scope_hash` no longer matches the
  bound work node's CURRENT `scope_hash` (the node changed underneath
  a still-current revision) → `SCOPE_STALE` as well — the exact same
  "scope changed; explicit binding renewal required" authority
  `observe_binding` applies to graph reconciliation

That durable, just-renewed binding — `hermes-orchestrator
work-graph bind` at an expected revision, INFRA-336's already-supported
coordinator operation — **is** the coordinator's authorizing act, and
renewing a drifted binding (another `bind_node`/`bind_node_in` call at
the node's current revision) mints a fresh revision whose `scope_hash`
matches the renewed scope, restoring the refresh path under that new
revision. No new authentication framework, approval workflow,
registry, or messaging service is added.

Test fixtures build this binding through the SUPPORTED composition —
`project_work_graph.WorkGraphStore.upsert_node` plus
`graph_lifecycle.bind_node` — never a hand-seeded
`work_node_bindings` row with an arbitrary `scope_hash` string
unrelated to the bound node's own fields (the shape the pre-correction
test fixture used, and the exact shape `current_issue_binding_in`
would now catch as scope-drifted or malformed if it were ever produced
for real).

The successor is published with `instruction_provenance =
"coordinator"` (`lead_assignments.py`): text authored by the delegated
coordinator, bound to the graph binding revision and to the brief's
own SHA-256 — **never** conflated with `"human"`, and never routed
through `operator.instruction` (the global Orchestrator consumer's own
channel, which this change does not touch). Since INFRA-399 that
column is a **recorded label**, not proof of origin: targeting accepts
`coordinator` from a library caller too. Verified Coordinator origin is
only the establishing event described next, with
`origin_kind: "coordinator"` and the matching revision and brief
SHA-256; no consumer may grant authority on the column alone. The
`assignment.superseded_with_correction` event records
`origin_kind: "coordinator"`, `graph_binding_revision`, and
`brief_sha256` alongside the fields every origin already carries
(`successor_assignment_id`, `predecessor_state`, `instruction_sha256`,
...).

Every existing identity re-proof runs unchanged: the cell, its active
worker binding, the seat's package snapshot, the active development
work claim, and the un-reclaimed `fable`-written worktree lease are
all re-read live and must still match, exactly as for the human
origins. An acknowledged (running) packet is allowed for this origin
exactly like the two human origins (INFRA-327 Sol correction 393f72d5
C05-B) — the hold-based `published` path is unaffected. A durable
system hold or project pause refuses `SYSTEM_HELD` / `PROJECT_PAUSED`
with zero writes, for every origin alike (the same
`execution_allowed` / `project_pauses` predicate `issue_targeting`
reads).

### One completion-policy validator, not two (Sol correction 3bf22222, packet 2)

`current_issue_binding_in` originally called a binding malformed only
when `completion_json` failed to parse as a JSON object — it never
enforced `bind_node_in`'s own established completion-policy invariant
(exact `{"kind": "manual"}`, or exact `review_merged` keys with
non-empty strings and a review whose project/issue/reviewed-SHA
actually match). A *parseable but invalid* `completion_json` — e.g. a
drifted-in `{}`, an unknown `kind`, a `manual` policy with extra
fields, or a `review_merged` policy whose named review no longer
matches this exact project/issue/SHA — could therefore still resolve to
a "valid" `BindingAuthority` and authorize a coordinator successor, even
though `bind_node_in` itself would have refused ever writing that same
policy.

`graph_lifecycle.validate_completion_policy_in(connection, *,
project_key, issue_id, policy) -> None` is now the ONE place this
invariant lives, and both `bind_node_in` (establishing a binding) and
`current_issue_binding_in` (a coordinator refresh's scope authority)
call it — there is no second, looser definition of a valid graph
binding. It enforces exactly:

- `policy` must be a JSON object;
- `kind == "manual"` requires the object to contain exactly `{"kind"}`
  and nothing else;
- `kind == "review_merged"` requires exactly `{"kind", "review_id",
  "reviewed_sha"}`, each of `review_id`/`reviewed_sha` a non-empty
  string, AND a `reviews` row named by that `review_id` whose own
  `project_key`, `issue_id`, and `reviewed_sha` equal this exact
  project/issue/policy (the same identity proof `bind_node_in` already
  required);
- any other `kind` (or a non-object policy) raises `ValueError`.

`current_issue_binding_in` catches `ValueError` from this call (and
from the underlying `json.loads`) and re-raises it prefixed `"malformed
graph binding for ..."`, which `supersede_with_corrected_instruction`'s
existing `"malformed" in detail` translation maps to `SCOPE_MALFORMED`
unchanged — no new reason code, no new translation logic.
`bind_node_in`'s own behavior is unchanged (never weakened): it still
refuses the identical invalid shapes it always did, at the identical
point in its transaction, before any write.

### Binding identity, not just `execution_node` text (Sol correction eeea1057, packet 1)

`current_issue_binding_in` selected its candidate row by `n.project_key
= project_key AND b.execution_node = 'issue:<issue_id>'` and then
authorized it once the binding's own `scope_hash` matched
`scope_hash()` of the joined work node's current fields — but it never
checked that the joined node's own `issue_id` actually IS the
requested issue. `bind_node_in` requires exactly that identity before
it will ever write a binding (lines ~142-149: `issue is None or
node["issue_id"] != issue["issue_id"]` refuses the write) — but
nothing stopped a row already on disk from being changed at
`execution_node` alone, after the fact, by anything with direct write
access. A reviewer diagnostic reproduced this exactly: a valid,
scope-hashed binding minted for issue `INFRA-999`, with only its
`work_node_bindings.execution_node` relabeled to `issue:INFRA-296`,
went on to successfully authorize a coordinator supersede for
`INFRA-296` — the scope hash still matched the (unrelated) `INFRA-999`
node it actually described, and nothing re-checked that the node it
described was the node for the requested issue at all.

`current_issue_binding_in` now re-proves that identity itself, right
after resolving the single candidate row and before touching
`completion_json` at all:

- the joined `work_nodes` row's own `issue_id` must equal the
  requested `issue_id` — a mismatch (including a `NULL` link) raises
  `"malformed graph binding for 'issue:<issue_id>' in project
  '<project_key>': execution_node names issue '<issue_id>' but the
  node links issue '<actual>'"`, which
  `supersede_with_corrected_instruction`'s existing `"malformed" in
  detail` translation maps to `SCOPE_MALFORMED` — no new reason code;
- the requested `issue_id` must be admitted in this exact
  `project_key` (`admitted_issues`) — a missing admission raises the
  same "no graph binding for ..." wording the unbound case already
  uses, translated to `SCOPE_UNBOUND`.

Both checks run before any write and before the completion-policy
validator, so a mismatched or unbound identity is refused independent
of whether the stored `completion_json` would otherwise have been
valid. `bind_node_in`'s own node/issue-link check is untouched — this
closes the read side (`current_issue_binding_in`) to the same
invariant the write side already enforced.

### Shared-validator ordering: the identical-retry regression (Sol correction eeea1057, packet 1)

A related gap lived in `bind_node_in` itself: the identical-existing-
binding early return (matching `execution_node`, `completion_json`,
and `scope_hash` against the row already on disk) ran BEFORE
`validate_completion_policy_in` was ever called. If a binding's stored
`completion_json` were corrupted in place to a parseable-but-invalid
shape (e.g. `{"kind": "manual", "extra": "field"}` — the same
corruption shape `current_issue_binding_in`'s own `SCOPE_MALFORMED`
path defends against), an identical retry naming that SAME invalid
policy text matched the existing row byte-for-byte and returned it
untouched, never reaching the validator at all — a normal first-time
`bind_node` call for that same policy would have been refused. The
validator call now runs immediately after the node/issue-link check,
before the identical-existing-binding lookup, so a retry is validated
exactly like a first-time bind regardless of whether it happens to
match the row already on disk. Every other check keeps its existing
relative order: node lookup, issue-link check, (now) policy
validation, existing-binding lookup and identical-return, revision
check, terminal-scope check, then the CAS write.

### Freshness: a later human directive always wins

Freshness reuses `_require_controlling_origin` — and, through it,
`intent_revision.newer_human_origins` — **completely unchanged**. The
graph binding's own `updated_at` stands in for the moment the
coordinator origin became authoritative: any authenticated HUMAN
origin (a native prompt or an approved decision) newer than that
renewal refuses `PROVENANCE_STALE`. A later human directive is never
overwritten by an older coordinator brief.

### Idempotency

- **Replay against the original assignment id — tightened (Sol
  correction 3bf22222, packet 1).** The ordinary step-1 check (the
  newest `assignment.superseded_with_correction` event journaled
  against this exact assignment id) still fires first. Previously it
  returned `already_superseded` for ANY caller naming this assignment
  id, without reading the establishing event's own origin, revision, or
  brief — so a coordinator-origin replay naming a STALE revision or a
  DIFFERENT brief text against the ORIGINAL assignment id silently
  succeeded as `already_superseded`. Now, when THIS call itself names a
  `graph_binding_revision` (a coordinator-origin call), the establishing
  event's own `origin_kind`, `graph_binding_revision`, and
  `brief_sha256` must equal `"coordinator"`, the requested revision, and
  `sha256(instruction)` respectively — an exact match returns
  `already_superseded` with zero writes; anything else (a stale
  revision, or the same revision with a different brief) refuses
  `SCOPE_STALE` with zero writes, even though the caller names the
  original assignment id. A call naming no `graph_binding_revision`
  (human-origin or origin-less replay) is **unchanged**: it returns
  `already_superseded` unconditionally, exactly as before.
- **Replay against the successor itself.** A successor is immutable.
  Calling `assignment-supersede` again against the CURRENT acknowledged
  packet, when it is ITSELF a `"coordinator"`-provenance successor
  published at this exact revision with this exact brief
  (`sha256(brief)` matches the establishing event's `brief_sha256`),
  returns it unchanged with zero writes.
- **Same revision, different brief.** The same graph binding revision
  naming a DIFFERENT brief against that successor refuses
  `SCOPE_STALE` — detail: *"renew the graph binding revision before
  publishing a different brief"*. A successor is immutable; a new
  brief needs a new graph binding revision.
- **Success receipts always report the DURABLE establishing origin.**
  Every idempotent (`already_superseded`) path above, and the fresh
  `"superseded"` publish itself, returns a `SupersedeOutcome` carrying
  `graph_binding_revision`/`brief_sha256` read from the durable
  establishing event or fresh successor — `None` unless that
  establishing origin was itself `"coordinator"` — never values taken
  from this call's own (possibly stale or unverified) arguments. The
  CLI (below) prints exactly these outcome fields.

### What this never does

- **No cmux.** `supersede_with_corrected_instruction` takes no cmux
  collaborator at all — it never reads a pane, never types into cmux,
  and never clears anything a user has typed. A pending, unsent
  terminal draft is cmux pane text this code path never touches.
- **No fake human origin.** The successor's provenance is
  `"coordinator"`, never `"human"`. `operator.instruction` (the global
  Orchestrator consumer's own channel) is never repurposed or written
  by this path.
- **No requeue.** The issue, cell, session, claim, lease, and children
  are all preserved exactly as they were; nothing in `lead_children`,
  `work_claims`, or `worktree_leases` is written by this transition.
- **No new authentication framework, approval workflow, registry, or
  messaging service.** The coordinator's authority is the durable,
  revision-checked graph binding alone.

## CLI

```
hermes-orchestrator assignment-supersede \
  --assignment <assignment_id> \
  --session <session_id> \
  --brief-file <path/to/brief.md> \
  --graph-binding-revision <N> \
  --reason "<why>" \
  --json
```

- `--brief-file` is mutually exclusive with `--instruction` (exactly
  one is required) — the handler reads the file's bytes as UTF-8 and
  passes that text through as `instruction`, unmodified.
- `--graph-binding-revision` is mutually exclusive with
  `--operator-decision` and `--native-input` (at most one authorizing
  origin; naming none records `instruction_provenance = "unknown"`,
  exactly as before).
- On success (exit 0) the JSON payload carries the outcome
  (`kind`, `prior_assignment_id`, `successor_assignment_id`), plus
  `instruction_provenance`. `graph_binding_revision` and `brief_sha256`
  are present only when the successor (fresh or replayed) was
  established with `instruction_provenance == "coordinator"` — the CLI
  prints these two fields straight from `SupersedeOutcome` (Sol
  correction 3bf22222, packet 1), never re-derived from this call's own
  `--graph-binding-revision` or brief text, which a replay call may not
  have re-verified at all.
- A refusal exits 1 and prints `{"refused": "<REASON_CODE>", "detail":
  "..."}` — the reason codes above (`SCOPE_UNBOUND`, `SCOPE_AMBIGUOUS`,
  `SCOPE_MALFORMED`, `SCOPE_STALE`, `PROVENANCE_STALE`, `SYSTEM_HELD`,
  `PROJECT_PAUSED`) plus every existing code (`NOT_PUBLISHED`,
  `SESSION_MISMATCH`, `NOT_HELD`, `IDENTITY_DRIFT:<field>`,
  `PROVENANCE_UNVERIFIED`, `CAS_DRIFT`).

## The PR2 fixture

Live fixture (PR2, untouched by this change): assignment
`d272b51533cd4c19bcc7afc732f6a9fe` (acknowledged) for issue
`1ALL-3276`, claim `7217612e018e474f9dc6a2c21d873d2e`, lease
`dbeed3f2c90a4b799759aa4a0959e844`. The coordinator renewed the
issue's graph binding to revision 2 (five added paths) and wrote the
brief to
`/Users/josystem/Work/pr2-harness-graph-2026-09-15/d2-compatibility-correction.md`.
The exact command:

```
hermes-orchestrator assignment-supersede \
  --assignment d272b51533cd4c19bcc7afc732f6a9fe \
  --session <PR2 Builder session id from work-context> \
  --brief-file /Users/josystem/Work/pr2-harness-graph-2026-09-15/d2-compatibility-correction.md \
  --graph-binding-revision 2 \
  --reason "D2 compatibility correction" \
  --json
```

**PR2 Helper verification:** the successor appears in `work-context
--session <PR2 Builder session id>` as the acknowledged assignment,
once the Builder's own channel ack lands (the successor is published
through the ordinary `LeadAssignments.publish_in` → channel-hub route,
identically to every other supersede outcome — nothing about how the
Builder receives and acks the packet changes).

## Channel receipt (Sol correction e9e57fda, packet 2)

The refreshed brief travels through the SAME normal channel every
other assignment does: `supersede_with_corrected_instruction` publishes
the successor via the ordinary `LeadAssignments.publish_in`, and the
existing `ChannelHub` repair tick / `notify_committed` fan-out picks it
up from durable state exactly like a fresh dispatch — nothing about
the wire path, the `HERMES_ASSIGNMENT_READY` envelope, or the ACK
protocol changes for a coordinator-provenance successor. Because the
successor still carries a `work_claim_id`, `package_hash`,
`worktree_lease_id`, and `seat_generation` (copied byte-identical from
the predecessor), its channel ACK is consumed through the SAME
composed-target activation (`issue_targeting.acknowledge_target_in` /
`cells.activate_admitted_issue_in`) an ordinary dispatch ACK uses, on
its replay branch (`admitted_issues.state` already
`in_development` — no fresh queue transition, no new claim, no new
Linear projection state).

`LeadIntakePoll.next_offer` (the Stop-hook fallback poll) still
surfaces the successor when no channel is registered, but an *offer*
is never delivery proof: `lead_intake.py`'s own contract is that only
a later explicit acknowledgement records delivery. Prior coverage
exercised only that poll and treated it as evidence of channel
receipt; it is now kept as explicit fallback-only coverage, and the
real registered-channel publish → receive → ACK path is exercised
separately (see below).

## Regression coverage

`tests/test_assignment_supersede.py::TestSupersedeCoordinatorOrigin`
covers: an acknowledged packet whose binding was minted through the
SUPPORTED `WorkGraphStore.upsert_node` + `graph_lifecycle.bind_node`
composition (never a hand-seeded row) at the current graph revision
publishing a `"coordinator"`-provenance successor with the
claim/lease/cell/session/package preserved; replay against the
original assignment id (zero writes, same successor); replay against
the successor itself with an identical brief (zero writes, idempotent);
the same revision naming a different brief (`SCOPE_STALE`); a stale
revision (`SCOPE_STALE`); a missing binding (`SCOPE_UNBOUND`); the bound
work node's `deliverable`, `claims`, `authorized`, or `optional`, or
`owner_role` drifting after the binding was minted — parametrized,
each refusing `SCOPE_STALE` with zero assignment/event writes even
though the revision integer is unchanged (the linked-issue case in the
same parametrization now refuses `SCOPE_MALFORMED` instead, per Sol
correction eeea1057 below); two candidate binding rows for the same
project/execution issue (`SCOPE_AMBIGUOUS`) and an unparsable
`completion_json`
(`SCOPE_MALFORMED`), both failing closed rather than letting `fetchone`
pick an arbitrary authority; renewing a drifted binding and using its
new exact revision to restore the successful refresh path; a newer
human native prompt (`PROVENANCE_STALE`); a paused project
(`PROJECT_PAUSED`); that `lead_children`/`work_claims`/
`worktree_leases` rows are byte-identical before and after; that
`LeadIntakePoll.next_offer` surfaces exactly the successor and never
the superseded predecessor (explicit fallback-only coverage, not
channel-receipt evidence); and that the composition takes no cmux
collaborator at all.

**Sol correction 3bf22222 additions** (same class, same file):
`test_replay_against_original_assignment_with_stale_revision_refuses_scope_stale`
and `test_replay_original_with_different_brief_refuses_scope_stale`
cover naming the ORIGINAL assignment id again with a stale revision, or
the same revision with a different brief — both `SCOPE_STALE` with zero
assignment/event/claim/lease/child writes, and the predecessor stays
`"superseded"`. `test_parseable_but_invalid_completion_policy_fails_closed`
(parametrized: an empty object, an unknown `kind`, a `manual` policy
with an extra field, and four invalid/mismatched `review_merged`
shapes) seeds a valid binding then drifts its `completion_json` by
direct UPDATE, and asserts `SCOPE_MALFORMED` with zero writes.
`test_review_merged_binding_authorizes_coordinator_refresh` confirms a
binding created through the supported `review_merged` composition (a
seeded `reviews` row matching project/issue/SHA) still authorizes a
coordinator successor.

**Sol correction eeea1057 addition** (same class, same file):
`test_relabeled_execution_node_refuses_scope_malformed_with_zero_writes`
reproduces the diagnostic exactly — a valid, scope-hashed binding
minted for a different issue (`INFRA-999`), then relabeled only at
`work_node_bindings.execution_node` to name this packet's own issue —
and asserts `SCOPE_MALFORMED` with the predecessor still
`"acknowledged"` and zero assignment/event/claim/lease/child writes.

`tests/test_graph_lifecycle.py` also adds
`test_bind_node_retry_rejects_identical_but_corrupted_policy` (Sol
correction eeea1057): after corrupting an established manual or
review_merged binding's `completion_json` to a parseable-but-invalid
shape by direct UPDATE, a `bind_node` retry naming that SAME corrupted
policy text raises `ValueError` from the shared validator rather than
returning the existing row untested.

`tests/test_graph_lifecycle.py` adds direct, `assignment_supersede`-free
coverage of the shared validator:
`test_current_issue_binding_in_authorizes_manual_and_review_merged`
confirms `current_issue_binding_in` still returns a valid, scope-valid
`BindingAuthority` for both supported compositions;
`test_current_issue_binding_in_refuses_parseable_but_invalid_completion_policy`
drifts a valid binding's `completion_json` (by direct UPDATE) through
the same eight invalid shapes and asserts each raises `ValueError`
matching `"malformed"`; and
`test_validate_completion_policy_in_enforces_bind_node_ins_own_invariant`
calls `validate_completion_policy_in` directly for both accepted and
refused policy shapes.

`tests/test_channel_hub.py::TestSupersedeCoordinatorChannelDelivery`
exercises the real registered-session `ChannelHub` harness end to end
for the coordinator successor: a registered sidecar receives exactly
the successor's `HERMES_ASSIGNMENT_READY` event (never the superseded
predecessor, which never gains a `channel_events` row at all), the
real wire ACK (`{"op": "ack", ...}` → `{"op": "ack_ok", ...}`) moves
the successor's `lead_assignments` row to `acknowledged` and leaves the
predecessor `superseded`; a repeated identical refresh returns the
same successor with no new `channel_events` row and nothing further
published; and, across a hub restart/reconnect, nothing replays (the
predecessor was never published; the acknowledged successor is
settled, not redelivered) while a lost-ACK replay (the sidecar retrying
its own ack) is refused (`ack_refused`), not double-applied.

`tests/test_cli.py::
test_assignment_supersede_brief_file_round_trips_coordinator_provenance`
covers the `--brief-file` / `--graph-binding-revision` CLI round-trip
and both new mutual-exclusion refusals.
`test_assignment_supersede_replay_reports_durable_revision_never_request_values`
covers the CLI replay case end to end: an identical repeat command
against the original assignment id returns `already_superseded` with
the same successor, and the JSON receipt's `graph_binding_revision`/
`brief_sha256` match the durable establishing values on both the first
and the replayed call.
`test_assignment_supersede_replay_with_stale_revision_refuses_scope_stale`
covers the two CLI refusal cases: the same command with a stale
`--graph-binding-revision`, and the same revision with a different
`--brief-file`, each exiting 1 with `{"refused": "SCOPE_STALE", ...}`.

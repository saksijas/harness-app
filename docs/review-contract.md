# Review contract for changed operations

This is the short contract a candidate must satisfy before the Merger
sees it. It exists because the correction rounds of 2026-09-15 kept
finding the same classes of defect one at a time: a happy path that
worked and an edge that did not. Every child brief for a change to shared
lifecycle state, a migration, or a multi-step external effect names this
file, and the Merger reviews against it. It is deliberately not a
universal matrix: apply only the cases that exist for the operation.

This file is the human-readable canonical source. It is not how a worker
receives the contract: the operative half (sections 1, 2 and 5) is
packaged as `prompts/review-contract.md` and embedded into both resolved
role packages — the Implementer's lead prompt and the Merger's prompt —
when a seat's package is resolved, so a checkout without this file still
carries the contract. See `docs/infra-304-contract-delivery.md`.

`docs/atomic-transitions.md` names the standard shapes (journal-is-the-
aggregate CAS, row-state outbox CAS) and their reference implementations
for the retry and recovery field below.

## 1. For each changed operation, state

- **Entry point.** The real production caller: the CLI handler, the
  hermes-command intent, the daemon tick, the route, or the service
  method another owner composes. A test that drives only a helper the
  production path never calls proves nothing about the operation.
- **State change and side effects.** Which rows change, in which
  transaction, and which events, intents, files, pushes, or external
  calls follow. Coupled changes commit on one connection.
- **Identity and revision checks.** What the operation compares before
  it writes: the exact durable identity (ids, shas, revisions, digests,
  linkage columns), never a timestamp, a first row, or "the row that
  happens to be open now".
- **Retry and recovery.** What happens on replay of the same input, on a
  crash between the durable write and its follow-on effect, and when a
  competing mutation lands first. Name the supported recovery operation
  when there is one.
- **Refusal behavior.** The typed reason, and what is written on refusal.
  Zero writes is the default for a refused mutation. An expected durable
  diagnostic or intent (a hold event, a quarantine record, an activation
  intent) is not a forbidden write when the contract names it.

## 2. Applicable cases, chosen per operation

Select the cases that can actually occur for the operation. Each chosen
case needs one test through the entry point above.

| Case | Question the test answers |
| --- | --- |
| Normal success | Does the entry point produce exactly the stated rows, events and effects? |
| Duplicate or replay | Is the identical input a no-op that returns the same result and writes nothing new? |
| Stale input | Does a stale revision, sha, token or binding refuse with the typed reason and zero writes? |
| Interrupted external action | After a crash between the durable write and the push, merge, launch or projection, does replay converge on one result without a duplicate effect? |
| Competing mutation | With two connections, does exactly one writer win at the compare-and-set and the loser refuse or retry? |
| Follow-on lifecycle transition | Does the next transition (settle, finalize, activate, decommission, retire) still find the state it expects, and can every reachable state recover? |

Skip a row when the operation genuinely cannot reach it, and say so in
the brief. Do not invent adversarial identities or hypothetical callers.

## 3. Examples from the 2026-09-15 corrections

Each row is a real defect the Merger found after a first implementation
passed its own tests. The fix was applied across every equivalent path in
one pass, not to the one site cited.

| Defect | Class | What the contract would have asked first |
| --- | --- | --- |
| Terminal settlement of a merged candidate retired a continuation assignment Hermes had published after the merge, so ordinary progress needed republication (INFRA-349). | Follow-on lifecycle transition; identity by timestamp | Which rows belong to this candidate's epoch? The answer was the assignment's durable claim linkage and the settlement instant, never "every live row for the issue". |
| Removing a prerequisite edge deleted the parent edge on the same endpoint pair, because edge identity was the pair alone (INFRA-349). | State change; identity | What is the exact durable identity of the fact being removed? Making kind part of the key, the delete, the event id, and the readers closed the whole class. |
| A corrected or stale founding review left an aggregate with stacked members that neither redesignate nor release could recover (INFRA-288). | Follow-on lifecycle transition; recovery | For every reachable aggregate and founder state, which supported operation moves it forward? The answer became a state matrix with typed holds for the operator-only cases. |
| The browser routes existed but the console was wired without the CLI's activation collaborators and Linear directory, so start-workers only recorded an intent (INFRA-284). | Entry point | Does the production composition reach the same collaborators as the CLI? One shared wiring module, composed by both, was the fix. |
| Wake admission proved the aggregate designation before its transaction and could commit a binding that release had already invalidated (INFRA-288). | Competing mutation | Is the authorizing row checked inside the same compare-and-set as the write? |
| A registry recovery predicate accepted any historical event whose entry digest matched, so a real update was reported as a replay (INFRA-284). | Duplicate or replay; identity | Is replay decided from whether the authoritative document changed, and is the event identity at least as strict as what it claims to bind? |
| Backfills used insert-or-ignore against a single-parent index, reporting success while a wrong parent stayed durable (INFRA-349). | Refusal behavior | Does every write path distinguish exact-existing, missing and conflicting, and report the true count? |

## 4. Pre-submission critique

For a change to shared lifecycle state, a migration, or a multi-step
external effect, the lead runs one bounded critique child before
submitting. It reads the diff and this contract, checks only the changed
invariants and their actual callers, and returns findings for the lead to
fix. It is not a second reviewer for trivial changes, not a recursive
chain, not a standing worker, and never a duplicate full-suite run.

## 5. What the Merger does with it

The Merger reviews the changed surface against sections 1 and 2 and
returns every reproducible finding on that surface in one batch. Unrelated
enhancements are deferred explicitly rather than folded into the round.
A candidate that names the skipped cases and why is reviewed on that
basis, not against the full table.

The Merger also holds every changed mechanism to one standard: simple and
repairable by agents. Flag, as a finding, (a) a fail-closed state with no
supported clearing command an agent can run from source-of-truth evidence,
(b) a refusal that should be queueing or waiting instead, and (c) layered
guards for cases that cannot occur. One simple check beats layers of guards;
prefer the correction that deletes a check to the one that adds another.

The Merger also prefers an existing pattern already proven in the codebase
over a new mechanism that does the same job differently. For any candidate
that adds a new mechanism -- a new table, state field, retry or poll loop,
cache, or derived-value computation -- the Merger searches for an analogous
existing one before approving (by name and by shape: similar refusal or
parked-reason strings, similar table or column names, similar compute-then-
compare patterns in neighboring modules) and records what it searched and
what it found, even when the answer is "searched, found nothing analogous".
A second representation of a concept the codebase already represents one
way is a finding; the candidate should extend the existing shape. Approving
a new mechanism with no recorded search is itself a finding.

The Merger also requires the e2e scenario for a covered command. A
change to a command that a scenario in `tests/e2e/` drives (issue claim/submit, review submit, merge
settle, merge ci-repair, ci-settle, start-lane, rotation and handoff,
reviewer-seat, restore-channel, roles status and the role-drift tick,
system-wind-down/system-resume) must run that scenario, green, as part
of its proof: `tests/e2e/test_issue_lifecycle.py`, `test_seat_lifecycle.py`,
`test_topology_change.py`, `test_wind_down_resume.py` or
`test_red_integration_branch.py`. A unit test alone does not prove a
covered command. The Merger treats a changed covered command with no
e2e run named in the brief as a finding.

## 6. Baselines and command chains

A baseline is evidence, never a skip or xfail list. A recorded baseline
carries, for one exact base sha:

- the exact command and test selection that produced it;
- the relevant environment and dependency fingerprint (interpreter,
  locked dependency set, and any host facts the selection depends on);
- each failure's signature (test id plus the assertion or error text);
- the raw result and counts (passed, failed, errored, skipped), and the
  candidate's own counts alongside them for comparison.

A baseline is reused only when all of those match. It is invalidated, and
the failure must be investigated rather than carried, when the candidate
touches the behavior a baseline failure exercises, when the signature or
the environment fingerprint changes, or when a new failure appears that
the baseline does not carry. A case the baseline never ran stays unknown;
it is neither passing nor pre-existing.

A dependent command chain stops at its first failed patch, test or merge
step, and a candidate is captured only from a tree whose prerequisites
all passed. A migration is checked for identity and content collision
with current main before capture; a captured migration is never silently
renamed.

A candidate that changes publication-slot semantics -- when the one open
pull request is opened, adopted, closed, or counted as occupying the slot
-- runs `tests/test_candidate_queue_slot.py`, which is the only suite
that models the whole slot end to end (INFRA-443 changed the close, no
selection named that file, and it sat red at 23/30 on main until
INFRA-462).

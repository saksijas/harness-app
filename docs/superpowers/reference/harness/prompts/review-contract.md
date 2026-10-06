# Review contract for changed operations

This is the operative half of the repository review contract, packaged as
a durable prompt asset so it is resolvable from the activated Harness
runtime alone. The human-readable canonical source is
`docs/review-contract.md`; this copy carries the same condensed operative
content (sections 1, 2 and 5 of that document) and is embedded verbatim
into every resolved Implementer and Merger role package, so a worker on a
checkout that does not contain `docs/review-contract.md` still has the
contract in front of it. It is deliberately not a universal matrix: apply
only the cases that exist for the operation.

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

- **Normal success.** Does the entry point produce exactly the stated rows, events and effects?
- **Duplicate or replay.** Is the identical input a no-op that returns the same result and writes nothing new?
- **Stale input.** Does a stale revision, sha, token or binding refuse with the typed reason and zero writes?
- **Interrupted external action.** After a crash between the durable write and the push, merge, launch or projection, does replay converge on one result without a duplicate effect?
- **Competing mutation.** With two connections, does exactly one writer win at the compare-and-set and the loser refuse or retry?
- **Follow-on lifecycle transition.** Does the next transition (settle, finalize, activate, decommission, retire) still find the state it expects, and can every reachable state recover?

Skip a row when the operation genuinely cannot reach it, and say so in
the brief. Do not invent adversarial identities or hypothetical callers.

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

# Builder/Merger duo check

`duo-check` answers two different questions in one fixed report:

1. Are the project's exact Builder and Merger endpoints usable now?
2. Did one exact candidate actually cross the durable review handoff?

Run it on the Harness host while the daemon and the project's managed Builder
sidecar are running. The project must already have its Builder and Merger role
packages bound.

Run the endpoint check alone:

```bash
hermes-orchestrator duo-check --project pr2 --timeout 30 --json
```

At a review-ready boundary, bind the check to the full immutable SHA:

```bash
hermes-orchestrator duo-check \
  --project pr2 \
  --issue OLD-3150 \
  --candidate 0123456789abcdef0123456789abcdef01234567 \
  --require reviewer-admitted \
  --timeout 30 \
  --json
```

Replace the example candidate with the exact full lowercase 40-character Git
SHA reported by the Builder.

`candidate submit` and `candidate-ready` apply the same exact-SHA
postcondition automatically. A delivered candidate exits successfully only
after its durable submission and current-Merger admission checks pass. Those
are the candidate-submit QUEUE ADMISSION boundary (INFRA-372:
`merge.GitHubIntakeGate.validate_enqueue`, run from
`emission.CandidateEmitter._intake`) -- at most one open pull request toward
the integration branch, this candidate's own-PR identity when it has one, or,
for a candidate whose branch differs from that one open pull request, only
that a LIVE aggregate designation (`'accepting'`, `'finalizing'` or
`'settling'`) names it. Queue admission never proves the full aggregate
identity, base ancestry or `'accepting'` state that stack membership itself
needs, and it never durably binds a stack member -- see
`docs/infra-288-stacked-candidates.md`. That fuller INTEGRATION admission
runs separately and unweakened (`merge.GitHubIntakeGate.validate`, via
`review_intake.CandidateAdmission`) only when the Merger actually admits the
candidate for review, at turn time and at settlement.
`candidate-ready` continues to accept a candidate deliberately queued --
whether behind an active review on its own branch, or durably enqueued
behind a live aggregate designation as a stack candidate awaiting
integration -- and reports `candidate_queued`; the fuller integration
admission is checked only when that wake is actually delivered.

The command always reports these checks in order:

- `builder_identity`: one active development cell, worker binding, cmux
  surface, and immutable role package agree.
- `merger_identity`: the ready reviewer task, generation, verified model, and
  immutable role package agree.
- `round_trip`: a fresh nonce returned through the live Builder sidecar, and
  the Merger endpoint answered. For a Codex-routed merger that is the exact
  Merger task answering a fresh `thread/read` through Codex App Server. For a
  seat-routed merger (Claude Code) no App Server is read: it is the durable
  seat check -- an active worker binding on the channel's cell that is the
  exact seat the ready channel names -- and a failure is `seat_unbound` or
  `seat_generation_stale`, each naming the bind command.
- `candidate_submitted`: the exact issue/SHA has both an immutable wake and
  complete captured provenance.
- `reviewer_admitted`: that wake has downstream admission proof tied to the
  current Merger task and generation. A wake in `delivered` state qualifies
  when its complete receipt-bound proof is present; the later `admitted` state
  records Reviewer intake and is not required at the submission boundary.
- `review_recorded`: a review outcome is tied to the same wake event.

For a Codex-routed merger, the Merger identity uses the task's App Server
`modelProvider` (`openai` for the current Codex client). ChatGPT authentication is proved separately through
`account/read.account.type`. A ChatGPT-authenticated reviewer therefore reports
`chatgpt` for its account and `openai` for its thread; the check keeps those two
protocol fields separate.

`--require` selects the minimum successful handoff stage: `endpoints` (the
default), `submitted`, `reviewer-admitted`, or `reviewed`. A required `FAIL` or
`BLOCKED` check exits 1. Invalid argument combinations exit 2. JSON includes a
top-level `green` boolean and marks each check's `required` status, so callers
do not need to infer policy from prose.

`--project` is required. Supply `--issue` and `--candidate` together or omit
both. `--timeout` defaults to 30 seconds and accepts values greater than zero
through 30.

The endpoint probe is non-destructive. Builder probe state stays in memory and
never reaches the model or durable ledger. The Merger probe is a read of the
existing exact task. Candidate checks only read durable state. A green endpoint
check therefore cannot hide a missing candidate submission: when `--issue` and
`--candidate` are supplied, `candidate_not_submitted` remains explicit.

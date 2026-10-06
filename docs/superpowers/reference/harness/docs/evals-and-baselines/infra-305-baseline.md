# INFRA-305: a controlled native-agent baseline, and who owns delivery

## Outcome

A small, reproducible baseline that can say whether a Harness change improves
useful delivery per unit of human attention, compute, and elapsed time. It is
built from the durable journal and the native transcripts that already exist;
there is no telemetry service. At 20 completed deliveries or two weeks, the
honest answer may be "insufficient evidence", and no rare safety control is
ever removed because a failure it guards against did not happen to occur.

## Evaluation design

**Resettable tasks with fixed starts.** `baseline.py` defines a manifest
(`config/baseline.example.yaml` is the template) of task fixtures: repository,
40-hex starting commit, environment and dependency lock, explicit acceptance
commands, the reset procedure, known external nondeterminism (host memory
pressure, network, provider capacity), difficulty, and any capability notes.
Repositories are allow-listed to the configured projects, so no PR2 workload
is ever manufactured for the baseline; ordinary PR2 canaries stay integration
evidence, never a controlled comparison.

**Versioned configurations.** `capture_fingerprint` records, read-only, what
a trial ran under: the native agent (model, effort, tool access), the active
runtime SHA (`runtime_activations`), a digest of every Harness config file,
the role-package policy hash the provenance layer already computes, the
model-tier and delegation policy, the bound role-package snapshots, a digest
of the prompt/skill files, and the task-fixture digest. Two trials are matched
only when their fingerprint digests agree.

**Matched arms.** A `native` arm (direct native-agent execution) and a
`harness` arm run the same task under the same model, tool access, acceptance,
and total compute/time budget (`TrialBudget`). Review and publication
obligations are counted on both sides. A capability the native arm lacks is
recorded on the trial as `capability_mismatch`, never attributed to Harness.

**Development versus held-out.** Each fixture carries its split. The manifest
records `split_frozen_at`; `held_out_digest` proves the held-out set is
unchanged since freezing, so tuning happens only against the development set.

**Accounting (C04, C05).** `baseline_scorecard.py` builds a per-issue
scorecard from the journal and the native transcripts, by POSITIVE
attribution: every root that may have spent on the issue (assignment,
incumbent and replacement sessions) is expected and reconciled against the
supplied transcripts; descendants are attributed through the session-scoped
child-to-packet binding and a child identified as another issue's is
excluded; costs a shared session cannot resolve are reported as shared, not
charged; missing, unreadable, or partially malformed transcripts are reported
as coverage gaps, never as zero, while a readable transcript with no usage is
a genuine measured zero; reviewer and control-root usage outside these
transcripts is an explicit "not covered" gap. Aggregate completeness is
true only when every expected implementation root and descendant is measured
cleanly (a partial scan never counts as measured) and the reviewer and
control roots are covered, which these transcripts never provide, so the
narrower `implementation_roots_complete` and `descendants_complete` flags
say what was actually measured; a transcript in an unsupported native usage
format is reported unsupported, never measured zero, and a malformed
envelope (a non-string record type, a non-object message or usage) counts
as a malformed line and can never abort the scan. Verification receipts
carry no issue identity and are listed as unattributed, never charged.
Stall consultations and remedies count for an issue only through positive
ledger identity; otherwise they are project-window observations reported as
unattributed, and a remedy that records only its execution instant is an
outcome with unknown duration, never a zero-cost measurement. Completed rotations are read from their durable
completion events, not from queue occupancy; recovery intervals are paired
only through the owning ledger link (consultation asked/resolved, remedy
executed) and an interval with no end is reported incomplete rather than
zero or invented. The scorecard covers: all root and descendant model use with
cached and uncached context separated (lead transcript plus every
`subagents/agent-*.jsonl` child transcript; requests deduplicated by request
id, keeping the last streamed usage line per request; windowed to the
issue's own wall clock because one lead and its children serve many issues
over a session), retries and correction rounds, orchestration/control turns split into
actionable and non-actionable receipts, verification receipts and repeated
identical verification, wall time, host resource samples, human decisions and
operator-actor events with coordination time, duplicate or doomed launches,
failed-launch reseats and rotations, and recovery time. Failed and abandoned
attempts count. Local compute is not free: it is in the same totals.

**Evidence rule (Sol correction ffeb367f C03).** The 20-delivery / 14-day
checkpoint is when the baseline is EVALUATED (`checkpoint_reached`), never a
claim of sufficiency. `evidence_sufficient` is true only when an explicit
`ComparisonRule` is met by CONTROLLED matched pairs: enough pairs, across
enough tasks and the held-out split, with complete costs on both arms.
Otherwise the summary reports counts, matched and unmatched coverage,
failures by arm, gaps, and uncertainty (per-arm completion rates with
intervals, cost distributions over controlled pairs) and stays
"insufficient". The absence of a rare failure never justifies removing the
control that guards against it.

**Matched identity and repeats (C01, C02).** A fingerprint's comparison key
excludes the capture timestamp (kept as provenance) and includes the shared
trial budget, so identical configurations captured at different times match
and a changed budget makes trials noncomparable. Trials carry a repeat
ordinal; pairs are formed per ordinal in both arms and every attempt is
retained, failures and costs included, with unmatched attempts listed. A pair
with a recorded capability mismatch, or with unknown costs or an unfinished
arm, is classified noncomparable rather than presented as a controlled pair,
so a capability difference can never read as a Harness effect. Repeat slots
are collision-safe (Sol correction e6af3889): the ledger assigns ordinals
under an exclusive lock, refuses an explicit duplicate, assigns legacy
ordinal-less rows on read in append order, and reports an on-disk collision
as an invalid slot rather than dropping either attempt. Completion rates are
reported for two labeled populations, controlled pairs only and all
attempts, never blended. `baseline-trial summary --manifest` evaluates the
split-based rule against the validated fixture context and reports the rule
and context used; without a manifest the split evidence is unavailable and
the result stays insufficient. The supplied manifest is BOUND to the
records' fingerprint evidence (Sol correction c2d3c500): `baseline-fingerprint`
registers each captured fingerprint with its task-fixture digest in a
registry beside the ledger, each trial record carries the fixture digest of
the fingerprint it was recorded under, and the summary evaluates split-based
sufficiency only over records whose fixture digest equals the supplied
manifest's; same-task-id records bound to a different fixture context are
reported as a separate mismatched cohort, records without provenance are
reported unverified, and neither is ever relabelled into held-out evidence.
Verification is LINKED through the registry, never trusted from a record
field (Sol correction 19c37b81): a caller-supplied fixture digest that
contradicts a registered fingerprint is refused at the library boundary
(`FixtureContextConflict`), a bare digest for an unknown fingerprint is
stored only as an unverified attestation excluded from sufficiency, and an
elsewhere capture verifies only after its FULL fingerprint document is
imported (`baseline-fingerprint --export` / `baseline-fingerprint-import`),
whose digest is recomputed from the imported comparison key so the fixture
context and the fingerprint are provably one.

## Operator entry points

`baseline-manifest-check`, `baseline-fingerprint`, `baseline-scorecard`, and
`baseline-trial record|summary|pairs`. All are read-only against the ledger;
the trial ledger is an append-only JSONL file under the state directory.

## Reconciling existing delivery and recovery owners

The native authorities of a delivery, each with exactly one owning transition
in this codebase. Nothing below is duplicated by the baseline; the baseline
only reads their durable receipts.

| Authority | Durable record | Owning transition(s) |
|---|---|---|
| Immutable Candidate / final SHA | `candidate_provenance`, manifests, `verification_receipts` | `candidate submit` (emission with INFRA-293 provenance gates); INFRA-315 SHA-bound verification (`verify`, `verify-check`) |
| Independent Reviewer Verdict | `reviews`, `submitted_verdicts`, `reviewer_fixes`, `lead_corrections` | `merger-turn`, `reviewer-fix`, `verdict-skew-recover`; owner-only admission (INFRA-318), exact input admission proof (INFRA-301) |
| CI checks | `ci_merge_ledger`, `ci_reconciliation_claims`, `ci_repair_wakes` | `ci-settle`, `ci-repair-merged`, `ci-repair-escalate`; branch-scoped custody (INFRA-249, INFRA-325) |
| Merge / publication | `merge_settlements`, `github_merge_effects` | `merge-settle`, `merge-reconcile`, `rework-lease-reconcile`, `candidate-withdraw` |
| Activation | `runtime_activations`, `activation_applies`, `config_adoptions` | `runtime-activate`, `config-adopt` (activation gate: checkout migration maximum equals live schema after the activating checkout migrates) |
| Completion | `admitted_issues`, `work_claims`, `lead_assignments`, `assignment_replay_holds`, `residual_dispositions` | INFRA-322 terminal ownership finalizer inside every Done path and `reconcile_terminal_ownership` on the settlement cadence; `completion-dispose` and `queue-complete` remain for genuine new scope only |

Desktop-owner (Sol/Codex) recovery is now narrowed to the gaps normal
capabilities cannot cover, each with a durable, idempotent owner:

| Gap | Owner | Status |
|---|---|---|
| Channel trust and registration after reboot | `recover-channel`, `restore-channel`, `channel-trust-*`, `channel-reconnect` (INFRA-303) | Done |
| Exact Reviewer input admission before recording delivery | `codex_queue` owner-start admission proof (INFRA-301) | Done |
| Owner-only reviewer admission from a desktop transcript | `codex_queue` owner-only branch (INFRA-318) | Done |
| Terminal transcript versus stale task-active | `wake-reconcile-terminal-turn` (INFRA-320) | Done |
| Completed admitted turn stalled | `wake-stall-completed-turn` (INFRA-317) | Done |
| Pending admitted wake without duplicate admission | `wake-pending-reconcile` (INFRA-316), `wake-legacy-requeue` (INFRA-314) | Done |
| Provider capacity, failed first launch, rotation | `provider-probe`, `rotate-lead`, `failed-launch-reseat` (INFRA-302) | Done |
| Stalled lead restart | `restart-stalled-lead`, `stall_consultations`/`stall_executions` | Existing |

Overlaps and dispositions, from evidence rather than new fixes here:

- **INFRA-296 (descendant-tree RSS, heavy Node serialization)** stays a hard
  host boundary at the managed launch and the host-wide `command-permit`
  serialization; `resource_samples` already records pressure. The baseline
  consumes those samples and adds no scheduler. No overlap to close.
- **INFRA-298 (own and recover every managed worktree)** overlaps with the
  worktree custodian chain INFRA-322 now drives at completion (`checkpoint`,
  remote proof, `reclaim`, `cleanup_owner`). Recommend relinking INFRA-298's
  "reclaim the completed issue worktree" requirement to INFRA-322 as done and
  keeping only the retention inventory and race coverage in INFRA-298.
- **INFRA-301 and INFRA-303** are Done and their transitions are the owners of
  admission proof and channel recovery; INFRA-305 records them, it does not
  redo them.
- **INFRA-302** is Done; its capacity/reseat owners are listed above and the
  scorecard counts their receipts as launch and recovery cost.
- **INFRA-315** provides the SHA-bound verification receipts the scorecard's
  verification section reads; **INFRA-318 and INFRA-320** are the admission
  and reconcile owners the recovery section reads.

Nothing in this issue dispatches work, changes live authority, or relaxes an
incident restriction; it only reads receipts those owners already write.

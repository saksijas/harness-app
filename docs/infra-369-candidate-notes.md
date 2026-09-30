# INFRA-369 candidate notes

Settle obsolete terminal packet residue through the ordinary lifecycle
reconciliation.

## Incident (read from a read-only `.backup` copy of the live db)

- Packet `1aeb1cc4…` on 1ALL-2704 (project `pr2`) returned at
  2026-09-16T04:31 with `returned_blobs_json = '{}'`, which means no
  measured result. Review `…-1all-2704-…` merged at `66118813…`, and its
  settlement completed at 06:39.
- `reconcile_terminal_ownership`'s legacy-residue pass then held
  `nonterminal_packet:1aeb1cc4…` on every tick. That kept the issue's
  acknowledged assignment live.
- A manual `reject_packet` at 2026-09-17T13:18:21 released it.
  `assignment.retired_terminal` and `ownership.terminal_settled` followed
  immediately.
- 1ALL-3283 then merged with its own returned `'{}'` packet (`11bb473d…`)
  and was held `scope_required` (`ownership_held:nonterminal_packet:…`).
  This is the same defect class.
- All three incident packets (`1aeb1cc4…` for 1ALL-2704, `11bb473d…`
  for 1ALL-3283, `66e30e5d…` for 1ALL-3278) are filed under project
  `pr2`. Their merged reviews, settlements and `admitted_issues` rows
  are under `pr2-reboot`.
- **This candidate does not auto-settle that live residue.** The
  same-project identity check holds every one of them, and no
  cross-project heuristic was added on purpose. The live residue in this
  cross-project shape (`11bb473d…`, `66e30e5d…`, still nonterminal on
  Done issues when the copy was taken) still needs an explicit
  `reject_packet`, which the lead will run. The finalizer holds such a
  packet with zero writes and names `reject_packet` as its next action
  (`test_cross_project_residue_holds_and_names_reject_packet`).
- The automatic path covers the same defect class when packet and review
  share a project: a returned `'{}'` packet returned no later than the
  merged sha was submitted.

## Design

The change extends the one canonical finalizer,
`terminal_ownership.settle_issue_ownership_in`. It adds no new
mechanism.

1. **Classification replaces the first-row packet hold.**
   `_classify_packets` reads every `planned`/`reserved`/`returned` packet
   of the issue, oldest first, with no writes. A `returned` packet is
   obsolete residue only when all three of these hold:
   - Its measured returned snapshot is exactly `{}`. At return, no
     allowed file differed from the worktree's commit, so no uncommitted
     result is waiting for acceptance. Anything the packet produced was
     already committed on the branch that merged.
   - Its `project_key` equals the settled review's `project_key`.
   - It returned (`updated_at`) at or before the merged review's
     `created_at`, i.e. when the merged sha was submitted for review.
     This is a **time proxy, not proof** that the packet's work is in an
     exact commit: no packet-to-commit linkage exists. `settled_at` was
     too late a cutoff: a packet returned between review submission and
     settlement could carry work the merged sha never contained
     (`test_packet_returned_after_review_submission_holds`).

   Every other packet holds `nonterminal_packet:<id>`, keeping the
   existing reason string.
2. **Terminalization happens only after every other hold passes.** This
   includes custody, acceptance, open reviews, corrections, children,
   work nodes, continuation proof, legacy claim association and
   `active_claim`. Obsolete packets then go `returned -> rejected` on the
   caller's connection, through `subagent_packets.reject_packet_in`. That
   function is the CAS core factored out of `SubagentPackets.reject`,
   which now calls it.
   - Each packet journals one `subagent_packet.rejected` event with
     `{reason: "terminal:merged:<review>", disposition: "obsolete_residue",
     review_id, merge_sha, prior_state: "returned", measured_files: 0}`.
   - The packet's evidence, blobs, invocation and linkage columns are
     untouched.
   - `OwnershipSettlement.rejected_packets` and the
     `ownership.terminal_settled` payload key `rejected_packets` record
     what was rejected.
   - A pass that only rejects packets counts as `settled`.
3. **Every hold names a next action.** `OwnershipSettlement.next_action`
   carries the supported command:
   - It is printed in the reconcile sweep's held line.
   - It is stored as `next_action` in the fresh-merge `completion_held`
     marker. The key is omitted when there is no next action, so existing
     markers keep their shape.
4. **Sweep selection.** `terminal_residue_issues` also selects `done`
   issues with no live ownership, but only when they have a packet that
   the finalizer could settle: `state = 'returned'`,
   `returned_blobs_json = '{}'`, the same `project_key` as the admitted
   issue, and returned no later than the newest merged review's
   `created_at`. Any other packet (planned, reserved, measured,
   late-returned, foreign project) is not selected. Such an issue keeps
   its one-time `next_action` through the existing fresh-merge
   `completion_held` marker, so a permanently held issue is not
   re-selected and re-printed on every tick
   (`test_permanently_held_issue_is_not_reselected_by_the_sweep`).

## Changed operations (review contract §1)

### `settle_issue_ownership_in` (packet classification + terminalization)

- **Entry points.** Three production callers reach it:
  - `ReviewService.reconcile_terminal_ownership`. This is the daemon
    tick (`cli.py` ~6317), `resume_settlements`, and `merge-settle`.
  - `ReviewService._settle_ownership_before_done_in`, on the fresh merge
    and on the projection-drift replay.
  - The `satisfy_acceptance` CLI path.
- **State change.** In the caller's single `BEGIN IMMEDIATE`, the
  packets go `returned -> rejected` alongside the existing assignment
  retirement, claim closure and hold release. There is one
  `subagent_packet.rejected` per packet and one
  `ownership.terminal_settled` per settlement.
- **Identity checks.** Each packet must satisfy all of these:
  - its `issue_id` is the issue;
  - its `project_key` equals the resolved review's project;
  - its returned snapshot is exactly `{}`;
  - it returned no later than the merged review's `created_at` (a time
    proxy for "before the merged sha was submitted").

  The review/settlement pair must match exactly (`_resolve_terminal_review`,
  unchanged). The CAS is `WHERE packet_id = ? AND state IN ('returned')`.
- **Retry / recovery.** A replay or restart finds the packet already
  `rejected`. Classification then sees no nonterminal packet, and the
  result is `already_settled` with zero writes. A competing reconciler
  serializes on `BEGIN IMMEDIATE`, and the loser gets the same outcome.
  If a crash happens before commit, nothing is written, and the next
  tick redoes the pass.
- **Refusal.** The whole settlement holds with zero writes. It does not
  reject obsolete siblings, retire assignments or release holds. The
  reason is `nonterminal_packet:<id>`, and `next_action` is set as
  follows:
  - `planned`: `hermes-orchestrator hermes-command --json '{"intent":
    "retire_packet", …}'`.
  - `reserved` (an active invocation): wait for `<tool_use_id>`'s own
    settlement. Once that invocation is proven gone, run `reject_packet`.
  - `returned` with an unrepresented result, a measured result, a NULL
    measurement, a return after the merged review was created, or a
    packet on a foreign
    project: run `accept_packet` with evidence if the result is in the
    merged work, else `reject_packet`. Either one is an explicit
    disposition, and the next ordinary pass settles.

### `terminal_residue_issues`

- This is a read-only selector for the sweep above. It now also matches
  `done` issues that have a settleable packet (returned, `'{}'`, same
  project as the admitted issue, returned no later than the newest
  merged review's `created_at`). Non-settleable packets are not
  selected, so their holds are not re-printed each pass.

### `SubagentPackets.reject`

- The behaviour is unchanged. Its body is now `reject_packet_in` with
  the default `from_states=("returned", "reserved")` and the payload
  `{"reason"}`.

## Applicable cases (review contract §2), all in `tests/test_infra369_packet_residue.py`

| Case | Test |
| --- | --- |
| Normal success: the incident, then an unrelated review settles | `test_incident_stale_returned_packet_settles_then_unrelated_review_settles` |
| Replay, restart, second reconciler | `test_replay_restart_and_second_reconciler_produce_one_effect` |
| Refusal: active invocation (with an obsolete sibling that stays put), sweep and fresh-merge marker | `test_active_invocation_is_refused_with_next_action_and_zero_writes` |
| Refusal: unrepresented result (measured, unmeasured, returned after settlement, conflicting custody), then the named command clears it | `test_unrepresented_result_is_refused_with_next_action_and_zero_writes[*]` |
| Competing mutation on two connections | `test_concurrent_reconciliation_has_exactly_one_winner` |
| Refusal: live cross-project shape (packet `pr2`, review/admission elsewhere) holds, names `reject_packet`, sweep skips it; explicit reject clears it | `test_cross_project_residue_holds_and_names_reject_packet` |
| Permanently held Done issues are not re-selected across sweeps; a settleable one settles once | `test_permanently_held_issue_is_not_reselected_by_the_sweep` |
| Packet returned after review creation but before settlement holds | `test_packet_returned_after_review_submission_holds` |

Skipped:

- **Interrupted external action.** The terminalization has no external
  effect. It commits in the same transaction as the ownership writes it
  rides with.
- **Stale input.** The operation takes no caller-supplied revision. The
  review and settlement identity checks are unchanged and covered by
  the existing INFRA-322 suites.

## Search record (review contract §5)

- **Obsolete dispositions.** Searched for "obsolete" in
  `residual_dispositions.py`, `completion_barrier.py`,
  `project_work_graph.py` and `lead_outbox.py`. The barrier's
  `obsolete` disposition is operator-recorded per issue and covers
  inventory. It is not a per-packet terminal state, so it was not
  reused for this automatic proof.
- **Packet terminal intents.** Found `reject_packet` (returned/reserved
  -> rejected), `retire_packet` (planned -> rejected), `accept_packet`,
  and `expire_orphans` (reserved with a proven-absent invocation ->
  failed). The CAS and event of `reject` were reused by factoring, not
  duplicated.
- **Other readers of nonterminal packets.** Checked `graph_lifecycle`
  (reserved and returned packets hold worktree claims project-wide),
  `builder_seats` (session references), `execution_occupancy` (reserved
  packets only) and `residual_completion`/`completion_barrier`
  (inventory). All of them see the terminalized packet as `rejected`, the
  same as after a manual `reject_packet`. None of them needed a change.
- **Linkage.** No packet-to-review or packet-to-commit linkage table
  exists, and `ReviewService` has no git reader. So a non-empty result
  cannot be proven merged, and it is refused rather than guessed.

## Caveats

- A packet with a measured, non-empty result still needs an explicit
  `accept_packet` or `reject_packet`. That is intended, not automated.
- The live incident residue (`11bb473d…` on 1ALL-3283, `66e30e5d…` on
  1ALL-3278; packets under `pr2`, reviews under `pr2-reboot`) is not
  settled by this change. The lead runs an explicit `reject_packet` for
  each. No cross-project heuristic was added.
- The review `created_at` cutoff is a time proxy, not proof that a
  packet's work is in the merged commit.
- A Done issue whose settleable packet sits beside a non-settleable one
  is still selected on each pass and prints its hold until the other
  packet is disposed of.
- Legacy Done issues whose only residue is a non-settleable packet and
  that have no `completion_held` marker get no automatic report; they
  are found only by inspection.
- The 1ALL-3356/3283 wake mismatch, where a different outstanding wake
  was coupled to this hold, is out of scope. Nothing here relabels a
  candidate or verdict.

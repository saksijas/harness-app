# INFRA-471 diagnosis: which worktrees the reclaim never finishes

Evidence: a `.backup` copy of the live `state.db` taken 2026-09-23 ~04:15 UTC
(read-only), plus the read-only `worktree-cleanup --report --json` for every
project configured in the daemon's repo root (`agent-orchestration`,
`harness-runtime-environments`, `harness-delivery-migration`, `harness-lab`,
`pr2-reboot`). The daemon runs runtime `13f02a6f`, which includes INFRA-386,
INFRA-454 and INFRA-465. Read-only git probes (`rev-parse`,
`status --porcelain`, `merge-base --is-ancestor`, with
`GIT_OPTIONAL_LOCKS=0`) predict what the sweep would do next.

## Premise check

The premise is partly right. The journal records only **two** deferral
reasons. One of them never clears. There are also two larger classes that
are never deferred at all. The sweep just never selects them, so nothing
ever writes a receipt for them. Both classes wait on a write that nothing
will make.

## 1. Deferral reasons recorded (`worktree.cleanup_deferred`)

All 24 deferral events ever journaled are on requested leases. No untracked
deferral has ever been written, because no `worktree.cleanup_candidate` has
ever been journaled (0 events).

| reason | events | leases | waiting for | clears on its own? | clearing command today |
|---|---|---|---|---|---|
| `assignment_live:<id>` | 21 | 2 (pr2-reboot 1ALL-3470, 1ALL-3474) | the issue's `acknowledged` lead assignment to leave `published`/`acknowledged` | **No.** See below | none |
| `sol_writer:sol` | 3 | 1 (pr2-reboot 1ALL-3568) | `writer_role` to return to `fable` | Yes. It did: the writer is `fable` again. The lease now reports `packet_pending:rework:…` because the issue was reopened (`in_development`, a live rework packet), and that clears when the packet settles | n/a |

**`assignment_live` on a done issue never clears.** Both issues were closed
by the operator with `queue-complete` (`issue.completed`, actor `operator`;
the evidence is an orphan tip replaced by another PR). `QueueService.complete`
and the shared Done transition close claims, retire rework packets, complete
the graph node and request cleanup. Neither one touches `lead_assignments`.
Only the terminal finalizer
(`terminal_ownership.settle_issue_ownership_in` ->
`LeadAssignments.retire_terminal_in`) retires an assignment, and only for a
**merged, settled review**. These issues have no review at all. No CLI
retires an acknowledged assignment (`assignment-supersede` publishes a
successor, it does not retire one). The same shape holds on two more done
issues with no lease (INFRA-284 since 2026-09-15, INFRA-423). Each lease has
been deferred every hour for 5 hours. Both checkouts are clean and their
HEAD `076bbd2a` is contained in `origin/<integration-branch>`. The
assignment row protects nothing here:

- the claims are closed;
- a live process would be `live_process`;
- uncommitted work would be `dirty`, and no project configures a recovery
  archive, so a dirty tree defers `archive_unavailable`;
- an unretained HEAD would be `no_retention_evidence`.

## 2. Never deferred, never reclaimed: leases of done issues with no cleanup request

The report calls these `eligible`, with no obligations. `reclaim_requested`
selects only `cleanup_requested_at IS NOT NULL`, and nothing will ever set
that. **15 leases:**

- **agent-orchestration, 10.** INFRA-382, 386, 394, 416, 426, 427, 428, 445,
  476 and 479. The issue rows all read `done` with
  `updated_at = 2026-09-22T23:40:35.000000`, which looks hand-typed. There is
  no `issue.transitioned`/`issue.completed` event for them, so the rows were
  written directly and not through `QueueService`. INFRA-454's finalizer then
  ran (for example, INFRA-479 `ownership.terminal_settled` at 00:00:16). But
  `_apply_transition` returns `ACCEPTED_NOOP` for an issue that is already
  done, so the cleanup request it makes on a Done write never fired. All 10
  are clean, and a `merged` review names exactly their HEAD, so the next
  attempt would reclaim them through `review_merged` retention.
- **pr2-reboot, 5.** 1ALL-2700, 3024, 3032, 3281 and 3359. These went done
  on 2026-09-20/21, before the runtime with INFRA-386's request hook went live
  (the first `worktree.cleanup_requested` is 2026-09-22T22:55). None of the
  five directories exists on disk or in `git worktree list`. The first
  attempt would converge them as `absent`, the existing c44c5c49 P2 path.

These leases wait for a `worktree.cleanup_requested` that is only written
when an issue *changes* to done. Every one of them is already done, so
nothing will ever write it. A supported command does exist: the
`request_cleanup` hermes-command enqueues every done issue's leases. But
nothing points anyone at it, and the report says `eligible`.

## 3. Never deferred: unnominated registered worktrees (report says `eligible`)

The untracked sweep acts only on paths a `worktree.cleanup_candidate` names,
and there are none. The report still labels each clean, unobligated,
unleased registered worktree `eligible`. That breaks the report's own
invariant (correction c44c5c49 P1: "what it calls eligible is exactly what
the sweep would act on"). There are 18 distinct paths; the three projects
that share `/Users/<operator>/hermes-orchestrator` each list the same ones:

- 9 lead scratch worktrees under a session scratchpad (`wt394s3`, `wt424`,
  `wt445a`, …). All `eligible`.
- 5 `<project-repo>` operator or `.claude/worktrees` checkouts. All `eligible`.
- 4 `held` on `live_process`: the daemon's own repo root, another project's
  lead worktree, `r490`, and `<project-repo>-pr2-reboot`. INFRA-465's hint already
  names only the unregistered pids for these. They clear when the process
  exits.

What reclaiming these would take (the INFRA-471 Linear outcome, and INFRA-386
F1 deliberately excluded it): the sweep would remove an operator's own clean
checkout of `main` (for example `<project-repo>-hmx70-main`) when nobody asked it
to. That trade is an operator decision, not a bug fix. See the notes.

## 4. Protected by design, never deferred: state-dir checkouts

28 of the 29 `state_dir/checkouts/<sha>` directories are registered in the
shared repo and reported `protected: state_dir`. There are also 30
`runtimes/` entries; `runtimes/ACTIVE` names `b791b75d`. They are not a
deferral. Nothing retries them, and the report says exactly why they stay.
Reclaiming the unreferenced ones (Linear acceptance 3) needs its own
reference proof over ACTIVE, launch, hook and trust anchor. That is out of
the smallest fix.

## What INFRA-454 and INFRA-465 already fixed

- **INFRA-454.** Of the 15 cleanup requests ever journaled, 13 are `issue.done`
  from the merged-lifecycle path (the other 2 are `issue.completed`). 12
  leases were reclaimed after 22:50. The request path works whenever the Done
  write goes through `_apply_transition`. It misses any issue that was
  already done (class 2), and it does not touch assignments (class 1).
- **INFRA-465.** This only changes the text of `live_process` holds (the
  kill hint names unregistered pids only, pinned by start time and command).
  None of the stuck rows above is a `live_process` hold. The 4 held
  untracked rows are, and they clear on process exit.

## Waiting on a fact nothing will write

| fact | waited on by | writer today |
|---|---|---|
| retirement of an `acknowledged` assignment on an operator-completed issue with no review | `assignment_live` (2 leases) | none |
| `worktree.cleanup_requested` for a lease whose issue was already done | 15 leases | none automatic (`request_cleanup` hermes-command, if someone knew to run it) |
| a `worktree.cleanup_candidate` for an unnominated worktree | 18 paths | `scratch-worktree add` and packet acceptance only, never after the fact |

## Smallest fix (implemented next)

1. **Delete the deferral that protects nothing.** The `assignment_live`
   obligation no longer counts an assignment whose admitted issue is `done`.
   On a done issue:
   - a continuation still holds through its own `claim_active`, which the
     finalizer keeps open;
   - a live process, dirty tree or unretained HEAD still holds on its own.
2. **Make the request self-writing.** `reclaim_requested` first requests
   cleanup for every live lease of the project whose issue is `done` and has
   no request yet (the same idempotent compare-and-set and
   `worktree.cleanup_requested` event, reason `issue.done`). Every entry point
   (daemon tick, `worktree-cleanup`, Linear reconcile) then converges class 2
   on its next pass.
3. **Make the report truthful for class 3.** An untracked row the sweep would
   never act on (not nominated) reports `unnominated` instead of `eligible`.
   Nothing is removed, and the decision to reclaim these is left to the
   operator.

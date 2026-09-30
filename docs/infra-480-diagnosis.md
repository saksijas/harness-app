# INFRA-480 diagnosis: the CI-repair reconcile twin strands a drifted intent

Base: `origin/main` f0b77c86 (INFRA-467), which contains INFRA-445
(8bc9c127) and INFRA-479 (8f33f4b3).

## 1. The strand (premise confirmed)

`AggregatePrCoordinator.reconcile` (src/hermes_orchestrator/merge.py:6079)
dispatches a live `ci_repair_custody` target to `_reconcile_repair`
(merge.py:6113-6115 -> 6199). The two bodies read the same pending intent and
probe the same live pull-request head, but diverge on the third case:

| live head                  | aggregate `reconcile` (merge.py:6148-6180)            | `_reconcile_repair` (merge.py:6235-6267)       |
|----------------------------|-------------------------------------------------------|------------------------------------------------|
| == intent head             | `_record_member_in` -> `intent_completed`             | same, `table=CUSTODY_REPAIR` -> `intent_completed` |
| == prior head              | clear intent -> `intent_cleared`                      | clear intent (custody_id-scoped) -> `intent_cleared` |
| neither                    | clear intent -> `intent_superseded` + `moved_branch_next_step` (INFRA-445) | **no write** -> `head_drift`, "the intent is left pending" |

The aggregate side clears in one statement for BOTH non-landed cases
(merge.py:6149-6157) and only then branches on the report; the repair side
clears only inside the `== prior_head` branch (merge.py:6235-6259) and returns
`head_drift` at merge.py:6261-6267 with no write.

What makes the leftover pending intent a dead end:

- `CiRepairCustody.abandon` refuses `intent_pending` while
  `intent_state != 'none'` (src/hermes_orchestrator/ci_repair_custody.py:1280-1286).
- `prepare` refuses a pending intent, and a drifted repair head is refused
  by `prepare` anyway (tests/test_merge.py `test_repair_head_drift_refuses_with_zero_writes`).
- `aggregate-pr reconcile --pr N` (cli.py:25005-25034) is the only other
  writer and re-reports `head_drift` forever, exit 1.

So no supported command clears it -- exactly the aggregate strand INFRA-445
removed.

## 2. Reproduction (real git)

`tests/test_merge.py::test_repair_reconcile_supersedes_a_drifted_intent_so_abandon_succeeds`
binds #3615 through the real `CiRepairCustody.begin`, prepares a real pending
intent, then moves the repair branch on a REAL bare remote in a temp dir
(`git init --bare`, clone, commit, push, `git ls-remote`) and serves that live
tip as the pull-request head. On unmodified main (captured with a throwaway
copy of the test that prints instead of asserting):

```
reconcile:        head_drift | the live pull request head 80b2c46d... is neither the intended combined head rcombined... nor the prior head rhead...; the intent is left pending
intent_state:     pending
abandon refused:  intent_pending | ci-repair custody for pull request #3615 cannot be abandoned with a live publication intent (pending)
second reconcile: head_drift
```

## 3. The fix (smallest, one spelling)

Extract the aggregate path's non-landed rule -- "live != intent head: clear the
intent; report `intent_cleared` if live == prior else `intent_superseded` with
the moved-branch next step" -- into ONE private helper on
`AggregatePrCoordinator`, parameterised only by the table's key clause, and
call it from both `reconcile` and `_reconcile_repair`. The repair path keeps
its `custody_id`-scoped WHERE. No new state, no custody-semantics change.

The next step on a custody row: `moved_branch_next_step` gains the custody
case (keyed by `CUSTODY_REPAIR`), so the rule of "which command clears a moved
branch" stays in the one function INFRA-479 moved it to. For a repair row the
commands that actually clear what remains are: restore the branch to the
tracked head (then `prepare` proceeds), or `hermes ci-repair-abandon` (now
accepted, since the intent is gone) and `ci-repair-begin` again at the live
head once it is reviewed. `aggregate-pr redesignate` never applies to a
custody row, so it is not named.

`head_drift` stays in the CLI's non-zero set: the exclusion rebuild
(`_reconcile_exclusion_in`, merge.py:6065) still returns it deliberately --
pending with a named clearing command (`aggregate-pr exclude` replay).

## 4. The three smaller items

- `cli.py:24926-24938`: the human rendering prints "already stacked ...
  nothing was pushed" for every non-`integrated` action, including
  `already_contained` (aggregate_integration.py:568), where this call DID
  record the membership. Real; fix the text for that action.
- `aggregate_integration.py` push-path `AggregateLeaseLost`: ALREADY FIXED on
  main. INFRA-479 (8f33f4b3) routes both lease-lost refusals through
  `_moved_branch_next_step` (aggregate_integration.py:436 and 545-556), whose
  founder text reads "if the branch was moved deliberately, run aggregate-pr
  redesignate for the live head; otherwise restore the branch to the tracked
  head" (merge.py:614-618). The ticket's line numbers predate that merge. A
  test pinning the push-path message to the restore remedy is added so it
  cannot regress.
- `docs/infra-288-stacked-candidates.md:831`: still says "leave the intent
  pending and REPORT (`head_drift`)". Real; update to `intent_superseded`.

# INFRA-442 — release the highest-priority pending candidate first

## Contract

`CodexMerger.next_releasable_candidate(project_key, *, skip_event_ids)`
releases the **most urgent** pending candidate rather than simply the
oldest one. Order is **priority first, then age**; equal priorities keep
today's first-in-first-out order exactly.

Priority comes from the column that already exists and is already set by
`queue-add --priority`: `admitted_issues.priority` (`INTEGER NOT NULL`,
1 is most urgent; live values today are 1–4). No new table, no new
column, no new CLI. The join key is `admitted_issues.issue_id`, the
table's own `PRIMARY KEY`, matched against `wake_deliveries.issue_id`,
so a wake matches at most one admitted row.

Everything else about the method is unchanged: the reviewer-held gate
(INFRA-221), the expired-claim requeue, and the INFRA-393 seat-dispatch
holder branch all run first and are untouched.

## The ordering expression — ONE definition

`src/hermes_orchestrator/transport_state.py:476-641`
(`WAKE_RELEASE_ORDER_JOIN`, `WAKE_RELEASE_ORDER_BY`,
`latched_ambiguous_pending_wake_id`, `next_pending_wake_id`). It lives in
the module that already exists to hold the shared `wake_deliveries`
vocabulary, and it is the only place the order is written:

```sql
SELECT wake.event_id
FROM wake_deliveries AS wake
LEFT JOIN admitted_issues AS admitted
    ON admitted.issue_id = wake.issue_id
WHERE wake.project_key = ? AND wake.state = 'pending'
  AND wake.event_id NOT IN (…)          -- INFRA-404's per-pass walk list
ORDER BY (admitted.priority IS NULL) ASC,
         admitted.priority ASC,
         wake.created_at ASC,
         wake.rowid ASC
LIMIT 1
```

Why each term:

* `LEFT JOIN`, not an inner join — a wake whose issue has no
  `admitted_issues` row must still be releasable, never dropped. The
  join key is that table's own `PRIMARY KEY`, which is global (an issue
  id belongs to exactly one project), so a wake matches at most one
  admitted row and no `project_key` term is needed.
* `(admitted.priority IS NULL) ASC` — the explicit "no priority sorts
  last" term. SQLite's own collation sorts `NULL` **first** and would
  otherwise hand the reviewer to the wake with no priority at all.
* `admitted.priority ASC` — the actual fix: 1 before 2 before 3.
* `wake.created_at ASC` — age within one priority: today's behaviour,
  preserved exactly.
* `wake.rowid ASC` — the tiebreak for two rows with an identical
  `created_at`: registration order. See "the rowid tiebreak, proven"
  below — the term is observable through the production entry point, and
  deleting it fails a test.

One wake sorts ahead of every term above:
`latched_ambiguous_pending_wake_id` (`transport_state.py:518`) returns the
first pending wake — in the order above — whose `wake_admission.*` journal
is still LATCHED on the durable
`retry_pending`/`admission_identity_ambiguous` reason, and
`next_pending_wake_id` returns it before consulting priority at all. That
wake may hold a LIVE Reviewer input under a retained receipt (INFRA-380
correction 9f9842ef packet 2), so nothing may be claimed past it, and the
only supported resolution is its OWN retry. Those two facts have to name
the same wake, and this is the one function that makes them — see
"correction 2" below for the hole that came from separating them.

`admitted_issues.state` is deliberately ignored: a `done`, `paused` or
otherwise retired admitted row still supplies a priority. A pending wake
for a retired issue is an anomaly, and its recorded priority is still
the best available key — sorting it to the no-priority bucket instead
would demote it for no reason. That is a decision, not an omission.

### Every caller of that one definition

| path | file:line | what it decides |
|---|---|---|
| release selection | `codex_merger.py:5973` (`next_releasable_candidate`) | the candidate the daemon delivers |
| identity-ambiguity fence | `codex_merger.py:544` (`_ambiguous_predecessor`) | the latched wake no other wake may be claimed past — it delegates the whole walk to `latched_ambiguous_pending_wake_id` and restates nothing |
| `review-hold` guard | `review_holds.py:1746` (`prerequisite_not_next`) | whether `--before-event` is the next wake |
| terminal-turn takeover | `terminal_turn_reconcile.py:833` (`_select_next_pending_id`) | the wake a superseded turn redelivers. Its tiebreak for an identical `created_at` moves from this module's own `event_id ASC` to the shared `wake.rowid ASC` — deliberate: rowid is registration order, which is what first-in-first-out means here, and a takeover that agrees with ordinary release on every tie is the point of one definition |

The fence is the one that made this a blocker rather than a wart, in
BOTH directions, and each direction is a live failure this lane had to
close:

* the fence must name a wake release actually hands back, because that
  wake's own retry is what clears the latch. A fence naming a wake
  release would never select is a permanent deadlock of the whole
  queue with no clearing command — the first critique's blocker, which
  is what two independent orderings produced (a latched oldest
  priority-2 wake fencing every priority-1 candidate).
* and the fence must not be silenceable by an ordinary operator
  action. While it inspected "whatever wake priority and age put
  first", any *other* wake ahead of the latched one — a priority-1
  arrival, or `QueueService.reprioritize` (`queue.py:353`) raising any
  other issue — displaced the latched wake from the head and the fence
  returned `None` for EVERY wake, so a claim could be delivered on top
  of a possibly live Reviewer input. That is the round-2 MAJOR.

Selecting the latched wake FIRST is what closes both at once: it is
fenced against (named for every other wake) and reachable (release
hands it back), and a
`WAKE_ADMISSION_AMBIGUITY_CLEARING_EVENTS` outcome unlatches it, after
which the queue resumes in priority order.

### Why the definition lives in `transport_state`

Not to break an import cycle — there is none to break. `codex_merger`
imports `review_holds` only lazily, inside two functions
(`codex_merger.py:4179`, `:4816`), `review_holds` does not import
`codex_merger` at all, and importing `codex_merger` does not put
`review_holds` or `terminal_turn_reconcile` in `sys.modules` (checked).
A `codex_merger`-hosted helper would have imported fine. The real reason
is weight and direction: `transport_state` is a leaf (zero first-party
imports), it already owns the shared `wake_deliveries` vocabulary the
fence reads (`WAKE_ADMISSION_IDENTITY_AMBIGUOUS`,
`WAKE_ADMISSION_AMBIGUITY_CLEARING_EVENTS`,
`admission_identity_ambiguity_latched`), and hosting the order in
`codex_merger` instead would drag the heaviest module in the tree into
two light ones (`review_holds`, `terminal_turn_reconcile`) at import
time.

### Every other "oldest pending wake" read, and why it is NOT this

Deliberately left, each for a stated reason:

* `codex_merger.py:6203` (`pending_heartbeat_wakes`) — a LIST of every
  heartbeat-eligible pending wake, not a selection of one; no
  production caller takes its head.
* `merger_turns.py:2900` (issue-scoped redelivery) — restricted to a
  single `issue_id`, and priority is a property of the issue, so age
  order inside one issue already IS release order.
* `administrative_wake_delivery.py:514` — names the wake currently
  HOLDING the reviewer (`delivered`/`admitted`/`claimed`) for a refusal
  message; not a pending selection.
* `administrative_wake_delivery.py:832` — the operator inventory of
  pending/claimed/stalled rows, by arrival. It is a report of what
  exists, not of what runs next.
* `codex_merger.py:696` (`_seat_dispatch_holder`) — picks among live
  seat holders, which are never more than one.

## Live before/after (read-only)

Every figure in this document is a **snapshot of a queue that moves**:
wakes settle and arrive continuously, so the counts below are dated and
the claims are written so that re-reading them later changes the numbers
and not the conclusion. Read with `sqlite3 -readonly` (`.timeout 30000`)
against the live state database, typed non-secret columns only, nothing
written.

The structural claim, which is what matters and does not drift: **the
`agent-orchestration` pending set spans several priority lanes at once,
and the old ordering hands the Reviewer to a lane-2 or lane-3 wake while
priority-1 candidates wait.** Every pending wake has an admitted row, so
nothing sorts into the no-priority bucket live.

| read at (UTC) | pending | 1 / 2 / 3 | old head (`created_at, rowid`) | new head |
|---|---|---|---|---|
| 2026-09-21 ~23:00 | 23 | 7 / 7 / 9 | `INFRA-416` (p2, 17:02) | `INFRA-403` (p1, 20:42) |
| 2026-09-22 01:0x (critique 2) | 22 | 6 / 7 / 9 | — | `INFRA-403` |
| 2026-09-22 02:22 (this verification) | 21 | 6 / 6 / 9 | `INFRA-417` (p2, 17:19) | `INFRA-403` (p1, 20:42) |

The old head changed twice in three hours (`INFRA-416` settled, then
`INFRA-417` took its place) — which is the point: under the old order
the head is whichever lane-2 wake happens to be oldest right now. The new
head has been the oldest priority-1 wake, `INFRA-403`, in all three
reads. The priority-1 backlog that was sitting behind the priority-2
lanes leads the queue in arrival order (at the 02:22 read: `INFRA-403`,
`INFRA-420`, `INFRA-421`, `INFRA-429`, `INFRA-430`, `INFRA-385`;
`INFRA-414`, in the first read, has since settled).

## Deliberately NOT built

The five out-of-scope items from the issue boundary, none of which this
change adds:

1. No new priority field on the wake — `admitted_issues.priority` is
   read where it already lives.
2. No new CLI — `queue-add --priority` already sets the value, and
   release stays daemon-owned (nothing was added for a human to call).
3. No preemption — a candidate already under review keeps the reviewer
   until its verdict settles; priority only decides who is next.
4. The seat-dispatch-holder path (INFRA-393) is byte-for-byte
   unchanged: a wake dispatched to the current seat and not yet
   admitted is still returned **itself**, before and regardless of any
   priority, and nothing is offered around it.
5. The INFRA-404 walk limit is untouched — byte for byte. Reordering
   does put the open-pull-request owner at risk of falling outside the
   ten-wake window; **INFRA-447 owns that fix**, and the section below
   records the evidence.

## Interaction with INFRA-404's walk

`skip_event_ids` still means exactly what it meant: wakes this same
release pass already tried and found waiting for the one open
pull-request slot. The walk still skips them and changes nothing
durable. Priority changes the **order the walk visits**, so a pass that
steps over the leading priority-1 wake lands on the next priority-1
wake, not back on an older priority-2 one. The seat-holder
short-circuit (a holder already in `skip_event_ids` ends the walk) is
unchanged, and so is the ten-wake window itself — what reordering does
to which wakes fall inside it is recorded below, and fixed by
INFRA-447.

## `merge_flow.next_releasable_candidate`

Not a twin and not dead: `merge_flow.MergeFlow.next_releasable_candidate`
(`src/hermes_orchestrator/merge_flow.py:2024`) is a one-line facade that
delegates to `self._channels_for(project_key).next_releasable_candidate(...)`
— the reviewer channel store, which inherits the single implementation
from `CodexMerger`. Nothing to delete, nothing to change.

The first version of these notes claimed "there is exactly one selection
query in the codebase". That was false three times over — the fence, the
`review-hold` guard and the terminal-turn takeover each had their own —
and it is precisely the claim that let the deadlock through. There is
one now, and the table above names every caller of it.

## The starvation consequence (stated, not fixed)

Strict priority with no aging term. With exactly one candidate released
at a time, **no priority-3 wake is released until the priority-1 and
priority-2 pending sets are both empty**, and nothing bounds how long
that takes. Live (2026-09-22 02:22 UTC, `sqlite3 -readonly`),
`agent-orchestration` had 21 pending wakes — 6 priority 1, 6 priority 2,
9 priority 3 — with all nine priority-3 wakes (INFRA-423, 398, 418, 374,
432, 356, 399, 425, 422) behind all twelve of the others. The totals
drift with every settlement (23 three hours earlier, 22 in between); the
priority-3 SET has not changed across those reads, and priority-1
arrivals kept coming through the evening. Given that arrival mix,
"later" can mean never.

This is the issue's literal outcome, so no aging was built. The operator
lever is priority itself, and it is the existing one: `queue-add
--priority` at admission (`cli.py:449`) and the `reprioritize` intent on
the Harness control tool (`hermes_tools.py:98-102`, handled at
`hermes_tools.py:618-627` through `QueueService.reprioritize`,
`queue.py:353`). There is no `queue-reprioritize` CLI subcommand —
checked the argparse tree, so the note names the mechanism that exists.
Raising a starved candidate to priority 1, or lowering the lane ahead of
it, releases it on the next pass. An anti-starvation bound (aging, or a
reserved slot per lane) is a separate issue if the operator wants one.

## The rowid tiebreak, proven

The first critique's mutation run found that deleting `wake.rowid ASC`
failed no test, and the first answer to that — "no black-box test can
distinguish its absence, because the only plan feeds the sorter in rowid
order" — was **wrong about the plan**. The actual plan, on a freshly
migrated schema:

```
SEARCH wake USING INDEX sqlite_autoindex_wake_deliveries_1 (project_key=?)
SEARCH admitted USING INDEX sqlite_autoindex_admitted_issues_1 (issue_id=?) LEFT-JOIN
USE TEMP B-TREE FOR ORDER BY
```

`wake_deliveries`'s `PRIMARY KEY` is `(project_key, event_id)`, so the
`project_key` lookup walks that index and the sorter is fed in
**event_id** order, not rowid order. Whenever registration order and
event-id order disagree the term is directly observable. So the tie in
`test_release_keeps_first_in_first_out_order_within_one_priority`
(`tests/test_codex_merger.py:9461`) is now seeded AGAINST event-id order
— `INFRA-402` registered first, `INFRA-401` second, same priority, same
`created_at` — and the assertion walks the whole tied pair:

| the release query | tie order returned |
|---|---|
| as shipped | `evt-INFRA-402`, `evt-INFRA-401` (registration order) |
| with `, wake.rowid ASC` DELETED | `evt-INFRA-401`, `evt-INFRA-402` |

Deleting the term fails that test (mutation run: `1 failed`, `At index 0
diff: 'evt-INFRA-401' != 'evt-INFRA-402'`); `rowid DESC` fails it too.
The term is a contract *and* it is covered.

## The INFRA-404 walk: reachability — owned by INFRA-447

The walk exists for one purpose: when the head's publication answers
`open_pull_request_occupied`, step on until the candidate that OWNS the
one open pull request is found, because only reviewing it can ever free
the slot. It tries at most `RELEASE_WALK_LIMIT` = 10 pending wakes per
pass (`merger_turns.py:527`, `:2007`, `:2055`) — a window that was safe
only while the order was age, because the owner is **by construction an
older candidate**: it published earlier.

This change demotes exactly that class. Live, five wakes moved from
inside the ten-wake window to outside it (INFRA-422 3→15, 423 4→16,
425 5→17, 419 7→11, 413 10→12), so the open-pull-request owner can now
sort out of reach of a single pass; a blocked head also ends the pass
outright (`merger_turns.py:2023-2026`). **The ordering change makes that
fix more necessary, not less.**

**INFRA-447 owns it** and is the lane that fixes it: when publication
answers "slot occupied", identify the owner directly — the pending wake
whose branch is the open pull request's head ref — and try that wake
next instead of discovering it by walking, keeping the walk as the
fallback for a pull request with no matching pending wake. Raising the
limit is explicitly out of scope there, and nothing about the window is
changed here: this lane's diff is the ordering only.

## Corrections — critique round 2 (`989b1f77`)

Each finding, the change that answers it, and the test that would catch
its return. Verified by running the tests, and for the two behavioural
findings by running the new tests against the pre-fix source and watching
them fail.

| finding | change | test |
|---|---|---|
| **MAJOR A** — the fence inspected only the head of the release order, and that head is keyed on `admitted_issues.priority`, which `QueueService.reprioritize` (`queue.py:353-363`) MUTATES. A priority-1 arrival, or raising any other issue, displaced a latched wake from the head and the fence went silent for EVERY wake: a claim could be delivered on top of a possibly live Reviewer input. | `latched_ambiguous_pending_wake_id` (`transport_state.py:518-596`) is the ONE definition both halves read: `next_pending_wake_id` (`:599`) returns a latched-ambiguous pending wake before consulting priority, and `_ambiguous_predecessor` (`codex_merger.py:544-594`) delegates its journal walk to it instead of restating it. | `tests/test_codex_merger.py:9664` `test_a_latched_wake_is_released_first_and_fences_the_rest` — release hands back the latched wake (no deadlock), every other wake including priority 1 is refused (safety), and the latch's own clearing outcome resumes the queue in priority order. `:9707` `test_reprioritising_another_issue_cannot_silence_the_ambiguity_fence` — drives the real `QueueService.reprioritize`. Both FAIL against `989b1f77`'s source. |
| **MINOR B** — the rowid-tiebreak acceptance bullet was declared unprovable on the strength of a query plan this query does not use. | The tie is re-seeded against event-id order; the notes now carry the real `EXPLAIN QUERY PLAN`. | `tests/test_codex_merger.py:9442` `test_release_keeps_first_in_first_out_order_within_one_priority` — deleting `, wake.rowid ASC` from `WAKE_RELEASE_ORDER_BY` now fails it. |
| **MINOR C** (DOC-UNTRUE) — five "oldest pending wake" statements survived the sweep, three of them describing the changed behaviour. | `codex_merger.py:129` and `:4276` (the fence's own event comment and `register_wake`'s docstring), `docs/operations/candidate-queue.md:66`, `docs/infra-320-terminal-turn-reconcile.md:52,61` and its C02 narrative, `docs/infra-280-inventory.md:397` (the renamed `_select_next_pending_id`). | Prose; no test. The collateral list (`merge_flow.py:427`, `merger_session.py:347,887,1043,1522`, `merger_turns.py:1011,1980`) is deliberately left to a sweep — none of it describes this lane's behaviour. |
| **MINOR D** — the takeover's tiebreak moved from `event_id ASC` to `rowid ASC` silently. | Kept and made deliberate, stated at the call site (`terminal_turn_reconcile.py:816-843`) and in the caller table above. | Covered by the tie test through the shared definition; the takeover asserts identity, not ties. |
| **DOC-UNTRUE** — the home of the definition was justified by an import cycle that does not exist. | "Why the definition lives in `transport_state`" above: no cycle exists (checked by import), the real reasons are leaf-ness and weight. | None; a claim about the module graph, checked directly. |
| **Drifting figures** — the live counts were stale hours after they were written. | Every live figure is now dated and the claims are stated structurally, with three dated reads of the same queue in one table. | None; read-only observation. |

Not in this lane, deliberately: the INFRA-404 walk-window reachability
risk (INFRA-447 owns it — see the section above), an anti-starvation
bound, and the collateral prose sweep.

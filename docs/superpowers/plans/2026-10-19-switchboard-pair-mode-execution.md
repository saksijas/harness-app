# Switchboard shared blocks (Pair mode plan): execution record

This record goes with the [plan](2026-10-19-switchboard-pair-mode.md), the [spec](../specs/2026-10-19-pair-mode-and-attention-design.md) and the [roadmap](../followups/README.md).
- The plan says what was meant to be built.
- This record says what was actually built, how the build ran, what the reviews and the gate found, and what is still open.
- Where the plan and the code differ, this record describes the code.

The plan began as "Pair mode and attention". Mid-build the Pair engine was dropped, and the build became the **shared blocks** that design B (roadmap 031) needs. It is one PR (#79) from `switchboard-pair`, based on `5cc6a261`, the commit that carried the preflight rulings.

## What shipped

- **Attention gate** (Tasks 2-5): every notification goes through one gate. It merges bursts, holds interrupts while the operator is looking at the task, and closes rows when the thing they were about ends. Inbox, Home and acknowledgment read from it.
- **Noise fixes** (Tasks 4, 14, 18): quieter first stalls and stuck loops, the repeated-blocker stop, a single crash retry, and config errors reported once.
- **Accounts and recovery** (Task 11): quiet limit waits that lend their run slot, crash restart, stall handling and account moves for every run.
- **Done-verification library** (Task 10): `verify_pr` for a future `finish` step.
- **Guards, tools, profiles** (Tasks 6, 7, 8): the Pair worker tools, the author's push, gh and scan guards, and the profiles and sandboxes. All are **dormant**: no run can use them in this build.
- **doctor** (Task 15): the Rule of Two with dormant Pair rows, and GitHub repo checks.
- **YOLO everywhere** (Task 20): yolo is the default, Codex approvals are off for build runs, and remaining asks become deny-with-reason.
- **The Look** (Tasks 16, 17, 21-25): the shared task card, Home as a board with focus reporting, the Feed, Issues, Worktrees, Chat's Decisions tab, Settings Integrations, and the navigation and phone bottom bar.
- **Compact Chat rows** (Task 26): see below.

## What was dropped, and why

On 2026-10-19 the operator dropped the Pair engine. Pair became **design B**, roadmap 031, where the orchestrator composes workflows. This build ships only what B needs and what stands on its own. The live week (034) runs on Deliver, and B's baseline is Deliver.

| Dropped | What it was |
| --- | --- |
| Task 9 | The Pair kind: planning conversation, rounds, cap and escalation |
| Task 12 | Starting Pair tasks: the new-task API, intake sources, Improve |
| Task 13 | Chat tools for Pair |
| Task 19 | The supervisor picks the workflow and steers (design A) |
| Parts of 10, 16 | The Pair-specific halves of PR verification and the card |

What stays of Pair is dormant on purpose: the tables, the `pair` kind, the guards, the profiles and the doctor rows. A `pair` task is refused until 031 (final fix M3), so nothing can reach the dormant code.

Cost if the drop was wrong: Pair would be rebuilt, about 7-9 hours.

## Task 26, added mid-build

The operator asked for Chat to show more messages. The plan had no task for it. Question cards in Chat and the dock became one row (kind, title, preview, one action), and the dock became a one-row "1 of N" strip. Visible rows went from 2 to 5 on desktop and to 3 on a phone. It took **4 fix rounds**, all the same shape: a compact approval row hid part of what it approved.

1. Grant and group cards were still full size. The brief only covered question cards.
2. The grant row hid its command, so Allow and the `a` key approved unseen.
3. Edit and Write grants carry a diff the row cannot show.
4. A bare filename (`app.py`) escaped a rule that parsed the path for "/".

The rule that held: no grant is answered from a compact row unless its whole effect is on screen; otherwise the row offers Review.

## Per task

Merge commit is the merge into `switchboard-pair`. Where a task fast-forwarded, the last commit is shown.

| Task | What | Fix rounds | Merge commit |
| --- | --- | --- | --- |
| 1 | Migration 20, pair settings, records | 0 | `55bc031e` |
| 2 | Attention gate core | 0 | `dce3af68` |
| 3 | Telegram through the gate | 1 | `0d952596` |
| 4 | Other notify paths, noise fixes, closing rows | 1 | `1e3f357d` |
| 5 | Inbox, Home, acknowledgment | 1 | `b09e2031` |
| 6 | Pair worker tools | 1 | `106a4ff9` |
| 7 | Pair author guards | 4 | `67088cb2` |
| 8 | Profiles, personas, sandboxes | 1 | `56f6bc1e` |
| 10 | PR verification for `finish` | 0 | `d67ee1c1` |
| 11 | Accounts, capacity, crashes, stalls | 2 | `3268df43` |
| 14 | Dispute loop, crash retry | 1 | `895c971e` |
| 15 | doctor, Rule of Two | 0 | `f8a4aded` |
| 16 | Shared task card and header | 0 | `be87c952` |
| 17 | Home as a board, focus | 1 | `822f2976` |
| 18 | Config errors once | 1 | `cdcefab0` |
| 20 | YOLO everywhere | 0 | `360c30cb` |
| 21 | The Feed | 2 | `d90ea862` |
| 22 | Issues | 1 | `c798e0e5` |
| 23 | Worktrees | 1 | `1ff21d6c` |
| 24 | Decisions tab, Integrations | 0 | `bdd3cd24` |
| 25 | Navigation, phone bottom bar | 0 | `966a5f3f` |
| 26 | Compact Chat rows (added) | 4 | `d74624aa` |

Integration fixes outside the rounds: `b98786c2` (Tasks 14 x 3: one item per stuck or crash question) and `eafd3cbb` (Tasks 17 x 11: the board's batched reads).

## What the fix rounds say about the planning

22 tasks, 22 fix rounds in total.

| Fix rounds | Tasks | Count |
| --- | --- | --- |
| 0 | 1, 2, 10, 15, 16, 20, 24, 25 | 8 |
| 1 | 3, 4, 5, 6, 8, 14, 17, 18, 22, 23 | 10 |
| 2 | 11, 21 | 2 |
| 4 | 7, 26 | 2 |

How to read it: **0 rounds is good** (the spec and plan were enough), and every round points to something the spec or plan did not say. The review records on PR #79 tag each finding as a plan gap, a slip (the task's own miss) or an integration problem (two tasks each right alone, wrong together).

- **Eight tasks in zero rounds.** They had a narrow, well-described job: a foundation, a library, a doctor check, a flag.
- **Most one-round tasks were a plan gap or an integration clash.** The lifecycle of an attention row (who closes it, when) was never written down, so Tasks 3, 4 and 16 each found a piece of it. Tasks 5, 14 and 18 were parallel tasks touching the same new module, key or table.
- **Tasks 7 and 26 took four rounds each, and both are the same planning gap.** The brief named the threat or the request types in general terms, and the reviews found the cases one at a time (shell break-outs in 7, grant kinds in 26). A table of cases in the brief would have found them in round 0. Task 7 also needed a fresh, stronger implementer for round 4.
- **Tasks 11 and 21 are the capacity and paging cases.** Task 11 had no stated invariant ("running plus waiting never exceeds the cap"). Task 21 had no "bounded reads" line for a feed.
- **The review record tags for Tasks 1-24** (backfilled): 4 plan gap, 8 slip, 6 integration, 19 unclear because the ledger lacked the cause. From Task 17 on, reviewers tagged at review time.
- **Rounds can introduce bugs.** Task 11 round 1 let resumed waits exceed the cap by up to 2x, and Task 26 round 1 let a row approve unseen. Re-review after each round caught both.

## The final gate

The gate ran on `pair-gate` (opus), from base `966a5f3f`, in parallel with Task 26's fix rounds. It went green at `42ab498a` and merged as `5ca14ab6`.

| | Baseline | Final |
| --- | --- | --- |
| pytest (`-n 8`) | 18 failures | 0 (7,964 passed, 25 skipped) |
| ruff | 0 | 0 |
| tsc | 0 | 0 |
| vitest | 2 | 0 (1,108 passed) |
| Playwright, 14 configs | 37 | 0 (100 passed) |
| **Total** | **57** | **0** |

The gate made 22 commits. Of the 57 failures, most were old tests that had not been moved after a change (Home became a board, Tasks moved behind More, the provider-out notice became Unread, yolo became the default). Those were plan gaps and integration effects.

**Real bugs the gate found and fixed:**
- Scout and the backlog never started while a run waited for a reset, because they ignored lent slots (now `RunManager.global_slot_free()`).
- On Home, `j`/`k` then Enter followed the tab link instead of the card.
- The web had no way to dismiss a helper's proposal after Home became a board.
- A refused "retry on another account" was retried quietly on the account it was leaving, and nobody was asked.
- The eval contamination check flagged clean reviews when a long temp path was cut at 200 characters.
- The look specs cached their seed by port only, so a later run read another daemon's ids. This caused order-dependent failures and one phantom "bug" in Worktrees.
- Playwright's default config ran every spec against the wrong server and wiped other configs' results.
- A stale example config still said `notify_first_stall: true`.

One carry (the look-card Unread dot) never reproduced: 0 failures in 15 runs.

## The final review

One read-only Opus reviewer read `main...switchboard-pair` at `d74624aa` (449 files, +37.9k / -2.0k). Verdict: **With fixes**. No Critical findings.

| Finding | What | Tag |
| --- | --- | --- |
| I1 | A crash restart of a backlog or Scout run dropped its account pin, so it could spend quota the operator kept back | integration |
| I2 | The delivery engine's slot check left out slots lent by parents waiting on helpers | integration |
| I3 | "Allow all N" on a group of file edits did not name each file | plan gap |
| M1 | Decisions and Integrations scanned the whole events table | plan gap |
| M2 | The docs described Pair as live | slip |
| M3 | A `pair` task was accepted and then waited forever | plan gap |
| M4-M7 | Parked, see below | |

All six fixes (I1, I2, I3, M1, M2, M3) landed one commit each on `pair-final`, merged at `143103e5`: `9d830601`, `03d4d3e3`, `d0512947`, `54c0bf54`, `2b11860c`, `0b442f18`. Each has a test that fails without the fix. The full suite then read 7,973 passed (the gate's 7,964 plus 9 new), vitest 1,149, look 26, ruff and tsc clean.

**Final re-review: approved.** Its one Minor (N1: the yolo docs now say a worker has no GitHub token or SSH agent even with `github.com` allowed) was fixed in a doc commit. Two new follow-ups: the server cuts paths over 200 characters and diffs to 12 lines on a card (the nothing-approved-unseen rule), and a database already at version 20 never gets the `events_decisions` index (accepted, see the Task 21 ruling).

## Parked

| Item | Goes to |
| --- | --- |
| M4: a focus hold has no time limit, so a task page left open holds Telegram | Decide in 034 (the live week); it is a spec change |
| M5: a web-only daemon closes `pr.ready` when the task is done | Not load-bearing with Telegram; follow-up |
| M6: startup seeding can replace one unsent interrupt, once, on the upgrade restart | Release note |
| M7: the task header duplicates Approve | Follow-up (parked at Task 16) |
| Integrations `mcp_rows` cache (per-request scans) | Follow-up |
| Task 11: a slow crash loop (crash every 30+ minutes) retries forever | Watch in 034 |
| Task 14: a review-only rewording under the same id is not caught | Watch in 034 |
| A network blip (DNS lost while switching VPN, 2026-10-20) during the worktree fetch became "Delivery failed · internal", a question to the operator; one quiet retry after a short wait would have absorbed it | 034: retry transient network errors once before asking |
| Tasks 6, 7, 8 minors (role inferred from the tool list, abbreviated long options, Unicode slug regex, and others) and the Task 8 carries for design B | 031, when B turns the dormant paths on |
| 031 spec: drop "at most 4 live agents per task" (the caps are now 64) | 031 |
| Deliver correction packets cite "the plan", which the builder cannot read | Follow-up: include the cited criteria, or B's task notebook |
| `pytest-xdist` is not a dev dependency | 035 (fast tests) |
| Scripted validators that print EPERM next to a traceback read as test failures | Follow-up (safe side) |
| Task 26: the sub-pixel cut test; Read and Grep rows hide the pattern | Follow-up (both safe) |
| `rp` phases 2-5 and look-card flakes (test-only) | 035 |
| Live checks: a real week on Deliver | 034 (migration 21; B takes 22-23) |
| Scoped token for the guard bypass accepted in Task 7 | 036 |

## Lessons

From the review records on PR #79:

- **Name the owner of a shared key, table or item.** Tasks 5, 14 and 18 each clashed with a parallel task on the same module. Say which task owns it and the merge order, in both briefs.
- **Write the row lifecycle with the row.** Who closes each kind, when, and with which key helper. Three tasks found parts of this one at a time.
- **Name the consuming task for an unsafe default.** Task 2's `presence=None` default pushes while the operator looks. The task that must always pass it gets an E2E for it.
- **List every existing producer.** Say which task makes each one task-scoped, so none slips past the gate.
- **For a security guard, put a case table and a real-tool test in the brief.** Task 7 needed a real bash 3.2 fuzz; the fail-closed rule was found over four rounds.
- **For UI that shrinks an approval, say what "seen" means per request type** (command, path, edit, group) before Allow is offered. One table would have replaced four rounds.
- **For any list or feed, add a "bounded reads" line:** page size, cursor, and an index in the task's own migration. Test a deep page, not only page one.
- **State the capacity invariant and test that samples it** ("running plus waiting never exceeds the cap").
- **When a task adds a page, list every entry point:** nav, phone bar, palette, shortcut.
- **When a redesign replaces a page, list what the old page did** (links, alerts, panels) so the brief says what stays, moves or goes.
- **For destructive actions, list the "never" cases** in the brief (a delivery's worktree is never cleanable).
- **After a shared model changes, run the whole artifact suite,** and move the older tests and flows in the same task. This produced most of the gate's 57 failures.
- **When a task's output can go dormant, say where it must stay invisible,** and fence the entry points (a `pair` task was accepted until M3).
- **Re-review after every fix round.** Two rounds introduced a new Important finding.
- **Tag findings at review time.** The backfilled tags are 19 "unclear" out of 37 because the ledger did not keep the cause.

# 037 Cost visibility for Pair: what 056 left

**Date:** 2026-11-10. **Roadmap:** 037 (folded into 056, #171). **Base:** `main` at dce30600.

## What 037 asks, and what is already there

| 037 asks | Where it is | Verdict |
|---|---|---|
| Per-task cost on the task page | The Health card in the task page's Details (`web-ui/src/pages/TaskDetail.tsx:241`, `components/TaskHealthCard.tsx:12-16,49`: cost against the cap, M4R Task 13) | covered |
| Per-week cost on the board | Home's Spend card under the board: Today and This week against the caps (`components/spend/SpendCard.tsx:52-59`, `pages/Home.tsx:87`, 056 Task 6), and Agents → Spend by task for a day or week (`core/spend.py` `summary` `by_task`) | covered |
| Per-task cost on the board | The board's cards (`web/cards.py` `TaskCardOut`, `components/TaskCard.tsx:206` `cardMeta`) carry no cost | **gap** |
| An Unread note at 3x the median of its kind, never an interrupt | `core/spend_watch.py:33-35,66-102` (`spend.expensive`, once per task, 5 peers, 30 days), Unread kind at `attention.py` (056 Task 4), the `spend_watch` job at `app.py:659-664`, E2E step 2 of `tests/e2e/test_spend_world.py` | covered |

## The gap: each board card shows what its task has cost

**D1.** `GET /api/board` gives each card `cost_usd`: the known dollars of the task and its children, all time, the same rule as the 3x note (`spend.task_cost`). `null` when nothing of it had a price (a Codex run with no configured price, or no usage yet): the card then shows no cost, never `$0.00`.

**D2.** One batched read (`spend.task_costs(core, ids)`): the families in one query and the usage in the existing `run_usage`/`agent_usage` reads, so the board's statement count still does not grow with its cards (`tests/e2e/test_look_board.py::test_board_reads_once`). `task_cost` becomes the one-id case of it (one rule, not two).

**D3.** The card's meta line ends with the cost: `app · sb/t_x · 4m · $4.20`. Only the board fills it; other card readers (the task page header, `cards_for`) leave it `null`, since the task page has its Health card.

## Not here

Per-week cost per task on the card (the Spend tab's by-task table has it). A cost on the Tasks list rows (`TaskRow`): 037 names the board and the task page.

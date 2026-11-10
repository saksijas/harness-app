# 037 Cost visibility: plan

**Spec:** [037 cost visibility](../specs/2026-11-10-037-cost-visibility-design.md). One task: the rest of 037 shipped in 056 (#171).

## Task 1: the board card's cost

- **E2E first:** `tests/e2e/test_spend_world.py` step 5: the board's Big build card costs its own $4.00 plus its helper child's, a Peer card $1.00, the Codex review card (no price) `null`; artifact `spend.e2e.json` regenerated.
- `core/spend.py`: `task_costs(core, ids) -> {id: float | None}` (families in one query, one `task_rows`); `task_cost` calls it.
- `web/cards.py`: `TaskCardOut.cost_usd: float | None = None` (fenced `# 037 Task 1`).
- `web/board_api.py`: fill `cost_usd` for the cards it keeps, one `task_costs` call.
- `web-ui`: `openapi.json` and `schema.d.ts` regenerated; `lib/cards.ts` `cardMeta` appends the cost when it is known; `TaskCard.test.tsx` case first.
- **Checks:** `test_look_board` (reads stay constant), `test_spend_world`, `test_spend`, `test_spend_watch`, `test_openapi`, vitest `TaskCard`, typecheck; the touched tier.

**Risks:** the board refreshes on every run event, so the read must stay batched (D2, guarded by `test_board_reads_once`).

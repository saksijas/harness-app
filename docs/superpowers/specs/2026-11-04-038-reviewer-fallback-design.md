# 038 A reviewer fallback when Codex is out

**Date:** 2026-11-04. **Roadmap:** 038. **Operator:** approved 2026-11-04, "don't wait on me". **Base:** `wakecost/s1` (057, PR #175). **Migration:** none.

## Problem

`codex-a` is the ChatGPT account the jo-reviewer bot also uses. That bot drains it daily (422M input tokens on 2026-11-04); codex-a has been "cooling (weekly)" every day since 2026-10-28. Since 031 a review is a composed `review` agent; the orchestrator spawns it with `runtime: codex`, and `RunManager._start` picks only accounts of the agent's own runtime (`capacity.choose_account` with one tier; the `account_fallback` tiers are for delivery steps only). So every review waits on codex-a, for days.

## Decisions

**D1. Where.** Composed `review` agents only (the reviews that run today), in `RunManager._start` (a queued review is tried on every pump) and in `run_recovery._tick_one` (a running review waiting for a limit's reset). Delivery steps keep `account_fallback`. A review the orchestrator pinned to an account (`spawn_agent(account=…)`) keeps its pin and never falls back: a pin is an explicit choice.

**D2. Setting.** `review.fallback: claude | wait` (default `claude`) and `review.fallback_after_min` (default 10, 0..10080) in `switchboard.yaml`, beside 055's `review.*`. The roadmap's `pair.reviewer_fallback` became this (Pair is retired). `wait`: nothing changes.

**D3. When a queued review moves** (`compose/review_fallback.decide`), with the reviewer runtime R (codex) and the fallback runtime Claude:
1. Claude has no account that can run now under the usage limit → no move (D7).
2. R has a free, non-shared account under the limit → no move: R reviews.
3. R's only free accounts are `shared` (D5) → move, cause `shared`.
4. Every R account is **out**: disabled, switched off, a flagged login, cooling down, or over the usage limit → move at once, cause `out`.
5. Some R account is only **busy** (at `max_runs`) → wait; once the agent has waited `fallback_after_min` since it was spawned → move, cause `waited`.

A move rewrites the queued agent in place (no run exists yet): `compose_agents.runtime` and the child task's `runtime` become `claude`, its title gains ` (same-vendor review)`, a `compose.review_fallback` event on the child records `{from_runtime, runtime, cause, why}`, and the parent's notebook gets one Core line. Its ceiling, prompt, model and spec then follow from the Claude runtime as for any Claude review (`ceiling.profile("review", "claude")`: read-only tools, the verdict tool).

**D4. Not the author's account.** A review's accounts avoid every account a build agent of the same task ran on (`author_accounts`): `choose_account(avoid=…)` tries the others first and takes an author's account only when no other is free. This holds for every review agent (Codex or Claude), as a preference, never a wait.

**D5. Shared accounts.** `accounts.yaml` gains `shared: true` with `shared_reason` (optional; default "shared with another tool"). A shared account is never the first choice for a review while Claude can review now (D3.3); everything else (builds, the orchestrator) is unchanged. Doctor prints one `review fallback` line per shared account: `codex-a: shared with another tool (<reason>); reviews prefer Claude` (with `fallback: wait`: `…; reviews wait for it (review.fallback: wait)`). Nothing is set in the operator's own config; the README documents it.

**D6. Mid-run.** A running review whose run waits for a limit's reset (`run.limit_wait`, 057 D3) moves after `fallback_after_min` of that wait when Claude can run now and a global slot is free: the wait ends (`how: fallback`), the agent ends (`stopped`, Core line "moved to the review fallback"), and a new review agent is spawned on Claude with the same brief, the same `checkout_ref`, a Core note in its brief, and the same-vendor marks. The orchestrator learns it from the notebook line (an `agent:<old>` wait is met, as for any ended agent). A Codex session cannot continue on Claude, so this is a fresh review of the same commit.

**D7. Every account out.** No move, no loop: the review stays queued on R; `task.no_capacity` is written once per distinct wait (its existing dedupe), and one Core line per distinct wait goes in the notebook: `Agent X (review) waits: no reviewer account can run now (<R refusals>; <Claude refusals>)`. No wake (057: a capacity wait wakes nothing; a notebook line wakes nothing). The pump's per-runtime FIFO is unchanged.

**D8. Same-vendor marks.** "same-vendor review" appears: on the agent (child task title; the Agents page and Spend show it as the label), in the notebook line, on the 055 GitHub review body (a line under the heading, when `review.github_conversation` is on), and on the situation card (a `done_so_far` line, first: `Agent X (review) runs on Claude (claude-b): same-vendor review, <why>`). No API schema change.

**D9. Spend.** Nothing new is stored: the fallback run is a Claude run on its Claude account, so 056's Spend rows carry that account, a `reported` cost source and the same-vendor label. A test pins it.

## Not changed

Delivery steps (`account_fallback`), builds, the orchestrator's account, the prompt and tool list (no pin update), migrations.

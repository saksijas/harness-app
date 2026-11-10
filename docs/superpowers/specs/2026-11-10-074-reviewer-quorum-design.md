# 074 Reviewer quorum and "unavailable" retry

**Date:** 2026-11-10. **Roadmap:** 074 (complements 038). **Operator:** build on top, no approval round. **Migration:** none.

## Problem

A composed review agent whose runtime answers "overloaded", "service unavailable" or "timed out" fails as a `crash` (`claude._error_kind`, `codex.error_kind`: only 429 and the usage-limit infos are `rate_limit`). Today that crash is resumed once at once (`_crash_retry`) and the second ends the agent with a `compose.agent_failed` wake ("re-brief or spawn another"). A provider outage lasts minutes, so the immediate resume meets the same outage, and the orchestrator spends a wake. Two reviewers on one commit where one is down leave the round waiting on the orchestrator.

## Decisions

**D1. What counts as unavailable** (`compose/review_quorum.unavailable`): a `crash` failure of a composed `review` agent whose text says overloaded / overload / 529, service unavailable / unavailable / 502 / 503 / 504, or timed out / timeout. A text that also speaks of a limit, quota, usage or 429 is never unavailable: the account logic (`rate_limit`, cooldowns, 038/057) owns it. Only the failure text is read (the runtimes pass no status code to `RunManager.failed`); nothing changes in the runtimes, so other runs keep their crash retry.

**D2. Where.** `RunManager.failed`, before `run_recovery.on_failed` (the crash retry), for a composed child only: `review_quorum.on_failed`. Builds, research, manual and step runs are untouched.

**D3. Ask again: 3 times, 5 min apart** (constants `RETRIES = 3`, `RETRY_AFTER = 5 min`, as the roadmap says; no setting). An unavailable review whose chain has fewer than 3 retries: its session closes, its run is `failed` (`crash`), the agent becomes `waiting` (a live state, so `all_idle` and `agent:<id>` are not met and the orchestrator does not move on without it), event `compose.reviewer_unavailable` on the agent `{reason, retry, due, origin}`, and one quiet notebook line (no wake): `Agent X (review) answered "overloaded": Core asks again at HH:MM (retry n of 3)`.

**D4. The retry.** `run_recovery`'s tick (via `RunManager.check_stalls`) calls `review_quorum.tick`: a `waiting` review agent whose run is `failed` and whose latest `compose.reviewer_unavailable` is due gets a new review agent: the same brief (with Core's note `[Core] The previous agent (X) failed: answered "overloaded"; retry n of 3`, as 050's Retry writes it), runtime, unpinned account rule (the old pin unless limited, as `respawn`), and the same `checkout_ref` (the reviewed commit). The new agent is spawned **before** the old one ends, so no wait is met in between. Event `compose.reviewer_retry` on the new agent `{retry, origin, from_agent, reason}`; the old agent ends with `asked again as Y (retry n of 3)`. A paused task waits; a finished task ends the waiting agent. A spawn refusal ends the old agent with a `compose.agent_failed` wake naming the reason. Durable: the state is the agent's `waiting` row plus the event, so a daemon restart picks it up (031's recovery leaves `waiting` agents to run recovery).

**D5. A chain.** The origin is the first agent; each retry agent carries `origin` and its `retry` number in `compose.reviewer_retry`. The chain is the origin plus every agent whose retry event names it.

**D6. All 3 retries failed: the quorum.** The round is the task's review agents on the same `checkout_ref`, outside the chain, not skipped themselves, and only the latest agent of each retry chain: an agent named as `from_agent` in a `compose.reviewer_retry` was replaced by its retry and does not count (its retry's verdict does). When there is at least one and every one is clean (its latest verdict line in the notebook is exactly `<id> review: approve`, 029's `review_line` with no admission), the agent ends `skipped: "overloaded" after 3 retries; the other reviewers of <sha8> approved (A, B)`, with event `compose.reviewer_skipped` on the agent `{reason, retries, origin, checkout_ref, clean}`. Ending it meets the orchestrator's wait as any ended agent does; nothing else is woken. Otherwise (no other reviewer, one that is still running or asked for changes) it is today's failure: the agent ends and the orchestrator is woken (`compose.agent_failed`), the reason and the 3 retries in the line.

Event kind: the roadmap's `reviewer_skipped` is spelled `compose.reviewer_skipped`, as every compose event is.

**D7. Shown where review results show.** Verdicts show in the notebook (Core lines) and on the situation card's "done so far" (038 puts the same-vendor line there). A skip writes its notebook line and a card line, `Agent X (review): skipped: "overloaded" after 3 retries; the other reviewers approved`. A skipped reviewer posts nothing on GitHub (055 posts verdicts; a skip has none).

**D8. Why the notebook verdict line.** No structured verdict row exists for a composed review (055's rounds exist only with `review.github_conversation` on; 029's outcome events only with the admission check on). The verdict line is written for every verdict by 029's `review_line`; the quorum reads it with that helper, so there is one spelling.

## Not changed

Account handling (429, quota texts, cooldowns, 038's fallback and 057's limit wait), other agents' crash retry, prompts and tools (no pin update), API schema, migrations.

## Risks

- A text match can miss a new provider wording (it then stays today's crash path) or catch a review whose own failure text quotes "timed out" (it is asked again later instead of at once: harmless).
- A round with a second reviewer still running when the third retry fails is not a quorum (D6): the orchestrator decides, as today.

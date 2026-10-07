# 007 — Quota scheduler across Claude and Codex accounts

**Status:** idea. Much of it is already built; this item covers the gaps.
**Added:** 2026-10-05, by the operator.

## Asked for

One scheduler across Claude and Codex accounts that knows which key is free, backs off on 429s, and pauses tasks when the 5-hour window is empty.

## Today (M3c and M4)

- **Already built:**
  - Accounts per runtime with usage thresholds.
  - Cooling-down accounts with reset times.
  - Account choice and fallback at each start.
  - Steps wait for capacity and name the account and its reset time, with no event churn (M4 final fix).
- **Not yet:** 429 backoff inside a running turn, proactive tracking of the 5-hour and weekly windows from real usage, one view across both providers, and handing a step to another provider when the operator allows it.

## Done looks like

- **Capacity view.** One view (dashboard and Telegram `status`) shows every account's window, used and remaining capacity, and reset time.
- **429s.** A 429 mid-run marks the account as cooling and resumes on another eligible account, never a builder account for review.
- **Empty windows.** When the whole runtime is empty, waiting tasks are listed once in Telegram with their resume time.

**Draft design and plan (agent-written, not reviewed):** [plans/followups/2026-10-07-followup-007-quota-scheduler-draft.md](../plans/followups/2026-10-07-followup-007-quota-scheduler-draft.md)

# platform calibration

Updated only by merged calibration PRs (spec §7.2). The evidence for each line lives in `data/analysis/platform/` and `data/fix-pairs/platform/`.

## False-positive patterns (do NOT report)
- Nits and style preferences. The repo rules make preferences non-blocking, and this agent posts none.
- Shell or SQL "injection" in scripts that only interpolate hardcoded constants.
- Micro-performance on staff-only, eval or low-volume paths (serial awaits, a sequential sweep that is the concurrency control).
- Removing a defensive guard because the state is unreachable today.
- De-duplicating across packages when the fix would add a package dependency.
- A finding against a brief or spec row that an owner's decision recorded in the PR has superseded. Link the ruling; do not pick the answer.

## Known misses (look harder)
- A finding already raised on the PR is still open at merge time. Surface it; never assume it was handled.
- A review fix that introduced a new bug, or that was checked only for "applied".
- Config added in one PR while infra env or IAM is added (or not) in another.
- Migrations that pass CI's per-file migrator but fail deploy's single-transaction migrator.
- Behaviour verified only in Chrome or happy-dom.
- A "docs" PR carrying tens of thousands of lines of code.
- Seeds, deploy jobs or ops scripts that update a published, versioned config row in place, so records pinned to it by id change under them. A change archives the old version and inserts a new one.
- Work merged into a demo or integration branch with no review, then carried into `staging` as one large PR. Review it at the integration branch, by seam.
- A data-loss path a reviewer identified (seeds overwriting operator drafts, a save that drops the edited field) agreed as a follow-up and merged. Data loss blocks merge.
- A confined session kind (preview, impersonation) leaking through routes that check authentication but not grants. One leaking route was caught and its siblings were not.
- A config adding required keys to a declared shape that no producer can send, shipped inside a very large PR.
- Code that reached an integration branch through a direct branch merge rather than a PR, so it was never reviewed anywhere. Ask where every commit in a large merge came from.
- Very large prototype or "do not merge" PRs merged into the demo branch with no review, then fixed piecemeal for weeks.
- **57 more fixes traced to their origin (batch `2026-11-23`, 110 pairs in all).** What this pass has to look harder for:
  - A stored-vocabulary rename that left readers on the old spelling. #1237 alone needed four fixes; two were named before merge and closed on a row count.
  - A defect named before merge and deferred: 13 of 110 with no code fix, 7 more accepted as known gaps. "Follow-up" on a money, tenant or data-loss path blocks.
  - A review fix that was the bug: the race fix that let the loser dispatch (#99 → #2269), the property reads added on review that broke tabs (#83 → #1602).
  - Prompt, schema and validator that disagree. They pass every fixture test and fail on the first real document (#392, #2373).
  - A public credential-writing route reviewed only for rate limiting (#44 → #2070).
  - A consumer or a deny-list reader that was never wired, with each half complete in its own diff (#203 → #1490, #133 → #1233).
  - Origins of 10k+ added lines: 52 of 108 sized pairs, seven PRs producing 27 bugs. The 10k ceiling in the root `CLAUDE.md` is written and still exceeded.
  - An approval followed within minutes by a human review with acted-on findings on the same head (#2365), and a covered flow changed with no stated local e2e run (#2366, #2782). Thin: three PRs.
- Most origin reviews on platform are agent-written and posted from a person's login (51 of 110 pair rows say so). An approval from a person's login is not evidence that a person read the change.

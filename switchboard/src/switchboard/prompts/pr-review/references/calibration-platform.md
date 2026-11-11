# platform calibration

Updated only by merged calibration PRs (spec §7.2). The evidence for each line lives in `data/analysis/platform/` and `data/fix-pairs/platform/`.

## False-positive patterns (do NOT report)
- Nits and style preferences. The repo rules make preferences non-blocking, and this agent posts none.
- Shell or SQL "injection" in scripts that only interpolate hardcoded constants.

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

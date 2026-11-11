# jo-data calibration

Updated only by merged calibration PRs (spec §7.2). This is the starting set. No jo-data review history has been analysed yet, so every line here comes from the repo's own recent fixes.

## False-positive patterns (do NOT report)
- Nits and style preferences. `make lint` and `make format` own style, and this agent posts none.
- "Missing type hints" or `Any` in files under `docs/`, `scripts/` one-offs or `evals/` fixtures, unless they are imported by an app or package.
- Legacy pipeline code that a PR only moves or deletes while migrating it to DIS.

## Known misses (look harder)
- An OCR or extraction path that completes with empty content instead of failing honestly (#124, #131).
- A wrong page count or page separator in OCR output, which shifts every page-based field (#130).
- A config or secret added in code but not injected in `infra/` for every app that reads it (#127).
- A model swap for a stage without its cost, latency and output-shape check (#132).
- A workflow change that breaks replay of in-flight Temporal workflows.

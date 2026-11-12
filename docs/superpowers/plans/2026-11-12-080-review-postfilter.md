# 080 Review post-filter and a second pass: plan

**Spec:** [2026-11-12-080-review-postfilter-design.md](../specs/2026-11-12-080-review-postfilter-design.md). **Branch:** `080/build`. **Size:** S–M. **Migration:** none.

## Tasks

1. **Shared rules** — `switchboard/src/switchboard/review_postfilter.py` (new, pure): `is_nit`, `anchor_of`, `same`, `dedupe`. Unit tests only for this pure table (`tests/test_080_review_postfilter.py`), failure modes 1, 2, 4 first.
2. **077** — `pr_review/config.py`: `PrReviewConfig.postfilter: bool = False`. `pr_review/pipeline.py`: `run_pipeline(..., postfilter=False)`; when on, after normalisation: drop nits, anchor from evidence[0], dedupe (keep the more severe, then the one with a `prior_id`), each removal in `dropped` with `source: "post-filter"`. `pr_review/review.py`: pass `config.postfilter`. `config.example/pr-review.yaml`: the commented key.
3. **CC4** — `config.py`: `ReviewSettings.postfilter: bool = False`. `compose/review_pipeline.py`: `postfilter(findings, extra=False)` adds nit, anchor and dedupe (counted in `Filtered.removed`); `_gate` sends pass 3 on a code change with zero findings when on (with the 3-likely-defects text); the RESULT event and Core line name the removals only when on. `config.example/switchboard.yaml`: the commented key.
4. **E2E** — `tests/e2e/test_080_review_postfilter.py`, artifact `tests/e2e/artifacts/080_review_postfilter.e2e.json`:
   - `pr_review`: a real daemon review (077's world and fakes) with a nit, a duplicate pair and a path-less finding whose evidence starts `src/pricing/fee.ts:3`: 2 verifier calls (not 4), 2 inline comments, 2 `post-filter` drops in the run's coverage.
   - `cc4_filter`: ComposeWorld, pipeline + postfilter on: the second pass's answer carries a nit, a duplicate and an unanchored finding; the Core line says `1 nit, 1 duplicate dropped`; the kept finding is anchored.
   - `cc4_zero`: zero findings with every item checked on a code change: pass 3 with the 3-likely-defects ask; its answer accepted; never sent twice.
   - `cc4_docs`: the same on a docs-only change: accepted at once.
   - Off: the existing `test_cc4_review_pipeline.py` and `test_pr_review.py` runs, unchanged artifacts.
5. **Docs** — HOW-IT-WORKS (077 and CC4 sections), followups README (delete 080's section, add the Done line), CHANGELOG.

## Risks

- `pr_review/pipeline.py` is the 077 trust boundary: the filter only removes or anchors, never adds or rewrites text.
- `compose/review_pipeline.py` is shared by 029, 069 and 076 code paths: `postfilter`'s default (`extra=False`) keeps every existing caller identical.

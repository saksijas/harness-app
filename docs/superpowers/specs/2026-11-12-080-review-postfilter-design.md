# 080 Review post-filter and a second pass

**Date:** 2026-11-12. **Roadmap:** [080](../followups/README.md). **Base:** `main` at `6e31469b` (077 #232 in). **Operator:** no approval round (unattended build). **Migration:** none.

**Source:** control-center `app/src/server/jobs/postfilter.ts`, `jobs/second-pass.ts`, `jobs/checked-defects.ts`.

## Problem

Control-center runs code after its reviewer model: nits and weak findings are dropped, unproven severe findings are capped, findings are anchored and de-duplicated, and a second pass in the same session finishes the checklist, refutes each finding and, when a code PR has no findings at all, asks for the three most likely defects. Switchboard has two review surfaces that already do part of this: the **077 PR reviewer bot** (`pr_review/`) and **CC4's task-review pipeline** (`compose/review_pipeline.py`). The item says: diff first, port only the gaps.

## The two surfaces do not share a pipeline

077 works on `Finding` dataclasses (`blocking` / `non-blocking`, required `evidence`, a verifier session per finding). CC4 works on a review agent's `verdict` tool dicts (`Critical` / `Important` / `Minor`, optional `confidence` and `proven`, a `checked` list, same-session bounces). Nothing is shared but the idea. So the rules that are gaps on both are written once as pure functions in a neutral module (`switchboard/review_postfilter.py`) and applied at each site through a small adapter; the rest is ported where the gap is.

## Gap table

| Rule (control-center) | 077 PR reviewer (`pr_review/`) | CC4 task review (`compose/review_pipeline.py`) | 080 does |
| --- | --- | --- | --- |
| Drop nits (category `nit`/`style`/`naming`/`typo`/`formatting`, or a title starting `nit`) | **Half.** An off-enum category (`nit`, `style`, ...) is dropped at normalisation, `pr_review/findings.py:317`. A title `Nit: ...` with an enum category survives. | **Gap.** `Minor` is kept and nothing reads the text. | Drop a finding whose title (077) or text (CC4) starts as a nit. Both. |
| Drop confidence < 0.5 | **Not applicable.** The schema has no confidence (`pr_review/findings.py:143`); every candidate goes to its own refuting verifier instead (`pr_review/pipeline.py:422`). | **Exists.** `compose/review_pipeline.py:154`. | Nothing (D4). |
| A high finding with no tool evidence is capped at medium | **Exists, stronger.** A finding without `evidence` is dropped (`pr_review/findings.py:320`); a blocking finding the verifier did not confirm is *unverified blocking* and the review is `incomplete` (`pr_review/pipeline.py:317`). | **Exists.** An unproven `Critical` is recorded as `Important`, `compose/review_pipeline.py:157`. | Nothing. |
| No anchor: take `path:line` from evidence[0]; else keep it, marked unanchored | **Gap.** `path` is optional (`pr_review/findings.py:323`); a path-less finding is never inline (`pr_review/render.py:196`) even when its first evidence step is `file:line`. | **Gap.** A path-less finding stays path-less even when its text starts with `file:line`. | Anchor from evidence[0] (077) / the text's leading `file:line` (CC4). Both. Unanchored findings stay (D3). |
| Dedupe (same title, or same `path:line` and title words overlap >= 0.5; keep the more severe) | **Gap.** | **Gap.** A `checked` defect is drafted even when a finding names the same thing (`compose/review_pipeline.py:164`). | Shared rule. Both. |
| Second pass: refute each finding | **Exists, in its own session.** A verifier per candidate, `pr_review/pipeline.py:422`. | **Exists, same session.** `SECOND_PASS`, `compose/review_pipeline.py:327`. | Nothing. |
| Second pass: finish unchecked checklist items | **Gap, not ported.** No `checked` list in the schema. | **Exists.** "Not yet in checked" (`compose/review_pipeline.py:352`), forced third pass (`:329`, `:333`). | Nothing (D6). |
| Zero findings on a code change: name the 3 most likely defects and check each | **Gap, not ported** (D6). | **Gap.** Zero findings with every item checked is accepted at once (`compose/review_pipeline.py:331`). | CC4 only: the forced third pass also fires on a code change with zero findings, and asks for the 3 most likely defects. |
| Checked results that name a defect become findings (`checked-defects.ts`) | Not applicable (no `checked`). | **Exists.** `drafts`, `compose/review_pipeline.py:164`. | Nothing (dedupe now covers its duplicates). |
| Lender / test-lender rules | **Exists.** `apply_repo_rules`, `pr_review/findings.py`. | Not applicable. | Nothing. |

## Decisions

- **D1 Two flags, both off.** 077 reads `postfilter: false` in `pr-review.yaml`; CC4 reads `settings.review.postfilter: false` (only meaningful with `review.pipeline` on). The surfaces are configured in different files, so one flag would have to live in the wrong one. Off: nothing changes; every existing E2E artifact stays byte-identical.
- **D2 One pure module.** `switchboard/review_postfilter.py`: `is_nit(text)`, `anchor_of(text)`, `same(a, b)` and `dedupe(items, ...)`. No db, no config. Both sites call it.
- **D3 "No anchor becomes a draft" maps to "anchor it if you can".** In control-center every kept finding is an operator draft; the rule's effect is `ensureFileAnchor` plus a note. Switchboard has no draft state on either surface (077 posts, CC4 records the verdict), and holding a real defect back for want of a line number would lose it. So: anchor from the first `file:line`; an unanchored finding is kept as today (PR-wide in 077's body, path-less in CC4).
- **D4 No confidence in 077.** Adding a model field changes the ported reviewer-agent schema and prompts; 077 already spends a refuting verifier call on each candidate, which is the job confidence < 0.5 does in control-center.
- **D5 Where the 077 filter runs.** Nits and anchors after normalisation; dedupe after the repository rules (fix round 1: a survivor a rule drops must not take its twin with it); all before the verifiers, so a nit or a duplicate costs no verifier call.
- **D10 (fix round 1) Nits are the word nit only, and never severe.** "Typo:", "Naming:", "Style -" can lead a real defect, and a blocking/Critical/Important finding titled "Nit:" is kept. Same-title dedupe needs the same file (or a path-less side); dedupe compares with a group's survivor only; an anchor is never a host:port (077 accepts only the PR's changed files). Dropped ones go to `dropped` with `source: "post-filter"` and a reason (`nit`, `duplicate of F2`). `pr-review learn` reads only `source: "verifier"`, so it is not skewed.
- **D6 No zero-finding / checklist pass in 077.** 077's sessions are one-shot (`pr_review/sessions.py` has no resume), so "in the same session" is impossible, and a fresh reviewer call on every clean PR doubles the review's cost. Follow-up: needs session resume in `pr_review/sessions.py` and a `checked` field in `CANDIDATE_SCHEMA`.
- **D7 CC4's zero-finding pass reuses pass 3.** Pass 3 already means "you found nothing; look again", is sent at most once and its answer is accepted as it is. With the flag on, it also fires when the change is code (triage has a bucket other than `docs`) and no finding is left, and its text adds the 3-most-likely-defects ask. No new event kind, no new state.
- **D8 CC4's dedupe and nit rule run in `postfilter`,** after the confidence drop and the cap. They are counted apart from the confidence drop (`removed` in the RESULT event, `N nits, N duplicates dropped` on the Core line) so the existing "dropped (confidence below 0.5)" line keeps its meaning.
- **D9 The flag is not part of 077's release id.** Flipping it does not re-review a head already reviewed. Cost if wrong: the operator re-asks with `scope=full`/force.

## Out of scope

- control-center's category enum mapping, the data-floor rule, the lender-example "unverified" state, the oversized S1 finding (077 has its own gates), `low` drafts, the computed review status.
- A UI. Both surfaces show the result where they already do (077: the GitHub review and the run's coverage; CC4: the Core line and the RESULT event).

## Failure modes (written before the code)

1. A real finding is dropped as a nit because its text merely contains "nit" (e.g. `unit`, `init`): the match must be at the start and a whole word.
2. Dedupe drops the more severe finding of a pair, or drops two findings that only share a file.
3. Dedupe across a re-review's carried findings and fresh ones loses a `prior_id` link.
4. An anchor derived from evidence points outside the repo (`../x:3`) or at line 0.
5. With the flag off anything changes: prompt, verifier calls, counts, artifacts.
6. CC4's zero-finding pass loops (sent twice) or fires on a docs-only change.
7. CC4's zero-finding pass fires when the verdict has findings, or after a pass 2 whose answer kept findings.
8. The 077 dropped list with a new `source` breaks `pr-review learn` or the run record.
9. A CC4 finding's derived anchor gives a `line` without a `path` (worker_tools refuses that shape elsewhere).

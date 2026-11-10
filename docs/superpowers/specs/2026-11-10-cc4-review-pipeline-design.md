# CC4 Review pipeline in code

**Date:** 2026-11-10. **Roadmap:** [CC4](../followups/README.md#cc4--review-pipeline-in-code). **Operator:** "start fresh from main" (`cc4/s1` does not exist), no approval round. **Base:** `main` at `dce30600`. **Migration:** none.

## Problem

A composed review agent's review is whatever its prompt makes of it. Nothing in Core decides which checks apply to a change, records which ones the reviewer really made, asks the reviewer to argue against its own findings, or drops a weak finding. A reviewer can approve with half the checklist unread, or post a "Critical" it never proved. The control-center review (2026-10-13) moved these mechanics out of the prompt and into code (`triage.ts`, `checked-defects.ts`, `second-pass.ts`, `postfilter.ts`).

## Where reviews run today

- **Composed review agents** (`capability review`) are the live path. They call the `verdict` tool (`approve`, `changes` or `escalate`; text; 055's `findings`, `accept`, `followups`). `ComposeAgentHandler.handle_tool` gates the call (029's admission check), writes the notebook verdict line and summary, then 055 posts on GitHub when it is on.
- **The workflow review step.** Since 031 Task 14 its only kind is the stack review (`StackVerdictOut`, an output file with packets). Deliver's `VerdictOut` loads as history only.

CC4 is built on the first path. The stack review is left out (see Limits).

## Decisions

**D1. Setting.** `review.pipeline: true|false`, default **false**, beside 029's `review.admission_check`. The README says to judge CC4 with 008's blind re-runs before it becomes the default. With it off, Core triages nothing, adds no prompt section and no pass, and a verdict is handled exactly as today. The verdict tool takes the new optional keys either way (D4). Without them, a body is unchanged.

**D2. Triage in code** (`compose/review_pipeline.py`, pure, no model). `triage(paths) -> {buckets, items}` sorts the changed paths into risk buckets by path pattern and unions each bucket's checklist items. `VERSION = "cc4.1"` names the table: it is Core text, versioned like 029's patterns.

| Bucket | Matches (lower-cased path) | Items |
| --- | --- | --- |
| schema | `migration`, `.sql`, `schema` | migration, tx, identity |
| state | `/core/`, `store`, `records`, `service`, `db` | tx, identity, one-check, cache |
| security | `security`, `auth`, `egress`, `secret`, `permission`, `token`, `sandbox`, `guard` | secrets, one-check |
| interface | `cli`, `/web/`, `api` | refusal, rename |
| ui | `web-ui/`, `.tsx`, `.ts`, `.css`, `.vue` | escape |
| docs | `.md`, `docs/` | docs |
| config | `.yaml`, `.yml`, `.toml`, `config` | config |
| code | any other file | rename, durable-state |
| (always) | | tests, skipped |

The items' texts are short Core versions of the repo's own checklist classes (015 W1 and W2, `docs/review-checklist.md`). Each repo's checklist document stays fenced in the prompt as data, as today.

**D3. When triage runs.** When a review agent's run starts, right after 015's `review_docs.capture`: head is the agent's `checkout_ref`, and base is `merge-base(head, default branch tip)`. The diff is read with `git diff --numstat` (bounded, pinned, never blocking: a git error triages with no paths, so only the always-on items apply). It is kept as one task event on the agent, `compose.review_triage {version, base, head, files, buckets, items}`. It holds no paths: they are untrusted names, and the bucket names are enough. The agent's first prompt gets one Core section after the review documents. It names the buckets and lists each item as `- <id>: <text>`. It asks for a `checked` entry per item and explains the passes.

**D4. The verdict's new keys** (`worker_tools.review_keys`, checked like 055's; a bad shape is refused by the tool and nothing is written):
- `checked`: at most 40 entries `{item, status, method?, result?, defect?, reason?, severity?, path?, line?}`. `status` is `checked` (method and result required) or `not_reached` (reason required). `defect: true` on a checked entry says its result names a defect (`severity` defaults to Important).
- Each finding may add `plain` (a plain-terms summary for product readers), `confidence` (0 to 1) and `proven` (true when the reviewer reproduced it, or a test or trace shows it).
- **Finding format.** A finding with `plain` gets the text `<plain> — details: <text>`, cut to the finding cap. The plain words come first everywhere the text goes (055's GitHub lines, the notebook). This holds with the pipeline off too, so nothing the reviewer wrote is dropped.

**D5. The passes.** In `handle_tool`, before 029's gate. A review agent's verdict while the pipeline is on, unless it is a 055 recheck (`accept` or `followups` given) or answers a 029 bounce (see below):
- **Drafts.** Every finding, plus one draft per `checked` entry with `defect: true` whose item this round has not already drafted. Its text is `<item>: <result>`.
- **A 029 bounce's answer** is never sent back again, but its findings are post-filtered (D6) and recorded as a one-pass result (review fix, 2026-11-10).
- **Unreached.** Every triage item with no `checked` entry, or only `not_reached` entries, across this round's passes.
- **Pass 1** (no pass pending): drafts → **second pass**. No drafts but unreached items → **forced third pass**. Neither → accepted.
- **Second pass** (the tool's answer, in the same live turn, as 029's bounce: no orchestrator wake, no verdict recorded):
  > Second pass (Core): before Core records this verdict, try to refute each finding below: read the code again, run the check, look for the guard you may have missed. Then call verdict once more with only the findings that survive, each with plain (a plain-terms summary first), confidence (0 to 1) and proven (true only when you reproduced it or a test shows it). Leave out the ones you refuted. Core drops a finding below confidence 0.5 and records an unproven Critical as Important.
  followed by the numbered drafts and, when any, the items not yet reported.
- **Forced third pass:**
  > Third pass (Core): you report no findings, but these checklist items are not checked yet: <ids>. Check each one now and call verdict again with a checked entry for each: checked (method and result) or not_reached (the reason). Core records the next verdict as it is.
- **The answer to a second pass** is post-filtered (D6). If nothing survives, unreached items remain and this round had no third pass, a forced third pass follows. Otherwise it is accepted.
- **The answer to a third pass** is post-filtered and accepted: never sent back again. A round is at most three passes.
- A pass is an event `review_pipeline.pass {task_id, pass, version, drafts, unreached, held}` on the agent (`held`: the verdict Core did not record yet, its text cut to 4,000 characters). It is written in one transaction with the Core notebook line `<id> review: second pass (<n> draft findings)` or `<id> review: third pass (<n> items unchecked)`.

**D6. Post-filter** (`postfilter(findings)`, pure):
- A finding with a confidence below 0.5 is **dropped**.
- A `Critical` not proven is **capped** at `Important` (high to medium; the verdict's severities are Critical, Important, Minor).
- A finding without a confidence is kept. Core asked for one but cannot score it; it counts as unscored.
- Core never changes the verdict's kind. A `changes` verdict whose findings were all dropped stays `changes`, and the result line says so.

**D7. Accepted.** One transaction: the event `review_pipeline.result {task_id, version, passes, kept, dropped, capped, unscored, unreached, unanswered}` (each dropped finding's text and confidence are kept: nothing is silently removed), and the Core notebook line `<id> review pipeline: <passes> pass(es), <k> kept, <d> dropped (confidence below 0.5), <c> capped at Important[, not reached: ids]`. The body that goes on (notebook verdict line, summary, 029's gate, 055) has the filtered findings, normalised to 055's keys. The kept findings are appended to the summary text (`Findings:` and one line per finding), so the orchestrator sees them with 055 off too.

**D8. Unanswered pass.** If the reviewer's turn ends with a pass pending (it never called verdict again), the held verdict is accepted on its idle: post-filtered, written as a result with `unanswered: true`, and given its notebook verdict line and summary, then 055. This follows 029 D6: nothing loops and nothing is lost. The held verdict also goes through 029's admission check (review fix, 2026-11-10). With no live turn left to bounce, an approve that admits a failure is recorded **flagged** at once: the notebook line `review: approve, admits: "…"`, the `flagged` outcome (the situation card) and 055's admits body. These are written in the same transaction as the result.

**D9. Recovery.** The state is events. After a daemon restart, a pending pass is still pending: the next verdict answers it, or the idle accepts the held one.

## Not changed

Stack reviews (`StackVerdictOut`) and Deliver's `VerdictOut` (history). The verdict tool's kinds. 055's store and grammar. 029's patterns. Migrations. With the pipeline off, the review prompt and the handling of a verdict.

## Limits

- **Stack reviews** (the workflow review step) get no pipeline. Their verdict is an output file read after the run ends, so a same-session second pass would need the output follow-up path. Named follow-up: **CC4b**, the pipeline for stack review steps.
- A 055 recheck (`accept`/`followups`) skips the pipeline: it rechecks deltas, not the checklist.
- A later verdict on a moved head, without 055, is triaged against the head the run started at.
- The bucket table is a first cut from this repo's layout. Its precision is judged with 008 before the default flips (D1).

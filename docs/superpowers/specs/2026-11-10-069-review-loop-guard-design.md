# 069 Review loop guard: decline late findings on code the reviewer already saw

**Date:** 2026-11-10. **Roadmap:** [069](../followups/README.md#069--review-loop-guard-decline-late-findings-on-code-the-reviewer-already-saw). **Operator:** no approval round. **Base:** CC4's PR branch (PR #209, `sb/t_d0b468c0102a`), stacked. **Migration:** none.

## Problem

A re-review often holds only findings on code that has not changed since the reviewer's first review: in control-center's research, 26 of 167 re-review rounds on 35 PRs. Each one sends the builder another round for code the reviewer already passed once. Nothing in Core tells a late finding on unchanged code from a finding on the change.

## Decisions

**D1. Setting.** `review.loop_guard: true|false`, default **false**, beside CC4's `review.pipeline`. With it off, Core records nothing and changes nothing.

**D2. Where.** A composed review agent's verdict, at the point Core records it:
- in `ComposeAgentHandler.handle_tool`, after CC4's pipeline and 029's gate have let it through (a bounce is not a recorded verdict, so it is not judged);
- in CC4's `on_review_idle`, on the held verdict Core accepts when a pass went unanswered.

Both call the same `review_guard.judge`. This includes 055 rechecks (`accept`/`followups`): that is the CC9 delta re-review.

**D3. F1 and H.** Every verdict the guard sees is an event `review_guard.reviewed {agent_id, head, kept}` on the composed task (`kept`: the findings Core passed on). **F1** is the head of the task's oldest `reviewed` event: the first reviewed head, whichever review agent gave it. **H** is the head this verdict reviewed: the 055 recheck head when a 055 recheck is pending, else the agent's `checkout_ref` (`review_gh.flow.reviewed_head`, which 055's own post now uses too). Nothing existing records a verdict's head with 055 off, so this event is the new state.

The guard judges only a re-review: F1 exists, F1 ≠ H, both are commits. Otherwise every finding is kept (and the event records the head).

**D4. The diff.** `git diff -U0 -M F1 H` in the repo (blocking git in a thread, pinned like CC4's triage). It is parsed into, per file, the new path, the old path (a rename) and the changed line ranges on H's side, plus the changed lines' text. A git error keeps every finding, with the Core line `loop guard: no diff <F1>..<H>, nothing declined`.

**D5. The judgement**, for each finding, in order; the first rule that applies decides:
1. **Never declined** (kept):
   - blocking: severity `Critical`;
   - security or authorization, data loss or migration, money/pricing/sizing, a failing test/build/typecheck: a word pattern on the finding's text, its plain words and its path (`PROTECTED`, versioned `VERSION = "069.1"`);
   - no path (nothing to judge against).
2. **A repeat** (kept): an earlier verdict's kept finding on the same path with the same line or at least half its words. A finding the reviewer raised before and the builder has not settled is not a late one.
3. **Changed code** (kept): the file is in the diff (new or old path) and the finding has no line, or a changed range on H's side lies within 10 lines of it.
4. **A changed caller** (kept): a name the finding mentions (a backticked span or a code-like word: `a_b`, `a.b`, `a()`, `camelCase`) appears on a changed line of the diff.
5. Else **declined**, reason `unchanged since your first review at <F1 short>`.

**D6. A decline.** One transaction, with the verdict's own Core line (handle_tool) or CC4's result (idle): the `reviewed` event, one event `review_guard.declined {decline_id, agent_id, f1, head, finding, reason}` on the composed task per decline (`decline_id` = `<agent_id>.<n>`), and the Core line `<agent> loop guard: declined <d> of <n> finding(s) on code unchanged since <F1 short>`. The verdict goes on (notebook summary, 029, 055) with the kept findings only. Core never changes the verdict's kind (CC4 D6's rule). When any finding is declined, the summary the orchestrator reads is the verdict's text, its kept findings as a `Findings:` list (CC4's format, one shared helper `review_pipeline.summary_of`) and the line `Core declined <d> finding(s) on code unchanged since <F1 short> (loop guard): the task card lists them.`

**D7. The task card.** `TaskCardOut.declines`: the composed task's declines not yet reopened, oldest first, each `{decline_id, agent_id, severity, where, text, reason}` (agent text, rendered as text nodes), with a **Reopen** button.

**D8. Reopen.** `POST /api/tasks/{task_id}/review-declines/{decline_id}/reopen`:
- 404, nothing written: not a composed task, or no such decline.
- 409, nothing written: already reopened (checked inside the write's transaction).
- 200: one transaction writes `review_guard.reopened {decline_id}` and the finding's text as a summary under the reviewer (fenced agent text); then Core's wake line to the orchestrator (`compose_waker.invariant`): `The operator reopened <agent>'s declined review finding <id> (<severity> · <where>): pass it to the builder`. The orchestrator passes it on, with 055 on or off.

## Not changed

The verdict tool, its kinds and keys. CC4's passes and filter. 029's patterns. 055's store and grammar. Stack reviews. Migrations.

## Limits

- "No changed caller" is a name match, not a call graph: a finding that names nothing a changed line holds can be declined though a caller changed out of sight. The operator's Reopen is the way back.
- A reopened finding goes to the orchestrator, not into 055's store: with 055 on, it is not a GitHub thread and crew's merge check does not see it. Named follow-up: **069b**, a reopened finding as a 055 finding.
- 029's own idle path (a held approve, no findings) is not judged: it has no findings.

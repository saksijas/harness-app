# 076 Review before PR: Core refuses `open_pr` until a review passed the head

**Date:** 2026-11-11. **Roadmap:** 076 (new). **Size:** S. **Base:** main at 391ebb61 (071, 069, 073 merged). **Migration:** none.

## Problem

The orchestrator opened PRs #216, #217 and #218 without running a reviewer on their final heads. The rule "review the head before the PR" lives only in prompts; Core opens any PR the plan check lets through.

## Decisions

**D1. Setting.** Per repo, in `repos.yaml`: `review: {required_before_pr: true}`, default **false**. A field of `config.ReviewConfig` (beside `checklist`, `target_documents`; `extra="forbid"`, so a misspelling fails the load as today). The example `config.example/repos.yaml` gets it, commented. With it off, `open_pr` behaves as today.

**D2. The reviewed head, recorded.** Nothing today records a verdict's head and kind together as data: the notebook line `<agent> review: <kind>` is display text (070 replaces it), 069's `review_guard.reviewed` exists only with the loop guard on, and 055's `recheck_head` moves. So each recorded verdict writes one event `review_gate.verdict {task_id, kind, head, passes}` on the review agent, **in the verdict's own transaction**, through one helper `review_gate.record_tx`. It is called where Core records a verdict line, and only there:
- `ComposeAgentHandler.handle_tool` (after CC4, 029, 069 and 070 have run: a bounce records nothing);
- `review_pipeline._accept(unanswered=True)`, CC4's held verdict on idle;
- `admission_check.on_review_idle`, 029's held approve recorded flagged.

`head` is `review_gh.flow.reviewed_head` (069 Task 2's shared helper: a pending 055 recheck's head, else the agent's `checkout_ref`), read before the transaction. A head that is not a 40-hex commit is recorded as null (it never matches). The event is written for every repo, setting on or off, so turning the setting on mid-task counts the reviews already done.

**D3. What passes** (`passes`, decided once, at record time):
- `approve`, not flagged by 029 (an approve that admits a failure is never clean, 5n);
- **changes-resolved:** `changes` that 070's `review_gh.flow.process_pass` passes (only process demands; with 055 on, every earlier finding accepted). This is the one check 070 already uses for both review gates; no second definition.
- Anything else (`changes` with a real finding, `escalate`, a flagged approve) does not pass.

**D4. The check.** `review_gate.refusal(core, task_id, sha) -> str | None`, SQLite only. Among the task's review agents not running a turn (state `idle` or ended: a verdict whose turn is still live may be followed by another), take each agent's **latest** `review_gate.verdict`. The head passes when at least one such verdict is at `sha` and every one at `sha` passes. So:
- an approve at an older SHA is stale: refused (the message names the reviewed SHA);
- a `changes` at the head refuses until the builder pushes a new head and a review of it passes (a later approve by the same agent at the same head replaces its `changes`, as its latest);
- two reviewers of one head (074's quorum): one `changes` refuses even when the other approved.

**D5. Where.** In `publish.open_pr`, right after `checked_tip` returns the head's GitHub tip and before the stack check and the eval-capture branch, so the live and the captured path both pass through it. Only when the task repo's `review.required_before_pr` is on. A refusal raises `Refused` before any write (no event, no PR row). Messages (each names the SHA and what clears it):
- `no PR opened: <branch> at <sha12> has no review (repos.yaml review.required_before_pr): spawn a review agent with checkout_ref <sha40> and open the PR once it approves`
- `... at <sha12> was reviewed only at <old12>: review the new head (checkout_ref <sha40>)`
- `... at <sha12>: <agent> asked for changes; fix them, push, and review the new head`

**D6. Stacks.** `open_pr` is called once per PR of the stack with that PR's head branch; the check is keyed by that head's tip SHA only. A review of the lower PR's head does not cover the upper PR's head (another SHA), nor the reverse. Each PR needs a review agent spawned with `checkout_ref` at its own head.

## Not changed

The verdict tool and its kinds. 029, CC4, 069, 070, 055's own logic and records. `finish(pr)`, `push_branch`, the merge lane. Migrations.

## Open questions (with the recommendation)

1. **013 plan tasks** (`plan_run._open_pr`, `tree=True`): Core opens each plan task's PR as soon as its builder goes idle, with no composed reviewer between; 013 reviews on GitHub after the PR opens (`on_review_pass`). With the gate on, every plan task would fail "pushed, but no PR". **Recommend:** exempt `tree=True` calls, with a Core line `review gate: plan task PR, reviewed on GitHub (013)`, and a named follow-up **076b** (a composed review per plan task before its PR).
2. **The operator's own message** (`operator_ask.asked`, which skips the plan check): **recommend no bypass**: the setting is the operator's policy; turning it off for the repo is the way out.
3. **A head that moves after the PR opened** (`push_branch` to the PR, then `finish(pr)`): out of this brief ("a PR cannot open"). **Recommend:** named follow-up **076c**, the same `refusal` at `finish(pr)` per PR of the stack.

## Limits

- The reviewed SHA is the reviewer's checkout (or 055's recheck head), not what it actually read; a reviewer told to look at another commit is still recorded at its checkout.
- A verdict recorded before this change has no event: on an upgrade, an in-flight task needs one more review.

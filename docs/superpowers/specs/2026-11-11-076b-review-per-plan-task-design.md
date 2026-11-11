# 076b A review per plan task before its PR

**Date:** 2026-11-11. **Roadmap:** 076b (named in 076's open question 1). **Size:** S. **Base:** main at 009c53aa. **Migration:** none.

## What

013 runs an approved plan's tasks. When a task's builder goes idle, Core pushes `sb/<task>-<key>` and opens the task's PR at once. 076's gate exempts these PRs (`tree=True`), so a plan task's PR opens with no composed review of its head.

With the repo's `review.per_plan_task` on, Core reviews each plan task's pushed head before it opens that task's PR.

## Why

This is the same rule as 076, applied per plan task: no PR without a review of its own head. Each task needs its own match, because two plan tasks can share a commit. A task that adds nothing on its base has its base's tip as its head, and task A's approve must never open task B's PR.

## Decisions

1. **Setting.** `repos.yaml` `review.per_plan_task: bool = False` sits in `config.ReviewConfig` next to `required_before_pr`, with `extra="forbid"`. With it off, `plan_run` runs exactly as before. The e2e test checks that no reviewer is spawned and no event is written.
2. **Gate.** In `plan_run._built`, after the push and before `_open_pr`, Core calls `review_gate.refusal(core, task_id, target, sha, agents=<that task's reviewers>)`. `refusal` and `_latest` take an optional `agents` filter, and with no filter they behave as 076 does today. The check matches on the head SHA (076's rule) and on the plan key, through the agent set.
3. **Which reviewer belongs to which task.** The reviewer's brief starts with `plan_graph.REVIEW_MARK`: `[Core] Review of plan task <key> of task <task> (076b).` `plan_graph.reviewers` and `of_reviewer` parse it. review_quorum's retry and review_fallback's move both copy the brief, so a retried or moved review still counts for the same task. This needs no new table or migration. Each spawn also writes the event `compose.plan_task_reviewing {key, agent_id, head}` for audit.
4. **Spawn.** `compose_agents.spawn(..., capability="review", runtime="claude", account=None, checkout_ref=sha)` is the same path that review_quorum and review_fallback use. The task's state becomes the new `reviewing`, with `head_sha` set to the pushed head. `reviewing` is in `plan_graph.STATES` and `STARTED`, and `active` treats it as moving. It is not in `STACKABLE`, because the task has no PR yet. Plan reviewers are added to `plan_graph.agent_ids`, so like plan builders they never count for the orchestrator's waits (013 D7).
5. **Verdict.** The reviewer's idle (`ComposeAgentHandler.on_idle`, after 029 and CC4 record held verdicts) calls `plan_run.on_review_idle`. That runs `_at_head`, the second half of `_built`, at the stored head:
   - a pass opens the PR;
   - a `changes` sends the review to the task's own builder (`agents.message`), once per head (event `compose.plan_task_review_changes`). The builder's next idle pushes, and the new head gets a new reviewer;
   - past `review.github_rounds` (055's cap and knob), or on any non-pass that is not `changes` (an escalate, or a flagged approve), the task is parked as `failed`, with no orchestrator wake. The operator gets one `ask` question, the same way 055's `_ask_operator` asks.
6. **Recovery.** The tick (`plan_run.tick`, which now selects `reviewing`) re-checks each `reviewing` task at its stored head with `_at_head`, without pushing, as `built` would be re-checked. Three cases:
   - a verdict that landed while Core was down is acted on;
   - a reviewer in a turn is waited for;
   - an idle reviewer with no verdict at the head gets one nudge, "Give your verdict with the verdict tool." (event `compose.plan_task_review_nudged`, which records how many turns had ended);
   - if a later turn ends with still no verdict, that reviewer is stopped and replaced at the same head;
   - after `REVIEW_SPAWNS` (2) such reviewers, the task is parked as `parked: reviewer gave no verdict`, and the operator is asked one question.

   Every step writes a notebook line. Turns are counted from `run.status` idle events, so this survives a restart.
7. **055 and 069 isolation.** A plan reviewer's verdict is not posted on GitHub: `review_gh.flow.on_verdict` returns early for one. The task's bottom PR belongs to another plan task, and 055 would wake "the last live builder", which could be the wrong one. Its reviewed head is its own checkout, never that PR's recheck head (`review_gate.head_of`). Its notebook summary keeps the findings (`review_pipeline.summary_of`), so the builder receives them even with CC4 off.
8. **UI.** `PlanGraph` shows the `reviewing` label with the `waiting` chip, and `usePlanGraph` keeps polling while a task is reviewing.

## Deviations from the brief (forced by the code)

- **"approve re-runs `_built`".** `_built` pushes first, and `push_branch` refuses to re-push an unmoved head ("nothing to push"), which would fail the task. So the reviewer's idle and the tick run `_built`'s second half at the head that is already pushed (`_at_head`). A builder's idle that leaves the head unmoved during `reviewing` does the same instead of failing.
- **"`changes` wakes the builder through the existing 055 and CC4 path".** 055's `_to_builder` is keyed on the task's PR, and it messages the task's last live builder. A plan task in review has no PR yet, and that builder may be another task's. Core uses the same primitive 055 uses (`agents.message`), aimed at the task's own builder. CC4 still runs as usual on the reviewer's verdict.
- **"park the task".** No `parked` state exists, and the brief adds only `reviewing`. A parked task is `failed`, with `why` starting "parked:". Its dependents wait, as for any failed task.

## Tests

- `tests/test_076b_plan_review_gate.py` (unit): A's approve never passes B's head at the same commit; the filter keeps B's own `changes`; the review mark round-trips and is never matched mid-text; the setting defaults off and rejects a misspelling; `reviewing` is started but not stackable.
- `tests/e2e/test_076b_plan_task_review.py` (WakeCostWorld, real daemon):
  - with the flag off, the run is unchanged;
  - with it on, there is no PR before a pass;
  - C's approve opens C's PR while B stays `reviewing`;
  - B's `changes` reaches B's builder only, and the fix is reviewed again at the new head and then opened;
  - with the round cap at 1, the task parks and the operator is asked exactly once;
  - after a restart, a verdict Core never acted on is acted on by the tick, with no second reviewer;
  - a reviewer that is silent gets one nudge (the tick adds no second one), is replaced on its next idle, and once the cap is past, the task parks with one question.
- `web-ui/src/components/PlanGraph.test.tsx`: the `reviewing` label.

## Limits

- A brief that someone else writes with the review mark at its start is treated as a plan reviewer. Only Core and the orchestrator spawn review agents.

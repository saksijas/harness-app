# Questions go to the orchestrator first

Date: 2026-10-28. Task t_b0f95e95d337. The operator approved building it
directly ("fix you and remove these flows"); this file is the record.

## Why

A jo-loans planner asked the operator to paste PR #4643's spec because its
checkout lacked the branch. The orchestrator's question wake could not fetch
it (`sync_repo`, `host_command` and its reads are user-message only), so it
escalated. Workers' decision and failure questions skip the orchestrator
altogether.

## What changes

1. **Orchestrator first, for every worker question.** A run question of kind
   `routine`, `decision` or `failure` is held for the orchestrator (body
   `orchestrator_first: true` for decision and failure, set when Core raises
   it while the orchestrator is up). It reaches the operator only once
   escalated: by the orchestrator (`escalate_question`, which now needs a
   one-line `why` and a `recommendation`), or by Core (orchestrator off or
   degraded: at once; else after `delivery.routine_answer_minutes`).
   - The direct worker-to-operator routes for those kinds go: Telegram, the
     inbox, the task stage and the attention gate follow one helper
     (`core.models.held_by_orchestrator`).
   - Core's own gates stay the operator's: plan approval, merges, the
     CI-files Allow, the agent-config Allow (`hook_config`), the budget cap
     (money), permission questions and every workflow question. Deliver
     step runs keep their engine path (Task 14 removes Deliver).
   - The orchestrator answers a decision with `answers` and a failure with
     `action`; a reopening action (`retry`, `requeue`,
     `retry_other_account`) only on a task the operator started (B-R3).
   - `ask_operator` (composed tasks) carries `why` and `recommendation` too.
   - Escalated questions show the one-line why and the recommendation to the
     operator (Telegram card, dashboard question body).
2. **Read and fetch tools in question and task wakes**, each audited (the
   `orchestrator.tool` event), never a publish, never a write outside agent
   checkouts: `github_read`, `github_prs`, `linear_read`, the connector reads
   (writes still wait for the operator's tap), and three new tools:
   - `fetch_ref(repo, ref)`: Core fetches a PR head, branch or tag of a
     registered repo from GitHub into `refs/switchboard/fetch/...` of the
     clone (never a local branch).
   - `gh_api(path)`: `gh api` GET of `repos/<registered slug>/...`, fenced
     and capped.
   - `place_file(target, repo, ref, path)`: Core copies `<ref>:<path>` from
     the clone into the asking agent's checkout under
     `.switchboard/fetched/` (target: the wake's own question, or an agent
     of the wake's tasks).
3. **Agent checkouts fetch what the task names.** Before a composed agent's
   workspace is made, Core fetches the task's target PR or branch and every
   same-repo PR or branch linked in the brief into
   `refs/switchboard/fetch/...`; a failure is a notebook line, never a
   blocked start.
4. **Agent prompts**: read GitHub, Linear and Notion links yourself (gh, the
   fetched refs); if blocked, ask the orchestrator, never the operator.
5. **Orchestrator prompts**: verify with every tool you have (gh reads,
   Linear, Notion, git fetch, the repo, task notes, Switchboard state), fix
   access gaps yourself (fetch_ref, place_file), escalate only scope, risk,
   money or the operator's taste, with a recommendation and a one-line why.
6. **Status counts**: `GET /api/questions/routing` and a card on
   Settings > Integrations: questions the orchestrator answered versus ones
   that reached the operator (last 7 days, by kind).

## Tests first

- `tests/test_question_routing.py` (its docstring lists the failure modes):
  held kinds, escalation with why, Core gates stay direct, the timeout and
  orchestrator-off paths, the orchestrator's answers and their refusals.
- `tests/e2e/test_orch_first_questions.py` and its artifact: decision and
  failure questions held, answered or escalated in the real daemon world;
  the counts endpoint.
- Policy pins (`test_m4s_wake.py`, `test_orchestrator_policy.py`): the new
  tools' classes and the session tool lists.
- Agent checkout fetch: an e2e scenario in the compose world.

Touched tier locally; CI is the gate.

# 047 Jam: execution record

**Spec:** [2026-11-03-jam-design](../specs/2026-11-03-jam-design.md). **Plan:** [2026-11-03-jam-plan](2026-11-03-jam-plan.md). **Run:** 2026-11-03, one session building all four slices as stacked PRs, by native execution (the worker could not start subagents). Each task was reviewed by the controller against the plan before the next one started.

## Slices

| Slice | Branch | Tasks | Tests that prove it |
|---|---|---|---|
| 1. Data, session, messages | `jam/s1-data-session` | 1, 2, 3 (+ the operator's resume change) | `test_migration_30`, `test_jam_store`, `test_jam_prompt`, E2E `test_jam_session` (artifact `jam_session`) |
| 2. Distil and revise | `jam/s2-distil` | 4, 5 | `test_jam_distil`, E2E `test_jam_distil` (artifact `jam_distil`) |
| 3. Publish, send, refresh | `jam/s3-publish` | 6, 7 | `test_plan_docs_pr` unchanged (artifact byte-identical), E2E `test_jam_publish` (artifact `jam_publish`) |
| 4. UI and docs | `jam/s4-ui` | 8, 9 | vitest (`jamText.test.ts`, the AppShell nav tests updated), Look `look-jam.spec.ts` at phone and desktop width, light and dark, with axe and screenshots |

## Per task: what the tests caught, slips and lessons

| Task | Fix rounds | What happened |
|---|---|---|
| 1 Migration and store | 0 | Plan as written. |
| 2 Persona and run hooks | 1 | The seed order mattered to four seed tests (a new preset in the middle shifted them): the jam persona is now seeded last. **Gap (plan):** the plan did not say where in the seed file the persona goes. |
| 3 Service, API, session | 3 | (a) The E2E caught a jam run's idle waking the orchestrator (`run_idle`): `turn_finished` now has a jam branch, as composed agents do. **Integration gap:** the plan named "no orchestrator wake" as a test but not the code path. (b) `record_task_event` inside a transaction would deadlock: `core._event` instead. (c) A manual run's first prompt is never transcribed, so the operator's first message would not show in the stored conversation: every message a jam run is given is now a `user` transcript row, and the recap is built from the transcript. |
| 3' Operator change (mid-run) | 1 | "Have it on the side … pulls out the session that we stored": a stopped jam's next run resumes the stored session (preferring its account), with a fresh seeded session as the fallback and a "continued in a new session" line; archive is reversible. The first recap mixed in the message the new run was carrying and sorted timestamp ties wrongly (a frozen clock): the recap now leaves the run being opened out and follows transcript order per run. Spec §4, §7, §8, §10 and plan D3, D8 to D10 updated. |
| 4 Distil | 0 | The turn order rule (D11) was decided here: a distil is refused while the agent answers, and messages wait while a draft is written. **Gap (spec):** the spec did not say how a draft turn is told apart from a chat turn. |
| 5 Distil API and E2E | 1 | The harness waited for "idle" after a reply, but a retry starts the next turn at once: the harness now relies on `turn_finished` being awaited. |
| 6 One publish path | 0 | The plan docs PR's E2E passed before and after with its artifact unchanged. |
| 7 Publish, send, refresh | 1 | `_run_git` strips its output (a README would lose its last newline): `gitops._git_raw` instead. The test used the wrong canary module (not a secret the scan knows). |
| 8 UI | 1 | The UI's own convention tests caught a bare `.message` and a 1280px CSS breakpoint (only 640 and 1024 are allowed): the Outputs-beside layout is a matchMedia in JS, as the Workspace's. **Slip:** `jamText.ts` was written with its test, not after a red run. |
| 9 Docs | 0 | HOW-IT-WORKS §5c, README, CHANGELOG, this record. The roadmap file is the main session's to update. |

**Lesson for planning:** state the "who hears about it" rule (orchestrator, Telegram, Home) for any new kind of run in the plan's Interfaces, with the code path, not only as a test line.

## Not done here

- The full test suite does not run locally or in CI (the operator's policy, 2026-11-03). Each PR ran its task tests and the touched tier.
- Live check: a real Claude session resuming a jam after a stop, and a real `gh pr create` for a jam output. Both are covered by the fake runtime and the fake gh only.

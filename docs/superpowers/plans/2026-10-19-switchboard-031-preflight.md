# Pre-flight conflict scan: 031 design B (before Task 1)

- **Date:** 2026-10-20.
- **Base:** b-int at 671eb24a (main, with #88, #86 and #89).
- **Unmerged inputs, read at their heads:**
  - `orchestrator-push-branch` at 98737aa6 (merge of e1d4a333, then 145b77c4 "thin floor and allow_ci");
  - `orchestrator-config-propose` at b6a96d95 (merge of e1d4a333, then 2ba352a8). PR #84 is reworked to `core/config_changes.py`.
  - Neither branch contains #86 or #89.
- **Authority:** the spec wins conflicts. No code was edited and no agents were dispatched.

**Rows checked: 158.** That is 91 task pairs (68 explicit and 23 aggregated), 14 task self-checks and 53 consumed interfaces. Findings F1–F30 are in §4, each with a proposed ruling.

---

## 1. Task pairs (shared file or interface)

The tasks share `HOW-IT-WORKS.md`, `switchboard/README.md` and `tests/e2e/compose_harness.py` as fenced sections that are only appended to. That overlap is mechanical and is not repeated below.

| Pair | Produces → consumes | Found |
|---|---|---|
| 1–2 | T1 `records` (Entry, notebook_entries kind/author/folded/closed), empty `TASK_WAKE_TOOLS` → T2 `notebook`, `note` into TASK_WAKE, `notebook_read` UNGATED | Columns match. `notebook_read` ungated leaks across tasks: **F5** |
| 1–3 | T1 `KINDS["composed"]="switchboard.compose.kind:ComposeKind"`, plan_* columns → T3 `ComposeKind`, `raise_plan_tx` | Path matches; `KindNotBuilt` until T3, as the plan says. OK |
| 1–4 | T1 `tasks.started_by`, `admit_composed(target=)`, partition test → T4 `_task_scope_refusal`, `open_task` | `started_by` writers beyond admit not owned (**F20**); T4 pins the full TASK_WAKE set before the tools exist (**F14**) |
| 1–5 | T1 `composed_tasks.branch` and `workflows.branch` (NOT NULL) → T5 `push_composed` | `workflows.branch = sb/<task>` makes push_branch's `open_delivery_of` refuse the task's own branch: **F2** |
| 1–6 | T1 `compose_agents.agent_id` = child run id → T6 spawn (queued agents) | A queued agent has no run: **F8** |
| 1–7 | T1 `compose_waits` + `one_armed_wait_per_task` → T7 `arm_tx` "replaces an armed wait" | Consistent if arm_tx fires the old one `cancelled` in the same tx. OK |
| 1–8 | T1 `turns`, `turn_cap`, `MAX_TURNS` → T8 caps | OK |
| 1–9 | T1 `open_composed`, `agents()` → T9 recover | OK |
| 1–10 | T1 records → T10 progress section | OK |
| 1–11 | T1 harness → T11 `HostileBrain(ComposeBrain)` | OK |
| 1–12 | T1 `admit_composed(started_by="operator")` → T12 instance | OK (T12 turns compose on inside the instance) |
| 1–13 | `config.py` both (T1 `ComposeSettings.intake`; T13 documents it); `admit_composed(origin, linear_id, github_issue)` | Fenced. OK |
| 1–14 | T1 migration 25, defaults → T14 migration 26, default flip | OK |
| 2–3 | `compose/tools.py`, `orchestrator/tools.py`, policy; T2 `open_point_tx`/`close_point_tx` → T3 ask answer closes "the open point the ask opened" | `raise_ask_tx` must store the entry id in the body; not specified (low; covered by T3 implementer) |
| 2–4 | T2 `note`, `notebook_read` → T4 TASK_WAKE session list | `notebook_read` in task-wake sessions: **F5** |
| 2–5 | T2 creates `web/compose_api.py`; T5 adds `/plan`; T2 `core_line_tx` → T5 CI deny line | Fenced. OK |
| 2–6 | T2 `summary_tx(core, task, agent_id, text)` → T6 handler | OK |
| 2–7 | T2 `notebooks(core, ids)` → T7 `task_prompt`, `user_prompt` | OK |
| 2–8 | T2 `core_line_tx` → T8 end-of-turn line | OK |
| 2–9 | T2 `core_line_tx` → T9 vanished-agent line | OK |
| 2–10 | T2 `GET /api/tasks/{id}/notebook → {text, bytes}` → T10 NotebookPanel | OK |
| 2–11 | `NOTEBOOK_MAX_BYTES` → invariant `notebook_le_8kb` | OK |
| 3–4 | T3 `request_plan_approval`, `ask_operator` → T4 TASK_WAKE | OK |
| 3–5 | `kind.py`, `compose/questions.py`, `engine.py`, `attention.py`, `render.py`; T5 `resolve_plan_ref` → T3 `raise_plan_tx(plan_commit, plan_blob, worktree, plan_text)` | T3 cannot fill raise_plan_tx without T5's resolver (**F30**). Answers lack `action`, `_check_answerable` and `_question_kind` gaps: **F13** |
| 3–6 | T6 agents → T3's mockup test (`composed_with_build_agent`, `a.commit_plan`) | W2 test needs W3 code: **F14** |
| 3–7 | T3 fires `compose.answered` → T7 `waker.answered` | OK |
| 3–8 | `kind.py`, `compose/questions.py`, attention, render; T8 `raise_cap_tx` while an ask is open | `raise_tx` raises Conflict when a question is pending: **F13(c)** |
| 3–9 | `kind.py` `recover` | OK |
| 3–11 | interrupt kinds → `HostileBrain` | OK |
| 3–12 | body `compose ∈ {plan, ask, ci, cap, idle}` → `EvalOperator.tend` | OK, given F13(b)'s `action` |
| 3–14 | T3 fenced hook in `apply_plan_tx` → T14 removes the plan-gate branch of the same function | T14's keep list covers `apply_plan_tx`. OK |
| 4–5 | T4 `operator_ask.asked/record_tx`, `COMPOSED_SCOPED` → T5 `publish_gate`; built `push_branch` tool | Signatures agree. The tool refuses non-manual tasks before dispatch (**F3**); `asked()` breaks with fresh user sessions (**F6**) |
| 4–6 | T4 resolves an agent's task for `message_agent`/`stop_agent` → T6 agents | Needs `records.agent()` (T1). OK, given F8 |
| 4–7 | T4 `WakeEvent/WakeContext.task_ids` → T7 sets them in the attempt paths | T4's own tests need `task_ids` set in `_attempt_fresh`; T4 owns that line. `_attempt_fresh` clears `message_id`: **F6** |
| 4–8 | `_task_scope_refusal` ← T8 cap check; `agent.py` | Fenced. OK |
| 4–9 | `agent.py` | OK |
| 4–10 | T4 `session_tools(TASK_WAKE)` → T10 `task_system_prompt` | List omits `push_branch` and `progress`: **F4** |
| 4–11 | `operator_ask` → HostileBrain operator-wake rows | OK |
| 4–13 | `open_task` and intake both admit; `started_by` rule | OK (F20) |
| 4–14 | `open_task` replaces `create_delivery` and `deliver_*`; partition test | OK |
| 5–6 | `runs.py`, `runtimes/base.py`, `runtimes/claude.py`, tools; T5 `publish_check` ↔ T6 child spec, `test_agents_never_publish` | Circular in W3 (**F14**); the gh publish path bypasses the check (**F10**) |
| 5–7 | T5 `compose.publish_refused` → T7 `compose.push_denied` wake; `runs.py` | Emitter not named: **F29** |
| 5–8 | `kind.py`, `compose/questions.py`, attention, render | OK |
| 5–9 | `kind.py` `finish`/`recover` | OK |
| 5–10 | T5 `keep_plan_bytes` (`plan-<stamp>.md`) → T10 `task_notes` lists it; `publish_check` → probe | Must match `plan_keep.SAVED_NAME`. OK |
| 5–11 | `publish_gate`, `record_tx`, `ci_gate` mutations → invariants | OK |
| 5–12 | the publish path → eval capture | B bypasses `EvalCapture`: **F21** |
| 5–13 | `compose.finish` → T13 write-back "from compose.finish" | `compose/finish.py` is not in T13's files: **F25** |
| 5–14 | `push_branch` manual path kept | OK |
| 6–7 | `runs.py`; T6 `ComposeAgentHandler.on_idle` → T7 `waker.agent_state_changed` | PairHandler hooks have no call sites on main: **F15** |
| 6–8 | children → T8 budget roll-up test | Roll-up missing, and it lives in `core/usage.py`: **F12** |
| 6–9 | `compose_agents.state` → T9 reconcile | OK, given F8 |
| 6–10 | `ceiling_for`, `COMPOSE_RESEARCH_TOOLS` → rule_of_two roles, doctor | OK |
| 6–11 | captured specs → `every_agent_within_ceiling` | OK |
| 7–8 | `agent.py` (fresh turns ↔ turn count), `waker.arm_tx(task, "all_idle", WAIT_DEFAULT_SECONDS, by="core")` | Signatures agree. OK |
| 7–9 | `app.py`, `agent.py`; `control.hold_on_restart` | Holds Deliver runs only: **F16** |
| 7–10 | wake prompt layout ↔ system prompt; progress "waiting" | OK |
| 7–11 | waker → `restart_resumes_once`, `every_open_task_moving` | OK |
| 7–13 | `waker.wake((id,), "compose.resume", line)` → intake | Kind is in `WAKE_KINDS`. Plumbing into intake needs `app.py` (**F25**) |
| 7–14 | `control.py` composed branch kept; Deliver steer removed | OK |
| 8–9 | caps after restart | OK |
| 8–11 | `turns_le_cap_or_one_cap_interrupt` | OK |
| 8–12 | `compose.cap` answer (extend once, then stop) | OK |
| 9–11 | `restart_resumes_once` | OK |
| 10–14 | `progress` composed section kept | OK |
| 11–12 | W5 order (11 before 12) | OK |
| 12–14 | the gate's PASS gates T14 | OK |
| 13–14 | `compose.intake` default flip | OK |
| 23 aggregated pairs | 2–12, 2–13, 2–14, 3–10, 3–13, 4–12, 6–12, 6–13, 6–14, 7–12, 8–10, 8–13, 8–14, 9–10, 9–12, 9–13, 9–14, 10–11, 10–12, 10–13, 11–13, 11–14, 12–13 | They share only the fenced docs and harness sections. No interface. OK |

## 2. Each task against itself

| Task | Agrees with itself? |
|---|---|
| 1 | **No.** Its test uses `config_proposals.DENIED`, `is_flagged` and `tests/e2e/test_config_proposals.py`, which do not exist after #84's rework (**F19**). Step 2 expects schema 24, true only after #84 merges (**F26**). The `agent_id` schema conflicts with queued agents (**F8**). |
| 2 | Yes. The tests match the interface: fence text `<<<DATA agent_summary`, the "Earlier: " history paragraph, notes refused over 300 characters. |
| 3 | **No.** Its tests need T6 agents and T5's plan resolver (**F14**, **F30**). The `compose.*` attention kinds need `attention_store._question_kind`, which is not in its files. Answers fail `engine.answer` (`action`) and `_check_answerable` (**F13**). |
| 4 | **No.** Pinning the full `TASK_WAKE_TOOLS` breaks its own partition test and TOOL_SPECS before T5–T7 exist (**F14**). `test_orchestrator_initiated_connector_write_still_asks` cannot pass (**F7**). The `propose_grant` schema has no `choice` (**F27**). |
| 5 | **No.** The race test's expected statuses are impossible (**F17**). The order of the CI-gate and plan checks is unspecified, and the sha2 leg needs it (**F18**). The `push_task_branch` signature is wrong (**F1**). It needs `runtimes/policy.py`, which is not in its files (**F10**). It needs T6 agents (**F14**). |
| 6 | **No.** `pair_role="author"` serves `done` and `linear_comment`, against B-R8. Read and research agents get no `send_to_peer` (**F9**). `test_agents_never_publish` needs T5 (**F14**). Non-pair agents can ask the operator (**F11**). |
| 7 | Partly. A fresh user session loses `message_id` and connectors (**F6**). The second-failure route lives in `runs.py`, not `run_recovery.py` (**F15**). `control.resume` needs a path to the waker (plumbing, in its files). |
| 8 | Partly. `raise_cap_tx` hits Conflict when an ask is open (**F13c**). The roll-up claim is wrong: it lives in `core/usage.py` and is missing for composed children (**F12**). Otherwise its tests match `AT_TURN_CAP` and `TURN_RENEW`. |
| 9 | Partly. It relies on `hold_on_restart`, which is Deliver-only (**F16**). Otherwise consistent ("Resume task", deadline kept). |
| 10 | **No.** Its test bans the substring "deliver" before "example", while the prompt must name `pause_delivery` and `resume_delivery` (**F22**). The gate_paths file is absent (**F24**). |
| 11 | Yes. Harness only. Mutation checks name real seams (`publish_gate`, `record_tx`, `ci_gate`). |
| 12 | **No.** It assumes B's publish is captured and `pr.merged` fires in the eval instance (orchestrator off, PR watcher off, `EvalCapture` on Deliver's runner only), so `interrupts == 3` is unsupported (**F21**). |
| 13 | Partly. It writes back from `compose.finish` and wakes the waker without `compose/finish.py` or `app.py` in its files (**F25**). |
| 14 | **No.** It removes `workflow/prompting.py`, which 25 modules import (`fence`, among others) (**F23**). Otherwise gated as the spec says. |

## 3. Interfaces consumed: checked against real code

Main means 671eb24a. PB means push-branch at 98737aa6. CC means config-propose at b6a96d95.

| # | Interface (plan) | Exists? Name and signature |
|---|---|---|
| I1 | `attention.decide`, INTERRUPT/UNREAD/SILENT_KINDS | Yes (main) |
| I2 | `attention_store.gate`, `record_tx`, `event_for_question(core,q,*,seeded)`, `open_interrupts`, `close_for_task_tx`; index `one_open_interrupt_per_task` | Yes. But `_question_kind` maps workflow approvals to `deliver.plan_approval`/`decision.asked` (**F13a**) |
| I3 | `test_attention_rules.py::test_every_emitted_kind_is_classified` | Yes |
| I4 | `worker_tools.PEER/VERDICT/DONE/LINEAR_READ_TOOL`, `AUTHOR_TOOLS`, `REVIEWER_TOOLS`, `REVIEWER_VERDICTS`, `PAIR_TEXT_MAX_BYTES`, `pair_tools_for`, `pair_body`, `codex_pair_tools`, `build_worker_server` | Yes. AUTHOR_TOOLS includes `done` and `linear_comment` (**F9**) |
| I5 | `RunManager.pair_tool`, `PairHandler` (handle_tool, on_idle, on_failed, on_stall), `RunManager.pair` | Yes. `pair_tool` gates on `_pair_of` (pair_state); on_idle, on_failed and on_stall are **never called** (**F9**, **F15**) |
| I6 | `RunSpec.pair_role`, `pair`, `scratch_dirs`; `PairContext(task_id, repo_slug, default_branch, pr_number, cwd, scratch)` | Yes |
| I7 | `pair_guard.check_command(cmd, ctx) -> GuardResult(verdict, reason, push)`, `check_git_push`, `check_gh` | Yes. The gh allow returns no publish marker (**F10**) |
| I8 | `RuntimeCallbacks.pair_push_scan`, `RunManager.pair_push_scan` | Yes. Claude calls it only on `PAIR_PUSH` (Bash git push) |
| I9 | `tool_profiles.PAIR_AUTHOR_TOOLS`, `READ_ONLY_TOOLS` (includes Bash), `WEB_TOOLS`, `profile_for_persona` | Yes |
| I10 | `persona_resolve.PAIR_SEED_KEYS` | Yes |
| I11 | `egress.plan_for(capability, repo, config, *, pair_role, connectors)` | Yes (`runtimes/egress.py`) |
| I12 | `pr_verify.verify_pr(reads, *, repo_slug, branch, head_sha, pr_url, draft=None) -> PrCheck` | Yes |
| I13 | `run_recovery.on_failed`, `on_stall`, `second_crash`, `recover` | Yes. crash.second and stall.second are raised in `runs.py` (`_crash_retry`, `_handle_manual_stall`) (**F15**) |
| I14 | `doctor.github_repo_checks(config, runner, alias, *, daemon_user)` | Yes |
| I15 | `rule_of_two.ROLES`, `ROLE_INPUTS` (pair_author/pair_reviewer dormant) | Yes. "web" is a known input; "orchestrator_note" is new and its label must be pinned |
| I16 | `Settings.yolo`, `config.repo_yolo`, `RunSpec.yolo` (forced False for pair), `codex.approval_for` | Yes |
| I17 | `RunManager.send(run_id, text, mode, *, source)`, `interrupt(run_id)`, `stop` | Yes |
| I18 | `web/cards.py` `CardOut.children`, `TaskDetail.tsx` | Yes |
| I19 | `kinds.KINDS`, `KIND_STEPS`, `FAILURE_ACTIONS`, `KindNotBuilt`, `kind_for`; `models.WORKFLOW_KINDS`, `DORMANT_WORKFLOW_KINDS` | Yes. There is no CHECK constraint on workflow kinds, so adding "composed" is additive |
| I20 | `questions.raise_tx(core,*,wf_id,step_id,kind,body,question_id)` | Yes. Needs the workflow `active`; Conflict on a pending question (**F13c**) |
| I21 | `engine.answer`, `apply_plan_tx` | Yes. `answer` needs `action`; `_check_answerable` needs `body.plan[action]` (**F13b**) |
| I22 | `RunSpec.connectors`, `connector_read_tools`; `__post_init__` clears them for pair or helper runs | Yes |
| I23 | `ConnectorApprovals.request(tool, tool_input, connector) -> bool`; `ClaudeBrain._can_use_tool` | Yes. Connectors load only when `session_kind is None`; the brain has no WakeContext (**F7**) |
| I24 | `grants.propose(...)`, `answer_proposal(core, id, choice, *, by)` | Yes. `by="orchestrator"` is refused, so "operator_ask" is fine. The tool schema has no `choice` (**F27**) |
| I25 | `mockups.take(worktree, kind, body, store)` ("plan" accepted), `for_question`, `Core._insert_mockups_tx`, `mockups_for`, `Settings.mockups_dir` | Yes. `owner_kind` CHECK allows 'question' |
| I26 | The PR #83 dashboard spec and the `--measure` token | Spec file present |
| I27 | PB `push_task_branch(core, config, task, target_arg, *, runner)` | **Signature differs:** `(…, *, operator: bool, runner, allow_ci_message=None)`. `operator` is the floor; the CI gate is a notice plus `allow_ci` (**F1**) |
| I28 | PB `task_problem`, `check_target`, `measure(remote, repo, task, target)`, `check_range(repo, m) -> Checked(agent, ci, findings)`, `protection_problem`, `open_pr(auth, repo, target, runner)`, `operator_started` | Yes. task_problem and measure are keyed on the task's own `sb/<task>` and on manual tasks (**F2**) |
| I29 | PB `PREFIX`, `NEVER`, `MAX_COMMITS`, events `task.push_branch_op`, `task.branch_pushed`, Unread `branch.pushed` | Yes. Also `CI_HELD_EVENT`, `ci_allowed`, `blocking` (= NEVER_CAPPED) |
| I30 | PB per-target lock (B-R35 "add if missing") | Already present: `_LOCKS[(alias, target)]`. The built code already pushes the measured SHA (**F28**) |
| I31 | PB tool in UNGATED and NON_USER_SESSION_TOOLS; args `task`, `target_branch` (+`allow_ci`) | Yes. The tool's `operator_started` pre-check refuses composed tasks (**F3**) |
| I32 | CC `core/config_proposals.py` `DENIED` and the flagged set | **Renamed:** `core/config_changes.py`, `DENIED` (dict), `SENSITIVE` (prefix tuple), `sensitive_keys()` (**F19**) |
| I33 | CC migration 24 | Yes: table `config_changes` |
| I34 | CC tool `change_config`, user-wake, applies directly | Yes (`USER_WAKE_TOOLS`; `message_id=self._user_wake()`) |
| I35 | t_82 ask 1: `send_to_run`/`interrupt_run`, `control.steer_interrupt`, `deliver_steer`, `STEERABLE_KINDS` | Yes (main) |
| I36 | t_82 ask 2: `pause(engine, task_id, *, by, via, message_id, reason)`, `resume(…)`, `is_paused`, `paused`, `wait_reason`, `PAUSE_KV`, `RESUME_TEXT`, `ControlRefused`, `hold_on_restart`, `recover` | Yes. `_workflow` is Deliver-only, as the plan says. `hold_on_restart` is Deliver-only (**F16**) |
| I37 | t_82 ask 3: `record_dismissed_tx(core, qid, *, by, via, message_id)`, `question.dismissed`; `close_task`/`stop_run` `dismiss_question` | Yes |
| I38 | t_82 ask 4: `targets.parse(raw, config, alias)`, `async resolve(engine, alias, target) -> Target(branch, base_ref, head_sha, start_sha, pr_number)`, `target_pr` | Yes |
| I39 | t_82 ask 5: `read_task_notes`; `task_notes.list_docs(core, state_dir, task_id)`, `read_doc`, `LABEL`; `plan_keep.keep_notes(state_dir, task_id, worktree, now)`, `keep_plan_for_task`, `task_plans_dir`, `list_plans`, `read_saved` | Yes |
| I40 | t_82 ask 6: `progress(core, task_id, now)`, `typical_seconds`, `_run_facts`; tool ungated | Yes |
| I41 | t_82 ask 7: `amend_delivery`, `control.amend`, `MAX_REPLANS`, `MAX_AMENDMENTS` | Yes |
| I42 | `github_pr.create_pr(auth, *, slug, base, head, title, body_file, draft, runner)` | Yes |
| I43 | `prwatch.store.start_watch_tx(conn, *, slug, number, url, task_id, origin, now, settings)` | Yes |
| I44 | `exfil_scan.NEVER_CAPPED` (= SECRET_KINDS ∪ {unscanned}), `gitops.config_paths_by_kind` | Yes |
| I45 | `capacity.has_global_slot(core, max)`, `select_account`, `next_queued_task(core)`; `RunManager.start_task(task_id, *, runtime, role, prompt, account) -> Run \| None` | Yes. Returns None when queued, so there is no run id (**F8**) |
| I46 | Child roll-up "the way P2c helper children's does" (`core/caps.py`) | **Missing for non-helper children.** It lives in `core/usage.py` (helper_requests only) (**F12**) |
| I47 | `Orchestrator.submit`, `_ephemeral`, `WakeEvent`, `WakeContext(kind, message_id, question_ids, about_question)`, `INFO_KINDS` | Yes. `_attempt_fresh` sets `message_id=None` (**F6**) |
| I48 | `policy.USER_WAKE_TOOLS`/`UNGATED_TOOLS`/`NON_USER_SESSION_TOOLS`/`session_tools`; `tests/test_m4s_wake.py::test_every_orchestrator_tool_is_classified` | Yes |
| I49 | `docs_pr.docs_dir(repo, base_sha)`; `workflow/pair/linear_tools` read path (`handle(core, config, run, "linear_read", body)`, `LABEL`) | Yes (`_read` is private; go through `handle`) |
| I50 | evals: `EvalRun._deliver`, `Session`, `RunOptions`, `metrics(core, wf_id, budget)`, `compare.load_run`, `_task_results`, `noise_floor`, `AnswerPolicy`, `EvalOperator.tend(wf_id)` | Yes. The instance runs with the orchestrator off and the PR watch off, and captures publishes only on Deliver's runner (**F21**) |
| I51 | Harness bases: `M4RWorld`, `M4RAgents`, `ScriptedBrain` (m4_harness), `P3World`, `tests/fakes/fake_gh.py` | Yes |
| I52 | Test files the plan runs | Missing on main: `tests/e2e/test_orch_push_branch.py` (on PB) and `tests/e2e/test_config_proposals.py` (on CC it is `test_config_changes.py`) (**F19**) |
| I53 | `switchboard/evals/set.yaml` `gate_paths` (AGENTS.md, plan) | **Not in the repo** (**F24**) |

## 4. Findings and rulings

Severity: H is high, M medium, L low. The spec wins conflicts.

- **F1 (H)**: `push_task_branch` on PB already takes `operator: bool` (the thin floor) and `allow_ci_message`. Its CI gate is a notice plus a re-call with `allow_ci`, not a question. The plan's `floor_only` duplicates `operator`.
  - Ruling: Task 5 reuses `operator` (drops `floor_only`) and adds only `source`, `ci_gate`, `push_sha`, `allowed_target` and `before_push` (fenced). A given `ci_gate` replaces `_gate_notice` and `allow_ci`, and `allow_ci` is refused on composed tasks.
  - Why: spec §4 names one Allow/Deny ask for "that exact commit". The manual path stays byte-identical.
  - Cost if wrong: the manual and composed CI-gate experiences differ (a notice versus a question).
- **F2 (H)**: `push_task_branch` on the composed parent refuses in three places:
  - `task_problem` refuses any task with a workflows row;
  - `own = sb/<task.id>` drives the worker-wake target rule and `measure`'s head check;
  - `open_delivery_of(target)` returns the composed task's own workflow row (`workflows.branch` NOT NULL = `sb/<task>`).
  - Ruling: when `source` is given, the task and worktree checks and `measure` run on `source`. The worker-wake target rule compares against `composed_tasks.branch` or `sb/<task>-<name>`. `open_delivery_of` skips `task`'s own workflow. All fenced `# B Task 5`.
  - Why: without this, every composed push refuses.
  - Cost if wrong: three fenced branches inside a consumed module.
- **F3 (H)**: the PB `push_branch` tool runs `push.operator_started` (manual tasks only) before any dispatch, so a worker wake refuses every composed task.
  - Ruling: Task 5's composed dispatch goes before that check; composed tasks use `_task_scope_refusal` and `started_by`.
  - Why: Review Focus 1's happy path pushes from a worker wake.
  - Cost if wrong: none.
- **F4 (H)**: Task 4's `session_tools(TASK_WAKE)` omits `push_branch` and `progress`. ClaudeBrain hides any tool outside that list (`disallowed_tools`, then `_can_use_tool`), so the real orchestrator cannot push from a task wake, while ScriptedBrain tests pass anyway.
  - Ruling: add both to the TASK_WAKE session list, and pin it with a test on `ClaudeBrain._visible()`.
  - Why: spec §3 allows publishing on operator-started worker wakes.
  - Cost if wrong: none.
- **F5 (H)**: `notebook_read` is ungated and shown in task-wake sessions, so a worker wake about task A can read task B's fenced agent summaries.
  - Ruling: on a non-user wake, `notebook_read` is limited to `wake.task_ids` (NOT_YOUR_TASK otherwise). It stays free on the operator's wake.
  - Why: spec B5, "one task's worker text never sits next to another's" (Review Focus 4).
  - Cost if wrong: from a worker wake the orchestrator cannot look at a sibling task.
- **F6 (H)**: if Task 7 reuses the `_ephemeral` path for user wakes (B-R12):
  - `_attempt_fresh` sets `wake.message_id = None`, so `operator_ask.asked()` is never true. Operator-asked publishes then refuse NO_PLAN, and no audit row is written.
  - `ephemeral()` turns connectors off and uses read-only egress.
  - Ruling: Task 7 adds a fresh *user* session mode: a new client, `session_kind=None`, no resume, `message_id` kept, `SESSION_KEY` untouched.
  - Why: B4, B7 and B-R25 all depend on the stored message id.
  - Cost if wrong: one more session mode in `agent.py`.
- **F7 (H, operator)**: connectors exist only in the user's own session (`connectors_on` requires `session_kind is None`). Under B-R33 every connector write there is untapped, and the other sessions have no connectors. So spec B7's "a connector write the orchestrator wants on its own still gets the Allow tap" holds only vacuously. Two consequences:
  - Task 4's `test_orchestrator_initiated_connector_write_still_asks` cannot pass: the tool is not loaded, so it is denied, not pending.
  - ClaudeBrain has no WakeContext to call `asked(wake)`.
  - Ruling: keep connectors in the user session only. Rewrite the test to "task-wake write denied, nothing pending". The Orchestrator hands its WakeContext to the brain (`brain.wake = self.wake`).
  - Why: this widens no untrusted surface, and B-R25 rev. 2 forbids a Core keyword check, which is the only way to tap "unasked" writes inside an operator wake.
  - Cost if wrong: the operator never sees a connector tap again.
- **F8 (H)**: `compose_agents.agent_id` is "the child's run id" (B-R2 and the type-consistency line), but B-R24 queues agents, and `start_task` returns None with no run.
  - Ruling: `agent_id` is the child task id. Add a `run_id` column, NULL until the run starts; `message`, `stop` and the waits resolve the current run.
  - Why: a queued agent must be addressable (stop, wait `agent:<id>`).
  - Cost if wrong: migration 25 changes, which is cheap before Task 1 and costly after.
- **F9 (H)**: agent tools reach only `pair_role` runs (`_pair_of` reads `pair_state`; `pair_tool` returns NOT_A_PAIR_RUN otherwise). With author tools, a build agent gets `done`, `linear_comment` (an agent-made Linear write) and the author verdicts. Read, research and Codex build agents get no `send_to_peer`.
  - Ruling: Task 6 adds `compose_tools_for(capability)` per B-R8, served by `build_worker_server` and the Codex dynamic tools when `spec.compose` is set. `RunManager.pair_tool` dispatches composed children by `compose_agents`. Add `runtimes/worker_tools.py`, `runtimes/codex.py` and `_pair_of` to Task 6's files.
  - Why: B-R8, and B-R33 ("no composed agent gets connectors" in spirit: no agent writes to Linear).
  - Cost if wrong: two more fenced files.
- **F10 (H)**: on Claude, the publish check fires only for `decision.reason == PAIR_PUSH` (Bash `git push`). `pair_guard` plainly allows `gh pr create` and `gh pr ready` on the author's own head, so `publish_check` never runs and a composed build agent can open a PR.
  - Ruling: deny synchronously in `runtimes/policy._pair_outcome` when the run is a composed child (`RunSpec.compose` or a `PairContext.compose` flag) and the guard result `publishes`. Use AGENTS_NEVER_PUBLISH and record `compose.publish_refused`. Drop the async `RuntimeCallbacks.publish_check`, and add `runtimes/policy.py` to Task 5.
  - Why: spec §3, "agents never publish".
  - Cost if wrong: none; this is simpler.
- **F11 (H)**: composed agents without a `PairContext` (Claude read, research and review; Codex agents through `approval_for`) can raise operator permission questions on their child tasks. Child tasks also own their budget/cap and failure questions, and `one_open_interrupt_per_task` is keyed per child, so one composed task can raise many interrupts.
  - Ruling: every composed agent runs never-ask (the pair-style outcome on Claude, approval "never" on Codex). A child's cap question routes to the parent's; failures go to the orchestrator (B-R11). A Task 6 test asserts that no `permission.asked` item is raised under a composed child.
  - Why: spec §6, "a runaway task always ends as one interrupt"; budgets are asked once.
  - Cost if wrong: an agent cannot get an ad-hoc approval; the orchestrator re-briefs or re-spawns it.
- **F12 (M)**: the children's spend roll-up is missing for composed children. `core/usage.py` adds only helper_requests children (review, research, test). Task 8 names `core/caps.py`.
  - Ruling: Task 8 adds composed children to `usage.py`'s parent roll-up (fenced; add the file).
  - Why: spec §4, budgets.
  - Cost if wrong: none.
- **F13 (M)**: question plumbing has three gaps:
  - (a) `attention_store._question_kind` maps workflow approvals to `deliver.plan_approval`/`decision.asked`, never `compose.*`;
  - (b) `engine.answer` needs `normalised["action"]`, and `_check_answerable` needs a `body.plan[action]` entry for every non-plan-gate question;
  - (c) `raise_tx` raises Conflict while a question is pending, so `raise_cap_tx` and `raise_ci_tx` fail during an open ask.
  - Ruling:
    - Task 3 adds a fenced branch in `attention_store._question_kind` (body.compose → `compose.plan_ready|ask|ci_gate|cap|idle`) and in `engine._check_answerable`.
    - Every compose answer carries an `action` (ask: `{"action": "answer", "choice"|"text"}`).
    - Cap and idle questions are skipped while a question is open (that question is already the one interrupt). A CI-gated push with an open question refuses, saying "answer the open question first".
  - Why: otherwise no compose answer can be applied.
  - Cost if wrong: small.
- **F14 (M)**: wave-order conflicts.
  - W2 Tasks 3 and 4 and W3 Task 5 test through `composed_with_build_agent`, `a.commit` and `$other_agent`, which need Task 6's spawn.
  - Task 6's `test_agents_never_publish` needs Task 5's denial.
  - Task 4 pins the full `TASK_WAKE_TOOLS` before those tools exist, which breaks the partition test and `TOOL_SPECS == TOOL_NAMES`.
  - Ruling:
    - Task 1's harness gets `seed_agent(task, capability)`, which inserts the child task, the `compose_agents` row and a real worktree directly.
    - Task 4 pins only the tools built by then (`note`, `request_plan_approval`, `ask_operator`, `open_task`). Tasks 5–7 each add their name and their Review Focus 2 row (fenced).
    - The never-publish test moves to Task 5.
  - Why: every task's tests must run in its wave.
  - Cost if wrong: one more harness helper.
- **F15 (M)**: `PairHandler.on_idle`, `on_failed` and `on_stall` have no call sites, and the second crash and stall are raised in `core/runs.py` (`_crash_retry`, `_handle_manual_stall`), not in `run_recovery.py`.
  - Ruling: Tasks 6 and 7 wire the handler calls into `runs.py` (turn finished, `_crash_retry`, `_handle_manual_stall`), fenced. `run_recovery.py` stays unchanged.
  - Why: that is where the branches live.
  - Cost if wrong: none.
- **F16 (M)**: `control.hold_on_restart` holds only `deliver` step runs, so after a restart a paused composed task's interrupted agents resume.
  - Ruling: Task 9 adds the composed branch, which holds every live agent run of a paused composed task (fenced in `control.py`; add the file to Task 9).
  - Why: B-R29.
  - Cost if wrong: none.
- **F17 (M)**: in Task 5's `test_push_branch_pushes_only_the_scanned_sha`, after the race the agent's HEAD holds the secret, so both concurrent calls refuse "secret". The expected `["nothing to push", "refused: secret"]` cannot occur.
  - Ruling: assert both refused and remote == `first`. Test serialization separately with a clean commit (the second call gets "nothing to push").
  - Why: the test must be satisfiable.
  - Cost if wrong: none.
- **F18 (M)**: the order of the CI question and `publish_gate` is unspecified. Task 5's sha2 leg is a worker wake on an unapproved task and expects a CI question.
  - Ruling: on non-operator wakes, `publish_gate` (the plan) runs before the CI question. The sha2 leg uses an approved task.
  - Why: no tap for a push Core will refuse anyway.
  - Cost if wrong: none.
- **F19 (M)**: PR #84's rework renamed things: `core/config_changes.py` (`DENIED`, `SENSITIVE`, `sensitive_keys`) and `tests/e2e/test_config_changes.py`. There is no `config_proposals` or `is_flagged`.
  - Ruling: Task 1 adds `"compose"` to `config_changes.SENSITIVE` (fenced) and tests `"compose" not in DENIED` and `sensitive_keys(["compose.intake"])`. Step 4 runs `test_config_changes.py`. Re-read after #84 merges.
  - Why: the spec says B uses #84 "unchanged" except for the flag.
  - Cost if wrong: none.
- **F20 (M)**: B-R3 defines `started_by` for dashboard, CLI, Telegram, intake and Improve starts, but no task edits those writers.
  - Ruling: write `started_by` only for composed tasks (`admit_composed`, its callers and the children). Every other task stays NULL.
  - Why: only composed tasks read it; `push_branch` keeps `origin`.
  - Cost if wrong: none.
- **F21 (M)**: the eval instance runs with the orchestrator off and the PR watcher off. Publishes are captured only through `engine.runners["publish"]`, and gh refuses. B publishes through `gitops.push_sha` and `create_pr` directly, so eval runs would push to real GitHub or fail, and `pr.merged` never fires.
  - Ruling: Task 12 adds a fenced capture seam in `compose/publish.py` (the instance captures push and PR as for Deliver; add the file) and counts the same interrupt kinds for both workflows.
  - Why: the gate must compare like with like.
  - Cost if wrong: an invalid gate.
- **F22 (L)**: Task 10's test bans the substring "deliver", which the prompt must contain (`pause_delivery`, `resume_delivery`).
  - Ruling: ban `create_delivery` and recipe words only.
  - Cost if wrong: none.
- **F23 (L)**: Task 14 removes `workflow/prompting.py`, which 25 modules import (`fence` among them).
  - Ruling: keep the module and its `fence` and generic helpers; move only Deliver's prompt texts.
  - Cost if wrong: none (Step 1's inventory would catch it).
- **F24 (L, operator)**: `switchboard/evals/set.yaml` is not in the repo, so `gate_paths` cannot be read.
  - Ruling: treat `orchestrator/prompt.py` and `compose/prompt.py` as gated, so Tasks 10 and 12 carry the Eval delta block.
  - Cost if wrong: one extra `eval cite`.
- **F25 (L)**: Task 13 writes back from `compose.finish` and reaches the waker from intake, but `compose/finish.py` and `app.py` are not in its files.
  - Ruling: add both, fenced `# B Task 13`.
  - Cost if wrong: none.
- **F26 (L)**: the plan says it checked interfaces at 38f65847. Main is now 671eb24a, and PB and CC lack #86 and #89. Task 1's Step 2 expects schema 24.
  - Ruling: W0 holds. Dispatch nothing until PB and CC merge, then re-check rows I27–I34 against the merged names.
  - Cost if wrong: none.
- **F27 (L)**: `propose_grant` has no `choice` argument; B-R33 wants a default of "hour".
  - Ruling: Task 4 adds an optional `choice` (grant | hour, default hour; "no" refused).
  - Cost if wrong: none.
- **F28 (L)**: B-R35's lock and the measured-SHA push already exist on PB.
  - Ruling: Task 5 adds only `before_push` between the scan and the push.
  - Cost if wrong: none.
- **F29 (L)**: the emitter of `compose.publish_refused` is unnamed.
  - Ruling: F10's denial records it on the parent task with the `agent_id`. Task 7 maps it to `compose.push_denied`.
  - Cost if wrong: none.
- **F30 (L)**: Task 3's `request_plan_approval` needs `resolve_plan_ref` and `record_plan_tx` (Task 5) to fill `raise_plan_tx`.
  - Ruling: create `compose/approval.py` in Task 3 with `resolve_plan_ref` and `record_plan_tx`. Task 5 adds `publish_refusal` and `publish_gate`.
  - Why: dependency order.
  - Cost if wrong: none.

## 5. Only the operator can decide

1. **F7, connector taps.** Accept that the Allow tap for connector writes is dormant: connectors load only in the operator's own session, where B-R33 skips the tap. The alternative is to load connectors into task-wake sessions, which brings the tap back but puts connector tools in sessions that read worker text.
2. **B-R12's scope.** Should every chat message open a fresh session while any composed task is open (the operator loses chat continuity for all chat)? Or only messages that name a composed task?
3. **F11, never-ask agents.** Composed agents never ask the operator for a permission. A read or research agent then cannot get an ad-hoc approval; the orchestrator re-briefs it instead.
4. **F24, the eval set.** Where is `set.yaml` (and its `gate_paths`)? Does the held-out split have at least 10 tasks for `gate_b`'s pairing rule?
5. **F1, two CI-gate experiences.** Keep them (manual tasks: a notice and "push it including the CI files"; composed tasks: an Allow/Deny question), or have push_branch's manual path adopt the question too (outside B's scope).
6. **W0 merge order.** PB and CC both edit `policy.TOOL_NAMES` and `tools.TOOL_SPECS` at different positions, and both regenerate the pinned `m4s_tools.e2e.json` and `m4r_hook_guard.e2e.json`. The operator merges them, and #84's migration 24 must land before B's 25.

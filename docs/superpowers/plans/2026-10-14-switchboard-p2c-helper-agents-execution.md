# Switchboard Phase 2c (helper agents): execution record

This record accompanies the [Phase 2c plan](2026-10-14-switchboard-p2c-helper-agents.md) and the [roadmap](../followups/README.md).
- The plan says what was intended.
- This record says what was built, how the build ran, what the reviews and gates found, and what is still open.

Where the plan and the code differ, this record describes the code.

Phase 2c lets a worker ask for a helper agent through the `request_agent` tool. Core decides whether to grant it. Review, research and test helpers are strictly read-only. An `implement` request becomes a proposal that only the operator can start.

The branch is `switchboard-p2c`. It merged `switchboard-p2e` (ruling X5) for the UI components, and it lands after the 2e and 2b PRs.

## What was built

| Task | What | Size | Notes |
| --- | --- | --- | --- |
| 1 | Migration 18 (`helper_requests`), `HelperSettings`, the store, `HelperWorld` | M | An explicit transition map (`ALLOWED`); running→running is refused |
| 2 | The `request_agent` worker tool: gating, blocking the parent run, restating the answer once after a restart | L | Reviewers never get the tool (R3). A request still open at a restart is refused as "interrupted" (R4). The brief is capped |
| 3 | `decide`, `start_helper`, results returned fenced and capped | L | The child is read-only: no Edit or Write, and any command that isn't read-only is denied (R5, R6). Timeouts run from `created_at`. A parent that stops or fails ends its helpers |
| 4 | The `test` helper: runs the repo's checks with no model | M | It runs in the offline validation sandbox on a detached checkout. A failure is answered as `start_failed`. A restart in the middle of a check ends it as `interrupted` |
| 5 | `implement` proposals | L | Starting one takes a tap on Telegram or on the dashboard (with a confirm). The orchestrator's `start_run` refuses (R9). The brief is fenced as `brief_helper_untrusted` |
| 6 | Helper spend rolls up into the parent's budget | M | Only review, research and test children count (R8). A parent at its cap is refused when Core decides (R7). A helper never raises a cap question of its own |
| 7 | Surfaces: the task page, the API, the CLI, the snapshot, the Home proposal card | M | The brief and result are shown only on request and are capped. Helper children are left off the top level of Home and nested under their parent in Tasks (R11) |
| 8 | Docs: the HOW-IT-WORKS "Helpers" section, the roadmap, L-P2c, follow-up 027 | S | |

## Method

- **Subagents.**
  - Implementers ran on Sonnet, with Opus for Tasks 2, 3 and 5.
  - Each task had its own review: Opus for Tasks 2, 3 and 5, Sonnet for the rest, and Haiku or Sonnet for scoped re-reviews.
  - One final whole-branch review ran on Opus.
- **Parallel work.**
  - Phase 2c ran alongside 2b, 2e, 3 and 5a, under the cross-phase rulings X1–X5.
  - Tasks 4, 5 and 6 ran in parallel.
- **Gate.** The controller ran the full suite, the p2c E2E five times, ruff, tsc, vitest, every `e2e:*` and m2b.

## Gates

| Gate | Result |
| --- | --- |
| All code (Tasks 1–8) | 7,079 passed, 1 failed: `test_app`'s seeded persona list did not include the helper personas. That was a stale expectation, fixed by the controller. p2c E2E passed 5 of 5; ruff, tsc, vitest (971), every `e2e:*` and m2b were green |
| After the final fix | the p2c, m4s, m3b and m4l E2E suites, `test_rule_of_two`, the pins, the policy tests and the Home tests were all green |
| After merging 2b (#63, with the newer 2e and Phase 3) | migrations 17 then 18; ruff, the import check, tsc, and the quick set (openapi, rule of two, app, persona seed, and the p2c, m4s, m3b, m4l, p3_eval_instance, p2e_home and migration E2E) green. The full suite runs once at the end of the stack, on 5a (operator's choice) |

## What the reviews found

The task reviews caught a real bug in every code task:

- **Task 1:** lateral moves were allowed, so a write-kind request could run without the operator's tap.
- **Task 2:**
  - Manual reviewers got the tool.
  - A request still open at a restart left its parent waiting forever.
- **Task 3:**
  - Helpers could still ask to `git push`, and still had Edit and Write.
  - An exception in dispatch left the parent waiting.
- **Task 4:** a failure in the infrastructure after the move to `running` tried an illegal transition, so the parent was stuck until the timeout.
- **Task 5:**
  - A started implement delivery's spend counted against the parent.
  - The orchestrator could start a proposal without the tap.
- **Task 6:**
  - An over-cap parent could still start helpers.
  - A helper could raise a cap question that nobody saw.
- **Task 7:**
  - The brief was uncapped.
  - Start was the focused default, so a stray Enter started work.
  - Helper children flooded Home.

**The final review** found no Critical issues and three Important ones:
- On a single account, review and research helpers never started. This is fixed by R13.
- Migration order: this PR must land after 2b. That is a merge condition.
- At the 5a merge, Scout must be excluded from `request_agent`. That is a merge note.

The minor findings were fixed in the same round. They include:
- helpers deny every tool by default;
- the 2a rule-of-two inventory gap is closed, with a guard test (R14).

## Rulings

The PR description lists every ruling with its cost if wrong. These are the ones that change behaviour:

- **R3:** reviewers never get helpers.
- **R4:** a request interrupted by a restart is refused.
- **R5 and R6:** helpers are strictly read-only.
- **R7:** a parent at its cap is refused.
- **R8:** an approved implement delivery has its own budget.
- **R9 and R10:** a proposal starts only on the operator's tap or click, with a confirm on the dashboard.
- **R11:** helper children are tucked under their parent.
- **R13:** a waiting parent lends its account to its own helper.
- **R14:** every untrusted label is a rule-of-two input.

## Still open

- **Live checks (Phase 0, L-P2c):**
  - a real builder asks for a review helper and gets the result;
  - an `implement` proposal is tapped from Telegram.
- **Deferred minors:** collected as roadmap item 027.
- **Merge notes:**
  - **5a:** exclude Scout in `_helper_allowed`, and order the presets Planner, Builder, Reviewer, Stack Reviewer, Helper Reviewer, Helper Researcher, Scout.
  - **Phase 3:** done at the 2b merge: `eval_config` turns `helpers.enabled` off (`# P2c x P3`), pinned in `p3_eval_instance`.
  - **2b:** done at the 2b merge: `brief_github_issue_untrusted` added to the planner, builder and reviewer `ROLE_INPUTS` (the R14 guard needed it); `m4s_rule_of_two` regenerated.

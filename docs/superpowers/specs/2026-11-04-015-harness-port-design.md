# 015 Port the useful Harness prompts and agent roles: design

**Date:** 2026-11-04. **Roadmap:** [015](../followups/README.md#015--port-the-useful-harness-prompts-and-agent-roles). **Source:** [`../reference/harness/`](../reference/harness/README.md). **Base:** `parallel013/s1` (#181, top of #175–#181).

## Goal

Fewer correction rounds and fewer idle or confused agent turns. The operator ranks productivity first, so each W item is judged by the rework it removes.

## What changed since the roadmap item was written

The item targets `build-v2.md`, `review-v2.md`, `plan-v2.md` and Deliver's step slots. 031 Task 14 retired Deliver: those templates are reference in `docs/reference/deliver-prompts/`, and no step loads them. Today's work runs as **composed tasks**. An agent's whole prompt is Core's role text plus `RULES` in `compose/agents.py` (`prompt_for`), then the orchestrator's brief, fenced. `_compose_spec` gives a composed agent no persona instructions and the runtime's default model. The orchestrator's rules are `COMPOSE_RULES` in `compose/prompt.py`. Each port therefore lands there and not in `-v2` templates. The persona seeds still drive manual runs, so they get the same lines.

Nothing composed reads `review.checklist` today. Only the stack review does.

## Decision per item

| # | verdict | where | why |
| --- | --- | --- | --- |
| **W1** contract + checklist to the Builder | **port** | `compose/agents.py` `BUILD_RULES`; new `compose/review_docs.py` reads `review.checklist` at the default branch tip when a build or review agent's run starts; `prompt_for` fences it as `review_checklist` | The cheapest cut in correction rounds: the builder writes to the rules it will be held to. The candidate cannot weaken the text: Core reads it at the default branch, not the agent's branch |
| **W2** starter checklist | **port** (extend) | `docs/review-checklist.md`: Harness's recurring classes and four worked defects | The file exists (receipts, code rules); the generic classes are what reviewers keep finding. `repos.yaml` example already names it |
| **W3** turn discipline | **port the rest** | `BUILD_RULES`; Builder seed | Foreground with a timeout and no command left running prevent `tool_hung` stalls and idle turns. Root cause, smallest fix, matching code, trade-offs, formatters on named files only. **Already done:** the resume note when a session stops early (030, `checkpoint.handoff_ask`) and "no shall I…? at turn end" (CC8, `core/turn_nudge.py`) |
| **W4** a sharper plan | **port the rest** | `BUILD_RULES` (a composed plan is written by a build agent); Planner seed | Root cause or requirement, exact files, proving tests (E2E first), risks, and "work only the issue in the brief". **Already done:** slices with owned files and dependencies are 013's `switchboard-tasks` block (`COMPOSE_RULES` "Plan tasks"); the plan rule names that block, not a second format |
| **W5** model tiers | **plumbing only** | `compose.model_tiers` {plan, build, fix} (null: the runtime default); `spawn_agent` `tier`; Core records it on the agent and `_compose_spec` uses it on Claude | Defaults stay null, so nothing changes until the operator sets a tier. A cheaper model can add correction rounds, which works against this item's goal. Judging a tier needs 008's eval run: **live check**. A change to the defaults in `config.example/switchboard.yaml` is already a 054 rule file judged by the `delivery` set. **Already done:** the cheapest model for helpers, judges and asks is 056's frugal mode |
| **W6** target documents + two review lines | **port** | `RepoConfig.review.target_documents` (at most 3); read with the checklist and fenced as `target_document`; `REVIEW_RULES`; Reviewer seed; a `doctor` check | False findings ("a hypothetical caller could…") cost a round each. Builders get the target documents too, so they build to them. Same trust as the checklist |
| **W7** sequencing + escalation | **port escalation; cut sequencing** | `COMPOSE_RULES` ask_operator rule | `ask_operator` already takes `why` and `recommendation` (orchestrator first). The rest of the shape (facts, a trade-off per option, what waits) saves a reply round on a phone. **Cut:** queue sequencing. Capacity starts queued agents in order, and a composed task starts on the operator's own message, so the orchestrator has no queue to order |
| **W8** pre-submit critic | **cut** (covered) | — | A composed orchestrator already spawns a read-only review agent on a build's commit before `open_pr` (the worked example). 055 adds the reviewer conversation on GitHub, 029 refuses a pass that admits a failure, and 038 covers a missing Codex. A new step kind would duplicate these |

Also kept as they are: 028's failure classes, 042's code graph line and 013's plan-tasks block (each is referenced, not restated).

## Rules every port keeps

- **Untrusted text is fenced.** The checklist and target documents are repository files, so `prompt_for` fences them (`review_checklist`, `target_document`) after Core's text, and `fence` neutralises any `<<<`/`>>>` inside them. The tests run `well_fenced` on a prompt whose checklist tries to close the fence.
- **Output is Core-validated.** No schema changes. The skipped-cases statement goes in the agent's report (`send_to_peer`), and its verdict still goes through the verdict tool.
- **Verdict binding, an independent reviewer, receipts.** Untouched.
- **No web tools, `Task` or credentials.** Ceilings are untouched. A tier changes only `RunSpec.model`.
- **The Builder never pushes.** `RULES` keeps "Never push, never open a pull request".
- **No fallback model.** A tier names a model, and a run on a model that is not available fails as any run does. Core never swaps it.

## Reading the documents (W1, W6)

`review_docs.capture(core, config, agent_id)` runs in `RunManager._agent_workspace` after `prefetch`, for build and review agents only. It resolves the tip of `repo.default_branch` (`worktrees.branch_head`) and reads each path with `gitops.show_at`, capped at 20,000 bytes per file. A missing or oversized file is left out, never an error. It records one task event, `compose.review_docs` {sha, checklist, targets}, on the agent. `prompt_for` reads the latest event, so each restatement of the first prompt is identical. A start never fails because of it.

## Protocol (054)

`docs/protocol/protocol.yaml` goes to **version 2** and lists the rule files this item changes: `compose/agents.py` (agents' role text and rules), `compose/prompt.py` (the orchestrator's composition rules) and `orchestrator/tools.py` (the tool descriptions, `spawn_agent`'s `tier`), all on the `delivery` eval set. The seeds, the checklist and the Core defaults are listed already.

## Pins

The chat prompt's hash (`tests/test_compose_prompt.py` `CHAT_PROMPT_SHA256`) covers `orchestrator/prompt.system_prompt`, which this item does not change. The tool count is unchanged (a new parameter, not a tool). Any tool schema pin that fails gets updated in this PR and named in it.

## Not live-checked

- The 008 eval run comparing model tiers (W5), and any eval on the changed rule files.
- A real composed task whose builder reads the checklist and whose reviewer finds fewer false positives.

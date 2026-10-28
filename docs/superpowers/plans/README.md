# Hermes orchestrator implementation plans

**Switchboard** (the phone-first successor, separate from Harness) — roadmap: [specs/2026-10-01-switchboard-roadmap.md](../specs/2026-10-01-switchboard-roadmap.md); [M1 plan](2026-09-30-switchboard-m1-core.md)
and its [execution record](2026-09-30-switchboard-m1-core-execution.md); [M2 plan](2026-09-30-switchboard-m2-telegram-orchestrator.md) and its [execution record](2026-09-30-switchboard-m2-telegram-orchestrator-execution.md); [M2b plan](2026-10-01-switchboard-m2b-dashboard.md) and its [execution record](2026-10-01-switchboard-m2b-dashboard-execution.md); [M3a plan](2026-10-01-switchboard-m3a-runtime-foundation.md) and its [execution record](2026-10-01-switchboard-m3a-runtime-foundation-execution.md); [M3b plan](2026-10-02-switchboard-m3b-personas.md) (personas, task modes, repo-native setup) and its [execution record](2026-10-02-switchboard-m3b-personas-execution.md); [M3c plan](2026-10-02-switchboard-m3c-accounts-repos.md) (accounts, GitHub repos, laptop read confinement) and its [execution record](2026-10-02-switchboard-m3c-accounts-repos-execution.md); [M4 delivery design](../specs/2026-10-04-switchboard-m4-delivery-design.md) (task to reviewed PR) and its [M4 plan](2026-10-04-switchboard-m4-delivery.md) (25 tasks in six parallel waves) and its [execution record](2026-10-04-switchboard-m4-delivery-execution.md); [M4L Linear intake design](../specs/2026-10-04-switchboard-m4l-linear-intake-design.md) (Linear issues as delivery briefs, journaled write-back; unattended decisions listed for review) and its [M4L plan](2026-10-04-switchboard-m4l-linear-intake.md) (16 tasks in six parallel waves, stacked on M4; its [execution record](2026-10-04-switchboard-m4l-linear-intake-execution.md)); [M4b stack review design](../specs/2026-10-04-switchboard-m4b-stack-review-design.md) (read-only review of an existing PR stack; the decisions made unattended are listed for review) and its [M4b plan](2026-10-04-switchboard-m4b-stack-review.md) (21 tasks in six waves; stacks after M4L, depends only on M4) and its [execution record](2026-10-04-switchboard-m4b-stack-review-execution.md); [M4S security design](../specs/2026-10-05-switchboard-m4s-security-design.md) (the Rule of Two: per-role network namespaces and allowlisting proxies, offline validation, CI config gated, MCP pins, tool profiles; unattended decisions listed for review) and its [M4S plan](2026-10-05-switchboard-m4s-security.md) (18 tasks in six waves, estimate 5.5–7h; after M4b, before M4R stall recovery and M5; three tasks were added during the build) and its [execution record](2026-10-05-switchboard-m4s-security-execution.md); [M4R stall recovery design](../specs/2026-10-05-switchboard-m4r-stall-recovery-design.md) (a Core-measured heartbeat, one automatic restart from a checkpoint, one question on the second stall, per-task agent-time, token and cost caps, fatal vs non-fatal operator hooks that agents cannot register; unattended decisions listed for review) and its [M4R plan](2026-10-05-switchboard-m4r-stall-recovery.md) (17 tasks in six waves, estimate 5.5–6.5h; after M4S, before M5) and its [execution record](2026-10-05-switchboard-m4r-stall-recovery-execution.md) (what was built, the production bug the E2E found, the live checklist pending the operator, open items); [M5 LangGraph design](../specs/2026-10-04-switchboard-m5-langgraph-design.md) (LangGraph as an opt-in executor inside the daemon: Core stays authoritative, the graph saves live in their own file, a workflow keeps its executor, a one-way repair back to Python, online backups; unattended decisions listed for review) and its [M5 plan](2026-10-04-switchboard-m5-langgraph.md) (22 tasks in eight waves, estimate 8-10h; after M4R) and its [execution record](2026-10-04-switchboard-m5-langgraph-execution.md) (what was built, the engine wave review, the live checklist pending the operator, open items; the final review and the ledger actuals are filled in after the reviews). [Dashboard chat UI design](../specs/2026-10-07-switchboard-dashboard-chat-ui-design.md) and its [plan](2026-10-07-switchboard-dashboard-chat-ui.md) (the friendlier chat and the soft blue/green theme: phases 1 and 2 built (#43), the message-type API of phase 3 is the next step; the agents panel shipped in #44 and the warm theme of #45 replaced the soft one). The [follow-up plans index](followups/README.md) lists the draft and delivery plans the platform wrote for the follow-ups (#37, #41). [Roadmap plan](2026-10-13-switchboard-roadmap-plan.md) (phases 0–7 of the [follow-up roadmap](../followups/README.md); Phase 1 in full: 10 tasks in three waves, migrations 13–15; its [execution record](2026-10-13-switchboard-p1-execution.md)). [Phase 2a PR watcher plan](2026-10-13-switchboard-p2-pr-watcher.md) (017 + CC1 + CC9: one Core PR watcher, per-condition notices, fix deliveries on the PR branch, a Haiku judge bound to the head SHA, delta re-review, merged docs PR drafts its plans, the watcher audit; 11 tasks in four waves, migration 16; built, Phase 2a PR; its [execution record](2026-10-13-switchboard-p2-execution.md)). [Phase 2b GitHub issues plan](2026-10-14-switchboard-p2b-github-issues.md) (010: labelled or named GitHub issues become deliveries through the same intake seam as Linear, on Phase 2a's read-only gh layer plus one comment POST; exactly-once comments; `Closes #N` on the PR; a freeze refusal for closing words in every delivery's commit messages; 12 tasks, migration 17; built, Phase 2b PR #63; its [execution record](2026-10-14-switchboard-p2b-github-issues-execution.md)). [M4G GitHub Issues intake design](../specs/2026-10-07-switchboard-m4g-github-issues-intake-design.md) and its [M4G plan](2026-10-07-switchboard-m4g-github-issues-intake.md) (an earlier design for 010 from the Planner run `r_7f189661946b`: 15 tasks, migration 11; superseded by Phase 2b, PR #63, and never built; kept for the record). [CLI-style full-width dashboard design](../specs/2026-10-20-cli-style-full-width-dashboard-design-chat-every-page.md) (Chat as a Claude-CLI transcript, every page edge to edge, ETA answers from Core data, plain-text Telegram copies) and its [five-delivery plan](2026-10-20-switchboard-cli-style-chat.md) (nine tasks, copied from the brainstorm) and the [delivery 1 plan](2026-10-20-cli-chat-delivery-1.md) (the foundation: six shared size tokens and the Chat Look test world; nothing on screen changes; PR #83), the [delivery 2 plan](2026-10-20-cli-chat-delivery-2.md) (every page full width; Chat edge to edge with one top bar, a CLI footer and a Crew drawer; PR #92) and the [delivery 3 plan](2026-10-21-cli-chat-delivery-3.md) (look-B message rows, dim status lines, borderless decision rows and the `❯` prompt). Migrations: M4b took 7, M4S 8, M4R 9, M5 10, yolo mode 11 (permission grants, #35), the repolish 12 (#49), Phase 1 13 to 15, the PR watcher 16 (#54), GitHub issues 17, helper agents 18, the learning loop 19 (#61), pair mode 20, chat attachments 21, connectors 22, design mockups 23, settings changes from chat 24<!-- 031 Task 1 -->, composed tasks (design B) 25<!-- end 031 Task 1 --><!-- asks Task 1 -->, the asks check 26<!-- end asks Task 1 --><!-- 031 Task 14 -->, retiring Pair's tables 27<!-- end 031 Task 14 --><!-- workspace Task 1 --> and the run transcript 28<!-- end workspace Task 1 -->; design in
[specs](../specs/2026-09-30-phone-first-agent-workload-design.md).

Start with the [agent-centered migration plan](2026-09-12-agent-centered-harness-migration.md),
its [implementation refactoring audit](2026-09-12-harness-implementation-refactoring-audit.md),
and the [v2 contract](../specs/2026-09-12-agent-centered-harness-contract.md). They govern future
implementation. The migration plan's disposition table covers the 28 Agent Orchestration issues
that were open on 2026-09-12; as of 2026-09-22 the project has 53 open issues, of which 5
(INFRA-241, INFRA-253, INFRA-275, INFRA-281, INFRA-282) are named in that table and the other 48
postdate it. Current runtime authority and incident preservation requirements remain unchanged
until supported cutover.

The active [neutral bindings](2026-09-06-neutral-bindings.md),
[role packages](2026-09-06-role-packages.md), and
[PR2 controls/validation](2026-09-06-pr2-controls-validation.md) plans are revised subordinate
workstreams. They reuse existing code and add only the identified gaps. Record new ordinary
observations in [Task 3 evidence](2026-09-06-pr2-controls-validation-evidence.md).

## Historical foundation execution order

The following delivered plans implemented the original
system design (`docs/archive/specs/2026-08-26-hermes-orchestration-system-design.md`)
(archived, INFRA-548).
They preserve the original phase and authority history; they are not instructions to restart
the five-phase program or prerequisites to constructing another universal facade.
The archived documents named here (and the Harness code and `docs/` notes the plans in this
directory cite by path) were removed from the tree in the Switchboard cleanup; they stay in
git history (`git log --diff-filter=D --name-only -- docs/archive`).

1. Foundation and observation (`docs/archive/plans/2026-08-26-hermes-orchestrator-foundation.md`)
   - Creates the Python package, validated configuration, SQLite event journal, private queue, fake adapters, dry-run scheduler, resource observation, and restart reconciliation.
   - Performs no live provider mutations.
2. Claude leads and Linear projection (`docs/archive/plans/2026-08-26-hermes-orchestrator-claude-linear.md`)
   - Creates four isolated first-party Claude Max profiles, one persistent lead per project, resumable Claude Code turns, minimal Linear projection, and acknowledged profile rotation.
3. Codex Merger (`docs/archive/plans/2026-08-26-hermes-orchestrator-codex-merger.md`)
   - Adds read-only Codex App Server Merger threads, structured correction packets, deterministic GitHub merging, optimistic CircleCI handling, ancestry proof, and QA routing.
4. Resource governance and recovery (`docs/archive/plans/2026-08-26-hermes-orchestrator-resource-recovery.md`)
   - Adds managed process groups, calibrated admission, context rotation, learned stall playbooks, verified WIP checkpoints, immediate worktree cleanup, and crash reconciliation.
5. Restricted remote operations (`docs/archive/plans/2026-08-26-hermes-orchestrator-remote-operations.md`)
   - Adds the independently authenticated phone console, loopback launchd services, Tailscale Serve, restricted Photon commands, and Apple Watch verification.

## Authority progression

| Phase | External authority |
| --- | --- |
| Foundation | Read-only observation and local SQLite writes |
| Claude and Linear | Start profile-scoped Claude turns and project approved Linear state and assignee fields |
| Codex Merger | Review, merge through the GitHub adapter, reconcile CI at decision points, and route QA |
| Resource recovery | Checkpoint, stop leased processes, and remove remotely recoverable worktrees |
| Remote operations | Invoke the already-approved narrow operations from authenticated remote surfaces |

An exit gate grants only the authority described by the following plan. It does not waive credential, spending, destructive-exception, or public-exposure restrictions.

031 design B (the orchestrator composes workflows): [plan](2026-10-19-switchboard-031-orchestrator-composes.md), its [pre-flight](2026-10-19-switchboard-031-preflight.md) and the [runbook with estimates](2026-10-21-switchboard-031-runbook.md) for building it through Switchboard, one delivery per task.

Meeting to plan (the planning process as a skill, with templates): [spec](../specs/2026-10-28-meeting-to-plan-process.md) and the [process doc](../process/meeting-to-plan.md).

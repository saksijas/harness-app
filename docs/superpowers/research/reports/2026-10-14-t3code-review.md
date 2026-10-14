# T3 Code review

**Reviewed:** 2026-10-14. **Source:** github.com/pingdotgg/t3code (shallow clone at `scratchpad/t3code-src`; read-only review, no code run, nothing installed). **Grade: B+ as an agent control surface; for Switchboard's job (one operator, safe unattended delivery of reviewed PRs) it is a C+ fit, but a rich idea source.**

Paths below are relative to the T3 Code repo root. Statements marked "(guess)" were not verified in code.

## What it is

An "agent harness control surface" (`README.md`): a TypeScript/Effect monorepo with a Node server (`apps/server`), a React web app (`apps/web`), an Electron desktop app (`apps/desktop`) and an Expo mobile app (`apps/mobile`). It drives locally installed agent CLIs and is built for a human at the keyboard or phone, with many threads open at once.

## How it works (facts)

- **Agent driving.** Per-provider adapters in `apps/server/src/orchestration-v2/Adapters/`: `ClaudeAdapterV2.ts` (Claude Agent SDK; uses `PermissionMode` and `canUseTool`; replay fixture script `apps/server/scripts/record-claude-agent-sdk-replay-fixture.ts`), `CodexAdapterV2.ts` (Codex app-server protocol, `packages/effect-codex-app-server`), ACP (`AcpAdapterV2`, `packages/effect-acp`, `packages/provider-acp`, ACP Registry), plus Cursor, Grok, OpenCode, Pi, Muse, Antigravity (`packages/provider-*`). Each adapter emits capability flags (`docs/orchestration-v2/provider-capability-system.md`); policy checks capabilities, never provider names.
- **Session and thread model.** `docs/orchestration-v2/core-graph-and-data-model.md`: AppThread > Run > ExecutionNode tree (tools, approvals, subagents) > ProviderThread. App ids are primary, provider ids are refs. Forks, provider switches and merge-back share one lineage model (`thread-lineage-and-context-transfer.md`, `provider-switching-and-context.md`). Provider switch mid-thread is supported through a token-budgeted history handoff, not a summary (`docs/user/portable-handoffs.md`, `orchestration-v2/ContextHandoffService.ts`, default cap 16,000 tokens).
- **Worktrees and diffs.** Worktrees live under the T3 home `worktrees/` folder (`docs/user/project-settings.md`, `apps/server/src/worktreesDirectory.ts`); MCP tools `t3_worktree_list/status/handoff` (`mcp/WorktreeMcpService.ts`). Per-turn checkpoints are hidden git refs (`checkpointing/CheckpointStore.ts`), with rollback reconciled against provider conversation state (`orchestration-v2/CheckpointRollbackService.ts`, `CheckpointRestoreSafety.ts`). A turn's diff excludes files pulled in by merge or rebase (`docs/user/source-control.md`).
- **Approvals and permissions.** Four modes per thread: Supervised, Auto-accept edits, Auto, Full access; the initial default is Full access (`docs/user/permission-modes.md`). Providers differ in what they enforce. There is no sandbox, network egress control or secret isolation in T3 Code itself (guess, from the absence of such docs; I did not search for it exhaustively).
- **Git and PR flow.** Clone, branch, push and PR creation from the client for GitHub, GitLab, Forgejo, Gitea, Bitbucket, Azure DevOps (`packages/source-control-*`, `apps/server/src/pullRequest/PullRequestService.ts`). A thread can link a PR and watch it: `orchestration-v2/PullRequestWatchReactor.ts` sweeps every 2 minutes, wakes the agent with check failures, conflicts and remarks (`orchestration-v2/pullRequestWatch.ts`). It also has an AI "PR review guide" and per-file "viewed" marks that clear when a push changes the file (`pullRequest/PullRequestReviewGuideService.ts`, `docs/internals/pull-request-file-revisions.md`).
- **Remote and mobile.** `docs/user/remote-access.md`: T3 Connect (hosted relay and tunnel, account sign-in), LAN pairing by one-time link or QR, Tailscale HTTPS (`t3 serve --tailscale-serve`), desktop-managed SSH, several ranked routes per machine with failover, and a native iOS/Android app with push, Live Activities and a quota widget (`docs/user/mobile-notifications.md`). Auth: pairing tokens with scopes (`orchestration:read`, `orchestration:operate`, `source-control:write`, `filesystem:read/write` and more), per-device sessions that can be revoked (`packages/contracts/src/auth.ts`, `apps/server/src/persistence/AuthSessions.ts`, `AuthPairingLinks.ts`).
- **Outside agents over MCP.** `docs/user/outside-agents.md`, `docs/orchestration-v2/orchestrator-mcp-server.md`. HTTP MCP at `/mcp` with OAuth, a 30-day sign-in, and a per-grant mode (Read only by default). Tools (from `apps/server/src/mcp/toolkits/`): `t3_thread_list/read/search/send/wait/interrupt/launch/fork/merge_back`, `t3_queue_*`, `t3_project_*`, `t3_worktree_*`, `t3_pending_request_list/read/respond`, `create_threads`, `delegate_task`, `task_status`, `task_cancel`, `schedule_task` and friends, `request_secret`, `link_pull_request`, `unwatch_pull_request`, and about 20 `preview_*` browser-automation tools. A thread an outside agent starts cannot exceed the mode it was granted. In-session agents get a scoped, expiring token per provider session, revoked on release (`mcp/McpSessionRegistry.ts`).
- **Multi-agent.** `delegate_task` creates a child T3 thread on any provider; the child gets only the task prompt, not parent history. Used as an orchestrator-owned sub-agent layer even for providers with no native sub-agents.
- **State.** SQLite via an append-only orchestration event store plus projections and command receipts (`persistence/OrchestrationEventStore.ts`, `OrchestrationCommandReceipts.ts`, `orchestration-v2/ProjectionStore.ts`, `EffectOutbox.ts`, migrations `persistence/Migrations/001..046+`). Raw provider frames are kept as rotating diagnostics. Restart recovery has its own service (`orchestration-v2/ProviderRuntimeRecoveryService.ts`, `RestartContinuation.ts`).
- **Other.** Scheduled tasks with interval, cron and signed-webhook triggers (`scheduledTasks/ScheduledTaskService.ts`, `webhookVerification.ts`); usage and subscription-limit pooling across accounts (`docs/user/usage.md`); thread settle/snooze/pin sidebar; SnapShot screen capture; terminal; HTML renders.
- **Tests.** `docs/orchestration-v2/testing-strategy.md`: integration tests on the real orchestrator with only the provider transport replaced by recorded replay transcripts; mocked adapters, normalizers and checkpoint services are explicitly forbidden.

## Where Switchboard is ahead

- **Safety model.** Rule of Two, per-role network namespace and egress proxy, worker OS users, MCP pins, exfiltration scan. T3 Code defaults to Full access and has no equivalent.
- **Core decides, agents propose.** Core measures the checks itself and freezes a candidate (base and head, config-change gate). T3 Code trusts the agent's turn and shows a diff.
- **A delivery pipeline.** Plan gate, build, validate, cross-account review, correction cap, exactly one PR with a publish journal. T3 Code has threads and a PR button, not a delivery workflow.
- **Phone path without an app store app.** Telegram buttons for every question.
- **Evals and learning loop** (Phases 3 and 5), and E2E worlds with committed artifacts.
- **Stack review** as a read-only workflow.

## Where T3 Code is ahead

- Provider breadth (7+ agents, ACP registry) and capability-driven policy.
- Native mobile with push, Live Activities and a quota widget; ranked multi-route remote access with failover.
- Scoped, revocable device sessions and OAuth-based MCP access for outside agents.
- Replay-transcript integration tests recorded from real provider protocols.
- Per-turn git checkpoints with rollback; PR hosts beyond GitHub; scheduled tasks with webhooks; pooled quota view.

## Ideas worth taking

| ID | Idea | Value / effort | Fits | Risk |
| --- | --- | --- | --- | --- |
| T1 | Recorded replay fixtures of real Claude SDK and Codex app-server traffic, run through the real adapter | high / M | new (E2E harness, near Phase 3) | Fixtures go stale when the CLIs update, so they need a re-record script. |
| T2 | PR-watch loop guard and cheap polling: a cap on consecutive comment-only wakes, report each failed check at once, and skip reads when a host fingerprint is unchanged | medium / S | 021 Phase 2a leftovers | Cap too low and a real reviewer is silenced (the cap resets on any check or push news). |
| T3 | Scoped, expiring MCP access for the operator's own agents (read-only by default, grant mode caps what a started task may do, revoke per client) | medium to high / M | Phase 6, 012 tool gateway (or new) | A new inbound control path that breaks the "closed tool list" stance unless tools stay read-only or create drafts only. |
| T4 | `request_secret`: a private card collects a secret, the value never enters the transcript or the model | medium / M | Phase 6, 014 | Needs a clear place to store the value and a rule for which role may receive it. |
| T5 | Per-turn hidden git-ref checkpoints and "undo last turn" for builder correction and stall recovery | medium / M | Phase 4 (013) or M4R follow-up (new) | Files are restored but the agent's conversation is not, so the two can drift. |
| T6 | Scheduled jobs with signed-webhook triggers (HMAC over raw body, constant-time compare) instead of polling | medium / M | 010 GitHub Issues intake, 004 maintenance jobs, 016 job table | A public inbound endpoint; Switchboard today is tailnet-only. |
| T7 | Scoped pairing tokens and per-device sessions with revoke (QR or one-time link, `--scope` flags) for the dashboard | medium / S to M | Phase 6, CC11 (a) web auth | More auth surface; must fail closed, which is the CC11 lesson. |
| T8 | Pooled quota view with banked reset credits, a custom price table and model mapping, and a `/usage-limits` command in chat | low to medium / S | Phase 1 leftovers 020, 016 usage census, CC10 | Reset credits are provider features that may change; the price table must include Sonnet 5.5. |
| T9 | "Changed since you viewed" file marks on a PR and a review guide ordering files for a human | low to medium / M | CC4 (plain-terms summary), stack review UI | Extra UI for little gain on a solo repo. |
| T10 | Token-budgeted history handoff, not an agent-written summary, when a task moves between runtimes | low / L | Phase 6 / 002c (guess); today a runtime is never swapped | Only useful if "fail over to the other runtime when out of quota" is ever allowed. |

### Source files per idea

- **T1:** `docs/orchestration-v2/testing-strategy.md`; `apps/server/scripts/record-claude-agent-sdk-replay-fixture.ts`, `record-codex-app-server-replay-fixture.ts`, `record-grok-acp-replay-fixture.ts`; `apps/server/src/orchestration-v2/Adapters/*.testkit.ts` (`ClaudeAdapterV2.testkit.ts`, `CodexAdapterV2.testkit.ts`).
- **T2:** `apps/server/src/orchestration-v2/pullRequestWatch.ts` (`PULL_REQUEST_WATCH_WAKE_LIMIT = 10`, per-check failure reporting, "required checks passed"); `PullRequestWatchReactor.ts` (2-minute sweep, 8-failure limit, host fingerprint); `apps/server/src/pullRequest/PullRequestReadCache.ts`.
- **T3:** `docs/user/outside-agents.md`; `docs/orchestration-v2/orchestrator-mcp-server.md`; `apps/server/src/mcp/McpSessionRegistry.ts`, `McpToolAccess.ts`, `McpHttpServer.ts`, `mcp/toolkits/orchestrator/tools.ts`.
- **T4:** `apps/server/src/mcp/toolkits/orchestrator/tools.ts` (`RequestSecretTool`, line 168); `apps/server/src/settingsSecrets.ts`, `secrets/` (guess that these hold the value).
- **T5:** `apps/server/src/checkpointing/CheckpointStore.ts`; `orchestration-v2/CheckpointCaptureService.ts`, `CheckpointRollbackService.ts`, `CheckpointRestoreSafety.ts`; `docs/user/source-control.md` ("Review turn changes").
- **T6:** `apps/server/src/scheduledTasks/webhookVerification.ts`, `webhookRoute.ts`, `webhookTemplate.ts`, `ScheduledTaskService.ts`, `Schedule.ts`.
- **T7:** `docs/user/remote-access.md` ("Manage or revoke access"); `packages/contracts/src/auth.ts`; `apps/server/src/persistence/AuthSessions.ts`, `AuthPairingLinks.ts`; `apps/server/src/auth/`.
- **T8:** `docs/user/usage.md`; `packages/contracts/src/providerUsageLimits.ts`; `apps/server/src/usage/`.
- **T9:** `apps/server/src/pullRequest/PullRequestReviewGuideService.ts`, `pullRequestViewedFiles.ts`; `docs/internals/pull-request-file-revisions.md`.
- **T10:** `apps/server/src/orchestration-v2/ContextHandoffService.ts`, `ContextHandoffBudget.test.ts`; `docs/user/portable-handoffs.md`.

Not checked against Switchboard code: whether Switchboard's PR watcher already caps comment-only wakes (T2) or already has per-turn restore (T5). `HOW-IT-WORKS.md` section 4a describes backoff, parking and a 14-day deadline, but no wake cap. Verify before planning.

## What NOT to copy

- **Full access as the default.** Opposite of Rule of Two; Switchboard's value is that agents cannot be turned against the operator.
- **Hosted relay and tunnel (T3 Connect), the OAuth account and hosted web app.** Third-party trust and a cloud dependency; `tailscale serve` already gives private reach.
- **A native iOS/Android app.** Large cost; Telegram and the PWA already cover the phone. Push and Live Activities need a relay (see above).
- **Many providers and the ACP registry.** The roadmap explicitly skips ACP until a client the operator needs speaks it; two runtimes are enough.
- **The Orchestration V2 data model (execution graph, lineage, forks).** Very large (`Orchestrator.ts` is 437 KB, `ProjectionStore.ts` 285 KB). It serves interactive branching conversation, which Switchboard does not have. This is also the god-service pattern CC11 (d) warns about.
- **In-browser agent automation (`preview_*`, devices, SnapShot, HTML renders).** Large attack surface with untrusted pages and no delivery value.
- **The `delegate_task` sub-agent layer as an agent-facing tool.** Lets agents spawn agents; conflicts with Core owning all runs and with the cap and account model. (Phase 4 013 covers parallel work with Core in charge.)
- **Agent-driven scheduling (`schedule_task` as an agent tool).** Agents creating persistent work is the "way out" leg of the Rule of Two; keep scheduling operator-only (T6 as operator configuration).
- **Turn-by-turn live diff review as the main approval.** Switchboard approves the plan and the frozen candidate; per-edit approval does not fit unattended runs.

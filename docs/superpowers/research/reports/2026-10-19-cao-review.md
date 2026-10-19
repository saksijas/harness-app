# CLI Agent Orchestrator (CAO): review against Switchboard

Date: 2026-10-19. Source: github.com/awslabs/cli-agent-orchestrator, shallow clone at HEAD `e1d53bd`
(read only, nothing executed). Paths below are relative to the CAO repo root unless marked `SB:`
(Switchboard, `harness-app/`).

## 1. What it is

- A local FastAPI server (`cao-server`, port 9889) that starts real, interactive coding CLIs (Kiro, Claude Code, Codex, Copilot, Cursor, OpenCode, Kimi, Grok, Hermes and more; 12+ adapters) in tmux panes.
- One "supervisor" CLI gets an MCP server (`cao-mcp-server`) with `assign`/`handoff`/`send_message` tools and drives "worker" CLIs as peers in the same tmux session.
- Agents keep their own native login and tools; CAO never calls a model API itself. It reads the screen to infer state.
- Around that core: cron "flows", Python-scripted workflows, cross-provider memory, a self-learning loop, a React web UI, a Rust TUI, MCP Apps views, event plugins, multi-node fleets on EKS.
- Very large and fast-moving (`api/main.py` 8.8k lines, `services/terminal_service.py` 4.8k, `providers/kimi_cli.py` 3.6k); many features ship default-off.

## 2. Architecture and run flow

```text
cao launch --agents code_supervisor        (cli/commands/launch.py: tool-policy summary, "Proceed?" confirm)
  -> POST /sessions                         (api/main.py)
  -> session_service / terminal_service     (services/session_service.py, services/terminal_service.py)
  -> backend: tmux | herdr                  (backends/tmux_backend.py + clients/tmux.py, backends/herdr_backend.py)
  -> provider adapter builds the CLI argv   (providers/claude_code.py, providers/codex.py, ... base.py, manager.py)
  -> CLI runs in a tmux pane; pane output -> FIFO -> status monitor
       services/fifo_reader.py -> services/status_monitor.py (pyte screen emulation + per-provider regex)
       -> event_bus -> terminal.{id}.status  -> inbox_service / sse_bus / web UI
```

- **State:** one SQLite file, `clients/database.py` (sessions, terminals, inbox, flows, workflow runs, memory index).
- **Status model:** `models/terminal.py` `TerminalStatus` = `idle | processing | completed | waiting_user_answer | error | unknown`. Each provider's `get_status()` pattern-matches the rendered screen. For example, `providers/codex.py` carries many regexes for Codex's approval overlays, pinned to specific CLI versions. herdr (`docs/herdr.md`) replaces polling with socket events (`blocked` maps to `waiting_user_answer`).
- **Inbox:** `send_message` writes a row. Delivery happens when the receiver is IDLE/COMPLETED, by three paths: immediately, a 5 s log watchdog, and a 30 s reconciliation sweep for stuck PENDING rows (`docs/inbox-delivery.md`, `services/inbox_service.py`). The message is pasted into the receiver's TUI as a bracketed paste. Optional "eager" delivery covers CLIs that buffer input (Claude Code).
- **Handoff wait:** `utils/orchestration.py::_handoff_impl` makes one `POST /terminals/run-step` call. `services/agent_step.py::_wait_for_completion` polls status until COMPLETED, or until IDLE is seen 3 polls in a row after the agent was observed working. `waiting_user_answer` counts as "working", so a blocked worker just runs into the timeout (default 600 s, max 3600).
- **Provider errors:** `services/provider_error_classifier.py` catches in-band refusals ("API Error: 429", quota, auth) that would otherwise read as a successful answer. It classifies them; it does not reroute.
- **Scheduling:** `services/flow_service.py` reads markdown files with cron frontmatter (`cao schedule add`). An optional `script:` gate returns `{"execute": bool, "output": {...}}` and fills `[[vars]]` into the prompt (`docs/flows.md`). Workflows: `src/cao_workflow/` plus `services/workflow_service.py`, `script_runner.py`, `workflow_journal.py`. These are Python scripts calling `run_step(provider, profile, prompt)`, with a durable journal and resume.
- **Worktrees:** `services/worktree_service.py`; `use_worktree=true` on assign/handoff gives a worker its own branch.

## 3. The orchestration model

**One supervisor, peers in tmux.** The supervisor is itself a CLI agent (`agent_store/code_supervisor.md`, `role: supervisor`). It is told never to write code, to write each task to a file and to loop developer then reviewer until the reviewer approves. Its MCP tools (`mcp_server/server.py`):

| tool | what it does |
| --- | --- |
| `assign(profile, message, model?, use_worktree?, target_host?)` | async spawn; returns a terminal id; the result comes back later as an inbox message |
| `handoff(...)` | spawn, block until done, return the output, tear down the terminal |
| `send_message(message, receiver_id?)` | inbox message; the default receiver is the recorded caller; targets are limited to children, parent and (with `discovery`) siblings |
| `answer_user_prompt(terminal_id, answer)` | type an answer ("1", "o", free text) into a worker sitting at an approval/clarify prompt |
| `get_handoff_result`, `delete_terminal`, `list_siblings`, `find_profiles`, `update_metadata` | lifecycle and discovery |
| `memory_store/recall/forget`, `report_outcome`, `list_outcomes`, `store_lesson` | memory and self-learning |
| `workflow_run/start/resume/cancel/status/result/wait/events/list/plan_approval` | scripted pipelines |
| `emit_ui(component, props)` | push an allow-listed card (approval_card, choice_prompt, diff_summary...) to an AG-UI client |

Supervisor discipline is taught by skill text, not enforced (`skills/cao-supervisor-protocols/SKILL.md`): dispatch every worker, **end your turn**, and results arrive as pasted input when you go idle. "Do not `sleep` to wait." The worker-side counterpart is `skills/cao-worker-protocols/`.

**Compared with Switchboard's orchestrator** (SB: `HOW-IT-WORKS.md` §2, §5, §8):

- **Who is in charge.** In CAO the LLM supervisor *is* the workflow engine: it decides the sequence, the reviews, retries and done. In Switchboard, Core (plain Python) decides each next step from recorded state; the orchestrator agent only drafts tasks and answers routine questions, with a closed tool list.
- **Transport.** CAO talks to agents by typing into their terminals and reading the screen. Switchboard uses the Claude Agent SDK and the Codex app-server, so it gets structured events, usage and session ids, and needs no screen scraping.
- **Sessions.** The CAO supervisor is one long-lived CLI conversation that receives every worker's result pasted into its context. Switchboard gives each routine question a fresh, fenced session so one run's text cannot steer another (M4S).
- **Breadth vs depth.** CAO can put any of 12 CLIs under one supervisor, and `examples/cross-provider/cross_provider_supervisor.md` mixes Kiro, Claude, Codex, Copilot and Kimi workers. Switchboard drives two runtimes, but with accounts, capacity, caps, stall policy, sandbox and one-PR publishing.
- **Ad-hoc fan-out.** CAO's `assign` lets the supervisor improvise any number of parallel workers at chat time. Switchboard's closest equivalents are fixed delivery roles plus `request_agent` helpers (§5a), which are bounded (3 per task, 1 open, one level).

## 4. UI and TUI

- **Web UI** (`web/src/components/`, served by `cao-server`): `DashboardHome.tsx` lists sessions and terminals grouped by status, with an amber badge for `WAITING_USER_ANSWER` (`StatusBadge.tsx`). `TerminalView.tsx` is a live PTY over WebSocket, so you type straight into any agent. Other panels: `InboxPanel.tsx` (agent-to-agent messages), `FlowsPanel.tsx`, `WorkflowsPanel.tsx` plus `components/workflow/`, `ProfilesPanel.tsx` plus profile editor/create modals with validation, `MemoryPanel.tsx`/`MemoryGraphView.tsx`, `PluginsPanel.tsx`, `SettingsPanel.tsx`. It is an operator console for terminals, not a task inbox.
- **TUI** (`tui/src/`, Rust, `#![forbid(unsafe_code)]`): a "front door" with a command catalog (86 commands classified in-app, hand-off or hidden, `catalog.rs`), a guided launch form (`guided_flow.rs`), a results pane (`results_pane.rs`), and hand-off to `tmux attach` (`handoff.rs`).
- **MCP Apps** (`cao_mcp_apps/src/{dashboard,agent,event-stream,graph,workflow}`, `docs/mcp-apps.md`): the same fleet rendered *inside* Claude Desktop, ChatGPT or VS Code as MCP App iframes. Default-off.
- **tmux itself:** `tmux attach -t <session>` shows the raw agents. This is how most humans actually watch.
- **AG-UI** (`services/agui/`, `docs/agui.md`): agents push allow-listed cards via `emit_ui`.

## 5. Switchboard vs CAO

| dimension | CAO | Switchboard | edge |
| --- | --- | --- | --- |
| CLIs/runtimes | 12+ adapters, any mix per session | Claude + Codex | CAO |
| Agent transport | tmux paste + screen regex (brittle per CLI version) | SDK / app-server, structured events | SB |
| Who decides workflow | LLM supervisor (prompt discipline) | Core state machine; LLM only proposes | SB |
| Ad-hoc parallel fan-out | `assign` any profile, any count, optional worktree | fixed roles + bounded helpers | CAO |
| Multi-subscription | none: one native login per CLI; no account pool, no quota rotation | account pool, capacity, cooldowns, "retry on another account" | SB |
| Model/effort routing | `decisions/` (`model.route`, `effort.route`), shadow mode; not wired into launches yet | personas fix the model | CAO (design), neither live |
| Human gates | launch "Proceed?"; workflow plan approval (off by default, CLI-only) | plan gate, config change, leak, 2nd stall, caps; durable questions | SB |
| Worker permission prompts | Claude launched with `--dangerously-skip-permissions` by default; supervisor may answer prompts | Core-decided grants, operator taps, yolo per repo | SB |
| Sandbox / egress | none; profile text says "NEVER read ~/.ssh"; tool allowlists depend on provider enforcement | namespaces, egress proxy, worker users, Rule of Two | SB |
| Intake | cron flows, scripts, CLI, HTTP | Telegram, dashboard, Linear, GitHub issues, PR watcher | SB |
| Scheduling | cron flows with script gate | none (only intake polling) | CAO |
| Scripted pipelines | Python `run_step` workflows, journal, resume | engine recipes (python / LangGraph) | tie |
| Memory / learning | 5-scope memory, wiki, lint/heal, retrospector to profile promotion | none beyond repo docs | CAO |
| Human watching agents | live PTY in browser, tmux attach | run pages, transcripts; no live terminal | CAO |
| Phone / notifications | none built in (event plugins for outbound only) | Telegram buttons, PWA | SB |
| Publishing | agent does git itself | Core alone pushes, exactly one PR, exfil scan | SB |
| Multi-machine | fleet coordinator, `target_host`, EKS example | single host | CAO |
| Code size / focus | huge, many default-off experiments | focused, heavily E2E-tested | SB |

## 6. What Switchboard is missing (ranked)

1. **Chat-time fan-out.** The orchestrator cannot say "spin up three researchers on X, Y, Z and bring me the answers". CAO's `assign` + inbox makes this the default move. SB helpers are worker-initiated and capped.
2. **Scheduled work.** There is nothing like `cao schedule` (cron + script gate). For "one agent that navigates subscriptions and integrations", recurring jobs (nightly triage, dependency checks, Linear sweeps) are a natural fit.
3. **More runtimes.** Only Claude + Codex. Copilot, Cursor or Gemini subscriptions cannot be used.
4. **Watching a run live.** No terminal-like live view; CAO's `TerminalView.tsx` lets the operator see and type into any agent.
5. **Cross-run memory / lessons.** No outcome-to-lesson loop (`docs/self-learning.md`). Reviewer findings are not fed back into personas.
6. **Model/effort routing per step** (`decisions/`). Personas pin a model; there is no "small model for research, large for build" policy with shadow mode.
7. **MCP Apps surface.** Switchboard is not viewable from inside Claude Desktop / ChatGPT. Low priority given Telegram and the PWA.

## 7. Worth borrowing (ranked, max 8)

1. **Two-signal liveness rule.** *CAO:* `skills/cao-session-liveness/SKILL.md`: never report progress or completion from a status value alone; corroborate with output. *SB:* the gate before any "Needs you"/stuck item is raised (`SB: switchboard/src/switchboard/inbox.py`, heartbeat in `core/`). An item must cite two independent signals (for example a stalled heartbeat *and* an unchanged worktree fingerprint, or a pending question row *and* an active run), otherwise it goes in "heads up", not "needs you". Directly targets the "random messages that look like blockers" complaint. **S**
2. **Orchestrator `assign`/`collect` tools.** *CAO:* `mcp_server/server.py` `assign`, `handoff`, `send_message`, with caller-bound targets (`_target_binding_denial`). *SB:* `orchestrator/` tool list: `assign_helper(kind, brief)` returns an id, and results return as fenced data on the next wake. Reuse the §5a helper store, caps and read-only checkout. Keep Core admitting each request. **M**
3. **"Result only from the recorded caller" binding.** *CAO:* `send_message` defaults the receiver to the recorded caller and refuses any other target (`skills/cao-supervisor-protocols`, `_send_message_impl`). *SB:* the same rule for helper results and question answers, so a run can only address its parent. Mostly already true; make it an explicit check plus a test. **S**
4. **Cron flows with a script gate.** *CAO:* `services/flow_service.py`, `docs/flows.md` (`execute:false` skips the run, `output` fills the prompt). *SB:* a new `jobs:` config feeding the existing intake path as drafts. Plan-gate rules stay unchanged, so a scheduled job can never auto-build. The gate script runs offline in `check-worker`. **M**
5. **In-band provider-error classifier.** *CAO:* `services/provider_error_classifier.py`: narrow, first-line, provider-scoped regexes so a "429 / quota / API Error" reply is not treated as a real answer. *SB:* `runtimes/` result handling; route matches to account cooldown + "retry on another account" automatically instead of surfacing a vague failure. **S**
6. **Live read-only terminal tail on the run page.** *CAO:* `web/src/components/TerminalView.tsx`, `api` PTY WebSocket (`docs/api.md`). *SB:* `web-ui` run page: stream the SDK event log as a scrolling tail (read-only; no typing, so gates keep their meaning). Lets the operator self-diagnose a "blocker" in one glance. **M**
7. **Outcome to lesson loop.** *CAO:* `report_outcome`, `list_outcomes`, `store_lesson`, retrospector (`agent_store/retrospector.md`, `services/promotion_service.py`), promotion behind a stricter gate. *SB:* after a delivery merges, a read-only retrospector proposes persona-instruction edits as a docs PR (reuse the Plan mode "Open docs PR" path). Never auto-promote. **M**
8. **Shadow-mode routing decisions.** *CAO:* `decisions/` (`shadow.py`, `policy.py`, `store.py`): record what a router *would* pick without acting. *SB:* account/model choice in capacity: log a shadow "cheaper model would do" decision per step, then compare it against eval outcomes (`SB: switchboard/evals/`). **S**

## 8. Interruptions and noise

**How CAO keeps the human out:**
- It removes the prompts. Claude workers launch with `--dangerously-skip-permissions` unless the profile sets `permissionMode` (`providers/claude_code.py` ~L409-433), and the startup trust/bypass dialogs are auto-dismissed. The rationale in the code: prompts in a headless pane "silently block handoff/assign flows".
- The human consents once, at launch: `cao launch` prints the tool policy and asks "Proceed?" (`cli/commands/launch.py` ~L420-432), skippable with `--auto-approve` / `--yolo`.
- The supervisor, not the human, answers workers. `answer_user_prompt` types "1" / "o" (approve once) into a worker at `waiting_user_answer` (`mcp_server/server.py` ~L101-170, L1003). An orchestrated `send_message` is refused while a prompt is open (`TerminalInputBlockedError`, `models/terminal.py`). So *some agent* answers, never a stray paste.
- Human-only decisions are kept tool-less. `workflow_plan_approval` is deliberately read-only: "THERE IS DELIBERATELY NO TOOL THAT GRANTS AN APPROVAL"; approval is `cao workflow approve <plan_id>` at a terminal behind `cao:admin` (`services/approval_gate.py`). Enforcement is **off by default**.

**How CAO puts the human in:**
- Only passively. An amber badge in the web UI, or the operator notices in tmux. There is no notifier for `waiting_user_answer`: event plugins only emit `post_send_message`, `post_create/kill_session/terminal` (`plugins/events.py`). A blocked worker makes a handoff wait out its timeout.

**Lesson for Switchboard's noise problem:**
- CAO is quiet mostly because it has no gates and no channel to the phone. Switchboard should not copy that. Copy two of its disciplines instead:
  - **(a)** A human-only decision has no agent-callable path at all, and *everything else* has a named agent answerer. In SB terms: every inbox kind must be either a gate (`approval`, config/leak, second stall, caps) or auto-handled. Nothing should be "a question with no owner".
  - **(b)** Never surface status from one signal (borrow 1).
- Concretely: audit `SB: inbox.py` `KIND_ORDER`. Make `stuck` require two signals and a first automatic retry before it appears, and demote `paused`/`finished`/`delivery` to heads-up. Consider routing the routine-question escalation path to a "needs you" item only after the orchestrator's fresh session has explicitly declined.

## 9. Weaknesses / not worth borrowing

- **Screen scraping as the control plane.** Status, completion and prompt detection are regexes over a pyte-rendered screen, pinned to CLI versions (`providers/codex.py` approval patterns, the `skills/cao-session-liveness` warning that a dead session can look idle). Switchboard's SDK/app-server path is strictly better; do not add tmux runtimes.
- **The LLM is the workflow engine.** Review loops, retries and done are prompt rules in `code_supervisor.md`. Nothing guarantees a review happened or that a PR is single. This is the opposite of "Core decides".
- **Yolo by default.** Workers skip permissions, and security relies on profile prose ("NEVER read ~/.ssh") plus provider-dependent allowlists (`docs/tool-restrictions.md`). There is no sandbox, egress control or Rule of Two. Auth is off by default, and any local process can drive the API (`security/auth.py` header).
- **Supervisor context accumulates everything.** Every worker result is pasted into one long-lived conversation, so a worker's output can steer the supervisor. Switchboard's fenced fresh sessions are safer.
- **No multi-account story.** One native login per CLI; quota errors are only classified. Nothing to learn here for the subscriptions vision.
- **Breadth over finish.** Many surfaces are built but gated off (agent plugins, ephemeral agents, MCP Apps, decisions not wired, YAML parallel modes "reserved"), and the files are huge (8.8k-line `api/main.py`). Do not chase its feature list; borrow the small disciplines above.
- **Agent-to-agent typing into terminals** (bracketed paste, eager delivery, tmux 3.7 sanitization workarounds in `docs/inbox-delivery.md`) is incidental complexity Switchboard does not need.

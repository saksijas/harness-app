# Orca review

**Reviewed:** 2026-10-19. **Source:** github.com/stablyai/orca, shallow clone at `scratchpad/r2/orca` (HEAD 9f37fcdf). Read only: nothing run or installed. Paths are relative to the Orca repo root unless they start with `switchboard/`. Statements marked "(guess)" were not checked in code.

**Verdict:** Orca is a terminal-first IDE for a human who watches and steers many agents. Switchboard is a pipeline that delivers PRs safely while the operator is away. The two jobs differ, but Orca's **attention model** (one state vocabulary, one "Needs You" glyph, alerts only on settled turns, nothing from restored state) addresses Switchboard's main complaint directly. That is the thing to take.

## 1. What it is

- An Electron desktop app (`src/main`, `src/renderer`), a React Native companion app (`mobile/`), a hosted relay plus push gateway (`cloud/`), and an `orca` CLI for agents to drive the app (`src/cli`, `skills/orca-cli`).
- It runs **any CLI agent** (Claude Code, Codex, Grok, Cursor, OpenCode and about 30 more, see `README.md`) inside a real PTY, one or more per git worktree.
- Its core loop is add repo → worktree → agent → split panes → diff → ship (`docs/site/content/docs/first-session.mdx`).
- Around that loop: usage tracking and account hot-swap, GitHub/Linear/Jira/GitLab boards, an embedded browser with "Design Mode", SSH and remote servers, automations, and experimental orchestration and Chat UI.
- It uses your own subscriptions (it reads `~/.claude` and `~/.codex`). There is no model API layer of its own.

## 2. UX walkthrough

**Main window (hero), `docs/assets/readme-hero.jpg`.** The layout has three columns: a left sidebar, a centre of tabbed and split PTYs, and a right file explorer. A status bar runs along the bottom.
- The sidebar's top block holds nav (Tasks, Automations, Orca Mobile, Search). Below it is **Workspaces**, grouped as *Pinned (3)* and *In progress (17)*.
- Each worktree card is dense but easy to scan:
  - a status dot and the title;
  - a repo chip and the branch;
  - one row per agent: agent icon, state glyph, a one-line last message ("continue – Done. PR #5225 is green and me…"), and age ("4h");
  - PR and issue icons, and an `expired` chip in red.
- The bottom status bar always shows each provider's usage: "78% 5h · 94% wk" for Claude, "100% 5h · 80% wk" for Codex.
- **Why it works:** you can see the state of 17 agents without opening any of them. Each card answers "who, what state, what did it last say, how old".

**Sidebar detail, `docs/site/public/docs/ways-to-run-local-sidebar.png`.**
- A host chip ("Local Mac", "runtime-ssh-…") on each worktree.
- A collapsed "3 agents" disclosure when one worktree has several agents. Each child row shows a check or spinner, the agent icon, a quoted last message and an age.
- An amber `C`-glyph means "needs attention".
- Code: `src/renderer/src/components/sidebar/WorktreeCardStatusSlot.tsx` and `src/renderer/src/components/AgentChildRowContent.tsx`.

**State vocabulary, `src/renderer/src/components/AgentStateDot.tsx` and `docs/site/content/docs/model/agents-sessions.mdx`.**
- Glyphs: spinner = working; amber "?" = waiting on you; emerald check or dot = done; red dot = blocked, interrupted or failed; grey dot = idle; no glyph = plain shell.
- Two honesty states:
  - `unverifiable` ("No recent update"): Orca has gone quiet on this pane. It claims nothing about the agent.
  - `unconfirmed` ("Couldn't confirm"): the turn ended and Orca cannot say how.
- The comments explain the design: one glyph for *who* (the agent icon) and one for *what state*, kept separate.

**Agent Dashboard (experimental), `src/renderer/src/components/dashboard/`.**
- A kanban with columns **Needs You / Working / Done / Idle**. Idle is hidden by default.
- Only *Needs You* (amber) and *Done* (green) cards are tinted, "so tint means look here" (`agents-sessions.mdx`).
- Each card shows the conversation name, a preview of the last message (or the pending question), and project, worktree and age.
- Clicking a card focuses the live terminal. Subagents fold under their parent (`DashboardAgentChildDisclosure.tsx`, `agent-row-lineage-model.ts`).
- The board can pop out into its own window (`dashboard-popout/`).

**Agents feed, `docs/site/content/docs/activity.mdx`.**
- One chronological, threaded catch-up surface with an unread badge.
- It holds four kinds of entry: an agent finishing a turn (idle or blocked), worktree creation, an agent "waiting on input long enough to surface as blocking", and a short response preview.
- Running threads stay pinned at the top.

**Tasks / GitHub / Linear boards, `resources/onboarding/feature-wall/tile-03.poster.jpg`.**
- A full-width table of issues, PRs and epics, with tabs (All, Me, Epics, PRs, Issues) and Assignee and Status pills.
- The worktree sidebar stays on the left, so "open a worktree from this issue" is one move.
- Code: `src/renderer/src/components/task-page/{github,linear,jira,gitlab}`.

**Create worktree dialog, `docs/site/public/docs/ways-to-run-run-on.png`.**
- Four fields only: Project, **Run on** (Local Mac or a remote host, each with its path), Agent, and an Advanced disclosure.
- A "Create more" toggle and a `⌘↵` hint on the primary button.
- **Why it works:** it is the smallest form that can start a unit of work. Where the work runs is a first-class choice.

**Diff review, `resources/onboarding/feature-wall/tile-08.poster.jpg`.**
- An "All Changes" tab with hidden-line folds and per-line comment affordances. Comments go back to the agent as a prompt (`src/renderer/src/components/diff-comments/`).

**Usage and accounts.**
- The status-bar segment opens a usage roster, sorted with the tightest limit first, with a chip once usage crosses 80% (`docs/site/content/docs/agents/usage-tracking.mdx`, `src/renderer/src/components/status-bar/StatusBarProviderSegment.tsx`).
- `ClaudeSwitcherMenu.tsx` and `CodexSwitcherMenu.tsx` hot-swap the active account. A row that has no data shows a plain status ("not signed in", "Usage unavailable") instead of a fix command.

**Remote servers, `docs/site/public/docs/remote-server-add-client.png`.**
- One settings page: paste a pairing URL `orca://pair?code=…`, see saved servers, clean up temporary VMs, and "Share this Orca server" with revocable links.

**Mobile, `docs/assets/feature-wall/mobile-companion-app-showcase.jpg` and the phone in `readme-hero.jpg`.**
- Home has: "Welcome back"; three stat tiles (agents spawned, agent time, PRs created); **Desktops** (host, connection dot, "40 worktrees · 5 active"); **Resume** (last worktree); **Tasks** (GitHub/Linear); **Quick actions** (Pair Desktop, New Workspace); **Account usage** (5h and 7d bars per account).
- Routes live under `mobile/app/h/[hostId]/` (`tasks`, `accounts`, `session`, `source-control`, `review`, `pr`, `files`), plus `notification-opt-in.tsx` and `troubleshoot.tsx`.
- Sessions open as a raw terminal or as **Chat UI**, a transcript with a composer and question cards (`docs/site/content/docs/mobile.mdx`).
- The desktop stays the source of truth. The phone is a remote control.

**Onboarding, `src/renderer/src/components/onboarding/`.**
- Steps: Theme → Agent (with a **YOLO permissions** switch, `use-onboarding-yolo-permissions.ts`) → Notifications (`NotificationStep.tsx`, including the macOS permission card) → Integrations (skipped when `gh` is installed) → Windows terminal (Windows only).
- Steps that don't apply are skipped automatically (`onboarding-flow-state.ts`).
- A "feature wall" of 12 looping GIFs (`resources/onboarding/feature-wall/tile-*.gif`) teaches by showing.
- `contextual-tours/` and `feature-tips/` give help in place. `first-session.mdx` is "the single most important page".

## 3. Architecture

- **Agents run as PTYs, not through an SDK.**
  - The `src/main/pty/` layer starts each agent CLI in a terminal.
  - There is one adapter folder per agent: `src/main/{claude,codex,grok,opencode,…}`.
  - The UI learns agent state two ways: from the terminal's OSC title, and from **managed hooks** Orca installs into each agent's hook config. The hooks POST status to a local listener (`src/shared/agent-hook-listener/`, `src/main/agent-hooks/managed-agent-hook-*.ts`, `agent-transition-detector.ts`).
  - The hook endpoint lives in a file on disk, so agents survive an app restart (`docs/site/content/docs/agents/hooks-memory.mdx`).
  - Chat UI decodes transcripts on top of the same PTY (`src/main/native-chat/`). ACP is also present (`src/main/acp/`).
- **Subscriptions and accounts.**
  - Usage comes from local agent state on disk; Orca makes no API calls for it (`src/main/claude-usage`, `codex-usage`, `rate-limits`).
  - Managed accounts run in isolated homes; the pointer swaps instantly; running sessions keep their account (`src/main/{claude,codex,cursor,grok}-accounts`, `agents/codex-hot-swap.mdx`).
- **Worktrees.**
  - Orca manages real git worktrees.
  - `orca.yaml` sets setup and archive scripts, `defaultTabs`, `sharedDirectories` and `environmentRecipes` (`docs/site/content/docs/model/orca-yaml.mdx`). `.worktreeinclude` lists ignored files to copy into each worktree.
  - **Hibernation** pauses idle, done agents and resumes them with `--resume` (`agents/hibernation.mdx`).
- **Orchestration (experimental).**
  - Concepts: Run, Task, Dispatch, Message, Decision gate, through the CLI (`docs/site/content/docs/cli/orchestration.mdx`, `skills/orchestration/SKILL.md`). It is a coordinator agent's inbox, not a core-owned pipeline.
- **MCP and integrations.**
  - GitHub, GitLab, Linear, Jira, Azure DevOps, Bitbucket and Gitea live in `src/main/*`.
  - MCP is mostly the agent's own business. Orca exposes its features as CLI skills rather than as an MCP server (`docs/site/content/docs/cli/skills.mdx`).
- **Permissions and security.**
  - Agents launch with full-autonomy flags by default: `--dangerously-skip-permissions`, `--dangerously-bypass-approvals-and-sandbox`, `--yolo`. "The worktree itself is the sandbox" (`agents-sessions.mdx`).
  - There is no egress control and no per-role isolation.
  - Security effort goes into the relay instead: an X25519 host key, revocable pairing tokens, and logs with counters only (`cloud/README.md`).
- **Remote and mobile.**
  - `orca serve` turns a machine into a headless runtime. A Tailscale or LAN path is recommended (`remote-servers.mdx`).
  - The phone and the desktop each open an outbound WebSocket to a relay cell, which splices the two (`cloud/apps/relay`, `cloud/packages/relay-contract`).
  - Push goes through `cloud/apps/push` (APNs/FCM). The phone talks to the desktop over WebSocket RPC on port 6768 (`mobile/README.md`).

## 4. Switchboard vs Orca

| Area | Switchboard | Orca | Edge |
|---|---|---|---|
| Unit of work | Task → delivery (plan gate, build, check, review, one PR) | Worktree + agent session; the human drives | SB for unattended work, Orca for hands-on |
| Agent driving | Claude Agent SDK, Codex app-server, structured events | Any CLI in a PTY; state from hooks and OSC titles | SB has richer structure; Orca has breadth (30+ agents) |
| State vocabulary | Needs you / Working / Waiting / Stuck / Failed / Done / Cancelled, task-level pills | Working / Needs you / Done / Idle / Blocked, plus honest "No recent update" and "Couldn't confirm"; one glyph per state everywhere | Orca: fewer states that read faster, and it admits what it doesn't know |
| Attention | Inbox items generated per **run** (e.g. every idle run → "X finished its turn") plus Telegram notices | Per **turn**, admitted only on a settled turn of a live session; unread is separate from alert | Orca, clearly |
| Overview density | Home cards are tall: one item = about 100 px, with four buttons | A sidebar card shows 3–4 facts in about 60 px; 17 worktrees fit on one screen | Orca |
| Accounts / usage | Accounts page with session and weekly bars, "Ahead of pace", pool scheduling | Status-bar usage always visible, tightest first, one-click swap | SB schedules better; Orca shows usage better |
| Security | Rule of Two, sandbox, egress proxy, worker OS users, MCP pins, leak scan | YOLO by default; the worktree is the only boundary | SB, by far |
| Correctness | Core measures checks itself, freezes the candidate, exactly one PR | Trusts the agent; the human reviews the diff | SB |
| Phone | Telegram bot plus a PWA (no app store) | Native iOS/Android app, push, Chat UI, dictation, terminal | Orca on polish; SB on setup cost |
| Remote | Tailscale serve of the daemon | Remote Orca servers, SSH worktrees, a relay, cloud VM recipes | Orca |
| Diff review | Links out to GitHub | In-app diff with line comments sent back to the agent | Orca |
| Intake | Linear and GitHub labels → tasks automatically | Boards in the app; the human opens a worktree from an item | SB for automation, Orca for browsing |
| Orchestrator | One persistent chat agent with closed tools and fenced routine questions | Experimental Run/Task/Dispatch CLI for a coordinator agent | SB is more deliberate |
| Testing | E2E worlds, committed artifacts, screenshot suite | Heavy unit tests, golden snapshots (`attention/__goldens__`) | Different styles |

## 5. What Switchboard is missing (ranked, UX first)

1. **An attention policy that is separate from data.** Today `switchboard/src/switchboard/inbox.py` turns run states straight into items:
   - `run_item`: any `idle` run → "Builder finished its turn" in Ready; any unexplained `failed` run → "stopped after an error" in Needs you.
   - Inside a delivery, the engine continues on its own after most of these. That is the likely source of the "random blockers". The 4× "Builder finished its turn" items in `switchboard/web-ui/e2e/screens/p2e-t5-home-dark-desktop.png` are an example.
   - Orca keeps one pure policy (`src/renderer/src/attention/agent-attention-policy.ts`) that decides whether to admit an event, mark it unread, or deliver it.
2. **Task-level attention, not run-level.**
   - Orca notifies per subject (pane or worktree) and dedupes by worktree (`src/main/notifications/notification-delivery-service.ts`).
   - Switchboard should raise **at most one item per task**, the one owned by the delivery's current state. Runs that a delivery owns should never surface on their own.
3. **A dense, scannable overview.**
   - A card should carry the state glyph, title, last agent message and age, with actions on hover or in a menu.
   - Switchboard's Home (`p2e-t5-home-dark-desktop.png`) gives each Needs-you item about 180 px and four buttons. Three snooze buttons on every card make each one look urgent.
4. **"Last thing the agent said" on every card.**
   - Orca's rows quote the last message ("continue – Done. PR #5225 is green…").
   - Switchboard shows a stage sentence instead ("Builder is fixing review notes (round 1 of 3)"). That is good, but a one-line preview would make answering on a phone easier.
5. **Honest unknown states.**
   - Orca has `unverifiable` and `unconfirmed`, so it doesn't call something stuck or failed when it only lacks evidence.
   - Switchboard's Crew panel shows "Waiting / Working" together on one row (`switchboard/web-ui/e2e/screens/p2e-t6-dock-light-desktop.png`), which is contradictory.
6. **Usage that is always visible.** Orca keeps a status-bar segment and a mobile home tile. Switchboard puts it in a Capacity strip on Home and a long Accounts page.
7. **Unread and mark-unread instead of clear or snooze for completions.** Orca's "Done" is unread until you view that agent; viewing it clears the mark (`agent-attention-acknowledgement.ts`). Nothing is left to clear by hand.
8. **Inline diff review with comments sent back to the builder** (`src/renderer/src/components/diff-comments/`).
9. **A minimal "new task" form with "Run on" and "Agent"** (`ways-to-run-run-on.png`).
10. **A native push app.** Lower priority: Telegram already covers this. Copy only the payload rule (§7).

## 6. UX patterns worth copying

1. **A single attention gate.**
   - **Pattern:** `resolveAttention(event) → {admitted, unread, deliver}`. Check muted first, then live, then settled, then viewed.
   - **In Orca:** `src/renderer/src/attention/agent-attention-policy.ts`.
   - **Switchboard change:** add `switchboard/src/switchboard/attention.py`. Have both `inbox.py:inbox_items` and the Telegram notice path in `switchboard/src/switchboard/channels/telegram.py` go through it.
2. **Delivery-owned runs never alert.**
   - **Pattern:** alert only when the *owner* settles. In Orca, "a settled turn owns the subject's attention" and a "bare surface signal" only proves liveness.
   - **Switchboard change:** in `inbox.py:run_item`, skip `finished` and `stuck` for runs whose task has an active delivery. The delivery raises its own one item (plan gate, second stall, checks failed after the correction cap).
3. **Seeded state is never news.**
   - **Pattern:** state that is present at attach or restore is classed `seeded` and never notifies.
   - **In Orca:** `src/main/agent-hooks/agent-transition-detector.ts`.
   - **Switchboard change:** daemon restart and `inbox` replay should never send Telegram notices. Only transitions after startup should.
4. **Viewing acknowledges.**
   - **Pattern:** keep `acknowledged_at` per subject, compared with the turn's `state_started_at` (not `updated_at`, so pings with the same state don't re-alert).
   - **In Orca:** `agent-attention-acknowledgement.ts`.
   - **Switchboard change:** opening the task page marks its item read. Ready items need no "clear".
5. **Suppress while focused; burst cooldown; dedupe key = task.**
   - **Pattern:** no banner for the worktree you're looking at; a 5 s cooldown keyed by worktree.
   - **In Orca:** `notification-delivery-service.ts`, `src/shared/notification-burst-cooldown.ts`.
   - **Switchboard change:** Telegram notices (`channels/telegram.py`) skip a task the operator has open in the dashboard, and collapse events for one task into one message.
6. **Tint only what needs a look.**
   - **Pattern:** amber for Needs You, green for Done, neutral for everything else.
   - **In Orca:** `agents-sessions.mdx`, Cards.
   - **Switchboard change:** Home and Tasks cards (`switchboard/web-ui/src/…/Home*`, guess). Today every Needs-you card has an amber border, and the Failed card sits under Needs you with the same weight.
7. **One primary action and a menu.**
   - **Pattern:** Orca rows have one click target (open) and the rest in a context menu.
   - **Switchboard change:** Home Needs-you cards. Keep "Answer" and move the three snooze buttons into `⋯` (Tasks already does this).
8. **A compact agent row with a last-message preview and age.**
   - **In Orca:** `AgentChildRowContent.tsx`, `DashboardAgentRowMessage.tsx`.
   - **Switchboard change:** the Crew panel (the dock in `p2e-t6-dock-*.png`). Show role glyph + task + one state + last line + age, not "Waiting / Working".
9. **Usage in a status strip, tightest first, chip at 80%.**
   - **In Orca:** `StatusBarProviderSegment.tsx`, `usage-tracking.mdx`.
   - **Switchboard change:** the desktop rail footer and the phone header. Keep the Accounts page (`p2e-t7-capacity-*.png`) for detail. Hide the `fix: switchboard account check … --config /var/folders/…` command behind a "How to fix" disclosure.
10. **Idle hidden by default.**
    - **Pattern:** quiet agents disappear after about 30 minutes unless "Show idle" is on.
    - **Switchboard change:** Home Moving shows only tasks with activity in the last N hours. Drafts that were never started move to Tasks.
11. **Plain status words when data is missing.**
    - **Pattern:** "not signed in", "Usage unavailable", "No usage data" instead of an empty bar.
    - **Switchboard change:** the Accounts cards' "Not checked yet" plus stale bars ("updated 7 h ago" next to a full bar).
12. **Mobile home as a status digest.**
    - **Pattern:** hosts, Resume, Tasks, Usage, Quick actions.
    - **Switchboard change:** the phone Home (`p2e-t10-home-phone.png`). Add a "Resume" row (the last task you touched) and an account usage tile.

## 7. How Orca avoids noise

- **Only three sources can interrupt you:** `agent-task-complete`, `terminal-bell` and `test` (`src/shared/notification-settings-types.ts`). There are no alerts for "step started", "run idle inside a pipeline" or info events.
- **Admission rules, in order** (`agent-attention-policy.ts`):
  1. A muted workspace earns nothing: no unread, banner, sound or push.
  2. No live session and no fresh evidence → dropped.
  3. A superseded or unknown surface → dropped.
  4. A non-settling signal → delivered, but no unread.
  5. A settled turn on a surface you are viewing → delivered, but no unread.
- **Unread is written before delivery,** so a suppressed banner still leaves a quiet marker in the sidebar.
- **Hidden means muted.** If a sidebar filter hides a workspace, it does not notify unless "Notify about hidden workspaces" is on (`hidden-workspace-notification-mute.ts`). This fails open while state is still loading.
- **Restored state is never news.** `seeded` in `agent-transition-detector.ts`.
- **Focus suppression and a 5 s cooldown per worktree.** Agent-finish and a bell in one chunk produce one alert (`notification-delivery-service.ts`, `notification-burst-cooldown.ts`).
- **Away detection.** The desktop counts as away after 180 s idle or a lock (`src/shared/desktop-away-threshold.ts`, `desktop-away-state.ts`). Phone push carries `agentState`, so it stays silent while the agent is still working. Unknown presence never silences the phone.
- **Waiting must last before it counts as blocking.** The feed surfaces "an agent that's been waiting on input long enough" (`activity.mdx`).
- **It admits what it doesn't know.** `unverifiable` and `unconfirmed` render as neutral glyphs, never red (`AgentStateDot.tsx`).
- **Per-host mutes and per-category toggles** (`mutedNotificationSourceIds`, Settings → Notifications).

**For Switchboard:**
- Map these rules onto Core events: alert only on (a) a gate that is yours, (b) a delivery's terminal outcome, and (c) a second stall.
- Everything else becomes quiet unread state on the task.

## 8. Not worth copying

- **YOLO by default and "the worktree is the sandbox".** This would undo Rule of Two, egress control and the plan gate.
- **The PTY-first, IDE-scale surface:** terminals, Monaco editor, browser, Design Mode, file explorer. Switchboard's operator is away from the keyboard, and it would multiply the surface to test.
- **Support for 30+ agents.** Every adapter needs its own hook parser (see the dozens of `agent-hook-listener-*.test.ts` files in `src/shared/`).
- **Its own relay and push cloud** (`cloud/`: director, cells, fence broker, Terraform). Telegram plus Tailscale gives most of the value for one operator.
- **Orchestration as a CLI inbox for a coordinator agent** (`cli/orchestration.mdx`). Switchboard's Core-owned delivery is stronger. Orca's own legacy commands are already "retired".
- **Stats vanity tiles** ("5,065 agents spawned") on the mobile home.
- **Experimental-flag sprawl** (Dashboard, Chat UI, Hibernation and Orchestration are all behind Experimental). It splits the UX into versions that are hard to test.
- **A star nag and a pet** (`components/star-nag/`, `components/pet/`).

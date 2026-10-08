# Switchboard Repolish: A Phone-First, Chat-First Redesign Plan

> Research input for the [repolish design](../../specs/2026-10-08-switchboard-repolish-design.md),
> pasted by the operator on 2026-10-08 and kept unedited. Where the spec disagrees (dark-only
> palette as decided, translation placement, phase scoping), the spec wins.

Make Switchboard a messenger with one main thread and a "crew" around it. The Orchestrator chat becomes home. Sub-agents show up as contacts with status rings. Everything that needs you lands in one Inbox of tappable cards. Raw audit logs sit behind a "Show raw log" toggle, under a plain-language timeline. That is the pattern the strongest 2025–2026 agent products have converged on (Linear's agent sessions, GitHub's Copilot "mission control", Cursor 3's Agents Window, Codex's "Needs input" status, Jules' plan-then-feed), and it maps directly onto Instagram/Messenger habits your thumbs already know.

## TL;DR

- **Restructure around three surfaces, not six tabs:** **Chat** (Orchestrator thread + live "crew" row of agents), **Inbox** (one triage list merging Inbox + Questions + failures + ready-to-review, with Queue as an "Up next" section of Agents), and **Agents** (live runs + queue). New task becomes a "+" sheet/composer action, Personas move into Settings, and mobile gets a 4-item bottom tab bar (Chat · Inbox · Agents · Settings) with an attention badge on Inbox.
- **Put a translation layer between events and pixels:** map every raw event (`Bash: sed -n…`, `permission.auto_allowed`, `run.runtime.rate_limit`, `Write: /Users/...`) to a plain-English step, and group consecutive tool calls into one collapsible line ("Read 6 files · ran 3 commands"), as GitHub's January 2026 repository Agents tab does ("Similar tool calls are grouped together, reducing noise and making the flow more clear"). Lead each run with a status sentence + plan checklist + file-change summary, and hide the audit log behind "Show raw log." Use a small fixed status vocabulary modeled on Linear's six agent-session states.
- **Ship quick wins first:** design tokens + copy pass + 44px targets + safe areas + bottom tab bar (week 1), then the activity translator and merged Inbox (weeks 2–3), then the chat crew row and inline approval cards, then the tabbed Settings. Add only four small libraries (Radix primitives, vaul, sonner, cmdk); all four list React 19 support.

## Key Findings: What the Reference Products Actually Do

### Grok (xAI): calm canvas, outcome-labeled modes, collapsed thinking
- **Near-empty home, focus on the composer.** AI UX Playground's "Grok Interface Design: Composer UX Analysis" teardown (June 2026) describes Grok as favoring "time-to-first-query on a nearly empty canvas with no feed or onboarding carousel." The composer is a calm pill with a "+" for scope/attachments and the mode picker on the right.
- **Modes are named for outcomes, not models.** grok.com's own page payload lists Auto ("Chooses Fast or Expert"), Fast ("Quick responses"), Expert ("Thinks hard"), and Heavy ("Team of Experts"), with Fast as default. The teardown's verdict: "outcome labels with model version in subtext. Capabilities without jargon." Lesson for Switchboard: say "Builder", "Reviewer", "Planner" with a one-line outcome description, and push `claude-a`/`codex-a` to subtext.
- **Reasoning is collapsed by default.** xAI's Grok 3 announcement shows a collapsed header, "Thought for 6 seconds", captioned "Click to read my mind", which expands to the full reasoning. DeepSearch was presented as the first "Grok Agent." This is exactly the progressive-disclosure pattern Switchboard's run log needs.
- **Sidebar = history + sections.** A new web sidebar rolled out in June 2025, with sections for Tasks, Files and Images to follow later. The mobile app added "swipe to get to conversation history" and long-press to pin conversations (per release notes mirrored on an APK site; treat as secondary). Tasks/Automations show a run history and deliver results via notifications or email.
- **Caveat:** xAI doesn't document its consumer UI. The artifacts-style side panel ("Show Content in Sidebar") was reportedly removed in March 2026 according to a browser-extension author. That claim is unverified, but it suggests Grok keeps the chat column dominant. Copy the *feel* (near-black, pill composer, few borders, collapsed internals), not a specific layout.

### Agent dashboards: how they show N agents and "needs you"
- **Linear (the best model for status vocabulary).** Agent sessions have exactly six user-visible states: `pending`, `active`, `error`, `awaitingInput`, `complete`, `stale`. Linear derives them automatically from the last emitted activity. Agents emit *semantic* activities ("thoughts, tool calls, prompts for clarification, final responses, or errors") rather than raw logs, and must acknowledge within 10 seconds or get marked unresponsive. Linear's Agent Interaction Guidelines add principles Switchboard should adopt verbatim: provide instant feedback, "be clear and transparent about its internal state" ("thinking, waiting for input, executing, or finished working"), respect requests to disengage, and keep a human accountable.
- **GitHub Copilot coding agent.** GitHub's October 28, 2025 changelog introduced a "mission control" that puts session logs "right next to the Overview and Files changed tabs" and supports real-time steering ("Copilot will adapt as soon as its current tool call completes"). Its task view lets you "see task status at a glance and jump in when Copilot needs your input." GitHub Mobile (April 2026) gives Copilot its own tab with a session list filtered by state, native session logs, and "Stop a running session." The JetBrains unified sessions view shows each session's "title, agent type, elapsed time, and status." That is a good minimum row spec for Switchboard's agent cards.
- **Cursor 3.** The Agents Window puts "all your agents… in one sidebar," whether local, cloud, or started from mobile, Slack, GitHub or Linear. Cloud agents "produce demos and screenshots of their work for you to verify." Cursor's web app (June 2025) explicitly supports assigning agents from mobile.
- **Codex (ChatGPT).** The July 2026 changelog added "consistent task terminology, clearer delegated task titles, and a **Needs input** status." August 2026 refined "task list layout, ordering, and pinning." A completed task opens a review panel with a multi-file diff. Codex has also had public bugs where the list said Failed while the detail page said Working (openai/codex #46174). The lesson: derive status from **one** source of truth and render it identically everywhere.
- **Google Jules.** Jules generates a plan first, approved via "approve plan," and auto-approves on a timer if you walk away. It then shows "an activity feed as each step completes," "inline explanations of each change," and "a mini diff preview for each file." Failures surface in the feed "pinpointing the step that failed," plus a red notification dot.
- **Devin.** Devin's 2025 release notes say it updated its session UI "to better highlight key decision points in each session: the Task, the Plan, the PR, and the Summary." Its Detailed View groups actions "under the plan step," and it states confidence (green/yellow/red), and when confidence is yellow or red it "will now wait for user approval before proceeding with its plan." That four-part spine (Task → Plan → Result → Summary) is the right skeleton for Switchboard's Run detail.
- **Claude Code.** The fullscreen TUI collapses consecutive tool calls between assistant messages into one summary line, e.g. "Ran 4 shell commands, Listed 1 directory… Searched for 1 pattern," which expands on click. This is documented by claude-mux (issue #16), a third-party transcript project that replicates it. That project keeps certain items standalone and always visible ("Calls in flight, subagents, todo/plan updates, diffs and questions stay standalone; failures show on the summary"), plus permission-relevant tools. Adopt that exception list as-is.

### Consumer messaging patterns that translate
- **Status row at the top of the inbox.** Instagram Notes "appear at the top of your inbox". They are "short status updates of up to 60 characters" that last "up to 24 hours," and replying "will start a conversation." Messenger puts Notes in "that row of profile bubbles along the top." → Switchboard's **crew row**: one avatar per live agent with a status ring and a ≤60-char "note" ("Writing the failing test"). Tap it to open that agent.
- **Presence.** Messenger's green dot means "active now" and "Active 15m ago" means recently. → Ring colors for Working / Needs you / Done / Stuck, plus "quiet for 12 min" instead of a raw timestamp.
- **Reply buttons, not free text, for decisions.** WhatsApp's interactive messages cap reply buttons at **3** and list messages at **10** options. → Question/approval cards with ≤3 primary choices, plus "Reply…" for anything else.
- **Gestures.** Swipe right to reply (Instagram), double-tap/long-press to react. → Swipe on Inbox items to snooze or mark done, long-press a message to "Ask about this" or copy. Always duplicate gestures with visible buttons.

### Triage UX (Linear Inbox)
- Linear Inbox uses J/K navigation, U for read/unread, and H to snooze, and snoozed items "automatically un-snooze" on new activity. Triage uses 1 = accept, 2 = decline, 3 = duplicate, H = snooze. Copy this for desktop keyboard flow, and map it to swipe actions on mobile.

### Writing guidelines
- **Shopify Polaris:** "Explain what's wrong and what the merchant needs to do." Also: "Avoid error jargon like 'invalid'," "Don't use internal language in error messages," and use actionable verbs ("do x," not "you can x"). Keep it lean: "Find the shortest, clearest way to give merchants only the info they need to take action."
- **Mailchimp:** content should be "Clear, Useful, Friendly, Appropriate." The voice is "Human, Familiar, Friendly, Straightforward." Use active voice and contractions, and "If you need to use a technical term, briefly define it."
- **Apple HIG:** "a button needs a hit region of at least 44x44 pt."

## Recommended Information Architecture

### Top-level sections (from 6 to 4)

| Today | New home | Why |
|---|---|---|
| Chat | **Chat** (default landing) | The Orchestrator is the main relationship, Grok-style |
| Inbox + Questions | **Inbox** | One list of "things that need you", like Linear Inbox and Codex "Needs input" |
| Inbox › Agents column + Queue | **Agents** (sections: Needs you · Working · Up next · Done) | Copilot/Cursor-style single agent list; queue is just "not started yet" |
| New task | "+" button (composer, FAB, ⌘K) → sheet | Creation is an action, not a place |
| Personas | Settings › Agents & personas (plus a picker inside New task) | Rarely edited, often *selected* |
| Settings | **Settings** (tabbed / drill-down) | See below |
| "live" indicator | Connection dot in header; banner only when disconnected | Don't spend chrome on the happy path |

### Mobile (phone-first PWA)
- **Bottom tab bar:** Chat · Inbox (badge = count of Needs-you items) · Agents (small pulsing dot if anything is working) · Settings. 4 items, icons + labels, 49–56px tall plus `env(safe-area-inset-bottom)`.
- **Crew row** pinned under the Chat header: horizontally scrolling avatars with status rings. Agents needing you sort first.
- **Run detail** opens as a full-screen push (back chevron, swipe-back). Secondary panels (Setup, Files) open as **vaul bottom sheets**, not side columns.
- **New task:** "+" in the composer or a FAB on Agents opens a sheet with snap points (half → full).

### Desktop (≥1024px)
- **Three panes:** left rail (the same 4 sections, plus the conversation list if you add multiple threads later) · center Chat · right **Crew panel** (agent cards, collapsible to icons). This keeps today's "watch agents while chatting" layout, but with card grammar unified with mobile.
- ⌘K command palette (cmdk) for everything: "New task…", "Go to run…", "Pause all", "Grant edit access for 1 hour."

## View-by-View Redesign

### 1. Chat (home)
- **Header:** Orchestrator avatar + name + one-line status ("Watching 3 agents · 1 needs you"). Tapping it opens the Orchestrator's setup sheet.
- **Crew row:** each agent gets an avatar (persona initial/emoji + color), a ring (blue spinning = working, amber = needs you, green = done/ready, red = stuck, gray = waiting/queued), a short name, and a ≤60-char note. Generate a **short title** (≤28 chars, e.g. "Fix docs drift") server-side, and keep the long title for detail.
- **Messages:**
  - User messages: filled bubble, right-aligned, accent-tinted surface, 18px radius with a 6px "tail" corner.
  - Orchestrator: *unbubbled* full-width prose (like Grok/ChatGPT/Claude), max ~68ch, 16px/1.55. Long technical replies get a **"TL;DR first" contract**: the Orchestrator's system prompt should open with a 1–2 sentence summary and push detail into collapsible sections ("Details", "Commands I ran").
  - Code chips stay, but monospace at 0.9em on a subtle surface. File paths are shown as basenames with the full path on tap.
  - Group by day ("Today", "Yesterday", "Mon 6 Oct"). Collapse timestamps unless more than 5 minutes have passed since the previous message (Messenger-style).
- **Inline cards (the key pattern):** when an agent needs a decision, the Orchestrator posts a card *in the thread* and the same object appears in Inbox:
  - Question card: agent avatar, the question in plain words, up to 3 reply buttons (WhatsApp limit), plus "Reply…" and "Open run."
  - Approval card: "Builder wants to run `npm publish` — outside its usual permissions." Buttons: Allow once · Allow for 1 hour · Deny.
  - Delivery card: "PR ready: Fix docs drift · 12 files · tests pass", with buttons Review · Merge on GitHub · Ask for changes.
  - Answered cards collapse to one line ("You allowed this · 2:14 PM").
- **Thinking/working indicator:** a three-dot typing bubble within 300ms of send (Linear's "instant feedback"). Then a collapsed "Working… 3 steps" line that expands to grouped steps, finishing as "Worked for 42s."
- **Composer:** pill, auto-grow to 6 lines, "+" (new task, attach, pick persona), send button 44px. Quick-reply chips above it when context allows ("Status of all agents", "Pause everything", "What needs me?").
- **Empty state:** "Hi — what should we work on?" plus 3 starter chips ("Fix a bug in…", "Review open PRs", "What did agents do overnight?").

### 2. Inbox (merged Inbox + Questions)
- **One list, sorted by urgency then age.** Sections: **Needs you** (questions, approvals, stuck runs), **Ready to review** (delivered PRs, finished runs), **Heads up** (failures that auto-retried, rate-limit pauses). "Done" items leave the list. Show them under a "Cleared" filter, Linear-style.
- **Row anatomy:** avatar with ring · bold one-line *what's needed* ("Builder has a question about migrations") · secondary line with task short title + "4 min ago" · trailing primary action button when it's one tap ("Approve").
- **Gestures:** swipe right = primary action (Answer/Review), swipe left = Snooze (1h / tonight / tomorrow). Long-press opens the action menu. Desktop gets J/K, Enter, E (done), H (snooze), with 1/2/3 for card choices, borrowing Linear's keys.
- **Zero state:** "You're all caught up. 3 agents are working — you'll get a notification if one needs you."
- **Push notifications** fire only for Needs-you items and deliveries, never for routine progress.

### 3. Agents (runs + queue)
- **Sections:** Needs you · Working · Up next (queue) · Done today. Filter chips: All / Mine / by repo.
- **Agent card (min spec, after JetBrains):** short title · persona/role ("Builder") · status pill in plain words · one-line current step in natural language ("Writing a failing test") · elapsed ("12 min") · small progress dots if a plan exists (3/5 steps). Drop `build · claude-a · 1s ago` from the card. It goes in detail.
- **Queue reorder on mobile:** replace the up/down arrows with long-press-to-drag on a handle (≥44px), plus a "⋯ → Move to top / Move to bottom / Start now" menu as the accessible fallback. Desktop keeps drag and adds ⌥↑/⌥↓.
- **Bulk:** "Pause all", "Resume all" in the section header overflow.

### 4. Run detail (the biggest change)
Restructure on Devin's spine (Task → Plan → Work → Result):

1. **Status header:** a sentence, not metadata. "Builder is writing a failing test for the docs schema. Started 14 min ago." Under it, a single primary control plus an overflow: [Message] … [Pause] [Stop]. Repo/branch/account go in a muted "Details" disclosure.
2. **Plan checklist** (if the agent emitted one): ✓ Audit docs vs code · ● Write failing test · ○ Fix docs · ○ Open PR. This is your only honest progress indicator. Never show a fake percentage. Show "Step 2 of 4" only when a plan exists, and elapsed time otherwise.
3. **Activity timeline (translated):**
   - Narration lines from the agent ("Audit complete. Now writing the failing test first.") become **first-class bold entries**. They're the human story.
   - Tool calls between narration lines collapse into one grouped row, e.g. "Read 6 files · ran 3 commands · edited 2 files" ▸ (expand shows per-step rows with icons, and those expand again to raw).
   - Always-visible exceptions (from Claude Code's pattern): running steps, errors, questions, permission events that needed a human, subagent spawns, plan updates.
   - System events become small inline "pills": a rate limit shows as "⏸ Paused — claude-a hit its usage limit. Switching to claude-b" or "Resuming at 3:40 PM". Auto-allowed permissions are **hidden** (count them in the raw view only).
   - "Show raw log" toggle at the top restores today's exact audit log, monospace, copyable, for debugging.
4. **Result:** files-changed **summary** first ("208 files changed — mostly generated docs (196), 8 source files, 4 tests"), grouped by top-level folder with +/− counts. Mini-diffs on tap (Jules pattern). The full list sits behind "Show all files."
5. **Steer box becomes the composer:** a normal chat composer at the bottom ("Message Builder…"). One send button, with long-press/overflow offering "Interrupt and send". Interrupt/Stop move to the header. Copilot shows the mental model: input is applied "as soon as its current tool call completes," so label it "Builder will read this after its current step."
6. **Setup card → "How this agent is set up"** sheet: persona, skills, tools, internet access ("Can reach: github.com, pypi.org"), in sentences.

### 5. New task
- Keep the form, but make it a **Linear-style sheet**: large title field ("What should happen?") with the description textarea directly beneath, then a single row of compact property chips: [Repo ▾] [Builder ▾] [Persona ▾]. Mode explanations live in the picker (outcome labels à la Grok: "**Build** — makes the change in its own copy and commits", "**Plan** — investigates and proposes, changes nothing", "**Review** — reads a PR and comments").
- Primary button "Start now", secondary "Add to queue", with Save draft automatic (drafts persist; say "Draft saved").
- **Natural-language path:** typing "start a task to fix the docs drift in switchboard" in Chat makes the Orchestrator reply with a **pre-filled task card** (title, repo, role) and buttons [Start] [Edit] [Queue]. That gives chat and form one object, two entry points.
- Templates later ("Bug fix", "Docs sync", "Dependency bump") as chips in the sheet's empty state.

### 6. Settings (split into tabs; iOS drill-down on mobile)

| Tab | Contains | Friendly framing |
|---|---|---|
| **General** | Access (Tailscale identity), notifications (which events push), appearance | "You're signed in as alex@tailnet via Tailscale." |
| **Connections** | GitHub, Linear | Status cards: "Connected as @alex" / "Not connected — Connect Linear" with the CLI command inside a "Set up manually" disclosure |
| **Repositories** | List → per-repo detail page | Per repo: "Checks before delivery" listed by friendly name ("Lint", "Unit tests — up to 10 min"), raw shell commands under "Advanced" |
| **Agents & accounts** | Personas library; Accounts (claude-a/b, codex-a) | Account card: name, health dot, "2 of 2 running", **usage meter** "72% of weekly limit — resets Mon", "Check now" |
| **Permissions** | Default mode presets + temporary grants | See below |
| **Advanced** | Workflow executor, raw config, diagnostics | Explicitly labeled "You probably don't need this" |

- **Mobile:** Settings root is an iOS-style grouped list (icon, label, right-aligned value/status, chevron). Each tab is a pushed page. Desktop: left sub-nav + content column (Linear/Vercel pattern).
- **Permissions:** replace the role×request-type checkbox grid with **presets** in the vocabulary Claude Code users already know (Manual / Accept edits / Plan / Auto), explained in sentences:
  - "**Ask me first** — agents can read anything, but ask before editing or running commands."
  - "**Edit freely in their own copy** — agents can change files in their worktree; commands still ask." (≈ acceptEdits)
  - "**Look, don't touch** — read-only investigation." (≈ plan)
  - Per-role overrides go in an "Customize by role" disclosure, which keeps today's grid but labels rows "Planner, Builder, Reviewer…" and columns "Read files · Edit files · Run read-only commands · Run any command · Other tools."
  - Temporary grants: "Let **Builder** **run commands** for [1 hour ▾]" → [Grant]. Active grants show as removable chips with countdown ("48 min left").

## Copy Guidelines

**Rules:**
1. Lead with what's happening and what (if anything) you need to do. Polaris: explain what's wrong and what to do.
2. Sentence case, contractions, active voice (Mailchimp).
3. Agents are named by role/persona ("Builder"), and accounts and model IDs are subtext.
4. Relative time ("4 min ago"); absolute on hover/long-press.
5. No internal identifiers in primary text (run ids, event names, absolute paths). Put them in "Details."
6. Never blame the user, and no exclamation marks in errors. Personality is fine in empty states, never in errors (Polaris: errors "are not the place for hyperbole").
7. Status labels come from one fixed vocabulary (below), identical on every surface.

**Status vocabulary (map from Linear's six states + queue):**

| Internal | Label | Ring |
|---|---|---|
| queued | Up next | gray outline |
| pending | Starting… | blue, pulsing |
| active / working | Working | blue, spinning |
| idle (waiting on orchestrator) | Waiting | gray |
| awaitingInput | Needs you | amber |
| error | Stuck | red |
| complete (PR open) | Ready to review | green |
| complete (merged/closed) | Done | green check |
| stale | Quiet for 12 min | dim amber |

**Before → after (using Switchboard's actual strings):**

| Before | After |
|---|---|
| "Docs PR: fix docs drift against the code (schema 11, migration 11...)" | Card: **Fix docs drift** · detail title keeps the full text |
| "working" / "idle" | "Working" / "Waiting for the Orchestrator" |
| "Running a command" | "Running the test suite" (derive from the command; fall back to "Running a command") |
| "build · claude-a · 1s ago" | "Builder · just now" (claude-a under Details) |
| "last output 0 min ago · last tool 0 min ago" | "Active just now" / "Quiet for 12 min" |
| "Bash: sed -n 395,415p docs.py" | "Read lines 395–415 of docs.py" |
| "permission.auto_allowed" | (hidden; raw log only) |
| "run.runtime.rate_limit" | "Paused — claude-a hit its usage limit. Resuming at 3:40 PM." |
| "Write: /Users/.../test_docs_v1_1.py" | "Created test_docs_v1_1.py" |
| "Interrupt and send" | "Send now (interrupts current step)" |
| "Files changed (208)" | "208 files changed — mostly generated docs" |
| "Needs you" / "Failures" | "Needs you" / "Stuck" |
| "Delivered PRs" | "Ready to review" |
| "A builder implements it in its own worktree and commits" | "Makes the change in its own copy of the repo and commits it" |
| "What should the agent do?" | "Describe what you want done — the more context, the better" |
| "Linear integration: off" + CLI command | "Linear isn't connected. Connect it to start tasks from issues." [Connect] · "Set up manually" |
| "egress" | "Internet access" |
| "for 1 hour only" + "Grant" | "Allow for [1 hour ▾]" → "Allow" |
| "usage weekly 72%" | "72% of weekly limit used · resets Mon" |
| "health: ok" | "Healthy" (green dot) / "Can't reach account — Check now" |

## Design System (plain CSS)

**Tokens (start here):**
```css
:root {
  /* surfaces: near-black, layered by lightness not borders */
  --bg: #0b0b0d; --surface-1: #141418; --surface-2: #1c1c22; --surface-3: #26262e;
  --border: rgb(255 255 255 / .08);
  --text: #f2f2f5; --text-2: #a8a8b3; --text-3: #6e6e7a;   /* check text-3 ≥ 4.5:1 for body use */
  --accent: #7c8cff; --accent-bubble: #2a2f5a;
  --working: #5aa9ff; --attention: #ffb547; --success: #4fd18b; --danger: #ff6b6b;
  /* type */
  --font: ui-sans-serif, -apple-system, "SF Pro Text", Inter, system-ui, sans-serif;
  --mono: ui-monospace, "SF Mono", "JetBrains Mono", monospace;
  --fs-xs: 12px; --fs-sm: 14px; --fs-md: 16px; --fs-lg: 20px; --fs-xl: 28px;
  --lh: 1.5;
  /* space (4px grid) */
  --s1: 4px; --s2: 8px; --s3: 12px; --s4: 16px; --s5: 24px; --s6: 32px;
  /* shape + motion */
  --r-sm: 8px; --r-md: 14px; --r-lg: 20px; --r-pill: 999px;
  --ease: cubic-bezier(.2,.8,.2,1); --dur-fast: 120ms; --dur: 220ms;
  --tap: 44px;
  --safe-b: env(safe-area-inset-bottom); --safe-t: env(safe-area-inset-top);
}
@media (prefers-reduced-motion: reduce) { :root { --dur-fast: 0ms; --dur: 0ms; } }
```
- Add `viewport-fit=cover` to the viewport meta, pad the tab bar and composer with `--safe-b`, and use `100dvh` (not `100vh`) for the chat column so the keyboard doesn't break layout.
- Inputs at 16px minimum, to stop iOS zoom-on-focus.
- "Glossy" = subtle: a 1px top highlight (`inset 0 1px 0 rgb(255 255 255 / .06)`) on cards, a `backdrop-filter: blur(20px)` translucent tab bar/header, and *no* heavy gradients. Status rings can use a conic-gradient spin.
- Contrast: body text ≥4.5:1, large text ≥3:1. Never encode status by color alone; pair each ring with an icon/label.

**Component list (hand-rolled unless noted):**
- `AppShell` (rail/tab bar, safe areas), `TabBar`, `Header` with connection dot
- `Avatar` + `StatusRing`, `CrewRow`, `AgentCard`, `StatusPill` (single source: `statusLabel(state)`)
- `MessageBubble` (user), `AssistantMessage` (unbubbled prose + markdown), `DaySeparator`, `TypingIndicator`, `WorkingSummary` (collapsible "Worked for 42s")
- `ActionCard` (variants: question, approval, delivery, task-draft) with ≤3 `ReplyButton`s
- `TimelineEntry` (narration / step group / event pill / error), `RawLogToggle`, `PlanChecklist`, `FileChangeSummary`, `MiniDiff`
- `Composer` (pill, auto-grow, "+" menu, chips)
- `InboxRow` with swipe actions (pointer events + CSS transforms; no lib needed)
- `SettingsList` / `SettingsRow` (iOS grouped), `UsageMeter`, `HealthDot`, `PresetPicker`
- **Libraries worth adding (small, unstyled, React-19-ready per shadcn's compatibility table):**
  - `@radix-ui` primitives: Dialog, DropdownMenu, Tabs, Switch, Tooltip, Popover. Accessibility and focus handling you shouldn't rewrite.
  - `vaul`: bottom sheets with snap points (Run setup, Files, New task). Built on Radix Dialog.
  - `sonner`: toasts for confirmations only ("Task queued", "Undo"), never errors that need action (Polaris advises against toasts for errors).
  - `cmdk`: ⌘K palette.
  - Skip full kits (MUI, Chakra) and Tailwind. Your plain-CSS token file plus these four primitives is enough. One known caveat: radix-ui/primitives issue #2690 reports "Dialog is closed when sonner toast is clicked" (shadcn-ui/ui #3461 describes the same thing). The usual fix is to set `pointer-events:auto` on `[data-sonner-toaster]` and ignore toast clicks in the sheet's `onInteractOutside`, so test sheet+toast combos.

## Phased Implementation

**Phase 0 — Quick wins (2–4 days, no structural change)**
1. Token file + replace hardcoded colors/spacing; near-black palette; 16px body.
2. `statusLabel()` + the status vocabulary everywhere; copy pass using the before/after table.
3. 44px targets, `viewport-fit=cover`, safe-area padding, `100dvh`.
4. Mobile bottom tab bar (Chat · Inbox · Agents · Settings); Personas → Settings; New task → "+" sheet.
5. Short titles for agents (server-side summarizer or first clause truncation).

**Phase 1 — Human activity (1–2 weeks; highest user value)**
1. Backend: an `event → step` translator. It's a pure function per event type returning `{icon, text, kind, hidden}` and is unit-testable, with a fallback to the raw line. Emit agent narration as `kind: narration`.
2. Frontend: grouped timeline, always-visible exceptions, "Show raw log" toggle.
3. Run detail restructure: status sentence, plan checklist, file-change summary, composer-style steer.

**Phase 2 — One Inbox (1 week)**
1. Merge Inbox + Questions into one urgency-sorted list; Queue into Agents › Up next.
2. Swipe actions, snooze, J/K/E/H keys; push only for Needs-you + deliveries; badge on tab.

**Phase 3 — Messenger-grade Chat (1–2 weeks)**
1. Crew row with rings + 60-char notes; desktop Crew panel.
2. Inline `ActionCard`s (question/approval/delivery/task-draft) shared with Inbox.
3. Typing indicator → collapsible "Worked for Xs"; Orchestrator "TL;DR first" prompt contract.

**Phase 4 — Settings split (1 week)**
1. Tabs/drill-down, connection status cards, account usage meters, permission presets + temporary grant chips, Advanced tab for raw config.

**Phase 5 — Power polish**
1. cmdk palette, NL task creation via pre-filled cards, templates, keyboard map sheet ("?").

## Keeping the "Jamming Together" Repurpose Easy

These choices cost nothing now and keep a non-engineering pivot cheap:
- **Domain-neutral core vocabulary.** "Task", "Ready to review", "Changes", "Helper/agent", not "PR", "worktree", "branch" in primary UI. Engineering terms live in subtext/Details, so they can be swapped per workspace type.
- **Event-to-narrative translator as a backend layer.** The same pipeline will narrate non-code tools (docs, research, design) by adding new mappers.
- **Generic `ActionCard` schema** (`kind`, `prompt`, `choices[≤3]`, `freeText`, `resolvedBy`). Questions for a PM or a designer reuse it unchanged, and `resolvedBy` already anticipates multiple humans.
- **Agents-as-contacts model** (avatar, name, note, presence). This extends naturally to *people* in the crew row and to group threads.
- **Thread model with participants**, even if today it's always [you, Orchestrator]. Don't hardcode a single chat.
- **Settings "Repositories" framed as "Workspaces/Sources."** The repo is one source type, so a future "Google Doc" or "Figma file" fits the same list.

## Caveats
- Grok's consumer UI is undocumented by xAI. Mode names and the "Thought for N seconds" pattern are primary-sourced, but details like the pill composer, mobile swipe-to-history and message bubble styling come from teardowns, release-note mirrors and clone projects. The artifact sidebar's reported removal is unverified.
- Claude Code's tool-grouping wording is described by a third-party project that replicates the TUI, not by Anthropic docs.
- Several agent products ship UI changes monthly (Codex, Cursor, Copilot). Copy the patterns (states, grouping, cards), not pixel layouts.
- Progress estimates are only honest when an agent emits a plan. Resist time-remaining guesses, and show elapsed time and step counts instead.

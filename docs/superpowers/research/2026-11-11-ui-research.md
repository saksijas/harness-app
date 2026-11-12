# UI research, 2026-11-11 (the operator's paste)

Committed as pasted on 2026-11-11 (086 T9), with nothing technical removed. Two parts: the research report ("Switchboard Rewrite: A Flat Design System and an Agent Setup That Keeps the UI Consistent"), then the session that chose the Jo look and planned 083. 083 built the look half ([plan](../plans/2026-11-11-083-jo-look-plan.md)); 086 built the behaviour half from sections A2, A3 and A7 ([spec](../specs/2026-11-12-086-operator-ux-design.md)). Where the research's taste differs from Jo (radii, font, accent), Jo won (083 U11, 086 R1).

---



<pasted_content id="feae">
# Switchboard Rewrite: A Flat Design System and an Agent Setup That Keeps the UI Consistent

My recommendation is to keep Switchboard flat in a disciplined way and make the agent setup do the enforcing. Build hierarchy from surface steps, 1px borders and type weight. Treat shadow and blur as a privilege reserved for floating layers. Put the rules in one lean `CLAUDE.md` that imports `AGENTS.md`, plus path-scoped `.claude/rules/` files. Back those with deterministic checks: Stylelint token rules, typecheck, and Playwright screenshot plus axe tests, run from hooks and CI. Do not rely on a growing pile of prose and subagents. Your current setup is better than most solo projects. The E2E-first `AGENTS.md`, the axe checks and the WCAG contrast test are exactly the kind of deterministic guardrails the evidence favours. What's missing is the thin connective layer: a design doc, path rules, two or three agents, and hooks.

## TL;DR

- **Design:** Use "flat with signifiers", Linear's 2026 direction. Its two rules are "don't compete for attention you haven't earned" and "structure should be felt not seen". Buttons must look like buttons: filled or bordered, with hover, pressed and focus states. Depth goes only on sheets, dialogs, popovers, toasts and drag. Remove the inset top highlight, cut radii to 6/10, and keep your status-colour system.
- **Agent setup:** Write a ~60-line `CLAUDE.md` that starts with `@AGENTS.md`. Add path-scoped rules (`web-ui/**` for UI/CSS, `**/*.rs` for Rust) and one `switchboard-ui` skill that is the single source for both Claude Code and Codex. Add two subagents, a read-only UI reviewer and a Python→Rust parity checker. Add one PostToolUse hook that runs Stylelint and typecheck on edited files. Deterministic checks beat instructions, and Anthropic's own docs say CLAUDE.md is "context, not enforced configuration".
- **Rust:** Use axum 0.8 + utoipa/utoipa-axum, which generates OpenAPI 3.1 into your existing openapi-typescript pipeline. Stream agent output over SSE, embed the SPA with rust-embed, and stay a PWA. Port behind the existing OpenAPI spec and committed E2E artifacts as the parity contract. Redesign the UI on purpose; do not redesign backend behaviour.

---

## Key Findings

1. **Pure flat design has a measured cost, and the best dev tools compensate for it.** Kate Moran's September 3, 2017 NN/g eyetracking study had 71 participants across 9 sites. NN/g reports that "on average participants spent 22% more time (i.e., slower task performance) looking at the pages with weak signifiers", with 25% more fixations than strong-signifier versions. The study was between-subjects and measured findability time, not errors. NN/g's conclusion is not "add skeuomorphism" but "differentiate clickable from non-clickable". Linear, Vercel and GitHub do this with filled or bordered buttons, consistent hover and focus states, and type hierarchy.
2. **Developer tools mostly ignored Liquid Glass.** Apple introduced it at WWDC on June 9, 2025. By iOS 26 developer beta 3, according to TechRepublic, Apple had "increased contrast and reduced transparency" in Notifications and other system apps after complaints that the original look was "too flashy" and difficult to read. Linear's March 12, 2026 refresh moved the other way. Its changelog says "Navigation sidebars are slightly dimmer, allowing the main content area to stand out" and "Icons across the app have been redrawn and resized". It also brought softer and fewer borders and a warmer less-saturated gray. Some marketing sites claim Linear and others adopted "frosted glass". Linear's own refresh post never mentions glass, so I treat those claims as unreliable.
3. **Claude Code now has the right primitives for your problem**, verified against code.claude.com docs:
   - CLAUDE.md files should stay under 200 lines.
   - `@path` imports nest up to four hops.
   - `.claude/rules/*.md` files whose only honoured frontmatter field is `paths:` load "when Claude reads files matching the pattern, not on every tool use".
   - Hooks are the documented answer when instructions must be guaranteed.
4. **The AGENTS.md story changed in September 2026, and the docs I fetched disagree with themselves.** The Claude Code v2.1.277 changelog (September 18, 2026) says: "in a project with no CLAUDE.md, Claude Code reads AGENTS.md instead; change it under 'Project instructions' in /config". The cached copy of the official memory page I retrieved still says "Claude Code reads CLAUDE.md, not AGENTS.md". Both versions agree on one pattern: a CLAUDE.md whose first line is `@AGENTS.md`. Use that. It works either way and never double-loads.
5. **"AI agents write better Tailwind" is a popular claim with weak evidence.** It rests on blog assertions about training-data volume. Practitioners are split: Jared Palmer and Polar argued for StyleX because free-form class strings let agents drift; Devon Govett countered that Tailwind's default scale is itself a constraint. An HN commenter reports "zero problems getting Claude to generate CSS". Consistency comes from a constrained token vocabulary plus a linter, not from the styling framework. You can get that without rewriting ~259 components.
6. **Phone-first operation has real platform ceilings on iOS.** Installed PWAs get Web Push (iOS 16.4+), Declarative Web Push (18.4+) and badging. iOS web push does not support notification action buttons, silent push, or Time-Sensitive breakthrough. Because Switchboard already speaks Telegram, Telegram inline buttons should carry one-tap approvals. PWA push should be a "needs attention" pointer that deep-links into the inbox.

---

## Part A: Design Research and Direction

### A1. What the best-loved UIs actually do (reusable principles, not vibes)

| Product | Concrete, reusable principle |
|---|---|
| **Linear (2024 + March 2026 refreshes)** | Chrome recedes and content wins: the sidebar is "a few notches dimmer". Themes come from three inputs (base, accent, contrast) instead of 98 variables, generated in LCH so equal lightness looks equally light across hues. The 2026 pass reduced icon count and size and dropped coloured icon backgrounds. Borders were softened and thinned out because separators "had quietly proliferated". The team built the colour tool with Claude Code inside a dev toolbar and flag-toggled old vs. new UI to compare regressions. |
| **Vercel (Geist + Web Interface Guidelines)** | Hit target ≥24px, 44px on mobile. Mobile `<input>` font ≥16px (prevents iOS zoom). Loading indicators get a 150–300ms show-delay and a 300–500ms minimum visible time. `overscroll-behavior: contain` in drawers. Confirm destructive actions or offer Undo. "Deep-link everything." No dead ends. Design every state: empty, sparse, dense, error. The guidelines ship as an agent skill. |
| **GitHub mission control (Agent HQ)** | One view of all agent sessions across repos, with live session logs, mid-run steering (pause, refine, restart) and a jump straight to the PR. GitHub's own review advice: read the session log for reasoning errors first, then look at "files you didn't expect to see modified". |
| **Conductor / Vibe Kanban / Crystal-style orchestrators** | One worktree per agent, a status list or board, and **diff-first review**. Note the churn: Meta acquired Conductor in November 2026 and Conductor Cloud shuts down November 20. Vibe Kanban's company (Bloop) shut down its cloud, so the project is now community-run. Don't copy any one of these products, because they are not stable. Copy the pattern. |
| **Omnara / Happy (mobile Claude Code clients)** | The praised feature is push → one-tap approve. The complaints are notification reliability: an Omnara Play Store review says it "does not raise actual Android notifications when agents need input", and Happy issue #1383 reports no push when Claude needs permission. **Lesson for Switchboard:** the notification pipeline is the product. Monitor it and test it end to end. |

**Not re-verified this session:** detailed current UIs of Raycast, Stripe, Railway, Zed, Warp, Devin, Factory, Amp, Jules, Cursor's web/mobile agents and Codex cloud. The general patterns are well known: command palettes, monospace transcripts with collapsible tool calls, diff panes, status dots. I did not gather fresh primary sources or user-complaint threads for each, so treat those as background, not findings.

### A2. Agent-harness patterns Switchboard should adopt

- **Inbox first, not dashboard first.** The home or "situation" view should rank by *what blocks on you*: plan gates → questions/permissions → failed checks → review-ready PRs → running → done. Each row carries one primary action.
- **Run status = stage stepper + one live line.** Show Plan → Approve → Build → Check → Review → PR as a compact stepper, plus the single most recent tool call ("running `cargo test` · 41s"). Hide everything else behind a tap.
- **Transcripts: collapse tool calls by default.** Render agent prose as text. Render each tool call as a one-line mono row (icon, tool name, target, duration, status) that expands to output. Group consecutive reads. Auto-scroll only when the user is already at the bottom, and show a "jump to latest" pill otherwise.
- **Plan gate as a document, not a chat bubble.** Show the plan as a readable doc with a sticky bottom action bar: Approve, Request changes, Reject. "Request changes" opens a text sheet. Never put Approve where a scroll-tap can hit it accidentally.
- **Permission/question prompts:** show the exact command or file, and why. Order the buttons "Deny" (secondary), then "Allow once" (primary), with "Always allow" behind a disclosure. A destructive allow gets the danger colour.
- **Diffs:** use a file list with +/− counts, unified diff on phone, split diff on wide screens. Flag files outside the plan's expected set, which is GitHub's own review heuristic.
- **Cost/capacity:** use tabular numerals and show spend per run and per account against a cap as a thin bar. Colour the bar only when it crosses a threshold.

### A3. Mobile/PWA rules (late-2026 platform reality)

- **iOS push works only for Home-Screen-installed apps** (16.4+), and permission must follow a user tap. **Declarative Web Push** (18.4+) avoids two documented failure modes of service-worker-based push. **No notification action buttons on iOS web push**, no silent push, and no Time-Sensitive flag. There is also an open WebKit bug (268797) where tapping a notification sometimes opens the app without navigating to its URL. Design for it: every notification lands on, or one tap from, the "Needs you" inbox.
- **Put actionable approvals in Telegram** (inline keyboard buttons), which you already integrate. Use PWA push as the pointer.
- **Layout:** use a bottom tab bar on phone (max 4–5: Inbox, Runs, New, Activity, More) and a left rail at ≥1024px. Primary actions go in a sticky bottom action bar inside `env(safe-area-inset-bottom)`. Use bottom sheets (vaul) for secondary actions and forms. Pull-to-refresh is optional, because live SSE should make it unnecessary. Instead show an explicit "stale · reconnecting" banner when the stream drops.
- **Haptics:** the Vibration API is unavailable on iOS Safari (my understanding; not re-verified this session). Don't design feedback that depends on it.

### A4. How flat should Switchboard be? (Decision)

**Flat surfaces, explicit signifiers, depth only for things that float.** Concretely:

| Use depth (shadow and/or backdrop) | Do NOT use depth |
|---|---|
| Bottom sheets, dialogs, popovers, menus, command palette, toasts: one shadow token plus scrim | Cards, list rows, panels, buttons, inputs, the app shell |
| Drag-in-progress (lifted item) | Hover states. Use a background step instead |
| Focus: a 2px solid accent ring with 2px offset. It's not "depth", but it's the one loud cue you always keep | Decorative gradients, glows, inset highlights |

Remove the dark-mode inset top highlight. It's a skeuomorphic bevel that contradicts the flat direction and adds noise on every surface. Replace it with the surface step (`bg → surface-1 → surface-2`) plus a 1px `border-subtle` where adjacent surfaces would otherwise merge.

### A5. Proposed principles (7)

1. **Earn attention.** Only the thing that blocks the operator may be loud. Chrome, navigation and metadata recede (Linear's rule).
2. **Every action looks actionable.** Buttons are filled or bordered, links are accent-coloured or underlined, and nothing interactive is plain text (the NN/g fix).
3. **Structure is felt, not seen.** Prefer spacing and surface steps over borders, and borders over shadows.
4. **State is always visible.** Every run, task and connection has an explicit status chip. Stale or offline data says so.
5. **Thumb first, keyboard too.** On touch, primary actions are bottom-anchored and 44px. On desktop, everything is reachable via ⌘K and shortcuts.
6. **One accent, semantic status colours, nothing decorative.** Colour carries meaning, not mood.
7. **Motion explains, never decorates.** Use ≤200ms for UI feedback, ≤300ms for sheets, and nothing at all under reduced motion.

### A6. Token recommendation (and how your current tokens compare)

| Token group | Recommendation | Your current value → verdict |
|---|---|---|
| **Colour model** | Author primitives in OKLCH. Derive tints with `color-mix(in oklch, …)`. Theme with `light-dark()` plus `color-scheme`. All three are now broadly supported (light-dark: Chrome 123, Safari 17.5, Firefox 120). | You already use color-mix tints → **keep**. Move hex primitives to OKLCH for perceptually even steps, as Linear did with LCH. |
| **Neutrals** | 12-step neutral scale (Radix-style roles: 1–2 app bg, 3–5 component bg/hover/active, 6–8 borders, 9–10 solid, 11–12 text). Slight warm or cool tint, low chroma. | bg #0b0b0d, surfaces #141418/#1c1c22/#26262e → **good, near-black not black**. Map them onto named steps. |
| **Accent** | One accent, used for primary buttons, focus, links and selection only. | #8594ff (periwinkle) → **acceptable but generic**. Indigo/violet-on-dark is the default "AI app" palette, and Anthropic's own frontend-design skill calls out purple schemes as a cliché. Consider a less-expected hue (e.g. a cyan-teal or amber). This is a taste call, not a usability defect. |
| **Status** | working (blue), attention (amber), success (green), danger (red), info (neutral-blue). Each gets `fg`, `bg` (tinted surface) and `border`, and is always paired with an icon or label, never colour alone. | Matches → **keep**. |
| **Text** | text-1 (primary), text-2 (secondary), text-3 (tertiary). text-3 must still meet 4.5:1 if it carries information. Only disabled text is exempt. | Your contrast test already enforces AA → **keep the test**. Audit where text-3 is used for timestamps or labels and make sure it's tested on every surface step, not just bg. |
| **Type** | System UI stack + system mono is defensible for an operator tool: fast, native on phone, no FOUT. Scale 12/13/14/16/20/28. Add 13 for dense desktop tables. `font-variant-numeric: tabular-nums` on all numbers, durations, costs and counts. Body line length ≤ 70ch in plan/doc views. | 12/14/16/20/28 → **good**. Add 13 and tabular nums. Mobile inputs must be ≥16px. |
| **Font choice (honest note)** | Anthropic's frontend-design skill bans system fonts and Inter as "AI slop". That advice is aimed at marketing pages and greenfield artifacts. For a dense, phone-first operator tool, the system stack plus a characterful mono (e.g. Geist Mono or JetBrains Mono for transcripts) is the better trade. Put the personality in the mono and in layout, not in body text. | — |
| **Space** | 4/8/12/16/24/32/48 (add 2 for hairline gaps and 48 for section breaks). | **Good**. |
| **Radius** | `radius-sm` 4 (chips, inline code), `radius-md` 6 (buttons, inputs, rows), `radius-lg` 10 (cards, panels), `radius-sheet` 14 (top corners of sheets/dialogs only), pill. | 8/14/pill → **14 is too soft for a dense tool**. Keep 14 for sheets only. |
| **Border** | 1px only. `border-subtle` (separators), `border-default` (inputs, cards when needed), `border-strong` (hover on bordered controls). | Add explicit tiers. |
| **Elevation** | `shadow-overlay` only (one token), plus `scrim`. | Remove the inset highlight. |
| **Motion** | `dur-fast` 120ms (hover/press), `dur-base` 180ms (popover/toast), `dur-sheet` 280ms. Ease-out for entering, ease-in for exiting. Animate only `transform`/`opacity`. Under `prefers-reduced-motion`, set durations to 0 except opacity fades. | You already support reduced motion → **keep**. |
| **Targets** | 44px touch (`pointer: coarse`), 32px desktop controls with hit area ≥24px. | Matches Vercel's guidance → **keep**. |

### A7. Component rules (agent-checkable)

- **Buttons:** three variants only: `primary` (accent fill), `secondary` (surface-2 fill + border), `ghost` (no fill; icon-only or toolbar use only, and never the sole action on a screen). Add `danger` as a modifier. Loading keeps its label and adds a spinner. One primary per view or sheet.
- **Inputs:** surface-1 fill + `border-default`. Focus is the accent ring, never just a border colour change. Labels are always visible and never placeholder-only. Use `autocomplete` and correct `type`/`inputmode`.
- **Rows/cards:** rows are the default and cards are the exception. A row has a status chip on the left, title, one line of metadata in text-2, and an action or chevron on the right. Hover and press change the background only.
- **Status chips:** tinted bg + fg + icon + label, sentence case, no outline-only chips.
- **Sheets/dialogs:** vaul sheet on touch and Radix Dialog on desktop for the same content. Use `shadow-overlay` + scrim, `overscroll-behavior: contain`, and a sticky footer with actions.
- **Toasts (sonner):** confirmations and Undo only. Never deliver questions or approvals via toast, because they must persist in the inbox.
- **Navigation:** tab bar on phone and rail on desktop. Active state uses a fill or indicator plus weight change, never colour alone.
- **Transcript:** prose in body font. Tool calls as collapsible mono rows. Code blocks on surface-1 with a copy button. Never animate streaming text beyond appending.
- **Diff/code:** mono 13px, tabular line numbers, +/− backgrounds as 12–16% status tints, horizontal scroll inside the block (never the page).
- **Timeline/stepper:** completed = success icon, current = working with an animated dot (static under reduced motion), blocked = attention.
- **Tables/lists:** virtualise beyond ~100 rows (TanStack Virtual). Numbers right-aligned in tabular nums. Skeletons only for initial load, using the show-delay and min-duration rule.
- **Empty/error states:** each says what happened and offers one next action ("No runs yet → New task"). Errors show the cause plus Retry and keep the user's input.

**Do / Don't (for the skill checklist):**
- Do use tokens for every colour, space, radius and duration. Don't use raw hex, raw px outside the tokens file, or `!important`.
- Do add a visible focus ring to every interactive element. Don't use `outline: none` without a replacement.
- Do use `<button>` for actions and `<a>` for navigation. Don't use `div onClick`.
- Do pair colour with an icon or text. Don't encode status by colour alone.
- Don't add shadows to in-flow elements, gradients, glassmorphism, or new accent colours.

### A8. Styling architecture: stay with plain CSS + tokens (with two changes)

**Recommendation: don't migrate to Tailwind v4, StyleX or Panda for the rewrite.** You have ~259 components on hand-written CSS custom properties, a contrast test bound to those tokens, and a solo maintenance budget. The real failure mode with AI agents is value drift: `padding: 18px` here, `1.2rem` there. That's a lint problem, and a linter fixes it cheaper than a migration. The StyleX debate confirms the point: even its advocates frame the win as typed tokens catching off-system values, which Stylelint's `declaration-strict-value` also gives you for colours, spacing and radii.

Two changes I would make:
1. **Split `styles.css` into co-located files under cascade layers:** `@layer reset, tokens, base, primitives, patterns, features, utilities;`. Use one CSS file per primitive or pattern. Large single files are what agents edit worst, because they must read a lot to change a little. CSS Modules (`*.module.css`, native in Vite) are a reasonable alternative if you want collision safety. The layering matters more than the scoping.
2. **Make tokens a generated artifact from one source.** DTCG format reached its first stable version (2025.10) on October 28, 2025. Terrazzo is the tool with full 2025.10 support including resolvers (light/dark as modifiers). Style Dictionary's own docs say 2025.10 support is still in progress in v5. Generate `tokens.css` plus a TS map from `tokens.json`. Honestly, for a solo dev a hand-written `tokens.css` that is lint-protected is fine. Adopt DTCG/Terrazzo only if you want the token values importable into Figma or tests.

**Component layer:** keep Radix Dialog, cmdk, vaul and sonner. Don't adopt shadcn/ui or Radix Themes wholesale. shadcn assumes Tailwind, and Radix Themes brings its own visual opinions you would fight. For new form primitives (select, combobox, switch, tooltip), use one headless library consistently. Radix Primitives, which you already use, is the lowest-friction choice; React Aria Components is stronger on accessibility but adds a second paradigm.

**Gallery and visual regression:** skip Storybook. Add a `/_dev/gallery` route that renders every primitive and pattern in every state, in both themes. Snapshot it with Playwright `toHaveScreenshot()` at phone (390×844) and desktop (1280×800) widths and run axe on the same page. That gives agents one URL to screenshot and gives CI one place to catch regressions. Linear's refresh relied on the same idea, a flag-toggle comparing old vs. new rendering.

---

## Part B: Claude Code and Codex Setup

### B1. Instruction files: what loads when (verified against code.claude.com memory docs)

- **Locations:** managed policy → `~/.claude/CLAUDE.md` → `./CLAUDE.md` or `./.claude/CLAUDE.md` → `./CLAUDE.local.md` (gitignored). Files above the working directory load in full at launch. Subdirectory CLAUDE.md files load on demand when Claude reads files there.
- **Size:** "target under 200 lines per CLAUDE.md file". Imports help organisation but **do not reduce context**, because imported files load at launch. Imports recurse up to four hops.
- **Delivery:** CLAUDE.md "is delivered as a user message after the system prompt", with "no guarantee of strict compliance". For must-happen behaviour, the docs say to "write it as a hook instead".
- **HTML comments** (`<!-- -->`) are stripped before injection, so you can leave maintainer notes for free.
- **Worktree gotchas (relevant to you):** a gitignored `CLAUDE.local.md` "only exists in the worktree where you created it". Import a file from `~` instead to share personal notes. Auto memory is shared across all worktrees of a repo. Path-scoped rules for a sibling worktree load only if you start Claude in that worktree or `/cd` there.
- **Compaction:** the root CLAUDE.md is re-read after `/compact`. Nested files reload only when their directory is touched again.
- **AGENTS.md coexistence:** use a `CLAUDE.md` whose first line is `@AGENTS.md`. This works whether or not your Claude Code version reads AGENTS.md natively (v2.1.277+ does so only when no CLAUDE.md exists). EdgeX's coverage of 2.1.277 notes that "any AGENTS.md already imported through CLAUDE.md is skipped, so nothing loads twice." Avoid "please read AGENTS.md" prose, because then Claude only sees it if it decides to open it.
- **Codex:** reads `~/.codex/AGENTS.md` (or `AGENTS.override.md`), then one file per directory from the repo root down to the cwd (override → AGENTS.md → fallback names). Later files win. Nested `web-ui/AGENTS.md` and `server/AGENTS.md` are the Codex equivalent of path rules. Codex repo skills live in `.agents/skills` and use progressive disclosure.

### B2. Path-scoped rules

`paths:` is the only frontmatter field Claude Code reads from a rule. Other fields are silently ignored, and unparseable YAML makes the rule load everywhere. Rules trigger when Claude *reads* a matching file. Recommended set:

```
.claude/rules/
  ui.md            paths: ["web-ui/src/**/*.{ts,tsx}"]
  css-tokens.md    paths: ["web-ui/src/**/*.css"]
  accessibility.md paths: ["web-ui/src/**/*.tsx"]
  rust.md          paths: ["server/**/*.rs"]
  parity.md        paths: ["server/src/api/**", "openapi/**"]
  testing.md       paths: ["**/*.spec.ts", "**/tests/**"]
```

Keep each rule file ≤40 lines. Rules state constraints. Procedures and long references go in the skill.

### B3. Subagents: what's worth it for a solo dev

Current frontmatter: `name`, `description` (drives delegation), `tools`/`disallowedTools`, `model`, `permissionMode`, `maxTurns`, `skills` (full content preloaded), `mcpServers`, `hooks`, `memory`, `background`, `effort`, `isolation: worktree`, `color`, `initialPrompt`. Several gotchas, from practitioner write-ups cross-checked against each other:
- If the main session runs in `acceptEdits`/`auto`/`bypassPermissions`, the subagent inherits that mode and ignores its own `permissionMode`.
- Plugin-supplied subagents ignore `hooks`, `mcpServers` and `permissionMode`.
- Files edited on disk need a session restart, while `/agents` edits are live.
- Duplicate names in one scope are silently dropped.
- `isolation: worktree` branches from the default branch, not your current HEAD.

Each subagent pays for its own context (system prompt + CLAUDE.md hierarchy + preloaded skills) and returns only a summary.

| Agent | Verdict |
|---|---|
| **ui-reviewer** (read-only: Read/Grep/Glob/Bash for `git diff` + Playwright screenshot script; preloads `switchboard-ui`) | **Worth it.** Its fresh context makes it a better critic than the session that wrote the code, and read-only tools keep it safe. |
| **parity-checker** (compares Python behaviour vs the Rust port against the OpenAPI spec and E2E artifacts) | **Worth it during the port**, delete after. |
| **a11y-auditor** | **Overkill.** Your axe E2E and contrast test already do this deterministically. Fold a short a11y checklist into ui-reviewer. |
| **visual-qa** | **Overkill as a separate agent.** Make it a skill script (`scripts/shoot.sh`) that ui-reviewer calls. |
| **rust-reviewer** | **Marginal.** `cargo clippy -D warnings` + tests in a hook catch more, more reliably. Add it later only if you see recurring design-level mistakes. |

### B4. Skills

Custom slash commands have merged into skills. `.claude/commands/x.md` and `.claude/skills/x/SKILL.md` both create `/x`, and the skill wins on collision. Only names and descriptions sit in context; the body loads on invoke or match. Skills follow the open Agent Skills format, which Codex also reads from `.agents/skills/`. One practitioner source reports that Claude Code does not read `.agents/` folders, so keep the canonical copy in `.agents/skills/` and **symlink** `.claude/skills/switchboard-ui → ../../.agents/skills/switchboard-ui`. Verify the symlink resolves in both tools (I could not confirm symlinked skill dirs against official docs). This replaces your current manual mirroring of `delivery-ledger`.

**Third-party design skills, honestly assessed:**
- **Anthropic `frontend-design`:** good at breaking generic output, but it pushes a "BOLD aesthetic direction", bans system fonts and Inter, and aims at distinctive one-off artifacts. That conflicts with a calm, consistent operator tool. Don't enable it for this repo. Borrow its "name the anti-patterns" technique in your own skill.
- **Vercel `web-design-guidelines`:** a review-only skill that fetches the current guideline file before each review and prints `file:line` findings. **Worth using** as a second pass. It complements your own rules and doesn't impose an aesthetic.
- **superpowers:** keep it for process (plans, TDD, review). It doesn't encode your design system, which is the gap the `switchboard-ui` skill fills.

### B5. Hooks and enforcement hierarchy

Enforcement strength, strongest first:
1. **Tests in CI**: Playwright screenshots, axe, the contrast test, cargo test.
2. **Lint and typecheck**: Stylelint token rules, `tsc --noEmit`, clippy.
3. **Hooks** that run (2) the moment an agent edits a file.
4. **Rules and skills**: prose.

PostToolUse can't undo an edit. But exit code 2 sends stderr back to Claude so it fixes the problem in the same turn. Exit 1 is a non-blocking error and blocks nothing. A Stop hook running the touched package's fast tests is useful but costs time every turn. Use it only if failures keep slipping through.

### B6. Settings, MCP, worktrees

- `.claude/settings.json` (committed): hooks, permissions allow/deny (deny `Read(./.env*)`, `Bash(git push --force*)`), enabled plugins. `.claude/settings.local.json` (gitignored) holds personal toggles. Move `superpowers` enablement to the committed file if you want every worktree to get it.
- **MCP:** a Playwright MCP is the one that matters for UI work, because it gives the agent eyes. A docs server such as Context7 is optional. Figma MCP only matters if you design in Figma, and the shadcn MCP doesn't apply since you're not on shadcn. *I did not verify current installation commands for these servers this session.*
- **Worktrees:** your existing many-worktree flow fits Claude Code's `--worktree` sessions and subagent `isolation: worktree`. Remember that `CLAUDE.local.md` is per-worktree and auto memory is shared.

### B7. Getting non-generic, consistent UI from agents (failure modes → fixes)

| Failure mode | Fix |
|---|---|
| Instruction bloat → rules ignored | CLAUDE.md under 200 lines, so ~60 is plenty. Path rules and skills hold the rest. |
| Conflicting files (CLAUDE.md vs AGENTS.md vs rules) | One source per fact. AGENTS.md holds the shared rules; CLAUDE.md is `@AGENTS.md` + Claude-only extras. Use the `InstructionsLoaded` hook or `/memory` to see what actually loaded. |
| Stale design docs | `docs/design/tokens.md` is **generated** from `tokens.css`/`tokens.json`, never hand-edited. |
| Agent can't see its output | The skill tells the agent to run `scripts/shoot.sh <route>` and compare against `docs/design/screenshots/` golden images before claiming done. |
| "Generic AI look" drift | A banned list in the skill (gradients, glass, new accents, shadows on in-flow elements, emoji icons) plus Stylelint for anything that's mechanically checkable. |
| No reference to imitate | 3–5 golden components (Button, Row, StatusChip, Sheet, TranscriptToolCall) named in the skill as "copy these patterns". |

### B8. Recommended repository structure

```
switchboard/
├── AGENTS.md                      # Shared rules for Codex + Claude: testing philosophy, worktree fencing, review checklist (existing, trimmed)
├── CLAUDE.md                      # "@AGENTS.md" + Claude-only notes (hooks, subagents, skills to use)
├── .agents/skills/                # Canonical cross-tool skills
│   ├── switchboard-ui/            # Design-system skill (SKILL.md + reference/ + scripts/)
│   └── delivery-ledger/           # Existing skill, now single-sourced
├── .claude/
│   ├── settings.json              # Hooks, permissions, plugins (committed)
│   ├── settings.local.json        # Personal toggles (gitignored)
│   ├── hooks/after-edit.sh        # Stylelint/tsc/rustfmt+clippy on the edited file
│   ├── skills/ -> symlinks into .agents/skills/
│   ├── rules/                     # ui.md, css-tokens.md, accessibility.md, rust.md, parity.md, testing.md
│   └── agents/
│       ├── ui-reviewer.md         # Read-only design/a11y review of diffs + screenshots
│       └── parity-checker.md      # Python→Rust behaviour parity (delete after port)
├── docs/
│   ├── design/
│   │   ├── DESIGN.md              # Principles, flatness decision, do/don't (≤150 lines)
│   │   ├── tokens.md              # GENERATED token table
│   │   ├── components.md          # Inventory: primitive → variants → states → golden file
│   │   ├── patterns.md            # Inbox, plan gate, transcript, diff, stepper, sheets
│   │   └── screenshots/           # Golden PNGs per route/state/theme/viewport
│   └── superpowers/               # Existing specs/plans/process
├── openapi/openapi.json           # Contract: generated by Rust (utoipa), consumed by web-ui
├── server/                        # Rust (axum) workspace
│   ├── AGENTS.md                  # Codex-facing Rust rules (nested)
│   └── src/{api,domain,store,stream,embed}.rs …
└── web-ui/
    ├── AGENTS.md                  # Codex-facing UI rules (nested); mirrors .claude/rules/ui.md essentials
    ├── stylelint.config.mjs       # Token enforcement
    └── src/
        ├── styles/{layers.css,tokens.css,reset.css,base.css}
        ├── primitives/            # Button, Input, Chip, Sheet, Dialog, Tabs, Tooltip (+ .css each)
        ├── patterns/              # Row, Stepper, Transcript, ToolCall, DiffView, EmptyState, ActionBar
        ├── features/              # tasks/, runs/, approvals/, prs/, accounts/, settings/, palette/
        ├── routes/                # Route modules + /_dev/gallery
        └── api/                   # Generated openapi-typescript types + openapi-fetch client
```

**Lean `CLAUDE.md`:**
```markdown
@AGENTS.md

## Claude Code specifics
- UI work: invoke the `switchboard-ui` skill before editing web-ui/. Done = gallery screenshot matches + `pnpm -C web-ui test:e2e --grep @ui` passes.
- After any UI change, delegate a review to the `ui-reviewer` subagent.
- Backend port: behaviour must match Python. When unsure, ask `parity-checker`; never "improve" an endpoint's semantics.
- Hooks lint every edited file; fix what they report before moving on.
<!-- Keep this file < 60 lines. Detail belongs in .claude/rules/ or skills. -->
```

**`.claude/rules/css-tokens.md`:**
```markdown
---
paths:
  - "web-ui/src/**/*.css"
---
# CSS token rules
- Only `styles/tokens.css` may contain raw colours, px lengths or durations. Everywhere else use `var(--…)`.
- Allowed layers: reset, tokens, base, primitives, patterns, features, utilities. New CSS goes in the component's own file inside the matching layer.
- No box-shadow except `var(--shadow-overlay)` on sheets, dialogs, popovers, menus, toasts.
- No gradients, backdrop-filter, or new accent colours. Status colour = `--status-*-{fg,bg,border}`.
- Radius: `--radius-sm|md|lg|sheet|pill` only.
- Every interactive selector needs :hover, :active and :focus-visible states.
```

**`.claude/agents/ui-reviewer.md`:**
```markdown
---
name: ui-reviewer
description: Use after any change under web-ui/ to review the diff against Switchboard's design system, accessibility and mobile rules. Read-only; returns a pass/fail list with file:line.
tools: Read, Grep, Glob, Bash
model: sonnet
skills: [switchboard-ui]
color: purple
---
You review UI diffs. You never edit files.
1. Run `git diff --name-only origin/main...` and read the changed web-ui files.
2. Run `.agents/skills/switchboard-ui/scripts/shoot.sh` for affected routes (phone + desktop, both themes).
3. Check against the skill checklist: tokens only, signifiers, focus rings, 44px touch targets, status = colour+icon+label, states (empty/loading/error), one primary action, no shadows on in-flow elements.
4. Output: BLOCKERS / SHOULD-FIX / NITS, each with file:line and the rule violated. No praise.
```

**`.agents/skills/switchboard-ui/SKILL.md`:**
```markdown
---
name: switchboard-ui
description: Switchboard's flat design system. Use when creating or changing any React component, CSS, route or screen in web-ui/, or when reviewing UI.
---
# Switchboard UI
Read docs/design/DESIGN.md (principles) and docs/design/tokens.md (generated) first.
## Golden examples — copy these patterns
primitives/Button.tsx · patterns/Row.tsx · primitives/Chip.tsx · primitives/Sheet.tsx · patterns/ToolCall.tsx
## Workflow
1. Find the closest existing primitive/pattern; extend it, don't fork it.
2. Add or update the component's states in routes/_dev/gallery.
3. Run scripts/shoot.sh <route>; compare with docs/design/screenshots/.
4. Run `pnpm -C web-ui lint:css && pnpm -C web-ui typecheck`.
## Checklist (all must pass)
- [ ] Tokens only (no raw hex/px/ms) · [ ] one primary action per view
- [ ] hover/active/focus-visible on every control · [ ] 44px targets on coarse pointers
- [ ] status = colour + icon + label · [ ] empty/loading/error states exist
- [ ] works at 390px wide with safe areas · [ ] reduced-motion respected
## Banned
Gradients, glass/backdrop blur, shadows on in-flow elements, new accent hues, emoji as icons, placeholder-only labels, div-as-button.
```

**Hook (`.claude/settings.json` excerpt):**
```json
{
  "hooks": {
    "PostToolUse": [
      { "matcher": "Edit|Write",
        "hooks": [{ "type": "command", "command": "\"$CLAUDE_PROJECT_DIR\"/.claude/hooks/after-edit.sh", "timeout": 60 }] }
    ]
  }
}
```
```bash
#!/usr/bin/env bash
# .claude/hooks/after-edit.sh — lint the file just edited; exit 2 feeds errors back to Claude
f=$(jq -r '.tool_input.file_path // empty'); [ -z "$f" ] && exit 0
case "$f" in
  *web-ui/*.css)        out=$(npx --prefix web-ui stylelint "$f" 2>&1) || { echo "$out" >&2; exit 2; } ;;
  *web-ui/*.ts|*web-ui/*.tsx) out=$(npx --prefix web-ui tsc -p web-ui --noEmit 2>&1 | head -40); [ -n "$out" ] && { echo "$out" >&2; exit 2; } ;;
  *.rs)                 rustfmt --edition 2021 "$f" >/dev/null 2>&1; out=$(cargo clippy -q --manifest-path server/Cargo.toml -- -D warnings 2>&1 | head -40); [ -n "$out" ] && { echo "$out" >&2; exit 2; } ;;
esac
exit 0
```
Pair it with Stylelint using `stylelint-declaration-strict-value` on `/color$/`, `background`, `border-color`, `fill`, `/^(margin|padding|gap)/` and `border-radius`, ignoring `var(--*)`, `0`, `inherit`, `currentColor`, `transparent`, with `tokens.css` excluded.

### B9. Adoption order

**This week:**
- Write `CLAUDE.md` (`@AGENTS.md` + 5 lines) and `docs/design/DESIGN.md` (principles + flatness decision).
- Add Stylelint token rules and the after-edit hook.
- Remove the inset highlight and add the radius tiers.
- Single-source skills via `.agents/skills` + symlinks.

**Next 2 weeks:**
- Add the `switchboard-ui` skill, `/_dev/gallery`, Playwright screenshot baselines, the `ui-reviewer` subagent, and `.claude/rules/{ui,css-tokens,rust,parity}.md`.

**During the port:**
- Add the `parity-checker` and nested `server/AGENTS.md` + `web-ui/AGENTS.md` for Codex.

**Later, only if pain appears:**
- DTCG/Terrazzo token source, a Stop hook for touched tests, the rust-reviewer agent.

---

## Part C: Rust + React Rewrite (UI-relevant decisions)

- **Stack:**
  - **Server:** axum 0.8.x (0.8.9 released April 14, 2026; 0.9 is in development on main).
  - **OpenAPI:** **utoipa 5.5.0** (May 4, 2026) + **utoipa-axum 0.3.0**. Both emit OpenAPI 3.1, and `OpenApiRouter::new().routes(routes!(handler)).split_for_parts()` registers routes and spec together. Prefer it over **aide**, whose latest stable is 0.15.1 (August 2025) with 0.16 still in alpha, and which has roughly 2.4M all-time downloads vs utoipa's ~40.8M.
  - **Database:** SQLite via sqlx or rusqlite. Either is fine; sqlx's compile-time-checked queries suit agent-written code.
- **Keep openapi-typescript + openapi-fetch.** Have CI regenerate `openapi.json` from the Rust binary and fail on an uncommitted diff. ts-rs/specta/typeshare add a second contract mechanism you don't need. rspc couples you to a non-REST protocol and would break Telegram/Linear integrations that speak HTTP.
- **Streaming: SSE, not WebSockets.** axum ships `axum::response::sse::{Sse, Event, KeepAlive}`, with a 15-second default keep-alive. Agent output is server→client. Approvals, cancels and answers are ordinary POSTs that stay in the OpenAPI contract and work identically from Telegram. Document streams as `text/event-stream` responses; neither utoipa nor aide models SSE richly. Use `Last-Event-ID` resumption so the phone recovers after backgrounding.
- **Embed the SPA:** rust-embed (8.12.0 on docs.rs; crates.io shows 8.13.0) has an `axum-ex` feature and an official `axum-spa` example with an `index.html` fallback. You get one binary that is trivially deployable.
- **Tauri? Not now.** Tauri 2 has had stable iOS/Android since October 2024 (latest v2.12.3, October 10, 2026), but its own release post warns not all plugins support mobile. Native push with action buttons is the only capability you'd gain. Telegram already delivers that, and a second shell doubles your release surface. Revisit only if iOS web-push reliability becomes the bottleneck.
- **Rewrite risk: port incrementally (strangler), not big-bang.** Put the Rust server in front, proxy unported routes to Python, and move endpoint groups one at a time. The parity contract is the existing OpenAPI spec (shape) plus committed E2E artifacts (behaviour). Every ported group must pass the unchanged Python-era E2E suite before Python's handler is deleted.
- **Encode "port, don't redesign" in rules:** `.claude/rules/parity.md` (paths: `server/src/api/**`, `openapi/**`) states:
  - Do not change status codes, field names, ordering, defaults or error shapes.
  - Any intentional change needs a `docs/superpowers/followups/` entry and a spec diff approved at the plan gate.
  - Keep UI redesign PRs separate from port PRs. They must never share a PR.

---

## Caveats

- **Version-sensitive Claude Code facts.** The official memory page I fetched predates the AGENTS.md change that many sources date to v2.1.277 (September 18, 2026). I did not verify subagent field behaviours (inheritance of permission modes, worktree branching base, concurrency limits) against the official sub-agents page this session; they come from multiple consistent practitioner write-ups. Run `/memory`, `/agents` and `claude --version` to confirm on your install.
- **Not verified this session:** Codex's subagent and hook formats, current MCP server install commands, symlinked skill directories in both tools, and iOS Vibration API status.
- **Design evidence:**
  - NN/g's flat study measured findability time, not errors or satisfaction, and is from 2017. It's still the best controlled evidence, but it doesn't prove flat UIs fail.
  - Liquid Glass adoption claims by dev tools come mostly from SEO content.
  - "AI writes better Tailwind" is opinion, not measurement.
- **Market churn:** several orchestrators I'd otherwise point to as references (Conductor, Vibe Kanban's original company) changed ownership or shut down services in 2026. Treat their UIs as patterns to learn from, not dependencies.
- **Taste calls flagged as taste:** the accent colour, mono font choice, and the 6/10 radius values are judgement, not research findings. The principles, signifier rules, depth policy, token discipline and enforcement architecture are the evidence-backed parts.
</pasted_content id="feae">



and this is what i got


<pasted_content id="feae">

Here's what I found on the UI, with a recommendation. The 077 fix wave is still running; I'll report that separately when it lands.

Where Switchboard's UI rules live today
- Rules:
  - Tokens: colors, type sizes, spacing and radii sit in one fenced block at the top of switchboard/web-ui/src/styles.css, with dark and light themes.
  - Writing rules: web-ui/src/COPY.md.
  - Missing: there's no written visual-rules doc that tells agents how to build a page.
- Tests enforce the rules:
  - every font size and radius must be a token;
  - every color must live in the token block;
  - text contrast must pass WCAG AA in both themes;
  - only two screen-width breakpoints.

  So any restyle has to go through the tokens. That's good, because it's what keeps it consistent afterwards.

What the other codebases have

┌────────────────┬──────────────────────────────────────┬────────────────────────────────────────────┬────────────────────────┬───────────────────┐
│                │           Platform @jo/ui            │              jo-loans @jo/gui              │      Old Harness       │  Control-center   │
├────────────────┼──────────────────────────────────────┼────────────────────────────────────────────┼────────────────────────┼───────────────────┤
│                │ Most mature: Figma-sourced tokens, 3 │                                            │ Vendored platform's    │                   │
│ Maturity       │  token tiers, spacing-rhythm rules,  │ Strong written rules and a drift test,     │ tokens plus its own    │ A small theme     │
│                │ ~80 components, contrast and drift   │ aimed at forms and settings pages          │ mapping                │ file, no rules    │
│                │ tests                                │                                            │                        │                   │
├────────────────┼──────────────────────────────────────┼────────────────────────────────────────────┼────────────────────────┼───────────────────┤
│                │ Jo brand: green accent (#14b83d),    │                                            │                        │                   │
│ Look           │ Inter, flat surfaces, tiles on a     │ Black/zinc shadcn, BentoBox panels,        │ Dark console, lavender │ Light, blue       │
│                │ 12-column board grid, stat cards,    │ StatCard tiles                             │  accent                │ accent            │
│                │ badges                               │                                            │                        │                   │
├────────────────┼──────────────────────────────────────┼────────────────────────────────────────────┼────────────────────────┼───────────────────┤
│ Tech           │ Web Components (not React)           │ Tailwind and React                         │ Server-rendered pages  │ React with plain  │
│                │                                      │                                            │                        │ CSS               │
├────────────────┼──────────────────────────────────────┼────────────────────────────────────────────┼────────────────────────┼───────────────────┤
│                │                                      │ Its component discipline (no restyling     │ Proof the Jo look      │                   │
│ Reusable in    │ Its design language and rules, yes.  │ from outside, one primary button per view, │ works for an ops       │ Not much          │
│ Switchboard?   │ Its components, not directly         │  use, then extend, then build new). Its    │ console                │                   │
│                │                                      │ components would need Tailwind             │                        │                   │
└────────────────┴──────────────────────────────────────┴────────────────────────────────────────────┴────────────────────────┴───────────────────┘

My recommendation
1. Adopt platform's Jo visual language as Switchboard's design base: palette, Inter font, flat surfaces, tiles and stat cards on a board grid, the spacing rhythm, and status badges. It's your company's real design system, it's built for dense dashboards, and Harness already uses it, so Switchboard would look like part of the same family.
2. Port it as tokens and React components; don't import it.
   - Tokens: convert platform's values into Switchboard's token block. The tests require hex colors and three radii, so this means a mapping, not a copy.
   - Components: add Tile, StatCard, Board and a badge tone recipe in React.
   - Avoid: don't add Tailwind, and don't embed Web Components.
3. Write the rules down in switchboard/web-ui/DESIGN.md. It would hold the visual rules (platform's), the component discipline (jo-loans'), and when to use a tile, a card or a table. AGENTS.md would point at it, so every Switchboard agent building UI follows it, and the existing tests keep it enforced.
4. Optionally, publish it as a browsable design system page (Claude has a Design System artifact type) for the team to read and keep current.

This is a redesign, so I'd go through the usual design step first: a short spec with mockups of 2–3 key pages, then the build. One decision decides the starting point:

⏺ User answered Claude's questions:
· Which visual base should Switchboard's redesign start from? → Platform Jo look (Recommended)

That's the direction set: platform's Jo look. The next part, choosing a page layout and tile style, is easier to judge by seeing it than by reading about it.

I can put mockups, layout comparisons and color swatches in a browser tab as we go. It's still new and can use a lot of tokens. Want me to? I'll open it for you.

✻ Waiting for 1 background agent to finish

❯ just create a plan perhaps

I'll write the plan, with the key design decisions in its header. First I need platform's actual Jo token values for the mapping:

  Ran 1 shell command

I'll write the plan, with the design decisions in its header, on a branch off main, and open it as a PR.

  Ran 1 shell command

⏺ Write(~/Repos/saksijas/harness-app/.worktrees/plan-083/docs/superpowers/plans/2026-11-11-083-jo-look-plan.md)
Wrote 218 lines to ~/Repos/saksijas/harness-app/.worktrees/plan-083/docs/superpowers/plans/2026-11-11-083-jo-look-plan.md
# 083 Jo Look for the Switchboard Dashboard: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans t
o implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Restyle the Switchboard dashboard in the Jo visual language from platform `@jo/ui`: flat surfaces, tiles and stat cards on a bo
ard grid, the Jo palette and Inter. Write the UI rules down in one place, so every agent that builds UI follows them.

**Architecture:**
- Switchboard keeps its own stack: React 19, Vite, one plain-CSS token fence in `web-ui/src/styles.css`, and the token and contrast tests
… +211 lines (~16 KB)

⏺ Agent "077 final fix wave" finished · 29m 5s

The 077 fix wave is done: 16 of 16 findings fixed in 17 commits, and 915 tests pass. First I'll publish the UI plan, then run the one scoped re-review of the fix wave:

  Created PR #231, ran 1 shell command

⏺ Agent(Scoped re-review of 077 final fix wave)
Backgrounded agent (↓ to manage · ctrl+o to expand)

The UI plan is written and up for review as PR #231: https://github.com/saksijas/harness-app/pull/231

- Look: platform's Jo look ported into Switchboard: the Jo palette with the green accent, the Inter font, flat surfaces, and tiles and stat cards on a board grid.
- Port, don't import: a script converts platform's design tokens into Switchboard's own, so no Tailwind or platform components get pulled in. Switchboard's existing contrast and token tests stay as the guardrail, and the terminal look in Chat stays.
- UI rules: written down in switchboard/web-ui/DESIGN.md. They combine platform's visual rules with jo-loans' component discipline: never restyle a component from outside, one primary button per view, and reuse before building new. AGENTS.md links it, so every agent building UI follows it.
- 8 tasks in 4 waves:
  a. tokens and the font;
  b. DESIGN.md and four components (Tile, StatCard, Board, Badge);
  c. Home, the Agents/Tasks/Worktrees/PR-reviews pages, the detail pages and Settings, in parallel;
  d. end-to-end look tests with screenshots in light and dark, at phone and desktop width.

077 (the PR reviewer) has all 16 final-review findings fixed (915 tests pass). The last check of that fix wave is running now. After it I open the PR, which renumbers its migration to 49 (075d took 48 on main). The same change fixes two docs tests on main that 075d left failing.

The plan is ready to build whenever you want, the same way as 077: subagents, a review per task, parallel waves.

✻ Waiting for 1 background agent to finish

❯ how long it would take you do the the full ui update?

About 3½–4½ hours of wall-clock time, running the way 077 did: subagents, a review after each task, and parallel waves. Today's 077 tasks took 5–30 minutes each to build, plus about 10–20 minutes of review and fix rounds.

┌──────┬───────────────────────────────────────┬──────────┬────────────────────────────────────────────────────────────────────────────────────────┐
│ Wave │                 Tasks                 │ Estimate │                                          Why                                           │
├──────┼───────────────────────────────────────┼──────────┼────────────────────────────────────────────────────────────────────────────────────────┤
│ 0    │ T1: tokens, font, contrast            │ 30–45    │ Converting platform's token JSON is fiddly (aliases, overlays). Some Jo color pairs    │
│      │                                       │ min      │ will probably fail the contrast test and need the nearest passing shade                │
├──────┼───────────────────────────────────────┼──────────┼────────────────────────────────────────────────────────────────────────────────────────┤
│ 1    │ T2 DESIGN.md, T3 components (in       │ 30–45    │ Small, well-specified pieces                                                           │
│      │ parallel)                             │ min      │                                                                                        │
├──────┼───────────────────────────────────────┼──────────┼────────────────────────────────────────────────────────────────────────────────────────┤
│ 2    │ T4 Home, T5 lists, T6 detail pages,   │ 60–90    │ The bulk of the work. Each page has large existing tests to keep green, and Task and   │
│      │ T7 Settings (in parallel)             │ min      │ Run detail are the trickiest                                                           │
├──────┼───────────────────────────────────────┼──────────┼────────────────────────────────────────────────────────────────────────────────────────┤
│ 3    │ T8: end-to-end look tests and         │ 30–45    │ Playwright may need its browsers installed, and old look tests need updating where     │
│      │ screenshots                           │ min      │ values legitimately changed                                                            │
├──────┼───────────────────────────────────────┼──────────┼────────────────────────────────────────────────────────────────────────────────────────┤
│ —    │ Final whole-branch review and fix     │ 45–60    │ Same pattern as 077                                                                    │
│      │ wave                                  │ min      │                                                                                        │
└──────┴───────────────────────────────────────┴──────────┴────────────────────────────────────────────────────────────────────────────────────────┘

What could stretch it:
- Your look at the screenshots. The tests can prove contrast, layout and no horizontal scrolling, but not "does this look nice". Budget one round of your feedback on the light and dark screenshots, plus about 30–60 minutes for the tweaks you ask for.
- Contrast: if a lot of Jo's colors fail the contrast test in dark mode, wave 0 takes longer.
- Concurrent merges: it runs alongside 077's PR and anything Switchboard's own agents merge to main meanwhile, so expect a couple of small merge conflicts in styles.css or the docs.

So a realistic answer is about half a day to a merged PR, including one round of your visual feedback. I can start wave 0 now in parallel with 077's last check if you want.

✻ Waiting for 1 background agent to finish

⏺ Agent "Scoped re-review of 077 final fix wave" finished · 3m 19s

The final check confirms 15 of the 16 fixes and both high-stakes checks: no dry-run request can be posted, and nothing double-posts across a restart. One gap remains, and it's a few lines. A malformed pr-review.yaml still passes the config check, so the daemon restarts with the reviewer silently off. Switchboard's rule is to restart only after the new config loads.

The process would normally hand that to you as an open item. It's tiny and the fix is clear, though, so I'll include it in the PR-prep step. That step also does the migration renumber to 49 (075d took 48 on main), fixes the two docs tests main currently fails, and corrects doctor's "reviewer off" line.

  Ran 1 shell command

Main conflicts with 077 in the migrations file (both added version 48) and in styles.css. I'm backing out the merge and handing the whole PR prep to one agent, since the renumber has to happen during conflict resolution anyway. · summary

  Ran 1 shell command

⏺ Agent(077 PR prep: merge main, renumber, gate)
Backgrounded agent (↓ to manage · ctrl+o to expand)

077 is in its last step before the PR. One agent is doing four things:
- Merging main: the branch conflicts with main in the migrations file and styles.css.
- Renumbering: 077's migration moves to 49, and the docs that name the latest migration are updated. That also fixes the two docs tests main currently fails.
- Config check: a malformed pr-review.yaml can no longer restart the daemon with the reviewer silently off.
- Small docs fixes: doctor will say plainly when the reviewer is off, and the runbook gets one note about Harness's marker.

Once that's verified, I'll open the 077 PR and send you the link. The UI work (#231) is waiting for your go.
</pasted_content id="feae">


so lets do UI and your recommendation
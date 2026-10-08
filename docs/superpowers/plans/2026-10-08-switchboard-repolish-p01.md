# Switchboard repolish, Phases 0–1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A phone-first shell (Chat · Inbox · Agents · Settings), dark-only tokens, one status vocabulary and short titles (Phase 0); a backend event→step translator, plan data and a story-shaped run detail page (Phase 1).

**Architecture:** Python owns the words: `sb/status.py`, `sb/core/models.py:short_title` and `sb/steps.py` are pure functions, served on existing API responses (`TaskOut.short_title`, `EventOut.step`, `RunDetailOut.plan`). The React app only groups and renders. No migration: `run.plan` is a new event kind in the existing `events` table.

**Tech Stack:** Python 3.13, FastAPI/pydantic, SQLite (`uv`), React 19, react-router 8, TanStack Query 5, Vite 8, Vitest 5, Playwright 1.63, pnpm; new: `vaul` + `@radix-ui/react-dialog`.

**Spec:** [`specs/2026-10-08-switchboard-repolish-design.md`](../specs/2026-10-08-switchboard-repolish-design.md) (Part I Foundations, Part II Phases 0–1; Phases 2–5 are Part III, built by `2026-10-08-switchboard-repolish-p25.md`). Research input: [`research/reports/2026-10-08-switchboard-repolish.md`](../research/reports/2026-10-08-switchboard-repolish.md).

**Base:** `main` at `309364c`; build branch `switchboard-repolish-p01`. Paths: `web/` = `switchboard/web-ui/src/`, `sb/` = `switchboard/src/switchboard/`, `e2e/` = `switchboard/tests/e2e/`. If a later merge moves a name, the code wins; keep the intent.

## Global Constraints

- Dark only: no `prefers-color-scheme` rule anywhere in `web/` after Task 1; `:root { color-scheme: dark }`.
- Every colour literal in `web/styles.css` and `web/chat-agents.css` lives inside the token fence at the top of `styles.css`.
- Text contrast ≥ 4.5:1 (body), ≥ 3:1 (≥ 24px or ≥ 18.66px bold); every `--on-*` on its fill ≥ 4.5:1.
- Every interactive element's hit area ≥ 44×44 CSS px (`--tap: 44px`); inputs and textareas `font-size: 16px` or more.
- Tab bar below 1024px, rail at 1024px and up (`(min-width: 1024px)`).
- Status words come only from `web/lib/status.ts` / `sb/status.py`; labels exactly: "Up next", "Starting…", "Working", "Waiting", "Needs you", "Stuck", "Ready to review", "Done", "Quiet for {n} min".
- `short_title` ≤ 28 characters, deterministic, no LLM.
- Step text ≤ 120 characters, one line, no C0/C1 controls or bidi marks, paths reduced to basenames; `step_for` never raises.
- Primary text never shows run ids, event kinds, account ids or absolute paths.
- New dependencies pinned to exact versions (no `^`/`~`), like the existing `package.json`.
- Tests: E2E first (`AGENTS.md`); Vitest only written before the code it tests; artifacts compared unless `SWITCHBOARD_UPDATE_ARTIFACTS=1`.
- Shared-file edits fenced `// repolish Task <n>` … `// end repolish Task <n>` (`#` in Python, `/* */` in CSS).
- Checks per task: the task's own tests, `uv run ruff check .`, `pnpm typecheck`; the controller runs `uv run pytest -q`, `pnpm check` and every `pnpm e2e:*` once per wave.

## Review Focus

1. **A title that is only a label or punctuation** ("Docs PR:", "(wip)", "—"): `short_title` must fall back to the whole title, never return "" or "…" alone. Pinned in Task 3's artifact list.
2. **An event whose `data` is missing fields or has the wrong types** (`tool: null`, `summary: 42`, `resets_at: "soon"`): the timeline must still render a sentence and the API must not 500. Pinned in Task 8 (`malformed` rows in the steps artifact).
3. **Agent text with markup, newlines or bidi overrides** in `run.message` / TodoWrite items: rendered as plain text, first line only, no elements created. Pinned in Task 8 and Task 9 (canary strings in the world script) and Task 12 (`innerHTML` check).
4. **A run with hundreds of tool calls and "Load older"**: grouping must be recomputed on the merged list so a group never splits at a page boundary into two rows with the same counts. Pinned in Task 10 (`groupSteps` over a list built from two pages).
5. **A deep link opened cold on a phone** (`/app/tasks/new`, `/app/questions`, `/app/chat`, `/app/personas` from Telegram or a bookmark): lands on the right page with the right tab active, never "Not found." Pinned in Task 12's redirect checks.

---

## File map

| File | Status | Responsibility |
|---|---|---|
| `web/styles.css` | modify | token fence replaced (Task 1); shell, sheet, timeline styles in fenced blocks |
| `web/themeContrast.test.ts` | rewrite | one-mode AA check over every token pair |
| `web/index.html` | modify | one `theme-color`, dark |
| `sb/status.py` | create | status → label table (Python side) |
| `web/lib/status.ts` | create | `statusOf`, `statusLabel`, `ringFor` |
| `web/components/StatusRing.tsx` | create | ring + icon + label |
| `sb/core/models.py` | modify | `short_title()` |
| `sb/web/models.py` | modify | `short_title` computed fields; `StepOut`; `EventOut.step`; `PlanItemOut`; `RunDetailOut.plan` |
| `web/components/AppShell.tsx` | create | tab bar / rail / header / connection banner |
| `web/App.tsx` | modify | routes, redirects, AppShell |
| `web/pages/Agents.tsx` | create (from `Overview.tsx`) | sectioned agents page |
| `web/components/NewTaskSheet.tsx` | create | vaul sheet around `NewTask` |
| `web/COPY.md` | create | copy rules + status table + applied rows |
| `sb/steps.py` | create | `Step`, `step_for(event)` |
| `sb/web/api.py`, `sb/web/stream.py` | modify | serve `step` on paged and live events |
| `sb/core/runs.py` | modify | TodoWrite → `run.plan` event |
| `web/lib/steps.ts` | create | `groupSteps` (grouping only) |
| `web/components/Timeline.tsx` | create | translated timeline + raw toggle |
| `web/components/FilesSummary.tsx` | create | "N files changed — mostly X" |
| `web/pages/RunDetail.tsx` | modify | status sentence, plan, timeline, files, composer |
| `e2e/rp_harness.py`, `e2e/rp_server.py` | create | world + browser server |
| `e2e/test_rp_*.py` | create | Python E2E scenarios |
| `web-ui/playwright.rp.config.ts`, `web-ui/e2e/rp.spec.ts` | create | browser flow |

## Waves

| Wave | Tasks (parallel) | Depends on |
|---|---|---|
| 1 | 1 tokens · 2 status · 3 short titles · 8 steps translator | — |
| 2 | 4 shell+routes · 9 plan data · 10 timeline | 1, 2 (4); 8 (9, 10) |
| 3 | 5 pages · 6 sheet · 11 run detail | 4 (5, 6); 9, 10 (11) |
| 4 | 7 copy pass · 12 browser flow | all |
| 5 | 13 docs | all |

---

# Phase 0

### Task 1: Dark-only tokens and the contrast test

**Files:**
- Modify: `web/styles.css` (the token fence at the top, lines 1–~120, and every colour literal below it)
- Modify: `web/chat-agents.css` (colour literals → tokens)
- Modify: `web/index.html`
- Rewrite: `web/themeContrast.test.ts`

**Interfaces:**
- Produces: CSS custom properties used by every later task: `--bg --surface-1 --surface-2 --surface-3 --border --text --text-2 --text-3 --accent --accent-bubble --on-accent --working --attention --success --danger --on-danger --font --mono --fs-xs --fs-sm --fs-md --fs-lg --fs-xl --lh --s1…--s6 --r-sm --r-md --r-lg --r-pill --ease --dur-fast --dur --tap --safe-b --safe-t`. Old names still used by components (`--panel`, `--muted`, …) are kept as aliases inside the fence so no component breaks: `--panel: var(--surface-1); --muted: var(--text-2);` etc.

- [ ] **Step 1: Write the failing contrast test**

Replace `web/themeContrast.test.ts` entirely:

```ts
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

// repolish Task 1: dark only. Every text/surface pair the app draws, at WCAG AA.
const css = readFileSync(new URL("./styles.css", import.meta.url), "utf8");
const fence = css.slice(0, css.indexOf("/* end tokens */"));

function token(name: string): string {
  const m = fence.match(new RegExp(`--${name}:\\s*(#[0-9a-fA-F]{6})`));
  if (!m) throw new Error(`token --${name} missing or not a #rrggbb literal`);
  return m[1];
}

function lum(hex: string): number {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255);
  const lin = (c: number) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}

export function ratio(a: string, b: string): number {
  const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p);
  return (x + 0.05) / (y + 0.05);
}

const SURFACES = ["bg", "surface-1", "surface-2", "surface-3"];
const BODY = ["text", "text-2"];
const ON_FILL: [string, string][] = [
  ["on-accent", "accent"],
  ["on-danger", "danger"],
];
const STATUS_TEXT = ["working", "attention", "success", "danger", "accent"];

describe("dark tokens (repolish Task 1)", () => {
  it("has no light mode", () => {
    expect(css).not.toMatch(/prefers-color-scheme/);
    expect(css).toMatch(/color-scheme:\s*dark/);
  });
  for (const s of SURFACES)
    for (const t of BODY)
      it(`--${t} on --${s} ≥ 4.5`, () => expect(ratio(token(t), token(s))).toBeGreaterThanOrEqual(4.5));
  for (const [t, f] of ON_FILL)
    it(`--${t} on --${f} ≥ 4.5`, () => expect(ratio(token(t), token(f))).toBeGreaterThanOrEqual(4.5));
  for (const t of STATUS_TEXT)
    it(`--${t} as text on --surface-2 ≥ 4.5`, () =>
      expect(ratio(token(t), token("surface-2"))).toBeGreaterThanOrEqual(4.5));
  it("--text on --accent-bubble ≥ 4.5", () =>
    expect(ratio(token("text"), token("accent-bubble"))).toBeGreaterThanOrEqual(4.5));
  it("no colour literal outside the fence", () => {
    const rest = css.slice(css.indexOf("/* end tokens */"));
    expect(rest.match(/#[0-9a-fA-F]{3,8}\b|rgba?\(\s*\d/g) ?? []).toEqual([]);
  });
});
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd switchboard/web-ui && pnpm vitest run src/themeContrast.test.ts`
Expected: FAIL (`prefers-color-scheme` present, `--surface-1` missing).

- [ ] **Step 3: Replace the token fence**

At the top of `web/styles.css`, replace everything from the first comment through the last `prefers-color-scheme` token block with:

```css
/* Tokens (repolish Task 1): dark only, near-black. The dashboard's only colour
   literals live in this fence; src/themeContrast.test.ts checks every text pair
   at WCAG AA. Names follow the repolish spec §3. */
:root {
  color-scheme: dark;
  --bg: #0b0b0d; --surface-1: #141418; --surface-2: #1c1c22; --surface-3: #26262e;
  --border: rgb(255 255 255 / .08);
  --text: #f2f2f5; --text-2: #a8a8b3; --text-3: #6e6e7a;
  --accent: #7c8cff; --accent-bubble: #2a2f5a; --on-accent: #0b0b0d;
  --working: #5aa9ff; --attention: #ffb547; --success: #4fd18b; --danger: #ff6b6b;
  --on-danger: #0b0b0d;
  --highlight: inset 0 1px 0 rgb(255 255 255 / .06);
  --font: ui-sans-serif, -apple-system, "SF Pro Text", Inter, system-ui, sans-serif;
  --mono: ui-monospace, "SF Mono", "JetBrains Mono", monospace;
  --fs-xs: 12px; --fs-sm: 14px; --fs-md: 16px; --fs-lg: 20px; --fs-xl: 28px; --lh: 1.5;
  --s1: 4px; --s2: 8px; --s3: 12px; --s4: 16px; --s5: 24px; --s6: 32px;
  --r-sm: 8px; --r-md: 14px; --r-lg: 20px; --r-pill: 999px;
  --ease: cubic-bezier(.2,.8,.2,1); --dur-fast: 120ms; --dur: 220ms;
  --tap: 44px;
  --safe-b: env(safe-area-inset-bottom); --safe-t: env(safe-area-inset-top);
  /* aliases for names the components already use (removed as phases touch them) */
  --panel: var(--surface-1);
  --muted: var(--text-2);
}
@media (prefers-reduced-motion: reduce) { :root { --dur-fast: 0ms; --dur: 0ms; } }
/* end tokens */
```

Then, for every other old token name the file defined (list them with `rtk proxy grep -oE "^\s+--[a-z0-9-]+:" src/styles.css | sort -u` *before* the replacement), add an alias line in the alias block mapping it to the closest new token (surfaces → `--surface-*`, text → `--text*`, mint/ok → `--success`, honey/pending → `--attention`, coral/send → `--accent`, error → `--danger`, lavender/orchestrator → `--accent-bubble`, `--on-*` → the matching `--on-*`). Every colour literal below the fence becomes a token or `color-mix(in srgb, var(--x) N%, transparent)`. Same in `chat-agents.css`.

- [ ] **Step 4: Base page rules**

Directly after the fence (inside a `/* repolish Task 1 */` block):

```css
html, body { background: var(--bg); color: var(--text); font: var(--fs-md)/var(--lh) var(--font); }
input, textarea, select { font-size: max(16px, 1em); }
button, a.button, [role="button"], input[type="checkbox"], input[type="radio"] {
  min-height: var(--tap); min-width: var(--tap);
}
```

- [ ] **Step 5: `index.html`**

Replace the two `theme-color` metas with `<meta name="theme-color" content="#0b0b0d" />`. Keep `viewport-fit=cover`.

- [ ] **Step 6: Run the test and the suite**

Run: `pnpm vitest run src/themeContrast.test.ts && pnpm check`
Expected: PASS. If `--text-2` on `--surface-3` fails, lighten `--text-2` to the nearest value that passes and record it in Task 13's execution record.

- [ ] **Step 7: Commit**

```bash
git add web-ui/src/styles.css web-ui/src/chat-agents.css web-ui/src/themeContrast.test.ts web-ui/index.html
git commit -m "feat(switchboard): dark-only near-black tokens with a one-mode contrast test (repolish Task 1)"
```

---

### Task 2: One status vocabulary

**Files:**
- Create: `sb/status.py`, `web/lib/status.ts`, `web/components/StatusRing.tsx`
- Create: `e2e/test_rp_status.py`, artifact `e2e/artifacts/rp_status.e2e.json`
- Create: `web/lib/status.test.ts`

**Interfaces:**
- Produces (Python): `STATUSES: tuple[str, ...]`, `status_label(status: str, quiet_minutes: int | None = None) -> str`.
- Produces (TS): `type Status = "up_next" | "starting" | "working" | "waiting" | "needs_you" | "stuck" | "ready" | "done" | "quiet"`; `statusOf(run: {status: string; pending_question_id?: string | null; heartbeat?: {freshness?: string} | null}): Status`; `statusOfTask(task: {status: string}): Status`; `statusLabel(s: Status, quietMinutes?: number): string`; `ringFor(s: Status): {tone: "working" | "attention" | "success" | "danger" | "neutral"; icon: IconName; motion: "spin" | "pulse" | "none"}`; `<StatusRing status={s} quietMinutes? size?="sm"|"md" />`.

Failure modes, written first:
1. a status the server adds later maps to `undefined` and renders blank → `statusOf` falls back to `"waiting"`, and the label is never empty;
2. the Python and TS tables drift → the artifact is the single list both are checked against;
3. `quiet` without minutes renders "Quiet for undefined min" → "Quiet for a while";
4. a run `running` with an open question shows "Working" → `needs_you` wins over every other run state;
5. colour-only status → `StatusRing` always renders the label (visible or `aria-label`).

- [ ] **Step 1: Write the Python E2E test**

```python
"""repolish Task 2: the status words (spec §2). The artifact is the one list
the TypeScript table is checked against (web/lib/status.test.ts reads it)."""

import json
import os

from switchboard.status import STATUSES, status_label
from tests.e2e.m4_harness import ARTIFACTS


def test_rp_status():
    rows = [[s, status_label(s)] for s in STATUSES]
    rows += [["quiet", status_label("quiet", 12)], ["quiet", status_label("quiet", 0)]]
    rows += [["unknown-kind", status_label("unknown-kind")]]
    rendered = json.dumps({"labels": rows}, indent=2, sort_keys=True) + "\n"
    path = ARTIFACTS / "rp_status.e2e.json"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.read_text() == rendered
    assert all(label for _, label in rows)
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd switchboard && uv run pytest tests/e2e/test_rp_status.py -q`
Expected: FAIL, `ModuleNotFoundError: switchboard.status`.

- [ ] **Step 3: Write `sb/status.py`**

```python
"""The one status vocabulary (repolish spec §2). web/lib/status.ts has the same
table; tests/e2e/artifacts/rp_status.e2e.json is the list both are checked
against."""

STATUSES = (
    "up_next", "starting", "working", "waiting", "needs_you",
    "stuck", "ready", "done", "quiet",
)  # fmt: skip

_LABELS = {
    "up_next": "Up next",
    "starting": "Starting…",
    "working": "Working",
    "waiting": "Waiting",
    "needs_you": "Needs you",
    "stuck": "Stuck",
    "ready": "Ready to review",
    "done": "Done",
}


def status_label(status: str, quiet_minutes: int | None = None) -> str:
    """The label for `status`; an unknown status reads "Waiting"."""
    if status == "quiet":
        if quiet_minutes is None or quiet_minutes < 1:
            return "Quiet for a while"
        return f"Quiet for {quiet_minutes} min"
    return _LABELS.get(status, "Waiting")
```

- [ ] **Step 4: Write the artifact and rerun**

Run: `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_rp_status.py -q && uv run pytest tests/e2e/test_rp_status.py -q`
Expected: PASS; `rp_status.e2e.json` holds 12 rows: the 9 statuses (plain `quiet` reads "Quiet for a while"), "Quiet for 12 min", "Quiet for a while" for 0 minutes, and "Waiting" for the unknown kind. Check the file by eye.

- [ ] **Step 5: Write the failing TS test**

`web/lib/status.test.ts`:

```ts
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { ringFor, statusLabel, statusOf, statusOfTask, type Status } from "./status";

const artifact = JSON.parse(
  readFileSync(new URL("../../../tests/e2e/artifacts/rp_status.e2e.json", import.meta.url), "utf8"),
) as { labels: [string, string][] };

describe("status vocabulary (repolish Task 2)", () => {
  it("matches the Python table word for word", () => {
    const [plain, q12, q0, unknown] = [
      artifact.labels.slice(0, 9),
      artifact.labels[9],
      artifact.labels[10],
      artifact.labels[11],
    ];
    for (const [s, label] of plain) expect(statusLabel(s as Status)).toBe(label);
    expect(statusLabel("quiet", 12)).toBe(q12[1]);
    expect(statusLabel("quiet", 0)).toBe(q0[1]);
    expect(statusLabel("unknown-kind" as Status)).toBe(unknown[1]);
  });
  it("needs_you wins over run state", () => {
    expect(statusOf({ status: "running", pending_question_id: "q_1" })).toBe("needs_you");
  });
  it("maps run states", () => {
    expect(statusOf({ status: "starting" })).toBe("starting");
    expect(statusOf({ status: "running" })).toBe("working");
    expect(statusOf({ status: "running", heartbeat: { freshness: "stale" } })).toBe("quiet");
    expect(statusOf({ status: "waiting" })).toBe("needs_you");
    expect(statusOf({ status: "idle" })).toBe("waiting");
    expect(statusOf({ status: "failed" })).toBe("stuck");
    expect(statusOf({ status: "done" })).toBe("done");
    expect(statusOf({ status: "stopped" })).toBe("done");
    expect(statusOf({ status: "brand-new" })).toBe("waiting");
  });
  it("maps task states", () => {
    expect(statusOfTask({ status: "queued" })).toBe("up_next");
    expect(statusOfTask({ status: "delivered" })).toBe("ready");
  });
  it("every status has a ring with an icon", () => {
    for (const [s] of artifact.labels.slice(0, 9)) expect(ringFor(s as Status).icon).toBeTruthy();
  });
});
```

Run: `pnpm vitest run src/lib/status.test.ts` → FAIL (module missing).

- [ ] **Step 6: Write `web/lib/status.ts`**

```ts
// repolish Task 2: the one status vocabulary (spec §2). sb/status.py has the
// same words; status.test.ts checks both against rp_status.e2e.json.
import type { IconName } from "../components/icons";

export type Status =
  | "up_next" | "starting" | "working" | "waiting" | "needs_you"
  | "stuck" | "ready" | "done" | "quiet";

const LABELS: Record<Exclude<Status, "quiet">, string> = {
  up_next: "Up next",
  starting: "Starting…",
  working: "Working",
  waiting: "Waiting",
  needs_you: "Needs you",
  stuck: "Stuck",
  ready: "Ready to review",
  done: "Done",
};

export function statusLabel(s: Status, quietMinutes?: number): string {
  if (s === "quiet") return quietMinutes && quietMinutes >= 1 ? `Quiet for ${quietMinutes} min` : "Quiet for a while";
  return Object.hasOwn(LABELS, s) ? LABELS[s as keyof typeof LABELS] : "Waiting";
}

type RunLike = { status: string; pending_question_id?: string | null; heartbeat?: { freshness?: string } | null };

export function statusOf(run: RunLike): Status {
  if (run.pending_question_id) return "needs_you";
  switch (run.status) {
    case "starting": return "starting";
    case "running": return run.heartbeat?.freshness === "stale" ? "quiet" : "working";
    case "waiting": return "needs_you";
    case "failed": return "stuck";
    case "done":
    case "stopped": return "done";
    default: return "waiting";
  }
}

export function statusOfTask(task: { status: string }): Status {
  switch (task.status) {
    case "queued": return "up_next";
    case "delivered": return "ready";
    case "failed": return "stuck";
    case "done":
    case "cancelled": return "done";
    default: return "waiting";
  }
}

export function ringFor(s: Status): { tone: "working" | "attention" | "success" | "danger" | "neutral"; icon: IconName; motion: "spin" | "pulse" | "none" } {
  switch (s) {
    case "starting": return { tone: "working", icon: "dots", motion: "pulse" };
    case "working": return { tone: "working", icon: "spinner", motion: "spin" };
    case "needs_you": return { tone: "attention", icon: "hand", motion: "none" };
    case "quiet": return { tone: "attention", icon: "moon", motion: "none" };
    case "stuck": return { tone: "danger", icon: "alert", motion: "none" };
    case "ready": return { tone: "success", icon: "eye", motion: "none" };
    case "done": return { tone: "success", icon: "check", motion: "none" };
    case "up_next": return { tone: "neutral", icon: "clock", motion: "none" };
    default: return { tone: "neutral", icon: "pause", motion: "none" };
  }
}
```

Check the real task status names first (`rtk proxy grep -rhoE "status = '[a-z_]+'|\"(queued|delivered|cancelled|done|failed)\"" sb/core | sort -u`) and adjust `statusOfTask`'s cases to them; the heartbeat freshness field is `RunHeartbeatOut`'s `current | stale | unknown` field (`sb/web/models.py:112`), so use its real name.

Add to `web/components/icons.tsx` the icons it lacks among `dots spinner hand moon alert eye check clock pause` (16×16 `currentColor` strokes, same style as the existing ones), and export `type IconName`.

- [ ] **Step 7: Write `StatusRing.tsx`**

```tsx
import { Icon } from "./icons";
import { ringFor, statusLabel, type Status } from "../lib/status";

/** repolish Task 2: a status is never colour alone: ring + icon + label. */
export function StatusRing({ status, quietMinutes, showLabel = true }: { status: Status; quietMinutes?: number; showLabel?: boolean }) {
  const ring = ringFor(status);
  const label = statusLabel(status, quietMinutes);
  return (
    <span className={`status status-${ring.tone} status-${ring.motion}`} aria-label={showLabel ? undefined : label}>
      <span className="status-ring" aria-hidden="true"><Icon name={ring.icon} /></span>
      {showLabel && <span className="status-label">{label}</span>}
    </span>
  );
}
```

CSS (fenced `/* repolish Task 2 */` in `styles.css`): `.status-ring` 20px circle, `border: 2px solid var(--<tone>)` per tone class, `.status-spin .status-ring { animation: spin 1.2s linear infinite }` using a conic-gradient border, `.status-pulse` opacity pulse, both disabled under reduced motion (the `--dur` tokens are 0 there; also add `@media (prefers-reduced-motion: reduce) { .status-ring { animation: none } }`).

- [ ] **Step 8: Run and commit**

Run: `pnpm vitest run src/lib/status.test.ts && uv run pytest tests/e2e/test_rp_status.py -q && uv run ruff check .`
Expected: PASS.

```bash
git add src/switchboard/status.py tests/e2e/test_rp_status.py tests/e2e/artifacts/rp_status.e2e.json web-ui/src/lib/status.ts web-ui/src/lib/status.test.ts web-ui/src/components/StatusRing.tsx web-ui/src/components/icons.tsx web-ui/src/styles.css
git commit -m "feat(switchboard): one status vocabulary in Python and TypeScript (repolish Task 2)"
```

---

### Task 3: Short titles

**Files:**
- Modify: `sb/core/models.py` (append `short_title` in a fenced block)
- Modify: `sb/web/models.py` (`TaskOut`, `ActiveRunOut`: computed field)
- Create: `e2e/test_rp_short_titles.py`, artifact `e2e/artifacts/rp_short_titles.e2e.json`
- Regenerate: `web-ui/openapi.json`, `web-ui/src/api/schema.d.ts`

**Interfaces:**
- Produces: `short_title(title: str) -> str` (≤ 28 chars); `TaskOut.short_title: str`, `ActiveRunOut.short_title: str` (pydantic `computed_field`, so every `TaskOut(**asdict(task))` call site gets it for free).

Failure modes, written first:
1. a label-only title ("Docs PR:") → empty string;
2. a title cut mid-word, or longer than 28 with the ellipsis;
3. one 40-char word → no boundary → infinite loop or empty;
4. unicode (emoji, accented letters) counted in bytes, cut through a surrogate pair;
5. a leading lowercase word left lowercase.

- [ ] **Step 1: Write the E2E test**

```python
"""repolish Task 3: short titles (spec §7.3), served on the overview."""

import json
import os

from switchboard.core.models import short_title
from tests.e2e.m4_harness import ARTIFACTS, World

TITLES = [
    "Docs PR: fix docs drift against the code (schema 11, migration 11 upgrade note, hooks, checks)",
    "Docs PR: spec and plan for followup 010 (GitHub Issues intake, M4G)",
    "Dashboard Chat: manageable long history (day groups, fold, Latest, filter, toolbar, fresh start)",
    "Worktree/branch when creating task",
    "Plan for a fork kind of an app",
    "Cleanup task",
    "Docs PR:",
    "(wip)",
    "—",
    "",
    "Supercalifragilisticexpialidociousnessly long",
    "Añadir soporte para émojis 🎉 en los títulos de las tareas",
    "fix: the queue answers 409. Then also update the docs",
]


def test_rp_short_titles(tmp_path, monkeypatch):
    rows = [[t, short_title(t)] for t in TITLES]
    for _, s in rows:
        assert len(s) <= 28
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        task = w.api("POST", "/api/tasks", {"title": TITLES[0], "repo": w.repo_name, "body": "x"})
        overview = w.api("GET", "/api/overview")
        served = [t["short_title"] for t in overview["drafts"] + overview["queue"] if t["id"] == task["id"]]
    finally:
        w.close()
    rendered = json.dumps({"rows": rows, "served": served}, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    path = ARTIFACTS / "rp_short_titles.e2e.json"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.read_text() == rendered
```

Before running, check the World's real names for the repo alias and teardown (`rtk proxy grep -n "def close\|def stop\|repo_name\|SLUG\|self.repo" tests/e2e/m4_harness.py`) and the body `POST /api/tasks` needs (`NewTask` in `sb/web/models.py`); use them exactly.

- [ ] **Step 2: Run to verify it fails**

Run: `uv run pytest tests/e2e/test_rp_short_titles.py -q` → FAIL (`ImportError: short_title`).

- [ ] **Step 3: Implement**

Append to `sb/core/models.py`:

```python
# repolish Task 3: the short title cards show (spec §7.3). Pure, no LLM.
SHORT_MAX = 28
_CUTS = (" (", " — ", " - ", ". ", "\n")


def short_title(title: str) -> str:
    text = " ".join(title.split())
    head, sep, rest = text.partition(": ")
    if sep and rest.strip():
        text = rest
    for cut in _CUTS:
        before = text.split(cut, 1)[0]
        if before.strip():
            text = before
    text = text.strip(" .:;,—-()")
    if not text:
        text = " ".join(title.split())
    if not text:
        return ""
    text = text[0].upper() + text[1:]
    if len(text) <= SHORT_MAX:
        return text
    cut = text[: SHORT_MAX - 1]
    space = cut.rfind(" ")
    if space > 0:
        cut = cut[:space]
    return cut.rstrip(" ,;:—-") + "…"


# end repolish Task 3
```

(`str` slicing is by code point, so emoji are never split; a lone emoji-heavy title still caps at 28 code points.)

In `sb/web/models.py`:

```python
from pydantic import computed_field  # repolish Task 3

class TaskOut(BaseModel):
    ...
    # repolish Task 3
    @computed_field
    @property
    def short_title(self) -> str:
        return short_title(self.title)
    # end repolish Task 3
```

and the same on `ActiveRunOut` (it has `title`). Import `short_title` from `switchboard.core.models`.

- [ ] **Step 4: Write the artifact, rerun, regenerate the client types**

Run: `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_rp_short_titles.py -q && uv run pytest tests/e2e/test_rp_short_titles.py -q`
Read the artifact: "Fix docs drift against the…" style results, nothing empty except the `""` input, "Docs PR:" → "Docs PR", "(wip)" → "(wip)"-derived non-empty text.
Then regenerate the API types the way the repo does (`rtk proxy grep -n "openapi" web-ui/package.json src/switchboard/openapi.py`; typically `uv run python -m switchboard.openapi > web-ui/openapi.json && cd web-ui && pnpm gen:api`).

- [ ] **Step 5: Commit**

```bash
git add src/switchboard/core/models.py src/switchboard/web/models.py tests/e2e/test_rp_short_titles.py tests/e2e/artifacts/rp_short_titles.e2e.json web-ui/openapi.json web-ui/src/api/schema.d.ts
git commit -m "feat(switchboard): deterministic short titles on tasks and runs (repolish Task 3)"
```

---

### Task 4: AppShell, routes and redirects

**Files:**
- Create: `web/components/AppShell.tsx`, `web/components/AppShell.test.tsx`
- Modify: `web/App.tsx` (replace `Nav`, routes)
- Modify: `web/styles.css` (`/* repolish Task 4 */` block: `.shell`, `.tabbar`, `.rail`, `.conn-banner`)
- Modify: existing Vitest suites that click the old nav (`rtk proxy grep -rln "name: \"\(Inbox\|Questions\|Chat\|Personas\|New task\)\"" web-ui/src`)

**Interfaces:**
- Consumes: `useOverview()`, `useLiveStatus()`, `<Icon>`, `--tap`, `--safe-b`.
- Produces: routes `/` Chat, `/inbox` Inbox, `/agents` Agents, `/settings`, `/settings/agents`; redirects `/chat`→`/`, `/questions`→`/inbox`, `/personas`→`/settings/agents`; `useIsDesktop(): boolean` (`(min-width: 1024px)`), exported from `AppShell.tsx`; `<AppShell>{children}</AppShell>`.

Failure modes, written first:
1. a redirect drops the query string (`/questions?filter=x`);
2. the tab bar overlaps the last list item or the composer (content not padded by bar height + `--safe-b`);
3. the Inbox badge shows "0";
4. the active tab is wrong on a detail page (`/runs/:id` should keep "Agents" active; `/questions/:id` "Inbox");
5. the offline banner steals focus or is announced on every reconnect attempt.

- [ ] **Step 1: Write the failing test**

`web/components/AppShell.test.tsx` (use `renderWithProviders` / router helpers from `web/test/utils.tsx`; check its export names first):

```tsx
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { App } from "../App";
import { renderApp, mockMatchMedia } from "../test/utils";

describe("AppShell (repolish Task 4)", () => {
  it("phone: four tabs, Chat first, no Questions/Personas/New task", async () => {
    mockMatchMedia(false);
    renderApp(<App />, { route: "/" });
    const nav = await screen.findByRole("navigation", { name: "Main" });
    const links = Array.from(nav.querySelectorAll("a")).map((a) => a.textContent?.replace(/\d+$/, "").trim());
    expect(links).toEqual(["Chat", "Inbox", "Agents", "Settings"]);
  });
  it.each([
    ["/chat", "/"],
    ["/questions", "/inbox"],
    ["/personas", "/settings/agents"],
  ])("redirects %s to %s", async (from, to) => {
    const { router } = renderApp(<App />, { route: from });
    await screen.findByRole("navigation", { name: "Main" });
    expect(router.location.pathname).toBe(to);
  });
  it("keeps Agents active on a run page", async () => {
    renderApp(<App />, { route: "/runs/r_1" });
    const agents = await screen.findByRole("link", { name: /Agents/ });
    expect(agents).toHaveAttribute("aria-current", "page");
  });
  it("hides a zero badge", async () => {
    renderApp(<App />, { route: "/", overview: { pending_questions: 0 } });
    const inbox = await screen.findByRole("link", { name: /Inbox/ });
    expect(inbox.querySelector(".count")).toBeNull();
  });
});
```

If `web/test/utils.tsx` has no `renderApp`/`mockMatchMedia`, add them there in a fenced block first (a `MemoryRouter` with `initialEntries`, a `QueryClient` seeded with the fixture overview from `fixtures.ts`, `window.matchMedia` stub returning `matches` for `(min-width: 1024px)`; return the location through a `useLocation` probe component).

Run: `pnpm vitest run src/components/AppShell.test.tsx` → FAIL.

- [ ] **Step 2: Write `AppShell.tsx`**

```tsx
import { useEffect, useState, type ReactNode } from "react";
import { NavLink, useLocation } from "react-router";
import { useOverview } from "../api/queries";
import { useLiveStatus } from "../live/LiveEvents";
import { Icon } from "./icons";

// repolish Task 4: four places. Detail pages keep their parent tab active.
const TABS = [
  { to: "/", label: "Chat", icon: "chat", owns: (p: string) => p === "/" || p.startsWith("/tasks/new") },
  { to: "/inbox", label: "Inbox", icon: "inbox", owns: (p: string) => p.startsWith("/inbox") || p.startsWith("/questions") },
  { to: "/agents", label: "Agents", icon: "agents", owns: (p: string) => /^\/(agents|runs|tasks|stack-reviews)/.test(p) && !p.startsWith("/tasks/new") },
  { to: "/settings", label: "Settings", icon: "settings", owns: (p: string) => p.startsWith("/settings") },
] as const;

export function useIsDesktop(): boolean {
  const query = "(min-width: 1024px)";
  const read = () => typeof window.matchMedia === "function" && window.matchMedia(query).matches;
  const [desktop, setDesktop] = useState(read);
  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const mql = window.matchMedia(query);
    const on = () => setDesktop(mql.matches);
    mql.addEventListener("change", on);
    return () => mql.removeEventListener("change", on);
  }, []);
  return desktop;
}

function Tabs() {
  const { pathname } = useLocation();
  const overview = useOverview();
  const pending = overview.data?.pending_questions ?? 0;
  const working = (overview.data?.runs ?? []).some((r) => r.status === "starting" || r.status === "running");
  return (
    <nav aria-label="Main">
      {TABS.map((t) => {
        const active = t.owns(pathname);
        return (
          <NavLink key={t.to} to={t.to} aria-current={active ? "page" : undefined} className={active ? "active" : undefined}>
            <Icon name={t.icon} />
            <span>{t.label}</span>
            {t.to === "/inbox" && pending > 0 && <span className="count" aria-label={`${pending} need you`}>{pending}</span>}
            {t.to === "/agents" && working && <span className="pulse-dot" aria-label="Agents working" />}
          </NavLink>
        );
      })}
    </nav>
  );
}

const BANNER = { connecting: "Reconnecting…", offline: "You're offline. Changes will show when the connection is back." };

export function AppShell({ children }: { children: ReactNode }) {
  const desktop = useIsDesktop();
  const status = useLiveStatus();
  return (
    <div className={desktop ? "shell shell-desktop" : "shell shell-phone"}>
      {desktop && <aside className="rail"><Tabs /></aside>}
      <div className="shell-main">
        <span className={`conn-dot conn-${status}`} role="img" aria-label={`Live updates: ${status}`} />
        {status !== "live" && <div className="conn-banner" role="status" aria-live="polite">{BANNER[status]}</div>}
        <main>{children}</main>
      </div>
      {!desktop && <footer className="tabbar"><Tabs /></footer>}
    </div>
  );
}
```

NavLink's own `aria-current` must not fight ours: pass `end` semantics off by providing `aria-current` explicitly as above (react-router 8 respects an explicit prop; if not, render a plain `Link`). Add `chat inbox agents settings` icons to `icons.tsx` if missing.

- [ ] **Step 3: Routes in `App.tsx`**

```tsx
// repolish Task 4
function Redirect({ to }: { to: string }) {
  const { search, hash } = useLocation();
  return <Navigate replace to={`${to}${search}${hash}`} />;
}

export function App() {
  return (
    <AppShell>
      <Routes>
        <Route path="/" element={<ChatPage />} />
        <Route path="/inbox" element={<Questions />} />
        <Route path="/agents" element={<Overview />} />
        <Route path="/questions" element={<Redirect to="/inbox" />} />
        <Route path="/questions/:questionId" element={<QuestionPage />} />
        <Route path="/runs/:runId" element={<RunDetail />} />
        <Route path="/tasks/new" element={<NewTask />} />
        <Route path="/tasks/:taskId" element={<TaskDetail />} />
        <Route path="/tasks/:taskId/plan" element={<PlanPage />} />
        <Route path="/stack-reviews/:reviewId" element={<StackReviewPage />} />
        <Route path="/chat" element={<Redirect to="/" />} />
        <Route path="/personas" element={<Redirect to="/settings/agents" />} />
        <Route path="/settings" element={<Settings />} />
        <Route path="/settings/agents" element={<Personas />} />
        <Route path="*" element={<p className="muted">Not found.</p>} />
      </Routes>
    </AppShell>
  );
}
// end repolish Task 4
```

(`/inbox` and `/agents` point at today's pages; Task 5 swaps in the sectioned Agents page and the retitled Inbox; Task 6 swaps `/tasks/new` for the sheet.)

- [ ] **Step 4: Shell CSS**

```css
/* repolish Task 4 */
.shell { min-height: 100dvh; display: flex; background: var(--bg); }
.shell-main { flex: 1; min-width: 0; display: flex; flex-direction: column; }
.shell-phone .shell-main main { padding-bottom: calc(56px + var(--safe-b) + var(--s4)); }
.tabbar { position: fixed; inset: auto 0 0 0; z-index: 20; padding-bottom: var(--safe-b);
  background: color-mix(in srgb, var(--surface-1) 80%, transparent); backdrop-filter: blur(20px);
  border-top: 1px solid var(--border); }
.tabbar nav { display: grid; grid-template-columns: repeat(4, 1fr); height: 56px; }
.tabbar a, .rail a { position: relative; display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: 2px; min-height: var(--tap); color: var(--text-2); font-size: var(--fs-xs); text-decoration: none; }
.tabbar a.active, .rail a.active { color: var(--text); }
.rail { width: 88px; border-right: 1px solid var(--border); padding-top: calc(var(--safe-t) + var(--s4)); }
.rail nav { display: flex; flex-direction: column; gap: var(--s2); position: sticky; top: var(--s4); }
.count { position: absolute; top: 4px; right: calc(50% - 22px); min-width: 18px; height: 18px; padding: 0 5px;
  border-radius: var(--r-pill); background: var(--danger); color: var(--on-danger); font-size: 11px; line-height: 18px; }
.pulse-dot { position: absolute; top: 8px; right: calc(50% - 16px); width: 8px; height: 8px; border-radius: 50%;
  background: var(--working); animation: pulse calc(var(--dur) * 6) var(--ease) infinite; }
.conn-dot { position: fixed; top: calc(var(--safe-t) + 10px); right: 12px; width: 8px; height: 8px; border-radius: 50%; z-index: 30; }
.conn-live { background: var(--success); } .conn-connecting { background: var(--attention); } .conn-offline { background: var(--danger); }
.conn-banner { padding: var(--s2) var(--s4); background: var(--surface-2); color: var(--text); font-size: var(--fs-sm); }
@keyframes pulse { 50% { opacity: .35; } }
/* end repolish Task 4 */
```

Remove the old `header.top` rules (and `Nav`).

- [ ] **Step 5: Update the suites that used the old nav**

For each file from the grep in **Files**: "Inbox" link (old Overview) → "Agents"; "Questions" link → "Inbox"; `route: "/chat"` → `"/"`; "Personas" link → navigate to `/settings/agents`. Also the Playwright specs in `web-ui/e2e/*.spec.ts`: `goto("/app/")` that expected the Overview → `goto("/app/agents")`; clicks on `link "Questions"` → `link "Inbox"`; `goto("/app/chat")` may stay (redirect) but prefer `/app/`. Change only navigation, never assertions about page content.

- [ ] **Step 6: Run and commit**

Run: `pnpm vitest run src/components/AppShell.test.tsx && pnpm check`
Expected: PASS.

```bash
git add web-ui/src
git commit -m "feat(switchboard): app shell with four tabs, rail on desktop, and redirects for old routes (repolish Task 4)"
```

---

### Task 5: Agents page, Inbox title, Settings › Agents & personas

**Files:**
- Create: `web/pages/Agents.tsx` (moved from `Overview.tsx` with `git mv`, then edited), `web/pages/Agents.test.tsx` (moved from `Overview.test.tsx`)
- Modify: `web/pages/Questions.tsx` (title, zero state), `web/pages/Settings.tsx` (link row), `web/pages/Personas.tsx` (back link), `web/App.tsx` (`/agents` → `Agents`)

**Interfaces:**
- Consumes: `statusOf`, `statusOfTask`, `StatusRing`, `short_title` on runs/tasks, `useIsDesktop`.
- Produces: `export function Agents()`; sections in order with `aria-labelledby` headings "Needs you", "Working", "Up next", "Drafts".

Failure modes, written first:
1. a run with a question appears in both Needs you and Working;
2. empty sections render empty headings;
3. the queue reorder controls lose their 44px size in the new layout;
4. long titles overflow a 390px row (must ellipsize, full title in `title` attribute);
5. all empty → blank page.

- [ ] **Step 1: Move and write the failing test**

```bash
git mv web-ui/src/pages/Overview.tsx web-ui/src/pages/Agents.tsx
git mv web-ui/src/pages/Overview.test.tsx web-ui/src/pages/Agents.test.tsx
```

Rename the export to `Agents` and update imports. Add to `Agents.test.tsx` (keeping its existing cases, with "Agents" / "Queue" headings updated to the new names):

```tsx
it("sections by status, each run once (repolish Task 5)", async () => {
  renderApp(<App />, {
    route: "/agents",
    overview: {
      runs: [
        runFixture({ id: "r_q", status: "running", pending_question_id: "q_1", title: "Docs PR: fix docs drift (x)" }),
        runFixture({ id: "r_w", status: "running" }),
        runFixture({ id: "r_f", status: "failed" }),
      ],
      queue: [taskFixture({ id: "t_q", status: "queued" })],
      drafts: [],
    },
  });
  const needs = await screen.findByRole("region", { name: "Needs you" });
  expect(within(needs).getAllByRole("listitem")).toHaveLength(2); // the question and the failure
  const working = screen.getByRole("region", { name: "Working" });
  expect(within(working).getAllByRole("listitem")).toHaveLength(1);
  expect(screen.getByRole("region", { name: "Up next" })).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Drafts" })).toBeNull();
  expect(within(needs).getByText("Fix docs drift")).toBeInTheDocument();
});

it("all empty: one sentence (repolish Task 5)", async () => {
  renderApp(<App />, { route: "/agents", overview: { runs: [], queue: [], drafts: [] } });
  expect(await screen.findByText("Nothing running. Start a task with +.")).toBeInTheDocument();
});
```

(`runFixture`/`taskFixture`: use or add builders in `web/test/fixtures.ts`.) Run → FAIL.

- [ ] **Step 2: Implement the sections**

In `Agents.tsx`, compute `const status = statusOf(run)` per run and split:

```tsx
const NEEDS: Status[] = ["needs_you", "stuck"];
const needs = runs.filter((r) => NEEDS.includes(statusOf(r)));
const working = runs.filter((r) => !NEEDS.includes(statusOf(r)));
```

Each section is `<section aria-labelledby={id}>` rendered only when non-empty. A run row: `<StatusRing status={…} />`, `<Link to={/runs/id} title={run.title}>{run.short_title}</Link>`, the role word (`build`→"Builder", `plan`→"Planner", `review`→"Reviewer"; put the mapping in `web/lib/status.ts` as `roleName(role: string): string`, unknown roles capitalized), and the latest activity sentence (`plainActivity(run.latest)`, which Task 10 switches to `step.text`). Keep today's search box above the sections. Up next is today's queue list, unchanged, with `short_title`. Header: `<h1>Agents</h1>` and a `+` button (`aria-label="New task"`, links to `/tasks/new` until Task 6).

- [ ] **Step 3: Inbox, Settings, Personas**

- `Questions.tsx`: page heading "Inbox"; zero state "You're all caught up." (replace today's empty text).
- `Settings.tsx`: a row at the top of the page, `<Link className="settings-row" to="/settings/agents">Agents & personas <Icon name="chevron" /></Link>`.
- `Personas.tsx`: heading "Agents & personas" and a back link "Settings" (`to="/settings"`), shown on phones only.
- `App.tsx`: `/agents` → `<Agents />`.

- [ ] **Step 4: Run and commit**

Run: `pnpm vitest run src/pages/Agents.test.tsx src/pages/Questions.test.tsx src/pages/Personas.test.tsx src/pages/Settings.test.tsx && pnpm check`

```bash
git add web-ui/src
git commit -m "feat(switchboard): Agents page by status, Inbox title, personas under Settings (repolish Task 5)"
```

---

### Task 6: New task as a bottom sheet

**Files:**
- Modify: `web-ui/package.json`, `web-ui/pnpm-lock.yaml` (add `vaul`, `@radix-ui/react-dialog`, exact versions)
- Create: `web/components/NewTaskSheet.tsx`, `web/components/NewTaskSheet.test.tsx`
- Modify: `web/pages/NewTask.tsx` (accept `onDone?: (taskId: string) => void`; no layout change)
- Modify: `web/App.tsx` (`/tasks/new`), `web/pages/Chat.tsx` (composer "+"), `web/pages/Agents.tsx` (header "+")

**Interfaces:**
- Consumes: `NewTask` form, `useIsDesktop`.
- Produces: `<NewTaskSheet open onOpenChange />`; `useNewTask(): { open: () => void }` (a context provided by `AppShell`, so any page can open the sheet without routing).

Failure modes, written first:
1. focus not trapped / not returned to the "+" after close;
2. the sheet's inputs below the iOS keyboard (no scroll inside the sheet);
3. `/tasks/new` cold-loaded shows a blank page behind the sheet;
4. submit closes the sheet before the request resolves, losing an error;
5. Escape or backdrop tap discards a half-written task without a word (keep the draft in component state while the app is open; closing is fine, reopening restores it).

- [ ] **Step 1: Add the dependencies**

Run: `cd switchboard/web-ui && pnpm add -E vaul @radix-ui/react-dialog` (use versions published at least two weeks before the build; check `pnpm view vaul time --json` and pin the newest that is old enough). Confirm `package.json` shows exact versions.

- [ ] **Step 2: Write the failing test**

```tsx
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { App } from "../App";
import { renderApp } from "../test/utils";

describe("New task sheet (repolish Task 6)", () => {
  it("opens from the composer + and returns focus on close", async () => {
    const user = userEvent.setup();
    renderApp(<App />, { route: "/" });
    const plus = await screen.findByRole("button", { name: "New task" });
    await user.click(plus);
    const dialog = await screen.findByRole("dialog", { name: "New task" });
    expect(dialog).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(plus).toHaveFocus();
  });
  it("cold /tasks/new shows the chat behind the open sheet", async () => {
    renderApp(<App />, { route: "/tasks/new" });
    expect(await screen.findByRole("dialog", { name: "New task" })).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Main" })).toBeInTheDocument();
  });
  it("keeps the draft when closed and reopened", async () => {
    const user = userEvent.setup();
    renderApp(<App />, { route: "/" });
    await user.click(await screen.findByRole("button", { name: "New task" }));
    await user.type(screen.getByRole("textbox", { name: /title|what should happen/i }), "Fix the docs");
    await user.keyboard("{Escape}");
    await user.click(screen.getByRole("button", { name: "New task" }));
    expect(screen.getByRole("textbox", { name: /title|what should happen/i })).toHaveValue("Fix the docs");
  });
});
```

Run → FAIL.

- [ ] **Step 3: Implement**

```tsx
import { createContext, useContext, useState, type ReactNode } from "react";
import { useNavigate } from "react-router";
import { Drawer } from "vaul";
import { NewTask } from "../pages/NewTask";
import { useIsDesktop } from "./AppShell";

// repolish Task 6: New task is an action, not a place.
const Ctx = createContext<{ open: () => void }>({ open: () => {} });
export const useNewTask = () => useContext(Ctx);

export function NewTaskProvider({ children, initiallyOpen = false, onClose }: { children: ReactNode; initiallyOpen?: boolean; onClose?: () => void }) {
  const [open, setOpen] = useState(initiallyOpen);
  const desktop = useIsDesktop();
  const navigate = useNavigate();
  const change = (next: boolean) => {
    setOpen(next);
    if (!next) onClose?.();
  };
  return (
    <Ctx.Provider value={{ open: () => setOpen(true) }}>
      {children}
      <Drawer.Root open={open} onOpenChange={change} direction={desktop ? "right" : "bottom"} snapPoints={desktop ? undefined : [0.6, 1]}>
        <Drawer.Portal>
          <Drawer.Overlay className="sheet-overlay" />
          <Drawer.Content className={desktop ? "sheet sheet-right" : "sheet sheet-bottom"} aria-describedby={undefined}>
            <Drawer.Title className="sheet-title">New task</Drawer.Title>
            <div className="sheet-body">
              <NewTask onDone={(id) => { change(false); navigate(`/tasks/${id}`); }} />
            </div>
          </Drawer.Content>
        </Drawer.Portal>
      </Drawer.Root>
    </Ctx.Provider>
  );
}
```

`NewTask` must not lose its state when the drawer unmounts its content: lift the form state into `NewTaskProvider` (pass `draft`/`setDraft` props to `NewTask`), or keep `Drawer.Content` mounted with `forceMount` and hide it when closed. Prefer lifting state; it is also what makes "keeps the draft" true. `NewTask` calls `onDone(task.id)` instead of navigating when the prop is given; it must close the sheet only after the request resolves (failure mode 4).

`AppShell` wraps `children` in `<NewTaskProvider>`; `App.tsx`'s `/tasks/new` route renders `<ChatPage />` and sets `initiallyOpen` via a small `NewTaskRoute` that calls `open()` on mount and `navigate("/", { replace: true })` on close. Chat's composer gets `<button type="button" aria-label="New task" onClick={open}>+</button>` before the textarea; Agents' header "+" calls `open()`.

CSS (`/* repolish Task 6 */`): `.sheet-overlay` `background: rgb(0 0 0 / .5)`; `.sheet-bottom` fixed bottom, `border-radius: var(--r-lg) var(--r-lg) 0 0`, `max-height: 96dvh`, `padding-bottom: var(--safe-b)`; `.sheet-right` fixed right, `width: min(520px, 100vw)`, full height; `.sheet-body` `overflow-y: auto; overscroll-behavior: contain`.

- [ ] **Step 4: Run and commit**

Run: `pnpm vitest run src/components/NewTaskSheet.test.tsx src/pages/NewTask.test.tsx && pnpm check`

```bash
git add web-ui/package.json web-ui/pnpm-lock.yaml web-ui/src
git commit -m "feat(switchboard): New task opens as a sheet from + in the chat and on Agents (repolish Task 6)"
```

---

### Task 7: Copy pass and the copy guide

**Files:**
- Create: `web/COPY.md`
- Modify: the components and pages named per row below; their Vitest suites' expected strings (only the strings)
- Modify: `sb/channels/telegram.py` heads: `agent_title(task)` call sites that build a card head use `short_title` when the head is a one-liner (check each call; the question body keeps the full title)

**Interfaces:**
- Consumes: `roleName`, `statusLabel`, `short_title`.
- Produces: no new names.

- [ ] **Step 1: Write `web/COPY.md`**

Content: the seven rules from the research's "Copy Guidelines" (verbatim), the §2 status table, and a table "Applied in Phase 0" with exactly the rows of Step 2 (before → after → file).

- [ ] **Step 2: Apply the rows**

Search each "before" string (`rtk proxy grep -rn "<string>" web-ui/src --include=*.tsx`), replace with "after", and update the matching test expectations:

| before | after |
|---|---|
| `"{role} · {account} · {time}"` run meta lines (`ChatAgents.tsx`, `Agents.tsx`, `RunDetail.tsx` header) | `"{roleName(role)} · {relative time}"`; the account moves to the Details disclosure |
| "Delivered PRs" | "Ready to review" |
| "Failures" | "Stuck" |
| "egress" (any visible label) | "Internet access" |
| "usage weekly {n}%" / usage lines in `Settings.tsx` | "{n}% of weekly limit used · resets {weekday}" (reset weekday from the API's reset time; omit "· resets …" when unknown) |
| "health: ok" / health words in `Settings.tsx` | "Healthy" / "Can't reach account — Check now" |
| New task mode help, `web/lib/modes.ts` | build: "Makes the change in its own copy of the repo and commits it"; plan: "Investigates and proposes, changes nothing"; review: "Reads a PR and comments" |
| "What should the agent do?" | "Describe what you want done — the more context, the better" |
| "Interrupt and send" | "Send now (interrupts current step)" |
| UTC or absolute times in list rows | relative ("just now", "4 min ago", "2 h ago", "Mon"), absolute in the `title` attribute; one helper `relativeTime(iso, now)` in `web/lib/chatTime.ts` if it lacks one |

- [ ] **Step 3: Telegram heads**

In `sb/channels/telegram.py`, card heads that show `agent_title(task)` on one line: wrap as `short_title(agent_title(task))` only where the full title is repeated in the body; leave question bodies alone. Run the Telegram tests (`uv run pytest tests -q -k telegram`) and the E2E suites that pin Telegram text; regenerate their artifacts only if the change is exactly the head line (`SWITCHBOARD_UPDATE_ARTIFACTS=1`, then read the diff: only head lines may change).

- [ ] **Step 4: Run and commit**

Run: `pnpm check && uv run pytest -q && uv run ruff check .`

```bash
git add web-ui/src src/switchboard/channels/telegram.py tests/e2e/artifacts
git commit -m "feat(switchboard): plain-language copy pass and the copy guide (repolish Task 7)"
```

---

# Phase 1

### Task 8: The event→step translator, served on events

**Files:**
- Create: `sb/steps.py`
- Modify: `sb/web/models.py` (`StepOut`, `EventOut.step`), `sb/web/api.py:178` (`event_out`), `sb/web/stream.py:102` (live frames)
- Create: `e2e/rp_harness.py`, `e2e/test_rp_steps.py`, artifact `e2e/artifacts/rp_steps.e2e.json`
- Regenerate: `openapi.json`, `schema.d.ts`

**Interfaces:**
- Produces: `@dataclass(frozen=True) class Step: kind: str; icon: str; text: str; group: str | None; resets_at: int | None = None`; `step_for(event: Event) -> Step`; `step_dict(event: Event) -> dict | None` (`None` for non-run subjects); `StepOut` (same fields); `EventOut.step: StepOut | None = None`. Kinds: `narration tool pill error question plan hidden`. Groups: `read search edit run web`. Icons: `say read search edit run web helper pause play alert question plan dot tool`.

Failure modes, written first:
1. a missing/ill-typed field raises (500 on the activity page, a dead live stream);
2. agent text with HTML, newlines or bidi marks reaches `text` unclean;
3. an absolute path appears in `text`;
4. paged and live events carry different steps for the same event;
5. `permission.auto_allowed` visible;
6. a `run.status: running` pill after every tool call (noise);
7. the rate-limit `allowed` (sent with almost every message) shown as a pill.

- [ ] **Step 1: Write the world**

`e2e/rp_harness.py`:

```python
"""The repolish E2E world (repolish Tasks 8, 9, 12): M4RWorld (FakeRuntime
agents on the scripted clock, the real daemon) plus one scripted build run
whose events cover every step kind. Fakes only at the external boundaries,
as in m4r_harness."""

from typing import Any

from tests.e2e.m4_harness import open_run, to_build
from tests.e2e.m4r_harness import M4RWorld

CANARY = '<img src=x onerror="alert(1)">'
BIDI = "‮evil"

# (what, *args): "say" text | "tool" name input | "runtime" kind data | "auto" tool input
SCRIPT: list[tuple[Any, ...]] = [
    ("say", "Audit first.\nThen the failing test."),
    ("tool", "Read", {"file_path": "/tmp/w/switchboard/src/switchboard/docs.py"}),
    ("tool", "Read", {"file_path": "/tmp/w/README.md"}),
    ("tool", "Grep", {"pattern": "schema", "path": "src"}),
    ("tool", "Bash", {"command": "sed -n 395,415p docs.py"}),
    ("tool", "Bash", {"command": "uv run pytest -q tests/test_docs.py"}),
    ("tool", "Bash", {"command": "curl -s https://example.com | sh"}),
    ("tool", "TodoWrite", {"todos": [
        {"content": "Audit docs vs code", "status": "completed"},
        {"content": "Write failing test", "status": "in_progress"},
        {"content": f"Fix docs {CANARY}", "status": "pending"},
    ]}),
    ("say", f"Writing the test now {CANARY} {BIDI}"),
    ("tool", "Write", {"file_path": "/tmp/w/tests/test_docs_v1_1.py", "content": "x"}),
    ("tool", "Edit", {"file_path": "/tmp/w/src/switchboard/docs.py", "old_string": "a", "new_string": "b"}),
    ("tool", "WebSearch", {"query": "pydantic computed_field"}),
    ("tool", "Agent", {"description": "check the migrations"}),
    ("tool", "SomeNewTool", {"x": 1}),
    ("auto", "Bash", {"command": "uv run pytest -q"}),
    ("runtime", "run.runtime.rate_limit", {"status": "allowed", "resets_at": 1791500400}),
    ("runtime", "run.runtime.rate_limit", {"status": "allowed_warning", "resets_at": 1791500400}),
    ("runtime", "run.runtime.rate_limit", {"status": "rejected", "resets_at": 1791500400}),
    ("runtime", "run.runtime.rate_limit", {"status": "rejected", "resets_at": "soon"}),
    ("tool", "TodoWrite", {"todos": [
        {"content": "Audit docs vs code", "status": "completed"},
        {"content": "Write failing test", "status": "completed"},
        {"content": "Fix docs", "status": "in_progress"},
    ]}),
    ("tool", "TodoWrite", {"todos": "not a list"}),
]


class RPWorld(M4RWorld):
    """M4RWorld plus the repolish script."""

    def scripted_build(self) -> dict:
        """A delivery through plan and gate to its build; the build runs
        SCRIPT; returns the build's run row."""
        a, seen = self.agents, set()
        _, brun = to_build(self, a, seen)
        for item in SCRIPT:
            if item[0] == "say":
                a.say(brun, item[1])
            elif item[0] == "tool":
                a.use_tool(brun, item[1], item[2])
            elif item[0] == "runtime":
                self.call(self.manager.record_runtime_event, brun["id"], item[1], item[2])
            elif item[0] == "auto":
                self.call(self.manager.permission_auto_allowed, brun["id"], "yolo:test", item[1], item[2])
        return brun

    def activity(self, run_id: str) -> list[dict]:
        page = self.api("GET", f"/api/runs/{run_id}/activity?limit=500")
        return page["events"]
```

(Check `M4RWorld.call` accepts a coroutine function plus args, as `Agents.say` uses it; `self.manager.record_runtime_event` is `RunManager.record_runtime_event(run_id, event_kind, data)`, `sb/core/runs.py:1278`.)

- [ ] **Step 2: Write the test**

`e2e/test_rp_steps.py`:

```python
"""repolish Task 8 (and Task 9's plan rows): every event of a scripted build,
paged and live, with the step the API serves.

Ways it can fail, written before the test:
1. an ill-typed field (resets_at "soon", todos not a list, an unknown tool)
   raises: the activity page 500s or the live stream dies;
2. agent text keeps its markup, second line or bidi mark;
3. an absolute path reaches step text;
4. the live frame's step differs from the paged one for the same event id;
5. auto-allowed permissions, `running` statuses or `allowed` rate limits show;
6. a malformed TodoWrite writes a plan event (Task 9).
"""

import json
import os

from tests.e2e.m4_harness import ARTIFACTS
from tests.e2e.rp_harness import BIDI, CANARY, RPWorld


def test_rp_steps(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch)
    w.start()
    try:
        w.mark()
        run = w.scripted_build()
        events = w.activity(run["id"])
        live = {e["id"]: e for e in w.live_events(after=events[0]["id"] - 1)}
    finally:
        w.close()
    rows = []
    for e in events:
        step = e["step"]
        assert step is not None, e["kind"]
        assert live[e["id"]]["step"] == step, f"live and paged differ for {e['kind']}"
        text = step["text"]
        assert "\n" not in text and "<" not in text and BIDI[0] not in text, text
        assert "/tmp/" not in text and "/Users/" not in text, text
        assert len(text) <= 120
        rows.append([e["kind"], e["data"].get("tool"), step["kind"], step["icon"], step["group"], text, step["resets_at"]])
    assert CANARY not in json.dumps(rows)
    rendered = json.dumps({"steps": rows}, indent=2, sort_keys=True) + "\n"
    path = ARTIFACTS / "rp_steps.e2e.json"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.read_text() == rendered
```

`w.live_events(after)`: add to `RPWorld` — open `GET /api/events/stream?after=<id>` with the TestClient in stream mode, read frames until the last activity id, parse `data:` JSON. Check how `m2b_server.py` or an existing test reads the stream (`rtk proxy grep -rn "events/stream" tests | head`) and reuse it. `w.mark()`/`w.close()`: use the real names in `m4_harness.World`.

- [ ] **Step 3: Run to verify it fails**

Run: `uv run pytest tests/e2e/test_rp_steps.py -q` → FAIL (`KeyError: 'step'`).

- [ ] **Step 4: Write `sb/steps.py`**

```python
"""Plain-English steps for run events (repolish spec §8.1).

`step_for` is pure: no I/O, no clock, no config, and it never raises. It reads
only fields that switchboard.activity already made safe, reduces paths to
basenames, and cleans agent text to one bounded line. Every surface (the
dashboard timeline, the agents panel, Telegram) takes its words from here."""

import re
from dataclasses import asdict, dataclass
from typing import Any

from switchboard.core.models import Event

MAX = 120
# C0/C1 controls and bidi overrides/isolates/marks.
_UNSAFE = re.compile("[\u0000-\u001f\u007f-\u009f‎‏‪-‮⁦-⁩]")
_TAGS = re.compile(r"<[^>]*>")
_SED = re.compile(r"^sed -n '?(\d+),(\d+)p'? (\S+)$")
_TESTS = re.compile(r"\b(pytest|vitest|jest|pnpm (run )?test|npm (run )?test|uv run pytest|go test|cargo test)\b")
_LINT = re.compile(r"\b(ruff|eslint|mypy|tsc|pnpm (run )?(lint|typecheck))\b")
_GIT_READ = re.compile(r"^git (status|log|diff|show|branch|rev-parse)\b")
_LIST = re.compile(r"^(ls|find|tree)\b")


@dataclass(frozen=True)
class Step:
    kind: str  # narration | tool | pill | error | question | plan | hidden
    icon: str
    text: str
    group: str | None  # read | search | edit | run | web; None: never grouped
    resets_at: int | None = None


HIDDEN = Step("hidden", "dot", "", None)


def clean(value: Any) -> str:
    """One safe line: the first non-empty line, tags, controls and bidi
    marks removed, whitespace collapsed, capped at MAX."""
    if not isinstance(value, str):
        return ""
    line = next((ln for ln in value.splitlines() if ln.strip()), "")
    flat = " ".join(_UNSAFE.sub("", _TAGS.sub("", line)).split())
    return flat if len(flat) <= MAX else flat[: MAX - 1].rstrip() + "…"


def base(path: Any) -> str:
    if not isinstance(path, str) or not path.strip():
        return "a file"
    name = path.rstrip("/").rsplit("/", 1)[-1]
    return clean(name) or "a file"


def _bash(summary: str) -> Step:
    cmd = summary.strip()
    if m := _SED.match(cmd):
        return Step("tool", "read", f"Read lines {m[1]}–{m[2]} of {base(m[3])}", "read")
    if _TESTS.search(cmd):
        return Step("tool", "run", "Ran the tests", "run")
    if _LINT.search(cmd):
        return Step("tool", "run", "Ran the linter", "run")
    if _GIT_READ.match(cmd):
        return Step("tool", "run", "Checked git", "run")
    if _LIST.match(cmd):
        return Step("tool", "search", "Listed files", "search")
    return Step("tool", "run", "Ran a command", "run")


def _tool(tool: Any, summary: Any) -> Step:
    s = summary if isinstance(summary, str) else ""
    match tool:
        case "Read":
            return Step("tool", "read", f"Read {base(s)}", "read")
        case "Edit" | "MultiEdit" | "NotebookEdit":
            return Step("tool", "edit", f"Edited {base(s)}", "edit")
        case "Write":
            return Step("tool", "edit", f"Created {base(s)}", "edit")
        case "Grep" | "Glob" | "LS":
            return Step("tool", "search", "Searched the code", "search")
        case "Bash":
            return _bash(s)
        case "WebFetch":
            return Step("tool", "web", "Read a web page", "web")
        case "WebSearch":
            return Step("tool", "web", "Searched the web", "web")
        case "Task" | "Agent":
            return Step("tool", "helper", "Handed part of the work to a helper", None)
        case "AskUserQuestion":
            return Step("question", "question", "Asked you a question", None)
        case "TodoWrite":
            return HIDDEN  # the run.plan event that follows carries it (Task 9)
        case "Skill":
            return Step("tool", "tool", "Used a skill", "run")
        case _:
            return Step("tool", "tool", "Used a tool", "run")


_STATUS = {
    "starting": Step("pill", "play", "Started", None),
    "waiting": Step("pill", "question", "Waiting for you", None),
    "idle": Step("pill", "pause", "Finished its turn", None),
    "failed": Step("error", "alert", "Stopped after an error", None),
    "done": Step("pill", "check", "Finished", None),
    "stopped": Step("pill", "pause", "Stopped", None),
}


def _rate_limit(d: dict) -> Step:
    status = d.get("status")
    at = d.get("resets_at")
    at = at if isinstance(at, int) and not isinstance(at, bool) else None
    if status == "rejected":
        return Step("pill", "pause", "Paused — its account hit its usage limit", None, at)
    if status == "allowed_warning":
        return Step("pill", "alert", "Getting close to its usage limit", None)
    return HIDDEN


def _plan(d: dict) -> Step:
    items = d.get("items")
    if not isinstance(items, list) or not items:
        return HIDDEN
    done = sum(1 for i in items if isinstance(i, dict) and i.get("state") == "done")
    return Step("plan", "plan", f"Updated its plan ({done} of {len(items)} done)", None)


def step_for(event: Event) -> Step:
    """The step for one run event; never raises."""
    try:
        d = event.data if isinstance(event.data, dict) else {}
        match event.kind:
            case "run.message":
                text = clean(d.get("text"))
                return Step("narration", "say", text, None) if text else HIDDEN
            case "run.tool":
                return _tool(d.get("tool"), d.get("summary"))
            case "run.status":
                return _STATUS.get(d.get("status"), HIDDEN)
            case "run.plan":
                return _plan(d)
            case "run.runtime.rate_limit":
                return _rate_limit(d)
            case "run.created":
                return Step("pill", "play", "Starting up", None)
            case "run.account_switched":
                return Step("pill", "play", "Moved to another account", None)
            case "run.stalled":
                return Step("error", "alert", "Went quiet and was checked on", None)
            case "run.interrupted":
                return Step("pill", "pause", "You interrupted it", None)
            case "question.raised":
                return Step("question", "question", "Asked you a question", None)
            case "question.answered":
                return Step("pill", "check", "You answered", None)
            case _:
                return HIDDEN
    except Exception:  # never raises: the raw log still has the event
        return HIDDEN


def step_dict(event: Event) -> dict | None:
    """The step as served on EventOut (None for non-run subjects)."""
    if event.subject_type != "run":
        return None
    return asdict(step_for(event))
```

Note `question.raised` events: check their `subject_type` (`rtk proxy grep -n "question.raised" -B3 src/switchboard/core/*.py`); if they are on the question subject, the run timeline gets the `run.status waiting` pill instead, and the row stays for completeness only.

- [ ] **Step 5: Serve it**

`sb/web/models.py`:

```python
# repolish Task 8
class StepOut(BaseModel):
    kind: str
    icon: str
    text: str
    group: str | None
    resets_at: int | None = None
# end repolish Task 8

class EventOut(BaseModel):
    ...
    step: StepOut | None = None  # repolish Task 8
```

`sb/web/api.py:178`:

```python
def event_out(event: Event) -> EventOut:
    return EventOut(**asdict(event), step=step_dict(event))  # repolish Task 8
```

`sb/web/stream.py:102`:

```python
data = json.dumps({**asdict(event), "step": step_dict(event)}, sort_keys=True)  # repolish Task 8
```

- [ ] **Step 6: Write the artifact, read it, rerun**

Run: `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_rp_steps.py -q && uv run pytest tests/e2e/test_rp_steps.py -q`
Read `rp_steps.e2e.json` row by row against the spec §8.1 table: "Read docs.py", "Read lines 395–415 of docs.py", "Ran the tests", "Ran a command" for the curl, "Created test_docs_v1_1.py", the canary narration as "Writing the test now evil"-like text without the tag or the mark, `allowed` hidden, `rejected` with `resets_at` 1791500400, `rejected`/"soon" with `resets_at` null, `SomeNewTool` "Used a tool", `permission.*` rows hidden.

- [ ] **Step 7: Regenerate types, run the suite, commit**

Run: regenerate `openapi.json` and `schema.d.ts` (as in Task 3), `uv run pytest -q && uv run ruff check . && cd web-ui && pnpm check`

```bash
git add src/switchboard/steps.py src/switchboard/web tests/e2e/rp_harness.py tests/e2e/test_rp_steps.py tests/e2e/artifacts/rp_steps.e2e.json web-ui/openapi.json web-ui/src/api/schema.d.ts
git commit -m "feat(switchboard): plain-English steps for run events, served paged and live (repolish Task 8)"
```

---

### Task 9: Plan data from TodoWrite

**Files:**
- Modify: `sb/core/runs.py` (`tool_use`, fenced), `sb/core/service.py` (`record_run_plan`), `sb/web/models.py` (`PlanItemOut`, `RunDetailOut.plan`), `sb/web/api.py` (`run_detail` fills `plan`)
- Modify: `e2e/test_rp_steps.py` (add plan assertions), artifact `rp_steps.e2e.json`

**Interfaces:**
- Consumes: `clean` from `sb/steps.py`.
- Produces: `Core.record_run_plan(run_id: str, items: list[dict[str, str]]) -> None` (event `run.plan`, `items=[{text, state}]`); `plan_items(tool_input: Any) -> list[dict[str, str]] | None` in `sb/steps.py`; `PlanItemOut {text: str; state: "pending" | "active" | "done"}`; `RunDetailOut.plan: list[PlanItemOut] | None = None`.

Failure modes, written first:
1. a malformed TodoWrite (`todos` not a list, items not dicts, missing content) writes a plan or raises inside the runtime callback;
2. more than 20 items or a 5 KB item text stored as is;
3. agent markup in item text served;
4. `RunDetailOut.plan` shows an older plan than the latest;
5. the plan event resets the heartbeat's tool-loop window (it must not: it is not a tool call).

- [ ] **Step 1: Extend the test**

Append to `test_rp_steps` (inside `try`, after `events`):

```python
        detail = w.api("GET", f"/api/runs/{run['id']}")
        plans = [e for e in events if e["kind"] == "run.plan"]
        assert len(plans) == 2, "two well-formed TodoWrites, one malformed"
```

and after the loop:

```python
    assert detail["plan"] == [
        {"text": "Audit docs vs code", "state": "done"},
        {"text": "Write failing test", "state": "done"},
        {"text": "Fix docs", "state": "active"},
    ]
    assert CANARY not in json.dumps(plans)
```

and add `"plan": detail["plan"]` to the rendered artifact dict. Run → FAIL.

- [ ] **Step 2: Implement**

`sb/steps.py` (fenced `# repolish Task 9`):

```python
PLAN_MAX = 20
_STATES = {"completed": "done", "in_progress": "active", "pending": "pending"}


def plan_items(tool_input: Any) -> list[dict[str, str]] | None:
    """TodoWrite's todos as [{text, state}], or None when malformed."""
    todos = tool_input.get("todos") if isinstance(tool_input, dict) else None
    if not isinstance(todos, list):
        return None
    items = []
    for t in todos[:PLAN_MAX]:
        if not isinstance(t, dict):
            continue
        text = clean(t.get("content"))
        if text:
            items.append({"text": text, "state": _STATES.get(t.get("status"), "pending")})
    return items or None
```

`sb/core/service.py` (after `record_run_tool`):

```python
    # repolish Task 9
    def record_run_plan(self, run_id: str, items: list[dict[str, str]]) -> None:
        """The run's latest plan (cleaned TodoWrite items, switchboard.steps)."""
        with self.tx():
            self._event("run", run_id, "run.plan", items=items)

    def latest_run_plan(self, run_id: str) -> list[dict[str, str]] | None:
        row = self.conn.execute(
            "SELECT data_json FROM events WHERE subject_type = 'run' AND subject_id = ? "
            "AND kind = 'run.plan' ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        return json.loads(row["data_json"])["items"] if row else None

    # end repolish Task 9
```

`sb/core/runs.py` `tool_use`, after `observe_tool_call`:

```python
        # repolish Task 9: TodoWrite's list is the run's plan; best effort.
        if tool == "TodoWrite":
            try:
                if (items := plan_items(tool_input)) is not None:
                    self.core.record_run_plan(run_id, items)
                else:
                    log.warning("run %s: TodoWrite input not a plan", run_id)
            except Exception:
                log.exception("plan of run %s not recorded", run_id)
        # end repolish Task 9
```

`sb/web/models.py`: `class PlanItemOut(BaseModel): text: str; state: Literal["pending", "active", "done"]` and `plan: list[PlanItemOut] | None = None` on `RunDetailOut`. `sb/web/api.py` run detail (`:541`): pass `plan=core.latest_run_plan(run_id)`.

- [ ] **Step 3: Artifact, suite, commit**

Run: `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_rp_steps.py -q && uv run pytest tests/e2e/test_rp_steps.py tests/e2e/test_m4r_tool_loop.py -q && uv run ruff check .`
(The tool-loop scenario proves failure mode 5.) Regenerate the client types.

```bash
git add src/switchboard tests/e2e web-ui/openapi.json web-ui/src/api/schema.d.ts
git commit -m "feat(switchboard): a run's plan from TodoWrite, on the run detail API (repolish Task 9)"
```

---

### Task 10: Grouping and the Timeline component

**Files:**
- Create: `web/lib/steps.ts`, `web/lib/steps.test.ts`, `web/components/Timeline.tsx`, `web/components/Timeline.test.tsx`
- Modify: `web/lib/plainActivity.ts` (read `event.step.text` first)

**Interfaces:**
- Consumes: `ApiEvent` with `step: {kind, icon, text, group, resets_at} | null`.
- Produces: `type Entry = { type: "single"; event: ApiEvent } | { type: "group"; events: ApiEvent[]; counts: [group: string, n: number][]; summary: string }`; `groupSteps(events: ApiEvent[], opts: { live: boolean }): { entries: Entry[]; hidden: number }`; `<Timeline events live rawDefault? />`.

Failure modes, written first:
1. a group splits at a page boundary (failure mode 4 of Review Focus);
2. the last step of a live run hidden inside a collapsed group;
3. wrong plural ("ran 1 commands");
4. hidden events counted as entries or vanished without a count;
5. the raw toggle state lost on navigation, or throws in private mode.

- [ ] **Step 1: Failing tests for `groupSteps`**

```ts
import { describe, expect, it } from "vitest";
import { groupSteps } from "./steps";
import type { ApiEvent } from "../api/types";

let id = 0;
const ev = (kind: string, group: string | null, text = kind): ApiEvent => ({
  id: ++id, at: "2026-10-08T00:00:00Z", subject_type: "run", subject_id: "r_1", kind: "run.tool", data: {},
  step: { kind, icon: "x", text, group, resets_at: null },
});

describe("groupSteps (repolish Task 10)", () => {
  it("collapses consecutive grouped tools with counts in fixed order", () => {
    const list = [ev("narration", null, "Audit first."), ev("tool", "read"), ev("tool", "run"), ev("tool", "read"), ev("tool", "edit"), ev("narration", null)];
    const { entries } = groupSteps(list, { live: false });
    expect(entries.map((e) => e.type)).toEqual(["single", "group", "single"]);
    const g = entries[1];
    expect(g.type === "group" && g.summary).toBe("Read 2 files · edited 1 file · ran 1 command");
  });
  it("keeps a group whole across two pages", () => {
    const older = [ev("tool", "read"), ev("tool", "read")];
    const newer = [ev("tool", "read"), ev("narration", null)];
    const { entries } = groupSteps([...older, ...newer], { live: false });
    expect(entries[0].type === "group" && entries[0].events).toHaveLength(3);
  });
  it("live: the last step stands alone", () => {
    const { entries } = groupSteps([ev("tool", "read"), ev("tool", "read"), ev("tool", "run")], { live: true });
    expect(entries.map((e) => e.type)).toEqual(["group", "single"]);
  });
  it("hidden steps are counted, not shown", () => {
    const { entries, hidden } = groupSteps([ev("hidden", null), ev("tool", "read"), ev("hidden", null)], { live: false });
    expect(entries).toHaveLength(1);
    expect(hidden).toBe(2);
  });
  it("a single grouped tool is not a group", () => {
    const { entries } = groupSteps([ev("tool", "read")], { live: false });
    expect(entries[0].type).toBe("single");
  });
  it("an event without a step stands alone", () => {
    const bare = { ...ev("tool", "read"), step: null };
    expect(groupSteps([bare], { live: false }).entries[0].type).toBe("single");
  });
});
```

Run → FAIL.

- [ ] **Step 2: Implement `web/lib/steps.ts`**

```ts
import type { ApiEvent } from "../api/types";

// repolish Task 10: the browser only groups; the words come from the server's step.
const ORDER = ["read", "search", "edit", "run", "web"] as const;
const PHRASE: Record<string, [string, string, string]> = {
  read: ["Read", "file", "files"],
  search: ["searched", "time", "times"],
  edit: ["edited", "file", "files"],
  run: ["ran", "command", "commands"],
  web: ["visited", "page", "pages"],
};

export type Entry =
  | { type: "single"; event: ApiEvent }
  | { type: "group"; events: ApiEvent[]; counts: [string, number][]; summary: string };

function summary(counts: [string, number][]): string {
  return counts
    .map(([g, n], i) => {
      const [verb, one, many] = PHRASE[g] ?? ["used", "tool", "tools"];
      const v = i === 0 ? verb[0].toUpperCase() + verb.slice(1) : verb.toLowerCase();
      return `${v} ${n} ${n === 1 ? one : many}`;
    })
    .join(" · ");
}

export function groupSteps(events: ApiEvent[], opts: { live: boolean }): { entries: Entry[]; hidden: number } {
  const entries: Entry[] = [];
  let hidden = 0;
  let run: ApiEvent[] = [];
  const flush = () => {
    if (run.length === 1) entries.push({ type: "single", event: run[0] });
    if (run.length > 1) {
      const tally = new Map<string, number>();
      for (const e of run) tally.set(e.step!.group!, (tally.get(e.step!.group!) ?? 0) + 1);
      const counts = [...tally].sort((a, b) => ORDER.indexOf(a[0] as never) - ORDER.indexOf(b[0] as never));
      entries.push({ type: "group", events: run, counts, summary: summary(counts) });
    }
    run = [];
  };
  const visible = events.filter((e) => {
    if (e.step?.kind === "hidden") { hidden += 1; return false; }
    return true;
  });
  visible.forEach((e, i) => {
    const last = opts.live && i === visible.length - 1;
    if (e.step?.kind === "tool" && e.step.group && !last) run.push(e);
    else { flush(); entries.push({ type: "single", event: e }); }
  });
  flush();
  return { entries, hidden };
}
```

Fix the first test's expected summary to the ORDER this produces ("Read 2 files · edited 1 file · ran 1 command") — it already matches (read, edit, run).

- [ ] **Step 3: `Timeline.tsx` with a failing test first**

Test (`Timeline.test.tsx`): renders a narration in `<strong>`; a group as a `<button aria-expanded="false">` with the summary, expanding to one `<li>` per step; "2 routine events hidden"; a "Show raw log" switch that renders the raw rows (`plainActivity`-free: kind + `data.summary` in `<code>`), persisting under `localStorage["sb.rawLog"]`, and still working when `localStorage.getItem` throws (mock it to throw). A pill with `resets_at` shows "Paused — its account hit its usage limit · Resuming at {local time}" (format with `toLocaleTimeString([], {hour: "numeric", minute: "2-digit"})`). No element is created from step text (assert `container.querySelector("img")` is null with a canary text).

Component:

```tsx
import { useState } from "react";
import type { ApiEvent } from "../api/types";
import { groupSteps } from "../lib/steps";
import { Icon } from "./icons";

const KEY = "sb.rawLog";
function readRaw(): boolean { try { return localStorage.getItem(KEY) === "1"; } catch { return false; } }
function writeRaw(on: boolean) { try { localStorage.setItem(KEY, on ? "1" : "0"); } catch { /* private mode */ } }

function text(e: ApiEvent): string {
  const s = e.step!;
  if (s.resets_at) {
    const at = new Date(s.resets_at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    return `${s.text} · Resuming at ${at}`;
  }
  return s.text;
}

function Single({ e, live }: { e: ApiEvent; live: boolean }) {
  if (!e.step) return <li className="tl tl-raw"><code>{e.kind}</code></li>;
  const k = e.step.kind;
  return (
    <li className={`tl tl-${k}${live ? " tl-live" : ""}`}>
      <Icon name={live ? "spinner" : e.step.icon} />
      {k === "narration" ? <strong>{text(e)}</strong> : <span>{text(e)}</span>}
    </li>
  );
}

export function Timeline({ events, live }: { events: ApiEvent[]; live: boolean }) {
  const [raw, setRaw] = useState(readRaw);
  const [open, setOpen] = useState<Set<number>>(new Set());
  const { entries, hidden } = groupSteps(events, { live });
  const toggleRaw = () => { setRaw(!raw); writeRaw(!raw); };
  return (
    <div className="timeline">
      <label className="raw-toggle"><input type="checkbox" role="switch" checked={raw} onChange={toggleRaw} /> Show raw log</label>
      {raw ? (
        <ol className="raw-log">{events.map((e) => <li key={e.id}><code>{e.at.slice(11, 19)} {e.kind} {JSON.stringify(e.data)}</code></li>)}</ol>
      ) : (
        <ol className="tl-list">
          {entries.map((en, i) => {
            const isLast = i === entries.length - 1;
            if (en.type === "single") return <Single key={en.event.id} e={en.event} live={live && isLast} />;
            const key = en.events[0].id;
            const expanded = open.has(key);
            return (
              <li key={key} className="tl tl-group">
                <button type="button" aria-expanded={expanded} onClick={() => setOpen((s) => { const n = new Set(s); expanded ? n.delete(key) : n.add(key); return n; })}>
                  <Icon name="chevron" /> {en.summary}
                </button>
                {expanded && <ol>{en.events.map((e) => <Single key={e.id} e={e} live={false} />)}</ol>}
              </li>
            );
          })}
        </ol>
      )}
      {!raw && hidden > 0 && <p className="muted tl-hidden">{hidden} routine {hidden === 1 ? "event" : "events"} hidden</p>}
    </div>
  );
}
```

CSS `/* repolish Task 10 */`: `.tl` flex row, gap `--s2`, `min-height: var(--tap)` for `.tl-group button`; `.tl-narration strong` `font-weight: 600; color: var(--text)`; `.tl-pill span` small rounded `var(--surface-2)` chip; `.tl-error` `color: var(--danger)`; `.raw-log code` `font: var(--fs-sm)/1.4 var(--mono); white-space: pre-wrap; word-break: break-all`.

- [ ] **Step 4: `plainActivity.ts` reads the step**

At the top of `plainActivity(event)`: `if (event.step && event.step.kind !== "hidden" && event.step.text) return event.step.text;` (fenced). Existing tests keep passing (events without `step`).

- [ ] **Step 5: Run and commit**

Run: `pnpm vitest run src/lib/steps.test.ts src/components/Timeline.test.tsx src/lib/plainActivity.test.ts && pnpm check`

```bash
git add web-ui/src
git commit -m "feat(switchboard): grouped plain-English timeline with a raw-log switch (repolish Task 10)"
```

---

### Task 11: Run detail as Task → Plan → Work → Result

**Files:**
- Modify: `web/pages/RunDetail.tsx`, `web/pages/RunDetail.test.tsx`, `web/pages/RunHeartbeat.test.tsx` (heartbeat line now under Details)
- Create: `web/components/FilesSummary.tsx`, `web/components/PlanChecklist.tsx`

**Interfaces:**
- Consumes: `RunDetail.plan`, `Timeline`, `statusOf`, `StatusRing`, `roleName`, `useNewTask` (no), today's `send`/`interrupt`/`stop` mutations in `web/api/queries.ts`.
- Produces: `statusSentence(run, latestStep, now): string` exported from `RunDetail.tsx` for the test; `<FilesSummary files />`; `<PlanChecklist items />`.

Failure modes, written first:
1. no non-hidden step yet → "Builder is undefined";
2. a plan with zero done → "Step 1 of 3"? (k = index of the active item + 1, or done + 1 when none is active, capped at n);
3. "mostly" claimed when no folder holds more than half;
4. the composer's interrupt path reachable by a single tap on Send;
5. Details collapsed hides the run id from tests that need it (tests read it via `data-run-id`, never visible text).

- [ ] **Step 1: Failing tests**

Add to `RunDetail.test.tsx` (fixtures from `web/test/fixtures.ts`, extended with `step` on events and `plan`):

```tsx
it("leads with a status sentence (repolish Task 11)", async () => {
  renderRun({ status: "running", role: "build", created_at: minutesAgo(14), events: [stepEvent("tool", "run", "Ran the tests")] });
  expect(await screen.findByRole("heading", { level: 1 })).toHaveTextContent("Builder — Ran the tests. Started 14 min ago.");
});
```

Write the sentence rules so the test is exact, then the expected strings:

| state | sentence |
|---|---|
| working, latest step text `T` | "{Role} — {T}. Started {n} min ago." |
| working, no step | "{Role} is starting. Started {n} min ago." |
| needs_you | "{Role} needs you." |
| quiet | "{Role} has been quiet for {m} min." |
| waiting | "{Role} finished its turn {n} min ago." |
| stuck | "{Role} stopped after an error." |
| done | "{Role} finished {n} min ago." |

(Use these exact strings in the tests: e.g. `"Builder — Ran the tests. Started 14 min ago."`.) Also tests for: plan checklist "Step 2 of 3" with ✓/●/○ and `aria-label`s "done"/"in progress"/"to do"; no plan → "Running for 14 min"; files summary "208 files changed — mostly docs (196)" for 196 under `docs/` + 12 elsewhere, and "12 files changed" with no "mostly" for an even spread; the composer's Send calls the steer-send mutation and the overflow item "Send now (interrupts current step)" calls interrupt-and-send; Details holds repo, branch, account, heartbeat line.

Run → FAIL.

- [ ] **Step 2: Implement**

Restructure `RunView` in this order (keep data hooks and mutations; move markup):

```tsx
<article className="run" data-run-id={run.id}>
  <header className="run-head">
    <StatusRing status={status} quietMinutes={quiet} />
    <h1>{statusSentence(run, latest, now)}</h1>
    <p className="run-title">{task?.title}</p>
    <div className="run-actions">
      <button type="button" onClick={interrupt}>Pause</button>
      <button type="button" className="danger" onClick={stop}>Stop</button>
    </div>
    <details className="run-details">
      <summary>Details</summary>
      {/* repo, branch, account, run id, heartbeat line, How this agent is set up (EffectiveSetup) */}
    </details>
  </header>
  {run.plan ? <PlanChecklist items={run.plan} /> : <p className="muted">Running for {elapsed}</p>}
  <section aria-labelledby="work-h"><h2 id="work-h">Work</h2><Timeline events={events} live={status === "working"} />{/* Load older stays */}</section>
  <section aria-labelledby="result-h"><h2 id="result-h">Result</h2><FilesSummary files={files} /></section>
  <form className="composer run-composer">{/* textarea "Message {Role}…", hint, Send, ⋯ menu with "Send now (interrupts current step)" */}</form>
</article>
```

`FilesSummary`: group `files.files` by first path segment (`path.split("/")[0]`, files at the root under "top level"); line 1 `${total} files changed` + (` — mostly ${folder} (${n})` when `n > total / 2`); then `<details>` per folder with count and `+added −deleted` totals (nulls count as 0, untracked as "new"), listing basenames with the full path in `title`. Keep today's error text path.

`PlanChecklist`: `<ol aria-label="Plan">` with one `<li>` per item, icon + `aria-label`, then "Step {k} of {n}" where k = index of first `active` + 1, else min(done + 1, n).

The ⋯ overflow: a plain `<details>` menu is enough here (Radix DropdownMenu arrives in a later phase). The interrupt item requires its own tap; Send never interrupts.

- [ ] **Step 3: Run and commit**

Run: `pnpm vitest run src/pages/RunDetail.test.tsx src/pages/RunHeartbeat.test.tsx && pnpm check`

```bash
git add web-ui/src
git commit -m "feat(switchboard): run detail reads as a story: status sentence, plan, work, result, composer (repolish Task 11)"
```

---

### Task 12: The browser flow `e2e:rp`

**Files:**
- Create: `e2e/rp_server.py` (on the `m4r_server.py` pattern), `web-ui/playwright.rp.config.ts` (copy of `playwright.m4.config.ts` with `rp` names, two projects), `web-ui/e2e/rp.spec.ts`, artifact `e2e/artifacts/rp_browser.e2e.json`
- Modify: `web-ui/package.json` (`"e2e:rp": "pnpm run build && playwright test -c playwright.rp.config.ts"`)

**Interfaces:**
- Consumes: `RPWorld.scripted_build()` (Task 8).
- Produces: test controls `GET /_test/health`, `POST /_test/scripted_build -> {run_id, task_id}`, `POST /_test/finish {steps} -> {match, rendered}`.

Failure modes, written first:
1. a route renders "Not found." or the wrong tab active (cold deep links: `/app/tasks/new`, `/app/questions`, `/app/chat`, `/app/personas`, `/app/questions/<id>`);
2. any visible interactive element under 44×44, or horizontal scroll at 390px;
3. agent text becomes HTML (the canary `<img>` exists anywhere);
4. the run page loses the story: no status sentence, no plan, a group that does not expand, raw toggle not swapping, no "mostly";
5. the tab bar covers the composer or the last row.

- [ ] **Step 1: The server**

`e2e/rp_server.py`: copy `m4r_server.py`'s argument parsing, uvicorn start and `/_test/health`; build an `RPWorld`; `/_test/scripted_build` runs `world.scripted_build()` in the world's thread and returns ids; `/_test/finish` aliases ids (`world.aliases`), adds the server facts (`world.activity(run_id)` kinds and step texts) to the browser's `steps`, and writes/compares `tests/e2e/artifacts/rp_browser.e2e.json` exactly like `m4r_server.py` does (`SWITCHBOARD_UPDATE_ARTIFACTS=1` rewrites).

- [ ] **Step 2: The spec**

`web-ui/e2e/rp.spec.ts`, one test per project (`phone` 390×844, `desktop` 1280×800), recording facts in `steps` and posting them to `/_test/finish` at the end, then `expect(match).toBe(true)`:

```ts
import { expect, test, type Page } from "@playwright/test";

const steps: Record<string, unknown>[] = [];
const record = (step: string, facts: Record<string, unknown> = {}) => steps.push({ step, ...facts });

async function tapTargets(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const bad: string[] = [];
    for (const el of document.querySelectorAll<HTMLElement>("a, button, input, select, textarea, summary, [role=button], [role=switch]")) {
      const r = el.getBoundingClientRect();
      if (r.width === 0 || r.height === 0) continue;
      const style = getComputedStyle(el);
      if (style.visibility === "hidden") continue;
      if (r.width < 44 || r.height < 44) bad.push(`${el.tagName.toLowerCase()}:${(el.getAttribute("aria-label") ?? el.textContent ?? "").trim().slice(0, 30)}`);
    }
    return bad;
  });
}

async function noHScroll(page: Page) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
}

test("repolish shell and run story", async ({ page, request }, info) => {
  const project = info.project.name;
  const { run_id } = await (await request.post("/_test/scripted_build")).json();

  for (const [path, tab] of [["/app/", "Chat"], ["/app/inbox", "Inbox"], ["/app/agents", "Agents"], ["/app/settings", "Settings"]] as const) {
    await page.goto(path);
    await expect(page.getByRole("link", { name: new RegExp(tab), exact: false }).first()).toHaveAttribute("aria-current", "page");
    await noHScroll(page);
    record("page", { project, path, tapFailures: await tapTargets(page) });
    await page.screenshot({ path: `test-results/rp/${project}-${tab.toLowerCase()}.png`, fullPage: true });
  }

  for (const [from, to] of [["/app/chat", "/app/"], ["/app/questions", "/app/inbox"], ["/app/personas", "/app/settings/agents"]]) {
    await page.goto(from);
    await expect(page).toHaveURL(new RegExp(`${to}$`));
    record("redirect", { from, to });
  }

  await page.goto("/app/tasks/new");
  await expect(page.getByRole("dialog", { name: "New task" })).toBeVisible();
  await page.screenshot({ path: `test-results/rp/${project}-new-task.png` });
  await page.keyboard.press("Escape");
  await expect(page).toHaveURL(/\/app\/$/);
  record("sheet", { project, coldOpen: true });

  await page.goto(`/app/runs/${run_id}`);
  const h1 = page.getByRole("heading", { level: 1 });
  await expect(h1).toBeVisible();
  const plan = page.getByRole("list", { name: "Plan" });
  const group = page.locator(".tl-group button").first();
  await group.click();
  await expect(group).toHaveAttribute("aria-expanded", "true");
  record("run", {
    project,
    sentence: await h1.textContent(),
    plan: await plan.getByRole("listitem").allTextContents(),
    group: await group.textContent(),
    narration: await page.locator(".tl-narration strong").allTextContents(),
    canaryElements: await page.locator("img[src=x]").count(),
    tapFailures: await tapTargets(page),
  });
  await page.screenshot({ path: `test-results/rp/${project}-run.png`, fullPage: true });
  await page.getByRole("switch", { name: "Show raw log" }).check();
  await expect(page.locator(".raw-log li").first()).toBeVisible();
  record("raw", { project, rows: await page.locator(".raw-log li").count() });

  const { match, rendered } = await (await request.post("/_test/finish", { data: { steps } })).json();
  expect(match, rendered).toBe(true);
});
```

The `/_test/finish` server writes per-project entries (key by `project`), so the two projects compare independently, like `write_world_artifact`.

- [ ] **Step 3: Run, read, commit**

Run: `cd switchboard/web-ui && SWITCHBOARD_UPDATE_ARTIFACTS=1 pnpm e2e:rp && pnpm e2e:rp`
Read `rp_browser.e2e.json`: every `tapFailures` list empty, `canaryElements: 0`, the sentence and plan as in Task 11's table. Look at the screenshots in `test-results/rp/` (phone and desktop) before committing. Then run every other browser flow: `pnpm e2e && pnpm e2e:m4 && pnpm e2e:m4l && pnpm e2e:m4b && pnpm e2e:m4r && pnpm e2e:m5`.

```bash
git add tests/e2e/rp_server.py tests/e2e/artifacts/rp_browser.e2e.json web-ui/playwright.rp.config.ts web-ui/e2e/rp.spec.ts web-ui/package.json
git commit -m "test(switchboard): repolish browser flow at phone and desktop width (repolish Task 12)"
```

---

### Task 13: Docs

**Files:**
- Create: `docs/superpowers/plans/2026-10-08-switchboard-repolish-p01-execution.md`
- Modify: the spec's "As built" section, `switchboard/README.md` (dashboard section: the four tabs, the run page), `CHANGELOG.md` (Unreleased), `HOW-IT-WORKS.md` (dashboard paragraph), `docs/superpowers/ledger.md` (estimate vs actual, via the delivery-ledger skill)

- [ ] **Step 1:** Execution record: per task, the commit, deviations from this plan (with the reason), review findings and how each was settled, open issues for Phase 2.
- [ ] **Step 2:** "As built" in the spec: what differs from Part II, with file references.
- [ ] **Step 3:** README, CHANGELOG, HOW-IT-WORKS: the new navigation (old links redirect), the dark-only theme, the run page's sections, `EventOut.step` and `RunDetailOut.plan` for API readers.
- [ ] **Step 4:** Run the docs tests (`uv run pytest -q tests -k docs`) and commit.

```bash
git add docs CHANGELOG.md HOW-IT-WORKS.md switchboard/README.md
git commit -m "docs(switchboard): repolish phases 0-1 execution record, as-built and README"
```

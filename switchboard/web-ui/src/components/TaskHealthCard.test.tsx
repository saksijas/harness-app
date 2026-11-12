/*
 * M4R Task 13: the task page's Health card (spec §12, R25). Failure modes
 * pinned here (written before the card existed):
 * 1. A task with no M4R data (zeros, the caps in force, empty lists) is an
 *    error, a blank card, or NaN / Infinity bars.
 * 2. A cap turned off divides by zero or reads as a cap of 0; a bar past its
 *    cap overflows its track instead of showing full and marked over.
 * 3. Units drift from Telegram's: tokens not in millions with one decimal,
 *    dollars not with two, minutes not as minutes; an incomplete cost or an
 *    extension is not said.
 * 4. A hook's output tail (builder-influenced) or a stall detail becomes
 *    HTML; a long tail has no place to wrap.
 * 5. An older server (404 on /health) puts an alert on the task page.
 * 6. (M4R final fix P) A real API error (500, a dropped connection) reads as
 *    no card at all, as if the task had no health: it must say "Could not
 *    load health" (and keep 5: a 404 stays silent).
 */
import { screen, within } from "@testing-library/react";
import { expect, test } from "vitest";
import type { TaskHealth } from "../api/types";
import { json, mockApi, renderPage } from "../test/utils";
import { TaskHealthCard } from "./TaskHealthCard";

const PATH = "GET /api/tasks/t_1/health";
const EVIL = "<img src=x onerror=alert(1)>";

function health(overrides: Partial<TaskHealth> = {}): TaskHealth {
  return {
    task_id: "t_1",
    budget: {
      minutes: { used: 0, cap: 180, extended: 0 },
      tokens: { used: 0, cap: 20_000_000, extended: 0 },
      cost_usd: { used: 0, cap: 60, extended: 0 },
      cost_complete: true,
      cost_note: null,
      extend_percent: 50,
      cap_question_id: null,
    },
    top_runs: [],
    stalls: [],
    hook_runs: [],
    hook_runs_total: 0,
    ...overrides,
  };
}

function meters(): Record<string, [string | null, string | null, string]> {
  const out: Record<string, [string | null, string | null, string]> = {};
  for (const m of screen.getAllByRole("meter")) {
    const name = m.getAttribute("aria-label") ?? "";
    out[name] = [
      m.getAttribute("aria-valuenow"),
      m.getAttribute("aria-valuemax"),
      (m.querySelector(".ui-spend-fill") as HTMLElement | null)?.style.width ?? "",
    ];
  }
  return out;
}

test("a task with nothing recorded reads zeros against its caps", async () => {
  mockApi({ [PATH]: () => json(health()) });
  renderPage(<TaskHealthCard taskId="t_1" />);
  const card = await screen.findByRole("region", { name: "Health" });
  expect(within(card).getByText("0 min of 180 min")).toBeInTheDocument();
  expect(within(card).getByText("0 of 20.0M")).toBeInTheDocument();
  expect(within(card).getByText("$0.00 of $60.00")).toBeInTheDocument();
  expect(meters()).toEqual({
    "Agent time": ["0", "180", "0%"],
    Tokens: ["0", "20000000", "0%"],
    Cost: ["0", "60", "0%"],
  });
  expect(within(card).getByText("No stalls.")).toBeInTheDocument();
  expect(within(card).getByText("No hook runs.")).toBeInTheDocument();
  expect(card.textContent).not.toMatch(/NaN|Infinity|undefined/);
});

test("used, caps in force, extensions, an off cap and an incomplete cost", async () => {
  mockApi({
    [PATH]: () =>
      json(
        health({
          budget: {
            minutes: { used: 190.5, cap: 180, extended: 0 },
            tokens: { used: 1_260_000, cap: 30_000_000, extended: 10_000_000 },
            cost_usd: { used: 6.2, cap: null, extended: 0 },
            cost_complete: false,
            cost_note: "cost incomplete: Codex unpriced",
            extend_percent: 50,
            cap_question_id: "q_9",
          },
          top_runs: [
            { run_id: "r_1", step_kind: "build", runtime: "claude", account: "claude-a",
              tokens: 900_000, cost_usd: 4.1 },
            { run_id: "r_2", step_kind: null, runtime: "codex", account: "codex-a",
              tokens: 360_000, cost_usd: null },
          ],
        }),
      ),
  });
  renderPage(<TaskHealthCard taskId="t_1" />);
  const card = await screen.findByRole("region", { name: "Health" });
  expect(within(card).getByText("190.5 min of 180 min")).toBeInTheDocument();
  expect(within(card).getByText("1.3M of 30.0M (extended by 10.0M)")).toBeInTheDocument();
  expect(within(card).getByText("$6.20 · no cap")).toBeInTheDocument();
  expect(within(card).getByText("cost incomplete: Codex unpriced")).toBeInTheDocument();
  const m = meters();
  expect(m["Agent time"]).toEqual(["180", "180", "100%"]); // 086 T9: aria-valuenow is clamped to the cap; the text keeps 190.5
  expect(within(card).getByText("Over cap")).toBeInTheDocument();
  expect(m.Tokens).toEqual(["1260000", "30000000", "4%"]);
  expect(m.Cost).toBeUndefined(); // no cap, no bar
  const link = within(card).getByRole("link", { name: "The cap question is waiting" });
  expect(link).toHaveAttribute("href", "/questions/q_9");
  const top = within(card).getByRole("list", { name: "Top runs by tokens" });
  // M4R final fix P (deliberate change): under a million is a whole number
  // ("900,000"), no longer "0.9M".
  expect(within(top).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
    "Build · claude-a · 900,000 tokens · r_1",
    "Manual run · codex-a · 360,000 tokens · r_2",
  ]);
});

test("stalls and hook runs, with the output tail as text", async () => {
  const tail = `${EVIL}\n${"x".repeat(300)}`;
  mockApi({
    [PATH]: () =>
      json(
        health({
          stalls: [
            { id: "stl_1", run_id: "r_1", step_id: "st_1", lineage: "st_1", seq: 1, cause: "silent",
              underlying: null, detail: "no output, tool call or worktree change for 20 min",
              recommended: "retry_step", outcome: "restarted", question_id: null,
              restart_step_id: "st_2", created_at: "2026-10-05T09:20:00+00:00" },
            { id: "stl_2", run_id: "r_2", step_id: "st_2", lineage: "st_1", seq: 2, cause: "usage_limit",
              underlying: "silent", detail: `${EVIL} for 20 min`, recommended: "retry_step",
              outcome: "asked", question_id: "q_2", restart_step_id: null,
              created_at: "2026-10-05T09:40:00+00:00" },
          ],
          hook_runs: [
            { id: "hr_1", hook: "prepare", phase: "before_run", fatal: true, outcome: "ok",
              exit_code: 0, duration_ms: 1200, output_tail: "", step_id: "st_1", run_id: null,
              started_at: "2026-10-05T09:00:00+00:00", finished_at: "2026-10-05T09:00:01+00:00" },
            { id: "hr_2", hook: "collect-logs", phase: "after_run", fatal: false, outcome: "failed",
              exit_code: 2, duration_ms: 360, output_tail: tail, step_id: "st_1", run_id: "r_1",
              started_at: "2026-10-05T09:20:00+00:00", finished_at: "2026-10-05T09:20:01+00:00" },
          ],
          hook_runs_total: 60,
        }),
      ),
  });
  renderPage(<TaskHealthCard taskId="t_1" />);
  const stalls = await screen.findByRole("list", { name: "Stalls" });
  const rows = within(stalls).getAllByRole("listitem");
  expect(within(rows[0] as HTMLElement).getByText("#1 silent · restarted")).toBeInTheDocument();
  expect(within(rows[1] as HTMLElement).getByText("#2 usage_limit (silent) · asked")).toBeInTheDocument();
  expect(within(rows[1] as HTMLElement).getByText(`${EVIL} for 20 min`)).toBeInTheDocument();
  expect(within(rows[1] as HTMLElement).getByRole("link", { name: "Its question" })).toHaveAttribute(
    "href",
    "/questions/q_2",
  );
  const hooks = screen.getByRole("list", { name: "Hook runs" });
  const items = within(hooks).getAllByRole("listitem");
  expect(items.map((li) => li.querySelector("p")?.textContent)).toEqual([
    "prepare · before_run · fatal · ok · 1.2 s",
    "collect-logs · after_run · failed (exit 2) · 0.4 s",
  ]);
  const pre = (items[1] as HTMLElement).querySelector("pre") as HTMLElement;
  expect(pre.textContent).toBe(tail);
  expect(pre).toHaveClass("tail");
  expect(document.querySelector("img, script")).toBeNull();
  expect(screen.getByText("Showing the newest 2 of 60 hook runs.")).toBeInTheDocument();
});

test("an older server without the health route shows nothing", async () => {
  const calls = mockApi({});
  const { container } = renderPage(<TaskHealthCard taskId="t_1" />);
  await screen.findByTestId("location");
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(calls.some((c) => c.path === "/api/tasks/t_1/health")).toBe(true);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(container.querySelector("section")).toBeNull();
});

test("an API error says it could not load health, not nothing", async () => {
  mockApi({ [PATH]: () => json({ detail: "boom" }, 500) });
  renderPage(<TaskHealthCard taskId="t_1" />);
  const card = await screen.findByRole("region", { name: "Health" });
  expect(within(card).getByText("Could not load health")).toBeInTheDocument();
  expect(card.textContent).not.toMatch(/No stalls|No hook runs|Agent time|no data/i);
  expect(screen.queryByRole("meter")).toBeNull();
});

test("a dropped connection says it could not load health too", async () => {
  mockApi({
    [PATH]: () => {
      throw new TypeError("Failed to fetch");
    },
  });
  renderPage(<TaskHealthCard taskId="t_1" />);
  expect(await screen.findByText("Could not load health")).toBeInTheDocument();
});

/*
 * M4R Task 13: the run page's heartbeat line (spec §12). Failure modes
 * pinned here (written before the code):
 * 1. A run with no heartbeat (before M4R, or never probed) shows a made-up
 *    line, "null min" or an error.
 * 2. The line counts minutes on the browser's clock instead of the server's
 *    (Core's scripted clock in the E2E world): it must show the server's
 *    `minutes_since_*` as given.
 * 3. A run with no open tool says "running: null"; the CPU trend or the
 *    stall count is dropped.
 */
import { screen } from "@testing-library/react";
import { expect, test } from "vitest";
import type { RunHeartbeat } from "../api/types";
import { run, task } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { RunDetail } from "./RunDetail";

function beat(overrides: Partial<RunHeartbeat> = {}): RunHeartbeat {
  return {
    last_output_at: "2026-10-05T09:06:00+00:00",
    last_tool_at: "2026-10-05T09:06:00+00:00",
    last_git_change_at: "2026-10-05T09:00:00+00:00",
    minutes_since_output: 9,
    minutes_since_tool: 2,
    minutes_since_git_change: 14,
    open_tool: { name: "Bash", minutes: 6 },
    open_tools: 1,
    cpu: "advancing",
    git_probe: "ok",
    stalls: 1,
    updated_at: "2026-10-05T09:14:00+00:00",
    ...overrides,
  };
}

function open(heartbeat: RunHeartbeat | null) {
  mockApi({
    "GET /api/runs/r_1": () => json({ ...run(), events: [], heartbeat }),
    "GET /api/tasks/t_1": () => json({ ...task({ status: "active" }), runs: [run()], events: [] }),
    "GET /api/runs/r_1/activity": () => json({ events: [], next_before: null }),
    "GET /api/runs/r_1/files": () => json({ base: null, total: 0, error: null, files: [] }),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
  });
  return renderPage(<RunDetail />, { path: "/runs/r_1", route: "/runs/:runId" });
}

test("the heartbeat line names the last tool, the last change and the open tool", async () => {
  open(beat());
  const line = await screen.findByLabelText("Heartbeat");
  expect(line).toHaveTextContent(
    "last output 9 min ago · last tool 2 min ago · last change 14 min ago · running: Bash 6 min, CPU advancing · 1 stall",
  );
});

test("no open tool, nothing measured, no stalls", async () => {
  open(
    beat({
      open_tool: null,
      open_tools: 0,
      cpu: "unknown",
      stalls: 0,
      minutes_since_git_change: null,
      last_git_change_at: null,
    }),
  );
  const line = await screen.findByLabelText("Heartbeat");
  expect(line).toHaveTextContent("last output 9 min ago · last tool 2 min ago · no tool running");
  expect(line.textContent).not.toMatch(/null|undefined|NaN|stall/);
});

test("a run with no heartbeat has no line", async () => {
  open(null);
  expect(await screen.findByLabelText("Worker")).toBeInTheDocument();
  expect(screen.queryByLabelText("Heartbeat")).toBeNull();
});

// 083 T6 fix round 1: Chat and Sessions have real empty states, and every error
// they show offers Retry, keeping what the person typed. Ways it can fail,
// written first:
// 1. an empty conversation is a blank screen;
// 2. a failed "Load older" says why but offers no way to try again;
// 3. a failed send in a session's composer has no Retry, or Retry loses the text;
// 4. a file that could not be shown has no Retry.
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import type { TreeSession } from "../api/types";
import { message } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { FileView } from "../components/workspace/FileView";
import { SessionComposer } from "../components/workspace/SessionComposer";
import { Chat } from "./Chat";

test("an empty conversation says so", async () => {
  mockApi({ "GET /api/conversation": () => json({ messages: [], next_before: null, orchestrator_on: true }) });
  renderPage(<Chat />);
  expect(await screen.findByRole("heading", { name: "No messages yet." })).toBeInTheDocument();
});

test("a failed Load older offers Retry, and Retry loads it", async () => {
  let fail = true;
  mockApi({
    "GET /api/conversation": (_b, url) =>
      url.searchParams.get("before") === "m_2"
        ? fail
          ? json({ detail: "database is busy" }, 500)
          : json({ messages: [message({ id: "m_0", text: "much earlier" })], next_before: null, orchestrator_on: true })
        : json({ messages: [message({ id: "m_2", text: "hello" })], next_before: "m_2", orchestrator_on: true }),
  });
  renderPage(<Chat />);
  await userEvent.click(await screen.findByRole("button", { name: "Load older" }));
  const retry = await screen.findByRole("button", { name: /Retry/ });
  fail = false;
  await userEvent.click(retry);
  expect(await screen.findByText("much earlier")).toBeInTheDocument();
});

const session: TreeSession = {
  run_id: "r_1", agent_id: null, role: "build", runtime: "claude", state: "running",
  quiet_minutes: 0, age_seconds: 5, last_line: "", permission_mode: "asks",
};

test("a failed send in a session keeps the text; Retry sends it", async () => {
  let fail = true;
  const calls = mockApi({
    "GET /api/tasks/t_1/control": () => json({ task_id: null, can_take_over: false, paused: false, by: null, publishing: false }),
    "POST /api/runs/r_1/send": () => (fail ? json({ detail: "the agent is busy" }, 409) : json({ status: "sent" })),
  });
  renderPage(<SessionComposer session={session} taskId="t_1" label="the builder" />);
  const box = await screen.findByRole("textbox");
  await userEvent.type(box, "add a test{Enter}");
  const retry = await screen.findByRole("button", { name: /Retry/ });
  expect(box).toHaveValue("add a test");
  fail = false;
  await userEvent.click(retry);
  await waitFor(() => expect(box).toHaveValue(""));
  expect(calls.filter((c) => c.method === "POST" && c.path === "/api/runs/r_1/send").map((c) => c.body)).toEqual([
    { text: "add a test", mode: "queue" },
    { text: "add a test", mode: "queue" },
  ]);
});

test("a file that could not be shown offers Retry", async () => {
  let fail = true;
  mockApi({
    "GET /api/worktrees/file": () =>
      fail ? json({ detail: "worktree busy" }, 500) : json({ path: "src/a.py", text: "x = 1", start_line: 1, line: 1, total_lines: 1 }),
  });
  Element.prototype.scrollIntoView = () => {};
  renderPage(<FileView taskId="t_1" path="src/a.py" line={1} />);
  const retry = await screen.findByRole("button", { name: /Retry/ });
  fail = false;
  await userEvent.click(retry);
  expect(await screen.findByText("x = 1")).toBeInTheDocument();
});

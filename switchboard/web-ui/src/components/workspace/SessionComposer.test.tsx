/*
 * workspace Task 7: the session's composer and its controls (spec
 * 2026-10-28-workspace-ui §3, §4, §5; Look failure modes 7 and 8 at the
 * component level, the browser half is e2e/look-workspace.spec.ts).
 *
 * Ways it can fail, written before the component:
 * 1. a message sent twice on a double tap or a double Enter;
 * 2. an empty message sent; Shift+Enter sends instead of a new line;
 * 3. a failed send loses the text, or says nothing;
 * 4. "Interrupt and send" sends in queue mode;
 * 5. Stop or End session without a confirm, or Keep it still stopping;
 * 6. Take over shown on a manual task, or without a confirm; Hand back not
 *    shown once the task is taken over;
 * 7. an ended session still offers a composer;
 * 8. the permission chip shows a word the run does not have.
 */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { TreeSession } from "../../api/types";
import { json, mockApi, renderPage, type Call } from "../../test/utils";
import { PermissionChip } from "./PermissionChip";
import { SessionComposer } from "./SessionComposer";

afterEach(() => vi.unstubAllGlobals());

const session = (over: Partial<TreeSession> = {}): TreeSession => ({
  run_id: "r_1",
  agent_id: null,
  role: "build",
  runtime: "claude",
  state: "running",
  quiet_minutes: 0,
  age_seconds: 5,
  last_line: "",
  permission_mode: "asks",
  ...over,
});
const MANUAL = { task_id: null, can_take_over: false, paused: false, by: null, publishing: false };
const COMPOSED = { task_id: "t_parent", can_take_over: true, paused: false, by: null, publishing: false };

function open(over: Partial<TreeSession> = {}, control: object = MANUAL, routes: Record<string, () => Response> = {}) {
  let state = control;
  const calls = mockApi({
    "GET /api/tasks/t_1/control": () => json(state),
    "POST /api/runs/r_1/send": () => json({ status: "sent" }),
    "POST /api/runs/r_1/interrupt": () => json({}),
    "POST /api/runs/r_1/stop": () => json({}),
    "POST /api/tasks/t_1/take-over": () => {
      state = { ...state, paused: true, by: "operator" };
      return json({ task_id: "t_parent", paused: true, by: "operator" });
    },
    "POST /api/tasks/t_1/hand-back": () => {
      state = { ...state, paused: false, by: null };
      return json({ task_id: "t_parent", paused: false, by: "operator" });
    },
    ...routes,
  });
  renderPage(<SessionComposer session={session(over)} taskId="t_1" label="the builder" />);
  return calls;
}
const posts = (calls: Call[], end: string) =>
  calls.filter((c) => c.method === "POST" && c.path.endsWith(end));

describe("sending", () => {
  it("1, 2. one send per message; Enter sends, Shift+Enter is a new line; empty never", async () => {
    const calls = open();
    const box = await screen.findByRole("textbox", { name: "Message the builder" });
    const send = screen.getByRole("button", { name: "Send" });
    expect(send).toBeDisabled();
    await userEvent.type(box, "first{Shift>}{Enter}{/Shift}line");
    expect(box).toHaveValue("first\nline");
    fireEvent.click(send);
    fireEvent.click(send);
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(box).toHaveValue(""));
    expect(posts(calls, "/send")).toHaveLength(1);
    expect(posts(calls, "/send")[0]!.body).toEqual({ text: "first\nline", mode: "queue" });
    await userEvent.type(box, "second{Enter}");
    await waitFor(() => expect(posts(calls, "/send")).toHaveLength(2));
  });
  it("3. a failed send keeps the text and says why", async () => {
    open({}, MANUAL, { "POST /api/runs/r_1/send": () => json({ detail: "run is closed" }, 409) });
    const box = await screen.findByRole("textbox", { name: "Message the builder" });
    await userEvent.type(box, "keep me");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(await screen.findByText("run is closed")).toBeInTheDocument();
    expect(box).toHaveValue("keep me");
  });
  it("4. Interrupt and send", async () => {
    const calls = open();
    await userEvent.type(await screen.findByRole("textbox", { name: "Message the builder" }), "now");
    await userEvent.click(screen.getByRole("button", { name: "Interrupt and send" }));
    await waitFor(() => expect(posts(calls, "/send")).toHaveLength(1));
    expect(posts(calls, "/send")[0]!.body).toEqual({ text: "now", mode: "interrupt" });
  });
});

describe("controls", () => {
  it("5. Stop asks first; Keep it stops nothing", async () => {
    const calls = open();
    await userEvent.click(await screen.findByRole("button", { name: "Stop" }));
    const dialog = await screen.findByRole("alertdialog");
    await userEvent.click(within(dialog).getByRole("button", { name: "Keep it" }));
    expect(posts(calls, "/interrupt")).toHaveLength(0);
    await userEvent.click(screen.getByRole("button", { name: "Stop" }));
    await userEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Stop the turn" }));
    await waitFor(() => expect(posts(calls, "/interrupt")).toHaveLength(1));
    expect(posts(calls, "/stop")).toHaveLength(0);
  });
  it("5. End session asks first", async () => {
    const calls = open({ state: "idle" });
    await userEvent.click(await screen.findByRole("button", { name: "More session actions" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "End session" }));
    await userEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "End session" }));
    await waitFor(() => expect(posts(calls, "/stop")).toHaveLength(1));
  });
  it("6. a manual task has no Take over", async () => {
    const calls = open();
    await screen.findByRole("textbox", { name: "Message the builder" });
    await waitFor(() => expect(calls.some((c) => c.path.endsWith("/control"))).toBe(true));
    await new Promise((r) => setTimeout(r, 20)); // the answer renders
    expect(screen.queryByRole("button", { name: "Take over" })).toBeNull();
  });
  it("6. Take over asks first, then Hand back shows", async () => {
    const calls = open({}, COMPOSED);
    const take = await screen.findByRole("button", { name: "Take over" });
    await userEvent.click(take);
    await userEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Keep it" }));
    expect(posts(calls, "/take-over")).toHaveLength(0);
    await userEvent.click(screen.getByRole("button", { name: "Take over" }));
    await userEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Take over" }));
    await waitFor(() => expect(posts(calls, "/take-over")).toHaveLength(1));
    const back = await screen.findByRole("button", { name: "Hand back" });
    expect(screen.getByText(/You have taken over/)).toBeInTheDocument();
    await userEvent.click(back);
    await waitFor(() => expect(posts(calls, "/hand-back")).toHaveLength(1));
    expect(await screen.findByRole("button", { name: "Take over" })).toBeInTheDocument();
  });
  it("6. the orchestrator's pause offers no Hand back (review fix)", async () => {
    open({}, { ...COMPOSED, paused: true, by: "orchestrator" });
    expect(await screen.findByText(/The orchestrator paused this task/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Hand back" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Take over" })).toBeNull();
  });
  it("7. an ended session has no composer", async () => {
    open({ state: "ended" });
    expect(await screen.findByText("This session has ended.")).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
  });
});

describe("PermissionChip (8)", () => {
  it.each([
    ["asks", "Asks you"],
    ["skips", "Skips permissions"],
    ["full_access", "Full access"],
    ["sandboxed", "Sandboxed"],
  ] as const)("%s", (mode, word) => {
    renderPage(<PermissionChip mode={mode} />);
    expect(screen.getByText(word)).toBeInTheDocument();
  });
});

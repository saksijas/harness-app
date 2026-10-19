/*
 * Pair Task 23: the Worktrees page.
 *
 * Ways it can fail, written before the page:
 * 1. Clean up shown on a row that cannot be cleaned (a live run, a delivery's
 *    workspace);
 * 2. Clean up sent without asking, or the question not naming the task;
 * 3. the row still listed after a cleanup;
 * 4. "New task here" opens New task for another repo;
 * 5. a task's title (untrusted text) rendered as markup.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import { App } from "../App";
import { json, mockMatchMedia, renderApp } from "../test/utils";

afterEach(() => {
  toast.dismiss();
  vi.unstubAllGlobals();
});

const row = (over: object) => ({
  path: "/w/app/t_1",
  repo: "app",
  branch: "sb/t_1",
  task_id: "t_1",
  task_title: "Resting work",
  task_status: "active",
  kind: "task",
  dot: "neutral",
  state: "Idle",
  age_seconds: 7200,
  disk_bytes: 12_500_000,
  dirty: false,
  live_run: false,
  can_clean: true,
  ...over,
});
const LIVE = row({ path: "/w/app/t_2", task_id: "t_2", task_title: "Live work", dot: "working", state: "Working", live_run: true, can_clean: false, dirty: true });
const LEFT = row({ path: "/w/docs/t_3", repo: "docs", task_id: "t_3", task_title: "Closed work", task_status: "cancelled", kind: "leftover", state: "Cancelled", dirty: null, disk_bytes: null });
const EVIL = row({ path: "/w/app/t_4", task_id: "t_4", task_title: '<img src=x onerror="alert(1)"> **b**', can_clean: false, kind: "workspace" });

function open(rows: object[] = [row({}), LIVE, LEFT]) {
  mockMatchMedia(true);
  let current = rows;
  const out = renderApp(<App />, {
    route: "/worktrees",
    routes: {
      "GET /api/worktrees": () => json({ rows: current, total_bytes: 25_000_000 }),
      "POST /api/worktrees/cleanup": (body) => {
        const id = (body as { task_id: string }).task_id;
        current = current.filter((r) => (r as { task_id: string }).task_id !== id);
        return json({ removed: "/w/x", plan_kept: true });
      },
      "GET /api/repos": () =>
        json([
          { alias: "app", default_branch: "main" },
          { alias: "docs", default_branch: "main" },
        ]),
    },
  });
  return out;
}

describe("Worktrees (Pair Task 23)", () => {
  it("lists the rows and shows Clean up only when can_clean", async () => {
    open();
    expect(await screen.findByRole("heading", { level: 1, name: "Worktrees" })).toBeInTheDocument();
    const live = (await screen.findByText("Live work")).closest("tr") as HTMLElement;
    expect(within(live).queryByRole("button", { name: "Clean up" })).toBeNull();
    expect(within(live).getByRole("link", { name: "Open task" })).toHaveAttribute("href", "/tasks/t_2");
    expect(within(live).getByText("Working")).toBeInTheDocument();
    expect(within(live).getByText("Yes")).toBeInTheDocument();
    const idle = screen.getByText("Resting work").closest("tr") as HTMLElement;
    expect(within(idle).getByRole("button", { name: "Clean up" })).toBeInTheDocument();
    expect(within(idle).getByText("13 MB")).toBeInTheDocument();
    expect(within(idle).getByText("2h")).toBeInTheDocument();
    const left = screen.getByText("Closed work").closest("tr") as HTMLElement;
    expect(within(left).getByRole("button", { name: "Clean up" })).toBeInTheDocument();
  });

  it("asks first, then cleans up and the row goes", async () => {
    const { calls } = open();
    const idle = (await screen.findByText("Resting work")).closest("tr") as HTMLElement;
    await userEvent.click(within(idle).getByRole("button", { name: "Clean up" }));
    expect(
      await screen.findByText("Close Resting work and remove its worktree? The branch and its commits stay; the plan is kept."),
    ).toBeInTheDocument();
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
    await userEvent.click(screen.getByRole("button", { name: "Close and remove" }));
    await waitFor(() => expect(screen.queryByText("Resting work")).toBeNull());
    expect(calls.find((c) => c.method === "POST")?.body).toEqual({ task_id: "t_1" });
  });

  it("asks the leftover question, and Keep it sends nothing", async () => {
    const { calls } = open();
    const left = (await screen.findByText("Closed work")).closest("tr") as HTMLElement;
    await userEvent.click(within(left).getByRole("button", { name: "Clean up" }));
    expect(await screen.findByText("Remove the leftover worktree of Closed work?")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Keep it" }));
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
    expect(screen.getByText("Closed work")).toBeInTheDocument();
  });

  it("New task here opens New task with the repo", async () => {
    open();
    const left = (await screen.findByText("Closed work")).closest("tr") as HTMLElement;
    await userEvent.click(within(left).getByRole("button", { name: "New task here" }));
    const dialog = await screen.findByRole("dialog", { name: "New task" });
    await waitFor(() => expect(within(dialog).getByRole("combobox", { name: /repo/i })).toHaveValue("docs"));
  });

  it("renders a title as text and says when there is nothing", async () => {
    const { container, unmount } = open([EVIL]);
    await screen.findByText(/onerror/);
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText(/delivery workspace/)).toBeInTheDocument();
    unmount();
    open([]);
    expect(await screen.findByRole("heading", { name: "No worktrees" })).toBeInTheDocument();
  });

  it("never offers Clean up on a delivery's workspace, whatever the server says", async () => {
    open([row({ kind: "workspace", can_clean: true, task_title: "A delivery" })]);
    const delivery = (await screen.findByText("A delivery")).closest("tr") as HTMLElement;
    expect(within(delivery).queryByRole("button", { name: "Clean up" })).toBeNull();
  });
});

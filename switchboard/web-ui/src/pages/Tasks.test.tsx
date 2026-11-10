/*
 * P2e Task 5: the Tasks list (UI review U2, §3.2).
 *
 * Ways it can fail, written before the page:
 * 1. a section is missing or out of order (Needs you, Moving, Snoozed, Done);
 * 2. Moving is open on a phone (it should be folded), or stays folded when
 *    an old /agents link asks for it (?view=moving);
 * 3. a filter narrows nothing, or "Watching PRs" drops the watch list;
 * 4. pin, move to top, snooze and wake never reach the server, or a snooze
 *    has no Undo;
 * 5. a swipe left does not snooze, or a swipe right does not take the
 *    primary action;
 * 6. the row menu is a <details> (not a real menu) and Escape leaves it open.
 */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { prLine, taskRow, tasks } from "../test/fixtures";
import { json, mockMatchMedia, renderApp } from "../test/utils";

beforeAll(() => {
  Element.prototype.setPointerCapture ??= () => {};
  Element.prototype.releasePointerCapture ??= () => {};
});
afterEach(() => {
  toast.dismiss();
  vi.unstubAllGlobals();
});

const rows = [
  taskRow({ task: tasks.gate, section: "needs_you" }),
  taskRow({ task: tasks.building, section: "moving", pinned: true }),
  taskRow({ task: { ...tasks.delivered, repo: "docs" }, section: "moving", pr: prLine() }),
  taskRow({ task: tasks.capacity, section: "snoozed", snoozed_until: "2026-10-01T20:00:00+00:00" }),
  taskRow({ task: tasks.merged, section: "done" }),
];
const ok = () => json({ ok: true });
const shelf = {
  "POST /api/task-list/t_build/pin": ok,
  "POST /api/task-list/t_build/unpin": ok,
  "POST /api/task-list/t_build/top": ok,
  "POST /api/task-list/t_build/wake": ok,
  "POST /api/task-list/t_cap/wake": ok,
  "POST /api/task-list/t_build/snooze": () => json({ until: "2026-10-01T13:00:00+00:00" }),
  "GET /api/pr-watches": () => json([]),
};
const posts = (calls: { method: string; path: string }[]) =>
  calls.filter((c) => c.method === "POST").map((c) => c.path);

describe("Tasks (P2e Task 5)", () => {
  it("sections in order; Moving is folded on a phone", async () => {
    mockMatchMedia(false);
    renderApp(<App />, { route: "/tasks", taskRows: rows, routes: shelf });
    expect(await screen.findByRole("heading", { level: 1, name: "Tasks" })).toBeInTheDocument();
    await screen.findByText("Invoice export");
    const main = screen.getByRole("main");
    expect(within(main).getAllByRole("region").map((r) => r.getAttribute("aria-label"))).toEqual([
      "Needs you", "Moving", "Snoozed", "Done",
    ]);
    const fold = screen.getByRole("button", { name: /Moving/ });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("Search filters")).toBeNull();
    await userEvent.click(fold);
    expect(fold).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Search filters")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Snoozed" })).toHaveTextContent(/Snoozed until/);
    expect(screen.getByRole("region", { name: "Done" })).toHaveTextContent("Docs drift");
  });

  it("?view=moving (the old /agents link) opens Moving on a phone", async () => {
    mockMatchMedia(false);
    renderApp(<App />, { route: "/agents?view=moving", taskRows: rows, routes: shelf });
    expect(await screen.findByText("Search filters")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Moving/ })).toHaveAttribute("aria-expanded", "true");
  });

  it("filters: search, repo and Watching PRs", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/tasks", taskRows: rows, routes: shelf });
    await screen.findByText("Search filters");
    await userEvent.type(screen.getByRole("searchbox", { name: "Search tasks" }), "invoice");
    expect(screen.queryByText("Search filters")).toBeNull();
    expect(screen.getByText("Invoice export")).toBeInTheDocument();
    await userEvent.clear(screen.getByRole("searchbox", { name: "Search tasks" }));
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Repository" }), "docs");
    expect(screen.getByText("Invoice CSV")).toBeInTheDocument();
    expect(screen.queryByText("Invoice export")).toBeNull();
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Repository" }), "");
    const watching = screen.getByRole("button", { name: "Watching PRs" });
    await userEvent.click(watching);
    expect(watching).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("Invoice CSV")).toBeInTheDocument();
    expect(screen.queryByText("Search filters")).toBeNull();
  });

  it("the row menu pins, moves to top and snoozes; a snoozed row wakes", async () => {
    mockMatchMedia(true);
    const { calls } = renderApp(<App />, { route: "/tasks", taskRows: rows, routes: shelf });
    await screen.findByText("Search filters");
    const open = () => userEvent.click(screen.getByRole("button", { name: "Actions for Search filters" }));
    await open();
    const menu = screen.getByRole("menu");
    expect(within(menu).getAllByRole("menuitem").map((m) => m.textContent)).toEqual([
      "Unpin", "Move to top", "Snooze 1 hour", "Snooze until this evening", "Snooze until tomorrow", "Done",
    ]);
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("menu")).toBeNull();
    await open();
    await userEvent.click(screen.getByRole("menuitem", { name: "Unpin" }));
    await open();
    await userEvent.click(screen.getByRole("menuitem", { name: "Move to top" }));
    await open();
    await userEvent.click(screen.getByRole("menuitem", { name: "Snooze 1 hour" }));
    await userEvent.click(screen.getByRole("button", { name: "Actions for Login bug" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Wake" }));
    await waitFor(() =>
      expect(posts(calls)).toEqual([
        "/api/task-list/t_build/unpin",
        "/api/task-list/t_build/top",
        "/api/task-list/t_build/snooze",
        "/api/task-list/t_cap/wake",
      ]),
    );
  });

  // P2e final fix: the moved row re-rendered and focus fell to <body>.
  it("after a snooze moves the row, focus follows it to its new section", async () => {
    mockMatchMedia(true);
    let snoozed = false;
    renderApp(<App />, {
      route: "/tasks",
      routes: {
        ...shelf,
        "POST /api/task-list/t_build/snooze": () => {
          snoozed = true;
          return json({ until: "2026-10-01T13:00:00+00:00" });
        },
        "GET /api/task-list": () =>
          json({
            rows: rows.map((r) =>
              snoozed && r.task.id === "t_build"
                ? { ...r, section: "snoozed", snoozed_until: "2026-10-01T13:00:00+00:00" }
                : r,
            ),
            done_count: 1,
          }),
      },
    });
    await screen.findByText("Search filters");
    await userEvent.click(screen.getByRole("button", { name: "Actions for Search filters" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Snooze 1 hour" }));
    const snoozedRegion = screen.getByRole("region", { name: "Snoozed" });
    await waitFor(() => expect(within(snoozedRegion).getByText("Search filters")).toBeInTheDocument());
    await waitFor(() => {
      expect(document.activeElement).not.toBe(document.body);
      expect(document.activeElement?.closest('[data-task="t_build"]')).not.toBeNull();
    });
  });

  // P2e final fix: Done from the row menu has an in-flight guard.
  it("Done twice from the row menu inside its Undo window starts one close", async () => {
    mockMatchMedia(true);
    const success = vi.spyOn(toast, "success");
    renderApp(<App />, { route: "/tasks", taskRows: rows, routes: shelf });
    await screen.findByText("Search filters");
    for (let i = 0; i < 2; i++) {
      await userEvent.click(screen.getByRole("button", { name: "Actions for Search filters" }));
      await userEvent.click(screen.getByRole("menuitem", { name: "Done" }));
    }
    expect(success.mock.calls.filter(([label]) => String(label).includes("done in 5 s"))).toHaveLength(1);
    success.mockRestore();
  });

  // fix round 1: a failed shelf action is said, not swallowed
  it("a failed pin, snooze or wake shows an error toast", async () => {
    mockMatchMedia(true);
    renderApp(<App />, {
      route: "/tasks", taskRows: rows,
      routes: {
        ...shelf,
        "POST /api/task-list/t_build/unpin": () => json({ detail: "The server is busy." }, 503),
        "POST /api/task-list/t_build/snooze": () => json({ detail: "Snooze refused." }, 422),
      },
    });
    await screen.findByText("Search filters");
    await userEvent.click(screen.getByRole("button", { name: "Actions for Search filters" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Unpin" }));
    expect(await screen.findByText("The server is busy.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Actions for Search filters" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Snooze 1 hour" }));
    expect(await screen.findByText("Snooze refused.")).toBeInTheDocument();
  });

  it("a swipe left snoozes with Undo; a swipe right takes the primary action", async () => {
    mockMatchMedia(true);
    const { calls, router } = renderApp(<App />, { route: "/tasks", taskRows: rows, routes: shelf });
    const row = (await screen.findByText("Search filters")).closest("li")!;
    const swipe = (dx: number) => {
      fireEvent.pointerDown(row, { clientX: 200, clientY: 10 });
      fireEvent.pointerMove(row, { clientX: 200 + dx / 2, clientY: 10 });
      fireEvent.pointerMove(row, { clientX: 200 + dx, clientY: 10 });
      fireEvent.pointerUp(row, { clientX: 200 + dx, clientY: 10 });
    };
    swipe(-120);
    await waitFor(() => expect(posts(calls)).toContain("/api/task-list/t_build/snooze"));
    await userEvent.click(await screen.findByRole("button", { name: "Undo" }));
    await waitFor(() => expect(posts(calls)).toContain("/api/task-list/t_build/wake"));
    swipe(120);
    await waitFor(() => expect(router.location.pathname).toBe("/runs/r_9"));
  });

  // P2c Task 7 fix round 1 (Ruling R11)
  it("nests a helper's task under its parent; an orphan is its own row, tagged", async () => {
    mockMatchMedia(true);
    const helper = { ...tasks.merged, id: "t_help", title: "Helper review for Search filters", short_title: "Helper review" };
    const orphan = { ...tasks.merged, id: "t_orphan", title: "Helper research for Gone", short_title: "Research for Gone" };
    renderApp(<App />, {
      route: "/tasks",
      routes: shelf,
      taskRows: [
        taskRow({ task: tasks.building, section: "moving" }),
        taskRow({ task: helper, section: "done", helper_of: { parent_id: tasks.building.id, parent_title: "Search filters", kind: "review" } }),
        taskRow({ task: orphan, section: "done", helper_of: { parent_id: "t_gone", parent_title: "Gone", kind: "research" } }),
      ],
    });
    await screen.findByText("Search filters");
    expect(screen.queryByText("Helper review")).toBeNull(); // collapsed
    const toggle = screen.getByRole("button", { name: "1 helper task" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    const done = screen.getByRole("region", { name: "Done" });
    expect(within(done).getByText("Research for Gone")).toBeInTheDocument();
    expect(within(done).getByText("Helper")).toHaveClass("task-row-tag");
    expect(within(done).queryByText("Helper review")).toBeNull();
    await userEvent.click(toggle);
    const nested = screen.getByRole("list", { name: /Helper tasks of/ });
    expect(within(nested).getByText("Helper review")).toBeInTheDocument();
    expect(within(nested).getByText("Helper")).toBeInTheDocument();
  });
});

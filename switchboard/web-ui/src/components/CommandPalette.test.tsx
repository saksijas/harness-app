/*
 * Command palette and keyboard map (repolish Task 25, spec §15.1, §15.2, R14).
 *
 * Failure modes, written before the code:
 * 1. Cmd+K while the composer has focus types a "k" or does nothing (it always
 *    opens; bare K never does).
 * 2. "?" opens while typing a question mark.
 * 3. The palette lists runs that ended (it reads the live overview each open).
 * 4. A palette command stops or grants something (R14).
 * 5. The keyboard map lists a key that is not bound (it reads the registry).
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { activeRun, inboxItem, overview as overviewFixture, task } from "../test/fixtures";
import { json, mockMatchMedia, renderApp } from "../test/utils";

afterEach(() => vi.unstubAllGlobals());
beforeAll(() => {
  // jsdom has neither; cmdk measures with ResizeObserver and scrolls the selected item
  globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} };
  Element.prototype.scrollIntoView ??= () => {};
});
// the Chat page needs these two to show its composer
const chat = {
  "GET /api/conversation": () => json({ messages: [], orchestrator_on: true, next_before: null }),
  "GET /api/approvals": () => json({ cards: [], groups: [], notices: [] }),
};

const open = async (user: ReturnType<typeof userEvent.setup>) => {
  await user.keyboard("{Control>}k{/Control}");
  return screen.findByRole("dialog", { name: "Command palette" });
};

describe("command palette", () => {
  it("Ctrl+K and Cmd+K open it from inside a focused textarea; the textarea gets no k", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderApp(<App />, { route: "/chat", routes: chat });
    const box = await screen.findByRole("textbox");
    await user.click(box);
    await user.keyboard("{Meta>}k{/Meta}");
    expect(await screen.findByRole("dialog", { name: "Command palette" })).toBeInTheDocument();
    expect(box).toHaveValue("");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Command palette" })).toBeNull());
    await user.click(box);
    await user.keyboard("k");
    expect(box).toHaveValue("k");
    expect(screen.queryByRole("dialog", { name: "Command palette" })).toBeNull();
  });

  it("lists the groups and items, and nothing that stops, pauses or grants", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderApp(<App />, {
      route: "/tasks",
      overview: { runs: [activeRun({ id: "r_9", short_title: "Tidy the docs" })] },
      inboxItems: [inboxItem({ key: "question:q_1", title: "Builder has a question" })],
    });
    await screen.findByRole("navigation", { name: "Main" });
    const dialog = await open(user);
    const names = ["Home", "Tasks", "Chat", "Agents & personas", "Access", "Repositories", "Permissions", "Connections", "Advanced"];
    for (const name of names) expect(within(dialog).getAllByText(name).length).toBeGreaterThan(0);
    expect(await within(dialog).findByText("Tidy the docs")).toBeInTheDocument();
    expect(await within(dialog).findByText("Builder has a question")).toBeInTheDocument();
    expect(within(dialog).getByText("New task…")).toBeInTheDocument();
    expect(within(dialog).getByText("Keyboard shortcuts")).toBeInTheDocument();
    const headings = Array.from(dialog.querySelectorAll("[cmdk-group-heading]")).map((h) => h.textContent);
    expect(headings).toEqual(["Go to", "Agents", "Inbox", "Actions"]);
    for (const item of within(dialog).getAllByRole("option")) {
      expect(item.textContent).not.toMatch(/stop|pause|grant|allow|deny/i);
    }
  });

  it("choosing a run opens it; choosing New task… opens the sheet", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    const { router } = renderApp(<App />, {
      route: "/tasks",
      overview: { runs: [activeRun({ id: "r_9", short_title: "Tidy the docs" })] },
    });
    await screen.findByRole("navigation", { name: "Main" });
    let dialog = await open(user);
    await user.click(await within(dialog).findByText("Tidy the docs"));
    await waitFor(() => expect(router.location.pathname).toBe("/runs/r_9"));
    dialog = await open(user);
    await user.click(within(dialog).getByText("New task…"));
    expect(await screen.findByRole("dialog", { name: /new task/i })).toBeInTheDocument();
  });

  it("Agents also lists queued tasks (Up next) and opens the task page", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    const { router } = renderApp(<App />, {
      route: "/tasks",
      overview: { queue: [task({ id: "t_7", short_title: "Queued cleanup" })] },
    });
    await screen.findByRole("navigation", { name: "Main" });
    const dialog = await open(user);
    await user.click(await within(dialog).findByText("Queued cleanup"));
    await waitFor(() => expect(router.location.pathname).toBe("/tasks/t_7"));
  });

  it("an ended run is gone when the palette is reopened", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    let runs = [activeRun({ id: "r_9", short_title: "Tidy the docs" })];
    renderApp(<App />, { route: "/tasks", routes: { "GET /api/overview": () => json(overviewFixture({ runs })) } });
    await screen.findByRole("navigation", { name: "Main" });
    let dialog = await open(user);
    expect(await within(dialog).findByText("Tidy the docs")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Command palette" })).toBeNull());
    runs = [];
    dialog = await open(user);
    await waitFor(() => expect(within(dialog).queryByText("Tidy the docs")).toBeNull());
  });

  it("the phone's search button opens it", async () => {
    mockMatchMedia(false);
    const user = userEvent.setup();
    renderApp(<App />, { route: "/tasks" });
    await user.click(await screen.findByRole("button", { name: "Search" }));
    expect(await screen.findByRole("dialog", { name: "Command palette" })).toBeInTheDocument();
  });

  it("g then i (the old Inbox) goes to Home", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    const { router } = renderApp(<App />, { route: "/tasks" });
    await screen.findByRole("navigation", { name: "Main" });
    await user.keyboard("gi");
    await waitFor(() => expect(router.location.pathname).toBe("/"));
  });
});

describe("keyboard map", () => {
  it('"?" in a textarea types a question mark and opens nothing', async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderApp(<App />, { route: "/chat", routes: chat });
    const box = await screen.findByRole("textbox");
    await user.click(box);
    await user.keyboard("?");
    expect(box).toHaveValue("?");
    expect(screen.queryByRole("dialog", { name: "Keyboard shortcuts" })).toBeNull();
  });

  it('"?" outside opens it; the item keys are listed only while Home is mounted', async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderApp(<App />, { route: "/tasks" });
    await screen.findByRole("navigation", { name: "Main" });
    await user.keyboard("?");
    let map = await screen.findByRole("dialog", { name: "Keyboard shortcuts" });
    expect(within(map).getByText("Command palette")).toBeInTheDocument();
    expect(within(map).queryByText("Clear item")).toBeNull();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Keyboard shortcuts" })).toBeNull());
    await user.click(screen.getByRole("link", { name: /Home/ }));
    await screen.findByRole("heading", { level: 1, name: "Home" });
    await user.keyboard("?");
    map = await screen.findByRole("dialog", { name: "Keyboard shortcuts" });
    for (const label of ["Next item", "Previous item", "Open item", "Clear item", "Snooze for an hour", "Undo"]) {
      expect(within(map).getByText(label)).toBeInTheDocument();
    }
    expect(within(map).queryByText(/Move up in the queue/)).toBeNull();
  });
});

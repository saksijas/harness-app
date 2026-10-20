// repolish Task 6
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { json, mockApi, renderPage } from "../test/utils";

const FIELD = /title|what should happen/i;

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn() as unknown as Element["scrollIntoView"];
  // jsdom has no pointer capture; vaul's drag handle calls it on pointerdown
  Element.prototype.setPointerCapture = vi.fn();
  Element.prototype.releasePointerCapture = vi.fn();
  Element.prototype.hasPointerCapture = vi.fn(() => false);
});
afterEach(() => vi.unstubAllGlobals());

/** The chat's reads plus the sheet's, then the whole app at `route`. */
function app(route: string, over: Parameters<typeof mockApi>[0] = {}) {
  mockApi({
    "GET /api/overview": () => json({ runs: [], tasks: [], queue: [], pending_questions: 0 }),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    "GET /api/conversation": () => json({ messages: [], orchestrator_on: true, next_before: null }),
    "GET /api/approvals": () => json({ cards: [], groups: [], notices: [] }),
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
    ...over,
  });
  return renderPage(<App />, { path: route, route: "/*" });
}

const where = () => screen.getByTestId("location").textContent;

describe("New task sheet (repolish Task 6)", () => {
  it("opens from the composer + and returns focus on close", async () => {
    const user = userEvent.setup();
    app("/");
    const plus = await screen.findByRole("button", { name: "New task" });
    await user.click(plus);
    expect(await screen.findByRole("dialog", { name: "New task" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull(), { timeout: 4000 });
    expect(plus).toHaveFocus();
  });

  it("the sheet title is the only New task heading (repolish Task 6 follow-up)", async () => {
    app("/tasks/new");
    await screen.findByRole("dialog", { name: "New task" });
    const headings = screen.getAllByRole("heading", { name: "New task", level: 2, hidden: true });
    expect(headings).toHaveLength(1);
  });

  // P2e Task 5: the sheet opens over Home now.
  it("cold /tasks/new shows Home behind the open sheet", async () => {
    app("/tasks/new");
    expect(await screen.findByRole("dialog", { name: "New task" })).toBeInTheDocument();
    // radix hides everything behind a modal from assistive tech, so ask for hidden nodes
    expect(screen.getByRole("navigation", { name: "Main", hidden: true })).toBeInTheDocument();
    expect(await screen.findByRole("heading", { level: 1, name: "Home", hidden: true })).toBeInTheDocument();
  });

  it("closing a cold-opened sheet leaves /tasks/new for Home", async () => {
    const user = userEvent.setup();
    app("/tasks/new");
    await screen.findByRole("dialog", { name: "New task" });
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull(), { timeout: 4000 });
    expect(where()).toBe("/");
  });

  it("keeps the draft when closed and reopened", async () => {
    const user = userEvent.setup();
    app("/");
    await user.click(await screen.findByRole("button", { name: "New task" }));
    await user.type(await screen.findByRole("textbox", { name: FIELD }), "Fix the docs");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull(), { timeout: 4000 });
    await user.click(screen.getByRole("button", { name: "New task" }));
    expect(await screen.findByRole("textbox", { name: FIELD })).toHaveValue("Fix the docs");
  });

  it("stays open when the request fails and closes only after it resolves", async () => {
    const user = userEvent.setup();
    let fail = true;
    app("/", {
      "POST /api/tasks": () =>
        fail ? json({ detail: "boom" }, 500) : json({ id: "t1", refused: null }),
    });
    await user.click(await screen.findByRole("button", { name: "New task" }));
    await user.type(await screen.findByRole("textbox", { name: FIELD }), "Ship it");
    await user.click(await screen.findByRole("button", { name: "Start now" }));
    expect(await screen.findByRole("alert", { name: "" })).toBeInTheDocument();
    expect(screen.getByRole("dialog", { name: "New task" })).toBeInTheDocument();
    fail = false;
    await user.click(screen.getByRole("button", { name: "Start now" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull(), { timeout: 4000 });
    // The close is a plain state update and the navigation is a transition, so
    // the dialog can be gone a render before the location moves: wait for it.
    await waitFor(() => expect(where()).toBe("/tasks/t1"));
  });
});

// repolish Task 24
describe("New task templates (repolish Task 24)", () => {
  it("shows the chips only while title and body are empty; a click fills both", async () => {
    const user = userEvent.setup();
    app("/");
    await user.click(await screen.findByRole("button", { name: "New task" }));
    const group = await screen.findByRole("group", { name: "Templates" });
    expect(group.querySelectorAll("button")).toHaveLength(3);
    await user.click(screen.getByRole("button", { name: "Bug fix" }));
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Fix: ");
    expect(screen.getByRole("textbox", { name: /what should the agent do/i })).toHaveValue(
      "What happens:\nWhat should happen:\nHow to reproduce:",
    );
    expect(screen.queryByRole("group", { name: "Templates" })).toBeNull();
  });

  it("never replaces typed text: one letter hides the chips", async () => {
    const user = userEvent.setup();
    app("/");
    await user.click(await screen.findByRole("button", { name: "New task" }));
    await screen.findByRole("group", { name: "Templates" });
    await user.type(screen.getByRole("textbox", { name: "Title" }), "x");
    expect(screen.queryByRole("group", { name: "Templates" })).toBeNull();
    await user.clear(screen.getByRole("textbox", { name: "Title" }));
    expect(screen.getByRole("group", { name: "Templates" })).toBeInTheDocument();
  });
});
// end repolish Task 24

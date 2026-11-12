// repolish final fix: a typed shortcut must never answer a permission.
//
// Failure modes written down first:
// 1. "g a" (Go to Agents) on Chat: the page's `a` (allow the newest
//    approval) runs before the chord completes, so the operator allows a
//    command instead of navigating (B-C1).
// 2. The same on /questions/:id, where the card's own `a` listener fires
//    alongside the global dispatch (B-C1).
// 3. A page key fires behind an open modal (the New task sheet, the keyboard
//    map, the palette) and answers the approval underneath (B-I1).
// 4. With a modal open, the "g" chord still navigates away under it (B-I1).
import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import { App } from "../App";
import { approvalCard, question } from "../test/fixtures";
import { json, mockMatchMedia, renderApp } from "../test/utils";
import { registerHotkey } from "./hotkeys";

afterEach(() => vi.unstubAllGlobals());

// 086 T2: the routes are lazy chunks; the first test's cold import of them
// ran inside its findBy wait (about 1 s) and timed out now and then. Load
// them once before the tests, so each test waits only for its own render.
beforeAll(async () => {
  await Promise.all([import("../pages/ChatPage"), import("../pages/Questions"), import("../pages/Agents")]);
});

const conversation = {
  messages: [],
  next_before: null,
  orchestrator_on: true,
};

function chatRoutes() {
  return {
    "GET /api/conversation": () => json(conversation),
    "GET /api/approvals": () =>
      json({ cards: [approvalCard({ question_id: "q_1" })], groups: [], notices: [] }),
    "POST /api/questions/q_1/answer": () => json({}),
    "POST /api/approvals/answer": () => json({ answered: [], skipped: [] }),
  };
}

const answers = (calls: { method: string; path: string }[]) =>
  calls.filter((c) => c.method === "POST" && c.path.includes("answer"));

test("unit: a page binding for `a` plus `g a` runs the chord only", () => {
  const page = vi.fn();
  const go = vi.fn();
  const offs = [
    registerHotkey({ keys: "a", label: "Allow", scope: "chat", handler: page }),
    registerHotkey({ keys: "g a", label: "Go to Agents", scope: "global", handler: go }),
  ];
  document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "g", bubbles: true }));
  document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "a", bubbles: true }));
  expect(go).toHaveBeenCalledTimes(1);
  expect(page).not.toHaveBeenCalled();
  // a later bare `a` is the page's again
  document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "a", bubbles: true }));
  expect(page).toHaveBeenCalledTimes(1);
  offs.forEach((off) => off());
});

test("Chat: g then a goes to Agents and answers nothing", async () => {
  mockMatchMedia(true);
  const { router, calls } = renderApp(<App />, { route: "/chat", routes: chatRoutes() });
  await screen.findByRole("button", { name: "Allow" });
  await userEvent.keyboard("ga");
  await waitFor(() => expect(router.location.pathname).toBe("/agents"));
  await act(async () => {});
  expect(answers(calls)).toEqual([]);
});

test("question page: g then a goes to Agents and answers nothing", async () => {
  mockMatchMedia(true);
  const { router, calls } = renderApp(<App />, {
    route: "/questions/q_1",
    routes: {
      "GET /api/questions/q_1": () => json(question()),
      "POST /api/questions/q_1/answer": () => json(question({ status: "answered" })),
    },
  });
  await screen.findByText("Claude wants to push");
  await userEvent.keyboard("ga");
  await waitFor(() => expect(router.location.pathname).toBe("/agents"));
  await act(async () => {});
  expect(answers(calls)).toEqual([]);
});

test("question page: a bare `a` still allows the focused question", async () => {
  mockMatchMedia(true);
  const { calls } = renderApp(<App />, {
    route: "/questions/q_1",
    routes: {
      "GET /api/questions/q_1": () => json(question()),
      "POST /api/questions/q_1/answer": () => json(question({ status: "answered" })),
    },
  });
  await screen.findByText("Claude wants to push");
  await userEvent.keyboard("a");
  await waitFor(() => expect(answers(calls)).toHaveLength(1));
});

test("the New task sheet over the chat: a / d / g a do nothing underneath", async () => {
  mockMatchMedia(true);
  const { router, calls } = renderApp(<App />, { route: "/chat", routes: chatRoutes() });
  await screen.findByRole("button", { name: "Allow" });
  await userEvent.click(screen.getAllByRole("button", { name: "New task" })[0]!);
  await screen.findByRole("dialog");
  (document.activeElement as HTMLElement | null)?.blur();
  await userEvent.keyboard("a");
  await userEvent.keyboard("d");
  await userEvent.keyboard("ga");
  await act(async () => {});
  expect(answers(calls)).toEqual([]);
  expect(router.location.pathname).not.toBe("/agents");
});

test("the keyboard map open: a does not answer the approval underneath", async () => {
  mockMatchMedia(true);
  const { calls } = renderApp(<App />, { route: "/chat", routes: chatRoutes() });
  await screen.findByRole("button", { name: "Allow" });
  await userEvent.keyboard("?");
  await screen.findByRole("dialog", { name: "Keyboard shortcuts" });
  await userEvent.keyboard("a");
  await act(async () => {});
  expect(answers(calls)).toEqual([]);
});

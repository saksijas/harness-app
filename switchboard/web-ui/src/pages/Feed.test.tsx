/*
 * Pair Task 21: the Feed.
 *
 * Ways it can fail, written before the page:
 * 1. a running thread below the stream (or missing from "Running");
 * 2. opening a thread does not acknowledge it (no POST .../ack), or its
 *    unread mark stays;
 * 3. an entry's preview (agent text) rendered as markup;
 * 4. "Older" missing when there is a next page.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { json, mockMatchMedia, renderApp } from "../test/utils";

afterEach(() => vi.unstubAllGlobals());

const AT = new Date(Date.now() - 120_000).toISOString();
const entry = (over: object) => ({ id: "at_1", kind: "turn_finished", at: AT, text: "Builder finished its turn", preview: "", ...over });
const thread = (over: object) => ({
  task_id: "t_1",
  title: "Old work",
  repo: "app",
  branch: "sb/t_1",
  dot: "neutral",
  running: false,
  unread: false,
  last_at: AT,
  more: 0,
  entries: [entry({})],
  ...over,
});
const RUNNING = thread({ task_id: "t_run", title: "Long run", dot: "working", running: true });
const UNREAD = thread({ task_id: "t_new", title: "Fresh news", unread: true });
const EVIL = thread({
  task_id: "t_evil",
  title: "Hostile",
  entries: [entry({ id: "at_9", preview: '<img src=x onerror="alert(1)"> one\n**two**' })],
});

function open(pages: { threads: object[]; pinned: object[]; next_before?: string | null }[]) {
  mockMatchMedia(true);
  let unread = true;
  return renderApp(<App />, {
    route: "/feed",
    routes: {
      "GET /api/feed": (_body, url) => {
        const before = url.searchParams.get("before");
        const page = before ? pages[1] : pages[0];
        const threads = (page?.threads ?? []).map((t) =>
          (t as { task_id: string }).task_id === "t_new" ? { ...t, unread } : t,
        );
        return json({ pinned: page?.pinned ?? [], threads, unread: unread ? 1 : 0, next_before: page?.next_before ?? null });
      },
      "POST /api/tasks/t_new/ack": () => {
        unread = false;
        return json({ acknowledged_at: AT });
      },
    },
  });
}

describe("Feed (Pair Task 21)", () => {
  it("pins running threads above the stream", async () => {
    open([{ pinned: [RUNNING], threads: [thread({})] }]);
    expect(await screen.findByRole("heading", { level: 1, name: "Feed" })).toBeInTheDocument();
    const running = await screen.findByRole("region", { name: "Running" });
    expect(within(running).getByText("Long run")).toBeInTheDocument();
    const stream = screen.getByRole("region", { name: "Latest" });
    expect(within(stream).queryByText("Long run")).toBeNull();
    expect(running.compareDocumentPosition(stream) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("opening a thread posts ack and clears its unread mark", async () => {
    const { calls } = open([{ pinned: [], threads: [UNREAD] }]);
    const head = await screen.findByRole("button", { name: /Fresh news/ });
    expect(within(head).getByRole("img", { name: "Unread" })).toBeInTheDocument();
    await userEvent.click(head);
    expect(head).toHaveAttribute("aria-expanded", "true");
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/tasks/t_new/ack")).toBe(true));
    await waitFor(() => expect(within(screen.getByRole("button", { name: /Fresh news/ })).queryByRole("img", { name: "Unread" })).toBeNull());
    expect(screen.getByRole("link", { name: "Open task" })).toHaveAttribute("href", "/tasks/t_new");
  });

  it("renders entry previews as text, and a read thread is not acked", async () => {
    const { container, calls } = open([{ pinned: [], threads: [EVIL] }]);
    await userEvent.click(await screen.findByRole("button", { name: /Hostile/ }));
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
    expect(await screen.findByText(/onerror/)).toBeInTheDocument();
    expect(container.querySelector("img, strong")).toBeNull();
  });

  it("loads older pages", async () => {
    open([
      { pinned: [], threads: [thread({})], next_before: AT },
      { pinned: [], threads: [thread({ task_id: "t_old", title: "Ancient work" })] },
    ]);
    await userEvent.click(await screen.findByRole("button", { name: "Older" }));
    expect(await screen.findByText("Ancient work")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Older" })).toBeNull();
  });
});

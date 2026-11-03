import { act, fireEvent, screen, waitFor, within } from "@testing-library/react"; // final fix: act
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { json, latestSource, mockMatchMedia, renderApp } from "../test/utils"; // final fix: latestSource

afterEach(() => vi.unstubAllGlobals());

describe("AppShell (repolish Task 4)", () => {
  // Pair Task 25: seven places on a desktop rail; four on the phone bar
  // workspace Task 5: Workspace goes after Tasks on the rail and in More
  it("the desktop rail lists the nine places in order (047: Jam)", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/" });
    const nav = await screen.findByRole("navigation", { name: "Main" });
    const links = Array.from(nav.querySelectorAll("a")).map((a) => a.querySelector("span")?.textContent);
    expect(links).toEqual(["Home", "Feed", "Tasks", "Workspace", "Issues", "Worktrees", "Chat", "Jam", "Settings"]);
    expect(nav.querySelector("button")).toBeNull();
    expect(document.querySelector(".nav-rail nav")).not.toBeNull();
    expect(document.querySelector(".tabbar")).toBeNull();
  });
  it("the phone bar has exactly Home, Feed, Chat and More", async () => {
    mockMatchMedia(false);
    renderApp(<App />, { route: "/" });
    const nav = await screen.findByRole("navigation", { name: "Main" });
    const items = Array.from(nav.querySelectorAll("a, button")).map((a) => a.querySelector("span")?.textContent);
    expect(items).toEqual(["Home", "Feed", "Chat", "More"]);
    expect(screen.getByRole("button", { name: /More/ })).toHaveAttribute("aria-haspopup", "dialog");
    expect(document.querySelector(".tabbar")).not.toBeNull();
  });
  it("More lists Tasks, Workspace, Jam, Issues, Worktrees and Settings, and is current on those pages", async () => {
    mockMatchMedia(false);
    const { router } = renderApp(<App />, { route: "/issues" });
    const more = await screen.findByRole("button", { name: /More/ });
    expect(more).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: /Home/ })).not.toHaveAttribute("aria-current");
    fireEvent.click(more);
    const sheet = await screen.findByRole("dialog", { name: "More" });
    const names = within(sheet).getAllByRole("link").map((a) => a.textContent);
    expect(names).toEqual(["Tasks", "Workspace", "Jam", "Issues", "Worktrees", "Settings"]);
    expect(within(sheet).getByRole("link", { name: "Issues" })).toHaveAttribute("aria-current", "page");
    fireEvent.click(within(sheet).getByRole("link", { name: "Worktrees" }));
    await waitFor(() => expect(router.location.pathname).toBe("/worktrees"));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "More" })).toBeNull());
  });
  it("Workspace is current on its sessions and worktrees, Tasks is not", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/workspace/s/r_1" });
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: /Workspace/ })).toHaveAttribute("aria-current", "page");
    expect(within(nav).getByRole("link", { name: /Tasks/ })).not.toHaveAttribute("aria-current");
    expect(within(nav).getByRole("link", { name: /Worktrees/ })).not.toHaveAttribute("aria-current");
  });
  // end workspace Task 5
  it("More is not current on Home, Feed or Chat", async () => {
    mockMatchMedia(false);
    renderApp(<App />, { route: "/feed" });
    expect(await screen.findByRole("button", { name: /More/ })).not.toHaveAttribute("aria-current");
    expect(screen.getByRole("link", { name: /Feed/ })).toHaveAttribute("aria-current", "page");
  });
  it("shows the Feed unread badge", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/", routes: { "GET /api/feed/unread": () => json({ unread: 4 }) } });
    const feed = await screen.findByRole("link", { name: /Feed/ });
    await waitFor(() => expect(feed.querySelector(".count")).toHaveTextContent("4"));
    expect(feed.querySelector(".count")).toHaveAttribute("aria-label", "4 unread");
  });
  it.each([
    ["f", "/feed"],
    ["i", "/issues"],
    ["w", "/worktrees"],
  ])("g %s goes to %s", async (key, to) => {
    mockMatchMedia(true);
    const { router } = renderApp(<App />, { route: "/" });
    await screen.findByRole("navigation", { name: "Main" });
    for (const k of ["g", key]) act(() => void document.body.dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true })));
    await waitFor(() => expect(router.location.pathname).toBe(to));
  });
  // end Pair Task 25
  it.each([
    ["/inbox", "/", ""],
    ["/questions", "/", ""],
    ["/agents", "/tasks", "?view=moving"],
    ["/personas", "/settings/agents", ""],
  ])("redirects %s to %s%s", async (from, to, search) => {
    const { router } = renderApp(<App />, { route: from });
    await screen.findByRole("navigation", { name: "Main" });
    await waitFor(() => expect(router.location.pathname).toBe(to));
    expect(router.location.search).toBe(search);
  });
  it("a redirect keeps the query string", async () => {
    const { router } = renderApp(<App />, { route: "/inbox?filter=x" });
    await screen.findByRole("navigation", { name: "Main" });
    expect(router.location.pathname).toBe("/");
    expect(router.location.search).toBe("?filter=x");
  });
  // fix round 1: /agents keeps its other query and its hash
  it("/agents keeps the query and hash on its way to Tasks", async () => {
    const { router } = renderApp(<App />, { route: "/agents?x=1#y" });
    await screen.findByRole("navigation", { name: "Main" });
    await waitFor(() => expect(router.location.pathname).toBe("/tasks"));
    expect(new URLSearchParams(router.location.search).get("x")).toBe("1");
    expect(new URLSearchParams(router.location.search).get("view")).toBe("moving");
    expect(router.location.hash).toBe("#y");
  });
  it("Chat lives at /chat", async () => {
    mockMatchMedia(false);
    const { router } = renderApp(<App />, { route: "/chat" });
    const chat = await screen.findByRole("link", { name: /Chat/ });
    expect(chat).toHaveAttribute("aria-current", "page");
    expect(router.location.pathname).toBe("/chat");
    expect(document.querySelector(".chat-page")).not.toBeNull();
  });
  it.each(["/runs/r_1", "/tasks/t_1", "/tasks", "/stack-reviews/s_1"])("keeps Tasks active on %s", async (route) => {
    mockMatchMedia(true); // Pair Task 25: Tasks is in the phone's More
    renderApp(<App />, { route });
    const tasks = await screen.findByRole("link", { name: /Tasks/ });
    expect(tasks).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: /Home/ })).not.toHaveAttribute("aria-current");
  });
  it("keeps Home active on a question page", async () => {
    renderApp(<App />, { route: "/questions/q_1" });
    expect(await screen.findByRole("link", { name: /Home/ })).toHaveAttribute("aria-current", "page");
  });
  it("/tasks/new opens the New task sheet over Home; closing it goes to Home", async () => {
    const { router } = renderApp(<App />, { route: "/tasks/new" });
    const sheet = await screen.findByRole("dialog", { name: "New task" });
    expect(sheet).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Home/, hidden: true })).toHaveAttribute("aria-current", "page");
    act(() => {
      sheet.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    await waitFor(() => expect(router.location.pathname).toBe("/"));
  });
  // repolish Task 15: the badge and the tab title read `needs_you` (R5), not
  // `pending_questions` (which counts snoozed and routine questions too).
  it("shows the Needs-you count on Home", async () => {
    renderApp(<App />, { route: "/", overview: { pending_questions: 5, needs_you: 3 } });
    const inbox = await screen.findByRole("link", { name: /Home/ });
    await waitFor(() => expect(inbox.querySelector(".count")).toHaveTextContent("3"));
    await waitFor(() => expect(document.title).toBe("(3) Switchboard"));
  });
  it("hides a zero badge", async () => {
    renderApp(<App />, { route: "/", overview: { pending_questions: 2, needs_you: 0 } });
    const inbox = await screen.findByRole("link", { name: /Home/ });
    await waitFor(() => expect(document.title).toBe("Switchboard"));
    expect(inbox.querySelector(".count")).toBeNull();
  });
  // end repolish Task 15
});

// repolish final fix (T4): "Reconnecting…" is not the first load's copy.
// Failure modes: the banner shows on every page load while the stream first
// connects; or it never shows after a live stream drops; or a first connect
// that hangs never says so.
describe("connection banner (repolish final fix)", () => {
  it("is quiet during the first connect, and shows once a live stream drops", async () => {
    renderApp(<App />, { route: "/" });
    await screen.findByRole("navigation", { name: "Main" });
    expect(screen.queryByText("Reconnecting…")).toBeNull();
    act(() => latestSource().open());
    expect(screen.queryByText("Reconnecting…")).toBeNull();
    act(() => latestSource().fail(false));
    expect(await screen.findByText("Reconnecting…")).toBeInTheDocument();
  });
  it("shows when the first connect takes more than 3 seconds", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      renderApp(<App />, { route: "/" });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      expect(screen.queryByText("Reconnecting…")).toBeNull();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(screen.getByText("Reconnecting…")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });
});
// end repolish final fix

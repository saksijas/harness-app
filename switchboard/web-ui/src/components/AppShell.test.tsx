import { act, fireEvent, screen, waitFor, within } from "@testing-library/react"; // final fix: act
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { json, latestSource, mockMatchMedia, renderApp } from "../test/utils"; // final fix: latestSource

afterEach(() => vi.unstubAllGlobals());

describe("AppShell (repolish Task 4)", () => {
  // nav reorganize: five places on a desktop rail; Home, Agents, Chat and More on the phone
  it("the desktop rail lists the five places in order", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/" });
    const nav = await screen.findByRole("navigation", { name: "Main" });
    const links = Array.from(nav.querySelectorAll("a")).map((a) => a.querySelector("span")?.textContent);
    expect(links).toEqual(["Home", "Agents", "Chat", "Jam", "Settings"]);
    expect(nav.querySelector("button")).toBeNull();
    expect(document.querySelector(".nav-rail nav")).not.toBeNull();
    expect(document.querySelector(".tabbar")).toBeNull();
  });
  it("Jam has the lightbulb icon", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/" });
    const jam = await screen.findByRole("link", { name: /Jam/ });
    expect(jam.querySelector("svg path[d^='M12 3a6 6']")).not.toBeNull();
  });
  it("the phone bar has exactly Home, Agents, Chat and More", async () => {
    mockMatchMedia(false);
    renderApp(<App />, { route: "/" });
    const nav = await screen.findByRole("navigation", { name: "Main" });
    const items = Array.from(nav.querySelectorAll("a, button")).map((a) => a.querySelector("span")?.textContent);
    expect(items).toEqual(["Home", "Agents", "Chat", "More"]);
    expect(screen.getByRole("button", { name: /More/ })).toHaveAttribute("aria-haspopup", "dialog");
    expect(document.querySelector(".tabbar")).not.toBeNull();
  });
  it("More lists Jam and Settings, and is current on those pages", async () => {
    mockMatchMedia(false);
    const { router } = renderApp(<App />, { route: "/jam" });
    const more = await screen.findByRole("button", { name: /More/ });
    expect(more).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: /Home/ })).not.toHaveAttribute("aria-current");
    fireEvent.click(more);
    const sheet = await screen.findByRole("dialog", { name: "More" });
    const names = within(sheet).getAllByRole("link").map((a) => a.textContent);
    expect(names).toEqual(["Jam", "Settings"]);
    expect(within(sheet).getByRole("link", { name: "Jam" })).toHaveAttribute("aria-current", "page");
    fireEvent.click(within(sheet).getByRole("link", { name: "Settings" }));
    await waitFor(() => expect(router.location.pathname).toBe("/settings"));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "More" })).toBeNull());
  });
  it.each(["/workspace/s/r_1", "/worktrees", "/issues"])("Agents is current on %s (its own tab, shown inside Agents)", async (route) => {
    mockMatchMedia(true);
    renderApp(<App />, { route });
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: /Agents/ })).toHaveAttribute("aria-current", "page");
    expect(within(nav).getByRole("link", { name: /Home/ })).not.toHaveAttribute("aria-current");
    expect(await screen.findByRole("navigation", { name: "Agents sections" })).toBeInTheDocument();
  });
  it("More is not current on Home, Agents or Chat", async () => {
    mockMatchMedia(false);
    renderApp(<App />, { route: "/?view=activity" });
    expect(await screen.findByRole("button", { name: /More/ })).not.toHaveAttribute("aria-current");
    expect(screen.getByRole("link", { name: /Home/ })).toHaveAttribute("aria-current", "page");
  });
  it("shows the Activity unread badge on Home, beside the Needs-you count", async () => {
    mockMatchMedia(true);
    renderApp(<App />, {
      route: "/",
      overview: { pending_questions: 5, needs_you: 3 },
      routes: { "GET /api/feed/unread": () => json({ unread: 4 }) },
    });
    const home = await screen.findByRole("link", { name: /Home/ });
    await waitFor(() => expect(within(home).getByLabelText("4 unread")).toHaveTextContent("4"));
    expect(within(home).getByLabelText("3 need you")).toHaveTextContent("3");
  });
  it("Agents carries the tasks-moving pulse", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/", overview: { runs: [{ id: "r_1", status: "running" }] as never } });
    const agents = await screen.findByRole("link", { name: /Agents/ });
    await waitFor(() => expect(within(agents).getByLabelText("Tasks moving")).toBeInTheDocument());
  });
  it.each([
    ["h", "/"],
    ["a", "/agents"],
    ["c", "/chat"],
    ["j", "/jam"],
    ["s", "/settings"],
    ["t", "/tasks"],
    ["i", "/issues"],
    ["w", "/worktrees"],
  ])("g %s goes to %s", async (key, to) => {
    mockMatchMedia(true);
    const { router } = renderApp(<App />, { route: key === "h" ? "/issues" : "/" });
    await screen.findByRole("navigation", { name: "Main" });
    for (const k of ["g", key]) act(() => void document.body.dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true })));
    await waitFor(() => expect(router.location.pathname).toBe(to));
  });
  it("g f goes to Activity on Home", async () => {
    mockMatchMedia(true);
    const { router } = renderApp(<App />, { route: "/issues" });
    await screen.findByRole("navigation", { name: "Main" });
    for (const k of ["g", "f"]) act(() => void document.body.dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true })));
    await waitFor(() => expect(router.location.pathname).toBe("/"));
    expect(router.location.search).toBe("?view=activity");
  });
  it("Home has the tabs Needs you and Activity, kept in the URL", async () => {
    const { router } = renderApp(<App />, { route: "/" });
    const tabs = await screen.findByRole("navigation", { name: "Home sections" });
    expect(within(tabs).getByRole("link", { name: "Needs you" })).toHaveAttribute("aria-current", "page");
    fireEvent.click(within(tabs).getByRole("link", { name: "Activity" }));
    await waitFor(() => expect(router.location.search).toBe("?view=activity"));
    expect(await screen.findByRole("heading", { level: 1, name: "Feed" })).toBeInTheDocument();
    expect(within(tabs).getByRole("link", { name: "Activity" })).toHaveAttribute("aria-current", "page");
  });
  it("Agents has the tabs All agents, Spend, Tasks, Sessions, Worktrees, Issues and PR reviews", async () => {
    const { router } = renderApp(<App />, { route: "/agents" });
    const tabs = await screen.findByRole("navigation", { name: "Agents sections" });
    expect(within(tabs).getAllByRole("link").map((a) => a.textContent)).toEqual(["All agents", "Spend", "Tasks", "Sessions", "Worktrees", "Issues", "PR reviews"]); // 056 Task 6: Spend
    expect(router.location.pathname).toBe("/agents");
    expect(within(tabs).getByRole("link", { name: "All agents" })).toHaveAttribute("aria-current", "page"); // 048 Task 5
    fireEvent.click(within(tabs).getByRole("link", { name: "Tasks" }));
    await waitFor(() => expect(router.location.pathname).toBe("/tasks"));
    expect(within(tabs).getByRole("link", { name: "Tasks" })).toHaveAttribute("aria-current", "page");
    fireEvent.click(within(tabs).getByRole("link", { name: "Sessions" }));
    await waitFor(() => expect(router.location.pathname).toBe("/workspace"));
    expect(within(tabs).getByRole("link", { name: "Sessions" })).toHaveAttribute("aria-current", "page");
    expect(within(tabs).getByRole("link", { name: "Tasks" })).not.toHaveAttribute("aria-current");
  });
  it.each([
    ["/inbox", "/", ""],
    ["/questions", "/", ""],
    ["/feed", "/", "?view=activity"],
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
  it("an old /agents?view= link opens the Tasks tab (048 Task 5)", async () => {
    const { router } = renderApp(<App />, { route: "/agents?view=moving" });
    expect(await screen.findByRole("heading", { level: 1, name: "Tasks" })).toBeInTheDocument();
    expect(router.location.pathname).toBe("/tasks");
    expect(router.location.search).toBe("?view=moving");
  });
  it("Chat lives at /chat", async () => {
    mockMatchMedia(false);
    const { router } = renderApp(<App />, { route: "/chat" });
    const chat = await screen.findByRole("link", { name: /Chat/ });
    expect(chat).toHaveAttribute("aria-current", "page");
    expect(router.location.pathname).toBe("/chat");
    expect(document.querySelector(".chat-page")).not.toBeNull();
  });
  it.each(["/runs/r_1", "/tasks/t_1", "/tasks", "/stack-reviews/s_1"])("keeps Agents active on %s", async (route) => {
    mockMatchMedia(true);
    renderApp(<App />, { route });
    const tasks = await screen.findByRole("link", { name: /Agents/ });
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

import { act, fireEvent, screen, waitFor, within } from "@testing-library/react"; // final fix: act
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { json, latestSource, mockMatchMedia, renderApp } from "../test/utils"; // final fix: latestSource

afterEach(() => vi.unstubAllGlobals());

describe("AppShell (repolish Task 4; 086 T4)", () => {
  // 086 T4: one Tab table. Rail: Inbox, Runs, Activity, Chat, Jam, Settings.
  // Phone: Inbox, Runs, New, Activity, More (Chat, Jam, Settings).
  // Failure modes (spec §4): two tabs active at once or none on a detail page;
  // a badge moves, is lost or doubled; New navigates away or opens the sheet
  // twice; Chat in More loses its key; a floating New stays on a phone.
  const main = () => screen.findByRole("navigation", { name: "Main" });
  const labels = (nav: HTMLElement) => Array.from(nav.querySelectorAll(":scope > a, :scope > button")).map((a) => a.querySelector("span")?.textContent);
  const current = (nav: HTMLElement) => Array.from(nav.querySelectorAll("[aria-current='page']")).map((a) => a.querySelector("span")?.textContent);
  it("the desktop rail lists Inbox, Runs, Activity, Chat, Jam and Settings in order", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/" });
    const nav = await main();
    expect(labels(nav)).toEqual(["Inbox", "Runs", "Activity", "Chat", "Jam", "Crew desk", "Settings"] /* 088 T10 */);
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
  it("the phone bar has exactly Inbox, Runs, New, Activity and More", async () => {
    mockMatchMedia(false);
    renderApp(<App />, { route: "/" });
    const nav = await main();
    expect(labels(nav)).toEqual(["Inbox", "Runs", "New", "Activity", "More"]);
    expect(within(nav).getByRole("button", { name: /More/ })).toHaveAttribute("aria-haspopup", "dialog");
    expect(within(nav).getByRole("button", { name: "New task" })).not.toHaveAttribute("aria-current");
    expect(document.querySelector(".tabbar")).not.toBeNull();
  });
  it.each([
    ["/", true, "Inbox"],
    ["/?view=activity", true, "Activity"],
    ["/agents", true, "Runs"],
    ["/tasks/t1", true, "Runs"],
    ["/chat", true, "Chat"],
    ["/", false, "Inbox"],
    ["/?view=activity", false, "Activity"],
    ["/agents", false, "Runs"],
    ["/tasks/t1", false, "Runs"],
    ["/chat", false, "More"],
  ])("exactly one tab is current on %s (desktop %s): %s", async (route, desktop, tab) => {
    mockMatchMedia(desktop);
    renderApp(<App />, { route });
    const nav = await main();
    await waitFor(() => expect(current(nav)).toEqual([tab]));
  });
  it("New opens the New task sheet once, over the page, and leaves the URL alone", async () => {
    mockMatchMedia(false);
    const { router } = renderApp(<App />, { route: "/agents" });
    const nav = await main();
    const before = router.location.pathname + router.location.search;
    fireEvent.click(within(nav).getByRole("button", { name: "New task" }));
    expect(await screen.findByRole("dialog", { name: "New task" })).toBeInTheDocument();
    fireEvent.click(within(nav).getByRole("button", { name: "New task", hidden: true }));
    expect(screen.getAllByRole("dialog", { name: "New task" })).toHaveLength(1);
    expect(router.location.pathname + router.location.search).toBe(before);
    expect(within(nav).getByRole("link", { name: /Runs/, hidden: true })).toHaveAttribute("aria-current", "page");
  });
  it("no floating New task button on a phone; the header button on desktop", async () => {
    mockMatchMedia(false);
    const phone = renderApp(<App />, { route: "/" });
    await main();
    await screen.findByRole("heading", { level: 1, name: "Home" });
    expect(document.querySelector(".new-task-fab")).toBeNull();
    expect(document.querySelector(".new-task-button")).toBeNull();
    phone.unmount();
    vi.unstubAllGlobals();
    mockMatchMedia(true);
    renderApp(<App />, { route: "/" });
    await screen.findByRole("heading", { level: 1, name: "Home" });
    expect(document.querySelector(".new-task-button")).not.toBeNull();
  });
  it("More lists Chat, Jam and Settings, and is current on those pages", async () => {
    mockMatchMedia(false);
    const { router } = renderApp(<App />, { route: "/jam" });
    const nav = await main();
    const more = within(nav).getByRole("button", { name: /More/ });
    expect(more).toHaveAttribute("aria-current", "page");
    expect(current(nav)).toEqual(["More"]);
    fireEvent.click(more);
    const sheet = await screen.findByRole("dialog", { name: "More" });
    const names = within(sheet).getAllByRole("link").map((a) => a.textContent);
    expect(names).toEqual(["Chat", "Jam", "Crew desk", "Settings"]); // 088 T10
    expect(within(sheet).getByRole("link", { name: "Jam" })).toHaveAttribute("aria-current", "page");
    fireEvent.click(within(sheet).getByRole("link", { name: "Settings" }));
    await waitFor(() => expect(router.location.pathname).toBe("/settings"));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "More" })).toBeNull());
  });
  it.each(["/workspace/s/r_1", "/worktrees", "/issues"])("Runs is current on %s (its own tab, shown inside Runs)", async (route) => {
    mockMatchMedia(true);
    renderApp(<App />, { route });
    const nav = await main();
    expect(current(nav)).toEqual(["Runs"]);
    expect(await screen.findByRole("navigation", { name: "Runs sections" })).toBeInTheDocument();
  });
  it("More is not current on Inbox, Runs or Activity", async () => {
    mockMatchMedia(false);
    renderApp(<App />, { route: "/?view=activity" });
    const nav = await main();
    expect(within(nav).getByRole("button", { name: /More/ })).not.toHaveAttribute("aria-current");
    expect(within(nav).getByRole("link", { name: /Activity/ })).toHaveAttribute("aria-current", "page");
  });
  it.each([true, false])("the needs-you badge is Inbox's and the unread badge Activity's (desktop %s), once each", async (desktop) => {
    mockMatchMedia(desktop);
    renderApp(<App />, {
      route: "/",
      overview: { pending_questions: 5, needs_you: 3 },
      routes: { "GET /api/feed/unread": () => json({ unread: 4 }) },
    });
    const nav = await main();
    const inbox = within(nav).getByRole("link", { name: /Inbox/ });
    const activity = within(nav).getByRole("link", { name: /Activity/ });
    await waitFor(() => expect(within(activity).getByLabelText("4 unread")).toHaveTextContent("4"));
    await waitFor(() => expect(within(inbox).getByLabelText("3 need you")).toHaveTextContent("3"));
    expect(within(inbox).queryByLabelText("4 unread")).toBeNull();
    expect(within(activity).queryByLabelText("3 need you")).toBeNull();
    expect(nav.querySelectorAll(".count")).toHaveLength(2);
  });
  it("Runs carries the tasks-moving pulse", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/", overview: { runs: [{ id: "r_1", status: "running" }] as never } });
    const runs = await screen.findByRole("link", { name: /Runs/ });
    await waitFor(() => expect(within(runs).getByLabelText("Tasks moving")).toBeInTheDocument());
  });
  it("the g keys keep their letters and read the tabs' words", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/" });
    await main();
    act(() => void document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "?", bubbles: true })));
    const map = await screen.findByRole("dialog");
    for (const label of ["Go to Inbox", "Go to Runs", "Go to Activity", "Go to Chat"]) expect(within(map).getByText(label)).toBeInTheDocument();
    expect(within(map).queryByText("Go to Home")).toBeNull();
    expect(within(map).queryByText("Go to Agents")).toBeNull();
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
  it("g f goes to Activity", async () => {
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
  it("Runs has the tabs All agents, Spend, Tasks, Sessions, Worktrees, Issues, PR reviews and My PRs", async () => {
    const { router } = renderApp(<App />, { route: "/agents" });
    const tabs = await screen.findByRole("navigation", { name: "Runs sections" });
    expect(within(tabs).getAllByRole("link").map((a) => a.textContent)).toEqual(["All agents", "Spend", "Tasks", "Sessions", "Worktrees", "Issues", "PR reviews", "My PRs"]); // 090 Task 7; 056 Task 6: Spend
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
    mockMatchMedia(true); // 086 T4: Chat is a rail place; on a phone it is in More
    const { router } = renderApp(<App />, { route: "/chat" });
    const chat = await screen.findByRole("link", { name: /Chat/ });
    expect(chat).toHaveAttribute("aria-current", "page");
    expect(router.location.pathname).toBe("/chat");
    expect(document.querySelector(".chat-page")).not.toBeNull();
  });
  it.each(["/runs/r_1", "/tasks/t_1", "/tasks", "/stack-reviews/s_1"])("keeps Runs active on %s", async (route) => {
    mockMatchMedia(true);
    renderApp(<App />, { route });
    const nav = await main();
    await waitFor(() => expect(current(nav)).toEqual(["Runs"]));
  });
  it("keeps Inbox active on a question page", async () => {
    renderApp(<App />, { route: "/questions/q_1" });
    expect(await screen.findByRole("link", { name: /Inbox/ })).toHaveAttribute("aria-current", "page");
  });
  it("/tasks/new opens the New task sheet over Home; Inbox stays current; closing it goes to /", async () => {
    const { router } = renderApp(<App />, { route: "/tasks/new" });
    const sheet = await screen.findByRole("dialog", { name: "New task" });
    expect(sheet).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Inbox/, hidden: true })).toHaveAttribute("aria-current", "page");
    act(() => {
      sheet.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    await waitFor(() => expect(router.location.pathname).toBe("/"));
  });
  // repolish Task 15: the badge and the tab title read `needs_you` (R5), not
  // `pending_questions` (which counts snoozed and routine questions too).
  it("shows the Needs-you count on Inbox", async () => {
    renderApp(<App />, { route: "/", overview: { pending_questions: 5, needs_you: 3 } });
    const inbox = await screen.findByRole("link", { name: /Inbox/ });
    await waitFor(() => expect(inbox.querySelector(".count")).toHaveTextContent("3"));
    await waitFor(() => expect(document.title).toBe("(3) Switchboard"));
  });
  it("hides a zero badge", async () => {
    renderApp(<App />, { route: "/", overview: { pending_questions: 2, needs_you: 0 } });
    const inbox = await screen.findByRole("link", { name: /Inbox/ });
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
